"""
ServiceNow Table API wrapper for use with DuckAPI.

Authenticates via HTTP Basic auth (``ServiceNow(...)``) or OAuth2
client-credentials (``ServiceNow.from_oauth2(...)``) and queries any
ServiceNow table through the Table API, plus dedicated methods with real
server-side push-down for the tables most commonly queried (incidents,
problems, changes, users, CIs).

Many enterprise ServiceNow deployments front the API with an external
identity provider (e.g. Azure AD issuing the OAuth2 token) and/or an API
gateway that isn't ``{instance}.service-now.com`` at all — ``from_oauth2``
takes the token URL and the data API's base URL as separate, fully
independent parameters to cover that, rather than assuming ServiceNow's
own ``/oauth_token.do`` and ``/api/now`` path.

Usage convention
-----------------
Same convention as the rest of ``blendhouse``: ``FROM func(param=val)`` is
for **structural** parameters (here, only ``table_name`` on the generic
``table()`` method — everything else has a fixed table). Column filters
(``state``, ``priority``, ``assigned_to``, etc.) belong in ``WHERE`` and
are pushed down as ``sysparm_query`` — ServiceNow's own encoded query
syntax (``field=value^field2=value2`` for AND, ``^OR`` for OR).

Supported query examples
-------------------------
::

    # Any table, via the generic method — table_name is structural
    SELECT * FROM table(table_name='incident') WHERE priority = '1' LIMIT 50

    # Dedicated methods with real push-down
    SELECT * FROM incidents WHERE state = '2' AND priority = '1'
    SELECT * FROM problems WHERE state = 'open'
    SELECT * FROM change_requests WHERE type = 'normal'
    SELECT * FROM users WHERE active = 'true'
    SELECT * FROM cmdb_ci WHERE sys_class_name = 'cmdb_ci_server'

Notes on the Table API
-----------------------
- Pagination uses ``sysparm_limit``/``sysparm_offset`` — no
  ``page``/``totalPages`` like InsightVM, no ``@odata.nextLink`` like
  Graph. ``_iter_pages`` increments ``sysparm_offset`` until a page comes
  back smaller than the page size.
- ``sysparm_query`` is ServiceNow's own encoded query language, not SQL:
  ``^`` joins conditions with AND, ``^OR`` with OR, ``^NQ`` groups
  conditions with OR between groups. Dedicated methods below build a
  simple ``^``-joined equality query from their kwargs; pass a raw string
  via ``query=`` on ``table()`` for anything more advanced (``!=``,
  ``STARTSWITH``, ``CONTAINS``, date ranges, etc.).
"""

import re
import threading
from datetime import datetime, timedelta
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pandas as pd
import requests

from ...common import slicing
from ...common.kinds import catalog
from ...common.logs import PageProgress, get_logger, instrument_session, log_http
from ...common.retry import RetryPolicy, send
from ...common.pushdown import Condition, parse_like, require_like, sortable
from ...common.sparkplan import spark_plan
from ...common.idempotency import checkpoint

#: date columns ServiceNow sorts by (``ORDERBY``) — dates only: its text order follows the database's collation.
#: Values come back as ``YYYY-MM-DD HH:MM:SS`` (UTC), which sort as text exactly as the dates do.
_SORT_ANY = ("sys_created_on", "sys_updated_on")
_SORT_TASK = _SORT_ANY + ("opened_at", "closed_at", "resolved_at", "due_date", "work_start", "work_end")
_SORT_CHANGE = _SORT_TASK + ("start_date", "end_date")
_SORT_USER = _SORT_ANY + ("last_login_time",)

#: one token request at a time (a lock kept off the instance: the connector is pickled for Spark)
_TOKEN_LOCK = threading.Lock()
#: the total (X-Total-Count) of this thread's last request — not the instance's: pages run in threads at once
_COUNTED = threading.local()

logger = get_logger("servicenow")


def _check_timezone(name: Optional[str]) -> Optional[str]:
    """An IANA timezone name ("America/Sao_Paulo", "UTC"), checked; None stays None."""
    if name is None:
        return None
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        ZoneInfo(str(name))
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"timezone {name!r} isn't a timezone name — use one like \"America/Sao_Paulo\", "
                         "\"Europe/Lisbon\" or \"UTC\"") from None
    return str(name)


_MOMENT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}(:\d{2}(\.\d+)?)?)?(Z|[+-]\d{2}:?\d{2})?$")


def _moment(value: Any) -> Optional[datetime]:
    """A date / timestamp value as an aware datetime — without an offset, UTC: what the Table API returns
    (``sysparm_display_value=false``), so a watermark read from the data compares as it was read."""
    from datetime import date, timezone as tz

    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, date):
        moment = datetime(value.year, value.month, value.day)
    elif isinstance(value, str) and _MOMENT_RE.match(value.strip()):
        try:
            moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=tz.utc)


