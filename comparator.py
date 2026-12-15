"""
Smartflow Comparator — Processor
Logic for comparing Smartflow downloads against Pleteo exports.
"""

import io
import re
from datetime import datetime

import numpy as np
import pandas as pd
from dateutil.relativedelta import relativedelta

from pleteo_io import parse_last_event, read_pleteo_xlsx

# Only load the columns we actually need — reduces memory by ~60%
_SF_COLS = ["Case ID", "No. ofMachines", "Last Event", "Country",
            "Organization Name", "Case Status", "Products", "Website"]
_PL_COLS = ["External Case ID", "Last Event", "Investigation Status",
            "Case Investigators", "Tags"]


# ── Parsing helpers ───────────────────────────────────────────────────────────

def _parse_machines(val):
    """Parse comma-formatted machine count string to int. Returns None on failure."""
    try:
        return int(str(val).replace(",", "").strip())
    except (ValueError, TypeError):
        return None


# Optional Smartflow column: number of events on the case. It is NOT part of
# _SF_COLS — a caller asks for it with load_smartflow(..., extra_cols=(EVENTS_COL,)),
# so pages that do not ask (the Tekla pages) load exactly what they always did.
EVENTS_COL = "No. ofEvents"


def parse_event_counts(series):
    """
    Parse event-count text ("93,265", "812", " 4 ") into a nullable Int64 column.
    Accepted: plain digits, or digits with correctly placed thousands commas
    ("1,234,567"), optionally ending in ".0" (a number that went through a float).
    Anything else — blank, text, negative, fractional, "1,2,3", absurdly large —
    becomes <NA>: a malformed value is left blank, never guessed or rounded.
    """
    txt = series.astype("string").str.strip()
    shape = txt.str.fullmatch(r"\d+(\.0+)?|\d{1,3}(,\d{3})+(\.0+)?").fillna(False).astype(bool)
    num = pd.to_numeric(
        txt.str.replace(",", "", regex=False).where(shape), errors="coerce"
    ).astype("float64")
    valid = np.isfinite(num) & (num <= 2 ** 53)
    return pd.Series(np.where(valid, num, np.nan), index=series.index).astype("Int64")


# ── Loaders ───────────────────────────────────────────────────────────────────

def load_smartflow(src, extra_cols=()):
    """
    Load and prune Smartflow CSV. Accepts raw bytes or a file-like object.

    `extra_cols` names OPTIONAL columns to keep when the file has them. When the
    event-count column is kept, a numeric `_events` column is added next to the
    other computed columns. With the default (no extras) the result is exactly
    what this function always returned.
    """
    raw = src if isinstance(src, (bytes, bytearray)) else src.read()
    avail = pd.read_csv(io.BytesIO(raw), nrows=0).columns.str.strip().tolist()
    cols  = [c for c in list(_SF_COLS) + [c for c in extra_cols if c not in _SF_COLS]
             if c in avail]
    dtypes = {c: "category" for c in ["Country", "Case Status"] if c in cols}
    df = pd.read_csv(
        io.BytesIO(raw), usecols=cols,
        dtype=dtypes, low_memory=False,
    )
    df.columns = [c.strip() for c in df.columns]

    required = {"Case ID", "No. ofMachines", "Last Event", "Country"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"Smartflow file is missing columns: {missing}")

    df["_machines"]   = df["No. ofMachines"].apply(_parse_machines)
    df["_last_event"] = pd.to_datetime(
        df["Last Event"].astype(str).str.strip(), format="%d-%b-%y", errors="coerce"
    )
    df["_case_id"]  = df["Case ID"].astype(str).str.strip()
    df["_country"]  = df["Country"].astype(str).str.strip().astype("category")
    if EVENTS_COL in df.columns:                       # only when asked for AND present
        df["_events"] = parse_event_counts(df[EVENTS_COL])
    return df


