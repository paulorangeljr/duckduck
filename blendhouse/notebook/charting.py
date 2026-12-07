"""Every row of a shown DataFrame, for the output's ▦ Chart builder.

The chart builder (``sqlcells._VIEWER_JS``) draws from the rows embedded in a cell's output — the first 100 of an
SQL cell, the first 200 of a DataFrame shown in a Python cell. Its **Rows: Every row** option asks the kernel
instead: the notebook extension sends a small spec through a silent execute request (``user_expressions``, nothing
printed, nothing in the history), and :func:`answer` reduces the whole DataFrame to what the chart draws:

- ``category`` — one summary row per X value, in the order they first appear: ``[label, rows, numeric_y, y_sum]``,
  so the browser gets count, sum and average right whatever the setting (more than :data:`MAX_GROUPS` values →
  the largest kept, the rest summed into ``(others)``);
- ``time`` — the same per time bucket (hour / day / week from Monday / month / year, UTC — the browser's own
  ``bucketStart``), or per exact timestamp, keyed by epoch milliseconds, sorted;
- ``timeraw`` / ``scatter`` / ``raw`` — the points themselves, at most :data:`MAX_POINTS`: evenly spaced over time,
  a fixed random sample, or the first rows, with a note saying so.

Never the rows themselves, so a million-row DataFrame sends a few kilobytes. The frame is found by the token its
output carries (:func:`keep`, a weak reference — a DataFrame nobody holds any more is let go), else, for an SQL
cell's output, by its name in the kernel's namespace.
"""
from __future__ import annotations

import base64
import json
import math
import uuid
import weakref
from collections import OrderedDict
from typing import Any, Dict, List, Optional

#: how many shown DataFrames are remembered (weakly) — older outputs fall back to their name
KEEP = 64
#: at most this many categories / time buckets travel; the rest is summed into "(others)" (categories)
MAX_GROUPS = 2000
#: at most this many points for a raw chart (scatter, raw time series, raw bars/lines)
MAX_POINTS = 5000
#: a category label is cut to this many characters
MAX_LABEL = 200

UNITS = ("none", "hour", "day", "week", "month", "year")
KINDS = ("category", "time", "timeraw", "scatter", "raw")

_FRAMES: "OrderedDict[str, Any]" = OrderedDict()


class ChartError(ValueError):
    """Something the person can fix (a column gone, a kernel restarted): the message says how."""


def keep(frame: Any) -> Optional[str]:
    """Remember a shown DataFrame for this output (weakly) → the token its output carries."""
    try:
        ref = weakref.ref(frame)
    except TypeError:
        return None
    token = uuid.uuid4().hex[:16]
    _FRAMES[token] = ref
    while len(_FRAMES) > KEEP:
        _FRAMES.popitem(last=False)
    return token


def _is_frame(value: Any) -> bool:
    try:
        import pandas as pd
    except ImportError:  # pragma: no cover — the local kernel always has pandas
        return False
    return isinstance(value, pd.DataFrame)


def find(token: Optional[str], name: Optional[str], namespace: Optional[Dict[str, Any]]) -> Any:
    """The DataFrame an output showed: by its token, else (an SQL cell's) by name; ``None`` when it's gone."""
    ref = _FRAMES.get(token) if token else None
    frame = ref() if ref is not None else None
    if frame is not None:
        _FRAMES.move_to_end(token)
        return frame
    if name and namespace is not None and _is_frame(namespace.get(name)):
        return namespace[name]
    return None


def _number(value: Any) -> Optional[float]:
    """A JSON-safe number (NaN / inf → None; ints stay ints)."""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return int(number) if number.is_integer() and abs(number) < 2 ** 53 else number


def _column(frame: Any, index: Optional[int], expected: Optional[str]) -> Any:
    if index is None:
        return None
    if not isinstance(index, int) or index < 0 or index >= len(frame.columns):
        raise ChartError("The DataFrame changed since this output was drawn — run its cell again.")
    if expected is not None and str(frame.columns[index]) != str(expected):
        raise ChartError(f"The DataFrame changed since this output was drawn (column {index + 1} is now "
                         f"“{frame.columns[index]}”, not “{expected}”) — run its cell again.")
    return frame.iloc[:, index]


def _numbers(series: Any) -> Any:
    """Y as numbers; text that isn't a number, NULL and NaN are missing (never 0)."""
    import pandas as pd

    if series.dtype == bool:
        return series.astype(float)
    return pd.to_numeric(series, errors="coerce")


