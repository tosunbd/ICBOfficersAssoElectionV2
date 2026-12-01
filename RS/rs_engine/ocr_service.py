"""Mark detection for scanned ballot papers.

The ballot is a printed table.  Each row holds up to `BALLOT_COLUMNS`
(normally 2) candidates, and every candidate has a small square box that the
voter marks with an X.  Nothing has to be *read* as text: we only need to know
which boxes contain ink, so the whole pipeline is plain OpenCV.

Pipeline
--------
1. Render the PDF page (pypdfium2) or load an image file.
2. Grey-scale + adaptive threshold  ->  binary image (ink = white).
3. Find the outer border of the ballot table and deskew the page with it.
4. Find small rectangular outlines inside the table = candidate boxes.
   The left-most part of the table never holds a box (candidate numbers and
   names on the 11-11-2026 paper) and is ignored.
5. Fit the grid: the boxes are printed in columns and equally spaced rows, so
   the place of every box follows from the boxes that were found.  A box whose
   outline was lost (a mark crossing its border, a fold line) is put back on
   its printed outline and read like the others.
6. Map row/column to the candidate layout that comes from the database
   (positions in ballot order, candidates in display order, 2 per row).
7. Measure every box.  It is marked when a pen left a stroke inside it: pen
   ink (a grey stain or a shadow is not), and a stroke (a dot is not).  Ink
   beside an empty box is not a mark.  A marked box may be unclear: faint,
   crossing the border, or rubbed / scribbled over.
8. `apply_post_rules` decides what counts, by the rules of the ballot entry
   system: every marked box of a post is a vote - clear or not - as long as
   the post has no more marked boxes than seats.  More marked boxes than seats
   (both boxes of a two-candidate post) makes all marks of that post invalid;
   that is the only invalid vote.  A box the voter scribbled out is not a mark
   when the post has other marks.

The reader was checked against the 450 ballots of the 2026 election as entered
by the Election Commissioners in the ballot entry system: the same boxes, the
same valid votes (6646) and the same null votes (20).

The result carries warnings (e.g. "expected 30 boxes, found 29") so that the
processor can flag the ballot for manual review instead of silently trusting
a mis-aligned read.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median, median_low
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageOps, ImageSequence

from .settings import settings

logger = logging.getLogger(__name__)

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".jfif", ".tif", ".tiff", ".bmp", ".webp"}
A4_WIDTH_INCHES = 8.27  # the ballot is printed on A4 portrait
SUPPORTED_SUFFIXES = IMAGE_SUFFIXES | {".pdf"}


# --------------------------------------------------------------------------
# Data structures
# --------------------------------------------------------------------------
@dataclass
class Box:
    x: int
    y: int
    w: int
    h: int

    @property
    def cx(self) -> float:
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        return self.y + self.h / 2

    def as_dict(self) -> dict[str, int]:
        return {"x": self.x, "y": self.y, "w": self.w, "h": self.h}


@dataclass
class MarkResult:
    candidate_id: int
    position_id: int
    row_index: int
    col_index: int
    is_marked: bool
    confidence: float
    density: float
    box: Box | None
    kind: str = "none"                # none | faint | x | mark | outside | smudged
    void_reason: str | None = None     # set by apply_post_rules: more boxes touched than allowed
    outside_ink: float = 0.0           # ink ratio in the ring around the box
    unclear: str | None = None         # why the mark is not a clear one (still a vote when it stands alone)
    ignored: str | None = None         # ink in / around a box that is not a mark: why it was left out
    cancelled: bool = False            # set by apply_post_rules: scribbled out by the voter, the post has other marks
    stroke: float = 0.0                # largest connected piece of ink, as a share of the box
    pen_ink: float = 0.0               # share of the box that is as dark as pen ink
    solid: float = 0.0                 # share of the box covered by a solid mass of ink (scribble)
    placed: bool = False               # the outline was not found: the box was put on its place in the grid


@dataclass
class PageResult:
    marks: list[MarkResult]
    boxes_expected: int
    boxes_detected: int
    layout_ok: bool
    warnings: list[str] = field(default_factory=list)
    image: np.ndarray | None = None  # deskewed grey page, used for previews


OVER_VOTE_REASON = "Rule (ka): more marks than allowed for this post"
CANCELLED_NOTE = "scribbled out by the voter (cancelled): not counted"


def apply_post_rules(marks: list[MarkResult], max_by_position: dict[int, int]) -> set[int]:
    """Decide which marked boxes are votes.  Returns the over-voted position ids.

    The rules of the ballot entry system, where the Election Commissioner ticks
    what is on the paper:

    * A marked box is a vote even when the mark is not clear (faint, crossing the
      border), provided the post has no more marked boxes than `max_selections`.
    * A box the voter scribbled out is a cancelled mark when the post has other
      marks: it is not a mark (`cancelled`, `is_marked` False) and the other marks
      of the post are judged without it.  A scribbled box that is the only mark of
      its post stays a mark and is counted.
    * A post with more marked boxes than `max_selections` is invalid: all its
      marks get `void_reason`.  That is the only invalid vote.
    """
    by_position: dict[int, list[MarkResult]] = {}
    for mark in marks:
        mark.void_reason = None
        if mark.cancelled:  # the rules are applied again: start from what was read
            mark.cancelled, mark.is_marked = False, True
        if mark.is_marked:
            by_position.setdefault(mark.position_id, []).append(mark)
    over_voted: set[int] = set()
    for position_id, touched in by_position.items():
        scribbled = [m for m in touched if m.kind == "smudged"]
        if scribbled and len(scribbled) < len(touched):
            for mark in scribbled:
                mark.cancelled, mark.is_marked = True, False
            touched = [m for m in touched if not m.cancelled]
        if len(touched) > max_by_position.get(position_id, 1):
            over_voted.add(position_id)
            for mark in touched:
                mark.void_reason = OVER_VOTE_REASON
    return over_voted


# --------------------------------------------------------------------------
# Service
# --------------------------------------------------------------------------
class OCRService:
    """Detects marked boxes on a ballot page."""

    # Geometry filters, relative to the page width.  The printed box is about
    # 7.5% of the page width and roughly 1.5x wider than tall.
    MIN_BOX_RATIO = 0.035
    MAX_BOX_RATIO = 0.10
    MIN_ASPECT = 0.6
    MAX_ASPECT = 2.2
    # Fraction of each edge of a candidate box that must contain ink for the
    # contour to count as a printed rectangle (filters out text glyphs).
    MIN_EDGE_COVERAGE = 0.7
    # No candidate box lies in the left-most part of the table (it holds the
    # candidate numbers and names), so anything box-shaped there is ignored.
    TABLE_LEFT_IGNORE = 0.15
    # Ring around the box where ink means the mark is not inside the box, as a fraction of the box height
    OUTSIDE_RING = 0.25
    # A box whose bounding rectangle is this much larger than the typical box has a
    # mark crossing its border (the contour of box + mark merged)
    OVERSIZE_RATIO = 1.3
    # A found outline within this share of the usual box width / height is a whole,
    # single box (smaller = only the inner line, larger = merged with a mark)
    SIZE_TOLERANCE = 0.08
    # How far (share of the box height) a box that was not found is searched around its place in the grid
    SNAP_REACH = 0.3
    # Pen ink is darker than this share of the brightness of the paper (a stain, a shadow, a fold line is lighter)
    PEN_DARKNESS = 0.55
    # Width of the tool that rubs the strokes of a mark away, in pen widths (see _solid_ink)
    SOLID_TOOL = 2.0
    # A pen stroke is never wider than this share of the box height
    MAX_PEN_WIDTH = 0.15
    # Rule (ka): an X should put ink on both diagonals of the box
    DIAGONAL_MIN_COVERAGE = 0.3
    # A mark with MARK_THRESHOLD of ink or more is a clear mark: its confidence runs
    # from CLEAR_CONFIDENCE (above LOW_CONFIDENCE_THRESHOLD: no look by hand needed)
    # to 1.0 at STRONG_MARK, the ink ratio of a bold pen X.  On the ballots of the
    # 2026 election an ordinary pen X or tick covers 6% - 13% of the box.
    CLEAR_CONFIDENCE = 0.7
    STRONG_MARK = 0.18
    # Confidence given to a mark that crosses the border or is scribbled: below
    # LOW_CONFIDENCE_THRESHOLD, so the committee is asked to look at the ballot.
    UNCLEAR_CONFIDENCE = 0.6

    # ---------------------------------------------------------------- input
    @classmethod
    def render_pages(cls, path: str | Path, dpi: int | None = None) -> list[Image.Image]:
        """Return every page of a PDF or image file as a normalised RGB image.

        Images may be JPG/PNG/TIFF (multi-page TIFFs give one page per frame).
        Every page is scaled to the same working resolution (see `normalize`),
        so a 72 DPI phone picture and a 600 DPI scan are read the same way.
        """
        path = Path(path)
        if not path.exists():
            raise FileNotFoundError(f"File not found: {path}")
        dpi = dpi or settings.OCR_DPI

        if path.suffix.lower() in IMAGE_SUFFIXES:
            # `with` releases the file handle, so the file can be moved afterwards (Windows)
            with Image.open(path) as img:
                return [cls.normalize(frame.copy(), dpi) for frame in ImageSequence.Iterator(img)]

        import pypdfium2 as pdfium  # imported lazily: keeps unit tests light

        pdf = pdfium.PdfDocument(str(path))
        try:
            pages = []
            for page in pdf:
                bitmap = page.render(scale=dpi / 72)
                pages.append(cls.normalize(bitmap.to_pil(), dpi))
                page.close()
            return pages
        finally:
            pdf.close()

    @staticmethod
    def normalize(img: Image.Image, dpi: int | None = None) -> Image.Image:
        """Upright RGB page with its short side = A4 width at `dpi`.

        * applies the EXIF orientation written by cameras / phone scanner apps;
        * flattens transparency onto white paper (a transparent PNG would
          otherwise turn black);
        * rescales, because the detector's filters and kernels are tuned for
          an A4 page at OCR_DPI.  Without this a low-resolution image (e.g. a
          PDF exported to JPG at 72 DPI) finds no boxes at all.
        """
        dpi = dpi or settings.OCR_DPI
        img = ImageOps.exif_transpose(img)
        if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            paper = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            img = Image.alpha_composite(paper, rgba)
        elif img.mode in ("I", "I;16", "I;16B", "I;16L", "F"):  # 16-bit / float greyscale scans
            arr = np.asarray(img, dtype=np.float64)
            span = max(float(arr.max() - arr.min()), 1e-6)
            img = Image.fromarray(((arr - arr.min()) / span * 255).astype(np.uint8))
        img = img.convert("RGB")

        target = round(A4_WIDTH_INCHES * dpi)
        short = min(img.size)
        if short and abs(short - target) / target > 0.02:
            scale = target / short
            size = (max(1, round(img.width * scale)), max(1, round(img.height * scale)))
            img = img.resize(size, Image.LANCZOS if scale < 1 else Image.BICUBIC)
        return img

    # -------------------------------------------------------- preprocessing
    @staticmethod
    def to_gray(pil_image: Image.Image) -> np.ndarray:
        arr = np.array(pil_image)
        if arr.ndim == 3:
            return cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)
        return arr

    @staticmethod
    def binarize(gray: np.ndarray) -> np.ndarray:
        """Ink -> 255, paper -> 0.

        Adaptive thresholding handles uneven lighting but hollows out large
        solid areas (a scribbled-out box would look empty), so it is combined
        with a global Otsu threshold that keeps solid ink solid.
        """
        blurred = cv2.GaussianBlur(gray, (3, 3), 0)
        adaptive = cv2.adaptiveThreshold(
            blurred, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 25, 12
        )
        _, solid = cv2.threshold(blurred, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
        return cv2.bitwise_or(adaptive, solid)

    @staticmethod
    def largest_component(binary: np.ndarray):
        """Contour of the largest connected ink component (normally the table grid)."""
        h, w = binary.shape
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
        closed = cv2.morphologyEx(binary, cv2.MORPH_CLOSE, kernel)
        contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        best, best_area = None, 0
        for contour in contours:
            _, _, cw, ch = cv2.boundingRect(contour)
            if cw < 0.5 * w or ch < 0.35 * h:
                continue
            if cw * ch > best_area:
                best, best_area = contour, cw * ch
        return best

    @staticmethod
    def grid_lines(binary: np.ndarray) -> np.ndarray:
        """Mask of the long horizontal/vertical printed lines (the table grid)."""
        h, w = binary.shape
        horizontal = cv2.morphologyEx(
            binary, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (max(w // 10, 10), 1))
        )
        vertical = cv2.morphologyEx(
            binary, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(h // 10, 10)))
        )
        return cv2.dilate(
            cv2.bitwise_or(horizontal, vertical), cv2.getStructuringElement(cv2.MORPH_RECT, (11, 11))
        )

    def find_table(self, binary: np.ndarray) -> Box | None:
        """Bounding box of the ballot table, found from its long grid lines.

        Text and small boxes never form long straight lines, so this is a
        reliable way to exclude the title and the ballot-number box.
        """
        h, w = binary.shape
        lines = self.grid_lines(binary)
        contours, _ = cv2.findContours(lines, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        best = None
        for contour in contours:
            x, y, cw, ch = cv2.boundingRect(contour)
            if cw < 0.5 * w or ch < 0.35 * h:
                continue
            if best is None or cw * ch > best.w * best.h:
                best = Box(x, y, cw, ch)
        if best is None:
            contour = self.largest_component(binary)
            if contour is not None:
                best = Box(*cv2.boundingRect(contour))
        return best

    @staticmethod
    def deskew(gray: np.ndarray, contour) -> tuple[np.ndarray, float]:
        """Rotate the page so the table border is horizontal."""
        (_, _), (_, _), angle = cv2.minAreaRect(contour)
        # OpenCV reports the angle in [-90, 0) or (0, 90] depending on the version:
        # bring it to (-45, 45] so a page tilted either way is straightened
        if angle > 45:
            angle -= 90
        elif angle <= -45:
            angle += 90
        if abs(angle) < 0.2 or abs(angle) > 10:
            return gray, 0.0
        h, w = gray.shape
        matrix = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0)
        rotated = cv2.warpAffine(
            gray, matrix, (w, h), flags=cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_CONSTANT, borderValue=255,
        )
        return rotated, angle

    # ------------------------------------------------------------ detection
    def detect_boxes(self, binary: np.ndarray, table: Box | None) -> list[Box]:
        """Find the square candidate boxes inside the table."""
        page_h, page_w = binary.shape
        region = table or Box(0, 0, page_w, page_h)
        min_size = int(page_w * self.MIN_BOX_RATIO)
        max_size = int(page_w * self.MAX_BOX_RATIO)
        left_limit = region.x + region.w * self.TABLE_LEFT_IGNORE

        # RETR_CCOMP: level 0 = outer boundary of an ink component, level 1 = holes.
        # A printed box is its own component (level 0); a table cell is a hole
        # in the big grid component (level 1) and is therefore skipped.
        contours, hierarchy = cv2.findContours(binary, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
        boxes: list[Box] = []
        parents = hierarchy[0][:, 3] if hierarchy is not None else []
        for contour, parent in zip(contours, parents):
            if parent != -1:
                continue
            x, y, w, h = cv2.boundingRect(contour)
            if not (min_size <= w <= max_size and min_size <= h <= max_size):
                continue
            aspect = w / h
            if not (self.MIN_ASPECT <= aspect <= self.MAX_ASPECT):
                continue
            box = Box(x, y, w, h)
            inside = (
                region.x <= box.cx <= region.x + region.w
                and region.y <= box.cy <= region.y + region.h
            )
            if not inside or box.cx < left_limit:
                continue
            if not self._is_outline(binary, box):
                continue
            boxes.append(box)

        # Merge duplicates (outer + inner edge of the same printed square)
        boxes.sort(key=lambda b: b.w * b.h, reverse=True)
        merged: list[Box] = []
        for box in boxes:
            if any(abs(box.cx - m.cx) < min_size and abs(box.cy - m.cy) < min_size for m in merged):
                continue
            merged.append(box)
        merged.sort(key=lambda b: (b.cy, b.cx))
        return merged

    def _is_outline(self, binary: np.ndarray, box: Box) -> bool:
        """True when ink runs along all four edges of the bounding box."""
        t = max(2, int(min(box.w, box.h) * 0.1))
        top = binary[box.y: box.y + t, box.x: box.x + box.w]
        bottom = binary[box.y + box.h - t: box.y + box.h, box.x: box.x + box.w]
        left = binary[box.y: box.y + box.h, box.x: box.x + t]
        right = binary[box.y: box.y + box.h, box.x + box.w - t: box.x + box.w]
        if not all(e.size for e in (top, bottom, left, right)):
            return False
        coverage = (
            np.count_nonzero(top.max(axis=0)) / top.shape[1],
            np.count_nonzero(bottom.max(axis=0)) / bottom.shape[1],
            np.count_nonzero(left.max(axis=1)) / left.shape[0],
            np.count_nonzero(right.max(axis=1)) / right.shape[0],
        )
        return min(coverage) >= self.MIN_EDGE_COVERAGE

    @staticmethod
    def group_rows(boxes: list[Box]) -> list[list[Box]]:
        if not boxes:
            return []
        tolerance = median(b.h for b in boxes) * 0.6
        rows: list[list[Box]] = []
        for box in sorted(boxes, key=lambda b: b.cy):
            if rows and abs(box.cy - median(b.cy for b in rows[-1])) <= tolerance:
                rows[-1].append(box)
            else:
                rows.append([box])
        for row in rows:
            row.sort(key=lambda b: b.cx)
        return rows

    @staticmethod
    def column_centres(boxes: list[Box], n_cols: int, table: Box | None) -> list[float]:
        """Estimate the x centre of each box column."""
        xs = sorted(b.cx for b in boxes)
        if not xs:
            return []
        if n_cols <= 1 or len(xs) < 2:
            return [median(xs)]
        # Split at the largest gaps between consecutive x positions
        gaps = sorted(
            ((xs[i + 1] - xs[i], i) for i in range(len(xs) - 1)), reverse=True
        )[: n_cols - 1]
        min_gap = (table.w if table else max(xs)) * 0.08
        cut_points = sorted(i for gap, i in gaps if gap >= min_gap)
        clusters, start = [], 0
        for cut in cut_points:
            clusters.append(xs[start: cut + 1])
            start = cut + 1
        clusters.append(xs[start:])
        return [median(c) for c in clusters if c]

    def build_grid(
        self, boxes: list[Box], n_cols: int, table: Box | None
    ) -> tuple[list[list[Box | None]], list[str], list[float]]:
        """Arrange detected boxes into rows x columns (also returns the column centres)."""
        warnings: list[str] = []
        rows = self.group_rows(boxes)
        centres = self.column_centres(boxes, n_cols, table)
        if len(centres) < n_cols:
            warnings.append(f"Only {len(centres)} box column(s) found, expected {n_cols}")
        grid: list[list[Box | None]] = []
        for row in rows:
            slots: list[Box | None] = [None] * n_cols
            for box in row:
                if centres:
                    col = min(range(len(centres)), key=lambda i: abs(box.cx - centres[i]))
                else:
                    col = 0
                col = min(col, n_cols - 1)
                if slots[col] is None:
                    slots[col] = box
                else:
                    warnings.append(f"Two boxes competed for the same cell near y={int(box.cy)}")
            grid.append(slots)
        return grid, warnings, centres

    def recover_lost_box(
        self, clean: np.ndarray, row: list[Box | None], col: int, centres: list[float], typical: tuple[float, float]
    ) -> Box | None:
        """A box that was not detected although its row was.

        When an X is drawn across the printed border, the contour of box and
        mark merge into one big blob and the box is lost.  If there is ink
        where the box should be, we know a mark was made across the border.
        Returns the estimated box, or None if the area is blank.
        """
        present = [b for b in row if b is not None]
        if not present or col >= len(centres):
            return None
        w, h = typical
        cx, cy = centres[col], median(b.cy for b in present)
        grow = 1.6
        x0, y0 = int(cx - w * grow / 2), int(cy - h * grow / 2)
        x1, y1 = int(cx + w * grow / 2), int(cy + h * grow / 2)
        ih, iw = clean.shape
        region = clean[max(0, y0): min(ih, y1), max(0, x0): min(iw, x1)]
        if region.size == 0:
            return None
        if float(np.count_nonzero(region)) / region.size < settings.MARK_THRESHOLD / 2:
            return None
        return Box(int(cx - w / 2), int(cy - h / 2), int(w), int(h))

    # ----------------------------------------------------------- fitted grid
    def fit_grid(
        self, boxes: list[Box], n_cols: int, n_rows: int, table: Box | None, typical: tuple[float, float]
    ) -> tuple[list[float], list[float], list[float]] | None:
        """Where every box of the paper is, worked out from the boxes that were found.

        The boxes are printed in `n_cols` columns and `n_rows` equally spaced rows.
        A box whose outline was not found (a mark crosses its border, a fold line
        joins it to the table) therefore still has a known place: its column and its
        row.  Returns (x centre per column, y centre per row, y correction per
        column), or None when the boxes found do not form such a grid.
        """
        tw, th = typical
        good = [b for b in boxes if abs(b.w - tw) <= self.SIZE_TOLERANCE * tw and abs(b.h - th) <= self.SIZE_TOLERANCE * th]
        if len(good) < max(6, 3 * n_cols):
            return None
        centres = self.column_centres(good, n_cols, table)
        if len(centres) != n_cols:
            return None
        ys = [median(b.cy for b in row) for row in self.group_rows(good)]
        if len(ys) < 3 or len(ys) > n_rows:
            return None
        gaps = [b - a for a, b in zip(ys, ys[1:])]
        pitch = median(g for g in gaps if g < 1.5 * min(gaps))
        if pitch < th:
            return None
        index = [0]
        for gap in gaps:
            step = round(gap / pitch)
            if step < 1 or abs(gap / pitch - step) > 0.25:
                return None
            index.append(index[-1] + step)
        if index[-1] > n_rows - 1:
            return None
        slope, intercept = (float(v) for v in np.polyfit(index, ys, 1))
        if max(abs(y - (intercept + slope * i)) for i, y in zip(index, ys)) > 0.2 * slope:
            return None
        first = 0  # row number of the first row that was found
        if index[-1] < n_rows - 1:
            # rows are missing at the top or the bottom: the last row ends at the table's bottom line
            if table is None:
                return None
            last = round((table.y + table.h - slope / 2 - intercept) / slope)
            first = (n_rows - 1) - last
            if first < 0 or first + index[-1] > n_rows - 1:
                return None
        row_y = [intercept + slope * (r - first) for r in range(n_rows)]
        # what is left of a tilt after deskewing: each column sits a little higher or lower
        col_dy = []
        for cx in centres:
            offsets = [b.cy - min(row_y, key=lambda y: abs(y - b.cy)) for b in good if abs(b.cx - cx) < tw / 2]
            col_dy.append(median(offsets) if offsets else 0.0)
        return centres, row_y, col_dy

    def snap_box(self, ink_sum: np.ndarray, box: Box) -> tuple[Box, float]:
        """Move an estimated box onto its printed outline.

        Tries every position a few millimetres around and keeps the one whose four
        edges carry most ink.  Returns the box and the share of its edges that is
        inked (near 1.0 = sitting on the printed outline).
        """
        page_h, page_w = ink_sum.shape[0] - 1, ink_sum.shape[1] - 1
        reach = max(4, int(box.h * self.SNAP_REACH))
        t = max(2, int(box.h * 0.05))
        dx = np.arange(-reach, reach + 1)[None, :]
        dy = np.arange(-reach, reach + 1)[:, None]

        def area(x0, y0, x1, y1):
            x0, x1 = np.clip(x0, 0, page_w), np.clip(x1, 0, page_w)
            y0, y1 = np.clip(y0, 0, page_h), np.clip(y1, 0, page_h)
            return ink_sum[y1, x1] - ink_sum[y0, x1] - ink_sum[y1, x0] + ink_sum[y0, x0]

        x, y, w, h = box.x + dx, box.y + dy, box.w, box.h
        score = (area(x, y, x + w, y + t) + area(x, y + h - t, x + w, y + h)
                 + area(x, y, x + t, y + h) + area(x + w - t, y, x + w, y + h))
        best = np.unravel_index(int(np.argmax(score)), score.shape)
        coverage = float(score[best]) / max(1, 2 * t * (w + h))
        return Box(box.x + int(dx[0, best[1]]), box.y + int(dy[best[0], 0]), box.w, box.h), round(min(coverage, 1.0), 3)

    def place_boxes(
        self, binary: np.ndarray, boxes: list[Box], fitted: tuple[list[float], list[float], list[float]],
        typical: tuple[float, float],
    ) -> tuple[list[list[Box | None]], set[tuple[int, int]]]:
        """One box for every cell of the fitted grid: the outline that was found
        there, or - when it was not found - a box of the usual size put on the
        printed outline.  Returns the grid and the cells whose box was placed."""
        centres, row_y, col_dy = fitted
        tw, th = typical
        good = [b for b in boxes if abs(b.w - tw) <= self.SIZE_TOLERANCE * tw and abs(b.h - th) <= self.SIZE_TOLERANCE * th]
        ink_sum = cv2.integral((binary > 0).astype(np.uint8))
        grid: list[list[Box | None]] = []
        placed: set[tuple[int, int]] = set()
        for r, y in enumerate(row_y):
            row: list[Box | None] = []
            for c, cx in enumerate(centres):
                cy = y + col_dy[c]
                near = [b for b in good if abs(b.cx - cx) <= 0.3 * tw and abs(b.cy - cy) <= 0.3 * th]
                if near:
                    row.append(min(near, key=lambda b: abs(b.cx - cx) + abs(b.cy - cy)))
                    continue
                box, _ = self.snap_box(ink_sum, Box(int(round(cx - tw / 2)), int(round(cy - th / 2)), int(round(tw)), int(round(th))))
                row.append(box)
                placed.add((r, c))
            grid.append(row)
        return grid, placed

    # ------------------------------------------------------------- measure
    @staticmethod
    def _diagonal_coverage(roi: np.ndarray) -> tuple[float, float]:
        """Share of each diagonal band of the box interior that carries ink."""
        h, w = roi.shape
        if h < 4 or w < 4:
            return 0.0, 0.0
        ys, xs = np.mgrid[0:h, 0:w]
        ny, nx = ys / (h - 1), xs / (w - 1)
        band = 0.12
        d1 = np.abs(ny - nx) < band
        d2 = np.abs(ny - (1 - nx)) < band
        ink = roi > 0
        c1 = float(np.count_nonzero(ink & d1)) / max(1, np.count_nonzero(d1))
        c2 = float(np.count_nonzero(ink & d2)) / max(1, np.count_nonzero(d2))
        return c1, c2

    @staticmethod
    def _largest_blob(roi: np.ndarray) -> float:
        """Size of the largest connected piece of ink, as a share of the box interior."""
        if roi.size == 0 or not roi.any():
            return 0.0
        count, _, stats, _ = cv2.connectedComponentsWithStats((roi > 0).astype(np.uint8), connectivity=8)
        if count < 2:
            return 0.0
        return float(stats[1:, cv2.CC_STAT_AREA].max()) / roi.size

    def _ring_ink(self, clean: np.ndarray, box: Box) -> float:
        """Ink ratio in the ring just outside the box (grid lines removed)."""
        h, w = clean.shape
        ring = max(4, int(box.h * self.OUTSIDE_RING))
        x0, y0 = max(0, box.x - ring), max(0, box.y - ring)
        x1, y1 = min(w, box.x + box.w + ring), min(h, box.y + box.h + ring)
        outer = clean[y0:y1, x0:x1]
        if outer.size == 0:
            return 0.0
        inner_area = box.w * box.h
        # ink inside the box (with a small border allowance) does not count
        pad = max(2, int(min(box.w, box.h) * 0.06))
        inner = clean[max(0, box.y - pad): box.y + box.h + pad, max(0, box.x - pad): box.x + box.w + pad]
        ring_pixels = outer.size - inner.size
        ring_ink = int(np.count_nonzero(outer)) - int(np.count_nonzero(inner))
        return round(max(0, ring_ink) / max(1, ring_pixels), 4) if inner_area else 0.0

    @staticmethod
    def _interior(binary: np.ndarray, box: Box) -> tuple[slice, slice]:
        """The inside of a box, clear of its printed outline."""
        margin = max(3, int(min(box.w, box.h) * 0.15))
        return slice(box.y + margin, box.y + box.h - margin), slice(box.x + margin, box.x + box.w - margin)

    def pen_width(self, binary: np.ndarray, boxes: list[Box]) -> float | None:
        """Width in pixels of the strokes on this ballot: the pen of the voter.

        The typical stroke width of the boxes that carry ink (half of the ink of a
        stroke lies within a quarter of its width from the edge).  A box that is
        scribbled over reads as one very wide stroke, so the width of a box is
        limited to MAX_PEN_WIDTH of its height and the lower middle value of the
        boxes is taken.  None when no box carries ink.
        """
        widths = []
        for box in boxes:
            ink = (binary[self._interior(binary, box)] > 0).astype(np.uint8)
            if ink.size == 0 or np.count_nonzero(ink) < settings.FAINT_MARK_THRESHOLD * ink.size:
                continue
            # a blank frame around the ink: the depth is measured from an edge even in a box that is all ink
            depth = cv2.distanceTransform(cv2.copyMakeBorder(ink, 1, 1, 1, 1, cv2.BORDER_CONSTANT, value=0), cv2.DIST_L2, 3)
            width = 4.0 * float(np.median(depth[depth > 0]))
            widths.append(min(max(width, 2.0), box.h * self.MAX_PEN_WIDTH))
        return median_low(widths) if widths else None

    def _solid_ink(self, roi: np.ndarray, box: Box, pen_width: float | None) -> float:
        """Share of the box interior covered by a solid mass of ink.

        A mark is made of strokes as wide as the pen: an X, a tick, even with a
        bold marker.  Rubbed away with a tool wider than the pen (SOLID_TOOL pen
        widths) the strokes disappear, and so does the place where they cross.
        What is left is ink laid stroke over stroke - a box that was scribbled
        over or rubbed.
        """
        if roi.size == 0 or not roi.any():
            return 0.0
        if pen_width is None:
            pen_width = box.h * 0.08  # an ordinary pen on this paper
        size = max(3, int(round(self.SOLID_TOOL * pen_width))) | 1  # odd
        tool = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (size, size))
        solid = cv2.morphologyEx((roi > 0).astype(np.uint8), cv2.MORPH_OPEN, tool)
        return float(np.count_nonzero(solid)) / roi.size

    def measure(
        self, binary: np.ndarray, clean: np.ndarray, box: Box, typical: tuple[float, float], baseline: float = 0.0,
        gray: np.ndarray | None = None, paper: float | None = None, pen_width: float | None = None,
    ) -> dict:
        """Classify one box: is it marked, and is the mark a clear one?

        Returns dict(is_marked, confidence, density, outside_ink, kind, unclear, ignored,
        stroke, pen_ink, solid).

        A box is marked when a pen left a stroke inside it:
          * pen ink, not a stain: at least PEN_INK_THRESHOLD of the box is as dark as
            ink (a grey blot, a shadow or a fold line is lighter);
          * a stroke, not a dot: the ink ratio reaches MARK_THRESHOLD, or one connected
            piece of ink covers FAINT_MARK_THRESHOLD of the box (kind `faint`).
        Ink around a box whose inside is empty is not a mark.

        kinds: none | x | mark (ink but not X-shaped) and the unclear ones: faint |
        outside (the mark crosses the border) | smudged (rubbed / scribbled over).
        An unclear mark is still `is_marked`: `apply_post_rules` decides what counts.
        `ignored` says why ink in or around a box that is NOT marked was left out.
        """
        inner = self._interior(binary, box)
        roi = binary[inner]
        result = {"is_marked": False, "confidence": 0.0, "density": 0.0, "outside_ink": 0.0, "kind": "none",
                  "unclear": None, "ignored": None, "stroke": 0.0, "pen_ink": 0.0, "solid": 0.0}
        if roi.size == 0:
            return result

        density = float(np.count_nonzero(roi)) / roi.size
        outside = self._ring_ink(clean, box)
        stroke = self._largest_blob(roi)
        solid = self._solid_ink(roi, box, pen_width)
        if gray is not None:
            shade = gray[inner]
            if paper is None:  # brightness of the paper: of the page, or else of this box
                paper = float(np.percentile(shade, 90))
            pen_ink = float(np.count_nonzero(shade < self.PEN_DARKNESS * paper)) / roi.size
        else:
            pen_ink = density
        threshold = settings.MARK_THRESHOLD
        faint_floor = min(settings.FAINT_MARK_THRESHOLD, threshold)
        result.update(density=round(density, 4), outside_ink=outside, stroke=round(stroke, 4),
                      pen_ink=round(pen_ink, 4), solid=round(solid, 4))

        is_pen = pen_ink >= settings.PEN_INK_THRESHOLD
        clear = density >= threshold
        outside_excess = outside - baseline
        crosses = outside_excess >= settings.OUTSIDE_INK_THRESHOLD and outside > 2 * baseline

        if not (is_pen and (clear or stroke >= faint_floor)):
            # not a mark; say so when there is something in or around the box to look at
            if clear or stroke >= faint_floor:
                result["ignored"] = "light stain in the box (not pen ink)"
            elif stroke >= faint_floor / 2:
                result["ignored"] = "small dot in the box"
            elif crosses:
                result["ignored"] = "ink beside the box, nothing inside it"
            result["confidence"] = round(1.0 - 0.5 * min(stroke / max(faint_floor, 1e-6), 1.0), 3)
            return result

        if clear:
            span = max(self.STRONG_MARK - threshold, 1e-6)
            confidence = self.CLEAR_CONFIDENCE + (1.0 - self.CLEAR_CONFIDENCE) * min((density - threshold) / span, 1.0)
        else:
            span = max(threshold - faint_floor, 1e-6)
            confidence = 0.3 + 0.2 * min((stroke - faint_floor) / span, 1.0)

        if density >= settings.SMUDGE_THRESHOLD or solid >= settings.SCRIBBLE_THRESHOLD:
            result.update(is_marked=True, kind="smudged", confidence=self.UNCLEAR_CONFIDENCE,
                          unclear="box is rubbed / scribbled over")
        elif crosses:
            result.update(is_marked=True, kind="outside", confidence=self.UNCLEAR_CONFIDENCE,
                          unclear="mark crosses the border of the box")
        elif not clear:
            result.update(is_marked=True, kind="faint", unclear="faint mark", confidence=round(confidence, 3))
        else:
            c1, c2 = self._diagonal_coverage(roi)
            x_like = min(c1, c2) >= self.DIAGONAL_MIN_COVERAGE  # an X; otherwise a tick or a stroke: the same vote
            result.update(is_marked=True, kind="x" if x_like else "mark", confidence=round(min(confidence, 1.0), 3))
        return result

    # ------------------------------------------------------------ pipeline
    def extract(self, pil_image: Image.Image, layout: list[dict]) -> PageResult:
        """Detect marks for every candidate in `layout`.

        `layout` items: {candidate_id, position_id, row_index, col_index}
        """
        n_cols = max(1, settings.BALLOT_COLUMNS)
        expected_rows = max((c["row_index"] for c in layout), default=-1) + 1

        gray = self.to_gray(pil_image)
        binary = self.binarize(gray)
        warnings: list[str] = []

        contour = self.largest_component(binary)
        if contour is not None:
            gray, angle = self.deskew(gray, contour)
            if angle:
                logger.info("Deskewed page by %.2f degrees", angle)
                binary = self.binarize(gray)

        table = self.find_table(binary)
        if table is None:
            warnings.append("Ballot table border not found; using the whole page")

        boxes = self.detect_boxes(binary, table)
        typical = (median(b.w for b in boxes), median(b.h for b in boxes)) if boxes else (1.0, 1.0)
        clean = cv2.bitwise_and(binary, cv2.bitwise_not(self.grid_lines(binary)))
        baseline = median(self._ring_ink(clean, b) for b in boxes) if boxes else 0.0

        # The boxes are printed on a regular grid, so the place of every box is known
        # from the ones that were found: a box whose outline was lost (a mark crossing
        # its border, a fold line) is put back on its outline and read like the others.
        fitted = self.fit_grid(boxes, n_cols, expected_rows, table, typical)
        placed: set[tuple[int, int]] = set()
        recovered: list[Box] = []
        if fitted is not None:
            grid, placed = self.place_boxes(binary, boxes, fitted, typical)
            layout_ok = True
        else:
            # no regular grid: rows and columns as they were found (the ballot is listed for a look by hand)
            grid, grid_warnings, centres = self.build_grid(boxes, n_cols, table)
            warnings.extend(grid_warnings)
            for r, row in enumerate(grid):
                for c, slot in enumerate(row):
                    if slot is None:
                        box = self.recover_lost_box(clean, row, c, centres, typical)
                        if box is not None:
                            grid[r][c] = box
                            recovered.append(box)
            resolved = len(boxes) + len(recovered)
            layout_ok = resolved == len(layout) and len(grid) == expected_rows
            if resolved != len(layout):
                warnings.append(f"Expected {len(layout)} boxes, detected {len(boxes)}")
            if len(grid) != expected_rows:
                warnings.append(f"Expected {expected_rows} rows, detected {len(grid)}")

        paper = float(np.median(gray))  # brightness of the blank paper of this page
        cells = [grid[c["row_index"]][c["col_index"]] for c in layout
                 if c["row_index"] < len(grid) and c["col_index"] < len(grid[c["row_index"]])]
        pen = self.pen_width(binary, [box for box in cells if box is not None])  # the pen of this voter
        marks: list[MarkResult] = []
        for cand in layout:
            r, c = cand["row_index"], cand["col_index"]
            box = grid[r][c] if r < len(grid) and c < len(grid[r]) else None
            if box is None:
                marks.append(MarkResult(cand["candidate_id"], cand["position_id"], r, c, False, 0.0, 0.0, None))
                continue
            if any(box is lost for lost in recovered):  # no grid, and the mark merged with the border
                marks.append(MarkResult(
                    cand["candidate_id"], cand["position_id"], r, c, True, self.UNCLEAR_CONFIDENCE, 0.0, box,
                    kind="outside", unclear="mark crosses the border of the box",
                ))
                continue
            m = self.measure(binary, clean, box, typical, baseline, gray, paper, pen)
            confidence = round(m["confidence"] * 0.6, 3) if not layout_ok else m["confidence"]
            marks.append(MarkResult(
                cand["candidate_id"], cand["position_id"], r, c, m["is_marked"], confidence, m["density"], box,
                kind=m["kind"], outside_ink=m["outside_ink"], unclear=m["unclear"], ignored=m["ignored"],
                stroke=m["stroke"], pen_ink=m["pen_ink"], solid=m["solid"], placed=(r, c) in placed,
            ))

        logger.info(
            "Detected %d/%d boxes, %d marked, layout_ok=%s",
            len(boxes), len(layout), sum(m.is_marked for m in marks), layout_ok,
        )
        found = len(layout) if fitted is not None else len(boxes)
        return PageResult(marks, len(layout), found, layout_ok, warnings, gray)

    def extract_oriented(self, pil_image: Image.Image, layout: list[dict]) -> PageResult:
        """`extract`, correcting a page fed upside down or sideways.

        The page is read as it is (portrait) or turned upright (landscape).
        Only if the box grid does not match is the opposite orientation tried.
        A wrong orientation can never match by accident: the box columns would
        sit on the left of each candidate and fall into the ignored left
        column, so the box count comes out wrong.
        """
        first, second = (0, 180) if pil_image.height >= pil_image.width else (90, 270)
        rotate = lambda deg: pil_image.rotate(deg, expand=True, fillcolor="white") if deg else pil_image  # noqa: E731
        result = self.extract(rotate(first), layout)
        if result.layout_ok:
            if first:
                result.warnings.append(f"Page was scanned sideways; turned by {first} degrees")
            return result
        retry = self.extract(rotate(second), layout)
        if retry.layout_ok:
            retry.warnings.append(f"Page was scanned upside down / sideways; turned by {second} degrees")
            logger.info("Corrected page orientation by %d degrees", second)
            return retry
        return result

    def process_file(self, path: str | Path, layout: list[dict]) -> list[PageResult]:
        """Process every page of a scanned file (PDF or image)."""
        return [self.extract_oriented(img, layout) for img in self.render_pages(path)]

    # -------------------------------------------------------------- preview
    @classmethod
    def render_raw_preview(cls, path: str | Path, dest: Path, max_width: int = 1400) -> bool:
        """Save the first page as it was scanned (no marks read).  False if it cannot be rendered."""
        pages = cls.render_pages(path)
        if not pages:
            return False
        page = pages[0].convert("RGB")
        if page.width > max_width:
            page = page.resize((max_width, int(page.height * max_width / page.width)))
        dest.parent.mkdir(parents=True, exist_ok=True)
        page.save(dest, format="PNG")
        return True

    @staticmethod
    def render_preview(result: PageResult, dest: Path, max_width: int = 1400) -> None:
        """Save an annotated PNG: green = counted mark, orange = unclear mark that
        is counted, red = invalid (more boxes touched than allowed), grey = empty."""
        if result.image is None:
            return
        canvas = cv2.cvtColor(result.image, cv2.COLOR_GRAY2BGR)
        for mark in result.marks:
            if mark.box is None:
                continue
            b = mark.box
            if mark.void_reason:
                colour = (40, 40, 220)  # BGR red: invalid, too many boxes touched for the post
            elif mark.cancelled:
                colour = (200, 60, 160)  # BGR purple: scribbled out by the voter, not counted
            elif mark.is_marked and mark.unclear:
                colour = (0, 140, 255)  # BGR orange: unclear mark, counted
            else:
                colour = (40, 170, 40) if mark.is_marked else (160, 160, 160)
            cv2.rectangle(canvas, (b.x - 4, b.y - 4), (b.x + b.w + 4, b.y + b.h + 4), colour, 3)
            if mark.is_marked or mark.cancelled:
                label = "INVALID" if mark.void_reason else "CANCELLED" if mark.cancelled else (
                    mark.kind.upper() if mark.unclear else f"{mark.confidence:.2f}")
                cv2.putText(
                    canvas, label, (b.x, max(b.y - 8, 12)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, colour, 1, cv2.LINE_AA,
                )
        h, w = canvas.shape[:2]
        if w > max_width:
            scale = max_width / w
            canvas = cv2.resize(canvas, (max_width, int(h * scale)), interpolation=cv2.INTER_AREA)
        dest.parent.mkdir(parents=True, exist_ok=True)
        ok, encoded = cv2.imencode(".png", canvas)
        if ok:
            dest.write_bytes(encoded.tobytes())


ocr_service = OCRService()
