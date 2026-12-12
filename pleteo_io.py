"""
Pleteo file helpers — fast, and verified to return exactly what the old code did.

Pure pandas: no Streamlit import (importing Streamlit from a utility module is
what crashed the app at start-up earlier, so it stays out of here on purpose).

read_pleteo_xlsx(raw, wanted)
    Reads ONLY the wanted columns of an .xlsx in a single pass, trying three
    readers in order and moving on automatically if one cannot handle the file:

      1. "calamine, lean"  — the Rust calamine reader, streaming row by row and
         keeping just the wanted columns, then handing them to pandas' own
         parser (the very one pd.read_excel uses), so type and blank handling is
         identical. Fast AND light on memory. Used only when every kept cell is
         plain text and the sheet starts at A1.
      2. "calamine"        — pandas' standard calamine reader. Same speed, but it
         builds Python objects for every column of the sheet, so its memory peak
         is higher. Used for anything the lean reader declines (numbers, dates...).
      3. "openpyxl"        — the original reader, always available.

    The old code also opened the workbook twice (once just to list the headers);
    that second open is gone for every reader.

parse_last_event(series)
    Turns the Pleteo "Last Event" text ("2026-05-01 03:45 PM") into datetimes.
    pandas cannot infer a format for values like "03:45 PM", so the old call fell
    back to parsing every value one by one (about 4 s for 125k rows). A vectorised
    fast path is used instead — but ONLY when every value has exactly that shape
    AND is strictly valid (a real calendar date, hour 01-12, minute 00-59). For
    such values every pandas parsing route gives the same datetime, so the result
    is identical. If any value is anything else (a different export format, a
    stray or invalid value) the original pd.to_datetime(..., errors="coerce")
    call runs unchanged on the whole column, so behaviour can only ever be the
    same as before, just faster when the data is clean.
"""

import importlib.util
import io

import pandas as pd

# Counters so the behaviour can be checked in tests / diagnostics.
STATS = {"fast_dates": 0, "reference_dates": 0}

_SHAPE_RE    = r"\d{4}-\d{2}-\d{2} \d{2}:\d{2} (?:AM|PM)"
_NULL_LIKE   = {"", "nan", "nat", "none", "<na>"}
_SAFE_MIN    = pd.Timestamp("1700-01-01")     # keep the arithmetic inside the
_SAFE_MAX    = pd.Timestamp("2200-01-01")     # nanosecond-safe date range


# ── Excel reading ─────────────────────────────────────────────────────────────

class _NotLean(Exception):
    """The lean reader declines this file; the next reader will handle it."""


def _read_calamine_lean(raw: bytes, want: set) -> pd.DataFrame:
    """Stream the sheet row by row, keep only wanted text columns, parse with pandas."""
    from pandas.io.parsers import TextParser          # the parser pd.read_excel itself uses
    from python_calamine import CalamineWorkbook

    sheet = CalamineWorkbook.from_filelike(io.BytesIO(raw)).get_sheet_by_index(0)
    if tuple(sheet.start) != (0, 0):
        raise _NotLean("sheet does not start at A1")

    rows   = sheet.iter_rows()
    header = next(rows)
    keep   = [i for i, h in enumerate(header) if str(h).strip() in want]
    if not keep:
        raise _NotLean("none of the wanted columns found")
    if len({str(header[i]) for i in keep}) != len(keep):
        # pandas renames identical headers ("Tags", "Tags.1") and then keeps only the
        # first; replicating that is not worth the risk — let pandas read this file.
        raise _NotLean("duplicate wanted header names")

    data = [[header[i] for i in keep]]
    for row in rows:
        cells = [row[i] for i in keep]
        for cell in cells:
            if type(cell) is not str:       # number / date / bool / None -> let pandas convert it
                raise _NotLean("non-text cell")
        data.append(cells)
    return TextParser(data, header=0, skip_blank_lines=False).read(nrows=None)


def read_pleteo_xlsx(raw: bytes, wanted) -> pd.DataFrame:
    """
    Read only `wanted` columns (matched after stripping whitespace) from an .xlsx.
    Returns the DataFrame; `df.attrs["pleteo_reader"]` records which reader ran.
    """
    want = set(wanted)
    use  = lambda col: str(col).strip() in want      # one pass: no separate header read

    has_calamine = importlib.util.find_spec("python_calamine") is not None
    readers = []
    if has_calamine:
        readers.append(("calamine-lean", lambda: _read_calamine_lean(raw, want)))
        readers.append(("calamine",      lambda: pd.read_excel(io.BytesIO(raw), engine="calamine", usecols=use)))
    readers.append(("openpyxl",          lambda: pd.read_excel(io.BytesIO(raw), engine="openpyxl", usecols=use)))

    last_error = None
    for name, read in readers:
        try:
            df = read()
            df.attrs["pleteo_reader"] = name
            return df
        except Exception as exc:            # try the next reader before giving up
            last_error = exc
    raise last_error


# ── "Last Event" parsing ──────────────────────────────────────────────────────

def _reference_parse(cleaned: pd.Series) -> pd.Series:
    """Exactly what the loaders have always done."""
    STATS["reference_dates"] += 1
    return pd.to_datetime(cleaned, errors="coerce")


def parse_last_event(series: pd.Series) -> pd.Series:
    """Datetimes identical to pd.to_datetime(series.astype(str).str.strip(), errors='coerce')."""
    cleaned = series.astype(str).str.strip()
    try:
        null_like = cleaned.isna() | cleaned.str.lower().isin(_NULL_LIKE)
        body = cleaned[~null_like]
        if body.empty:
            return _reference_parse(cleaned)

        # Gate 1: every real value has exactly the expected shape.
        if not body.str.fullmatch(_SHAPE_RE).all():
            return _reference_parse(cleaned)

        # Gate 2: every value is strictly valid. Valid values parse to the same
        # datetime on every pandas route; an invalid one (month 13, Feb 30, hour 00
        # or 13, minute 60...) is handled differently by the lenient and strict
        # parsers, so any such value sends the whole column to the original call.
        day    = pd.to_datetime(body.str.slice(0, 10), format="%Y-%m-%d", errors="coerce")
        hour12 = pd.to_numeric(body.str.slice(11, 13))
        minute = pd.to_numeric(body.str.slice(14, 16))
        is_pm  = body.str.slice(17, 19) == "PM"

        valid = day.notna() & hour12.between(1, 12) & minute.between(0, 59)
        if not valid.all():
            return _reference_parse(cleaned)

        # Gate 3: stay inside the nanosecond-safe date range.
        if day.min() < _SAFE_MIN or day.max() > _SAFE_MAX:
            return _reference_parse(cleaned)

        hour24  = (hour12 % 12) + 12 * is_pm.astype(int)
        parsed  = day + pd.to_timedelta(hour24 * 60 + minute, unit="m")

        # Same resolution pandas gives the reference result (datetime64[us] on pandas 3).
        dtype   = pd.to_datetime(body.iloc[:1], errors="coerce").dtype
        result  = parsed.astype(dtype).reindex(cleaned.index)
        STATS["fast_dates"] += 1
        return result
    except Exception:
        return _reference_parse(cleaned)
