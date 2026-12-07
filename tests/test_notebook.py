"""The Notebook tab: blendhouse in an AWS Glue interactive session (blendhouse.glue_session) and JupyterLab behind the web app
(blendhouse.notebook). No AWS account here: S3 is moto, the kernel a plain python3 one; the Glue kernel's magics
are checked as text."""

import json
import os
import threading
import time

import pytest

from blendhouse import DuckAPI
from blendhouse.glue_session import (GlueError, artifact_uris, connect, glue_settings, magics, notebook_template, publish,
                           pyspark_code)
from blendhouse.notebook import COOKIE, NotebookError, NotebookServer, notebook_problems
from blendhouse.semantic.admin import validate_config


# ---- the Glue session's settings and the notebook it starts from ---------------------------------------------

def test_glue_settings_take_defaults_and_refuse_unknown_keys():
    s = glue_settings({"notebook": {"glue": {"iam_role": "arn:aws:iam::123456789012:role/glue",
                                             "connections": "vpc-a, vpc-b"}}})
    assert s["glue_version"] == "5.0" and s["connections"] == ["vpc-a", "vpc-b"]
    with pytest.raises(GlueError, match="unknown key.*workers"):
        glue_settings({"notebook": {"glue": {"workers": 4}}})
    assert notebook_problems({"glue": {"workers": 4}})
    assert notebook_problems({"kernels": "glue_pyspark"}) and notebook_problems({"port": 1})
    assert notebook_problems({"enabled": True, "dir": "nb", "glue": {"region": "us-east-1"}}) == []


def test_validate_config_knows_the_notebook_block():
    ok = validate_config({"services": {}, "notebook": {"enabled": True}})
    assert not any("notebook" in w for w in ok["warnings"]) and not ok["errors"]
    bad = validate_config({"services": {}, "notebook": {"glue": {"nope": 1}}})
    assert any("notebook.glue" in e for e in bad["errors"])


def test_magics_and_template_install_the_published_wheel_and_connect_to_its_config():
    settings = glue_settings({"notebook": {"glue": {
        "iam_role": "arn:aws:iam::123456789012:role/glue", "region": "us-east-1", "connections": ["vpc"],
        "artifacts": "s3://minhaempresa-artifacts/blendhouse/", "extra_python_modules": ["polars==1.30"]}}})
    text = magics(settings, version="9.9.9")
    assert "%iam_role arn:aws:iam::123456789012:role/glue" in text and "%region us-east-1" in text
    assert "%connections vpc" in text and "%idle_timeout 30" in text
    assert ("%additional_python_modules s3://minhaempresa-artifacts/blendhouse/blendhouse-9.9.9-py3-none-any.whl,"
            "polars==1.30") in text
    nb = notebook_template(settings, version="9.9.9")
    sources = ["".join(c["source"]) for c in nb["cells"]]
    assert nb["metadata"]["kernelspec"]["name"] == "blendhouse_glue_pyspark"  # Glue's kernel + SQL cells
    configure = next(s for s in sources if s.startswith("%%configure"))
    assert json.loads(configure.split("\n", 1)[1]) == {"--enable-glue-datacatalog": "true",
                                                       "--datalake-formats": "delta,iceberg"}
    assert 'connect("s3://minhaempresa-artifacts/blendhouse/blendhouse.json")' in "".join(sources)
    assert "from blendhouse.glue_session import connect" in "".join(sources)  # blendhouse.glue is the old connector
    assert artifact_uris("s3://b", "1")["config"] == "s3://b/blendhouse.json"


def test_template_says_what_is_missing():
    nb = notebook_template(glue_settings({}))
    intro = "".join(nb["cells"][0]["source"])
    assert "notebook.glue.iam_role" in intro and "notebook.glue.artifacts" in intro


# ---- publish and connect over S3 (moto) --------------------------------------------------------------------------

@pytest.fixture
def s3():
    moto = pytest.importorskip("moto")
    import boto3

    os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
    with moto.mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket="minhaempresa-artifacts")
        yield client


def _config(tmp_path, services):
    path = tmp_path / "blendhouse.json"
    path.write_text(json.dumps({"services": services}))
    return str(path)


def test_publish_uploads_the_wheel_and_config_and_connect_reads_it_back(tmp_path, s3):
    data = tmp_path / "data"
    data.mkdir()
    (data / "hosts.csv").write_text("host,os\nweb,linux\ndb,windows\n")
    wheel = tmp_path / "blendhouse-9.9.9-py3-none-any.whl"
    wheel.write_bytes(b"not really a wheel")
    # the session reads the config from S3: its paths are its own, so an absolute one here
    config = _config(tmp_path, {"lab": {"connector": "files", "path": str(data)}})
    done = publish("s3://minhaempresa-artifacts/blendhouse/", config_path=config, wheel=str(wheel), s3_client=s3)
    keys = sorted(o["Key"] for o in s3.list_objects_v2(Bucket="minhaempresa-artifacts")["Contents"])
    assert keys == ["blendhouse/blendhouse-9.9.9-py3-none-any.whl", "blendhouse/blendhouse.json"]
    assert done.config == "s3://minhaempresa-artifacts/blendhouse/blendhouse.json"
    assert "%additional_python_modules s3://minhaempresa-artifacts/blendhouse/blendhouse-9.9.9" in done.report()

    duck, reader = connect(done.config, spark=object(), s3_client=s3, quiet=True)
    assert sorted(duck.sql("SELECT host FROM lab_hosts ORDER BY host").df()["host"]) == ["db", "web"]
    assert reader.duck is duck