def _labels(series: Any) -> Any:
    """X as the category labels the browser shows (NULL → '', a whole-number float column without its .0)."""
    import pandas as pd

    if pd.api.types.is_float_dtype(series.dtype):
        whole = series.dropna()
        if len(whole) and (whole == whole.round()).all():
            series = series.astype("Int64")
    labels = series.astype("string").fillna("")
    return labels.str.slice(0, MAX_LABEL)


def _epoch_ms(series: Any) -> Any:
    """X as UTC epoch milliseconds, like the browser's toTime: numbers are epoch seconds (< 1e12) or ms, a naive
    date/time is UTC, an aware one is converted; anything unreadable is NaN."""
    import pandas as pd

    if pd.api.types.is_bool_dtype(series.dtype):
        return pd.Series(float("nan"), index=series.index)
    if pd.api.types.is_numeric_dtype(series.dtype):
        values = pd.to_numeric(series, errors="coerce").astype(float)
        return values.where(values >= 1e12, values * 1000)
    try:
        times = pd.to_datetime(series, utc=True, errors="coerce", format="mixed")
    except (TypeError, ValueError):
        times = pd.to_datetime(series, utc=True, errors="coerce")
    epoch = pd.Timestamp(0, tz="UTC")
    return (times - epoch).dt.total_seconds() * 1000


def _bucket(ms: Any, unit: str) -> Any:
    """Epoch ms floored to the start of its hour / day / week (Monday) / month / year, in UTC."""
    import pandas as pd

    if unit == "none":
        return ms
    times = pd.to_datetime(ms, unit="ms", utc=True).dt.tz_localize(None)
    if unit == "hour":
        start = times.dt.floor("h")
    elif unit == "day":
        start = times.dt.floor("D")
    elif unit == "week":
        day = times.dt.floor("D")
        start = day - pd.to_timedelta(day.dt.day_of_week, unit="D")
    elif unit == "month":
        start = times.dt.to_period("M").dt.to_timestamp()
    else:
        start = times.dt.to_period("Y").dt.to_timestamp()
    return (start - pd.Timestamp(0)).dt.total_seconds() * 1000


def _summary(keys: Any, y: Any, sort: bool) -> Any:
    """keys + y → one row per key: rows, numeric y, y sum (first-seen order, or sorted)."""
    import pandas as pd

    frame = pd.DataFrame({"k": keys.to_numpy(), "y": y.to_numpy() if y is not None else float("nan")})
    grouped = frame.groupby("k", sort=sort, dropna=True)["y"]
    return pd.DataFrame({"n": grouped.size(), "ny": grouped.count(), "ys": grouped.sum(min_count=0)})


def _measure(table: Any, agg: str) -> Any:
    if agg == "sum":
        return table["ys"]
    if agg == "avg":
        return (table["ys"] / table["ny"]).fillna(0)
    return table["n"]


def _rows(table: Any) -> List[List[Any]]:
    return [[key if isinstance(key, str) else _number(key), int(n), int(ny), _number(ys)]
            for key, n, ny, ys in zip(table.index, table["n"], table["ny"], table["ys"])]