def load_pleteo(src, file_name: str = ""):
    """Load and prune Pleteo file. Accepts raw bytes or a file-like object."""
    if isinstance(src, (bytes, bytearray)):
        raw  = src
        name = file_name.lower()
    else:
        raw  = src.read()
        name = getattr(src, "name", file_name).lower()
    if name.endswith(".csv"):
        avail = pd.read_csv(io.BytesIO(raw), nrows=0).columns.str.strip().tolist()
        cols  = [c for c in _PL_COLS if c in avail]
        dtypes = {c: "category" for c in ["Investigation Status"] if c in cols}
        df    = pd.read_csv(io.BytesIO(raw), usecols=cols, dtype=dtypes)
        df.attrs["pleteo_reader"] = "csv"
    elif name.endswith((".xlsx", ".xls")):
        # One pass, fast reader when available (see pleteo_io.py); same columns as before.
        df = read_pleteo_xlsx(raw, _PL_COLS)
        if "Investigation Status" in df.columns:
            df["Investigation Status"] = df["Investigation Status"].astype("category")
    else:
        raise ValueError("Unsupported Pleteo file type.")

    df.columns = [c.strip() for c in df.columns]

    required = {"External Case ID", "Last Event"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"Pleteo file is missing columns: {missing}")

    df["_case_id"]    = df["External Case ID"].astype(str).str.strip()
    df["_last_event"] = parse_last_event(df["Last Event"])

    machines_col = next(
        (c for c in df.columns if "total machines" in c.lower()), None
    )
    df["_machines"] = (
        pd.to_numeric(df[machines_col], errors="coerce")
        if machines_col else None
    )

    # Investigation Status — normalise: empty string → NaN
    if "Investigation Status" in df.columns:
        df["_inv_status"] = df["Investigation Status"].astype(str).str.strip()
        df["_inv_status"] = df["_inv_status"].replace({"nan": None, "": None})
    else:
        df["_inv_status"] = None

    # Case Investigators — normalise
    if "Case Investigators" in df.columns:
        df["_investigator"] = df["Case Investigators"].astype(str).str.strip()
        df["_investigator"] = df["_investigator"].replace({"nan": None, "": None})
    else:
        df["_investigator"] = None

    # Tags — keep raw string for tag filtering
    if "Tags" in df.columns:
        df["_tags"] = df["Tags"].astype(str).str.strip().replace({"nan": None, "": None})
    else:
        df["_tags"] = None

    return df


# ── Country reports ───────────────────────────────────────────────────────────

def smartflow_country_dist(sf_df):
    """Return {country: count} from Smartflow _country column."""
    counts = sf_df["_country"].value_counts()
    return counts[counts.index != "nan"].to_dict()


def pleteo_country_dist(pl_df, known_countries):
    """Return {country: count} from Pleteo Tags column."""
    lm = {c.lower(): c for c in known_countries}
    counts = {}
    for val in pl_df.get("Tags", []):
        tags = [t.strip() for t in str(val).split(",") if t.strip()] if pd.notna(val) else []
        seen = set()
        for t in tags:
            c = lm.get(t.lower())
            if c and c not in seen:
                counts[c] = counts.get(c, 0) + 1
                seen.add(c)
    return dict(sorted(counts.items(), key=lambda x: -x[1]))


# ── Pleteo Status Report ──────────────────────────────────────────────────────

def pleteo_status_report(pl_df):
    """
    Summarise Investigation Status and Case Investigator presence in the
    Pleteo file. Returns a dict with:
        status_counts       dict  {status_label: count}  (None → 'No Status')
        investigator_counts dict  {investigator_name: count}
        cases_with_status   int
        cases_with_inv      int
    """
    # Status distribution
    status_series = pl_df["_inv_status"].copy()
    status_series = status_series.fillna("No Status")
    status_counts = status_series.value_counts().to_dict()

    # Investigator distribution
    inv_series = pl_df["_investigator"].dropna()
    investigator_counts = inv_series.value_counts().to_dict()

    return {
        "status_counts":     status_counts,
        "investigator_counts": investigator_counts,
        "cases_with_status": int((pl_df["_inv_status"].notna()).sum()),
        "cases_with_inv":    int((pl_df["_investigator"].notna()).sum()),
    }