def test_publish_refuses_a_config_with_secrets_written_in_it(tmp_path, s3):
    wheel = tmp_path / "blendhouse-1-py3-none-any.whl"
    wheel.write_bytes(b"x")
    config = _config(tmp_path, {"sn": {"connector": "servicenow", "instance": "dev1",
                                       "authentication": {"type": "local", "username": "u", "password": "p4ss"}}})
    with pytest.raises(GlueError, match="secrets written in it.*password"):
        publish("s3://minhaempresa-artifacts/x/", config_path=config, wheel=str(wheel), s3_client=s3)
    assert "Contents" not in s3.list_objects_v2(Bucket="minhaempresa-artifacts")  # nothing went up
    publish("s3://minhaempresa-artifacts/x/", config_path=config, wheel=str(wheel), s3_client=s3,
            allow_secrets=True)


def test_connect_names_the_missing_permission(s3):
    with pytest.raises(GlueError, match="s3:GetObject"):
        connect("s3://minhaempresa-artifacts/nope/blendhouse.json", spark=object(), s3_client=s3, quiet=True)


# ---- the cell a click on a table adds -------------------------------------------------------------------------------

@pytest.fixture
def glue_duck():
    from blendhouse.connectors.lake.glue import GlueTable

    glue = GlueTable.__new__(GlueTable)  # nothing is read: only the kind of table matters
    duck = DuckAPI()
    duck.register_api_function("s3_data_table", glue.table)
    duck.service_of["s3_data_table"] = "s3_data"
    duck.service_prefix["s3_data"] = "s3_data"
    duck.register_api_function("assets", lambda hostname=None, limit=None: [])
    duck.service_of["assets"] = "cmdb"
    duck.register_view("security_proxy", {"table": "s3_data_table",
                                          "args": {"database": "security", "table_name": "proxy_logs"}})
    return duck


def test_a_glue_catalog_table_is_read_by_spark_itself(glue_duck):
    cell = pyspark_code(glue_duck, "SELECT * FROM s3_data.security.proxy_logs LIMIT 100")
    assert cell["how"] == "spark.table"
    assert cell["code"].startswith('proxy_logs = spark.table("security.proxy_logs")')
    assert "proxy_logs.show(20)" in cell["code"]
    where = pyspark_code(glue_duck, "SELECT * FROM s3_data_table WHERE arg.database = 'security' "
                                    "AND arg.table_name = 'proxy_logs' AND status = 403")["code"]
    assert 'spark.table("security.proxy_logs").where("""status = 403""")' in where
    assert pyspark_code(glue_duck, "SELECT * FROM security_proxy")["how"] == "spark.table"  # a saved table over one


def test_anything_else_is_read_through_blendhouse(glue_duck):
    cell = pyspark_code(glue_duck, "SELECT * FROM assets WHERE hostname = 'web' LIMIT 100")
    assert cell["how"] == "reader.sql"
    assert cell["code"].startswith('assets = reader.sql("""\nSELECT * FROM assets WHERE hostname = \'web\' LIMIT 100')
    assert "LIMIT 100: a first look" in cell["code"]
    placeholders = pyspark_code(glue_duck, "SELECT * FROM s3_data_table(database='<database>', "
                                           "table_name='<table_name>') LIMIT 100")
    assert placeholders["how"] == "reader.sql" and placeholders["code"].startswith("# fill in the '<…>' values")
    joined = pyspark_code(glue_duck, "SELECT * FROM s3_data.security.proxy_logs p JOIN assets a ON a.hostname = p.host")
    assert joined["how"] == "reader.sql"
    quotes = pyspark_code(glue_duck, 'SELECT \'"""\' AS q FROM assets')["code"]
    compile(quotes, "cell", "exec")  # still one Python string
    with pytest.raises(GlueError):
        pyspark_code(glue_duck, "  ")


# ---- the notebooks folder --------------------------------------------------------------------------------------------

def test_new_notebook_writes_the_template_and_never_overwrites(tmp_path):
    server = NotebookServer(str(tmp_path / "nb"), kernels=["glue_pyspark"],
                            glue=glue_settings({"notebook": {"glue": {"artifacts": "s3://b/p/"}}}))
    first = server.new_notebook("proxy logs")
    second = server.new_notebook("proxy logs.ipynb")
    assert (first, second) == ("proxy logs.ipynb", "proxy logs-2.ipynb")
    nb = json.loads((tmp_path / "nb" / first).read_text())
    assert nb["metadata"]["kernelspec"]["name"] == "glue_pyspark"
    assert server.notebooks()[0] in (first, second)
    for bad in ("../up", "a/b", ""):
        with pytest.raises(NotebookError):
            server.new_notebook(bad or " ")
    with pytest.raises(NotebookError, match="isn't offered"):
        server.new_notebook("x", kernel="python3")


def test_from_config_puts_notebooks_next_to_the_config(tmp_path):
    server = NotebookServer.from_config({"notebook": {"dir": "nbs", "glue": {"region": "eu-west-1"}}}, str(tmp_path))
    assert server.root_dir == str(tmp_path / "nbs") and server.glue["region"] == "eu-west-1"
    assert server.kernels == ["blendhouse_local", "blendhouse_glue_pyspark"]  # local DuckDB first, then Glue
    with pytest.raises(NotebookError, match="unknown key"):
        NotebookServer.from_config({"notebook": {"port": 1}}, str(tmp_path))


# ---- JupyterLab behind the app: a real one, through the proxy ----------------------------------------------------------

@pytest.fixture(scope="module")
def jupyter(tmp_path_factory):
    pytest.importorskip("jupyterlab")
    pytest.importorskip("websockets")
    server = NotebookServer(str(tmp_path_factory.mktemp("notebooks")), kernels=["python3"])
    if "python3" not in server.available_kernels():
        pytest.skip("no python3 kernel")
    yield server
    server.stop()