def chart_data(frame: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    """Reduce a whole DataFrame to what one chart draws (see the module's docstring)."""
    kind = spec.get("kind")
    if kind not in KINDS:
        raise ChartError(f"unknown chart data {kind!r}")
    unit = spec.get("unit") or "none"
    if unit not in UNITS:
        raise ChartError(f"unknown time bucket {unit!r}")
    agg = spec.get("agg") or "count"
    x = _column(frame, spec.get("x"), spec.get("xname"))
    y = _column(frame, spec.get("y"), spec.get("yname"))
    total = int(len(frame))
    out: Dict[str, Any] = {"kind": kind, "total": total, "unit": unit, "note": ""}
    if x is None:
        raise ChartError("pick a column for X")

    if kind == "category":
        table = _summary(_labels(x), _numbers(y) if y is not None else None, sort=False)
        out["groups"] = int(len(table))
        if len(table) > MAX_GROUPS:
            keep_these = _measure(table, agg).nlargest(MAX_GROUPS - 1).index
            kept = table.loc[table.index.isin(keep_these)]
            rest = table.loc[~table.index.isin(keep_these)]
            others = [["(others)", int(rest["n"].sum()), int(rest["ny"].sum()), _number(rest["ys"].sum())]]
            out["rows"] = _rows(kept) + others
            out["note"] = (f"the {MAX_GROUPS - 1:,} largest of {len(table):,} values of "
                           f"{frame.columns[spec['x']]}, the rest summed into (others)")
        else:
            out["rows"] = _rows(table)
        return out

    if kind == "time":
        ms = _epoch_ms(x)
        readable = ms.notna()
        if not readable.any():
            raise ChartError(f"Couldn’t read dates in {frame.columns[spec['x']]} — pick a date/time column for X.")
        keys = _bucket(ms[readable], unit)
        table = _summary(keys, _numbers(y)[readable] if y is not None else None, sort=True)
        out["groups"] = int(len(table))
        if len(table) > MAX_GROUPS:
            table = table.iloc[:MAX_GROUPS]
            out["note"] = (f"the first {MAX_GROUPS:,} of {out['groups']:,} different times — "
                           "pick a Bucket to see them all")
        out["rows"] = _rows(table)
        skipped = total - int(readable.sum())
        if skipped:
            out["note"] = "; ".join(filter(None, [out["note"], f"{skipped:,} rows with no readable date left out"]))
        return out

    if kind == "timeraw":
        import numpy as np
        import pandas as pd

        if y is None:
            raise ChartError("pick a numeric column for Y")
        points = pd.DataFrame({"x": _epoch_ms(x).to_numpy(), "y": _numbers(y).to_numpy()}).dropna()
        points = points.sort_values("x", kind="stable")
        used = len(points)
        if used > MAX_POINTS:
            points = points.iloc[np.linspace(0, used - 1, MAX_POINTS).round().astype(int)]
            out["note"] = f"{MAX_POINTS:,} points spread evenly over {used:,} — a Bucket aggregates them all"
        out["rows"] = [[_number(a), _number(b)] for a, b in zip(points["x"], points["y"])]
        out["used"] = used
        return out

    if kind == "scatter":
        import pandas as pd

        if y is None:
            raise ChartError("pick a numeric column for Y")
        points = pd.DataFrame({"x": _numbers(x).to_numpy(), "y": _numbers(y).to_numpy()}).dropna()
        used = len(points)
        if used > MAX_POINTS:
            points = points.sample(MAX_POINTS, random_state=0).sort_index()
            out["note"] = f"a random sample of {MAX_POINTS:,} of {used:,} points"
        out["rows"] = [[_number(a), _number(b)] for a, b in zip(points["x"], points["y"])]
        out["used"] = used
        return out

    # raw: one bar / point per row, in order — only the first MAX_POINTS can be drawn at all
    if y is None:
        raise ChartError("pick a numeric column for Y")
    head = frame.iloc[:MAX_POINTS]
    labels = _labels(head.iloc[:, spec["x"]])
    values = _numbers(head.iloc[:, spec["y"]])
    out["rows"] = [[label, _number(value)] for label, value in zip(labels, values)]
    if total > MAX_POINTS:
        out["note"] = (f"the first {MAX_POINTS:,} of {total:,} rows, one bar or point each — "
                       "Count/agg summarises every row")
    return out


def _encode(value: Dict[str, Any]) -> str:
    return base64.b64encode(json.dumps(value, allow_nan=False, default=str).encode("utf-8")).decode("ascii")


def answer(encoded: str, namespace: Optional[Dict[str, Any]] = None) -> str:
    """The kernel side of *Rows: Every row*: a base64 JSON spec in, a base64 JSON answer out (base64 both ways, so
    neither the expression nor the reply's repr can be misread). Never raises: a problem is ``{"error": …}``."""
    try:
        spec = json.loads(base64.b64decode(encoded).decode("utf-8"))
        frame = find(spec.get("frame"), spec.get("name"), namespace)
        if frame is None:
            raise ChartError("This DataFrame isn’t in the kernel any more (the kernel restarted, or it was "
                             "replaced) — run its cell again to chart every row.")
        return _encode(chart_data(frame, spec))
    except ChartError as exc:
        return _encode({"error": str(exc)})
    except Exception as exc:  # noqa: BLE001 — a reply is always readable by the browser
        return _encode({"error": f"Couldn’t read every row: {type(exc).__name__}: {exc}"})


def name_of(encoded_token: str, namespace: Optional[Dict[str, Any]] = None) -> str:
    """The variable that holds the DataFrame an output showed (by the output's token) → ``{"name": …}`` (``None``
    when nothing does: a temporary like ``df.head()``). The grid's edits are steps over that name, so they can
    apply again to whatever it holds later. Base64 JSON both ways; never raises."""
    try:
        token = base64.b64decode(encoded_token).decode("utf-8")
        frame = find(token, None, None)
        name = None
        if frame is not None:
            for key, value in (namespace or {}).items():
                if value is frame and not key.startswith("_") and key not in ("In", "Out"):
                    name = key
                    break
        return _encode({"name": name})
    except Exception as exc:  # noqa: BLE001
        return _encode({"name": None, "error": f"{type(exc).__name__}: {exc}"})


#: rows and columns a hover preview shows (it is a glance, not a table)
PREVIEW_ROWS = 8
PREVIEW_COLUMNS = 80


def preview(encoded_name: str, namespace: Optional[Dict[str, Any]] = None, rows: int = PREVIEW_ROWS) -> str:
    """The SQL cells' hover preview of a DataFrame named in the query: its columns (and dtypes), its first rows and
    its size — read from the kernel's namespace by name, base64 JSON both ways. Anything that isn't a pandas
    DataFrame there → ``{"missing": true}``; never raises."""
    try:
        from .sqlcells import _frame_cell

        name = base64.b64decode(encoded_name).decode("utf-8")
        frame = (namespace or {}).get(name)
        if not _is_frame(frame):
            return _encode({"name": name, "missing": True})
        columns = list(frame.columns)
        head = frame.iloc[:rows, :PREVIEW_COLUMNS]
        return _encode({
            "name": name, "total": int(len(frame)), "width": len(columns),
            "columns": [[str(c), str(t)] for c, t in zip(columns[:PREVIEW_COLUMNS], list(frame.dtypes)[:PREVIEW_COLUMNS])],
            "rows": [[_frame_cell(v) for v in row] for row in head.itertuples(index=False, name=None)],
        })
    except Exception as exc:  # noqa: BLE001 — a hover must never fail loudly
        return _encode({"error": f"{type(exc).__name__}: {exc}"})


#: the most of one value the cell viewer brings back (an output embeds at most 2000 characters of it)
MAX_CELL_CHARS = 2_000_000


def cell(encoded_spec: str, namespace: Optional[Dict[str, Any]] = None) -> str:
    """The whole value of one cell an output showed — the output embeds 2000 characters of a value at most, and the
    result viewer asks for the rest when you open a longer one. ``{frame, name, row, column, cname}`` in (the row as
    the output's position, which is the frame's own: an output shows its first rows), ``{value}`` out (text; nested
    values as JSON, ``None`` for a NULL), base64 JSON both ways. Never raises: a problem is ``{"error": …}``."""
    try:
        spec = json.loads(base64.b64decode(encoded_spec).decode("utf-8"))
        frame = find(spec.get("frame"), spec.get("name"), namespace)
        if frame is None:
            return _encode({"error": "this result's DataFrame is gone — run its cell again"})
        row, column = int(spec.get("row")), int(spec.get("column"))
        if not (0 <= row < len(frame)) or not (0 <= column < frame.shape[1]):
            return _encode({"error": "the DataFrame has changed since this output was drawn"})
        if spec.get("cname") is not None and str(frame.columns[column]) != str(spec["cname"]):
            return _encode({"error": "the DataFrame's columns have changed since this output was drawn"})
        value = frame.iat[row, column]
        try:
            missing = value is None or bool(value != value)  # NaN / NaT
        except (TypeError, ValueError):
            missing = False
        if missing:
            return _encode({"value": None})
        if hasattr(value, "tolist"):
            value = value.tolist()
        text = value if isinstance(value, str) else (
            json.dumps(value, default=str, ensure_ascii=False) if isinstance(value, (dict, list, tuple)) else str(value))
        return _encode({"value": text[:MAX_CELL_CHARS], "length": len(text), "cut": len(text) > MAX_CELL_CHARS})
    except Exception as exc:  # noqa: BLE001 — the viewer shows the message
        return _encode({"error": f"{type(exc).__name__}: {exc}"})


__all__ = ["ChartError", "KEEP", "MAX_CELL_CHARS", "MAX_GROUPS", "MAX_POINTS", "answer", "cell", "chart_data", "find",
           "keep", "name_of", "preview"]