def outdated_status_report(outd_df, pl_df):
    """
    For the outdated cases pool specifically, return the Investigation Status
    distribution as found in the Pleteo file.
    Returns a dict: {status_label: count}
    """
    pl_lookup = (
        pl_df[["_case_id", "_inv_status", "_investigator"]]
        .drop_duplicates("_case_id")
        .set_index("_case_id")
    )
    statuses = outd_df["_case_id"].map(pl_lookup["_inv_status"]).fillna("No Status")
    return statuses.value_counts().to_dict()



# ── Website-based category classification ─────────────────────────────────────

import re as _re


def classify_website(url: str) -> str:
    """
    Classify a website URL into a case category based on the domain.
    Returns: 'Educational', 'Government', 'Non-Profit / Org', or 'Commercial'.
    """
    u = str(url).lower().strip()
    if _re.search(r"\.edu(\.|/|$)", u): return "Educational"
    if _re.search(r"\.ac\.",          u): return "Educational"
    if _re.search(r"\.gov(\.|/|$)", u): return "Government"
    if _re.search(r"\.gob(\.|/|$)", u): return "Government"
    if _re.search(r"\.mil(\.|/|$)", u): return "Government"
    if _re.search(r"\.org(\.|/|$)", u): return "Non-Profit / Org"
    return "Commercial"


def apply_website_filters(pool_df, exclude_edu: bool, exclude_gov: bool, exclude_npo: bool):
    """
    Exclude cases from pool_df whose Smartflow Website domain matches the
    selected categories. Operates on the 'Website' column when present.
    Returns filtered DataFrame.
    """
    if not (exclude_edu or exclude_gov or exclude_npo):
        return pool_df
    if "Website" not in pool_df.columns:
        return pool_df
    cats = pool_df["Website"].apply(classify_website)
    mask = pd.Series(True, index=pool_df.index)
    if exclude_edu: mask &= cats != "Educational"
    if exclude_gov: mask &= cats != "Government"
    if exclude_npo: mask &= cats != "Non-Profit / Org"
    return pool_df[mask].reset_index(drop=True)


# ── Core comparison ───────────────────────────────────────────────────────────

def find_difference_cases(sf_df, pl_df):
    """
    Cases that exist in Smartflow but NOT in Pleteo.
    Difference cases have no Investigation Status or Investigator by definition.
    Returns a DataFrame of Smartflow rows.
    """
    pleteo_ids = set(pl_df["_case_id"].dropna())
    mask = ~sf_df["_case_id"].isin(pleteo_ids)
    return sf_df[mask].copy().reset_index(drop=True)


def find_outdated_cases(sf_df, pl_df):
    """
    Cases that exist in BOTH files where Smartflow Last Event > Pleteo Last Event.
    Enriched with Pleteo's Last Event, Investigation Status, and Investigator.
    """
    pl_lookup = (
        pl_df[["_case_id", "_last_event", "_inv_status", "_investigator", "_tags"]]
        .dropna(subset=["_case_id"])
        .drop_duplicates("_case_id")
        .set_index("_case_id")
    )

    common = sf_df[sf_df["_case_id"].isin(pl_lookup.index)].copy()
    common["_pleteo_last_event"] = common["_case_id"].map(pl_lookup["_last_event"])
    common["_inv_status"]        = common["_case_id"].map(pl_lookup["_inv_status"])
    common["_investigator"]      = common["_case_id"].map(pl_lookup["_investigator"])
    common["_tags"]              = common["_case_id"].map(pl_lookup["_tags"])

    # Pandas 3.0+ requires both sides to be datetime64 before comparison
    sf_last = pd.to_datetime(common["_last_event"], errors="coerce")
    pl_last = pd.to_datetime(common["_pleteo_last_event"], errors="coerce")
    mask = sf_last.notna() & pl_last.notna() & (sf_last > pl_last)
    return common[mask].copy().reset_index(drop=True)


