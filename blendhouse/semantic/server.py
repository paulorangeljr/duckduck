"""
A small web app for asking questions and collecting feedback on the answers.

``python -m blendhouse.semantic serve`` (or ``serve()`` / ``create_app()``)
runs it with FastAPI + uvicorn (``pip install "blendhouse[server]"``). One
HTML page (``webpage.PAGE``) over a JSON API:

==========================================  ==============================================
``POST /api/preview {question, reader}``    while typing: entity, answer kind, relevant tables by system
``POST /api/ask {question, user, reader, only_sources, entity, values_field, blocked_joins, in_scope}``  starts a conversation → its first result
``POST /api/answer {conversation_id, reply}`` answers the open clarification → next result
``POST /api/ask {..., background: true}``  the same, as a job → 202 ``{job_id}`` (also ``/api/answer``)
``GET  /api/jobs/{id}?since=n``              what it's doing: steps from n, what it has so far (decisions, SQL, rows read), the result
``POST /api/jobs/{id}/pause|resume|cancel``  stop at the next step / go on / give up (answers at once with what was done)
``POST /api/jobs/{id}/stop``  stop reading the sources and finish with what was read (a partial answer, said so)
``POST /api/all {conversation_id, background}``  the latest answer with every row, not just its sample (a job with ``background``)
``POST /api/columns {conversation_id, columns}``  the latest answer again with these extra fields (``column_options``)
``POST /api/feedback {search_id, verdict, categories, reason, expected, user, feedback_id}``
``GET  /api/searches``, ``/api/searches/{id}``  history / one search's decision trail
``GET  /api/stats``                          the dashboard numbers
``GET  /api/suggestions``                    catalog suggestions (``?all=1``: reviewed too)
``POST /api/suggestions/{id}/accept|dismiss``  apply (and reload) / set aside
``POST /api/evaluate``                       feedback → evaluation set → metrics + thresholds
``GET  /api/evaluation.json``                that evaluation set, to keep
``GET  /api/export.md``                      the still-failing questions, as a brief for a developer
``GET  /api/meta``                           categories, answer kinds, tables (+ icon kind), entities, values
``GET  /api/connections`` · ``GET /api/tables/nested?service=&refresh=1``  each connector started or why not · the tables behind catalogs (one connector's, or all)
``GET|DELETE /api/sql/cache``  the source cache: status / forget every kept read (``cache: false`` on /api/sql skips it)
``GET /api/sql/results/{id}[/csv]?offset&limit&sort&desc&q``  a query's whole result, paged / searched / sorted / as CSV
``POST /api/sql/explain {sql, language}``  what each source would be sent (push-down), nothing read
``POST /api/sql/python {sql, language}``  the query as a Python script / Jupyter notebook for another computer (install, masked blendhouse.json, code)
``POST /api/sql {sql, debug, background, cache}`` · ``GET /api/tables``  the SQL console (``allow_sql``, on by default; read-only, no files/network; ``background`` → a job)
``POST /api/takeover {conversation_id, name, full, user}``  "take over from here": the answer's rows as a table (an unrated answer → answered)
``POST /api/takeover/proposal {conversation_id}``  what that would give: suggested name, rows, columns, capped
``GET /api/views`` · ``POST /api/views/check {sql}`` · ``POST /api/views`` · ``POST /api/views/many`` · ``DELETE /api/views/{name}``  saved tables (a query kept as a table in blendhouse.json)
``GET  /api/config``                         blendhouse.json, secrets masked, + every option documented
``POST /api/config/validate {config}``       check an edited config without saving
``PUT  /api/config {config}``                save it (``allow_config_edit``; ``.bak`` kept) and reload
``GET  /api/catalog``                        the semantic catalog: its tables, their age, the tables not in it yet, each source's connection (``status``)
``POST /api/catalog/check {source}``         read one row of that source now: does it answer?
``POST /api/catalog/generate {force, only}``  draft it with the LLM, as a job (``allow_config_edit``) → 202
``GET  /api/catalog/jobs/{id}?since=n``      that job: running / done / failed, its log from line n, the result
==========================================  ==============================================

**It has no user accounts.** It answers from your data with your
credentials, so it listens on 127.0.0.1 by default. Set a ``token``
(``BLENDHOUSE_SERVER_TOKEN``) before exposing it to anyone else — every API
call then needs it (``X-Blendhouse-Token`` header); the page asks for it once.
"""

import json
import logging
import os
import secrets
import threading
import uuid
from collections import OrderedDict
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger("blendhouse.semantic.server")

#: Rows sent to the page per table (the full result stays available through the Python API).
MAX_ROWS = 500
MAX_CONVERSATIONS = 500
MAX_JOBS = 100