@pytest.fixture
def app_client(jupyter, glue_duck):
    from fastapi.testclient import TestClient

    from blendhouse.semantic.admin import SQLConsole
    from blendhouse.semantic.engine import SemanticSearch
    from blendhouse.semantic.server import create_app

    search = SemanticSearch.turned_off(glue_duck, "not needed here")
    app = create_app(lambda: search, store=None, console=SQLConsole(glue_duck), notebook=jupyter)
    with TestClient(app) as client:
        yield client


def test_the_proxy_needs_the_cookie_from_the_api(app_client, jupyter):
    assert app_client.get("/api/meta").json()["features"]["notebook"] is True
    assert app_client.get("/notebook/api/status").status_code == 401  # never reached without opening the tab
    opened = app_client.post("/api/notebook/open", json={})
    assert opened.status_code == 200 and opened.json()["url"] == "/notebook/lab"
    assert COOKIE in app_client.cookies
    status = app_client.get("/notebook/api/status")
    assert status.status_code == 200 and "kernels" in status.json()
    assert list(app_client.get("/notebook/api/kernelspecs").json()["kernelspecs"]) == ["python3"]
    lab = app_client.get("/notebook/lab")
    assert lab.status_code == 200 and "blendhouse-notebook" in lab.text  # the extension is loaded
    # a browser's own Origin would make Jupyter refuse a write; the proxy is the boundary
    made = app_client.post("/api/notebook/new", json={"name": "made here"})
    # python3 isn't a Glue kernel, but it is the one offered here
    assert made.status_code == 200 and made.json()["path"] == "made here.ipynb"
    contents = app_client.get("/notebook/api/contents", headers={"Origin": "https://elsewhere.example"})
    assert contents.status_code == 200 and "made here.ipynb" in [c["name"] for c in contents.json()["content"]]


def test_a_kernel_runs_code_over_the_proxied_websocket(app_client):
    app_client.post("/api/notebook/open", json={})
    kernel = app_client.post("/notebook/api/kernels", json={"name": "python3"}).json()
    try:
        with app_client.websocket_connect(f"/notebook/api/kernels/{kernel['id']}/channels") as ws:
            msg_id = "blendhouse-test"
            ws.send_text(json.dumps({
                "header": {"msg_id": msg_id, "msg_type": "execute_request", "username": "t", "session": "s",
                           "version": "5.3", "date": ""},
                "parent_header": {}, "metadata": {}, "channel": "shell", "buffers": [],
                "content": {"code": "6 * 7", "silent": False, "store_history": False, "user_expressions": {},
                            "allow_stdin": False, "stop_on_error": True}}))
            deadline = time.time() + 30
            while time.time() < deadline:
                msg = json.loads(ws.receive_text())
                if msg.get("msg_type") == "execute_result" and msg["parent_header"].get("msg_id") == msg_id:
                    assert msg["content"]["data"]["text/plain"] == "42"
                    break
            else:
                pytest.fail("no execute_result over the websocket")
    finally:
        app_client.delete(f"/notebook/api/kernels/{kernel['id']}")


def test_the_page_gets_cells_for_the_tables_it_lists(app_client):
    cell = app_client.post("/api/notebook/code", json={"sql": "SELECT * FROM s3_data.security.proxy_logs LIMIT 100"})
    assert cell.json()["how"] == "spark.table"
    assert app_client.post("/api/notebook/code", json={"sql": ""}).status_code == 400


# ---- in a browser: a click on a table adds a cell (opt-in: BLENDHOUSE_BROWSER_TESTS=1) ------------------------------------

@pytest.mark.skipif(os.environ.get("BLENDHOUSE_BROWSER_TESTS") != "1", reason="browser tests are off — set "
                    "BLENDHOUSE_BROWSER_TESTS=1 (needs Playwright's Chromium)")
def test_clicking_a_table_adds_a_cell_in_jupyterlab(jupyter, glue_duck):
    import glob
    import socket

    import uvicorn
    from playwright.sync_api import sync_playwright

    from blendhouse.semantic.admin import SQLConsole
    from blendhouse.semantic.engine import SemanticSearch
    from blendhouse.semantic.server import create_app

    search = SemanticSearch.turned_off(glue_duck, "not needed here")
    app = create_app(lambda: search, store=None, console=SQLConsole(glue_duck), notebook=jupyter)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    web = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=web.run, daemon=True).start()
    while not web.started:
        time.sleep(0.05)
    chrome = (glob.glob("/opt/pw-browsers/chromium-*/chrome-linux*/chrome") or [None])[0]
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=chrome) if chrome else p.chromium.launch()
            page = browser.new_page(viewport={"width": 1500, "height": 900})
            page.goto(f"http://127.0.0.1:{port}/")
            jupyter.new_notebook("browser")  # no New-notebook button any more: the newest notebook opens on tab switch
            page.click('nav button[data-tab="notebook"]')
            page.wait_for_selector("#nbframe:not([hidden])", timeout=90000)
            # the blendhouse catalog is now a panel in JupyterLab's own left sidebar — open it and click a table
            frame = page.frame_locator("#nbframe")
            frame.locator('.lm-TabBar-tab[data-id="blendhouse-tables"]').click()
            frame.locator(".blendhouse-tp-row", has_text="assets").first.click()
            frame.locator(".jp-Cell .cm-content", has_text='reader.sql("""').first.wait_for(timeout=30000)
            page.click('nav button[data-tab="sql"]')
            assert page.locator("#sqlon aside.tables").count() == 1  # the catalog lives in the SQL tab
            browser.close()
    finally:
        web.should_exit = True