def filter_outdated_by_status(outd_df, include_statuses):
    """
    Filter the outdated pool to the selected statuses only.
    'No Status' is treated as a regular selectable option (not auto-included).
    Pass None or empty list to include ALL cases with no filtering.
    """
    if not include_statuses:
        return outd_df.copy()

    inc_set = set(include_statuses)
    include_no_status = "No Status" in inc_set

    mask = outd_df["_inv_status"].isin(inc_set - {"No Status"})
    if include_no_status:
        mask = mask | outd_df["_inv_status"].isna()

    return outd_df[mask].copy().reset_index(drop=True)


def extract_tags_from_outdated(outd_df):
    """Return sorted list of all unique tags present in the outdated pool."""
    tags = set()
    for val in outd_df["_tags"].dropna():
        for t in [t.strip() for t in str(val).split(",") if t.strip()]:
            tags.add(t)
    return sorted(tags)


def filter_outdated_by_tags(outd_df, include_tags, exclude_tags):
    """
    Filter the outdated pool by Pleteo tags.
    include_tags: if non-empty, case must have AT LEAST ONE of these tags.
    exclude_tags: if non-empty, case must have NONE of these tags.
    Both filters can be applied simultaneously.
    Cases with no tags are included unless they fail the include filter.
    """
    def _parse(val):
        if pd.isna(val) or str(val).strip() in ("", "None"):
            return set()
        return {t.strip() for t in str(val).split(",") if t.strip()}

    result = outd_df.copy()

    if include_tags:
        inc_set = set(include_tags)
        result = result[result["_tags"].apply(
            lambda v: bool(_parse(v) & inc_set)
        )]

    if exclude_tags:
        exc_set = set(exclude_tags)
        result = result[result["_tags"].apply(
            lambda v: not bool(_parse(v) & exc_set)
        )]

    return result.reset_index(drop=True)


# ── History validation ────────────────────────────────────────────────────────

def validate_comparator_history(case_ids, history_dfs, expiration_months, today):
    """
    Return a dict: case_id → {batch_numbers, stored_at, times_stored}
    Only cases stored within the expiration window are flagged.
    """
    cutoff = today - relativedelta(months=int(expiration_months))
    result = {}

    for batch in history_dfs:
        stored_at = batch.get("stored_at") or batch.get("confirmed_at")
        if stored_at is None or stored_at < cutoff:
            continue
        col = next(
            (c for c in ["Case ID", "case_id", "_case_id"] if c in batch["df"].columns),
            None,
        )
        if col is None:
            continue
        for eid in batch["df"][col].dropna().astype(str):
            if eid in case_ids:
                result.setdefault(eid, []).append(batch)

    summary = {}
    for eid, matched in result.items():
        def _ts(b):
            return b.get("stored_at") or b.get("confirmed_at") or datetime.min
        latest = max(matched, key=_ts)
        summary[eid] = {
            "batch_numbers": sorted({b["number"] for b in matched}),
            "latest_batch":  latest["number"],
            "stored_at":     _ts(latest),
            "times_stored":  len(matched),
        }
    return summary


# ── Output builder ────────────────────────────────────────────────────────────

OUTPUT_COLS = [
    "Case ID", "Organization Name", "Country",
    "No. ofMachines", "Last Event", "Case Status", "Products",
]


def build_output(sf_df, selected_ids):
    """Build the final output DataFrame from a set of selected Case IDs."""
    out = sf_df[sf_df["_case_id"].isin(selected_ids)].copy()
    keep = [c for c in OUTPUT_COLS if c in out.columns]
    return out[keep].reset_index(drop=True)


