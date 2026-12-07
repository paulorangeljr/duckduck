"""The chart's *Rows: Every row*: the kernel reduces a whole DataFrame to what the chart draws (charting.py)."""
import base64
import gc
import json
import shutil
import subprocess

import pandas as pd
import pytest

from blendhouse.notebook import charting, sqlcells


def _strict(text):
    """Parse JSON the way a browser does: NaN / Infinity are errors."""
    def refuse(value):
        raise ValueError(f"not JSON: {value}")
    return json.loads(text, parse_constant=refuse)


def _ask(spec, namespace=None):
    encoded = base64.b64encode(json.dumps(spec).encode()).decode()
    return _strict(base64.b64decode(charting.answer(encoded, namespace)).decode())


def _by_key(rows):
    return {r[0]: r[1:] for r in rows}


def test_categories_are_counted_summed_and_averaged_over_every_row():
    frame = pd.DataFrame({
        "os": ["linux", "windows", "linux", None, "mac"] * 2000,
        "risk": [10.0, 20.0, None, 5.0, 1.0] * 2000,
    })
    out = charting.chart_data(frame, {"kind": "category", "x": 0, "xname": "os", "y": 1, "yname": "risk",
                                      "agg": "avg"})
    assert out["total"] == 10000 and out["groups"] == 4
    assert [r[0] for r in out["rows"]] == ["linux", "windows", "", "mac"]  # first-seen order; NULL is ''
    rows = _by_key(out["rows"])
    # [rows, rows with a number, sum]: an empty risk is missing, never a zero
    assert rows["linux"] == [4000, 2000, 20000]
    assert rows["windows"] == [2000, 2000, 40000]
    assert rows[""] == [2000, 2000, 10000]


def test_whole_number_floats_label_like_the_browser():
    frame = pd.DataFrame({"tier": [1.0, 2.0, 1.0, None]})
    out = charting.chart_data(frame, {"kind": "category", "x": 0, "xname": "tier", "y": None, "agg": "count"})
    assert _by_key(out["rows"]) == {"1": [2, 0, 0], "2": [1, 0, 0], "": [1, 0, 0]}


def test_too_many_categories_keep_the_largest_and_sum_the_rest(monkeypatch):
    monkeypatch.setattr(charting, "MAX_GROUPS", 3)
    frame = pd.DataFrame({"k": list("aaaabbbccd")})
    out = charting.chart_data(frame, {"kind": "category", "x": 0, "xname": "k", "y": None, "agg": "count"})
    assert out["rows"] == [["a", 4, 0, 0], ["b", 3, 0, 0], ["(others)", 3, 0, 0]]
    assert "(others)" in out["note"] and out["groups"] == 4


def test_time_buckets_in_utc_like_the_browser():
    frame = pd.DataFrame({
        "at": ["2026-11-23 10:30:00.123456",   # Monday
               "2026-11-24T23:59:59Z",
               "2026-11-25T01:00:00+03:00",    # = 2026-11-24 22:00 UTC
               "2026-12-02 00:00:00",
               "not a date"],
        "bytes": [1, 2, 3, 4, 5],
    })
    def bucket(unit, agg="sum"):
        out = charting.chart_data(frame, {"kind": "time", "x": 0, "xname": "at", "y": 1, "yname": "bytes",
                                          "agg": agg, "unit": unit})
        return {pd.Timestamp(r[0], unit="ms").strftime("%Y-%m-%d"): r[1:] for r in out["rows"]}, out
    days, out = bucket("day")
    assert days == {"2026-11-23": [1, 1, 1], "2026-11-24": [2, 2, 5], "2026-12-02": [1, 1, 4]}
    assert "1 rows with no readable date" in out["note"]
    weeks, _ = bucket("week")
    assert weeks == {"2026-11-23": [3, 3, 6], "2026-11-30": [1, 1, 4]}  # weeks start on Monday
    months, _ = bucket("month")
    assert months == {"2026-11-01": [3, 3, 6], "2026-12-01": [1, 1, 4]}
    years, _ = bucket("year")
    assert years == {"2026-01-01": [4, 4, 10]}


def test_time_reads_datetime64_aware_columns_and_epoch_seconds():
    naive = pd.DataFrame({"at": pd.to_datetime(["2026-01-01 05:00", "2026-01-01 07:00"]).astype("datetime64[us]")})
    aware = pd.DataFrame({"at": pd.to_datetime(["2026-01-01 05:00"]).tz_localize("America/Sao_Paulo")})
    seconds = pd.DataFrame({"at": [1767225600, 1767225600 + 3600]})  # 2026-01-01 00:00 / 01:00 UTC
    spec = {"kind": "time", "x": 0, "xname": "at", "y": None, "agg": "count", "unit": "hour"}
    hours = lambda f: [pd.Timestamp(r[0], unit="ms").strftime("%H") for r in charting.chart_data(f, spec)["rows"]]
    assert hours(naive) == ["05", "07"]
    assert hours(aware) == ["08"]  # São Paulo is UTC-3
    assert hours(seconds) == ["00", "01"]


def test_a_column_with_no_dates_says_so():
    frame = pd.DataFrame({"name": ["a", "b"]})
    with pytest.raises(charting.ChartError, match="Couldn’t read dates in name"):
        charting.chart_data(frame, {"kind": "time", "x": 0, "xname": "name", "y": None, "agg": "count",
                                    "unit": "day"})


