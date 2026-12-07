"""The grid's ✎ Edit saved as steps: operations over the source DataFrame, compiled to DuckDB SQL by the
extension (labextension-src/toggle.js editsDiff / editsSql), run by the kernel like an SQL cell — so they apply
again to whatever the DataFrame holds when the cell runs."""
import base64
import json
import shutil
import subprocess
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from blendhouse.notebook import charting, sqlcells

TOGGLE = Path(__file__).resolve().parent.parent / "blendhouse" / "notebook" / "labextension-src" / "toggle.js"


def _compile(original, final, key):
    """editsCell(...) as the extension builds it, by running toggle.js in node."""
    script = (f"import {{ editsCell, editsDiff }} from {json.dumps(TOGGLE.as_uri())};\n"
              f"const stage = editsDiff({json.dumps(original)}, {json.dumps(final)}, {json.dumps(key)});\n"
              "console.log(JSON.stringify(editsCell('hosts_edited', 'hosts', [stage])));\n")
    done = subprocess.run([shutil.which("node"), "--input-type=module", "-e", script], capture_output=True,
                          text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _run(sql, hosts):
    con = duckdb.connect()
    con.register("hosts", hosts)
    return con.sql(sql).df()


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_edits_apply_again_to_a_source_that_changed():
    hosts = pd.DataFrame({"host": ["web-01", "db-02", "api-03"], "os": ["linux", "windows", "linux"],
                          "risk": [91, 78, 55], "tmp": [1, 2, 3]})
    original = {"columns": list(hosts.columns), "types": [str(t) for t in hosts.dtypes],
                "rows": hosts.values.tolist()}
    # in the grid: delete api-03, risk of db-02 → 99, drop tmp, rename os → platform, a new column, a new row
    final = {"columns": ["host", "platform", "risk", "note"], "colFrom": [0, 1, 2, None],
             "rows": [["web-01", "linux", 91, "hi"], ["db-02", "windows", "99", ""], ["new-01", "", "5", ""]],
             "rowFrom": [0, 1, None]}
    cell = _compile(original, final, "host")
    meta = cell["meta"]
    assert meta["language"] == "edits" and meta["source"] == "hosts"

    now = _run(meta["sql"], hosts).astype(object)
    now = now.where(now.notna(), None)
    assert list(now.columns) == ["host", "platform", "risk", "note"]
    assert now.to_dict("records") == [
        {"host": "web-01", "platform": "linux", "risk": 91, "note": "hi"},
        {"host": "db-02", "platform": "windows", "risk": 99, "note": None},
        {"host": "new-01", "platform": None, "risk": 5, "note": None},
    ]

    # later the source has a new row, and db-02's risk moved: the steps still hold, the new row passes through
    later = pd.concat([hosts, pd.DataFrame({"host": ["mail-04"], "os": ["bsd"], "risk": [12], "tmp": [4]})],
                      ignore_index=True)
    later.loc[later.host == "db-02", "risk"] = 80
    again = _run(meta["sql"], later).set_index("host")
    assert "api-03" not in again.index                       # still deleted
    assert again.loc["db-02", "risk"] == 99                  # still changed
    assert again.loc["mail-04", "platform"] == "bsd"         # a row the grid never saw, kept and renamed
    assert again.loc["web-01", "note"] == "hi" and pd.isna(again.loc["mail-04", "note"])
    assert "new-01" in again.index


def test_an_edits_cell_runs_as_an_sql_cell():
    meta = {"language": "edits", "name": "hosts_edited", "source": "hosts", "stages": [],
            "sql": "WITH x AS (SELECT * FROM hosts)\nSELECT * FROM x"}
    code = sqlcells.from_metadata("# ✎ hosts_edited — edits of hosts", {sqlcells.METADATA_KEY: meta})
    assert code.startswith("%%sql hosts_edited") and code.endswith("SELECT * FROM x")
    broken = sqlcells.from_metadata("# ✎", {sqlcells.METADATA_KEY: {**meta, "sql": ""}})
    assert "no SQL" in broken


def test_the_grid_finds_the_variable_that_holds_the_frame_an_output_showed():
    frame = pd.DataFrame({"a": [1]})
    token = charting.keep(frame)
    encoded = base64.b64encode(token.encode()).decode()
    ask = lambda ns: json.loads(base64.b64decode(charting.name_of(encoded, ns)).decode())
    assert ask({"_": frame, "_sqldf": frame, "orders": frame}) == {"name": "orders"}
    assert ask({"other": frame.copy()}) == {"name": None}    # a temporary (df.head()): no name, a fixed table


def test_cells_saved_under_the_old_duckduck_key_still_run():
    old = {"duckduck": {"language": "sql", "engine": "duckdb", "name": "old_answer", "auto": False}}
    assert sqlcells.from_metadata("SELECT 42 AS answer", old) == "%%sql old_answer\nSELECT 42 AS answer"