def select_by_country_distribution(sf_df, country_alloc):
    """
    Given {country: n_cases}, return a set of Case IDs picking up to
    n_cases per country sorted by Last Event descending.
    """
    selected = set()
    for country, n in country_alloc.items():
        pool = sf_df[sf_df["_country"] == country].copy()
        pool = pool.sort_values("_last_event", ascending=False)
        ids  = pool["_case_id"].head(int(n)).tolist()
        selected.update(ids)
    return selected


# ── Case Type (machine-count class) ───────────────────────────────────────────
# Additive helpers used by the SketchUp pages only. Nothing above this line was
# changed, so the Tekla pages that import from this module behave as before.

def case_type_from_machines(value) -> str:
    """
    'HIGH' when the case has 3 or more machines, 'LOW' when it has 1 or 2.
    Returns '' (blank) for a missing, unparseable or zero/negative count —
    the rule defines no class for those, so none is invented.
    Handles thousands separators ("1,234") and float-typed values (3.0).
    """
    try:
        n = float(str(value).replace(",", "").strip())
    except (ValueError, TypeError):
        return ""
    if n != n:          # NaN
        return ""
    if n >= 3:
        return "HIGH"
    if n >= 1:
        return "LOW"
    return ""


def add_case_type_column(df, machines_col="No. ofMachines"):
    """
    Return a copy of `df` with a 'Case Type' column (HIGH / LOW) inserted
    immediately BEFORE `machines_col` — i.e. right after the Country column in
    both the Comparator and the Prioritizer output layouts.
    If the column already exists it is recomputed in place of the old one.
    If `machines_col` is absent the frame is returned unchanged.
    """
    out = df.copy()
    if machines_col not in out.columns:
        return out
    if "Case Type" in out.columns:
        out = out.drop(columns=["Case Type"])
    pos = out.columns.get_loc(machines_col)
    out.insert(pos, "Case Type", out[machines_col].map(case_type_from_machines))
    return out


# ── Output Configuration — one-pass filter pipeline ──────────────────────────

def _filter_tags_safe(df, include_tags, exclude_tags):
    """
    Same result as filter_outdated_by_tags (include, then exclude) but safe when
    a step leaves zero rows. The shared function returns a frame with NO columns
    when its exclude step runs on an already-empty frame, which then breaks any
    later df["_case_id"] lookup. Left untouched so the Tekla pages are unaffected.
    """
    if include_tags and len(df):
        df = filter_outdated_by_tags(df, include_tags, [])
    if exclude_tags and len(df):
        df = filter_outdated_by_tags(df, [], exclude_tags)
    return df


def apply_output_filters(
    sf_pool, diff_df, outd_df, focus,
    include_statuses=None, include_tags=None, exclude_tags=None,
    blacklist_ids=None, mach_min=None, mach_max=None,
    excl_edu=False, excl_gov=False, excl_npo=False,
):
    """
    Run the whole Output Configuration filter pass in one call.

    focus: "Difference" or "Outdated" (mutually exclusive, as in the UI).
    Order: focus pool -> [status -> tags, Outdated only] -> black list ->
           machine range -> website category.
    An empty include_statuses means "all statuses" (same as before).

    Returns (focused_pool, steps) where `steps` is a list of
    (label, n_cases) describing how many cases survived each stage.
    """
    steps = []

    if focus == "Difference":
        pool_ids = set(diff_df["_case_id"])
        steps.append(("Difference cases", len(pool_ids)))
    else:
        steps.append(("Outdated cases", len(outd_df)))
        outd = filter_outdated_by_status(outd_df, include_statuses)
        steps.append(("After status filter", len(outd)))
        outd = _filter_tags_safe(outd, include_tags or [], exclude_tags or [])
        steps.append(("After tag filter", len(outd)))
        pool_ids = set(outd["_case_id"])

    pool = sf_pool[sf_pool["_case_id"].isin(pool_ids)]
    steps.append(("In Smartflow pool", len(pool)))

    if blacklist_ids:
        pool = pool[~pool["_case_id"].isin(set(blacklist_ids))]
    steps.append(("After black list", len(pool)))

    if mach_min is not None and mach_max is not None:
        if mach_max < mach_min:
            pool = pool.iloc[0:0]
        elif mach_max == mach_min:
            pool = pool[pool["_machines"] == mach_min]
        else:
            pool = pool[(pool["_machines"] >= mach_min) & (pool["_machines"] <= mach_max)]
        steps.append((f"After machine filter ({mach_min}–{mach_max})", len(pool)))

    if excl_edu or excl_gov or excl_npo:
        pool = apply_website_filters(pool, excl_edu, excl_gov, excl_npo)
        steps.append(("After website filters", len(pool)))

    return pool.reset_index(drop=True), steps