def test_raw_points_are_capped_with_a_note(monkeypatch):
    monkeypatch.setattr(charting, "MAX_POINTS", 5)
    frame = pd.DataFrame({"at": pd.date_range("2026-01-01", periods=50, freq="h")[::-1],
                          "v": range(50), "w": [None] + list(range(49))})
    out = charting.chart_data(frame, {"kind": "timeraw", "x": 0, "xname": "at", "y": 1, "yname": "v"})
    xs = [r[0] for r in out["rows"]]
    assert len(xs) == 5 and xs == sorted(xs) and out["used"] == 50
    assert out["rows"][0][1] == 49 and out["rows"][-1][1] == 0  # the first and the last moment are kept
    scatter = charting.chart_data(frame, {"kind": "scatter", "x": 1, "xname": "v", "y": 2, "yname": "w"})
    assert len(scatter["rows"]) == 5 and scatter["used"] == 49 and "random sample" in scatter["note"]
    assert scatter == charting.chart_data(frame, {"kind": "scatter", "x": 1, "xname": "v", "y": 2,
                                                  "yname": "w"})  # the same sample every time
    raw = charting.chart_data(frame, {"kind": "raw", "x": 1, "xname": "v", "y": 2, "yname": "w"})
    assert raw["rows"] == [["0", None], ["1", 0], ["2", 1], ["3", 2], ["4", 3]]
    assert "first 5 of 50 rows" in raw["note"]


def test_answer_finds_the_frame_by_its_token_or_its_name_and_never_sends_nan():
    frame = pd.DataFrame({"k": ["a", "b", "a"], "v": [1.5, float("nan"), float("inf")]})
    token = charting.keep(frame)
    spec = {"kind": "category", "x": 0, "xname": "k", "y": 1, "yname": "v", "agg": "sum", "frame": token}
    out = _ask(spec)
    assert _by_key(out["rows"]) == {"a": [2, 2, None], "b": [1, 0, 0]}  # inf is not a number JSON can carry
    by_name = _ask({**spec, "frame": "gone", "name": "orders"}, {"orders": frame})
    assert by_name["rows"] == out["rows"]
    assert "run its cell again" in _ask({**spec, "frame": "gone"})["error"]
    changed = _ask({**spec, "xname": "kind"})
    assert "changed since this output was drawn" in changed["error"]


def test_a_frame_nobody_holds_is_let_go():
    frame = pd.DataFrame({"a": [1]})
    token = charting.keep(frame)
    assert charting.find(token, None, None) is frame
    del frame
    gc.collect()
    assert charting.find(token, None, None) is None


def test_outputs_carry_the_token_and_the_total():
    frame = pd.DataFrame({"n": range(500)})
    result = sqlcells.frame_result(frame, {"name": "nums", "show": 100})
    assert result["total"] == 500 and charting.find(result["frame"], None, None) is frame
    html = sqlcells.render(result)["text/html"]
    data = json.loads(html.split('class="blendhouse-rows">')[1].split("</script>")[0])
    assert data["frame"] == result["frame"] and data["total"] == 500 and data["more"] is True
    shown = sqlcells.dataframe_display(frame)["text/html"]
    plain = json.loads(shown.split('class="blendhouse-rows">')[1].split("</script>")[0])
    assert plain["plain"] is True and plain["total"] == 500
    assert charting.find(plain["frame"], None, None) is frame


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_the_viewer_with_every_row_is_valid_javascript(tmp_path):
    path = tmp_path / "viewer.js"
    path.write_text(sqlcells._VIEWER_JS)
    done = subprocess.run([shutil.which("node"), "--check", str(path)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    # the Rows option, the request and the empty-is-missing reading are there
    for piece in ("__blendhouseChartAll", "'Every row'", "function want()", "function nv(v)"):
        assert piece in sqlcells._VIEWER_JS


def test_the_cell_viewer_reads_a_whole_value_past_the_output_cut():
    frame = pd.DataFrame({"n": [1, 2], "note": ["x" * 5000, None], "tags": [["a", "b"], []]})
    result = sqlcells.frame_result(frame, {"name": "notes", "show": 10})
    assert len(result["rows"][0][1]) == 2000  # what the output embeds
    ask = lambda spec, ns=None: _strict(base64.b64decode(charting.cell(
        base64.b64encode(json.dumps(spec).encode()).decode(), ns)).decode())
    spec = {"frame": result["frame"], "row": 0, "column": 1, "cname": "note"}
    whole = ask(spec)
    assert whole["value"] == "x" * 5000 and whole["length"] == 5000 and not whole["cut"]
    assert ask({**spec, "row": 1})["value"] is None                      # a NULL
    assert ask({**spec, "column": 2, "cname": "tags"})["value"] == '["a", "b"]'
    assert "columns have changed" in ask({**spec, "cname": "other"})["error"]
    assert "run its cell again" in ask({**spec, "frame": "gone"})["error"]
    by_name = ask({**spec, "frame": "gone", "name": "notes"}, {"notes": frame})
    assert by_name["value"] == "x" * 5000


def test_the_toolbar_folds_the_result_and_opens_a_whole_cell():
    for piece in ("▾ Hide", "__blendhouseHidden", "function showCell", "__blendhouseCell", "↵ Wrap", "STACK"):
        assert piece in sqlcells._VIEWER_JS