@pytest.mark.skipif(os.environ.get("BLENDHOUSE_BROWSER_TESTS") != "1", reason="browser tests are off — set "
                    "BLENDHOUSE_BROWSER_TESTS=1 (needs Playwright's Chromium and pyspark)")
def test_a_cell_switched_to_sql_leaves_a_dataframe_for_pyspark(tmp_path, glue_duck):
    """The toolbar switch, the blendhouse kernel and the session together — on the local-Spark kernel (no AWS)."""
    import glob
    import socket

    pytest.importorskip("pyspark")
    pytest.importorskip("aws_glue_interactive_sessions_kernel")
    import uvicorn
    from playwright.sync_api import sync_playwright

    from blendhouse.semantic.admin import SQLConsole
    from blendhouse.semantic.engine import SemanticSearch
    from blendhouse.semantic.server import create_app

    server = NotebookServer(str(tmp_path / "nbs"), kernels=["blendhouse_local_pyspark"])
    app = create_app(lambda: SemanticSearch.turned_off(glue_duck, "not needed here"), store=None,
                     console=SQLConsole(glue_duck), notebook=server)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    web = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=web.run, daemon=True).start()
    while not web.started:
        time.sleep(0.05)
    chrome = (glob.glob("/opt/pw-browsers/chromium-*/chrome-linux*/chrome") or [None])[0]
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=chrome) if chrome else p.chromium.launch()
            page = browser.new_page(viewport={"width": 1500, "height": 1000})
            page.goto(f"http://127.0.0.1:{port}/")
            server.new_notebook("sqlmode")  # no New-notebook button any more: the newest notebook opens on tab switch
            page.click('nav button[data-tab="notebook"]')
            page.wait_for_selector("#nbframe:not([hidden])", timeout=90000)
            frame = page.frame_locator("#nbframe")
            frame.locator(".jp-StatusBar-TextItem", has_text="| Idle").first.wait_for(timeout=90000)
            frame.locator(".jp-Notebook .jp-Cell").last.locator(".cm-content").click()
            page.keyboard.type("hosts = spark.createDataFrame([('web','linux'),('db','windows'),('ci','linux')], "
                               "['host','os'])")
            page.keyboard.press("Shift+Enter")
            frame.locator(".jp-Cell .jp-InputPrompt", has_text="[1]").first.wait_for(timeout=180000)
            # the next cell: SQL, over the DataFrame made above — only the SQL is written, and run at once: its
            # DataFrame is named after the table it reads (hosts → hosts_df, never hosts itself)
            frame.locator(".blendhouse-langswitch select").select_option("sql")
            frame.locator(".jp-Cell.jp-mod-active .cm-content").click()
            page.keyboard.type("SELECT os, count(*) AS n FROM hosts GROUP BY os ORDER BY os")
            page.keyboard.press("Shift+Enter")
            result = frame.locator(".blendhouse-sqlres").first
            result.locator("table").wait_for(timeout=120000)
            info = result.locator(".blendhouse-info").get_attribute("title")  # how it was made: behind the ⓘ
            assert "hosts_df = spark.sql" in info and "temp views from DataFrames: hosts" in info
            sql_cell = frame.locator(".jp-Cell.blendhouse-sql").first
            assert "%%sql" not in sql_cell.locator(".cm-content").inner_text()
            # its name sits on the cell itself, under the SQL
            assert sql_cell.locator(".blendhouse-dfname").input_value() == "hosts_df"
            # the next cell is SQL already: the language picked last sticks (and is kept in the notebook)
            frame.locator(".jp-Cell.jp-mod-active.blendhouse-sql").wait_for(timeout=10000)
            assert frame.locator(".blendhouse-langswitch select").input_value() == "sql"
            # another SQL cell, named by hand
            frame.locator(".jp-Cell.jp-mod-active .cm-content").click()
            page.keyboard.type("SELECT 1 AS one")
            name = frame.locator(".jp-Cell.jp-mod-active .blendhouse-dfname")
            name.click()
            page.keyboard.press("Control+a")
            page.keyboard.type("hosts_df")  # another cell's DataFrame: refused, a free name offered
            frame.locator(".jp-Cell.jp-mod-active .blendhouse-dfmsg.error",
                          has_text="already leaves a DataFrame called").wait_for(timeout=10000)
            page.keyboard.press("Control+a")
            page.keyboard.type("counts")
            page.keyboard.press("Enter")
            frame.locator(".jp-Cell.jp-mod-active .cm-content").click()
            page.keyboard.press("Shift+Enter")
            frame.locator('.blendhouse-sqlres .blendhouse-info[title^="counts = spark.sql"]').wait_for(timeout=60000)
            # back to PySpark: the cell becomes the code it stood for
            sql_cell.click()
            frame.locator(".blendhouse-langswitch select").select_option("python")
            frame.locator(".jp-Cell.jp-mod-active .cm-content", has_text='hosts_df = spark.sql("""').wait_for(
                timeout=10000)
            # and the DataFrame is there for the next PySpark cell (the one left empty after counts is SQL: back
            # to PySpark — which then sticks)
            frame.locator(".jp-Cell").last.locator(".cm-content").click()
            frame.locator(".blendhouse-langswitch select").select_option("python")
            assert frame.locator(".jp-Cell.blendhouse-sql").count() == 1  # only counts' cell is SQL now
            frame.locator(".jp-Cell").last.locator(".cm-content").click()
            page.keyboard.type("hosts_df.where('n > 1').collect()")
            page.keyboard.press("Shift+Enter")
            frame.locator(".jp-OutputArea-output", has_text="Row(os='linux', n=2)").wait_for(timeout=60000)
            assert "blendhouse-sql" not in (frame.locator(".jp-Cell.jp-mod-active").get_attribute("class") or "")
            browser.close()
    finally:
        server.stop()
        web.should_exit = True