# ── Case priority & event counts (SketchUp Comparator, Difference focus) ──────
# Additive again: nothing above this section was rewritten to make these work.
# With priority "last_event" every function here defers to the code the Comparator
# has always used, so the default picks are exactly what they were before.

PRIORITY_LAST_EVENT = "last_event"   # most recent Last Event first (the default)
PRIORITY_EVENTS     = "events"       # newest Last Event YEAR first; inside a year, most events first

DEFAULT_MIN_EVENTS = 10              # the page's starting threshold; None / 0 = "No limit"


def _check_priority(priority):
    if priority in (None, PRIORITY_LAST_EVENT, PRIORITY_EVENTS):
        return priority
    raise ValueError(f"Unknown priority {priority!r}; use 'last_event' or 'events'.")


def normalize_min_events(min_events):
    """
    The minimum-events threshold as an int, or None for "No limit".
    None and 0 both mean No limit. A negative or non-whole number is an error:
    it would silently filter something the caller did not ask for.
    """
    if min_events is None:
        return None
    if isinstance(min_events, bool):
        raise ValueError("min_events must be a whole number, not True/False.")
    try:
        as_float = float(min_events)
    except (TypeError, ValueError):
        raise ValueError(f"min_events must be a whole number, got {min_events!r}.") from None
    if as_float != as_float or as_float != int(as_float):      # NaN or fractional
        raise ValueError(f"min_events must be a whole number, got {min_events!r}.")
    n = int(as_float)
    if n < 0:
        raise ValueError(f"min_events cannot be negative, got {min_events!r}.")
    return n or None


def filter_min_events(df, min_events):
    """
    Keep the cases with at least `min_events` events (>=). None / 0 = No limit:
    the frame comes back untouched. A case whose count is unknown cannot be shown
    to meet a minimum, so it is dropped whenever a minimum is in force.
    """
    n = normalize_min_events(min_events)
    if n is None:
        return df
    if "_events" not in df.columns:
        raise ValueError("Event counts are not loaded - cannot apply a minimum number of events.")
    return df[(df["_events"] >= n).fillna(False).to_numpy(dtype=bool)]


def eligible_by_country(df, min_events):
    """{country: cases that meet the minimum} for every country present in `df`."""
    kept = filter_min_events(df, min_events)
    counts = kept["_country"].astype(str).value_counts()
    return {str(c): int(counts.get(str(c), 0)) for c in df["_country"].astype(str).unique()}


def _order_by_events(events, last_event):
    """
    Row positions ordered:
      1. Last Event YEAR, newest first (2026 before 2025 ...);
      2. inside a year, MOST EVENTS first;
      3. equal counts -> most recent Last Event date first;
      4. still equal -> original order.
    Missing counts / dates go last in their key. The position is the final key,
    so the order never depends on how a sort algorithm treats ties.
    """
    when = pd.to_datetime(last_event.reset_index(drop=True))
    keys = pd.DataFrame({
        "_y": when.dt.year,
        "_e": events.reset_index(drop=True),
        "_d": when,
        "_p": np.arange(len(events)),
    })
    return keys.sort_values(
        ["_y", "_e", "_d", "_p"], ascending=[False, False, False, True]
    )["_p"].to_numpy()