def create_app(
    factory: Callable[[], Any],
    store: Any,
    catalog_path: Optional[str] = None,
    learned_shapes_path: Optional[str] = None,
    min_support: int = 2,
    token: Optional[str] = None,
    console: Any = None,
    config_path: Optional[str] = None,
    allow_config_edit: bool = False,
    rebuild: Optional[Callable[[], Any]] = None,
    catalog_runner: Optional[Callable[[Any, Any], Any]] = None,
    catalog_info: Optional[Callable[[], Dict[str, Any]]] = None,
    notebook: Any = None,
):
    """
    ``factory`` builds the ``SemanticSearch`` (called again after an accepted
    suggestion changes the catalog or the wording); it must use ``store``.
    ``catalog_path`` / ``learned_shapes_path``: where accepted suggestions
    are written (without them, suggestions can be listed but not accepted).
    ``console``: an ``admin.SQLConsole`` for the SQL tab (``None``: no SQL
    tab). ``config_path``: the ``blendhouse.json`` the Config tab shows;
    saving it needs ``allow_config_edit``, and then ``rebuild()`` →
    ``(factory, console)`` reconnects everything from the saved file.
    ``catalog_runner(force, only)`` → a ``GenerationResult``: the Config
    tab's *Semantic catalog* card generates with it (as a background job,
    ``catalog_jobs``) — also gated by ``allow_config_edit``, since it
    rewrites the catalog file and spends LLM calls; ``catalog_info()`` →
    the file, the LLM and the limits it shows. ``notebook``: a
    ``blendhouse.notebook.NotebookServer`` — the Notebook tab (JupyterLab behind
    ``/notebook/``, see ``blendhouse.notebook.mount``); ``None``: no tab.
    """
    try:
        from fastapi import Body, FastAPI, HTTPException, Request
        from fastapi.responses import HTMLResponse, JSONResponse, Response
    except ImportError as exc:  # pragma: no cover - depends on the environment
        raise ImportError('the web app needs FastAPI and uvicorn: pip install "blendhouse[server]"') from exc

    from .engine import _json_default
    from .feedback import CATEGORIES, VERDICTS
    from .suggest import CatalogSuggester, apply_suggestion
    from .webpage import PAGE

    app = FastAPI(title="blendhouse semantic search", docs_url=None, redoc_url=None)
    state: Dict[str, Any] = {"search": factory(), "factory": factory, "console": console,
                             "conversations": OrderedDict()}
    lock = threading.RLock()  # conversations + reloads; searches themselves run concurrently

    def dump(payload: Any, status: int = 200) -> Response:
        # strict JSON: browsers reject NaN / Infinity (a NULL count from pandas arrives as NaN)
        return Response(json.dumps(_finite(payload), default=_json_default, allow_nan=False),
                        status_code=status, media_type="application/json")

    @app.middleware("http")
    async def check_token(request: Request, call_next):
        if token and request.url.path.startswith("/api/"):
            given = request.headers.get("x-blendhouse-token") or ""
            if not secrets.compare_digest(given, token):
                return JSONResponse({"error": "missing or wrong token"}, status_code=401)
        return await call_next(request)

    def payload(conv: Any) -> Dict[str, Any]:
        data = conv.result.to_dict()
        data["column_options"] = conv.search.column_options(conv.result)
        data["results"], truncated = data["results"][:MAX_ROWS], len(data["results"]) > MAX_ROWS
        for sec in data.get("sections") or []:
            if sec.get("results"):
                truncated |= len(sec["results"]) > MAX_ROWS
                sec["results"] = sec["results"][:MAX_ROWS]
        return {
            "conversation_id": conv.id, "done": conv.done, "rounds": conv.rounds,
            "transcript": conv.transcript, "history": conv.history, "truncated": truncated,
            "result": data,
        }

    def conversation(conversation_id: str):
        with lock:
            conv = state["conversations"].get(conversation_id)
        if conv is None:
            raise HTTPException(404, "conversation not found (the server restarted?) — ask again")
        return conv

    if notebook is not None:
        from ..notebook import mount

        mount(app, notebook, duck=lambda: (state["console"].source if state["console"] is not None
                                           else state["search"].duck))

    @app.get("/", response_class=HTMLResponse)
    def page() -> str:
        return PAGE

    def needs_catalog() -> Any:
        """The search, or 409 with how to get a catalog when there isn't one yet (a first run) — 403 when
        Ask is turned off."""
        search = state["search"]
        if getattr(search, "off", None):
            from .engine import AskOff

            raise HTTPException(403, str(AskOff(search.off)))
        if getattr(search, "setup", None):
            raise HTTPException(409, search.setup["message"])
        return search

    @app.get("/api/meta")
    def meta():
        search = state["search"]
        cat = search.catalog
        return dump({
            # no catalog yet (a first run): Ask explains; SQL, Config and drafting the catalog work
            "setup": getattr(search, "setup", None),
            # Ask turned off (semantic.enabled false / serve --no-ask): why; the page hides Ask and its tabs
            "ask_off": getattr(search, "off", None),
            "features": {"ask": not getattr(search, "setup", None) and not getattr(search, "off", None),
                         "sql": state["console"] is not None, "config": bool(config_path),
                         "config_edit": bool(config_path and allow_config_edit),
                         "catalog_generation": bool(catalog_runner is not None and allow_config_edit),
                         "saved_tables": bool(state["console"] is not None and config_path and allow_config_edit),
                         "notebook": notebook is not None},
            "source_icons": {n: search.source_icon(n) for n in cat.sources},
            "unavailable_sources": search.unavailable(),
            "texts": {"ask_anyway": search.texts.t("reply.ask_anyway")},
            "readers": {"available": search.readers, "default": search.reader,
                        "llm_unavailable": None if "llm" in search.readers else (
                            search.llm_reader_error or "no LLM configured (semantic.default_llm or extractor.llm)")},
            "verdicts": list(VERDICTS),
            "categories": CATEGORIES,
            "answer_shapes": {s: search.texts.t(f"answer_shape.{s}") if f"answer_shape.{s}" in search.texts.texts
                              else "a list of what matches" for s in search.shapes.descriptions},
            "sources": {n: s.description.strip() for n, s in cat.sources.items()},
            "entities": {n: e.description.strip() for n, e in cat.entities.items()},
            "activities": {n: a.description.strip() for n, a in cat.activities.items()},
            "values": {f"{s}.{f}": sorted(d.values) for s, src in cat.sources.items()
                       for f, d in src.fields.items() if d.values},
            "can_accept": bool(catalog_path and learned_shapes_path),
            "token_required": bool(token),
        })

    # -- questions as jobs: live steps, pause, cancel ---------------------------------------------

    from ..common.progress import Cancelled, Progress, tracking

    ask_jobs: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()

    def start_job(run: Callable[[], Any], render: Optional[Callable[[Any], Any]] = None,
                  on_cancel: Optional[Callable[[], None]] = None, log: Optional[list] = None) -> Any:
        """``run`` in a thread under a ``Progress``; ``render`` turns what it returns into the job's result
        (a conversation → ``payload``), ``on_cancel`` also stops what checkpoints can't (a DuckDB query),
        ``log`` is shown live."""
        progress = Progress()
        job = {"id": uuid.uuid4().hex[:16], "progress": progress, "conv": None, "error": None, "finished": False,
               "render": render or payload, "on_cancel": on_cancel, "log": log}

        def work() -> None:
            with tracking(progress):
                try:
                    job["conv"] = run()
                except Cancelled:
                    pass
                except HTTPException as exc:
                    job["error"] = {"status": exc.status_code, "message": str(exc.detail)}
                except ValueError as exc:
                    job["error"] = {"status": 400, "message": str(exc)}
                except Exception as exc:  # shown on the page, like a failed synchronous ask
                    logger.exception("question failed")
                    job["error"] = {"status": 500, "message": f"{type(exc).__name__}: {exc}"}
                finally:
                    job["finished"] = True

        with lock:
            ask_jobs[job["id"]] = job
            while len(ask_jobs) > MAX_JOBS:
                ask_jobs.popitem(last=False)
        threading.Thread(target=work, name=f"blendhouse-ask-{job['id']}", daemon=True).start()
        return dump({"job_id": job["id"]}, status=202)

    def the_job(job_id: str) -> Dict[str, Any]:
        with lock:
            job = ask_jobs.get(job_id)
        if job is None:
            raise HTTPException(404, "job not found (the server restarted?) — ask again")
        return job

    def job_view(job: Dict[str, Any], since: int = 0) -> Dict[str, Any]:
        view = {"job_id": job["id"], **job["progress"].to_dict(since)}
        if job["progress"].cancelled:
            view["state"] = "cancelled"
        elif job["finished"]:
            view["state"] = "failed" if job["error"] else "done"
            if job["conv"] is not None:
                view["result"] = job["render"](job["conv"])
            view["error"] = job["error"]
        if job["log"] is not None:
            view["log"] = list(job["log"])
        return view

    @app.get("/api/jobs/{job_id}")
    def job_status(job_id: str, since: int = 0):
        return dump(job_view(the_job(job_id), since))

    @app.post("/api/jobs/{job_id}/{action}")
    def job_action(job_id: str, action: str):
        job = the_job(job_id)
        if action not in ("pause", "resume", "cancel", "stop"):
            raise HTTPException(404, f"unknown action {action!r}: pause, resume, stop or cancel")
        if not job["finished"]:
            getattr(job["progress"], action)()
            if action == "cancel" and job["on_cancel"] is not None:
                job["on_cancel"]()
        return dump(job_view(job))

    @app.post("/api/ask")
    def ask(body: Dict[str, Any] = Body(...)):
        question = str(body.get("question") or "").strip()
        if not question:
            raise HTTPException(400, "empty question")
        search = needs_catalog()
        pins = checked_pins(body, search)
        if body.get("background"):
            return start_job(lambda: start_conversation(body, question, search, pins))
        return dump(payload(start_conversation(body, question, search, pins)))

    def checked_pins(body: Dict[str, Any], search: Any) -> Dict[str, Any]:
        """The choices sent with the question as pins — checked before anything runs (400 otherwise)."""
        entity = body.get("entity")
        if entity is not None and entity not in search.catalog.entities:
            raise HTTPException(400, f"unknown entity {entity!r}")
        try:
            pins = {"entity": entity} if entity else {}
            if body.get("in_scope"):  # "it is about the data — try anyway"
                pins["in_scope"] = True
            values_field = body.get("values_field")  # "about" a field: the one whose values the answer lists
            if values_field is not None:
                if not isinstance(values_field, str) or not search.catalog.has_field(values_field):
                    raise ValueError(f"values_field: {values_field!r} isn't a source.field name")
                pins["values_field"] = values_field
                pins[f"source:{values_field.split('.')[0]}"] = True
            for pair in body.get("blocked_joins") or []:  # joins the user unticked: routed around, never used
                if (not isinstance(pair, (list, tuple)) or len(pair) != 2
                        or not all(isinstance(r, str) and search.catalog.has_field(r) for r in pair)):
                    raise ValueError(f"blocked_joins: {pair!r} isn't a pair of source.field names")
                pins[f"join:{pair[0]}={pair[1]}"] = False
            only = body.get("only_sources")
            search._check_scope(list(only) if only is not None else None)
            search.check_reader(body.get("reader") or None)
            if "sample" in body:
                from .engine import _check_sample

                _check_sample(body["sample"])
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return pins

    def start_conversation(body: Dict[str, Any], question: str, search: Any, pins: Dict[str, Any]) -> Any:
        only = body.get("only_sources")
        try:
            extra = {"sample": body["sample"]} if "sample" in body else {}
            conv = search.conversation(question, user=body.get("user") or None,
                                       only_sources=list(only) if only is not None else None,
                                       pinned=pins or None, reader=body.get("reader") or None, **extra)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        with lock:
            convs = state["conversations"]
            convs[conv.id] = conv
            while len(convs) > MAX_CONVERSATIONS:
                convs.popitem(last=False)
        return conv

    @app.post("/api/preview")
    def preview(body: Dict[str, Any] = Body(...)):
        question = str(body.get("question") or "").strip()
        if len(question) < 3 or getattr(state["search"], "setup", None) or getattr(state["search"], "off", None):
            return dump({"question": question, "systems": [], "sources": [], "entity": None})
        try:
            return dump(state["search"].preview(question, reader=body.get("reader") or None))
        except Exception as exc:  # a preview is a hint: never an error on screen while typing
            logger.info("preview failed: %s", exc)
            return dump({"question": question, "error": str(exc), "systems": [], "sources": [], "entity": None})

    @app.post("/api/answer")
    def answer(body: Dict[str, Any] = Body(...)):
        conv = conversation(str(body.get("conversation_id")))
        if conv.done:
            raise HTTPException(409, "nothing to answer: this conversation has no open question")
        reply = str(body.get("reply") or "")
        if body.get("background"):
            def run() -> Any:
                conv.answer(reply)
                return conv

            return start_job(run)
        conv.answer(reply)
        return dump(payload(conv))

    @app.post("/api/columns")
    def columns(body: Dict[str, Any] = Body(...)):
        conv = conversation(str(body.get("conversation_id")))
        wanted = body.get("columns") or []
        if not isinstance(wanted, list):
            raise HTTPException(400, "columns: a list of source.field names")

        def run() -> Any:
            try:
                conv.with_columns([str(c) for c in wanted])
            except ValueError as exc:
                raise HTTPException(400, str(exc))
            return conv

        if body.get("background"):  # the rows aren't kept any more: read again, with its steps shown
            return start_job(run)
        return dump(payload(run()))

    @app.post("/api/all")
    def fetch_all(body: Dict[str, Any] = Body(...)):
        conv = conversation(str(body.get("conversation_id")))

        def run() -> Any:
            try:
                conv.fetch_all()
            except ValueError as exc:
                raise HTTPException(400, str(exc))
            return conv

        if body.get("background"):
            return start_job(run)
        return dump(payload(run()))

    @app.post("/api/feedback")
    def feedback(body: Dict[str, Any] = Body(...)):
        try:
            feedback_id = store.record_feedback(
                str(body.get("search_id")), str(body.get("verdict")), body.get("categories") or [],
                str(body.get("reason") or ""), body.get("expected") or None, body.get("user") or None,
                feedback_id=body.get("feedback_id") or None)
        except KeyError as exc:
            raise HTTPException(404, str(exc))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return dump({"id": feedback_id})

    @app.get("/api/searches")
    def searches(limit: int = 100, reader: str = ""):
        return dump(store.searches(limit=min(max(limit, 1), 1000), reader=reader or None).to_dict(orient="records"))

    @app.get("/api/searches/{search_id}")
    def one_search(search_id: str):
        row = store.search(search_id)
        if row is None:
            raise HTTPException(404, "no such search")
        return dump(row)

    @app.get("/api/stats")
    def stats():
        s = store.stats()
        return dump({k: (v.to_dict(orient="records") if hasattr(v, "to_dict") else v) for k, v in s.items()})

    def suggester():
        search = state["search"]
        return CatalogSuggester(store, search.catalog, search.shapes, min_support=min_support)

    @app.get("/api/suggestions")
    def suggestions(all: int = 0):
        items = suggester().suggest(include_reviewed=bool(all))
        questions = {}
        for s in items:
            for sid in s.evidence:
                if sid not in questions:
                    row = store.search(sid)
                    questions[sid] = row["question"] if row else sid
        return dump([{**s.to_dict(), "questions": [questions[i] for i in s.evidence]} for s in items])

    def find(suggestion_id: str):
        match = next((s for s in suggester().suggest(include_reviewed=True) if s.id == suggestion_id), None)
        if match is None:
            raise HTTPException(404, "no such suggestion (already applied, or its feedback changed)")
        return match

    @app.post("/api/suggestions/{suggestion_id}/accept")
    def accept(suggestion_id: str, body: Dict[str, Any] = Body(default={})):
        if not (catalog_path and learned_shapes_path):
            raise HTTPException(409, "this server wasn't given a catalog path to write to")
        s = find(suggestion_id)
        with lock:
            try:
                what = apply_suggestion(s, catalog_path, learned_shapes_path)
            except ValueError as exc:
                raise HTTPException(400, str(exc))
            store.record_review(s.id, "accepted", body.get("user") or None, what)
            state["search"] = state["factory"]()  # the new catalog / wording, from now on
        logger.info("suggestion %s accepted: %s", s.id, what)
        return dump({"applied": what})

    @app.post("/api/suggestions/{suggestion_id}/dismiss")
    def dismiss(suggestion_id: str, body: Dict[str, Any] = Body(default={})):
        s = find(suggestion_id)
        store.record_review(s.id, "dismissed", body.get("user") or None, str(body.get("reason") or ""))
        return dump({"dismissed": s.id})

    @app.post("/api/evaluate")
    def evaluate_feedback(body: Optional[Dict[str, Any]] = Body(None)):
        from .evaluation import calibrate_thresholds, compare_readers, evaluate

        dataset = store.to_evaluation()
        if not dataset:
            return dump({"size": 0, "note": "no rated questions yet"})
        needs_catalog()
        search = state["factory"]()  # its own instance: calibration sets thresholds to 0 for a while
        readers = [r for r in ((body or {}).get("readers") or []) if r in search.readers]
        report = evaluate(search, dataset, execute=False)
        calibration = calibrate_thresholds(search, dataset)
        # the same rated questions through each mode chosen: which reads them best, asks back least, costs least
        compared = {r: rep.metrics for r, rep in compare_readers(search, dataset, readers).items()} if readers else {}
        return dump({
            "size": len(dataset),
            "readers": compared,
            "metrics": report.metrics,
            "misses": [{"question": c.question, "status": c.status, "error": c.error}
                       for c in report.cases
                       if False in (c.source_ok, c.entity_ok, c.activity_ok, c.shape_ok) or c.error],
            "calibration": calibration.summary(),
            "thresholds": calibration.thresholds,
        })

    @app.get("/api/export.md")
    def export_md(redact: int = 0, since_days: int = 0):
        import datetime as dt

        from .export import build_export

        since = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(days=since_days) \
            if since_days else None
        built = build_export(store, suggester().suggest(), since=since, redact=bool(redact))
        return Response(built["markdown"], media_type="text/markdown; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="feedback_export.md"'})

    @app.get("/api/evaluation.json")
    def evaluation_set():
        return Response(json.dumps(store.to_evaluation(), indent=2, ensure_ascii=False),
                        media_type="application/json",
                        headers={"Content-Disposition": 'attachment; filename="feedback_evaluation.json"'})

    # -- SQL console ---------------------------------------------------------------------------

    def the_console():
        if state["console"] is None:
            raise HTTPException(403, "the SQL tab is off — the server was started with --no-sql (serve(allow_sql=False))")
        return state["console"]

    @app.post("/api/sql")
    def run_sql(body: Dict[str, Any] = Body(...)):
        """``debug``: the log at DEBUG; ``background``: as a job (live steps and log, pause / cancel) → 202."""
        console, sql, debug = the_console(), str(body.get("sql") or ""), bool(body.get("debug"))
        language = str(body.get("language") or "sql").lower()  # "kql": translated first (or sent to ADX as it is)
        cache = body.get("cache", True) is not False  # false: read every source again ("Run without cache")
        if body.get("background"):
            log: list = []
            return start_job(lambda: console.run(sql, debug=debug, log=log, language=language, cache=cache),
                             render=lambda r: r, on_cancel=console.interrupt, log=log)
        return dump(console.run(sql, debug=debug, language=language, cache=cache))

    @app.post("/api/sql/explain")
    def explain_sql(body: Dict[str, Any] = Body(...)):
        """``{sql, language}`` → what each source would be sent, and what would stay with DuckDB — nothing is read."""
        language = str(body.get("language") or "sql").lower()
        return dump(the_console().explain(str(body.get("sql") or ""), language=language))

    @app.post("/api/sql/python")
    def sql_as_python(body: Dict[str, Any] = Body(...)):
        """``{sql, language}`` → the same query as a script / notebook for another computer: install line, a
        masked blendhouse.json of the connectors it reads, the code — nothing is read."""
        language = str(body.get("language") or "sql").lower()
        return dump(the_console().python_code(str(body.get("sql") or ""), language=language))

    @app.get("/api/sql/cache")
    def sql_cache():
        """The source cache: enabled, ttl, reads kept."""
        return dump(the_console().cache_status())

    @app.delete("/api/sql/cache")
    def clear_sql_cache():
        """Forgets every kept read."""
        console = the_console()
        return dump({"cleared": console.clear_cache(), **console.cache_status()})

    @app.post("/api/sql/translate")
    def kql_translate(body: Dict[str, Any] = Body(...)):
        """``{kql}`` → the SQL it runs as (``route``: translated, or native on an ADX connector) — Save as table in KQL."""
        from ..kql import KqlError, KqlUnavailable

        console = the_console()
        try:
            return dump(console.kql.to_sql(str(body.get("kql") or ""), console.duck).to_dict())
        except (KqlError, KqlUnavailable) as exc:
            raise HTTPException(400, str(exc))

    @app.get("/api/sql/kql")
    def kql_status():
        """Whether the SQL tab can take KQL: the translator (the kql extension) and the ADX connectors it runs on natively."""
        return dump(the_console().kql_status())

    @app.get("/api/sql/results/{result_id}")
    def sql_result_page(result_id: str, offset: int = 0, limit: int = 200, sort: Optional[str] = None,
                        desc: int = 0, q: Optional[str] = None):
        """A page of a query's whole result (the last few are kept): searched, sorted — the result viewer."""
        try:
            return dump(the_console().page(result_id, offset, limit, sort, bool(desc), q))
        except KeyError as exc:
            raise HTTPException(404, str(exc).strip("'\""))

    @app.get("/api/sql/results/{result_id}/csv")
    def sql_result_csv(result_id: str, sort: Optional[str] = None, desc: int = 0, q: Optional[str] = None,
                       columns: Optional[str] = None):
        """All of it as CSV, searched / sorted / cut to ``columns`` (comma-separated) as the viewer shows it."""
        try:
            text = the_console().csv(result_id, sort, bool(desc), q, [c for c in (columns or "").split(",") if c] or None)
        except KeyError as exc:
            raise HTTPException(404, str(exc).strip("'\""))
        return Response(text, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="result.csv"'})

    @app.get("/api/tables")
    def tables():
        return dump(the_console().tables())

    # -- saved tables: a query kept as a table in blendhouse.json (blendhouse.views) ----------------------

    def saved_tables_off() -> Optional[str]:
        if not config_path:
            return "there's no blendhouse.json to keep it in (the server wasn't started from a config file)"
        if not allow_config_edit:
            return "saving writes blendhouse.json: start the server with --edit-config (serve(allow_config_edit=True))"
        return None

    @app.get("/api/views")
    def list_views():
        from ..views import describe

        source = the_console().source
        return dump({"views": [describe(source, n) for n in sorted(source.views)],
                     "failed": dict(source.failed_views), "off": saved_tables_off()})

    @app.get("/api/views/{name}")
    def get_view(name: str):
        """One saved table — what ✎ Edit opens (not the whole list: thousands take seconds) — and ``readers``:
        the saved queries that read it (renaming or removing it breaks them)."""
        import re as _re

        from ..views import canonical_name, describe

        source = the_console().source
        name = canonical_name(name)
        if name not in source.views:
            raise HTTPException(404, f"“{name}” isn't a saved table any more")
        word = _re.compile(rf"(^|[^A-Za-z0-9_.]){_re.escape(name)}(?![A-Za-z0-9_])", _re.IGNORECASE)
        readers = [n for n, d in source.views.items() if n != name and d.get("sql") and word.search(d["sql"])]
        return dump({**describe(source, name), "readers": sorted(readers)})

    @app.post("/api/views/check")
    def check_view(body: Dict[str, Any] = Body(...)):
        """What saving this query would make: bound (a table function's arguments) or a query, and a name."""
        from ..views import kind_of, read_only_reason, suggested_name, suggested_place

        source, sql = the_console().source, str(body.get("sql") or "")
        reason = read_only_reason(sql)
        if reason:
            return dump({"error": reason})
        try:
            definition = source.view_from_sql(sql)
        except ValueError as exc:  # an address whose service didn't start, a table it doesn't have
            return dump({"error": str(exc)})
        address = source.address_of(definition["table"], definition["args"]) if definition.get("table") else None
        # where it would go: connector / database / name — the page's picker starts there
        place = suggested_place(source, definition, sql)
        return dump({"kind": kind_of(definition), **definition, "address": address,
                     "name": suggested_name(source, definition) if definition.get("table") else
                     ".".join(p for p in (place["connector"], place["database"], place["name"]) if p),
                     "place": place, "off": saved_tables_off()})

    @app.post("/api/views")
    def create_view(body: Dict[str, Any] = Body(...)):
        """``{name, sql | table + args, description, replace, previous}`` → registered now, written to blendhouse.json.
        ``previous``: editing that saved table (same name → replaced; another → renamed)."""
        from .. import views as saved

        source = the_console().source
        off = saved_tables_off()
        if off:
            raise HTTPException(403, off)
        raw = {k: body[k] for k in ("table", "args", "sql", "description") if body.get(k) not in (None, "", {})}
        if raw.get("sql") and not raw.get("table"):
            try:
                found = source.view_from_sql(raw["sql"])  # a plain table-function call is kept bound: push-down stays
            except ValueError as exc:
                raise HTTPException(400, str(exc))
            raw = {**found, **({"description": raw["description"]} if raw.get("description") else {})}
        name = saved.canonical_name(str(body.get("name") or ""))
        # editing: ``previous`` is the name it had — the same name replaces it, a new one renames it
        renamed_from = saved.canonical_name(str(body.get("previous") or "")) or None
        if renamed_from is not None and renamed_from not in source.views:
            raise HTTPException(404, f"{renamed_from!r} isn't a saved table")
        if renamed_from == name:
            renamed_from = None
            body = {**body, "replace": True}
        previous = source.views.get(name)
        old = source.views.get(renamed_from) if renamed_from else None
        if renamed_from:  # frees its registered name: sn_incident → sn.incident is the same table underneath
            saved.unregister(source, renamed_from)
        try:
            definition = source.register_view(name, raw, replace=bool(body.get("replace")))
        except (ValueError, LookupError) as exc:
            if renamed_from:
                source.register_view(renamed_from, old)
            raise HTTPException(400, str(exc).strip("'\""))
        try:
            saved.save(config_path, name, definition)
            if renamed_from:
                saved.remove(config_path, renamed_from)
        except Exception as exc:  # not kept: undo, so the page and the file agree
            saved.unregister(source, name)
            if previous is not None:
                source.register_view(name, previous)
            if renamed_from:
                source.register_view(renamed_from, old)
            raise HTTPException(500, f"couldn't write {config_path}: {exc}")
        return dump(saved.describe(source, name))

    @app.post("/api/views/many")
    def create_views(body: Dict[str, Any] = Body(...)):
        """``{items: [{table, args, name?, description?}], background?}`` — "Register all": each gets a name (the
        suggested one unless given); one already saved (same table and arguments) is skipped; one write to
        blendhouse.json. Every item, however many. ``background``: as a job (progress per table, cancel → nothing
        saved) → 202."""
        from ..common import progress
        from .. import views as saved
        from ..common.progress import Cancelled

        source = the_console().source
        off = saved_tables_off()
        if off:
            raise HTTPException(403, off)
        items = body.get("items")
        if not isinstance(items, list) or not items:
            raise HTTPException(400, "items: a list of {table, args}")

        def register_all() -> Dict[str, Any]:
            created: Dict[str, Dict[str, Any]] = {}
            skipped = []
            total = len(items)
            progress.step("saving", f"Saving {total} table{'s' if total != 1 else ''}")
            try:
                for i, item in enumerate(items, 1):
                    if i % 25 == 0 or i == total:
                        progress.update(f"Saving {i} of {total}")
                        progress.checkpoint()  # cancel: what was registered so far is taken back below
                    if not isinstance(item, dict) or not item.get("table"):
                        skipped.append({"item": item, "why": "not {table, args}"})
                        continue
                    args = item.get("args") or {}
                    already = saved.saved_as(source, str(item["table"]).lower(), args)
                    if already:
                        skipped.append({"table": item["table"], "args": args, "why": f"already saved as {already}"})
                        continue
                    raw = {"table": item["table"], "args": args,
                           **({"description": item["description"]} if item.get("description") else {})}
                    name = saved.canonical_name(str(item.get("name") or saved.suggested_name(source, saved.clean_definition(raw))))
                    try:
                        created[name] = source.register_view(name, raw)
                    except (ValueError, LookupError) as exc:
                        skipped.append({"table": item["table"], "args": args, "why": str(exc).strip("'\"")})
                if created:
                    progress.step("writing", f"Writing {len(created)} to blendhouse.json")
                    saved.save_many(config_path, created)
            except BaseException as exc:
                for name in created:
                    saved.unregister(source, name)
                if isinstance(exc, (Cancelled, HTTPException)):
                    raise
                raise HTTPException(500, f"couldn't write {config_path}: {exc}") from exc
            return {"created": [saved.describe(source, n) for n in created], "skipped": skipped}

        if body.get("background"):
            return start_job(register_all, render=lambda r: r)
        return dump(register_all())

    @app.post("/api/views/move")
    def move_views(body: Dict[str, Any] = Body(...)):
        """``{names, database, connector?}`` — saved tables moved (renamed) into another database of their
        connector, in one write. A name that's a table behind an expanded catalog (another one) is refused."""
        from .. import views as saved

        console = the_console()
        source = console.source
        off = saved_tables_off()
        if off:
            raise HTTPException(403, off)
        names = body.get("names")
        if not isinstance(names, list) or not names:
            raise HTTPException(400, "names: a list of saved tables")
        behind = {}  # addresses of the tables behind the catalogs read so far
        for entry in list(console._nested.values()):
            for t in entry[1]:
                if t.get("address"):
                    behind[t["address"].lower()] = (t["table"], {k: str(v) for k, v in (t.get("args") or {}).items()})

        def taken(new: str, definition: Dict[str, Any]) -> Optional[str]:
            other = behind.get(new.lower())
            mine = (definition.get("table"), {k: str(v) for k, v in (definition.get("args") or {}).items()})
            return f"{new} is a table behind the catalog — it would hide it" if other and other != mine else None

        try:
            out = saved.move(source, config_path, [str(n) for n in names], body.get("database"),
                             body.get("connector"), taken=taken)
        except OSError as exc:
            raise HTTPException(500, f"couldn't write {config_path}: {exc}")
        return dump(out)

    @app.delete("/api/views/{name}")
    def delete_view(name: str):
        from .. import views as saved

        source = the_console().source
        off = saved_tables_off()
        if off:
            raise HTTPException(403, off)
        name = saved.canonical_name(name)
        if name not in source.views and name not in source.failed_views:
            raise HTTPException(404, f"{name!r} isn't a saved table")
        if name in source.views:
            saved.unregister(source, name)
        source.failed_views.pop(name, None)
        saved.remove(config_path, name)
        return dump({"removed": name})

    @app.get("/api/connections")
    def connections():
        """Each connector in blendhouse.json: started or not (and why), how many tables it registered."""
        configured = None
        if config_path:
            try:
                with open(config_path, "r", encoding="utf-8") as f:
                    configured = (json.load(f) or {}).get("services") or {}
            except (OSError, ValueError):
                configured = None
        return dump(the_console().connections(configured))

    @app.get("/api/tables/nested")
    def nested_tables(refresh: int = 0, service: Optional[str] = None):
        """The tables behind catalogs (glue_tables → glue_table(...), …) — the SQL tab's expanded catalog, of every connector or one."""
        from ..views import saved_as
        from .admin import _nested_id, nested_group

        console = the_console()
        found = console.nested(refresh=bool(refresh), service=service or None)
        # which of them are already saved tables — the page marks them and "Register all" skips them;
        # database / name: the page groups a catalog's tables by database (thousands of tables stay browsable)
        tables = []
        for t in found["tables"]:
            database, name = nested_group(console.source, t["table"], t["args"])
            tables.append({**t, "saved_as": saved_as(console.source, t["table"], t["args"]),
                           "database": database, "name": name, "id": _nested_id(t)})
        return dump({**found, "tables": tables})

    @app.post("/api/takeover/proposal")
    def takeover_proposal(body: Dict[str, Any] = Body(...)):
        from .takeover import proposal

        the_console()
        conv = conversation(str(body.get("conversation_id")))
        try:
            return dump(proposal(state["search"], conv.result))
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @app.post("/api/takeover")
    def takeover(body: Dict[str, Any] = Body(...)):
        the_console()  # the rows are for the SQL tab: no console, nothing to query them with
        conv = conversation(str(body.get("conversation_id")))
        name = body.get("name")
        try:
            taken = state["search"].take_over(conv.result, name=str(name) if name else None,
                                              full=body.get("full", True) is not False,
                                              user=body.get("user") or None)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return dump(taken.to_dict())

    # -- blendhouse.json -----------------------------------------------------------------------

    from .admin import config_reference, mask, save_config, unmask, validate_config

    def read_config() -> Dict[str, Any]:
        if not config_path:
            raise HTTPException(404, "this server wasn't started from a config file")
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return {}
        except ValueError as exc:
            raise HTTPException(500, f"{config_path} isn't valid JSON: {exc}")

    @app.get("/api/config")
    def get_config():
        return dump({"path": config_path, "config": mask(read_config()), "editable": allow_config_edit,
                     "reference": config_reference()})

    @app.post("/api/config/validate")
    def check_config(body: Dict[str, Any] = Body(...)):
        try:
            data = unmask(body.get("config"), read_config())
        except ValueError as exc:
            return dump({"errors": [str(exc)], "warnings": []})
        return dump(validate_config(data, config_path or ""))

    @app.put("/api/config")
    def put_config(body: Dict[str, Any] = Body(...)):
        if not allow_config_edit:
            raise HTTPException(403, "editing is off — start the server with --edit-config "
                                     "(serve(allow_config_edit=True))")
        read_config()
        try:
            saved = save_config(config_path, body.get("config"))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        saved["reloaded"] = False
        if rebuild is not None:
            with lock:
                try:
                    new_factory, new_console = rebuild()
                    state["search"], state["factory"] = new_factory(), new_factory
                    state["console"] = new_console
                    state["conversations"].clear()
                    saved["reloaded"] = True
                except Exception as exc:  # the file is saved (and .bak kept); say why it didn't take
                    saved["reload_error"] = f"{type(exc).__name__}: {exc}"
        logger.info("config saved to %s (reloaded: %s)", config_path, saved["reloaded"])
        return dump(saved)

    # -- the semantic catalog: generate it from the page ------------------------------------

    from .catalog_jobs import CatalogJobs

    def reload_after_generation(_result: Any) -> None:
        with lock:
            state["search"] = state["factory"]()  # the new catalog, from now on
            state["conversations"].clear()

    jobs = CatalogJobs(catalog_runner, on_changed=reload_after_generation) if catalog_runner else None
    state["catalog_jobs"] = jobs

    def generation_off() -> Optional[str]:
        if catalog_runner is None:
            return "this server wasn't started from a config file (blendhouse.json), so it can't generate a catalog"
        if not allow_config_edit:
            return ("generating rewrites the catalog file and calls the LLM once per table — start the server "
                    "with --edit-config (serve(allow_config_edit=True)) to do it from here")
        return None

    @app.post("/api/catalog/check")
    def catalog_check(body: Dict[str, Any] = Body(...)):
        try:
            return dump(state["search"].check_source(str(body.get("source") or "")))
        except KeyError as exc:
            raise HTTPException(404, str(exc.args[0]))

    @app.get("/api/catalog")
    def catalog_status():
        search = state["search"]
        sources = []
        for name, src in search.catalog.sources.items():
            sources.append({
                "name": name, "table": src.table, "args": src.args, "relation": bool(src.relation),
                "fields": len(src.fields), "description": (src.description or "").split("\n")[0][:200],
                "generated_at": src.generated_at.isoformat(timespec="seconds") if src.generated_at else None,
                "generated_by": src.generated_by, "notes": bool(src.notes or any(f.notes for f in src.fields.values())),
                "service": search.duck.service_of.get(src.table) if search.duck is not None and src.table else None,
            })
        bound = {s["table"] for s in sources if s["table"] and not s["args"]}
        missing = []
        if search.duck is not None:
            try:
                listed = search.duck.list_tables(kind="table")
                missing = [n for n in listed["name"] if n not in bound and search.duck.service_of.get(n) != "taken over"]
            except Exception as exc:  # the card still shows the catalog
                logger.info("catalog status: couldn't list tables (%s)", exc)
        info = {}
        if catalog_info is not None:
            try:
                info = catalog_info()
            except Exception as exc:
                info = {"error": f"{type(exc).__name__}: {exc}"}
        latest = jobs.latest() if jobs else None
        return dump({"sources": sources, "not_in_catalog": missing, "status": search.source_status(),
                     "info": info, "off": generation_off(),
                     "job": latest.to_dict() if latest else None})

    @app.post("/api/catalog/generate")
    def catalog_generate(body: Optional[Dict[str, Any]] = Body(None)):
        off = generation_off()
        if off:
            raise HTTPException(403, off)
        body = body or {}
        force, only = body.get("force", False), body.get("only") or None
        if not (isinstance(force, bool) or (isinstance(force, list) and all(isinstance(f, str) for f in force))):
            raise HTTPException(400, "force: true/false, or a list of table names")
        if only is not None and not (isinstance(only, list) and all(isinstance(o, str) for o in only)):
            raise HTTPException(400, "only: a list of table names")
        try:
            job = jobs.start(force=force or False, only=only)
        except RuntimeError as exc:
            raise HTTPException(409, str(exc))
        return dump(job.to_dict(), status=202)

    @app.get("/api/catalog/jobs/{job_id}")
    def catalog_job(job_id: str, since: int = 0):
        job = jobs.get(job_id) if jobs else None
        if job is None:
            raise HTTPException(404, f"no catalog job {job_id!r}")
        return dump(job.to_dict(since=since))

    app.state.blendhouse = state
    app.state.current_search = lambda: state["search"]  # serve() says at startup whether Ask is set up
    return app


def _finite(value: Any) -> Any:
    """NaN / ±Infinity → ``None``, anywhere in a JSON-bound structure (numpy floats included)."""
    import math

    if isinstance(value, dict):
        return {k: _finite(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite(v) for v in value]
    if isinstance(value, float) or type(value).__name__.startswith("float"):
        try:
            return None if not math.isfinite(float(value)) else value
        except (TypeError, ValueError):
            return value
    return value


class QuietPolling(logging.Filter):
    """Drops the access-log lines of the page's own polling — ``GET /api/jobs/<id>`` (and the catalog and
    register jobs) answered 200, several a second while a query runs — so the log shows the requests that
    matter. A failed poll (4xx/5xx) still shows."""

    POLLED = ("/api/jobs/", "/api/catalog/jobs/")

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args if isinstance(record.args, tuple) else ()
        if len(args) >= 5 and args[1] == "GET" and str(args[4]) == "200":
            return not str(args[2]).startswith(self.POLLED)
        return True


def run(app: Any, host: str = "127.0.0.1", port: int = 8765) -> None:  # pragma: no cover - blocks
    try:
        import uvicorn
    except ImportError as exc:
        raise ImportError('the web app needs FastAPI and uvicorn: pip install "blendhouse[server]"') from exc
    if host not in ("127.0.0.1", "localhost", "::1") and not os.environ.get("BLENDHOUSE_SERVER_TOKEN"):
        logger.warning("serving on %s without a token: anyone who can reach it can query your data "
                       "(set BLENDHOUSE_SERVER_TOKEN)", host)
    logging.getLogger("uvicorn.access").addFilter(QuietPolling())
    uvicorn.run(app, host=host, port=port)
