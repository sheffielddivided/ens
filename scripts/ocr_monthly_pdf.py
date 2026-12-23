#!/usr/bin/env python3
"""OCR fallback for monthly PDF reports published as page images.

From November 2026 ENS has published reports whose pages are pictures without a
text layer, so pdfplumber finds nothing. The pictures are clean, lossless
renderings of the usual ruled table: we locate the cells from the ruling, then

* read numbers by comparing each glyph with known glyph pictures
  (``ocr_glyphs.json``). The renderer draws a digit the same way every time, so
  this is far more reliable here than general OCR, which confuses 5 and 9 at
  this size. A glyph that is not a close, unambiguous match is refused.
* read row and column labels with Tesseract (a system package,
  ``apt-get install tesseract-ocr``); field names must already be known.

Nothing is accepted on trust: the report's own redundancy (month in the header,
totals, daily averages, year-to-date) must add up. Any mismatch raises
``SourceFormatError`` and the month is left out.
"""

from __future__ import annotations

import calendar
import os
import re
import shutil
import subprocess
import sys
from functools import lru_cache
from io import BytesIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import common as C  # noqa: E402
import monthly_common as M  # noqa: E402

GLYPHS_PATH = Path(__file__).resolve().parent / "ocr_glyphs.json"

_LINE_DARK = 170     # ruling is darker than this; cell background is ~221
_INK_DARK = 80       # glyph cores are darker than this (separates neighbours)
_MIN_CELL = 12       # px; smaller gaps are the space between double rules
_N_COLS = 6          # Field, Monthly, Daily, Daily prev., Daily last yr, YTD
_NORM = (9, 13)      # glyphs are compared at this size
_MAX_DIST = 32.0     # mean grey-level difference allowed for a glyph match
_MIN_RATIO = 1.8     # the runner-up character must be this much worse
_NUMBER_RE = re.compile(r"-?\d{1,3}(,\d{3})*\.\d|-")


def _spans(is_line: list[bool]) -> list[tuple[int, int]]:
    """Stretches between ruling lines that are large enough to be cells."""
    out, start = [], None
    for i, line in enumerate([*is_line, True]):
        if not line and start is None:
            start = i
        elif line and start is not None:
            if i - start >= _MIN_CELL:
                out.append((start, i))
            start = None
    return out


def _read_label(img) -> str:
    """Read a text cell with Tesseract."""
    from PIL import Image, ImageOps

    big = img.resize((img.width * 3, img.height * 3), Image.LANCZOS)
    buf = BytesIO()
    ImageOps.expand(big, border=30, fill=221).save(buf, format="PNG")
    res = subprocess.run(
        ["tesseract", "stdin", "stdout", "-l", "eng", "--dpi", "300", "--psm", "6"],
        input=buf.getvalue(), capture_output=True, check=True, timeout=60,
        env={**os.environ, "OMP_THREAD_LIMIT": "1"})   # tiny images: threads only slow it
    return " ".join(res.stdout.decode("utf-8").split())


def _segment(cell) -> list[tuple[int, int, bytes]]:
    """Split a cell into glyph pictures (width, height, grey pixels)."""
    mask = cell.point(lambda v: 255 if v < _INK_DARK else 0)
    px = mask.load()
    ink = [any(px[x, y] for y in range(mask.height)) for x in range(mask.width)]
    out, start = [], None
    for x, on in enumerate([*ink, False]):
        if on and start is None:
            start = x
        elif not on and start is not None:
            _, top, _, bottom = mask.crop((start, 0, x, mask.height)).getbbox()
            glyph = cell.crop((start, top, x, bottom))
            out.append((glyph.width, glyph.height, glyph.tobytes()))
            start = None
    return out


def _normalise(w: int, h: int, px: bytes) -> bytes:
    from PIL import Image

    return Image.frombytes("L", (w, h), px).resize(_NORM, Image.BILINEAR).tobytes()