def _rank_by_events(df):
    """A Smartflow pool (with `_events` and `_last_event`) ordered best-first: year, then events."""
    if "_events" not in df.columns:
        raise ValueError("Event counts are not loaded - cannot prioritise by events.")
    return df.iloc[_order_by_events(df["_events"], df["_last_event"])]


def rank_pool(df, priority=PRIORITY_LAST_EVENT, min_events=None):
    """
    A Smartflow pool ordered best-first for `priority`, after dropping the cases
    below `min_events` (None / 0 = No limit, nothing dropped).
    """
    df = filter_min_events(df, min_events)
    if _check_priority(priority) == PRIORITY_EVENTS:
        return _rank_by_events(df)
    # Same call select_by_country_distribution and the original Refill use.
    return df.sort_values("_last_event", ascending=False)


def select_by_country_priority(sf_df, country_alloc, priority=PRIORITY_LAST_EVENT, min_events=None):
    """
    Like select_by_country_distribution — a set of Case IDs, up to n per country —
    but `priority` chooses how each country's pool is ranked before the cut:
      "last_event" (default) most recent Last Event first. This calls
                   select_by_country_distribution itself, so it cannot differ.
      "events"     newest Last Event year first, then most events, then most
                   recent Last Event date.
    `min_events` (None / 0 = No limit) removes the cases with fewer events BEFORE
    the cut, so a country with too few qualifying cases returns fewer than asked.
    """
    sf_df = filter_min_events(sf_df, min_events)
    if _check_priority(priority) != PRIORITY_EVENTS:
        return select_by_country_distribution(sf_df, country_alloc)
    if "_events" not in sf_df.columns:
        raise ValueError("Event counts are not loaded - cannot prioritise by events.")
    selected = set()
    for country, n in country_alloc.items():
        pool = sf_df[sf_df["_country"] == country]
        selected.update(_rank_by_events(pool)["_case_id"].head(int(n)).tolist())
    return selected


def build_output_priority(sf_df, selected_ids, priority=None, include_events=False):
    """
    build_output with two optional extras:
      priority "events"  -> rows listed newest Last Event year first, most events
                            first inside each year. Any other priority keeps
                            build_output's order.
      include_events     -> a `No. ofEvents` column of whole numbers (blank when
                            unknown) right after `No. ofMachines`.
    With neither, the result equals build_output(sf_df, selected_ids).
    """
    priority = _check_priority(priority)
    out = sf_df[sf_df["_case_id"].isin(selected_ids)]
    if priority == PRIORITY_EVENTS:
        out = _rank_by_events(out)
    keep = [c for c in OUTPUT_COLS if c in out.columns]
    res = out[keep].reset_index(drop=True)
    if include_events and "_events" in out.columns:
        pos = (res.columns.get_loc("No. ofMachines") + 1
               if "No. ofMachines" in res.columns else len(res.columns))
        res.insert(pos, EVENTS_COL, out["_events"].reset_index(drop=True))
    return res


def sort_output_by_priority(df, priority=None):
    """
    Re-order an OUTPUT-format frame (e.g. after a Refill added rows) to match the
    priority. Only "events" defines an order inside the file; for any other
    priority, or a frame without the events column, it is returned unchanged.
    """
    if _check_priority(priority) != PRIORITY_EVENTS or EVENTS_COL not in df.columns or df.empty:
        return df
    events = pd.to_numeric(df[EVENTS_COL], errors="coerce")
    if "Last Event" in df.columns:
        when = pd.to_datetime(
            df["Last Event"].astype(str).str.strip(), format="%d-%b-%y", errors="coerce"
        )
    else:
        when = pd.Series(pd.NaT, index=df.index, dtype="datetime64[ns]")
    return df.iloc[_order_by_events(events, when)].reset_index(drop=True)