# ---- SQL cells: %%sql → df = spark.sql(...), and back ----------------------------------------------------------------

from blendhouse.notebook import sqlcells  # noqa: E402


def test_sql_header_names_the_dataframe_and_the_engine():
    assert sqlcells.parse_header("%%sql") == {"name": "df", "engine": "spark", "show": 100}
    assert sqlcells.parse_header("%%sql assets --blendhouse --show 5") == {"name": "assets", "engine": "blendhouse",
                                                                         "show": 5}
    for bad in ("%%sql a b", "%%sql --show", "%%sql __x"):
        with pytest.raises(sqlcells.SqlCellError):
            sqlcells.parse_header(bad)
    assert sqlcells.split_cell(["# a note", "%%sql x", "SELECT 1"]) == ("%%sql x", "SELECT 1")
    assert sqlcells.header_for("df", "blendhouse") == "%%sql --blendhouse"


class _Schema:
    def __init__(self, cols):
        self.fields = [type("F", (), {"name": c, "dataType": type("T", (), {"simpleString": lambda s: "string"})()})()
                       for c in cols]


def test_session_code_leaves_the_dataframe_and_reads_dataframes_as_views():
    """The code the session runs, on a stand-in for spark (the real thing: test_sql_cells_on_spark)."""
    pytest.importorskip("pyspark")
    from pyspark.sql import DataFrame

    made = []

    class Result:
        schema = _Schema(["os", "n"])

        def limit(self, n):
            return self

        def collect(self):
            return [("linux", 2), ("windows", None)]

    class Spark:
        def sql(self, query):
            made.append(query)
            return Result()

    hosts = object.__new__(DataFrame)
    views = []
    hosts.createOrReplaceTempView = views.append
    scope = {"spark": Spark(), "hosts": hosts, "other": hosts}
    import contextlib
    import io

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(sqlcells.session_code("%%sql counts", "SELECT os, count(*) n FROM hosts GROUP BY os;"), scope)
    assert made == ["SELECT os, count(*) n FROM hosts GROUP BY os"]
    assert views == ["hosts"]  # named in the SQL; `other` isn't
    assert scope["counts"] is scope["_sqldf"]
    (_, before), (kind, result), (_, after) = sqlcells.split_output("hello\n" + out.getvalue())
    assert (before, kind, after) == ("hello\n", "result", "")
    assert result["rows"] == [["linux", 2], ["windows", None]] and result["views"] == ["hosts"]
    shown = sqlcells.render(result)
    # how it was made sits behind the ⓘ (a title), not on a line of its own above the table
    assert "<th" in shown["text/html"] and 'class="blendhouse-info"' in shown["text/html"]
    assert "counts = spark.sql(…) — also in _sqldf" in shown["text/html"]
    assert "temp views from DataFrames: hosts" in shown["text/html"]
    assert "</code> = spark.sql" not in shown["text/html"]
    assert "linux\t2" in shown["text/plain"]
    with pytest.raises(sqlcells.SqlCellError):
        sqlcells.session_code("%%sql", "  ")


def test_blendhouse_sql_cells_need_the_reader():
    pytest.importorskip("pyspark")  # the Spark session code imports pyspark before reaching the reader check
    scope = {}
    with pytest.raises(NameError, match="connect"):
        exec(sqlcells.session_code("%%sql --blendhouse", "SELECT 1"), scope)


def test_the_switch_keeps_sql_cells_as_sql_alone_and_the_metadata_makes_them_run_as_sql():
    meta = {"blendhouse": {"language": "sql", "engine": "spark", "name": "counts"}}
    assert sqlcells.from_metadata("SELECT 1", meta) == "%%sql counts\nSELECT 1"
    blendhouse = {"blendhouse": {"language": "sql", "engine": "blendhouse", "name": "df", "show": 5}}
    assert sqlcells.from_metadata("SELECT 1", blendhouse) == "%%sql --blendhouse --show 5\nSELECT 1"
    assert sqlcells.from_metadata("%%sql x\nSELECT 1", meta) == "%%sql x\nSELECT 1"  # written by hand: as is
    assert sqlcells.from_metadata("x = 1", None) == "x = 1"
    assert sqlcells.from_metadata("x = 1", {"blendhouse": {"language": "python"}, "cellId": "a"}) == "x = 1"
    bad_name = {"blendhouse": {"language": "sql", "name": "1; import os"}}
    assert sqlcells.from_metadata("SELECT 1", bad_name) == "%%sql\nSELECT 1"  # never a name that isn't one


def test_the_kernel_reads_the_cells_metadata():
    pytest.importorskip("aws_glue_interactive_sessions_kernel")
    import inspect

    from blendhouse.notebook.kernel import _kernel_class

    assert "cell_meta" in inspect.signature(_kernel_class().do_execute).parameters  # ipykernel then hands it over


def test_the_kernel_sends_session_code_for_sql_and_shows_the_answer_as_a_table():
    pytest.importorskip("aws_glue_interactive_sessions_kernel")
    from blendhouse.notebook.kernel import _kernel_class

    kernel = _kernel_class()
    sent, errors = [], []
    fake = type("K", (), {"iopub_socket": None, "_send_error_output": lambda self, m: errors.append(m),
                          "send_response": lambda self, sock, kind, content: sent.append((kind, content))})()
    code = kernel._handle_sql_code(fake, ["%%sql hosts", "SELECT 1"])
    assert "__blendhouse_sql('SELECT 1', 'hosts', 'spark', 100)" in code
    assert kernel._handle_sql_code(fake, ["%%sql a b", "SELECT 1"]) is None and "doesn't take" in errors[0]
    payload = sqlcells.MARK + json.dumps({"name": "df", "columns": [["x", "int"]], "rows": [[1]], "show": 100,
                                          "more": False, "views": []}) + sqlcells.END
    kernel._send_output(fake, payload)
    assert sent[0][0] == "display_data" and "text/html" in sent[0][1]["data"]