@lru_cache(maxsize=1)
def _templates() -> list[tuple[str, int, int, bytes]]:
    return [(char, w, h, _normalise(w, h, bytes.fromhex(px)))
            for char, items in C.read_json(GLYPHS_PATH)["glyphs"].items()
            for w, h, px in items]


def _distance(a: bytes, b: bytes) -> float:
    """Mean grey-level difference at the best alignment within one pixel."""
    w, h = _NORM
    best = 255.0
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            pairs = [(a[y * w + x], b[(y + dy) * w + x + dx])
                     for y in range(max(0, -dy), min(h, h - dy))
                     for x in range(max(0, -dx), min(w, w - dx))]
            best = min(best, sum(abs(p - q) for p, q in pairs) / len(pairs))
    return best


def _match(glyph: tuple[int, int, bytes], where: str, *, first: bool) -> str:
    """Identify one glyph, tolerating the scale differences between reports."""
    w, h, px = glyph
    norm = _normalise(w, h, px)
    best: dict[str, float] = {}
    for char, tw, th, tpx in _templates():
        # At this size "-" and "." look alike, but only "-" can start a number.
        if char in (".,") if first else char == "-":
            continue
        if abs(w - tw) <= 1 + tw * 0.2 and abs(h - th) <= 1 + th * 0.2:
            dist = _distance(norm, tpx)
            best[char] = min(dist, best.get(char, dist))
    ranked = sorted((d, c) for c, d in best.items())
    if (not ranked or ranked[0][0] > _MAX_DIST
            or (len(ranked) > 1 and ranked[1][0] < ranked[0][0] * _MIN_RATIO)):
        raise C.SourceFormatError(
            f"{where}: unrecognised {w}x{h} glyph (closest: {ranked[:2]})")
    return ranked[0][1]


def _read_number(cell, where: str) -> str:
    """Read a data cell: '' (blank), '-' (no value) or a number."""
    text = "".join(_match(g, where, first=i == 0)
                   for i, g in enumerate(_segment(cell)))
    if text and not _NUMBER_RE.fullmatch(text):
        raise C.SourceFormatError(f"{where}: '{text}' is not a number")
    return text