def _date_generate(moment: datetime, timezone: str, op: str) -> str:
    """The moment in the API user's timezone, as ``javascript:gs.dateGenerate('yyyy-MM-dd','HH:mm:ss')`` — the
    form ServiceNow reads in that user's timezone whatever their date format. Whole seconds, rounded so the
    comparison keeps every row (a superset: DuckDB re-applies the exact one)."""
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    local = moment.astimezone(ZoneInfo(timezone))
    if local.microsecond and op in ("lt", "lte"):
        local += timedelta(seconds=1)
    local = local.replace(microsecond=0)
    return f"javascript:gs.dateGenerate('{local:%Y-%m-%d}','{local:%H:%M:%S}')"


class ServiceNow:
    """
    Client for the ServiceNow Table API.

    This constructor is HTTP Basic auth. For OAuth2 client-credentials
    (Azure AD, ServiceNow's own OAuth2 endpoint, or a gateway in front of
    either), use ``ServiceNow.from_oauth2(...)`` instead.

    Parameters
    ----------
    instance : str, optional
        The instance name, e.g. ``"dev12345"`` for
        ``dev12345.service-now.com`` (don't include the domain). Provide
        **either** ``instance`` **or** ``host``.
    username : str
    password : str
    default_page_size : int
        Page size used when ``limit`` isn't passed by DuckAPI.
    verify : bool
        TLS certificate verification. Defaults to True — ServiceNow
        instances always have valid certificates.
    host : str, optional
        Full hostname to use as-is instead of ``{instance}.service-now.com``
        — for a custom domain / on-prem deployment that isn't on the
        standard ServiceNow cloud domain. E.g. ``"servicenow.mycompany.com"``.
    """

    #: what a failed batched pipeline read does next (blendhouse.common.idempotency)
    IDEMPOTENCY = checkpoint("pages sort by a date field (^ORDERBY) and a date filter reaches the API once the connector has its \"timezone\"", column="sys_created_on")

    def __init__(
        self,
        instance: Optional[str] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
        default_page_size: int = 200,
        verify: bool = True,
        host: Optional[str] = None,
        timezone: Optional[str] = None,
    ):
        if not username or not password:
            raise ValueError("ServiceNow requires 'username' and 'password'.")
        if not instance and not host:
            raise ValueError("Provide either 'instance' or 'host'.")

        resolved_host = host or f"{instance}.service-now.com"
        self._setup(f"https://{resolved_host}/api/now", default_page_size, verify, timezone)
        self.session.auth = (username, password)
        self._auth_mode = "basic"

    @classmethod
    def from_oauth2(
        cls,
        token_url: str,
        client_id: str,
        client_secret: str,
        instance: Optional[str] = None,
        host: Optional[str] = None,
        api_base: Optional[str] = None,
        resource: Optional[str] = None,
        scope: Optional[str] = None,
        default_page_size: int = 200,
        verify: bool = True,
        timezone: Optional[str] = None,
    ) -> "ServiceNow":
        """
        Authentication via OAuth2 client-credentials — for deployments
        where an external identity provider issues the token (e.g. Azure
        AD in front of ServiceNow or an API gateway), or ServiceNow's own
        OAuth2 endpoint.

        ``token_url`` and the data API's base URL are independent: the
        token issuer is often a completely different host (and sometimes
        a different API path convention, e.g. ``/v1/now/table/...``
        behind a gateway rather than ``/api/now/table/...`` straight
        against ServiceNow) than where records are actually read from.

        Parameters
        ----------
        token_url : str
            Full URL of the OAuth2 token endpoint (client-credentials
            grant), e.g. ``https://login.microsoftonline.com/{tenant}/oauth2/token``
            or ``https://{instance}.service-now.com/oauth_token.do``.
        client_id, client_secret : str
        instance / host : str, optional
            Same as ``__init__`` — used to build the data API's base URL
            when ``api_base`` isn't given directly. Provide one of
            ``instance``, ``host``, or ``api_base``.
        api_base : str, optional
            Full base URL for the Table API, used as-is (no ``/api/now``
            appended) — for a gateway/proxy in front of ServiceNow that
            uses its own path convention. E.g.
            ``"https://internal-gateway.mycompany.com/v1/now"``.
        resource : str, optional
            Sent as the ``resource`` form field — Azure AD's audience
            parameter for the client-credentials grant.
        scope : str, optional
            Sent as the ``scope`` form field, for identity providers that
            use OAuth2 scopes instead of (or alongside) ``resource``.
        """
        obj = cls.__new__(cls)
        if api_base:
            base_url = api_base.rstrip("/")
        else:
            if not instance and not host:
                raise ValueError("Provide 'instance', 'host', or 'api_base'.")
            base_url = f"https://{host or f'{instance}.service-now.com'}/api/now"
        obj._setup(base_url, default_page_size, verify, timezone)
        obj._auth_mode = "oauth2"
        obj._token_url = token_url
        obj._client_id = client_id
        obj._client_secret = client_secret
        obj._resource = resource
        obj._scope = scope
        obj._token_expires_at = None
        return obj

    @classmethod
    def from_secret(cls, secret: Dict[str, Any], **overrides) -> "ServiceNow":
        """
        Builds ServiceNow from a credentials dict (e.g. a secret fetched
        by ``auto_register()``).

        Detects the authentication mode from the keys present:

        - ``client_id`` + ``client_secret`` + ``token_url`` → ``from_oauth2``
        - ``username`` + ``password`` (+ ``instance``/``host``) → Basic auth

        Parameters
        ----------
        secret : dict
            OAuth2: ``token_url``, ``client_id``, ``client_secret``, plus
            optional ``instance``/``host``/``api_base``/``resource``/``scope``.
            Basic auth: ``username``, ``password``, plus **either**
            ``instance`` **or** ``host``.
        """
        if "client_id" in secret and "client_secret" in secret and (
            "token_url" in secret or "token_url" in overrides
        ):
            return cls.from_oauth2(
                token_url=overrides.pop("token_url", None) or secret["token_url"],
                client_id=overrides.pop("client_id", None) or secret["client_id"],
                client_secret=overrides.pop("client_secret", None) or secret["client_secret"],
                instance=overrides.pop("instance", None) or secret.get("instance"),
                host=overrides.pop("host", None) or secret.get("host"),
                api_base=overrides.pop("api_base", None) or secret.get("api_base"),
                resource=overrides.pop("resource", None) or secret.get("resource"),
                scope=overrides.pop("scope", None) or secret.get("scope"),
                **overrides,
            )

        instance = overrides.pop("instance", None) or secret.get("instance")
        host = overrides.pop("host", None) or secret.get("host")
        username = overrides.pop("username", None) or secret["username"]
        password = overrides.pop("password", None) or secret["password"]
        return cls(instance=instance, username=username, password=password, host=host, **overrides)

    # ------------------------------------------------------------------
    # Internal setup
    # ------------------------------------------------------------------

    def _setup(self, base_url: str, default_page_size: int, verify: bool, timezone: Optional[str] = None) -> None:
        self.timezone = _check_timezone(timezone)
        self.base_url = base_url
        self.default_page_size = default_page_size
        self.session = requests.Session()
        instrument_session(self.session, "servicenow")
        self.retry = RetryPolicy()  # the service's "retry" in blendhouse.json replaces it
        self._last_total: Optional[int] = None
        self.session.verify = verify
        self.session.headers.update({"Accept": "application/json"})

    # ------------------------------------------------------------------
    # OAuth2 token handling
    # ------------------------------------------------------------------

    def _ensure_token(self) -> None:
        """Acquires (or refreshes, with a 60s buffer before expiry) the OAuth2 token — one request at a time, so
        pages read in parallel don't each ask for one."""
        if self._token_expires_at is not None and datetime.now() < self._token_expires_at:
            return
        with _TOKEN_LOCK:
            if self._token_expires_at is not None and datetime.now() < self._token_expires_at:
                return
            self._fetch_token()

    def _fetch_token(self) -> None:

        body = {
            "grant_type": "client_credentials",
            "client_id": self._client_id,
            "client_secret": self._client_secret,
        }
        if self._resource:
            body["resource"] = self._resource
        if self._scope:
            body["scope"] = self._scope

        r = send(self.retry, "servicenow", lambda timeout: requests.post(
            self._token_url,
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=timeout,
        ), 30, what="OAuth2 token")
        log_http("servicenow", r, log_body=False)  # the body carries client_secret
        if not r.ok:
            # r.raise_for_status() drops the response body — but that's exactly
            # where Azure AD (and most OAuth2 providers) put the actual reason
            # ("error"/"error_description", e.g. AADSTS7000215 for a bad
            # client_secret or AADSTS900023 for a bad tenant), so surface it.
            raise ValueError(
                f"ServiceNow OAuth2 token request failed ({r.status_code}): {r.text}"
            )
        payload = r.json()

        self.session.headers["Authorization"] = f"Bearer {payload['access_token']}"
        expires_in = int(payload.get("expires_in", 3600))
        self._token_expires_at = datetime.now() + timedelta(seconds=max(expires_in - 60, 0))

    # ------------------------------------------------------------------
    # HTTP helpers
    # ------------------------------------------------------------------

    def _get(self, table_name: str, params: Dict[str, Any]) -> Dict:
        """The response; the query's total (``X-Total-Count``, None when a gateway dropped it) is kept for this
        thread in ``_COUNTED`` — pages read at once in threads each see their own."""
        if self._auth_mode == "oauth2":
            self._ensure_token()
        r = send(self.retry, "servicenow", lambda timeout: self.session.get(
            f"{self.base_url}/table/{table_name}",
            params=params,
            timeout=timeout,
        ), 60, what=f"table {table_name}")
        r.raise_for_status()
        # ServiceNow reports the query's total row count in a header.
        total = r.headers.get("X-Total-Count")
        counted = int(total) if isinstance(total, str) and total.isdigit() else None
        self._last_total = counted
        _COUNTED.total = counted
        return r.json()

    #: ``where`` applies join key values (``fieldINa,b,c``) — at most ``IN_MAX`` per request (the URL's length):
    #: DuckAPI splits more into several calls
    WHERE_OPS = frozenset({"eq", "like", "ilike", "gt", "gte", "lt", "lte", "in"})
    IN_MAX = 100

    #: SQL LIKE pattern kind (``blendhouse.common.pushdown.parse_like``) → encoded-query operator.
    _LIKE_OPERATORS = {"contains": "LIKE", "startswith": "STARTSWITH", "endswith": "ENDSWITH", "equals": "="}

    @staticmethod
    def _check_value(field: str, value: Any) -> str:
        text = str(value)
        # "^" separates encoded-query clauses: a value containing it would
        # silently turn into extra conditions (e.g. "x^ORactive=false").
        if "^" in text or "\n" in text:
            raise ValueError(f"{field}: value {text!r} can't contain '^' or newlines in a ServiceNow encoded query.")
        return text

    @classmethod
    def _build_query(cls, **filters: Any) -> Optional[str]:
        """
        Builds a ``^``-joined encoded query from non-None kwargs: ``field=value``
        for equality, and for ``<field>_ilike`` kwargs (a SQL LIKE pattern,
        see ``blendhouse.common.pushdown``) ``fieldLIKEx`` / ``fieldSTARTSWITHx`` /
        ``fieldENDSWITHx`` — ServiceNow's text operators, case-insensitive
        on standard instances.
        """
        parts = []
        for key, value in filters.items():
            if value is None:
                continue
            if key.endswith("_ilike"):
                field = key[: -len("_ilike")]
                pattern = require_like(value, key)
                text = cls._check_value(key, pattern.text)
                parts.append(f"{field}{cls._LIKE_OPERATORS[pattern.kind]}{text}")
            else:
                parts.append(f"{key}={cls._check_value(key, value)}")
        return "^".join(parts) if parts else None

    #: SQL comparison → encoded-query operator.
    _COMPARISON_OPERATORS = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<="}

    @classmethod
    def _condition_clause(cls, cond: Condition, timezone: Optional[str] = None) -> Tuple[Optional[str], str]:
        """
        One DuckAPI push-down condition as an encoded-query clause, or
        ``(None, reason)`` when it has to stay with DuckDB. ``timezone``: the
        API user's (the connector's ``timezone``) — what lets a date go.
        """
        field = cond.column
        if not re.fullmatch(r"[a-z][a-z0-9_]*", field):
            return None, "not a ServiceNow field name"
        if field.endswith(("_link", "_value")):
            # json_normalize flattens reference fields ({link, value}) into
            # <field>_link / <field>_value — neither is a real field name.
            return None, "reference sub-column (<field>_link/_value)"
        value = cond.value
        if cond.op == "in":  # a join's key values: fieldINa,b,c
            texts = [("true" if v else "false") if isinstance(v, bool) else str(v) for v in (value or ())]
            if not texts:
                return None, "no values"
            if any("," in t or "^" in t or "\n" in t for t in texts):
                return None, "a value contains ',' or '^' (encoded-query separators)"
            return f"{field}IN{','.join(texts)}", ""
        text = ("true" if value else "false") if isinstance(value, bool) else str(value)
        if "^" in text or "\n" in text:
            return None, "value contains '^' (the encoded-query separator)"
        if cond.op in ("like", "ilike"):
            pattern = parse_like(text)
            if pattern is None:
                return None, "LIKE pattern not translatable ('_' wildcard / inner '%')"
            # ServiceNow text operators are case-insensitive: exact for ILIKE,
            # a superset for LIKE — DuckDB re-applies the real predicate.
            return f"{field}{cls._LIKE_OPERATORS[pattern.kind]}{pattern.text}", ""
        if cond.op == "eq":
            return f"{field}={text}", ""
        if cond.op in cls._COMPARISON_OPERATORS:
            if isinstance(value, bool):
                return None, "a comparison with true/false"
            if isinstance(value, (int, float)):
                return f"{field}{cls._COMPARISON_OPERATORS[cond.op]}{text}", ""
            moment = _moment(value)
            if moment is None:
                return None, "non-numeric comparison"
            if timezone is None:
                # ServiceNow reads a date in a query in the API user's timezone, while it returns
                # values in UTC: unconverted, the comparison could drop valid rows.
                return None, ("a date: ServiceNow reads it in the API user's timezone — set the connector's "
                              "\"timezone\" (that user's, e.g. \"America/Sao_Paulo\" or \"UTC\") to send it")
            return f"{field}{cls._COMPARISON_OPERATORS[cond.op]}{_date_generate(moment, timezone, cond.op)}", ""
        return None, f"operator {cond.op!r}"

    def pushdown_blocker(self, cond: Condition) -> Optional[str]:
        """
        DuckAPI push-down hook (``blendhouse.common.pushdown.BLOCKER_HOOK``): None if
        ``cond`` can go into ``sysparm_query``, else why not — so DuckAPI
        keeps it (and the LIMIT decision) on its side and reports it.
        """
        return self._condition_clause(cond, getattr(self, "timezone", None))[1] or None

    @staticmethod
    def _ordered(query: Optional[str], order_by: Optional[List[Tuple[str, bool]]]) -> Optional[str]:
        """``query`` + ``^ORDERBY[DESC]<field>`` (DuckAPI's ``order_by``: pages come back in that order)."""
        if not order_by:
            return query
        sort = "^".join(("ORDERBYDESC" if desc else "ORDERBY") + field.lower() for field, desc in order_by
                        if re.fullmatch(r"[a-z][a-z0-9_]*", field.lower()))
        return "^".join(p for p in (query, sort) if p) or None

    @staticmethod
    def _frame(rows: List[Dict], order_by: Optional[List[Tuple[str, bool]]] = None) -> pd.DataFrame:
        """The rows as a DataFrame — an empty date (``""``) in a sorted column becomes NULL: DuckDB ranks it
        last, where ServiceNow's empty value belongs, never first like an empty string."""
        df = pd.json_normalize(rows, sep="_")
        for field, _ in order_by or []:
            column = next((c for c in df.columns if c.lower() == field.lower()), None)
            if column is not None:
                df[column] = df[column].replace("", None)
        return df

    def _with_where(
        self, table_name: str, query: Optional[str], where: Optional[List[Condition]]
    ) -> Tuple[Optional[str], bool]:
        """
        ``query`` with the push-down conditions ANDed in, and whether all of
        them made it (False → some stay with DuckDB, so a limit is unsafe).
        """
        if not where:
            return query, True
        if query and "^NQ" in query:
            # ^NQ starts a new OR'd query group: appending ^cond would only
            # constrain the last group, so leave everything to DuckDB.
            logger.info("%s: raw query has ^NQ — WHERE conditions left to DuckDB", table_name)
            return query, False
        clauses, complete = [], True
        for cond in where:
            clause, reason = self._condition_clause(cond, getattr(self, "timezone", None))
            if clause is None:
                complete = False
                logger.info("%s: %s %s %r not sent to ServiceNow — %s", table_name, cond.column, cond.op, cond.value, reason)
            else:
                clauses.append(clause)
        combined = "^".join(([query] if query else []) + clauses) or None
        return combined, complete

    def _iter_pages(
        self,
        table_name: str,
        query: Optional[str] = None,
        fields: Optional[List[str]] = None,
        display_value: bool = False,
        where: Optional[List[Condition]] = None,
        order_by: Optional[List[Tuple[str, bool]]] = None,
    ) -> Iterator[List[Dict]]:
        """
        Generator that pages through a table via sysparm_limit/sysparm_offset,
        yielding one page of records at a time (in ``order_by``'s order when given).
        """
        query, _ = self._with_where(table_name, query, where)
        query = self._ordered(query, order_by)
        progress = PageProgress("servicenow", table_name)

        def fetch_page(page: int):
            params: Dict[str, Any] = {
                "sysparm_limit": self.default_page_size,
                "sysparm_offset": page * self.default_page_size,
            }
            if query:
                params["sysparm_query"] = query
            if fields:
                params["sysparm_fields"] = ",".join(fields)
            if display_value:
                params["sysparm_display_value"] = "true"
            _COUNTED.total = None
            payload = self._get(table_name, params)
            results = payload.get("result", [])
            total = getattr(_COUNTED, "total", None)
            pages = -(-total // self.default_page_size) if total else None
            progress.page(len(results), total_pages=pages, total_rows=total)
            return results, total

        # every page, or the ones a Spark read asked for (``blendhouse.common.slicing``)
        yield from slicing.pages(fetch_page, self.default_page_size)

    def _fetch(
        self,
        table_name: str,
        query: Optional[str] = None,
        fields: Optional[List[str]] = None,
        display_value: bool = False,
        limit: Optional[int] = None,
        where: Optional[List[Condition]] = None,
        order_by: Optional[List[Tuple[str, bool]]] = None,
    ) -> List[Dict]:
        """
        A single request if ``limit`` is set; full sysparm_offset
        pagination otherwise. ``where`` (DuckAPI push-down) is folded into
        the encoded query; if any condition can't be expressed there,
        ``limit`` is dropped — DuckDB then filters and limits instead, since
        N rows fetched *before* that filter could hold fewer than N matches.
        """
        query, complete = self._with_where(table_name, query, where)
        query = self._ordered(query, order_by)
        if not complete and limit is not None:
            logger.info("%s: LIMIT %s not sent — DuckDB still has conditions to apply", table_name, limit)
            limit = None
        if limit is not None:
            params: Dict[str, Any] = {"sysparm_limit": limit, "sysparm_offset": 0}
            if query:
                params["sysparm_query"] = query
            if fields:
                params["sysparm_fields"] = ",".join(fields)
            if display_value:
                params["sysparm_display_value"] = "true"
            payload = self._get(table_name, params)
            return payload.get("result", [])

        all_results: List[Dict] = []
        for page in self._iter_pages(table_name, query=query, fields=fields, display_value=display_value):  # ordered
            all_results.extend(page)
        return all_results

    # ------------------------------------------------------------------
    # Generic table access — any table, no dedicated method needed
    # ------------------------------------------------------------------

    @spark_plan("partitioned", by="pages", max_parallel=4, why="sysparm_offset with X-Total-Count; instance rate limits: 4 at a time")
    @sortable(*_SORT_ANY)
    def table(
        self,
        table_name: str,
        query: Optional[str] = None,
        where: Optional[List[Condition]] = None,
        order_by: Optional[List[Tuple[str, bool]]] = None,
        limit: Optional[int] = None,
    ) -> pd.DataFrame:
        """
        Reads records from any ServiceNow table.

        Parameters
        ----------
        table_name : str
            Structural — the table to query (e.g. ``"incident"``,
            ``"sys_user"``, ``"cmdb_ci_server"``, or any custom table).
            Inline only: ``table(table_name='incident')``.
        query : str, optional
            Raw ``sysparm_query`` encoded string, for anything the
            dedicated methods' simple equality push-down can't express
            (``!=``, ``STARTSWITH``, ``CONTAINS``, date ranges, ``^OR``, etc.).
        limit : int, optional
            Maximum number of records.
        """
        results = self._fetch(table_name, query=query, limit=limit, where=where, order_by=order_by)
        return self._frame(results, order_by)

    # ------------------------------------------------------------------
    # The instance's tables (sys_db_object) — what table() can read
    # ------------------------------------------------------------------

    #: ``tables()`` column → sys_db_object field (dot-walked references read as plain text)
    _TABLE_FIELDS = {"table_name": "name", "label": "label", "extends": "super_class.name",
                     "extendable": "is_extendable", "scope": "sys_scope.scope", "updated": "sys_updated_on"}

    @spark_plan("driver", why="catalog: a small listing")
    @catalog(lists="table", drafts=False)
    def tables(
        self,
        table_name: Optional[str] = None,
        table_name_ilike: Optional[str] = None,
        label_ilike: Optional[str] = None,
        extends: Optional[str] = None,
        scope: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> pd.DataFrame:
        """
        Every table of the instance (``sys_db_object``) — each row is a
        ``table(table_name=...)`` call: ``table_name``, ``label``, ``extends``
        (the parent table), ``extendable``, ``scope``, ``updated``. Needs read
        access to ``sys_db_object``; ACLs may still refuse a listed table.
        """
        query = self._build_query(
            **{"name": table_name, "name_ilike": table_name_ilike, "label_ilike": label_ilike,
               "super_class.name": extends, "sys_scope.scope": scope}
        )
        query = (query + "^" if query else "") + "ORDERBYname"
        rows = self._fetch("sys_db_object", query=query, fields=list(self._TABLE_FIELDS.values()), limit=limit)
        columns = list(self._TABLE_FIELDS)
        out = pd.DataFrame(
            [{col: row.get(field) for col, field in self._TABLE_FIELDS.items()} for row in rows], columns=columns
        )
        out["extendable"] = out["extendable"].map(lambda v: None if v in (None, "") else str(v).lower() == "true")
        return out

    # ------------------------------------------------------------------
    # Incidents
    # ------------------------------------------------------------------

    @spark_plan("partitioned", by="pages", max_parallel=4, why="sysparm_offset with X-Total-Count; instance rate limits: 4 at a time")
    @sortable(*_SORT_TASK)
    def incidents(
        self,
        number: Optional[str] = None,
        state: Optional[str] = None,
        priority: Optional[str] = None,
        assigned_to: Optional[str] = None,
        number_ilike: Optional[str] = None,
        short_description_ilike: Optional[str] = None,
        where: Optional[List[Condition]] = None,
        order_by: Optional[List[Tuple[str, bool]]] = None,
        limit: Optional[int] = None,
    ) -> pd.DataFrame:
        """
        Lists incidents (``incident`` table), with push-down of common filters.

        Parameters
        ----------
        number : str, optional
            Exact incident number (e.g. ``"INC0010001"``).
        state : str, optional
            Numeric state value (e.g. ``"1"`` New, ``"2"`` In Progress,
            ``"6"`` Resolved, ``"7"`` Closed — varies by instance config).
        priority : str, optional
            Numeric priority (``"1"`` Critical .. ``"5"`` Planning).
        assigned_to : str, optional
            sys_id of the assigned user.
        number_ilike : str, optional
            SQL LIKE pattern pushed down as ServiceNow's LIKE / STARTSWITH /
            ENDSWITH (``WHERE number LIKE '%x%'`` arrives here automatically).
        short_description_ilike : str, optional
            SQL LIKE pattern pushed down as ServiceNow's LIKE / STARTSWITH /
            ENDSWITH (``WHERE short_description LIKE '%x%'`` arrives here automatically).
        limit : int, optional
            Maximum number of records.
        """
        query = self._build_query(
            number=number, state=state, priority=priority, assigned_to=assigned_to,
            number_ilike=number_ilike, short_description_ilike=short_description_ilike,
        )
        results = self._fetch("incident", query=query, limit=limit, where=where, order_by=order_by)
        return self._frame(results, order_by)

    # ------------------------------------------------------------------
    # Problems
    # ------------------------------------------------------------------

    @spark_plan("partitioned", by="pages", max_parallel=4, why="sysparm_offset with X-Total-Count; instance rate limits: 4 at a time")
    @sortable(*_SORT_TASK)
    def problems(
        self,
        number: Optional[str] = None,
        state: Optional[str] = None,
        priority: Optional[str] = None,
        number_ilike: Optional[str] = None,
        short_description_ilike: Optional[str] = None,
        where: Optional[List[Condition]] = None,
        order_by: Optional[List[Tuple[str, bool]]] = None,
        limit: Optional[int] = None,
    ) -> pd.DataFrame:
        """
        Lists problems (``problem`` table), with push-down of common filters
        (``*_ilike``: LIKE patterns, see ``incidents``).
        """
        query = self._build_query(
            number=number, state=state, priority=priority,
            number_ilike=number_ilike, short_description_ilike=short_description_ilike,
        )
        results = self._fetch("problem", query=query, limit=limit, where=where, order_by=order_by)
        return self._frame(results, order_by)

    # ------------------------------------------------------------------
    # Change Requests
    # ------------------------------------------------------------------

    @spark_plan("partitioned", by="pages", max_parallel=4, why="sysparm_offset with X-Total-Count; instance rate limits: 4 at a time")
    @sortable(*_SORT_CHANGE)
    def change_requests(
        self,
        number: Optional[str] = None,
        state: Optional[str] = None,
        type: Optional[str] = None,
        number_ilike: Optional[str] = None,
        short_description_ilike: Optional[str] = None,
        where: Optional[List[Condition]] = None,
        order_by: Optional[List[Tuple[str, bool]]] = None,
        limit: Optional[int] = None,
    ) -> pd.DataFrame:
        """
        Lists change requests (``change_request`` table) (``*_ilike``: LIKE
        patterns, see ``incidents``).

        Parameters
        ----------
        type : str, optional
            ``"standard"``, ``"normal"``, or ``"emergency"``.
        """
        query = self._build_query(
            number=number, state=state, type=type,
            number_ilike=number_ilike, short_description_ilike=short_description_ilike,
        )
        results = self._fetch("change_request", query=query, limit=limit, where=where, order_by=order_by)
        return self._frame(results, order_by)

    # ------------------------------------------------------------------
    # Users
    # ------------------------------------------------------------------

    @spark_plan("partitioned", by="pages", max_parallel=4, why="sysparm_offset with X-Total-Count; instance rate limits: 4 at a time")
    @sortable(*_SORT_USER)
    def users(
        self,
        user_name: Optional[str] = None,
        active: Optional[str] = None,
        user_name_ilike: Optional[str] = None,
        name_ilike: Optional[str] = None,
        email_ilike: Optional[str] = None,
        where: Optional[List[Condition]] = None,
        order_by: Optional[List[Tuple[str, bool]]] = None,
        limit: Optional[int] = None,
    ) -> pd.DataFrame:
        """
        Lists users (``sys_user`` table) (``*_ilike``: LIKE patterns, see
        ``incidents``).

        Parameters
        ----------
        user_name : str, optional
            Exact login/user_name.
        active : str, optional
            ``"true"`` or ``"false"``.
        """
        query = self._build_query(
            user_name=user_name, active=active, user_name_ilike=user_name_ilike,
            name_ilike=name_ilike, email_ilike=email_ilike,
        )
        results = self._fetch("sys_user", query=query, limit=limit, where=where, order_by=order_by)
        return self._frame(results, order_by)

    # ------------------------------------------------------------------
    # CMDB Configuration Items
    # ------------------------------------------------------------------

    @spark_plan("partitioned", by="pages", max_parallel=4, why="sysparm_offset with X-Total-Count; instance rate limits: 4 at a time")
    @sortable(*_SORT_ANY)
    def cmdb_ci(
        self,
        name: Optional[str] = None,
        sys_class_name: Optional[str] = None,
        operational_status: Optional[str] = None,
        name_ilike: Optional[str] = None,
        where: Optional[List[Condition]] = None,
        order_by: Optional[List[Tuple[str, bool]]] = None,
        limit: Optional[int] = None,
    ) -> pd.DataFrame:
        """
        Lists configuration items (``cmdb_ci`` table — the base CMDB table;
        pass a more specific class via ``table(table_name='cmdb_ci_server')``
        etc. if you need one CI class server-side).
        """
        query = self._build_query(
            name=name, sys_class_name=sys_class_name, operational_status=operational_status,
            name_ilike=name_ilike,
        )
        results = self._fetch("cmdb_ci", query=query, limit=limit, where=where, order_by=order_by)
        return self._frame(results, order_by)

    # ------------------------------------------------------------------
    # Streaming (iter_*) — for use with DuckAPI.stream()
    # ------------------------------------------------------------------

    @sortable(*_SORT_ANY)
    def iter_table(
        self,
        table_name: str,
        query: Optional[str] = None,
        where: Optional[List[Condition]] = None,
        order_by: Optional[List[Tuple[str, bool]]] = None,
    ) -> Iterator[pd.DataFrame]:
        """Yields one page of records at a time from any table."""
        for page in self._iter_pages(table_name, query=query, where=where, order_by=order_by):
            yield self._frame(page, order_by)

    def _iter_query(self, table_name: str, where: Optional[List[Condition]],
                    order_by: Optional[List[Tuple[str, bool]]] = None, **filters: Any) -> Iterator[pd.DataFrame]:
        """One DataFrame per page of ``table_name``, with the same encoded query its table method sends."""
        for page in self._iter_pages(table_name, query=self._build_query(**filters), where=where, order_by=order_by):
            yield self._frame(page, order_by)

    @sortable(*_SORT_TASK)
    def iter_incidents(
        self,
        number: Optional[str] = None,
        state: Optional[str] = None,
        priority: Optional[str] = None,
        assigned_to: Optional[str] = None,
        number_ilike: Optional[str] = None,
        short_description_ilike: Optional[str] = None,
        where: Optional[List[Condition]] = None,
        order_by: Optional[List[Tuple[str, bool]]] = None,
    ) -> Iterator[pd.DataFrame]:
        """Yields one page of incidents at a time (the filters of ``incidents``)."""
        return self._iter_query("incident", where, order_by, number=number, state=state, priority=priority,
                                assigned_to=assigned_to, number_ilike=number_ilike,
                                short_description_ilike=short_description_ilike)

    @sortable(*_SORT_TASK)
    def iter_problems(
        self,
        number: Optional[str] = None,
        state: Optional[str] = None,
        priority: Optional[str] = None,
        number_ilike: Optional[str] = None,
        short_description_ilike: Optional[str] = None,
        where: Optional[List[Condition]] = None,
        order_by: Optional[List[Tuple[str, bool]]] = None,
    ) -> Iterator[pd.DataFrame]:
        """Yields one page of problems at a time (the filters of ``problems``)."""
        return self._iter_query("problem", where, order_by, number=number, state=state, priority=priority,
                                number_ilike=number_ilike, short_description_ilike=short_description_ilike)

    @sortable(*_SORT_CHANGE)
    def iter_change_requests(
        self,
        number: Optional[str] = None,
        state: Optional[str] = None,
        type: Optional[str] = None,
        number_ilike: Optional[str] = None,
        short_description_ilike: Optional[str] = None,
        where: Optional[List[Condition]] = None,
        order_by: Optional[List[Tuple[str, bool]]] = None,
    ) -> Iterator[pd.DataFrame]:
        """Yields one page of change requests at a time (the filters of ``change_requests``)."""
        return self._iter_query("change_request", where, order_by, number=number, state=state, type=type,
                                number_ilike=number_ilike, short_description_ilike=short_description_ilike)

    @sortable(*_SORT_USER)
    def iter_users(
        self,
        user_name: Optional[str] = None,
        active: Optional[str] = None,
        user_name_ilike: Optional[str] = None,
        name_ilike: Optional[str] = None,
        email_ilike: Optional[str] = None,
        where: Optional[List[Condition]] = None,
        order_by: Optional[List[Tuple[str, bool]]] = None,
    ) -> Iterator[pd.DataFrame]:
        """Yields one page of users at a time (the filters of ``users``)."""
        return self._iter_query("sys_user", where, order_by, user_name=user_name, active=active,
                                user_name_ilike=user_name_ilike, name_ilike=name_ilike, email_ilike=email_ilike)

    @sortable(*_SORT_ANY)
    def iter_cmdb_ci(
        self,
        name: Optional[str] = None,
        sys_class_name: Optional[str] = None,
        operational_status: Optional[str] = None,
        name_ilike: Optional[str] = None,
        where: Optional[List[Condition]] = None,
        order_by: Optional[List[Tuple[str, bool]]] = None,
    ) -> Iterator[pd.DataFrame]:
        """Yields one page of configuration items at a time (the filters of ``cmdb_ci``)."""
        return self._iter_query("cmdb_ci", where, order_by, name=name, sys_class_name=sys_class_name,
                                operational_status=operational_status, name_ilike=name_ilike)