def test_glue_tables_and_others_come_as_sql_cells_too(glue_duck):
    glue = pyspark_code(glue_duck, "SELECT * FROM s3_data.security.proxy_logs WHERE status = 403 LIMIT 100")
    assert glue["sql"] == "%%sql proxy_logs\nSELECT * FROM security.proxy_logs\nWHERE status = 403"
    other = pyspark_code(glue_duck, "SELECT * FROM assets LIMIT 100")
    assert other["sql"] == "%%sql assets --blendhouse\nSELECT * FROM assets LIMIT 100"


def test_the_local_gateway_answers_like_a_glue_session():
    from blendhouse.notebook.kernel import LocalGateway

    gateway = LocalGateway()
    gateway.namespace["spark"] = None  # no session needed for plain Python
    first = gateway.run_statement("s", "x = 6\nx * 7")["Id"]
    assert gateway.get_statement("s", first)["Statement"]["Output"]["Data"]["TextPlain"] == "42\n"
    failed = gateway.get_statement("s", gateway.run_statement("s", "1/0")["Id"])["Statement"]["Output"]
    assert failed["Status"] == "error" and failed["ErrorName"] == "ZeroDivisionError"


# ---- the local DuckDB kernel: SQL cells run like the SQL tab (duck.sql), no Spark ------------------------------------

from blendhouse.notebook import kernel as nbkernel  # noqa: E402


class _FakeRelation:
    def __init__(self, frame):
        self._frame = frame

    def df(self):
        return self._frame


class _FakeDuck:
    """A stand-in for a DuckAPI: records the SQL, hands back a frame, remembers registered views (like the Spark
    session fake above, so run_local is tested without ipykernel)."""

    def __init__(self, frame, functions=None):
        self._frame = frame
        self.functions = functions or {}
        self.queries = []

        class _Conn:
            def __init__(self):
                self.registered = {}

            def register(self, name, df):
                self.registered[name] = df

        self.conn = _Conn()

    def sql(self, query):
        self.queries.append(query)
        return _FakeRelation(self._frame)


def test_frame_result_and_render_for_the_local_duckdb_kernel():
    import pandas as pd

    frame = pd.DataFrame({"os": ["linux", "windows"], "n": [2, None]})
    result = sqlcells.frame_result(frame, {"name": "counts", "show": 100})
    assert result["engine"] == "duckdb" and [c[0] for c in result["columns"]] == ["os", "n"]
    assert result["rows"] == [["linux", 2.0], ["windows", None]]  # a NaN count becomes null, not NaN
    shown = sqlcells.render(result)
    assert "counts = duck.sql(…)" in shown["text/html"] and "<th" in shown["text/html"]
    assert "2 rows × 2 columns" in shown["text/html"]  # the size, plainly
    nothing = sqlcells.frame_result(frame, {"name": "df", "show": 0})
    assert nothing["rows"] == [] and nothing["more"] is False


def test_run_local_runs_duck_sql_and_keeps_the_dataframe():
    import pandas as pd

    out = pd.DataFrame({"x": [1]})
    duck = _FakeDuck(out)
    ns = {}
    result = nbkernel.run_local(duck, ns, "%%sql hosts", "SELECT 1;")
    assert duck.queries == ["SELECT 1"]  # the trailing ; is stripped
    assert ns["hosts"] is out and ns["_sqldf"] is out
    assert result["name"] == "hosts" and result["engine"] == "duckdb"


def test_run_local_reads_a_session_dataframe_as_a_table():
    import pandas as pd

    prior = pd.DataFrame({"a": [1]})
    duck = _FakeDuck(pd.DataFrame({"a": [1]}), functions={"assets": object()})
    ns = {"prior": prior, "other": pd.DataFrame({"z": [9]}), "assets": pd.DataFrame({"a": [2]}), "duck": duck}
    result = nbkernel.run_local(duck, ns, "%%sql j --blendhouse", "SELECT * FROM prior JOIN assets USING (a)")
    # `prior` is named and registered; `other` isn't named; `assets` is a blendhouse table, not shadowed by the frame
    assert duck.conn.registered == {"prior": prior} and result["views"] == ["prior"]


def test_run_local_ignores_a_name_inside_a_string_or_comment():
    import pandas as pd

    prior = pd.DataFrame({"a": [1]})
    duck = _FakeDuck(pd.DataFrame({"a": [1]}))
    ns = {"prior": prior, "duck": duck}
    nbkernel.run_local(duck, ns, "%%sql j", "SELECT 'prior' AS a -- prior\nFROM (SELECT 1 AS a)")
    assert duck.conn.registered == {}  # the only mentions of `prior` are a literal and a comment