def _page_rows(img):
    """Lazily read one page image as table rows (first ``_N_COLS`` columns)."""
    img = img.convert("L")
    px = img.load()
    w, h = img.size
    # The table's left border: first column that is dark for most of the table.
    left = next((x for x in range(w // 4)
                 if sum(px[x, y] < _LINE_DARK for y in range(h)) > h * 0.4), None)
    if left is None:
        raise C.SourceFormatError("no ruled table found in page image")
    probe = range(left + 6, left + 66)           # inside the field-name column
    for top, bottom in _spans([all(px[x, y] < _LINE_DARK for x in probe) for y in range(h)]):
        ys = range(top + 2, bottom - 2)
        cols = _spans([all(px[x, y] < _LINE_DARK for y in ys) for x in range(left, w)])
        cells = [img.crop((left + a + 1, top + 1, left + b - 1, bottom - 1))
                 for a, b in cols[:_N_COLS]]
        if not cells:
            continue
        label = _read_label(cells[0])
        if len(cells) < _N_COLS - 1:    # titles, spacers and notes
            if label:
                yield [label]
            continue
        is_header = not label or label.lower() == "field" or M._monthly_measure(label)
        if not is_header:
            yield [label] + [_read_number(c, f"row '{label}'") for c in cells[1:]]
        else:
            yield [label] + [_read_label(c) for c in cells[1:]]


def _check_blocks(rows: list[list[str]], year: int, month: int,
                  known_fields: set[str]) -> None:
    """Require the report's internal redundancy to confirm the OCR readings."""
    tag = f"{year}-{month:02d} OCR"
    days = calendar.monthrange(year, month)[1]
    expected = f"{calendar.month_name[month]} {year}".lower()
    starts = [i for i, r in enumerate(rows) if M._monthly_measure(r[0])]
    found = [M._monthly_measure(rows[i][0]) for i in starts]
    if sorted(found) != sorted(C.CORE_MEASURES):
        raise C.SourceFormatError(f"{tag}: expected one oil/gas/water block each, got {found}")
    for i, measure in zip(starts, found):
        if rows[i][1].lower() != expected:
            raise C.SourceFormatError(
                f"{tag}: {measure} block is headed '{rows[i][1]}', expected '{expected}'")
        data: dict[str, list[float]] = {}
        total = None
        for row in rows[i + 2:]:
            # Titles and page margins; a field row must never be lost this way.
            if len(row) == 1 and C.normalize_field(row[0]) not in known_fields | {"total"}:
                continue
            if len(row) != _N_COLS:
                raise C.SourceFormatError(f"{tag}: {measure} row has {len(row)} cells: {row}")
            values = [C.parse_number(c) or 0.0 for c in row[1:]]
            if C.is_total_label(row[0]):
                total = values
                break
            slug = C.normalize_field(row[0])
            if slug not in known_fields or slug in data:
                raise C.SourceFormatError(f"{tag}: unknown or repeated field '{row[0]}'")
            data[slug] = values
        if total is None or not data:
            raise C.SourceFormatError(f"{tag}: {measure} block has no Total row")
        for slug, (monthly, daily, _, _, ytd) in [*data.items(), ("total", total)]:
            if abs(monthly / days - daily) > 0.06:
                raise C.SourceFormatError(
                    f"{tag}: {measure} {slug}: {monthly} does not match daily average {daily}")
            if monthly > ytd + 0.11 or (month == 1 and abs(monthly - ytd) > 0.11):
                raise C.SourceFormatError(
                    f"{tag}: {measure} {slug}: {monthly} does not match year-to-date {ytd}")
        # Each figure is rounded to 0.1; 0.5 leaves room for accumulated rounding.
        for col, name in ((0, "monthly"), (4, "year-to-date")):
            diff = sum(v[col] for v in data.values()) - total[col]
            if abs(diff) > 0.5:
                raise C.SourceFormatError(
                    f"{tag}: {measure} {name} figures differ from the total by {diff:+.1f}")


def is_image_only(path: Path) -> bool:
    """True when the PDF's first page is a picture without any text."""
    import pdfplumber

    with pdfplumber.open(str(path)) as pdf:
        return bool(pdf.pages) and not pdf.pages[0].chars and bool(pdf.pages[0].images)


def _page_images(path: Path):
    """Yield each full-page picture at its native resolution."""
    import pypdfium2
    import pypdfium2.raw as pdfium_c

    pdf = pypdfium2.PdfDocument(str(path))
    try:
        for i in range(len(pdf)):
            images = list(pdf[i].get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE]))
            if len(images) != 1:
                raise C.SourceFormatError(
                    f"{path.name}: page {i + 1} has {len(images)} images, expected 1")
            yield images[0].get_bitmap().to_pil()
    finally:
        pdf.close()


def ocr_rows(path: Path, year: int, month: int) -> list[list[str]]:
    """Read an image-only report into verified table rows."""
    if shutil.which("tesseract") is None:
        raise C.SourceFormatError(
            f"{year}-{month:02d}: {path.name} is an image-only PDF and needs "
            "Tesseract -- install it (apt-get install tesseract-ocr)")
    known = set((C.read_json(C.FIELDS_PATH) or {}).get("fields", {}))
    rows: list[list[str]] = []
    for row in (row for img in _page_images(path) for row in _page_rows(img)):
        # The national "Use of produced gas" table follows the field blocks and
        # is not part of the dataset, so reading stops there.
        if M._is_block_boundary(row[0]) and not M._monthly_measure(row[0]):
            break
        rows.append(row)
    _check_blocks(rows, year, month, known)
    return rows
