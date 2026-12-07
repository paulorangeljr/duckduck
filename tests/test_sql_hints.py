"""SQL that runs but probably isn't what was meant: `SELECT host os` is `host AS os` (sqlhints.py)."""
import pandas as pd

from blendhouse import DuckAPI
from blendhouse.notebook import kernel as nbkernel
from blendhouse.notebook import sqlcells
from blendhouse.sqlhints import missing_commas


def _texts(sql):
    return [h["text"] for h in missing_commas(sql)]


def test_a_column_followed_by_a_name_without_as_is_flagged():
    assert _texts("SELECT host os, risk FROM hosts") == ["host os"]
    assert _texts("SELECT t.host  os FROM t") == ["t.host os"]
    assert _texts("SELECT a\n  b FROM t") == ["a b"]
    assert _texts("SELECT x FROM (SELECT host os FROM t)") == ["host os"]  # inside a subquery too
    hint = missing_commas("SELECT host os FROM hosts")[0]
    assert (hint["column"], hint["alias"]) == ("host", "os")
    assert "reads as host AS os" in hint["message"] and "missing comma" in hint["message"]


def test_a_rename_written_with_as_or_an_expression_is_left_alone():
    for sql in ("SELECT host AS os FROM t", "SELECT host as os FROM t", "SELECT count(*) n FROM t",
                "SELECT host, os FROM t", "SELECT upper(host) h FROM t", "not sql ((("):
        assert _texts(sql) == [], sql


def test_the_sql_console_says_it_next_to_the_result():
    from blendhouse.semantic.admin import SQLConsole

    duck = DuckAPI()
    duck.register_api_function("hosts", lambda limit=None: pd.DataFrame({"host": ["a"], "os": ["l"]}))
    result = SQLConsole(duck).run("SELECT host os FROM hosts")
    assert result["columns"] == ["os"] and len(result["hints"]) == 1
    assert SQLConsole(duck).run("SELECT host, os FROM hosts")["hints"] == []


def test_a_notebook_sql_cell_shows_it_as_a_warning_icon_beside_the_info_icon():
    hosts = pd.DataFrame({"host": ["web-01"], "os": ["linux"]})
    duck = DuckAPI()
    ns = {"hosts": hosts}
    result = nbkernel.run_local(duck, ns, "%%sql pairs", "SELECT host os FROM hosts")
    assert [h["text"] for h in result["hints"]] == ["host os"]
    shown = sqlcells.render(result)
    note = shown["text/html"].split('class="blendhouse-note">')[1].split("</div>")[0]
    assert 'class="blendhouse-info"' in note and 'class="blendhouse-hint"' in note  # ⓘ then ⚠, on the size line
    assert note.index("blendhouse-info") < note.index("blendhouse-hint") and ">⚠</span>" in note
    assert 'title="“host os” reads as host AS os' in note  # the message on hover, not a line of its own
    assert "! “host os” reads as host AS os" in shown["text/plain"]
    clean = nbkernel.run_local(duck, ns, "%%sql pairs", "SELECT host, os FROM hosts")
    assert clean["hints"] == [] and 'class="blendhouse-hint"' not in sqlcells.render(clean)["text/html"]