def test_run_local_interpolates_python_values_with_double_braces():
    import datetime

    import pandas as pd

    duck = _FakeDuck(pd.DataFrame({"x": [1]}))
    ns = {"sev": "hi'gh", "n": 5, "flag": True, "ids": [1, 2, 3], "nothing": None,
          "day": datetime.date(2026, 1, 2), "duck": duck}
    nbkernel.run_local(duck, ns, "%%sql q",
                       "SELECT * FROM t WHERE s = {{ sev }} AND a = {{ flag }} AND id IN {{ ids }} "
                       "AND o IS {{ nothing }} AND d = {{ day }} LIMIT {{ n }}")
    assert duck.queries == ["SELECT * FROM t WHERE s = 'hi''gh' AND a = TRUE AND id IN (1, 2, 3) "
                            "AND o IS NULL AND d = '2026-01-02' LIMIT 5"]
    # a DuckDB struct literal (single braces) is left alone
    duck.queries.clear()
    nbkernel.run_local(duck, ns, "%%sql q", "SELECT {'a': 1} AS s")
    assert duck.queries == ["SELECT {'a': 1} AS s"]
    # an unknown name and an unsupported value both raise, not silently wrong SQL
    with pytest.raises(sqlcells.SqlCellError, match="missing_var"):
        nbkernel.run_local(duck, ns, "%%sql q", "SELECT {{ missing_var }}")
    with pytest.raises(sqlcells.SqlCellError):
        nbkernel.run_local(duck, {"frame": pd.DataFrame({"a": [1]}), "duck": duck},
                           "%%sql q", "SELECT * FROM {{ frame }}")


def test_run_local_needs_sql_and_a_duck():
    import pandas as pd

    with pytest.raises(sqlcells.SqlCellError):
        nbkernel.run_local(_FakeDuck(pd.DataFrame()), {}, "%%sql", "   ")
    with pytest.raises(NameError, match="duck"):
        nbkernel.run_local(None, {}, "%%sql", "SELECT 1")


def test_the_local_kernel_is_offered_and_has_a_python_template():
    import importlib.util

    tmpl = nbkernel.local_notebook_template()
    assert tmpl["metadata"]["kernelspec"]["name"] == "blendhouse_local"
    assert tmpl["metadata"]["kernelspec"]["language"] == "python"
    sql_cell = tmpl["cells"][0]  # no intro cell any more — the SQL cell is first
    assert sql_cell["metadata"]["blendhouse"]["language"] == "sql"
    assert "SHOW TABLES" in "".join(sql_cell["source"])
    if importlib.util.find_spec("ipykernel"):  # offered whenever ipykernel is installed — no AWS, no Spark
        assert "blendhouse_local" in nbkernel.kernel_specs()


def test_new_notebook_uses_the_local_template_for_the_duckdb_kernel(tmp_path):
    server = NotebookServer(str(tmp_path / "nb"), kernels=["blendhouse_local"])
    path = server.new_notebook()  # the local kernel's default name and template
    assert path == "blendhouse.ipynb"
    nb = json.loads((tmp_path / "nb" / path).read_text())
    assert nb["metadata"]["kernelspec"]["name"] == "blendhouse_local"
    assert any(c.get("metadata", {}).get("blendhouse", {}).get("language") == "sql" for c in nb["cells"])


def test_from_config_passes_the_config_path_for_the_local_kernels_duck(tmp_path):
    server = NotebookServer.from_config({"notebook": {"dir": "nbs"}}, str(tmp_path),
                                        config_path=str(tmp_path / "blendhouse.json"))
    assert server.config_path == str(tmp_path / "blendhouse.json")


def test_sql_cells_on_spark(spark):
    """The session code on a real Spark: a DataFrame variable read as a table, the answer left as a DataFrame."""
    import contextlib
    import io

    scope = {"spark": spark, "hosts": spark.createDataFrame([("web", "linux"), ("db", "windows"), ("ci", "linux")],
                                                            ["host", "os"])}
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(sqlcells.session_code("%%sql --show 1", "SELECT os, count(*) AS n FROM hosts GROUP BY os ORDER BY os"),
             scope)
    assert [tuple(r) for r in scope["df"].collect()] == [("linux", 2), ("windows", 1)]
    result = next(v for k, v in sqlcells.split_output(out.getvalue()) if k == "result")
    assert result["columns"] == [["os", "string"], ["n", "bigint"]] and result["rows"] == [["linux", 2]]
    assert result["more"] is True


@pytest.fixture(scope="module")
def spark():
    pytest.importorskip("pyspark")
    from pyspark.sql import SparkSession

    try:
        session = (SparkSession.builder.master("local[1]").appName("blendhouse-notebook-tests")
                   .config("spark.ui.enabled", "false").config("spark.ui.showConsoleProgress", "false")
                   .config("spark.sql.shuffle.partitions", "2").getOrCreate())
    except Exception as exc:  # no Java, …
        pytest.skip(f"no local Spark: {exc}")
    session.sparkContext.setLogLevel("ERROR")
    yield session
    session.stop()


def test_the_switch_conversions_and_automatic_names_in_javascript():
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("no node")
    folder = os.path.join(os.path.dirname(__file__), "..", "blendhouse", "notebook", "labextension-src")
    done = subprocess.run([node, "toggle.test.mjs"], cwd=folder, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and done.stdout.strip() == "ok", done.stderr


# ---- a notebook as a presentation --------------------------------------------------------------------------------

from blendhouse.notebook import present  # noqa: E402


def _items():
    return [
        {"kind": "table", "title": "assets_df", "columns": [["host", "VARCHAR"], ["risk", "BIGINT"]],
         "rows": [["web-01", 91], ["db-02", None], ["<script>alert(1)</script>", 3]], "more": True},
        {"kind": "image", "title": "Risk by host", "src": "data:image/png;base64,iVBORw0KGgo="},
    ]


def test_a_notebooks_tables_and_charts_become_slides():
    """One slide per rendered table and chart, a cover first, in notebook order."""
    deck = present.deck(_items(), title="Inventory review", notebook="notebooks/inv.ipynb")
    assert [s["kind"] for s in deck["slides"]] == ["cover", "table", "image"]
    assert deck["title"] == "Inventory review" and deck["notebook"] == "notebooks/inv.ipynb"
    cover, table, chart = deck["slides"]
    assert cover["title"] == "Inventory review"
    # every slide carries the empty descriptions the user fills in above and below it
    for slide in deck["slides"]:
        assert slide["above"] == "" and slide["below"] == ""
    assert table["title"] == "assets_df" and table["more"] is True
    assert table["columns"] == [["host", "VARCHAR"], ["risk", "BIGINT"]]
    assert table["rows"][0] == ["web-01", 91] and table["rows"][1][1] is None  # numbers stay numbers, NULL stays NULL
    assert table["shown"] == 3  # a slide shows a handful of rows, not the whole result
    assert chart["src"].startswith("data:image/png;base64,")


def test_a_presentation_only_embeds_what_it_can_show():
    """A chart that isn't an embedded image, an oversize one and an unknown kind are left out, never fetched."""
    items = [{"kind": "image", "src": "https://example.test/chart.png"},           # a URL the deck would fetch
             {"kind": "image", "src": "data:image/png;base64," + "A" * present.MAX_IMAGE_CHARS},
             {"kind": "table", "columns": [], "rows": [[1]]},                      # nothing to show
             {"kind": "elephant"}, "not an object",
             {"kind": "table", "columns": [["a", "BIGINT"]], "rows": [[1]]}]
    slides = present.slides_from_items(items, "x")
    assert [s["kind"] for s in slides] == ["cover", "table"]
    # the slide cap holds
    many = [{"kind": "table", "columns": [["a", "BIGINT"]], "rows": [[1]]}] * (present.MAX_SLIDES + 10)
    assert len(present.slides_from_items(many, "x")) == present.MAX_SLIDES + 1


def test_an_empty_presentation_says_what_to_do():
    with pytest.raises(present.PresentError) as bad:
        present.present_html([], title="Empty")
    assert "pin a chart" in str(bad.value) and "📌" in str(bad.value)


def test_the_presentation_page_is_self_contained_and_editable():
    html = present.present_html(_items(), title="Inventory review", notebook="notebooks/inv.ipynb")
    assert html.startswith("<!doctype html>") and 'id="blendhouse-deck"' in html
    # the rows travel as JSON, never as HTML: a cell holding a script tag cannot close ours
    assert "<script>alert(1)</script>" not in html
    assert "\\u003cscript>alert(1)" in html
    assert json.loads(html.split('id="blendhouse-deck">')[1].split("</script>")[0]
                      .replace("\\u003c", "<"))["slides"][1]["rows"][2][0] == "<script>alert(1)</script>"
    # the story controls the user asked for, and nothing loaded from the network
    for control in ("＋ Slide", "▶ Present", "⬇ Download", "✕ Remove", "contenteditable"):
        assert control in html
    assert "http://" not in html and "https://" not in html
    assert "@media print" in html and 'prefers-color-scheme:dark' in html


def test_the_presentation_pages_own_script_parses():
    """The deck carries its editor inline; a syntax error there would only show in a browser."""
    import re
    import shutil
    import subprocess
    import tempfile

    node = shutil.which("node")
    if not node:
        pytest.skip("no node")
    script = re.findall(r"<script>(.*?)</script>", present._TEMPLATE, re.S)[-1]
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "deck.js")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(script)
        done = subprocess.run([node, "--check", path], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


def test_the_page_builds_a_presentation_from_what_the_notebook_rendered(app_client):
    made = app_client.post("/api/notebook/present",
                           json={"items": _items(), "title": "Inventory review", "notebook": "inv.ipynb"})
    assert made.status_code == 200
    assert "Inventory review" in made.json()["html"]
    empty = app_client.post("/api/notebook/present", json={"items": [], "title": "Nothing"})
    assert empty.status_code == 400 and "pin a chart" in empty.json()["detail"]


def test_a_table_cell_keeps_its_rows_in_the_cell_and_the_kernel_rebuilds_them():
    """The grid's table: the rows live in the cell's metadata, never as a wall of pandas code. The kernel turns
    them back into the DataFrame, with the same typing the cell's "Show the code" writes."""
    import pandas as pd

    meta = {sqlcells.METADATA_KEY: {"language": sqlcells.TABLE_LANGUAGE, "name": "owners",
                                    "columns": ["host", "risk", "note"],
                                    "rows": [["web-01", "91", "O'Brien"], ["db-02", "", "x"], ["api-03", "7", ""]]}}
    code = sqlcells.from_metadata("# a short line the user reads", meta)
    namespace = {"pd": pd}
    exec(code, namespace)  # noqa: S102 — the code this very function wrote
    frame = namespace["owners"]
    assert list(frame.columns) == ["host", "risk", "note"]
    assert frame["host"].tolist() == ["web-01", "db-02", "api-03"]
    assert frame["risk"].tolist()[0] == 91 and pd.isna(frame["risk"].tolist()[1])  # all numbers → a number column
    assert frame["note"].tolist()[0] == "O'Brien"  # quotes survive
    # a name that isn't an identifier falls back, an empty table still builds, and a plain cell is untouched
    empty = sqlcells.from_metadata("", {sqlcells.METADATA_KEY: {"language": "table", "name": "not a name",
                                                               "columns": ["a"], "rows": []}})
    assert empty.startswith("df = pd.DataFrame([], columns=['a'])")
    assert sqlcells.from_metadata("x = 1", None) == "x = 1"
    assert sqlcells.from_metadata("x = 1", {sqlcells.METADATA_KEY: {"language": "python"}}) == "x = 1"
