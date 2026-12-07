# blendhouse

Query HTTP APIs with SQL. `blendhouse` registers Python functions as SQL
"tables" backed by [DuckDB](https://duckdb.org/): it parses your query,
pushes `WHERE`/`LIMIT` down to the API as function arguments, fetches only
what's needed, and lets DuckDB handle joins, aggregations and anything
else on the result.

Ships with two ready-to-use wrappers — **SharePoint** (Microsoft Graph
API) and **InsightVM** (Rapid7) — plus the core engine for wrapping any
other HTTP API the same way.

> **Renamed from `duckduck`.** The package, imports and every name are now `blendhouse`
> (`import blendhouse`, `python -m blendhouse.semantic`, `pip install -e ".[…]"` installs `blendhouse`).
> To move an existing setup: rename `duckduck.json` → `blendhouse.json`, `DUCKDUCK_*` environment variables →
> `BLENDHOUSE_*`, `~/.duckduck/` → `~/.blendhouse/` (the KQL extension, the PostgreSQL column memory), and
> `pip uninstall duckduck` before installing. Notebooks saved before keep working: their SQL / table cells are
> moved to the new metadata key when JupyterLab opens them.

## Install

```bash
pip install -e .

# Optional extras
pip install -e ".[cert]"    # SharePoint auth via PFX/P12 or PEM certificate
pip install -e ".[aws]"     # AWS Secrets Manager support (auto_register)
pip install -e ".[azure]"   # Azure Key Vault support (auto_register)
pip install -e ".[adx]"     # Azure Data Explorer (Kusto) connector
pip install -e ".[database]"  # SQL databases (+ your engine's driver, e.g. pyodbc)
pip install -e ".[semantic]"  # natural-language search (blendhouse.semantic)
pip install -e ".[llm]"     # Claude (Claude API or Microsoft Foundry), for catalog drafting / LLM extraction
pip install -e ".[azure-openai]"  # an Azure OpenAI deployment instead
pip install -e ".[openrouter]"    # any model on OpenRouter (Jev on OpenRouter needs nothing extra)
pip install -e ".[dev]"     # pytest, for running the test suite
```

Requires Python 3.10+.

**Examples**: [`examples/README.md`](examples/README.md) lists every
example — which ones run fully offline, which need keys — with the
commands to run each from the terminal and from Python.

## Quickstart

The core idea: register any function that returns `list[dict]` /
`pd.DataFrame`, then query it as a table.

```python
from blendhouse import DuckAPI

def assets(hostname=None, ip=None, limit=None):
    # call your API here, using hostname/ip/limit if provided
    ...

duck = DuckAPI()
duck.register_api_function("assets", assets)

df = duck.sql("SELECT * FROM assets WHERE hostname = 'web-prod' LIMIT 50").df()
```

`hostname` and `limit` above are pushed down automatically: DuckAPI
inspects `assets`'s signature, matches it against the `WHERE`/`LIMIT` in
your SQL, and calls `assets(hostname='web-prod', limit=50)` — one HTTP
call, not "fetch everything and filter in Python." Any predicate the
function doesn't accept is still applied by DuckDB on the result, so
queries are always correct, just not always server-side filtered.

### Structural parameters vs. column filters

Some parameters build the URL itself (e.g. `asset_id` in
`/assets/{id}/vulnerabilities`) rather than filtering a column. Pass those
inline with `func(param=val)`; put everything else in `WHERE`:

```python
duck.sql(
    "SELECT * FROM asset_vulnerabilities(asset_id=42) WHERE severity = 'critical'"
)
```

Or in the `WHERE`, qualified with `arg.` — explicit that it's an argument
of the table function and not a column:

```sql
SELECT * FROM asset_vulnerabilities WHERE arg.asset_id = 42 AND severity = 'critical'
SELECT * FROM sn_table WHERE arg.table_name = 'incident' LIMIT 10
```

`arg.x` only fills an argument (never filters rows), must be given with
`=`, and a name no table in the query takes is an error (`arg.tabel_name:
no table in this query takes an argument 'tabel_name' (sn_table takes
table_name)`). The bare form (`WHERE table_name = 'incident'`) still fills
it too; with `arg.table_name` also given, a bare `table_name` is a filter
on the column of that name.

### Joins between sources: one side narrows the other

Each source is read before DuckDB runs the query, so a JOIN between two
sources would otherwise read both whole. blendhouse reads one side first and
sends its key values to the other:

```sql
SELECT s3.*, sn.number
FROM s3_data.my_table s3
LEFT JOIN servicenow."table" sn
  ON sn.sys_id = s3.sn_id AND sn.table_name = 'incident'
WHERE s3.name = 'xxxx'
```

`s3` is read with its WHERE; the distinct `sn_id` values of the rows kept
(say 37) go to ServiceNow as `sys_idINa,b,…` — at most 100 per request
(`IN_MAX`), so more become several requests. `sn.table_name = 'incident'`
in the ON fills the table function's argument. Verbose mode shows it:

```
▶ servicenow_table(table_name='incident', where=[1 conditions])
    ✓ ON sn.table_name = 'incident' — a join condition on this table only
      LEFT JOIN sn.sys_id = s3.sn_id: 37 value(s) from s3
    ✓ sn.sys_id IN ('a', 'b', 'c', … (37 values)) → where
```

- **Which side**: the joined table in `JOIN` / `LEFT JOIN` / `SEMI` /
  `ANTI`, the first one in `RIGHT JOIN`; never in `FULL` or `CROSS`. Only
  `a.x = b.y` between two qualified columns (or `USING` after one table).
- **How it's sent**: a `where` whose connector applies `IN` (ServiceNow,
  SQL databases, ADX, Glue / Blob / local files), a `<col>_in` parameter,
  or — for an API that only takes one value (`asset_vulnerabilities(asset_id)`)
  — one call per value, the value kept as a column so the ON still joins.
- **Limits**: more than `join_values_max` (1000) values, or more than
  `join_calls_max` (20) calls → that side is read as before and DuckDB
  joins. No rows on the first side → the other isn't read at all.
  `DuckAPI(join_pushdown=False)` turns it off.
- DuckDB still runs the whole join over what was read: the values only
  decide what's worth reading.

A query DuckDB can't parse (a JOIN without ON) fails before any source is
read.

## Using the SharePoint wrapper

```python
from blendhouse import DuckAPI, SharePoint

sp = SharePoint(tenant_id, client_id, client_secret)
duck = DuckAPI()

duck.register_api_function("sites", sp.sites)
duck.register_api_function("lists", sp.lists)
duck.register_api_function("list_items", sp.list_items)

duck.sql("SELECT id, displayName, webUrl FROM sites").df()

duck.sql(
    "SELECT * FROM list_items"
    " WHERE site_name = 'Intranet' AND list_name = 'Tasks'"
    " AND Status = 'Active'"
).df()
```

`site_name`/`list_name` in the `WHERE` clause are resolved to IDs
automatically (looked up by display name), then stripped from the query
before DuckDB runs it — they aren't real result columns. List item fields
come back under their SharePoint UI display name by default (pass
`column_names='internal'` to get the Graph API's raw field names instead).

If your tenant is single-site, set a default so you never need
`site_id`/`site_name` at all:

```python
sp = SharePoint(
    tenant_id, client_id, client_secret,
    hostname="company.sharepoint.com",
    site_path="/teams/myteam",
)
duck.sql("SELECT * FROM list_items WHERE list_name = 'Tasks'").df()
```

**Authentication modes** — pick whichever matches your Azure AD app registration:

```python
SharePoint(tenant_id, client_id, client_secret)
SharePoint.from_thumbprint(tenant_id, client_id, thumbprint, private_key_pem)
SharePoint.from_pfx(tenant_id, client_id, "/path/cert.pfx", pfx_password="...")
SharePoint.from_pem_cert(tenant_id, client_id, private_key_pem, cert_pem)
```

## Using the InsightVM wrapper

```python
from blendhouse import DuckAPI, InsightVM

r7 = InsightVM(host="console.local", username="admin", password="...")
duck = DuckAPI()

duck.register_api_function("assets", r7.assets)
duck.register_api_function("vulnerabilities", r7.vulnerabilities)

duck.sql("SELECT * FROM assets WHERE hostname = 'web-prod' LIMIT 25").df()
```

## Apache Airflow on Amazon MWAA — even in a private VPC

The `airflow` connector reads Airflow's REST API **through AWS**
(`InvokeRestApi`), so an environment whose webserver sits in a private VPC
needs no VPN, peering or machine inside it — only an IAM permission,
`airflow:InvokeRestApi` (plus `airflow:GetEnvironment` to find the Airflow
version by itself):

```json
"airflow": {"connector": "airflow", "environment": "data-platform-prod",
            "authentication": {"type": "local", "region_name": "us-east-1", "profile_name": "prod-account"}}
```

```sql
SELECT dag_id, state, count(*) FROM airflow.dag_runs
WHERE start_date >= now() - INTERVAL 1 DAY GROUP BY ALL;

SELECT dag_id, task_id, try_number, duration FROM airflow.task_instances
WHERE dag_id = 'etl_daily' AND state = 'failed';

SELECT filename, timestamp FROM airflow.import_errors;
```

Tables: `dags`, `dag_runs`, `task_instances`, `import_errors`. `dag_id`,
`state`, date ranges (`logical_date`, `start_date`, `end_date`), `is_paused`
and more go to Airflow as its own filters; works with Airflow 2 and 3
(`"airflow_version"`, else read from the environment). Connections and
variables aren't tables — they hold secrets. Authentication: keys or a
profile in the block, or nothing for the default AWS chain.

## Okta: users, groups, apps and the System Log

The `okta` connector reads Okta's Management API. With an API token (SSWS):

```json
"okta": {"connector": "okta", "domain": "minhaempresa.okta.com",
         "authentication": {"type": "aws", "region_name": "us-east-1", "secret_id": "prod/okta/blendhouse"}}
```

The secret holds `{"api_token": "…"}`. With an OAuth 2.0 service app instead, it holds
`{"client_id": "…", "private_key": "-----BEGIN PRIVATE KEY-----…", "key_id": "…"}`
(the private key may also be a JWK). `"scopes"` defaults to
`okta.users.read okta.groups.read okta.apps.read okta.logs.read`. DPoP is used
when the app requires it: it's detected and handled, nonce included. You can
also set `"dpop": true` or `false` yourself.

```sql
-- every user, deprovisioned ones included
SELECT profile_login, status, lastLogin FROM okta.users
WHERE profile_department = 'TI' AND status = 'ACTIVE';

-- who is in which group: one request per group, by the join
SELECT g.profile_name, m.profile_login
FROM okta.groups g JOIN okta_group_members m ON m.group_id = g.id
WHERE g.type = 'OKTA_GROUP';

-- failed sign-ins since a moment, newest first
SELECT published, actor_alternateId, client_ipAddress, outcome_reason FROM okta.logs
WHERE published >= TIMESTAMPTZ '2026-10-15 00:00:00+00' AND eventType = 'user.session.start'
  AND outcome_result = 'FAILURE'
ORDER BY published DESC LIMIT 50;
```

Write the date as a literal: `now() - INTERVAL 1 DAY` isn't sent to Okta.
DuckDB still applies it, but over the default 90-day window. The per-id
tables are joined by their name (`okta_group_members`): the address
`okta.group_members` asks for its `group_id` up front.

Tables:

- `users`, `groups`, `apps` and `logs` (the System Log);
- by id: `group_members(group_id)`, `user_groups(user_id)`,
  `user_factors(user_id)`, `app_users(app_id)` and `app_groups(app_id)`.

What reaches Okta:

- **Users:** the WHERE goes into Okta's `search`. That covers `=`, `LIKE`
  as a prefix or contains, and date comparisons, on any profile attribute,
  custom ones included.
- **Groups:** `search` or `filter`, depending on the conditions.
- **Apps:** `filter`, or `q` for a name or label prefix.
- **System Log:** `published` becomes the `since` / `until` window; the
  other fields go into its `filter`. Without a date, it reads the last 90
  days (`"log_days"`).
- **Sorting:** `ORDER BY` a date sorts at Okta for users, groups and the log.

Conditions Okta can't apply stay with DuckDB. `EXPLAIN PUSHDOWN` (or the SQL
tab) shows which ones went and why.

## Public APIs: NVD (CVEs) and REST Countries

Two connectors for APIs from [public-apis](https://github.com/public-apis/public-apis):

```python
from blendhouse import DuckAPI

duck = DuckAPI()
duck.auto_register({
    "nvd": {},                                   # no key needed (one raises the rate limit)
    "world": {"connector": "restcountries",      # v5 needs a free key: restcountries.com/sign-up
              "authentication": {"type": "local", "api_key": "rc_live_..."}},
})

# CVEs: severity, KEV, CWE and date ranges go to NVD as its own filters
duck.sql("""SELECT id, cvss_score, kev_added, description FROM nvd_cves
            WHERE severity = 'CRITICAL' AND in_kev = true AND published >= '2026-06-01'""").df()
duck.sql("SELECT id, severity FROM nvd_cves(keyword='log4j') ORDER BY cvss_score DESC").df()

# Countries: a code, name, capital, subregion or region picks the request
duck.sql("SELECT name, capital, population FROM world_countries WHERE region = 'Americas'").df()
```

- **`nvd_cves`** (NVD CVE API 2.0): `id`, `published`, `last_modified`,
  `status`, `description`, `severity` / `cvss_score` / `cvss_vector` (CVSS
  v3.x), `cvss4_severity` / `cvss4_score`, `cwe`, `in_kev` + `kev_added` /
  `kev_due` / `kev_action` / `kev_name` (CISA's Known Exploited
  Vulnerabilities), `source`, `references`. `id`, `severity`,
  `cvss4_severity`, `cwe`, `in_kev = true` and ranges on `published` /
  `last_modified` are asked of NVD (ranges cut into its 120-day windows);
  `keyword=` inline is NVD's word search. Without a key NVD allows 5
  requests per 30 s, so the connector waits 6 s between pages (and retries
  when rate limited); an `api_key` in the `authentication` block (optional)
  raises that to 50 and the pause to 0.6 s. Rejected CVE IDs are left out
  unless `include_rejected: true`.
- **`world_countries`** (REST Countries **v5**, `api.restcountries.com` —
  the old keyless v3.1 API was retired and now only redirects to a notice,
  which the connector reports as an error instead of reading it as a
  country): `name`, `official_name`, `cca2`/`cca3`/`ccn3`, `region`,
  `subregion`, `capital`, `population`, `area`, `languages`, `currencies`,
  `continents`, `timezones`, `borders`, `independent`, `un_member`,
  `landlocked`, `latitude`/`longitude`, `tld`, `flag`, `calling_codes`,
  `memberships` (`un, nato, g7`…), `leaders`. A code (`/code/{c}`), a name,
  a capital, a subregion or a region picks the request; anything else reads
  every country (~250, paged). Fields a record doesn't carry stay empty.
  Needs `api_key` (free tier; their README's demo key is `rc_live_demo`).

## Seeing what happens: verbose mode

```python
duck = DuckAPI(verbose=True)      # or "debug", or BLENDHOUSE_VERBOSE=info
duck.sql("SELECT hostName FROM assets WHERE riskScore >= 200 LIMIT 3").df()
```

```
▶ assets()
    ✗ riskscore >= 200 — no riskscore_gte parameter, DuckDB filters
    ✗ LIMIT 3 — not every WHERE condition reached the source
GET https://console.local/api/3/assets?size=500&page=0 → 200 (0.15s, 779 B)
/assets: page 1/3 · 500/1,250 rows · 0.2s elapsed · ~0.3s left
...
  assets: 1,250 rows × 4 columns in 0.46s
```

Every table call shows what was sent to the source and what DuckDB had to
filter itself (and why), every HTTP request, pagination progress with time
left (when the API reports a total), and the SQL/KQL sent to databases and
ADX. `"debug"` adds request bodies. Secrets are always masked.

## Streaming large results

`sql()` waits for all pages before returning. For large datasets, use
`stream()` to get one `pd.DataFrame` per page as it arrives — register the
matching `iter_*` generator alongside the regular function:

```python
duck.register_api_function("assets", r7.assets)
duck.register_streaming_function("assets", r7.iter_assets)

for chunk in duck.stream("SELECT * FROM assets WHERE severity = 'critical'"):
    display(chunk)  # e.g. in Jupyter — shows up as each page arrives
```

Note `WHERE`/`LIMIT` in `stream()` apply per page, not globally — see
`CLAUDE.md` for the full list of limitations.

`sql()` itself (and the web page's SQL tab) also reads a table with a
streaming function page by page when its `LIMIT` can't be sent to the API:
each page is filtered by DuckDB as it arrives and only the matching rows
and the referenced columns are kept (every column for `SELECT *`), so a
filter the API doesn't take never holds the whole API result in memory. A
single-table query with a `LIMIT` and nothing that needs every row (ORDER
BY, aggregates, DISTINCT…) stops asking for pages once it has enough.
`DuckAPI(stream_pages=False)` turns it off.

### Several requests at once

An API that reads any page on its own and says the total (InsightVM,
ServiceNow) is read several pages at a time: page 0 first (it tells how
many there are), then up to the number the table declares
(`@spark_plan(..., max_parallel=4)` — what the API's rate limit allows),
still kept in page order, cancelled as soon as a LIMIT has enough. A join
that calls a table once per key value (or per chunk of values) runs those
calls several at once too. APIs read one page after another by nature
(cursor pagination, a strict rate limit like NVD's) stay sequential.
`DuckAPI(parallel=False)` turns it off.

When the API doesn't send its total (a gateway in front of ServiceNow often
drops the `X-Total-Count` header), the pages are still read several at a
time: it asks for the next ones ahead and stops at the first short or empty
page — at most a few extra empty requests at the end. With `-v` the log says
which it was:

```
pages: 37 in all, 4 at a time
pages: the API sent no total — reading 4 page(s) ahead, until a short one
```

(and the page lines read `page 3` instead of `page 3/37`).

**How many at once** is what each table declares (ServiceNow and InsightVM 4,
Airflow 2 — what the API's rate limit usually allows). A service can set its
own in `blendhouse.json`:

```json
"servicenow": {"connector": "servicenow", "instance": "minhaempresa", "max_parallel": 8, "authentication": {…}}
```

and a pipeline file for its run only — `"max_parallel": 8` (every connector
it reads) or `"max_parallel": {"servicenow": 8}` — put back when the run
ends, like `page_size`. More threads means more requests at the same time on
the API: past its rate limit it answers 429 and the read is slower, not
faster. Raise it a little at a time and watch the `-v` lines. APIs read one
page after another (cursor pagination, NVD's rate limit) ignore it. Spark
uses the same number (`SparkReader(max_parallel=)` still caps it).

### Did my WHERE reach the source? `explain` / `EXPLAIN PUSHDOWN`

A condition only reaches a source when the connector has a parameter for it
(or takes any condition); anything else is read in full and filtered by DuckDB.
To see it before running — nothing is read:

```python
print(duck.explain("SELECT * FROM airflow.dag_runs WHERE note = 'x' LIMIT 10"))
# ⚠ airflow_dag_runs() — page by page → reads more rows than the answer needs
#     ✗ note = 'x' — no 'note' parameter, DuckDB filters
#     ✓ LIMIT 10 — pages stop once 10 rows are kept
```
```sql
EXPLAIN PUSHDOWN SELECT * FROM airflow.dag_runs WHERE execution_date >= '2026-09-11'
```

After a query runs, `duck.last_pushdown` says the same, and a table that read
more than the answer needed is logged as a warning (`duck.pushdown_warnings =
False` turns that off). In the SQL tab you see it **before anything is read**:
under the editor as you type (amber when a table would read more than the
answer needs), at the top of a running query before its first source is read
— so you can cancel right there —, and again under the result; **Check
push-down** shows the details without running.
What only DuckDB can apply is named: `OR`, `NOT`, `IS NULL`, `IN (…)`,
functions (`CAST(x AS DATE) = …`), column-to-column. `ORDER BY` with no `LIMIT`
reads every row either way — a `LIMIT` is what lets a source that sorts send
only the top rows.

### `ORDER BY … LIMIT`: only the top rows are read

`SELECT … ORDER BY start_date DESC LIMIT 10` doesn't read the whole source
when it can sort:

- **APIs that sort their pages** — ServiceNow (date fields: `opened_at`,
  `sys_created_on`, `sys_updated_on`…), InsightVM `assets` (`riskScore`),
  Airflow `dag_runs` (`start_date`, `end_date`, the logical date) and
  `import_errors` (`timestamp`): the API returns the pages in that order and
  the read stops once it has the top 10 (rows with an empty date count after
  the others, as in DuckDB). If the API turns out not to sort, a warning says
  so and everything is read — the answer is the same either way.
- **Query engines** — SQL databases, Athena, ADX, Glue / Blob Storage /
  local files: `ORDER BY … NULLS LAST LIMIT 10` goes inside the query.

Only dates, numbers and booleans are sorted by an API or a SQL database: text
follows the server's collation (case, accents), which isn't DuckDB's, so a
text ORDER BY is sorted here (Athena and the DuckDB scans sort text as DuckDB
does, so any column goes there). `-v` shows the decision:
`✓ ORDER BY start_date DESC → order_by`. `LIMIT n OFFSET m` asks the source
for `n + m` rows.

### Retries and timeouts

The HTTP connectors (ServiceNow, InsightVM, Axonius, SharePoint, REST
Countries) try a request again when it times out, the connection drops, or
the API answers 429 or 5xx: 3 more tries, waiting 2 s, 4 s, 8 s (a
`Retry-After` header wins; at most 60 s). A 4xx other than 429 isn't tried
again — a bad key or a wrong table won't get better. Each retry is a warning
in the log:

```
servicenow: table incident — ReadTimeout (no answer in time); try 2 of 4 in 2s
```

and once every try failed the error says so and what to change. Set it per
service in `blendhouse.json` (any of the keys; `"retry": false` = no retries):

```json
"servicenow": {"connector": "servicenow", "instance": "minhaempresa", "authentication": {…},
               "retry": {"retries": 5, "backoff": 2, "max_wait": 60, "timeout": 120, "statuses": [429, 500, 502, 503, 504]}}
```

`timeout` is the seconds one request may take (default: the connector's own,
60 s for ServiceNow's tables) — a big page (`default_page_size` 2000) on a slow
instance may need more. A pipeline file can set its own for that run only, on
top of the service's, put back when it ends:

```json
"retry": {"retries": 8, "timeout": 300}
"retry": {"servicenow": {"timeout": 180}}
```

A wait between tries stops at once when the read is paused or cancelled.
NVD keeps its own retries (`max_retries`, `timeout`), Airflow and Athena go
through boto3's.

**Rows per request** are each service's `default_page_size` in `blendhouse.json`
(ServiceNow and Axonius 200, InsightVM 500, Airflow 100, NVD 2000 — its own
maximum, SharePoint Graph's `$top`):

```json
"servicenow": {"connector": "servicenow", "instance": "minhaempresa", "default_page_size": 2000, "authentication": {…}}
```

A pipeline file can ask for its own size for that run only —
`"page_size": 2000` (every connector it reads) or
`"page_size": {"servicenow": 2000}` — and the services go back to their
size when the run ends, so the web app and other jobs keep theirs (an API's
own maximum still wins: NVD's 2000).

Bigger pages mean fewer requests, each one slower and heavier on the
server. A server that caps its pages below the size asked for (InsightVM's
own maximum, an instance setting) would make reading on by offsets of that
size skip rows; when the first page comes back short while the API says
there are more, the read stops with `PageCapError`, naming the size the
server allows. An API that reports no total (Axonius) can't be checked:
there a short page reads as the last one.

## Bootstrapping everything at once: `auto_register`

Instead of instantiating each wrapper and calling `register_api_function`
per method, `auto_register()` builds every configured wrapper and
registers all of its tables in one call. Each service has a `connector`
(which wrapper it is) and an `authentication` block (where its credentials
come from) — `authentication.type` picks one of three sources:

**1. `"local"` — hardcoded, fully offline, no secret store touched:**

```python
from blendhouse import DuckAPI

duck = DuckAPI()
duck.auto_register({
    "sharepoint": {
        "authentication": {
            "type": "local",
            "tenant_id": "...", "client_id": "...", "client_secret": "...",
        },
    },
})
```

**2. `"aws"` — AWS Secrets Manager:**

```python
duck.auto_register({
    "sharepoint": {
        "hostname": "company.sharepoint.com",
        "site_path": "/teams/myteam",
        "authentication": {
            "type": "aws",
            "region_name": "us-east-1",
            "secret_id": "prod/sharepoint/blendhouse",
        },
    },
})
```

**3. `"azure"` — Azure Key Vault:**

```python
duck.auto_register({
    "sharepoint": {
        "authentication": {
            "type": "azure",
            "vault_url": "https://my-vault.vault.azure.net/",
            "secret_id": "prod-sharepoint",
        },
    },
})
```

For `"aws"`/`"azure"`, the fetched secret is a JSON object matching the
wrapper's constructor — for SharePoint that's `tenant_id` + `client_id` +
one of `client_secret` / `thumbprint`+`private_key_pem` / `pfx_path` /
`private_key_pem`+`cert_pem`; for InsightVM it's `host` + `username` +
`password`. A PEM value with an escaped `\n` (common when a key passes
through a secrets manager) is fixed automatically. Neither backend needs
its SDK installed unless you actually use it (`pip install
"blendhouse[aws]"` / `"blendhouse[azure]"`), and Azure auth to the vault
itself uses `DefaultAzureCredential` (env vars, managed identity, `az
login`) rather than another hardcoded secret in the config.

Any field in the `authentication` block on top of `type`/`secret_id` is
layered onto the fetched secret: a plain value overrides that key, and a
value written as `"$secret.<key>"` pulls from a *different* key in the
same secret — handy when the vault's field names don't match what the
connector expects:

```python
"authentication": {
    "type": "aws",
    "secret_id": "prod/insightvm",
    "password": "$secret.svc_password",  # secret has "svc_password", not "password"
},
```

Registered tables are always prefixed by the key you gave the service in
the config dict, so `sharepoint`/`insightvm` above become
`sharepoint_list_items`, `insightvm_assets`, etc. This is what avoids
collisions when two wrappers expose a same-named table (both SharePoint
and InsightVM have a `sites` table) and lets you register more than one
instance of the same wrapper — use `connector` when the name you pick
doesn't match a wrapper name directly:

```python
instances = duck.auto_register({
    "sharepoint": {
        "connector": "sharepoint",
        "hostname": "company.sharepoint.com",
        "site_path": "/teams/myteam",
        "authentication": {
            "type": "aws", "region_name": "us-east-1",
            "secret_id": "prod/sharepoint/blendhouse",
        },
    },
    "insightvm_prod": {
        "connector": "insightvm",
        "authentication": {
            "type": "aws", "region_name": "us-east-1", "secret_id": "prod/insightvm",
        },
    },
    "insightvm_dev": {
        "connector": "insightvm",
        "host": "dev.local",
        "authentication": {"type": "local", "username": "a", "password": "b"},
    },
})

duck.sql("SELECT * FROM sharepoint_list_items WHERE list_name = 'Tasks'")
duck.sql("SELECT * FROM insightvm_prod_assets WHERE hostname = 'web-prod'")

# The instance dict also gives you direct access to wrapper methods
# that don't map to a table:
instances["sharepoint"].site_by_path("company.sharepoint.com", "/sites/marketing")
```

Both `insightvm_prod` and `sharepoint` share the same AWS region here — a
single `SecretsManager`/boto3 client is built and reused across them
automatically. If you'd rather build the backend yourself (tests, or
reusing one client across several `auto_register()` calls), pass it via
`secrets={"aws": my_secrets_manager}` / `secrets={"azure":
my_keyvault_client}`, and it's used as-is instead.

### Loading the config from a JSON file

To avoid declaring the `services` dict in code at all, drop it in a JSON
file and call `auto_register()` with no arguments. Copy
[`blendhouse.example.json`](blendhouse.example.json) to `blendhouse.json` and
fill in your own values — `blendhouse.json` is gitignored on purpose, since
a `"local"` block can hold literal secrets:

```bash
cp blendhouse.example.json blendhouse.json
# edit blendhouse.json with your real secret_id / credentials
```

```python
duck = DuckAPI()
duck.auto_register()
```

`blendhouse.json` in the current directory is used by default; pass
`config_path="/path/to/file.json"` or set the `BLENDHOUSE_CONFIG` environment
variable to point elsewhere. Passing a `services=` dict explicitly (as in
every example above) always skips the file lookup.

## Running locally with no connectors

Two connectors load local data through the same `auto_register()` config
— no credentials, no network:

```json
{
  "services": {
    "synthetic": {"connector": "python", "module": "synthetic.py", "kwargs": {"rows": 1000}, "table_prefix": ""},
    "files":     {"connector": "files",  "path": "data",                                       "table_prefix": ""}
  }
}
```

- `files`: every CSV / TSV / Parquet / JSON / JSONL in the folder is a
  table (a sub-folder of partitioned Parquet is one table); WHERE runs
  inside the DuckDB scan.
- `python`: your module's `tables(**kwargs)` returns `{name: function}`;
  each function is a table with normal push-down — a stand-in for an API.

```python
duck = DuckAPI()
duck.auto_register(config_path="examples/local/blendhouse.local.json")
duck.sql("SELECT a.hostname, o.owner FROM assets a JOIN owners o ON a.ip = o.ip WHERE a.os = 'linux'").df()
```

`table_prefix: ""` keeps bare table names (the default prefixes them with
the service name). Semantic search runs fully offline the same way:

```bash
python -m blendhouse.semantic --config examples/semantic/blendhouse.local.json ask "Which machines communicated with 203.0.113.9?"
```

```python
from blendhouse.semantic import ask

print(ask("Which machines communicated with 203.0.113.9?",
          config_path="examples/semantic/blendhouse.local.json").report())
```

## Tables by address: `connector.table`, `connector.database.table`

Every table a connector gives can be written as `<service>.<table>`, and
the tables *behind* a connector — the ones its table function reads by
name — as `<service>.<part>[.<part>]`, the parts filling that function's
arguments in order:

```sql
SELECT * FROM nvd.cves                                   -- nvd_cves
SELECT * FROM s3_data.accountable_cyber.sharepoint_lists -- s3_data_table(database='accountable_cyber', table_name='sharepoint_lists')
SELECT * FROM sn.incident WHERE priority = '1'           -- sn_table(table_name='incident'), priority pushed down
SELECT * FROM sqlserver.dbo.Customers                    -- sqlserver_table(table_name='dbo.Customers')
SELECT * FROM adls.raw."events 2026"                     -- a part that isn't a plain name goes in double quotes
```

A connector whose table function takes just the table's name but whose
connection has a database of its own — ADX (its `database`), MySQL,
PostgreSQL, SQL Server, SQLite (the connection's) — puts it in the name:
`adx.SecurityDb.ProxyLogs`, `mysql.shop.orders`, `sqlserver.sales.dbo.Customers`
(the short `adx.ProxyLogs` still reads the same). *Register all* names them
that way, and the SQL tab groups them under that database.

A table with no database of its own — listed under **duckdefault** in the
SQL tab — can be written either way: `nvd.cves` or `nvd.duckdefault.cves`,
`sn.incident` or `sn.duckdefault.incident`. The name is yours to pick:
`"default_database": "home"` at the top of `blendhouse.json` (a plain name).
It isn't `default` out of the box because Glue and Hive have a real database
called that; where a connector's tables do have databases, like `s3_data`,
the name only reaches its own tables (`s3_data.duckdefault.tables`) —
anything else is read as a real database.

It's the same call underneath, so push-down, LIMIT and page-by-page
reading are exactly the call's. The table function behind a service is the
one its catalog lists (Glue, ADX, a database), else `<service>_table`
(ServiceNow). A reference without an alias gets its last part as one
(`… FROM nvd.cves WHERE cves.id = …`). Only names whose first part is a
connector are read this way — `information_schema.tables` stays DuckDB's —
and a wrong one says how to write it (`a table of s3_data is written
s3_data.<database>.<table_name>`), or that its connector didn't start.
The SQL tab lists and previews tables by address, and a saved table can be
made from one (`SELECT * FROM s3_data.x.y` → a table over that call). In
Python: `duck.address_of("nvd_cves")` → `"nvd.cves"`,
`duck.resolve_addresses(sql)`.

## Writing queries in KQL

The SQL tab has a **SQL | KQL** switch (KQL is in **beta**; the editor lists
its limits, and every table's ⓘ shows its examples in KQL): write Kusto Query Language instead,
over every registered table — ADX's and everyone else's, joined:

```kql
adx.ProxyLogs
| where Timestamp > ago(1d) and Host startswith 'web'
| join kind=inner (sn.incident | project Host = cmdb_ci, number) on Host
| project Host, Bytes, number
```

- **Translated to SQL** by the `kql` DuckDB extension built from
  [saoc90/kql-to-sql](https://github.com/saoc90/kql-to-sql) (the official Kusto
  parser), then run like any SQL: the time filter and `startswith` go to ADX,
  the join happens in DuckDB. The result shows the SQL it ran as (*Open as SQL*
  switches the editor to it).
- **Native on ADX**: when every table a query reads is one ADX connector's
  (`adx.X`), it's sent to the cluster as KQL, untouched but for the `adx.`
  prefix — the real Kusto engine. That works even without the extension.
- **Tables** by address (`adx.ProxyLogs`, `s3_data.security.proxy_logs`,
  `['adx.Proxy Logs']` when a part isn't a plain name) or by registered name.
- **Table functions**, three ways: `sn.incident`, `sn_table('incident')` /
  `sn_table(table_name='incident')`, or `sn_table | where arg.table_name ==
  'incident'`.
- `ago()` / `now()` become the timestamp they mean (one clock per query), so
  time filters reach the source; `=~` reaches it as an exact case-insensitive
  match; `has` / `has_cs` reach it as the `contains` they imply (DuckDB keeps
  the exact term match); a `where` after `project` / `extend` still reaches it
  (on a renamed column, as the source's name). `in (…)` and `or` don't —
  DuckDB applies them after reading. A typo is an error naming where (`KQL doesn't parse: Query operator
  expected (line 4, at "projct Host")`), never a different query.
- Queries only: management commands are refused, except `.show tables`.
  **Save as table** keeps the SQL a KQL query translates to.

**The extension, without .NET**: on the repo's **Releases**, the
*kql-extension* release has it built for Linux x64 (glibc 2.28+: RHEL/Alma/Rocky
8+, Ubuntu 20.04+, Debian 10+), macOS (Apple Silicon) and Windows x64 — download `kql-<platform>.duckdb_extension`, rename it
`kql.duckdb_extension` and put it in `~/.blendhouse/extensions/` (on Windows
`%USERPROFILE%\.blendhouse\extensions\`). The *kql extension* workflow
rebuilds and republishes it whenever the build changes (or *Run workflow*).

**Or build it** from source (needs the .NET 10 SDK — on Ubuntu
`apt-get install dotnet-sdk-10.0`):

```bash
scripts/build_kql_extension.sh   # → ~/.blendhouse/extensions/kql.duckdb_extension
```

It adds `kql_syntax_errors()` to the extension (the Kusto parser's own syntax
check, which blendhouse runs before translating). Elsewhere: `"kql": {"extension":
"path/to/kql.duckdb_extension"}` in `blendhouse.json` (relative to it) or the
`BLENDHOUSE_KQL_EXTENSION` env var. It's loaded unsigned into a private DuckDB
connection that only translates. In Python:

```python
from blendhouse.kql import KqlTranslator, run_kql

run_kql(duck, "adx.ProxyLogs | where Host == 'web01' | take 10").df()
KqlTranslator().to_sql("sn.incident | take 5", duck).sql   # the SQL (or the native call)
```

## Connecting SQL clients (PostgreSQL protocol)

blendhouse can also speak PostgreSQL's wire protocol, so any PostgreSQL
client connects to it as if it were a Postgres database: DBeaver, DataGrip,
psql, Power BI, Tableau, Metabase, Superset, psycopg, JDBC. It's the same
engine as `duck.sql()` and the SQL tab: the same tables, saved tables,
push-down and source cache — nothing is copied.

```bash
python -m blendhouse.pgserver --config blendhouse.json            # 127.0.0.1:5433, database "blendhouse"
python -m blendhouse.semantic serve --pg-port 5433              # with the web app, sharing its cache
psql -h 127.0.0.1 -p 5433 -d blendhouse -U me
```

```python
from blendhouse.pgserver import PGServer

server = PGServer.from_config(duck, "blendhouse.json").start()   # background thread; .serve_forever() blocks
```

**What a client sees.** Connectors are schemas: `nvd` holds `cves`, and a
connector's database is its own schema — the saved table
`s3_data.security.proxy_logs` shows as `proxy_logs` in schema
`s3_data.security`. Every table is listed (plain tables, catalogs, saved
tables, taken-over answers, table functions); a saved query is a view, with
its SQL. Table descriptions come along as comments. Tables without a
connector sit in `public`.

- **Table functions** — tables that need arguments — are listed in their
  connector's schema without the prefix: `servicenow_table(table_name)` is
  `servicenow."table"`, `glue_table(database, table_name)` is
  `s3_data."table"`, SharePoint's `list_items` (it needs a list) is
  `sharepoint.list_items`. Their comment says what they need; give it in
  the WHERE, qualified or not:

  ```sql
  SELECT t.number, t.state FROM servicenow."table" t
  WHERE t.table_name = 'incident' AND t.state = 2     -- or arg.table_name = 'incident'
  ```

  Without it the error says which argument is missing. Their columns change
  with the arguments, so the tree shows the placeholder column for them.
  (In the web app and scripts `servicenow.table` means ServiceNow's table
  named "table" — only a SQL client's listing names the function so.)
- **The tables behind a catalog are listed too**, without saving anything:
  every table a connector's catalog lists — `servicenow.incident`,
  `s3_data.security.proxy_logs` — read only when queried. The ServiceNow
  one needs read access to `sys_db_object`; without it only the function
  above is there. The catalogs are read in the background when the
  server starts (a big one takes a few seconds: refresh the client's tree),
  and again after `catalog_refresh` seconds (default 3600).
  `"catalog_tables": false` turns it off; `["servicenow"]` reads only those
  connectors' catalogs. A table function without a catalog still works by
  address in any query (`SELECT * FROM svc.x`) — or save it to see it.
- **Columns**: an API's columns are only known once something read the
  table. When a client asks for one table's columns (expanding it in its
  tree, *Generate SQL*), the server reads one row of it right then
  (`LIMIT 1`, at most 3 tables per request, 15 s) and answers with the real
  ones. Otherwise the table shows one column, `run_a_query_to_list_columns`
  — SQL a client builds from it still runs (in a SELECT list it means every
  column). What's learned is kept in `~/.blendhouse/pg_columns.json`
  (`pg_server.columns_file`); refresh the client's tree to see it.
- The client's active schema (DBeaver's *Set active schema*, `SET
  search_path`) works: `SELECT * FROM cves` with `nvd` active reads `nvd.cves`.
- What clients write works as they write it: `"s3_data.security"."proxy_logs"`,
  `public.my_view`, `$1` parameters, prepared statements, binary values,
  `setMaxRows` / fetch sizes, `SET` / `SHOW` / `BEGIN` / `ROLLBACK`, and
  cancelling a running query (psql's Ctrl+C, DBeaver's Stop) — it stops
  before the next API call or page.
- **Read-only**: the SQL tab's guard (only read statements) and no file or
  network access from SQL.
- **Saved tables** appear in their connector's schema (a name with the
  default database, `sharepoint.duckdefault.tasks`, shows as
  `sharepoint.tasks`), as views when they're saved queries. Saved in the web
  app — even while `python -m blendhouse.pgserver` runs as another process —
  they show up on the client's next refresh: the server follows
  `blendhouse.json`.
- **Saving tables from the client** (off by default — `"allow_saved_tables":
  true` in `pg_server`, or `--allow-saved-tables`): `CREATE [OR REPLACE]
  VIEW`, `DROP VIEW [IF EXISTS]`, `ALTER VIEW … RENAME TO` and `COMMENT ON
  VIEW … IS` write the saved table into `blendhouse.json` (a `.bak` kept),
  exactly as *Save as table* in the web app does — the web app and other
  clients see it on their next refresh. The name is where it goes:
  `"sharepoint.projects".open_tasks` (or `sharepoint.projects.open_tasks`
  with schema `sharepoint` active) creates the database `projects` under
  `sharepoint`; a bare name with no connector schema active is a plain saved
  table. A plain call of a table (`SELECT * FROM servicenow.incident`) is
  stored bound, so push-down keeps working; anything else is stored as a
  saved query. Only saved tables can be replaced, renamed or dropped; the
  body must be a read query, and a dotted name must start with a connector.

  ```sql
  CREATE OR REPLACE VIEW "sharepoint.projects".open_tasks AS
    SELECT * FROM sharepoint.list_items WHERE arg.list_name = 'Tasks' AND status = 'Open';
  COMMENT ON VIEW "sharepoint.projects".open_tasks IS 'Open tasks of every project';
  ```

**Signing in** — `pg_server` in `blendhouse.json`:

```json
"pg_server": {
  "enabled": true,
  "host": "0.0.0.0",
  "port": 5433,
  "authentication": {"type": "aws", "secret_id": "prod/blendhouse/pg-users"},
  "tls": {"cert": "certs/server.crt", "key": "certs/server.key"},
  "ssl_required": true,
  "allow_saved_tables": false,
  "catalog_tables": true
}
```

`authentication` is resolved like any connector's block (`local`, `aws`,
`azure`, `$secret.<key>`); its secret is `{"user": "password", ...}`.
Without it, the `BLENDHOUSE_PG_PASSWORD` environment variable is the
password for any user name; with neither, there's no password — allowed
only on `127.0.0.1`. Off this machine, set `tls` (clients connect with
`sslmode=require`; `ssl_required` refuses the rest): passwords are sent as
clients send them, in clear text inside the connection. `enabled` starts it
with `serve`; `python -m blendhouse.pgserver` always starts it.

Every client queries with the connectors' own credentials — the server's,
not the person's. Give access to the endpoint to whoever may read every
table it lists.

## Discovering what's registered

```python
duck.sql("SHOW TABLES")          # or duck.list_tables() for a pd.DataFrame
```

Everything registered is queryable with `SELECT ... FROM`, but not
everything is a plain table — the `kind` column says which is which, and
`usage` shows how to query it:

| `kind` | What it is | `usage` example |
|---|---|---|
| `table` | data, selectable as-is | `SELECT * FROM alerts LIMIT 10` |
| `table function` | data behind required arguments that say *which* data | `SELECT * FROM glue_table(database='<database>', table_name='<table_name>') LIMIT 10` |
| `catalog` | lists what a source contains — how you find those arguments | `SELECT * FROM glue_tables` |
| `raw query` | runs a query you write in the source's own language | `SELECT * FROM db_query(sql='<sql>')` |

### blendhouse's own state: `blendhouse.*`

Every `auto_register()` also registers five read-only tables about blendhouse
itself:

| Table | What it holds |
|---|---|
| `blendhouse.services` | each connector of the config: `started`, the `error` when it didn't, its `tables`, `auth_type` / `secret_id`, its other options (secrets masked) |
| `blendhouse.tables` | `SHOW TABLES`, plus each table's `service` and `address` |
| `blendhouse.saved_tables` | the saved tables: kind, definition, description, whether it `registered` and the `error` when not |
| `blendhouse.settings` | the config file as it is now, one row per setting (`services.servicenow.timezone`), `section`, `service` |
| `blendhouse.pipeline_runs` | each pipeline's last successful run and watermarks, from the `lake.state` folder |

```sql
SELECT name, error FROM blendhouse.services WHERE NOT started;
SELECT key, value FROM blendhouse.settings WHERE section = 'lake';
SELECT pipeline, last_success_at FROM blendhouse.pipeline_runs ORDER BY last_success_at;
```

**No secret is ever shown**: a value whose key reads like one (password,
token, api key, connection string…) is `***` — the same rule as the web
app's Config tab — and `"$secret.<key>"` references stay (they say where a
secret is, not what it is). Don't point a `files` connector at the folder of
`blendhouse.json` instead: it would read the file as it is, `local` passwords
included. `"system_tables": false` (top level) turns them off; a service
named `blendhouse` keeps its name and these aren't registered.

**Glue tables are read the way Athena reads them.** For a Parquet table,
blendhouse doesn't glob the table's whole S3 prefix: the WHERE's conditions on
partition keys go to Glue (`get_partitions` with an `Expression`, served by
the table's partition indexes when it has them) — or, for a table with
**partition projection**, the partitions are computed from its
`projection.*` properties and `storage.location.template` with no Glue call
(enum, integer, date and injected keys). Only those locations are listed,
several at once, and each listing is kept for `listing_ttl` (60 s). Files
whose name or folder starts with `_` or `.` (`_SUCCESS`, `.hive-staging`,
`_temporary`) are skipped; every other object is read as Parquet whatever
its name — Athena's own output files have no `.parquet` extension.
Partitions stored outside the table's folder get their values from Glue.
DuckDB keeps listings and Parquet footers it already read. Options on the
service: `list_files` (false → the old `**/*.parquet` glob), `listing_ttl`,
`list_threads`.

```sql
SELECT * FROM s3_data.security.proxy_logs WHERE dt = '2026-09-30' AND host = 'x'
-- glue: get_partitions(dt = '2026-09-30') → 1 partition(s)
-- glue: listed 1 location(s) in 0.21s
```

What makes the read itself fast is how the files are written: partition by
what you filter most, sort by the column you search within a partition
(Parquet's per-block min/max then skip most of the file), bloom filters for
exact lookups on ids/IPs, fewer bigger files — or an Iceberg/Delta table,
whose manifest lists each file's min/max (blendhouse reads both).

**Or let Athena run it** (`connector: "athena"`). The `glue` connector reads
the files here, with DuckDB; the `athena` connector sends the SQL to Athena,
which scans S3 on its own machines and returns only the answer — the better
choice when the tables are big and the WHERE keeps a small part:

```json
"athena": {
  "connector": "athena",
  "workgroup": "primary",
  "reuse_minutes": 60,
  "authentication": {"type": "local", "region_name": "us-east-1", "profile_name": "prod-account"}
}
```

```sql
SELECT host, count(*) FROM athena.security.proxy_logs
WHERE day >= DATE '2026-09-01' AND host LIKE '%corp%'
GROUP BY host
-- athena: SELECT * FROM "security"."proxy_logs" WHERE "day" >= DATE '2026-09-01' AND "host" LIKE '%corp%'
```

- The WHERE (`=`, LIKE, ILIKE, comparisons, a join's keys) and a safe LIMIT
  become Athena SQL, values typed by the table's columns; anything Athena
  can't take exactly stays with DuckDB.
- Big answers come back as `UNLOAD` to Parquet in the workgroup's output
  location, read by DuckDB straight from S3 and deleted afterwards; small
  ones (a LIMIT up to `api_rows`, 1000) through the API. `results: "api"` or
  `"unload"` forces one.
- `reuse_minutes`: Athena reuses the result of the same query within that
  time, without scanning (or billing) again.
- Cancelling (✕ in the page, a SQL client's cancel) stops the Athena query.
- `athena_query(sql=…)` runs any Athena SQL; `athena_databases`,
  `athena_tables`, `athena_columns` list the catalog, and
  `athena.<database>.<table>` addresses any table.
- Needs `athena:StartQueryExecution/GetQueryExecution/GetQueryResults/
  StopQueryExecution/GetTableMetadata/ListTableMetadata/ListDatabases/
  GetWorkGroup`, Glue read access, and S3 read/write/delete on the results
  location.

Catalogs of table functions: `glue_tables` / `glue_databases`, `adx_tables`,
`<db>_tables` (SQL databases), and `servicenow_tables` — the instance's
tables from `sys_db_object` (`table_name`, `label`, `extends`, `scope`;
filters on those are sent to ServiceNow), each one readable as
`servicenow.<table_name>`:

```sql
SELECT table_name, label FROM servicenow_tables WHERE table_name LIKE 'u_%'
```

The other columns: `pushdown` (which WHERE conditions / LIMIT the source
applies itself — anything else still works, DuckDB filters after
fetching), `source` (the connector), `endpoint` (URL, connection string
with the password redacted, or file path) and `description`.

```python
duck.list_tables(kind="table")                        # only plain tables
duck.list_tables(kind=["table", "table function"])    # only data
duck.list_tables(details=True)                        # + streaming, raw Python signature
```

## Natural-language search (`blendhouse.semantic`)

On top of the tables above, `blendhouse.semantic` answers questions in
plain language. It uses a hand-maintained **semantic catalog** (YAML:
what each source's fields mean, entities, activities, and how sources
join). Questions go through independent, probability-scored decisions,
then a validated logical plan, and only then SQL. Low-confidence
decisions come back as a clarification request and never execute.

How a question is read — rules find, the decision engine (Jev) decides:

- **Rules extract** what can be read exactly: values (IPs, e-mails,
  domains, quoted text), known values from the catalog (`critical`,
  `failed`), time windows (`in the last year`, `entre ontem e hoje`), and
  what the wording suggests (a count? a list? a question about the
  catalog?).
- **The engine decides**, in one batch per question: what the question
  is about — **the data, this assistant, or neither** (so "…in the CISA
  KEV catalog" is about CVEs, not about this assistant's catalog) —, what
  it asks for, which tables, fields and joins. The rules' findings are
  facts it reads, not decisions.
- **Before asking you, it judges whole plans.** When a decision is in
  doubt, every reading the question allows is planned **in parallel**
  (no data read), described in plain words, and judged side by side in
  one batch: *which of these answers the question?* and, for each, *does
  it answer exactly what was asked?*. A clear winner runs (the answer
  shows *Readings considered*); otherwise you get the question, as
  before. `semantic.hypotheses` tunes it (`max_hypotheses`, `depth`,
  `threshold`, `margin`, `check`, `enabled`).
- **You see what it's doing, and can stop it.** While a question runs,
  the page lists each step as it happens — reading the question, finding
  the tables, asking the decision engine (and what about), laying out the
  plan, writing the SQL, reading each table (page by page, with rows read
  and kept). **⏸ Pause** stops at the next step and shows what it has so
  far: the SQL, the tables read, the decisions — *Open in the SQL tab* to
  take it from there — then **▶ Continue**. **✕ Cancel** gives up at once
  and shows the same. A call already in flight (to Jev, an LLM or an API)
  finishes first; pages of a big table are the natural stopping points. In
  Python: `with blendhouse.common.progress.tracking(p := Progress()): search.search(q)`
  from a thread, and `p.pause()` / `p.resume()` / `p.cancel()` (raises
  `blendhouse.common.progress.Cancelled` in the search) from another.
- **A quick sample first, every row on request.** Next to *Ask*, pick how
  many rows an answer shows first (10 · 50 · 100 · 500 · 1,000 · all;
  remembered per browser). The question stops reading as soon as it has
  them (one more, to know whether there are more): a big API gets one
  request of that size when it can apply every filter itself, or is read
  page by page only until then — even for "which/different …" answers,
  whose de-duplication and order then apply to the sample (the full, sorted
  answer is *Get all rows*). When there are more, **Get all rows** fetches them
  as a background job, with the same steps, pause and cancel — instantly,
  without reading again, when what was read was already everything the
  filters let through. In Python: `search.search(q, sample=100)` (or
  `SemanticSearch(sample=…)`, `semantic.sample`), `result.has_more`,
  `search.fetch_all(result)`.
- **What was read is kept.** The rows each table contributed (every catalog
  column, after its filters) stay in DuckDB for the latest answers
  (`keep_answers`, 20): *＋ Columns* and *Get all rows* answer from them
  (the panel says "From the rows already read — nothing fetched again");
  when they aren't there anymore, the page shows the steps of reading
  again.
- **Config → Catalog connections.** Every table of the catalog, its
  system, and whether it's connected — and when it isn't, why ("its service
  'world' failed to start — …", "did you mean 'world_countries'?"): such a
  table is left out of answers until that's fixed. *Test* reads one row
  now, since a registered source can still refuse (a bad key, the network).
  "Which systems are connected?" shows a failed system too.
- **More columns after the answer.** An answer that is rows has a
  **＋ Columns** button: the other fields of the tables it read, the ones
  the question filtered on (and the time field) first — *add these* shows
  them in one tap, *All columns* every column, *Clear* goes back. Each pick runs **the same plan** again with that column
  next to what was asked: nothing is decided again (no Jev or LLM call),
  the filters stay, and *Take over from here* takes what's on screen. In
  Python: `search.with_columns(result, ["nvd_cves.severity",
  "nvd_cves.published"])` (or `conversation.with_columns(...)`;
  `search.column_options(result)` lists what can be added; `[]` goes back).
- **Big sources are read page by page.** When a source can't be capped
  at the API (a filter it doesn't take, a join, a count), and its table
  has a streaming function, each page is filtered by DuckDB as it arrives
  and only matching rows (and only the columns used) are kept — the whole
  API result is never held in memory. A plain list stops asking for pages
  once it has enough rows. `semantic.stream: false` turns it off.
- **"not" excludes.** "alerts that are *not* critical" filters
  `severity <> 'critical'` ("não", "sem", "never", "without"… too); accents
  never stop a match ("críticos" = "criticos").
- **Yes/no columns get words.** Catalog generation gives every boolean
  field words for its `true` value — from its name (`in_kev` → "in kev",
  "kev"; `mfa_enabled` → "mfa") plus what the LLM adds ("cisa kev", "known
  exploited") — so "CVEs in the KEV catalog" becomes `in_kev = true` and
  "not in KEV" `in_kev <> true`. A catalog drafted before this needs the
  table redrafted (Config → Semantic catalog → Redraft) or the words added
  by hand: `in_kev: {values: {"true": [kev, cisa kev, known exploited]}}`.

```bash
pip install -e ".[semantic]"
python examples/semantic/demo.py   # the 6 MVP questions against sample data
```

```python
from blendhouse import DuckAPI
from blendhouse.semantic import SemanticSearch

duck = DuckAPI()
duck.auto_register()                               # the virtualization layer
search = SemanticSearch("catalog.yaml", duck)      # table: names = registered tables

result = search.search("Which users accessed github in the last 24hrs?")
result.status      # "ok" | "needs_clarification" | "invalid_plan"
result.sql         # the SQL that ran
result.results     # pd.DataFrame (None unless status == "ok")
result.decisions   # every judgment, with its probability

# showing it to someone
result.report()                      # text: status, decisions, the answer or why not
result.to_json(results_only=True)    # just the rows, as JSON (dates in ISO)
result.to_json(indent=2)             # everything: status, SQL, decisions, rows, clarification
result.clarification, result.options # when status == "needs_clarification": why, and what to pick from
```

Everything can be configured in `blendhouse.json` (see
`blendhouse.example.json`), with API keys pulled from the same
local/AWS/Azure `authentication` blocks the connectors use. Every AI model
is declared once, by a name you choose, in the top-level `ai_providers`
section (see [AI providers](#ai-providers-llms-and-the-decision-engine)).
The `semantic` section only uses those names:

- **The decision engine** makes the judgments: which entity, which
  activity, which sources are relevant. Set it with
  `decision_engine.ai_provider`. That can be Jev on TypeSafe's API, Jev on
  OpenRouter, or any chat model. Without it, an offline lexical baseline
  decides.
- **An LLM** (`default_llm`, or one per stage) drafts the semantic catalog
  from your registered tables and extracts values from questions
  (`extractor.type: "llm"`). You can replace every system prompt.
  **Questions in any language**: that same extraction call also reads
  the question in English (`intent.english_question`), so answer wording,
  retrieval and the catalog's keywords and synonyms only need to exist in
  English. "Quantos alertas críticos por regra?" is read as "How many
  critical alerts per rule?", and "críticos" matches `severity =
  'critical'`. No extra call is made.
  - **Values are protected.** IPs, emails, domains and quoted text become
    `⟦n⟧` placeholders before the LLM sees the question, and are put back
    after. Every other value it extracts must appear in the question as
    written, and verbatim in the translation.
  - **Unsafe translations are dropped.** A translation that loses a value
    is discarded, with a warning in the log, and the question is read as
    asked.
  - **The original is kept.** The decision engine gets both the English
    reading and the original. Clarifications and the transcript show
    your own words.
  - **Turning it off.** Use `"extractor": {"type": "llm", "translate":
    false}`. With `"type": "rules"` there is no translation, and the
    Portuguese answer wording in `shapes.py` still applies.
  **No LLM at question time?** Use `"extractor": {"type": "rules"}`.
  Values are then pulled out by rules and the catalog: IPs, domains,
  emails, time ranges ("last 24 hours"), catalog values and their
  synonyms, quoted terms, "user X". Every judgment stays with the decision
  engine (Jev), and the LLM only drafts the catalog. A
  Claude key comes from `ANTHROPIC_API_KEY` or from an `authentication`
  block in the entry that yields an `api_key`
  (`{"type": "aws", "secret_id": "prod/anthropic", "api_key": "$secret.key"}`).
  If it finds neither, it fails at startup and tells you where to put the key.
  In a notebook, the kernel only sees environment variables that existed
  when it started, so either restart the kernel or set
  `os.environ["ANTHROPIC_API_KEY"]` before calling anything.
  Without an explicit table list, it drafts every plain table **and every
  table behind your connectors**, found through their catalogs (each Glue
  table via `glue_table(database=…, table_name=…)`, each ADX table, each
  table/view of a SQL database). Narrow it down in `catalog_generation`:

  ```json
  "catalog_generation": {"include": ["security.*", "ProxyLogs"], "exclude": ["*_tmp"], "max_tables": 50}
  ```

### Keeping the catalog up to date

`generate-catalog` maintains the catalog `ask` reads (`catalog_path`) in
place. It doesn't rewrite the file from scratch:

- Each source it drafts is stamped with `generated_at` (and
  `generated_by`, the model that drafted it).
- **Each run drafts only what needs it.** That means tables not in the
  catalog yet, generated sources older than `max_age`, and whatever you
  force. Everything else is kept as it is. With nothing to draft, it
  makes no LLM call and leaves the file untouched.
- **Sources without `generated_at` are yours.** Sources you wrote by hand,
  or drafted ones whose `generated_at` you deleted to keep your edits, are
  only redrafted when forced by name.
- **`notes` are yours too.** Every source and every field in the
  generated YAML has a `notes: ''` slot right below its `description`.
  Write there. The LLM never writes them. They're kept when the source is
  redrafted and given to the LLM as context then. YAML `#` comments are not
  kept, because the file is rewritten.
- Your own `critical` flags, entity and activity definitions, and
  relationships are kept as well. New ones are added.
- `max_tables` caps how many sources one run drafts; the rest wait for the
  next run.

```json
"catalog_generation": {"max_age": "7d", "auto_refresh": true}
```

`max_age` takes `"7d"`, `"12h"`, `"30m"`, `"2w"` or a number of seconds.
Omitted, drafted sources never expire, so only new tables get drafted.
`auto_refresh` makes `ask` / `SemanticSearch.from_config` draft whatever
is missing or expired before answering. If that fails, it warns and
answers with the catalog as it is.

```yaml
sources:
  proxy_logs:
    table: glue_table
    args: {database: security, table_name: proxy_logs}
    description: One row per HTTP request through the Zscaler proxy.
    notes: Only covers the corporate network; VPN traffic is in vpn_logs.   # yours, kept
    generated_at: 2026-09-25T12:00:00+00:00                              # delete to lock your edits
    generated_by: claude_strong (anthropic claude-opus-5)
    fields:
      url:
        semantic_type: url
        notes: Query strings are stripped before logging.                   # yours, kept
```

**Forcing a redraft, or updating part of the catalog.** Both take
*selectors*, which are fnmatch patterns and ignore case. The "service" is
the name you gave the connector in `services`:

| Selector | Matches |
|---|---|
| `glue` | every table of the `glue` service |
| `glue:security.*` | the `glue` tables in database `security` |
| `glue:security.proxy_logs` or `glue:proxy_logs` | one table of that service |
| `proxy_logs` / `security` | a table by its catalog name, its registered table, `database.table`, or any single argument |
| `*` | everything |

```bash
python -m blendhouse.semantic generate-catalog                                   # new + expired only
python -m blendhouse.semantic generate-catalog --force                           # redraft every generated source
python -m blendhouse.semantic generate-catalog --force "*"                       # rewrite everything, hand-written too
python -m blendhouse.semantic generate-catalog --force glue:security.proxy_logs  # exactly this table, nothing else
python -m blendhouse.semantic generate-catalog --force glue adx:ProxyLogs        # these, nothing else
python -m blendhouse.semantic generate-catalog --only glue                       # update (new + expired) glue's tables only
python -m blendhouse.semantic generate-catalog --only glue --force               # redraft all of glue's tables
```

```python
generate_catalog(force=True)
generate_catalog(force="glue:security.proxy_logs")
generate_catalog(only="glue")
generate_catalog(only=["glue:security.*", "adx"], force=True)
```

- **Forcing by name** redrafts exactly those tables. It doesn't also
  pick up new or expired ones, and it includes hand-written sources.
- **Your `notes`** are kept in every case.
- **New tables in a connector** (a new Glue table, a new ADX table) are
  picked up by any run without `--force`, or with `--only` naming their
  service.
- **To start from nothing,** move the file away. Your notes go with it.

**What the data looks like.** Generation also profiles each table from
up to `profile_rows` rows (default 1000), with pandas and not the LLM,
and stores the result in the catalog:

- **Per field:** a `profile` with distinct values, share of empty
  values, and min/max (numbers and dates, including dates stored as text).
- **Per source:** how many rows were sampled and the date range of its
  time field.
- **Category columns** (few distinct values that repeat, like `severity`
  or `rule`) get every value added to `values`, so "critical" or "brute
  force" match even if the LLM didn't list them. Identifiers (IP, user,
  domain...) never become lists.

All of this goes into what the decision engine reads, e.g. *"… Known
values: 'low', 'critical'"*, *"Mostly empty (95% of sampled rows)"*,
*"Sampled records span 2026-09-01 to 2026-09-20"*. It's refreshed
whenever the source is redrafted. It describes the sampled rows, not
necessarily the whole table.

Real example values are **opt-in**, because they write real data into
the file: `"sample_values": 3`. Even then they're skipped for user/email
fields unless you set `"sample_sensitive": true`.

```json
"catalog_generation": {"profile_rows": 1000, "sample_values": 3, "max_enum_values": 20}
```

**Entities and their keywords, from the data.** After the LLM's drafts
are merged, generation tidies the vocabulary with plain rules (no model):

- **Value shapes type fields.** A column whose values are nearly all
  (≥ 90%) IP addresses, emails, URLs or domains gets that
  `semantic_type` when the LLM left it untyped. The shape is kept in
  the field's `profile`. The LLM's own typing always wins.
- **An entity no field holds is merged.** Say the LLM invents `host`,
  but your hosts are identified by IP address. No field is typed
  `host`, so a question about hosts could never be answered, only asked
  back. Instead, `host` is merged into the entity that is held: the one
  its description or keywords name ("identified by its IP address"),
  else the one held by the sources that claimed it. Its name and
  keywords (`host`, `hosts`, `machine`...) become keywords of that
  entity (`ip_address`), sources that listed it now list the target,
  and the run's warnings say so. It also applies to entities already in
  your catalog, on the next redraft. An orphan with nothing to merge
  into is kept, with a warning.
- **Field names become keywords** of the entity they hold (`src_ip` →
  "src ip" on `ip_address`, `owner` on `user`). Keywords are capped at 25.

So you don't need to add `host`/`hosts` to `ip_address` by hand: run
`generate_catalog(force=True)` and check `entities` in the file. You can
still add keywords yourself; the ones you add are kept.

**API documentation.** For a table behind an HTTP API, the API's own docs
say what the data sample can't: what a field means, every allowed value,
units and formats. Point tables at their docs with `api_docs`, keyed by
the same selectors as `--force` / `--only` (a whole service, or
`service:table`, which wins over the whole service):

```json
"catalog_generation": {
  "api_docs": {
    "insightvm": "docs/insightvm-openapi.json",
    "servicenow:incidents": {"location": "https://intranet.example.com/docs/incident.md"},
    "billing": {"location": "docs/billing.yaml", "operation": "GET /v2/invoices"},
    "helpdesk": {"content": {"tables": {
      "tickets": {
        "description": "Help-desk tickets, one per request.",
        "notes": "Closed tickets are purged after 90 days.",
        "fields": {
          "st": {"description": "Ticket state", "values": {"O": ["open"], "C": ["closed", "done"]}},
          "prio": "Priority, 1 (highest) to 4"
        }
      }
    }}}
  }
}
```

Docs can come from a **file** (a relative path resolves against the
config file's folder), a **URL**, or **inline** in the config
(`content`). Inline docs suit internal APIs with no published docs.
Three formats are understood:

- **OpenAPI / Swagger** (JSON or YAML). The operation behind each table
  is found by name: the table, the connector method, and its structural
  args (`assets` → `GET /api/3/assets`, the listing rather than
  `/assets/{id}`). Set `operation` when the name doesn't match. Only that
  operation goes to the LLM: its summary, its parameters, and the
  response fields that match the table's columns. Paged envelopes
  (`resources`, `value`, `data`...) are unwrapped, and nested objects are
  flattened with `_` the way DuckAPI does (`os.family` → `os_family`).
- **Field docs** (JSON or YAML) that you write for an API without a spec:
  `{"description", "notes", "fields": {column: "text" | {description,
  enum, values}}}`. For several tables in one file, use
  `{"tables": {name: {...}}}`; the entry named like the table is used.
- **Text** (Markdown, HTML, plain). Only the sections that mention the
  table or its columns are sent, up to `api_docs_max_chars` (default
  6000). A short document is sent whole.

What the docs settle is applied without the LLM:

- Documented `enum`s, and `values` with their synonyms, are added to the
  field's value list, even values the sample didn't contain.
- A field the LLM left without a description gets the documented one.

Each source records its docs as `api_docs: GET /api/3/assets
(docs/insightvm-openapi.json)`. A file that can't be read, or an
operation that can't be matched, is a warning, and the table is drafted
without docs. The docs describe the API as designed. The columns and the
profile describe what the connector actually returns, and only real
columns are cataloged.

**Watching it work.** Generation uses the same verbose mode, with the
same levels, as the virtualization layer: `True` / `"info"` shows
progress, and `"debug"` also shows what goes to the LLM (each table's
profile and sample rows) and what comes back. Turn it on with
`generate_catalog(verbose="info")`, which also works when you pass your
own `duck=`. The CLI takes `-v` / `-v debug`; `DuckAPI(verbose=...)` and
`BLENDHOUSE_VERBOSE=info` work too. You get the plan (how many tables are new,
expired or kept), then `[n/total]` per table with its profile and each LLM
call's time and tokens, time elapsed and left, then the linking pass and
what the merge dropped:

```
catalog: 12 tables — drafting 3 (2 new, 1 expired), keeping 9
[1/3] security_proxy_logs (new) — profiling glue_table(database='security', table_name='proxy_logs')
  18 columns, 5 sample rows, with your notes — asking catalog (openrouter anthropic/claude-sonnet-5)
  llm anthropic/claude-sonnet-5 → GenSource: 6.2s · 3,410 in / 820 out tokens
  → 14 fields, entities user, host, activities web_access · 6.4s elapsed · ~12.8s left
...
linking 12 sources (3 drafted, 9 kept) — asking catalog (...) for entities, activities and joins
merged: 12 sources, 6 entities, 4 activities, 9 relationships · 24.1s total
```

**Using the catalog in your process.** Whatever reads `catalog_path`
picks the catalog up, with nothing extra to load:

```python
from blendhouse.semantic import SemanticSearch, ask, connect

ask("Which users accessed github in the last 24hrs?")      # reads blendhouse.json → catalog_path

duck = connect()                                          # or keep the pieces around
search = SemanticSearch.from_config(duck)                 # catalog_path, engine, LLMs from the config
search.search("Which hosts queried example.com?")

search = SemanticSearch("semantic_catalog.yaml", duck)    # or any catalog file, directly
```

The catalog is read once, when the `SemanticSearch` is built. After
regenerating, build a new one (`ask()` builds one per call). With
`auto_refresh`, building it also brings the catalog up to date first.

To review drafts before they go live, set `catalog_generation.output_path`
to another file. Generation then maintains that file, and you copy what
you approve into `catalog_path`.

Every command works from the terminal **and** from Python — the CLI is a
thin wrapper over the same functions, so both run identical code:

```bash
python -m blendhouse.semantic generate-catalog   # draft what's new or expired into the catalog
python -m blendhouse.semantic ask "Which users accessed github in the last 24hrs?"
python -m blendhouse.semantic jev-check          # one real decision call: key, network, parsing
```

```python
from blendhouse.semantic import ask, generate_catalog, jev_check

result = generate_catalog()                    # writes semantic_catalog.yaml
print(result.summary())                        # what the CLI prints (+ result.warnings, result.catalog)

result = ask("Which users accessed github in the last 24hrs?")
print(result.report())                         # what the CLI prints
result.results                                 # the answer as a pd.DataFrame
result.sql, result.decisions                   # the SQL that ran, every judgment

print(jev_check().ranked())                    # raises if the key/network/parsing fails
```

| CLI | Python |
|---|---|
| `ask "..."` | `ask("...")` → `SearchResult` (`.report()`, `.results`, `.sql`, `.decisions`) |
| `ask "..." --plan-only` | `ask("...", execute=False)` |
| `ask "..." --json` | `ask("...").to_dict()` (or `.to_json()`) |
| `ask "..." --interactive` | `search.conversation("...")` + `.answer(reply)` until `.done` |
| `generate-catalog` | `generate_catalog()` → `GenerationResult` (`.summary()`, `.catalog`, `.warnings`, `.path`) |
| `generate-catalog --out x.yaml` | `generate_catalog(out="x.yaml")` (`write=False` to keep it in memory) |
| `generate-catalog --force` | `generate_catalog(force=True)` |
| `generate-catalog --force glue:security.proxy_logs adx` | `generate_catalog(force=["glue:security.proxy_logs", "adx"])` |
| `generate-catalog --only glue` | `generate_catalog(only="glue")` |
| `jev-check` | `jev_check()` → `Classification` |
| `calibrate questions.json` | `calibrate("questions.json")` → `CalibrationReport` (`.summary()`, `.thresholds`) |
| `serve` | `serve()` — the web app ([Feedback](#feedback-learning-from-what-users-say)); `serve(run=False)` → the FastAPI app |
| `serve --edit-config` / `serve --no-sql` | `serve(allow_config_edit=True)` — saving `blendhouse.json` from the Config tab; `serve(allow_sql=False)` — turns the SQL tab off |
| `serve --no-ask` / `serve --ask` | `serve(ask=False)` — starts without Ask (no catalog, no AI loaded); `serve(ask=True)` — on whatever the config says. Without either: `"semantic": {"enabled": …}` (default true), switchable in Config → *How questions are read* |
| `serve --pg-port 5433` | `serve(pg_port=5433)` — also serve the tables over the PostgreSQL protocol, for SQL clients |
| `feedback-report` | `feedback_report()` → `FeedbackReport` (`.summary()`, `.stats`) |
| `feedback-to-eval` | `feedback_to_eval()` → `FeedbackEvaluation` (`.summary()`, `.dataset`, `.report`, `.calibration`) |
| `feedback-suggest --accept ID` | `feedback_suggest(accept=["ID"])` → `SuggestionReport` (`.summary()`, `.suggestions`) |
| `feedback-export --since 7d --redact` | `feedback_export(since="7d", redact=True)` → `FeedbackExport` (`.summary()`, `.markdown`, `.path`, `.gaps`) |
| `--config path` | `config_path="path"` |
| `-v` / `-v debug` | `verbose="info"` / `verbose="debug"` |

Each call builds a `DuckAPI` from the config's `services`. In a notebook,
build it once and pass it along instead:

```python
from blendhouse.semantic import SemanticSearch, ask, connect

duck = connect()                               # DuckAPI + auto_register() from blendhouse.json
ask("Which users accessed github in the last 24hrs?", duck=duck)

search = SemanticSearch.from_config(duck)      # or keep the whole pipeline around
search.search("Which hosts queried example.com?")
```

### Feedback: learning from what users say

Users can say whether each answer answered their question, and why not.
That feedback is tied to the whole decision trail and turned into better
decisions, without retraining anything. None of it changes the catalog
until a person accepts it.

```bash
pip install -e ".[semantic,server]"
python -m blendhouse.semantic serve              # http://127.0.0.1:8765
python -m blendhouse.semantic feedback-report    # answer rates, what went wrong
python -m blendhouse.semantic feedback-to-eval   # rated questions → evaluation set + suggested thresholds
python -m blendhouse.semantic feedback-suggest   # catalog suggestions; --accept ID / --dismiss ID
python -m blendhouse.semantic feedback-export    # what still fails, as a brief for a developer (Markdown)
```

```json
"semantic": {
  "feedback": {"enabled": true, "path": "feedback.duckdb", "memory": true,
               "max_cases": 3, "min_similarity": 0.6, "min_support": 2}
}
```

**First run, no catalog yet.** The web page starts with only `services`
in `blendhouse.json` — no `semantic` section and no catalog file needed.
The **SQL** tab queries every connected table right away; the **Ask**
tab says what's missing and points to *Config → Semantic catalog*
(with `--edit-config`), which drafts the catalog from your tables with
your LLM — Ask then works without a restart. The CLI says the same
(`ask` exits with code 2 and the way forward, not a traceback). In
Python, `SemanticSearch.from_config` raises `CatalogUnavailable` (its
`path` and `reason`).

**Turning Ask on.** While there's no catalog, every tab shows *Ask in
plain language is off — Enable it →*, and `serve` prints the same quick
link (`http://127.0.0.1:8765/#enable-ask`). It opens *Config → Enable Ask*:
a checklist (an LLM in `ai_providers` + `semantic.default_llm`; drafting
from the page, i.e. `--edit-config`) ending in **Draft the catalog now**.

**Nested values** (an ADX `dynamic` column, a JSON field of any API):
when every row has the same shape they're STRUCT / LIST columns
(`props.k`, `tags[1]`); when they don't (different keys, a number in one
row and text in another) they become JSON text, queryable as
`dyn->>'key'`. The page shows them as JSON.

**Running a query in the SQL tab** shows what it's doing as it goes: each
source it reads (with the page it's on and the rows kept so far), then
DuckDB's step, with the log live. **⏸ Pause** stops before the next API
call or page (one already in flight finishes first) and **▶ Continue**
picks up; **⏹ Stop and show** (running or paused) stops reading the
sources and runs the query on the rows read so far — the result says it's
partial and how much of each table it covers (a table not read yet gets its
first page), and a read cut short is never kept in the cache; **✕ Cancel**
stops it — DuckDB's own step included. **Debug log** shows the DEBUG lines
too (request bodies, bound parameters, every page); secrets stay masked;
opening or closing the log, and scrolling it up, stays as you left it while
the query runs. Each result column shows its DuckDB type under its name
(the full viewer too).

**Cache.** The SQL tab reuses what a source returned for 10 minutes: the
same call to the same table, with the same arguments and the same filters
sent to the source, isn't made again. DuckDB still runs the whole query on
it, so changing the SELECT, ORDER BY or GROUP BY, or a filter that stays
with DuckDB, answers at once. A filter that goes to the source reads again.
The result says **⚡ from the cache · read 3 min ago**. **↻ Run without
cache** (Ctrl+Shift+Enter, or *Run again without cache* on the result)
reads every source again and keeps the new reads. Set it in
`blendhouse.json`:

```json
"sql_cache": {"ttl": "30m", "max_rows": 2000000}
```

`false` turns it off. `ttl` takes seconds or `30s` / `10m` / `1h` / `1d`.
`max_rows` caps the rows kept in memory; the least recently used reads go
first. In Python it's off by default: `DuckAPI(cache=True)` (or
`{"ttl": …}`), and `with blendhouse.cache.refreshing():` reads again.
`GET /api/sql/cache` shows it, `DELETE /api/sql/cache` empties it.

**Query tabs.** The editor has tabs: **＋** opens a new one, a double-click
renames it, **×** closes it. Each tab keeps its own query, language (SQL or
KQL) and last result, so running one doesn't wipe another. A query keeps
running when you switch away: its tab shows a spinner, then a dot when a
new result is waiting. Tabs are kept in the browser. *Open in the SQL tab*
(from Ask, History or a saved table) opens a new tab unless the current
one is empty. The server still runs one query at a time, so two tabs
running together wait on each other.

**The SQL tab's table list.** On top, which connectors in `blendhouse.json`
started — and, for each one that didn't, the error (a missing
`authentication` block, `boto3` not installed, a secret it couldn't read…)
— with the config file it read. That's the usual reason for a short or
empty list: with `"on_error": "warn"` a connector that fails to start is
skipped (the box says how many started; *why* unfolds the errors). A
connector with a catalog (Glue, ADX, a database…) gets **Expand catalog**
on its heading: it lists the tables *behind* that catalog, under it, each
with a **Preview** (`SELECT * FROM s3_data.security.proxy_logs LIMIT
100`) and **＋ Table** to keep it as a saved table (below). One saved this
way is marked **✓ its name** with an edit button; **Register all N** saves
every one not saved yet in one go (each named after its address,
`s3_data.security.proxy_logs`; rename later with ✎ Edit). It runs in the
background with a progress bar over the list (*Cancel* saves nothing of that
run), then says how many were saved and, for any skipped, why.

Each connector is one tree of **databases**: everything with no database of
its own — its tools (table functions, catalogs, raw queries, listed first)
and tables like `nvd.cves`, `adx.ProxyLogs`, `sn.incident` — is in
**default**, so every connector has one; the catalog's summary (how many
are behind it, *Register all*) sits right under the connector's name —
each closed until you open it (*Open all* / *Close all*), holding the saved
tables named `connector.database.table` together with (catalog expanded)
the ones behind the catalog not saved yet, with their own **Register N**.
Saving never moves a table out of its database. A long list shows 200 at a
time (*show more*); the filter searches names and databases and opens the
databases with a match — a catalog with thousands of tables stays easy to
browse. The catalog is read once: expanding it again shows what was read
(the time is shown), and ↻ reads it again and marks what's **new** (and
says how many are gone).

**Moving tables between databases**: *Select* (above the list) puts a box on
every saved table and every table behind a catalog; tick them — or a
database's box for all of it — and **Move to database**: saved ones are
renamed there (`s3_data.reports.orders`), the others saved there, in one
write. A name that is another table behind the catalog is refused (it would
hide it). In
Python: `duck.nested_tables(service="lake")` (or every connector's with
`duck.nested_tables()`). Saved tables are marked *saved* in the list,
with a **✎ Edit** button on each. Every table has an **ⓘ** on the right:
what it is, the arguments it takes (required and optional), and the ways
to query it — for a table function like `s3_data_table`: by address
(`s3_data.<database>.<table_name>`), `WHERE arg.database = '…' AND
arg.table_name = '…'`, or `s3_data_table(database='…', table_name='…')`;
for SharePoint's `list_items`, whose arguments are all optional: `WHERE
arg.site_name = '…' AND arg.list_name = '…'` (or `site_id` / `list_id`
instead) — each with **Use** to put it in the editor.

**The list** groups tables by connector; click a connector's name to
fold its tables away (*Expand all* / *Collapse all* above; remembered in
the browser, and a filter shows what matches either way).

**Autocomplete** (SQL mode): after `FROM` / `JOIN` it offers connectors,
then their databases, then their tables (`s3_data.` → `s3_data.finance.` →
`s3_data.finance.orders`, or the `s3_data.<database>.<table_name>` pattern
with its first part selected); `arg.` offers the arguments of the query's
tables (required ones marked); inside `sn_table(` the parameters; `alias.`
that table's columns; elsewhere columns, keywords and functions. Columns
come from results you've already seen (kept in the browser) and from the
filters a table takes. Ctrl+Space opens it anywhere; ↑↓, Tab/Enter, Esc.

**Looking at a result.** Under the query, the first 1,000 rows (the header
stays put while you scroll). **⤢ Expand** opens the whole result full
screen: search every column, click a column to sort (again for
descending, a third time to undo), pages of 100–1,000 rows, hide columns,
wrap long values, click a value to read it in full (JSON laid out), copy
the page for a spreadsheet, or **Download CSV** — every row, searched,
sorted and with the columns shown. It works on all of the result, not just
the first 1,000 rows: the server keeps the last few results whole, so
nothing is read from the sources again. Ask's answers have the same
**⤢ Expand**.

**Saving a query as a table.** Some tables are only known when you query
— `SELECT * FROM sn_table WHERE table_name = 'incident'`. **Save as
table** (next to Run) gives the query a name, kept in `blendhouse.json`
under `views`, so it's a table like any other: in the SQL tab, after a
restart, and in the semantic catalog (Config → Semantic catalog lists it
as a table to *Add*). What gets saved depends on the query:

- just a table function with its arguments — `SELECT * FROM
  sn_table(table_name='incident')`, or the same with the arguments in the
  WHERE — becomes a **table over that function**: filters and LIMIT on
  `sn.incident` still go to ServiceNow, exactly as on `sn_table`;
- anything else (columns picked, other filters, joins) is a **saved
  query**: it runs each time the table is read — read-only, with no file or
  network access — and filters on it are applied after it runs.

**Where it's saved.** The dialog asks for a **connector**, a **database**
(optional) and a **table name**, and shows the full name they make:

- a table over a table function starts at its address —
  `s3_data.security.proxy_logs`, `sn.incident`;
- a saved query starts where it reads from: `SELECT … FROM
  s3_data.finance.orders …` → `s3_data.finance.orders_view`;
- the database can be one that exists (suggested as you type) or a new one
  — then it's only a name that groups your saved tables under that
  connector (`s3_data.my_reports.orders_view`); nothing is created in the
  source;
- no connector → a plain name (`open_p1`), listed under *saved tables*.

The full name can also be typed directly. It can't be the address of a
table another saved table already is, and the dialog warns when a saved
query would take the name of a table behind the catalog (it would hide it).

It needs `serve --edit-config` (it writes the file, keeping a `.bak`).
Each saved table has a **✎** in the list: it opens the statement behind it
(`SELECT * FROM sn.incident`, `SELECT * FROM sn_table WHERE
arg.table_name = 'incident'` when it has no address, or the saved query) to
change it, rename the table, open the statement in the editor, or remove
it — saved at once; renaming or removing one that another saved table reads
says which. Config → **Saved tables** lists them too. In the file, or from
Python:

```json
"views": {
  "sn.incident": {"table": "sn_table", "args": {"table_name": "incident"}, "description": "Incidents"},
  "open_p1": {"sql": "SELECT number, short_description FROM sn.incident WHERE priority = '1'"}
}
```

```python
duck.register_view("sn.incident", {"table": "sn_table", "args": {"table_name": "incident"}})
duck.register_view("open_p1", duck.view_from_sql("SELECT number FROM sn.incident WHERE priority = '1'"))
```

`auto_register()` registers the file's `views` after the services (in
whatever order they resolve); with `"on_error": "warn"`, one whose table
didn't start is skipped with the reason (`duck.failed_views`).

**The web page** (`serve()`) has four tabs:

- **Ask.** The follow-up questions show up as buttons, or you can answer
  in your own words. You get the answer, the SQL and "how it was decided"
  (every decision, its probability, and who made it). Under each answer:
  *"Did this answer your question?"* 👍 Yes / 🤏 Partly / 👎 No — **one tap
  saves it**, no send button, and tapping another changes it. After Partly
  or No, optional chips say what went wrong (wrong tables, wrong kind of
  answer, wrong filter, misread value, missing data, too many questions),
  a box takes your words, and *What would have been right?* takes the
  tables, the kind of answer, what it asks about, or *"word X means field
  = value"*. Everything saves as you go (one feedback per answer, updated
  in place). **Take over from here counts as a yes**: an answer nobody
  rated yet is recorded as answered when you take its rows over; a rating
  you already gave stays.
- **Three ways to read a question: 🦆 Paddle, 🤿 Dive or 🪽 Fly — or 🧭 Auto
  to pick one per question.** A switch next to the question picks the reader. Paddle skims the words on the surface: the
  `rules` reader. Dive goes under for what you meant: the `llm` reader. The
  API, CLI and config call them `rules` and `llm`. The **?** next to the
  switch explains both: how each reads, what it's good at, its limits, and
  its speed and cost. The choice is remembered in your browser;
  `semantic.reader` sets the default, `ask --reader llm` / `search(q,
  reader="llm")` in code.
  - **Paddle — `rules`** (as before). The wording decides the kind of answer and what
    it's about. The decision engine (Jev) settles what the wording leaves
    open, and a doubt is asked back.
  - **Dive — `llm`.** An LLM reads the question first, in the same call that
    translates it. It returns the kind of answer, what it's about (an
    entity, a field, a table or a value) and the grouping, using only
    names that exist in the catalog; anything else is dropped. Then Jev
    decides:
    - where the LLM and the rules agree, nothing changes;
    - where they disagree, both readings go to Jev, which also sees the
      LLM's reading on every question it's asked;
    - a doubt is still asked back, never guessed.

    The reading shows as a chip (*Dive found: a count of values · about field
    owners.department*) and as the first line of *How it was decided*.
    Needs an LLM (`extractor.llm` or `default_llm`). Without one the switch
    is disabled and says why. If the LLM call fails, the search falls back
    to the rules.
  - **Fly — `llm_decides`.** The LLM reads the question as in Dive *and*
    makes every decision Jev would: what it's about, which tables, fields
    and joins, the kind of answer. No Jev at all. It uses the same decision
    contract (`LLMDecisionBackend`, one LLM call per batch of decisions), so
    the guarantees stay: a doubt is asked back, and SQL is written only by
    the compiler from a checked plan. It's the slowest and costs the most;
    thresholds calibrated for Jev may fit it less well.
  - **Auto — `auto`.** Picks Paddle, Dive or Fly for each question from how
    similar questions went before:
    - **Past runs** (`FeedbackStore.runs()`): one per conversation, in the
      mode that started it, with the last round's outcome. A run counts as
      a success unless it was rated *not answered* (0) or *partly* (½), or
      its plan was invalid: **no negative feedback counts as positive**.
    - **Similar runs**: the question's template against each run's
      (question or English reading, whichever is closer), at least
      `router.min_similarity` (0.5); the `router.max_runs` (30) closest.
    - **Evidence per mode**: similarity-weighted runs and successes, a
      smoothed success rate ((ok + 1) / (runs + 2) — a mode with no similar
      runs has no evidence, not a bad record), median time, calls, how often
      it asked back, a few of the similar questions.
    - **Jev decides**: one choice question with that evidence as facts
      (the offline engine takes the best rate). **A tie goes to the
      cheaper mode**: modes within `router.tie_margin` (0.05) of the top
      are tied, and Paddle beats Dive beats Fly.
      Below `thresholds.router` (0.5), or if routing fails, the
      `router.fallback` mode (Paddle) reads it — a doubt here is never
      asked back.
    - The pick shows as a chip (*Auto picked Dive · llm: 2/2 similar ok*)
      and as the first line of *How it was decided*; a conversation keeps
      that mode for every round. The history marks it 🧭→, and the
      dashboard's *Auto's picks* shows how each pick went.
    - Limits: it needs rated history to learn anything; it costs one more
      decision-engine call per question (and per preview); it only learns
      about modes that have been used on similar questions. Evaluations
      turn the history off, so they never read the answers they measure.
  - **Every search records how it ran:** its mode, the engine that decided,
    its time, decision-engine calls, LLM calls and tokens, and the cost
    where the provider reports it (the Decisions API does, per call).
    - Previews while typing are metered too and kept apart per mode, so the
      cost of typing shows and nothing is counted twice. A reading reused
      from the preview shows as *reading from the preview* on the answer.
    - **Dashboard → Modes compared:** searches, answer rate, how often it
      asked back, median time, calls, tokens and cost per mode, plus the
      cost of typing.
    - **History:** a Mode column (hover for the engine), time and calls,
      and a filter by mode.
    - **Suggestions → Evaluate:** *also compare the modes* replays your
      rated questions through each mode and shows accuracy, asked-back
      rate, time and calls side by side
      (`evaluation.compare_readers(search, cases)` in Python).
    - The developer brief says which mode each failing question ran in,
      and its reproduce command includes `--reader`.
  - **Ask waits for the reading.** While the question is being read
    (either way), the Ask button is disabled and reads *Paddling…* or
    *Diving…*, while the duck says what it's up to ("rubber-duck debugging
    your question…"). Pressing
    Enter then asks as soon as the reading is done. With the LLM, the
    reading is cached for 5 minutes, so the preview and the search that
    follows make **one** LLM call.
- **Choosing systems while typing.** When you pause, the page asks for
  a *preview*: one decision-engine batch for entity, kind of answer and
  the relevance of candidate tables. It uses rule-based extraction (no
  LLM), runs nothing and records nothing. Chips then appear next to the
  input: **Systems** (the systems the question points at) and **About**
  (the entity).
  - Clicking *Systems* lists every table you may use, grouped by system
    (the `auto_register` service: SharePoint, the database...). The
    suggested ones are ticked, with their relevance, and each system has
    an **only this** button. Your choice goes with the question: only
    those tables are used, joins included.
  - **Joins.** When the answer needs another table to find what the
    question asks for ("which machines…" on firewall logs needs the asset
    inventory for hostnames), that table is ticked too, tagged *joined*,
    and the panel lists the join (`firewall_logs.src_ip =
    asset_inventory.ip_address`, to find the host). Untick a join and the
    answer routes around it (`join:<a>=<b>` pinned to no), e.g. through
    `dst_ip` instead.
  - Clicking *About* lets you pick the entity, which is then never asked.
  - *Let it choose* goes back to the automatic choice.
  - A choice belongs to the question it was made for: small edits keep
    it, a different question starts from its own suggestions. Asking
    before the pause, or clicking a suggested question, updates the chips
    too.

  In Python: `search.preview("...")` (with `joins`) and `search.search("...",
  only_sources=["sharepoint_list_items"])`, or
  `search.conversation(..., only_sources=..., pinned={"entity": "user"})`.
  The restriction narrows `allowed_sources`, never widens it. It's
  recorded as a `scope` decision (by the user). When the chosen tables
  can't answer, the question back only offers what they can: "which
  machines…" limited to the firewall offers its IPs, since the hostnames
  live in the inventory.
- **Icons.** Every table shows the kind of source it comes from:
  SharePoint, SQL database, ServiceNow, InsightVM, Axonius, NVD, REST Countries, S3/Glue,
  Azure Blob, Azure Data Explorer, local files, Python module, DuckDB, or
  another API. These are generic shapes, not brand logos, drawn from the
  connector behind each table (`SemanticSearch.source_icon`).
- **History.** Every question, with its result and its rating — and you
  can rate it right there: 👍 / 🤏 / 👎 on the row save with one tap (or
  change the rating it had). Click a question to open it: **the SQL it
  ran** (for "everything about X", one query per table it looked in), with
  *Open in the SQL tab*, and the rest of the feedback — what went wrong,
  your words, what would have been right — filled with what was saved and
  saving as you change it. After 🤏 or 👎 the row opens by itself.
- **Dashboard.** Answer rate overall, by kind of answer and by table; what
  went wrong; how often it asked back; searches per day.
- **Suggestions.** The catalog changes proposed from the feedback, to
  accept or dismiss, plus *Evaluate and calibrate*.

- **Ask on or off.** `"semantic": {"enabled": false}` in `blendhouse.json` (Config →
  *How questions are read* → *Ask in the web app*, saved without a restart) or
  `serve --no-ask` starts the web app without Ask: no catalog read, no AI provider
  built; the Ask, History, Dashboard and Suggestions tabs go and the page opens on
  SQL. `serve --ask` / `--no-ask` wins over the file.
- **SQL**, right next to Ask and always there (on by default; `serve
  --no-sql` turns the console off and the tab says so). `duck.sql` on the registered tables, with
  push-down and all. The tables are listed by system with their icons;
  clicking one writes a query. *Open in the SQL tab* on an answer brings
  its SQL over. Each run shows the rows and **what went to each source**:
  which WHERE / LIMIT reached the API.
  - **Run in Python.** The query as code for your own computer, in three steps:
    the `pip install` line with the extras its connectors need (and the
    database driver), a `blendhouse.json` with **only** the connectors and saved
    tables it reads — secrets written in the server's file show as `***` and
    never leave it; vault secrets (`aws` / `azure`) are read with your own login
    —, and a script (`run_query.py`) or a Jupyter notebook (`query.ipynb`, which
    first prints what each source will be sent: `duck.explain(QUERY).report()`).
    Copy or download each. KQL comes out as `run_kql(duck, QUERY)`.
  - **Read queries only:** `SELECT`, `WITH`, `FROM`, `SHOW`, `DESCRIBE`,
    `SUMMARIZE`, `EXPLAIN`, `VALUES`, one at a time.
  - **Isolated connection.** They run on their own DuckDB connection,
    sharing your registered tables, with `enable_external_access = false`
    and `lock_configuration = true`: no files (`read_csv('/etc/passwd')`,
    `FROM 'x.csv'`), no `COPY` / `ATTACH` / `INSTALL`, no stored secrets,
    and the SQL can't turn that back on. Your own `DuckAPI` and the
    semantic search are untouched.
  - **Limits:** the first 1000 rows are shown, and a query is interrupted
    after 2 minutes.
- **Take over from here.** On an answer, *Take over from here* opens a
  dialog showing the rows and columns you'd get, with a table name
  suggested from the question. You can change the name; it's checked as
  you type. When the answer stopped at its row cap, it offers to fetch
  every matching row. Then it registers the table and opens the SQL tab
  on it. From there it's SQL: filter,
  aggregate, join it with the source tables.
  - **The whole subset.** When the answer stopped at its row cap
    (`default_limit`, 1000), its plan runs again without it, so the table
    holds every matching row. `full=False` keeps just the rows shown.
  - **A snapshot in memory.** Querying it never calls the sources again.
    Take over again (same name) for fresh rows. It lasts until the server
    restarts or the config is saved; nothing is written to disk.
  - **In Python:** `taken = search.take_over(result, "machines_seen")` (or
    `conversation.take_over(...)`), then
    `duck.sql("SELECT ... FROM machines_seen")`. `list_tables()` shows these
    tables as *Taken over*, with the question they came from.
- **Config → Semantic catalog.** Generate the catalog from the page — what
  `generate-catalog` does. The card shows the catalog file, the LLM that
  drafts it, and every table: when it was drafted and by which LLM (or
  *written by hand*), whether it has your notes, and the registered tables
  **not in the catalog yet**.
  - **Update catalog** drafts the new tables and those older than
    `max_age`; **Redraft all generated** redrafts every generated table (it
    tells you how many LLM calls first); **Redraft** / **Add** on a row does
    just that table.
  - It runs in the background: a progress bar (*Drafting 3 of 12…*), the
    generation's log as it happens, then what was drafted, kept or left for
    the next run (`max_tables`) and the warnings. The app reloads with the
    new catalog when it's done — questions use it right away. One run at a
    time.
  - Hand-written tables and your `notes` are kept, as in the CLI. Like
    saving the config, it rewrites a file and spends LLM calls, so it needs
    `serve --edit-config`; without it the card shows the catalog and says
    why the buttons are off.
- **Config.** One page per kind of setting, picked from a menu on the
  left (`#config/<page>` links straight to one):
  - **Overview** — counts of connectors (connected / didn't start), AI
    providers, catalog tables and the decision engine, plus what needs
    attention (each connector that didn't start, with its error and a
    link that opens its card). The *Enable Ask* steps show here while
    there's no catalog.
  - **Saved tables** — the queries kept as tables (`views`), one card
    each: what it's over (or its query), description, remove; whether it
    registered, and why not.
  - **Connectors** — one card per service that opens and closes (*Expand
    all* / *Collapse all*). Closed, it shows the name, the kind of
    connector, how many tables, and whether it connected; open: *Name &
    type* (with the tables it gives), *Connection*, *Sign-in* (where the
    credentials come from and, when they're written here, the connector's
    own credential fields), *Advanced* (options with a default: page
    size, TLS, timeouts…) and *Remove*. **＋ Add a connector** shows every
    kind as a tile to pick from.
  - **AI providers** — the *Default LLM*, then a card per provider
    showing only the settings its provider takes, and what uses it
    (default LLM, decision engine, value extraction, catalog drafting).
  - **Ask** — *Semantic catalog*, *Catalog connections*, *How questions
    are read*, *Answers & data*, *Catalog drafting*, *Confidence
    thresholds*, *Feedback & learning*.
  - **Advanced** — the whole **blendhouse.json** (every page edits the same
    config; what you type there shows on the others) and **Every
    option**, searchable, with defaults and descriptions.
  
  Settings have readable names ("Rows per page", "Where the credentials
  come from"); the key as written in `blendhouse.json` sits small next to
  each one. Each gets the right input: a list of choices (also readable:
  "AWS Secrets Manager (aws)"), a pick of your AI providers by name, a
  number, yes/no, comma-separated names, or a small JSON box. An empty
  field is left out of the file, so the default applies; keys the form
  doesn't know are kept. *Validate* / *Save and reload* / *Discard* follow
  you between pages, with a mark while something is unsaved.
  - **Masked secrets.** Passwords, secrets, tokens, API keys, private keys
    and connection strings show as `"***"`; `"$secret.<key>"` references
    and `*_id` / `*_env` names aren't secrets. Leave `"***"` to keep the
    saved value.
  - **Validate** checks connectors, `authentication` and the `semantic`
    section without saving.
  - **Save and reload** needs `serve --edit-config`. It validates first,
    keeps `blendhouse.json.bak`, writes atomically and reconnects every
    service. A new feedback file path needs a restart.

It has no user accounts, and it answers from your data with your
credentials, so it listens on this machine only. To open it to others,
set `BLENDHOUSE_SERVER_TOKEN`: every API call then needs that token, and the
page asks for it once.

**What gets recorded** (`FeedbackStore`, a DuckDB file) for each search,
including every round of a conversation:

- the question as asked, its English reading, and its *template*, with the
  values replaced by their kinds ("what can I find for this ip
  <ip_address>");
- the answer shape, entity, activity and tables;
- every decision, and the pins the user set;
- the SQL and the row count, **never the rows**;
- the catalog and engine versions.

In Python, `SemanticSearch(..., feedback=FeedbackStore(path))` records
automatically (`result.search_id`), and
`search.feedback(result, "not_answered", ["wrong_tables"], "why",
expected={"sources": ["owners"]})` stores what the user said.

**What's built from it:**

- **An evaluation set.** Answered questions label themselves: tables,
  entity, activity, kind of answer. A "no" with a correction carries the
  correction. `feedback_to_eval()` writes it in the `evaluation.json`
  format, scores the current catalog and engine on it (planning only),
  and runs the same threshold calibration as `calibrate`, now including
  `answer_shape`, on real questions.
- **Case memory** (`feedback.memory`). Questions whose template resembles
  one users confirmed or corrected before (`min_similarity`, at most
  `max_cases`) get those cases as evidence, never as a rule:
  - the decision engine sees them (`similar_confirmed_questions`, and per
    table `used_in_similar_confirmed_questions`), and still decides;
  - tables those cases used become candidates even when retrieval missed
    them, and are still judged;
  - offline, the lexical engine takes a very similar case's answer only
    where it had no evidence of its own.

  `result.intent.similar_cases` shows which cases were used. A later
  "no" on the same template retires an old "yes".
- **Catalog suggestions** (`CatalogSuggester`), each with the questions
  behind it:

  | Suggestion | From |
  |---|---|
  | synonym for a value | a correction "*word* means *field = value*" |
  | example question for a table | a correction naming the right tables |
  | wording for a kind of answer | a correction naming the right kind: the question's opening words ("give me a rundown") |
  | keyword for an entity/activity, note on a table | a word the catalog doesn't know, in at least `min_support` failed questions, whose corrections point there |
  | word the catalog doesn't know | the same, with no correction saying where it belongs (shown, nothing to apply) |

  Accepting a suggestion writes it to the catalog file, keeping a `.bak`
  copy. The file is rewritten, so `#` comments are lost; `notes` are
  kept. Accepted wording goes to `feedback.learned_answer_shapes`
  (`answer_shapes.learned.yaml`), which is loaded on top of
  `answer_shapes`. The web app reloads right away.

**What suggestions can't fix: the developer brief.** Suggestions fix
what the catalog can fix. A question that keeps failing after that is
usually a missing capability or a bug. `feedback_export()` (web app →
Suggestions → *Download the brief*) writes those questions as a Markdown
document, `feedback_export.md`, to hand to whoever changes the code.

- **What counts.** Only question patterns whose *latest* rating is still
  "not answered" or "partly". Questions are grouped by template, so
  "10.0.0.1" and "10.0.0.2" asked the same way are one gap. The most
  frequent come first.
- **For each gap:**
  - how often, and by how many people;
  - what the system did: kind of answer, tables, rows, and what it said
    or asked back;
  - every decision, with its probability and who made it;
  - the SQL;
  - what users said, and what they said would have been right;
  - an open suggestion that might already fix it;
  - a command that reproduces it with full logging.
- **The workflow it suggests:** reproduce the gap, decide whether it's the
  catalog or the code, fix it, then run `feedback-to-eval`. That run
  replays every rated question, so what users confirmed stays right.
- **Options:**
  - `since` (`"2026-09-01"` or `"7d"`) and `limit` narrow what's included;
  - `include_partial=False` leaves out "partly" ratings;
  - `redact=True` shows templates instead of questions and leaves out the
    SQL.
- **Before sharing.** Users' free-text reasons are kept as written, so
  read the brief before sharing it outside the team.

Measuring never learns from itself. `evaluate` and `calibrate` switch off
recording and case memory while they run, since the memory would hand
the engine the very answers they grade.

### AI providers: LLMs and the decision engine

Every AI model is declared once, by a name you choose, in the top-level
`ai_providers` section of `blendhouse.json`, next to `services`. Each entry
is complete: provider, model, credentials. `semantic` only refers to
entries by name. Where a name is used decides the entry's role, so one
entry can serve several stages:

```json
{
  "services": { ... },

  "ai_providers": {
    "jev":           {"provider": "openrouter", "api": "decisions", "model": "typesafe/jev-1.13"},
    "claude_strong": {"provider": "anthropic", "model": "claude-opus-5"},
    "claude_fast":   {"provider": "anthropic", "model": "claude-haiku-4-5"},
    "azure_gpt":     {"provider": "azure_openai", "endpoint": "https://my-resource.openai.azure.com",
                      "deployment": "gpt-mini",
                      "authentication": {"type": "azure", "vault_url": "https://kv.vault.azure.net/",
                                         "secret_id": "azure-openai", "api_key": "$secret.key"}}
  },

  "semantic": {
    "decision_engine":    {"ai_provider": "jev"},
    "default_llm":        "claude_strong",
    "extractor":          {"type": "llm", "llm": "azure_gpt"},
    "catalog_generation": {"llm": "claude_fast", "link_llm": "claude_strong"}
  }
}
```

| In `semantic` | Role | Calls | If omitted |
|---|---|---|---|
| `decision_engine.ai_provider` | the judgments (entity, activity, source/field/join relevance) | a few per question | offline lexical baseline |
| `default_llm` | the LLM every stage below uses unless it names its own | | no LLM |
| `extractor.llm` | pulls values out of each question (`extractor.type: "llm"`) | 1 per question | `default_llm` |
| `catalog_generation.llm` | drafts each table | 1 per table | `default_llm` |
| `catalog_generation.link_llm` | entities, activities and joins across all tables | 1 per run | `catalog_generation.llm`, then `default_llm` |

**`provider` and `api`.** An entry's `api` is either `chat` (text
generation) or `decisions` (a typed Decisions API: `noul` / `choice`
questions, probabilities back).

| `provider` | `api` | Settings | Key (if none is found, the Azure providers use Entra ID via `DefaultAzureCredential`) |
|---|---|---|---|
| `anthropic` (default) | `chat` | `model`, `base_url` (a gateway), `headers` | `ANTHROPIC_API_KEY` |
| `foundry`: Claude on Microsoft Foundry | `chat` | `model` (the deployment name), `resource` **or** `endpoint`, `tenant_id` | `ANTHROPIC_FOUNDRY_API_KEY`; endpoint from `ANTHROPIC_FOUNDRY_RESOURCE` / `ANTHROPIC_FOUNDRY_BASE_URL` |
| `azure_openai` | `chat` | `deployment`, `endpoint`, `api_version`, `tenant_id`, `headers` | `AZURE_OPENAI_API_KEY`; `AZURE_OPENAI_ENDPOINT`, `OPENAI_API_VERSION` |
| `openrouter` | `chat` (default) or `decisions` | `model` (required: the `vendor/model` id), `headers`, `require_parameters` | `OPENROUTER_API_KEY` |
| `jev`: TypeSafe's own API | `decisions` | `model`, `base_url`, `timeout` | `JEV_API_KEY` |

- **Any `decisions` entry** can point at another host serving the same
  API with `decisions_url`.
- **A `decisions` entry can only be a decision engine.** A `chat` entry can
  be an LLM or a decision engine. As a decision engine it's asked for
  probabilities through structured output; its system prompt is
  `decision_engine.system_prompt` (or `_file`).
- **Every connection setting** can be written in the entry, stored in its
  `authentication` secret (same `local`/`aws`/`azure` blocks as the
  connectors), or left to the provider's standard environment variables.
  Header values written as `"$secret.<key>"` are also read from the secret.

**Jev, from TypeSafe or from OpenRouter.** Both serve the same Decisions
API, so moving between them only changes the entry:

```json
"ai_providers": {
  "jev_typesafe":   {"provider": "jev", "model": "typesafe-ai/jev"},
  "jev_openrouter": {"provider": "openrouter", "api": "decisions", "model": "typesafe/jev-1.13"}
},
"semantic": {"decision_engine": {"ai_provider": "jev_openrouter"}}
```

On OpenRouter it goes to `https://openrouter.ai/api/alpha/decisions` with
your `OPENROUTER_API_KEY`. Pin `typesafe/jev-1.13` so the thresholds you
tuned stay valid, or use `~typesafe/jev-latest` to follow new releases.
`jev-check` makes one real call through whichever entry is configured.

**How the decision engine is asked.** Each question takes **two
requests**:

- **One while interpreting it:** entity, activity, the type of a value
  nothing else could type, and the relevance of every candidate source,
  all independent, so they go together.
- **One after planning:** every field and JOIN the plan relies on.

If the question used words the catalog doesn't, a small third request
looks at the sources that declare the chosen entity/activity but weren't
among the candidates. Other details:

- **Criteria.** Yes/no questions carry explicit criteria. Source relevance,
  for example, counts "needed to connect the answer to what the question
  asks for" as relevant, so a lookup table like `owners` isn't judged
  irrelevant.
- **Notes.** Your `notes` (source and field) are part of what the engine
  reads, and also feed the lexical search that proposes the candidates.
- **Size and cost.** A request over the API's 32 KiB is split
  automatically. Repeated questions in a session come from a cache, and
  the cost the API reports is logged per call, with a session total.

**What kind of answer (which SQL).** Every question gets an
`answer_shape` decision, and the shape decides the SQL:

| Shape | Example | SQL |
|---|---|---|
| `list` | "Which hosts have critical alerts?" | `SELECT DISTINCT ip` (records: `SELECT *`) |
| `count` | "How many hosts have brute force alerts?" | `COUNT(*)` over that list |
| `values` | "Show me the different severities", "quais os tipos de regra" | `SELECT DISTINCT severity` |
| `count_values` | "How many different severities are there?" | `COUNT(*)` over `SELECT DISTINCT severity` |
| `count_by` | "How many alerts per rule?", "quantos alertas por cada regra" | `SELECT rule, COUNT(*) … GROUP BY rule` (hosts per rule: distinct hosts per rule) |
| `lookup` | "What can I find for 10.0.0.196?", "tudo sobre 10.0.0.196" | one `SELECT *` per table that has a field of the value's type |
| `locate` | "Which tables contain 10.0.0.196?", "em quais tabelas existe o ip …" | one `COUNT(*)` per table; no value → from the catalog alone |
| `catalog` | "What kind of information do you have?", "quais entidades existem no catálogo?", "what columns does alerts have?" | no SQL: answered from the catalog (see below) |

The decision works like a small tree:

1. **Clear wording is settled without a model.** "how many" / "quantos"
   is a count, "different" / "distinct" / "types of" / "diferentes" asks
   for values, and "per" / "for each" / "por cada" asks for a count per
   group. Combinations like "how many different" and "how many … per"
   are recognized too. No wording at all means a list.
2. **Ambiguous wording goes to the decision engine.** "How many alerts
   *by* severity?" could be one number or a breakdown, and "alerts for
   each rule" could be a list or a count per rule. Only the shapes the
   wording allows are offered, as a choice question in the same Jev
   request as entity and activity, so it costs no extra round trip.
3. **A doubt is asked back.** Below `thresholds.answer_shape` (0.60), the
   result is a `needs_clarification` with *"What kind of answer do you
   want?"* and one option per shape.

The shapes about a field (`values`, `count_values`, `count_by`) also need
to know which field:

1. **The field the question names** is used directly ("severities" →
   `severity`; for a count per group, the word after "per" / "by" wins).
2. **Otherwise the engine picks** among the primary source's fields
   ("the different detections" → `rule`).
3. **A doubt is asked back:** *"The different values of what?"* or *"A
   count for each what?"*. Its "none of these" answers as a plain list.

"The different users" names an entity, whose list is already distinct,
so it's answered as the list of users. Pin `answer_shape` (one of the
five) and `values_field` (`source.field`) to force either decision.
Words like "per", "different" or "types" are never taken as values to
filter on.

**Questions about the data itself (`catalog`).** "What kind of
information do you have access to?" is about the catalog, not about
records. It's answered from the catalog: no data is read, and nothing
else is decided or asked back (no entity, activity or table questions).
What it answers depends on the question's topic (`intent.catalog_topic`):

| Topic | Example | Answer |
|---|---|---|
| systems | "Which systems are connected?", "quais sistemas estão conectados?" | each connected system (the `auto_register` service): what it is, how many tables it registered, how many the catalog describes, examples |
| tables | "What kind of information do you have?", "show me your catalog" | each table, what it holds, an example question |
| entities | "Quais entidades existem no seu catálogo?" | each entity: description, keywords, the tables and fields that hold it |
| activities | "Which activities are there?" | each activity: description, keywords, what it's about, its tables |
| fields | "What columns does alerts have?", "quais campos tem a tabela owners?" | the named table's fields (all tables if none is named): type, meaning, description, known values |
| relationships | "How are the tables related?", "como as tabelas se relacionam?" | the joins: from, to, type, confidence |

Only the tables you're allowed to see (`allowed_sources`) show up.

**About me, or about your data?** Some questions could be either: "which
systems are connected?" could be about my setup, or about hosts connected
to each other in your data. Wording like that (systems, sources,
connectors or integrations near connected, configured or available, in
English or Portuguese; `answer_shapes.catalog.maybe_wording`) puts both
readings to the decision engine. If it isn't sure, the question comes
back as *"… could be about me — my setup — or about your data"* with both
options. A value in the question ("…connected to 10.0.0.5") makes it about
the data. Add
your own wording under `answer_shapes.catalog`; the topic is read from
the words entity/activity/field/column/relationship (and their
Portuguese forms).

**Small talk and questions that aren't about the data get a direct
reply.** No plan, no follow-up question:

- **Small talk** ("hi", "thanks a lot", "olá, tudo bem?", "tchau") is
  recognized by its wording (`answer_shapes.small_talk`), only when
  nothing else is asked: "hi, which hosts have critical alerts?" is a
  real question. It never calls the decision engine. A greeting is
  answered with example questions; thanks and goodbye get just a reply.
- **Out of scope** ("How is the weather in Lisbon?"): the decision engine
  gets one more yes/no in the same batch, "Is the question about the data
  these tables hold?". Below `thresholds.out_of_scope` (0.20) the answer
  is a reply saying what can be asked (the entities and activities of the
  tables you may use) plus example questions (each table's catalog
  `examples`, one per table first). Anything in between takes the normal
  path: in doubt, it tries the data. The offline lexical engine uses a
  rule instead: no catalog word, value, time range or retrieval hit means
  out of scope.
- **"It is about the data — try anyway"**: pin `in_scope: True`
  (`search(q, pinned={"in_scope": True})`, or the button in the web app)
  and neither check runs.

`SearchResult.reply` and `.suggestions` hold the reply, and `status` is
`"ok"`. The wording is in `clarification_texts` (`reply.greeting`,
`reply.thanks`, `reply.goodbye`, `reply.out_of_scope`, `reply.topics`
with `{topics}`, `reply.examples`, `reply.ask_anyway`).

**Dates and time windows.** A table's time field (its catalog
`time_field`, or the field typed `event_time`) takes the question's time
window as a filter: `>= start AND < end`, newest first. Questions in both
languages are understood by the rules (Paddle) as well as the LLM:

| Question | Window |
|---|---|
| "between today and tomorrow", "entre hoje e amanhã" | today 00:00 → the day after tomorrow 00:00 (the last day counts whole) |
| "from 2026-09-20 to 2026-09-22", "de 20/09/2026 até 22/09/2026" | Sept 20 00:00 → Sept 23 00:00 |
| "from 2026-09-20 10:00 to 2026-09-20 18:00" | exactly those times |
| "yesterday", "ontem", "anteontem" | that whole day |
| "today", "this week", "este mês" | from its start, no end (so far) |
| "last week" (rolling 7 days), "semana passada", "mês passado" (calendar) | as said |
| "in september", "em setembro de 2025" | that month (no year: this year, or last year if it's still to come) |
| "since monday", "desde segunda", "after yesterday" | from then on |
| "before 2026-09-21", "antes de ontem", "até ontem" | until then (*until/até* includes that day) |
| "in the last 24 hours", "nas últimas 24 horas", "últimos 7 dias" | ending now |

- Slash dates are day-first (20/09/2026). Month-first applies only when
  day-first can't be a date (09/25/2026).
- Weeks start on Monday.
- Times are in the search's clock, UTC by default, so "today" is the UTC day.
- A table without a time field isn't used for a question with a time
  window.
- "Show me the logins …" lists the login *records*: when the head noun
  names an activity (logins, connections, conexões) and no entity, the
  engine is told that the records of that activity are what's wanted.

**Naming a table shows it.** "show me table owners", "the alerts
table", "mostre a tabela owners", "preview owners" or "abra a tabela de
owners" answers with **that table's rows, every column**, without asking
anything. The table can be named by its catalog name, by the table it's
bound to, or with spaces for `_` ("the proxy logs table"), when *table /
tabela / dataset* is next to it or the question starts with *preview /
browse / open / abra*. Anything else the question says that fits the
table still applies: its known values ("table alerts with critical
severity"), a value of a type it has ("show table alerts for 10.0.0.3"),
the time range, and a row count ("first 20 rows of…", "últimas 5
linhas…"; otherwise `default_limit`). "Show me the owners" (no *table*)
is still the list of owners. Pin `answer_shape` to read it the usual way.

**A question that names a field asks for its values.** "What are the
severities of the events?" / "Quais são as severidades…?" / "List the
severities" has none of the *different/distinct* wording, but what it asks
for, the phrase after *what are the / list the / quais são as*, is a
field's name (`severity`). So the answer is that field's distinct values,
not every row. When the phrase names an entity instead ("list the
owners"), it stays a list, which is already one row per owner.
When the question names such a field, which thing it is *about* doesn't
matter. So the entity isn't asked (one less engine question) and the table
holding the field is picked first. The chips show *About: department
(owners)* and *Answer: the different values*. Clicking *About* lists the
fields of the relevant tables to pick another (`/api/ask` `values_field`,
or `pinned={"values_field": "owners.department"}` in Python), just as it
lists entities for a question about things.

**Everything about a value (`lookup`) and where it is (`locate`).** Both
look in **every table that has a field of the value's type**, not only
in the tables retrieval picked. Each value in the question is looked up
on its own, and no join is needed: it's one query per table.

- **`lookup` answers with the information itself.** `results` holds every
  row found, from every table, under one set of columns, with `source`
  first.
- **`locate` answers with the tables.** Its `results` is the summary.
- **Both fill `summary`** (one row per table: `source`, `found`, `rows`,
  `matched_on`, `description`) and **`sections`** (each table's part).

```python
result = search.search("Bring me information for this ip 10.0.0.196")
result.results     # source | ip | rule | severity | owner | department — the rows found
result.summary     # which tables had it, and how many rows
for sec in result.sections:
    print(sec.source, sec.matched_on, sec.rows)
    sec.results    # that table's rows, its own columns (None for locate, which only counts)
result.to_json()   # "results", "summary", "sections": [{source, matched_on, rows, sql, results}, ...]
```

- **Clear wording is a lookup:** "information for/about/on", "details
  for", "bring me data on", "everything related to", "tudo sobre" and so
  on. A question that carries a value but no such wording ("10.0.0.196?",
  "show me 10.0.0.196") asks the decision engine whether it wants a list
  or everything about the value, in the same batch as entity and
  activity. Offline, the lexical engine assumes a list.
- **No question about which table.** A lookup never asks which table
  should answer, since it looks in all of them.
- The question's other values (enumerated ones like "critical", a time
  range) apply in the tables that have those fields. With a time range,
  tables without a time field are skipped.
- `locate` without a value ("which tables have hosts?", "which tables
  exist?") is answered from the catalog, without reading data.
- `lookup` without a value ("tell me about the critical alerts") is
  answered as a list.
- A list that could only repeat the value asked about becomes a
  `lookup`, recorded as a deterministic `answer_shape` decision. For
  example, "which hosts are 10.0.0.196" lists the IP field filtered by
  that same IP, directly or through a join. A different field of the same
  type is still a real list: "which IPs connected to 10.0.0.5" filters
  `dst_ip` and lists `src_ip`. Pin `answer_shape: "list"` to keep the
  list anyway.

**Your own wording.** The phrases for each kind of answer live in
`blendhouse/semantic/shapes.py` (`DEFAULT_WORDING`). Add yours, without
touching code, in `semantic.answer_shapes`, inline or as the path of a
JSON/YAML file (relative to `blendhouse.json`):

```json
"semantic": {"answer_shapes": "answer_shapes.yaml"}
```

```yaml
# answer_shapes.yaml: added to the defaults, per shape
lookup:
  wording: ["o que rola com", "ficha do", "re:\\bdossi[eê]\\b"]
locate:
  wording: ["em que sistema"]
count_by:
  wording: ["distribuição por"]   # sure: a count per group
  maybe_wording: ["segundo"]      # maybe: the decision engine chooses
values:
  wording: ["quais os possíveis"]
  description: "the different values of an attribute"   # what the engine reads (optional)
```

- **Shapes:** `count`, `values`, `count_values`, `count_by`, `lookup` and
  `locate`. A plain list is what's left when nothing matches.
- **Phrases** match whole words, case-insensitive. `re:` starts a regex.
- **`replace: true`** swaps a shape's defaults for yours instead of adding
  to them.
- **Validation:** an unknown shape or key, or a bad regex, fails when the
  config loads.
- **Never a filter value:** matched words are dropped from the values to
  filter on.
- **Labels:** the options shown when the shape is asked back are the
  `answer_shape.<shape>` keys of `clarification_texts`.

**Asking the user back.** When a decision falls below its threshold,
the result is `needs_clarification`. It carries a `followup`: a question
for the user plus options, built from templates and the catalog (no
LLM). Each option *pins* the decision it answers. On the next run that
decision counts as the user's (`decided_by="user"`) and is never asked
again, so every round settles one doubt and the loop ends.

```python
conversation = search.conversation("Which hosts have brute force alerts?")
while not conversation.done:
    print(conversation.result.clarification_question)   # question + numbered options
    conversation.answer(input("> "))                     # "2", an option's name, or free text
result = conversation.result                             # "ok", or unresolvable: rephrase / fix the catalog
print(conversation.transcript)                           # the question, each clarification and reply
```

```
By “failed”, do you mean records whose result of the sign-in attempt is “failure”?
In the identity provider sign-in logs, the result of the sign-in attempt (auth_logs.outcome) has a value “failure” that looks like what you wrote.
  1) yes — only those records
  2) no — “failed” means something else
> 1
```

Every question comes with a `context` line (why it's being asked) and
yes/no options with a `detail` (what answering does). The texts use the
catalog's own descriptions, so good descriptions make good questions.
Technical names only appear in parentheses.

**Your own wording or language.** Override any text in
`semantic.clarification_texts` (the keys and placeholders are listed in
`blendhouse/semantic/clarify.py`). An unknown key or placeholder fails
when the config loads:

```json
"clarification_texts": {
  "yes": "sim", "no": "não",
  "source.question": "Qual destes dados deve responder à sua pergunta?",
  "source.context": "Nenhum dos dados pareceu claramente certo para “{question}”.",
  "field_value.question": "Por “{term}”, você quer dizer registros em que {field} é “{value_label}”?",
  "field_value.yes": "só esses registros",
  "field_value.no": "“{term}” quer dizer outra coisa"
}
```

Replies are matched against the option labels, so with the texts above
the user can answer `sim` / `não`.

| `followup.kind` | Asked when | Choosing pins |
|---|---|---|
| `entity` | what the answer should list is unclear | `entity` |
| `value_type` | what a value is (`'github'`: domain? user?) is unclear | `value:<value>` |
| `value_term` | several words could be the value | `value_term` |
| `source` | no source looks relevant | `source:<name>` |
| `field` | a field (or a value's field) is doubtful: yes / no | `field:<source.field>` |
| `join` | a JOIN is doubtful: yes / no | `join:<a.x>=<b.y>` |
| `ignore_term` | every reading of a term was refused: answer without it? | `term:<words>` |
| `unresolvable` | no answer would help (nothing left to try) | nothing: no options |

**"No" opens the other possibilities.** A "no" is not the end of the
conversation. The refused field or JOIN is left out and the plan looks
for another way; only when there's none does the follow-up change to
what's still possible:

| Refused | Next |
|---|---|
| the field a value was searched in | another field of that type, in any source that fits; else *"What is “github”?"* without that type |
| the reading of a term (`“failed”` = `outcome 'failure'`) | another field that value appears in; else *"Should I answer without “failed”?"* |
| the field listed as the answer | another field that represents it, e.g. the owner of the machine via a JOIN; else the kinds of things that *can* be listed from there |
| a JOIN | another join path, each question naming the fields it matches |
| every option shown (entity, source) | **none of these** (always the last option): those are ruled out and the next ones are offered |

- **Free-text replies.** A reply that isn't an option's number or name
  goes to the decision engine as a choice question. If it isn't sure
  (below `thresholds.reply`, 0.70), the question stays open.
- **Round limit.** `max_rounds` (default 5) caps the loop.
- **Stateless use.** A web app can skip `Conversation` and keep the pins
  itself: `search.search(question, pinned={**previous, **option.pins})`.
  `result.to_json()` includes `followup` and `pinned`.
- **In the terminal:** `python -m blendhouse.semantic ask -i "..."` asks at
  the prompt.

**Live evidence (opt-in).** Before deciding, the engine can be told
whether the question's values actually appear in the data. Each value
("github") is probed in the candidate sources' fields, and each field's
result goes to the decision engine as a fact:

- **Source relevance** gets "found in `proxy.domain`, not in `dns.query`".
- **"What is 'github'?"** gets the types of the fields it was found in.
- **A field confirmation** gets whether the value is in that field.

```json
"live_evidence": {"enabled": true, "max_probes": 8, "timeout": 5}
```

- **Only cheap probes.** A probe is `WHERE field ILIKE '%value%' LIMIT 1`
  at the source, so it only runs when the connector applies that filter
  itself (SQL, ADX, Glue/Blob, local files, ServiceNow `where`, `*_ilike`
  params) and takes a `limit`. Anything else is skipped as "couldn't
  check"; nothing is ever downloaded in full to check a value.
- **Bounded.** There's a budget per question (`max_probes`) and a
  timeout per probe. A failing or slow probe never fails the question.
- **Visible.** Each probe is logged (`evidence: 'github' in proxy.domain
  → found (0.08s)`) and listed in `result.evidence`.

It adds one small query per probe to every question, so it's off by
default. Turn it on when your sources answer such filters quickly.

**Tuning the thresholds.** The defaults (`source` 0.80, `field` 0.85, ...)
are round numbers. Tune them for your engine version with labeled
questions (a JSON list like `examples/semantic/evaluation.json`):

```bash
python -m blendhouse.semantic calibrate my_questions.json                 # a wrong answer costs 5×, asking back 1×
python -m blendhouse.semantic calibrate my_questions.json --cost-wrong 20 # being wrong is much worse
```

```python
from blendhouse.semantic import calibrate

report = calibrate("my_questions.json", cost_wrong=5, cost_ask=1)
print(report.summary())
report.thresholds          # {"entity": ..., "activity": ..., "source": ...} → semantic.thresholds
```

It plans every question without fetching data, records every
probability, and picks per decision type the threshold with the lowest
total cost. It needs dozens of labeled questions per type to be
meaningful. Re-run it when you change the Jev version or the catalog.
`field` and `relationship` have no labels in that format, so set those by
hand if needed, e.g. `"thresholds": {"field": 0.8}`.

**On Azure:**

```json
"ai_providers": {
  "azure_gpt": {
    "provider": "azure_openai",
    "endpoint": "https://my-resource.openai.azure.com",
    "deployment": "gpt-prod",
    "api_version": "2024-10-21",
    "headers": {"Ocp-Apim-Subscription-Key": "$secret.apim_key"},
    "authentication": {"type": "azure", "vault_url": "https://kv.vault.azure.net/", "secret_id": "azure-openai",
                       "api_key": "$secret.key"}
  },
  "claude_foundry": {"provider": "foundry", "resource": "my-foundry", "model": "claude-opus-5"}
}
```

`claude_foundry` sets no key, so it uses Entra ID: `az login`, a
managed identity, or the `AZURE_*` variables. Entra ID needs
`pip install -e ".[azure]"`.

When the config loads, it's rejected if an entry is written inside
`semantic`, if a name isn't declared, or if a `decisions` entry is used
as an LLM. Each error says what to move where, or lists the declared
names. The old formats (`llms`, `semantic.llm`, an inline Jev
`decision_engine`) fail with the exact block to write instead. With `-v`,
each stage logs the entry it got (`llm for extractor: azure_gpt
(azure_openai gpt-mini)`).

The same thing from Python, building the pieces yourself:

```python
from blendhouse.semantic import (AzureOpenAILLM, Catalog, CatalogGenerator, ClaudeLLM, JEVAdapter, JevClient,
                               LLMExtractor, OpenRouterLLM, SemanticSearch)

llm = AzureOpenAILLM("gpt-prod", endpoint="https://my-resource.openai.azure.com", api_key=...)
llm = ClaudeLLM.on_foundry(model="claude-opus-5", resource="my-foundry")      # Entra ID
llm = OpenRouterLLM("vendor/model")                                            # OPENROUTER_API_KEY
llm = ClaudeLLM(base_url="https://llm-gateway.corp", default_headers={"Authorization": "Bearer ..."})

jev = JEVAdapter(JevClient(url=JevClient.OPENROUTER_DECISIONS_URL, model="typesafe/jev-1.13",
                           api_key_env="OPENROUTER_API_KEY"))
draft = CatalogGenerator(llm, duck).generate()                     # catalog drafting
catalog = Catalog.load("semantic_catalog.yaml")
search = SemanticSearch(catalog, duck, engine=jev, extractor=LLMExtractor(catalog, llm))
```

Anything else (another cloud, a local model) plugs in by implementing
`generate(system, prompt, output_model)`: it must return `output_model`
parsed from the answer, so the provider needs structured output (JSON
schema).

See `examples/semantic/catalog.yaml` for the catalog format and the
"Semantic search" section of `CLAUDE.md` for the design.

## Reading into Spark

`blendhouse.spark` turns the same SQL into a Spark DataFrame, reading each table
the way its connector declares — so Spark's parallelism is used where the
source allows it, and nothing is read twice through Python when Spark can read
the data itself.

```bash
pip install "blendhouse[spark]"      # pyspark + pyarrow
```

```python
from blendhouse import DuckAPI
from blendhouse.spark import SparkReader

duck = DuckAPI(); duck.auto_register()
reader = SparkReader(spark, duck)

df = reader.sql("""
    SELECT a.hostname, a.ip, count(*) AS requests, sum(p.bytes) AS bytes
    FROM insightvm.assets a
    JOIN s3_data.security.proxy_logs p ON p.src_ip = a.ip
    WHERE p.bytes > 1000000
    GROUP BY a.hostname, a.ip
""")                                    # a Spark DataFrame: the join and the aggregate run in Spark
reader.decisions                        # how each table was read, and why
reader.explain("insightvm_assets")      # the plan of one table, without reading it
```

On Spark 3 (Glue 5.0 runs 3.5), a table read on the driver goes to Spark with its schema taken from Arrow —
lists as `array<…>`, structs as `struct<…>` — through Arrow when the session can, else as Python rows; without
it Spark 3 had to guess each column's type from the values and failed on lists (`CANNOT_INFER_TYPE_FOR_FIELD`).

Each table is read one of three ways:

| Strategy | When | What happens |
|---|---|---|
| **native** | the data already sits where Spark reads it — Glue tables and S3 paths (Parquet/Delta/Iceberg), Blob Storage/ADLS, local files, databases over JDBC | Spark reads it directly (by name when the session's catalog knows the table); the WHERE's simple conditions become Spark filters (file pruning, JDBC push-down) |
| **partitioned** | an API that reads any page on its own and reports the total (InsightVM, ServiceNow), or whose call splits into independent pieces | one request learns the size; the pages are cut into windows read by the executors in parallel — at most `max_parallel` at once, set by the API's rate limit |
| **driver** | cursor pagination (SharePoint), strict rate limits (NVD), one-response APIs (ADX), listings | blendhouse reads it on the driver and hands it to Spark; with `staging_path="s3://bucket/tmp/"` a table with a streaming function lands page by page as Parquet there, then Spark reads it |

The same push-down as `duck.sql()` applies first: `WHERE hostname = 'web'`
still reaches the API, and a `LIMIT` that can go to the source makes the read
one request (then it's a driver read). A native read that fails in Spark (a
format it lacks, no storage credentials) falls back to the driver read, with a
warning (`SparkReader(fallback=False)` raises instead). On open-source Spark
pass `path_schemes={"s3": "s3a"}`. JDBC reads need the database's driver jar
on Spark's classpath, and file paths must be visible to the executors.

Every connector's table methods declare their strategy with
`@spark_plan(...)` (`blendhouse.common.sparkplan`), and a test fails when one doesn't
— see CLAUDE.md "Spark: choosing the strategy" when adding a connector.

## Notebook tab: PySpark on an AWS Glue interactive session

The web app can embed a JupyterLab running the **AWS Glue interactive sessions** kernel
(`aws-glue-sessions`): plain PySpark on a Glue session, with blendhouse installed in it, and the SQL
tab's table list beside it — a click on a table adds a cell that reads it.

```bash
pip install "blendhouse[notebook]"          # jupyterlab, aws-glue-sessions, websockets, httpx, boto3

# the wheel and blendhouse.json go to S3, where the Glue session reads them
python -m blendhouse.glue_session publish s3://minhaempresa-artifacts/blendhouse/ --config blendhouse.json

python -m blendhouse.semantic serve --notebook   # or "notebook": {"enabled": true} in blendhouse.json
```

```json
"notebook": {
  "enabled": true,
  "dir": "notebooks",
  "glue": {
    "iam_role": "arn:aws:iam::123456789012:role/minhaempresa-glue-notebook",
    "region": "us-east-1",
    "connections": ["minhaempresa-vpc"],
    "artifacts": "s3://minhaempresa-artifacts/blendhouse/"
  }
}
```

- **New Glue notebook** writes a notebook into `notebook.dir` that sets up the session — `%iam_role`,
  `%region`, `%glue_version` (5.0), `%worker_type`, `%number_of_workers`, `%idle_timeout` (30 min: the
  session and its bill stop after that), `%connections`, `%additional_python_modules <the wheel>`,
  `%%configure` with `--enable-glue-datacatalog` and `--datalake-formats` — then
  `duck, reader = connect("s3://…/blendhouse.json")`. The session starts when the first code cell runs.
- **A click on a table** adds a cell after the active one (at the end while the notebook's intro or
  setup cells are active); nothing runs until you run it. A table of the Glue Data Catalog (a `glue` or
  `athena` table, or a saved table over one) is read by Spark itself —
  `proxy_logs = spark.table("security.proxy_logs")`, a WHERE as `.where(…)`; anything else through
  blendhouse — `assets = reader.sql("""SELECT * FROM insightvm.assets LIMIT 100""")`, the same push-down
  as the SQL tab (see "Reading into Spark").
- `connect(config)` in the session: the config read (`s3://…` or a path), every service registered
  (`on_error="warn"`: one that fails to start is named, the rest work), a `SparkReader` over them.
- **Secrets stay in Secrets Manager**: `publish` refuses a `blendhouse.json` with secrets written in it
  (`--allow-secrets` to upload anyway). With `"authentication": {"type": "aws", …}` the session reads
  them with its own IAM role — which needs `s3:GetObject` on the artifacts, `secretsmanager:GetSecretValue`
  on the secrets, and the Glue/S3 permissions of the tables it reads. Glue installs the wheel's
  dependencies with pip: the session needs a way out to PyPI (a NAT in the connection's VPC) or a mirror.
- **The kernel runs on the blendhouse server**, calling Glue (`CreateSession`, `RunStatement`) with the
  server's AWS credentials (`notebook.glue.profile` picks a profile) and `iam:PassRole` on the role.
- **Behind the app**: JupyterLab is a child process on 127.0.0.1 with its own token, started the first
  time the tab opens; the app proxies `/notebook/…` (HTTP and websockets) and adds the token. The browser
  reaches it only with a cookie from `POST /api/notebook/open` — an API call, so the app's access token
  (`BLENDHOUSE_SERVER_TOKEN`) still applies. Terminals are off, and only `notebook.kernels` are offered.
- **SQL cells, like Databricks**: the notebook toolbar has a *PySpark / SQL / SQL · blendhouse* switch
  for the active cell, and next to it, for an SQL cell, the name of the DataFrame it leaves. Each SQL
  cell gets its own: named after the first table it reads (`security.proxy_logs` → `proxy_logs`; an
  unqualified name, which may be one of your DataFrames, → `hosts_df`, so the result never replaces what
  it read), else `df_1`, `df_2`…, made unique in the notebook (`proxy_logs_2`) and kept once given; type
  a name in the field to choose it (empty: automatic again). Pick SQL and write only the SQL — nothing else goes in the cell; it turns amber,
  shows `SQL → df` by its prompt and is highlighted as SQL. The blendhouse kernel
  (*Glue PySpark + SQL (blendhouse)* — AWS's Glue PySpark kernel with its SQL handling replaced) runs it as
  `df = spark.sql(...)`: the result is a DataFrame for the next PySpark cell, and shows as a table.
  ```sql
  SELECT host, os FROM hosts WHERE os = 'linux'      -- an SQL cell; the name typed in the field: linux_hosts
  ```
  ```python
  linux_hosts.groupBy("os").count().show()           # the next cell, in PySpark
  ```
  The other way round, a DataFrame variable named in the SQL (`hosts` above, made in a PySpark cell)
  becomes a temporary view of that name before the query runs — so SQL reads PySpark's results as tables
  (a variable shadows an unqualified table of the same name; `database.table` still reaches the table).
  *SQL · blendhouse* runs `reader.sql(...)` instead, for tables only blendhouse reads. `_sqldf` is always the
  last SQL cell's DataFrame. Switching back to PySpark rewrites the cell as the code it stood for —
  `linux_hosts = spark.sql("""…""")` — and switching that to SQL gives the SQL back. A table clicked in the
  list arrives as SQL when the cell it goes to is an SQL cell (or the switch was last set to SQL).
  The language picked last sticks: once you pick SQL, new cells (Shift+Enter at the end, `b`, `+`) start as
  SQL until you pick PySpark again — kept in the notebook, so it holds when reopened.
  What makes a cell SQL is kept in the notebook (the cell's metadata), so it stays SQL when reopened;
  written by hand, `%%sql [name] [--blendhouse] [--show N]` on a cell's first line works too.
- **Without AWS**: `"kernels": ["blendhouse_local_pyspark"]` offers *Local PySpark + SQL* — the same kernel
  with the Glue API answered by a local Spark in the kernel's process (needs `pyspark`), for trying
  notebooks out. Outside the web app: `python -m blendhouse.notebook.kernel install [--local]` registers
  the kernels with your Jupyter.
- A small JupyterLab extension (prebuilt, in the package: `blendhouse/notebook/labextensions`; source in
  `labextension-src`) takes the cells from the page. **Open in a new window** gives the whole JupyterLab;
  clicks on tables only reach the one in the tab.

## Pipelines: bronze → silver → gold, declared in JSON (`blendhouse.pipeline`)

A pipeline is a JSON file: where the SQL is, which engine runs it, the key,
where the results go, and the **sip** — a few rows followed through every
step and written to the lake next to the data.

```bash
pip install "blendhouse[pipeline]"   # pyarrow; "blendhouse[delta]" adds deltalake for Delta targets
```

```json
{
  "pipeline": "risk_by_region",
  "notebook": "gold/risk_by_region.ipynb",
  "engine": "duckdb",
  "primary_key": ["sys_id"],
  "parameters": {"since": "{{ run_date - 1d }}"},
  "target": {"path": "s3://lake/gold/risk_by_region/", "mode": "overwrite"},
  "sip": {"rate": 0.001, "max_rows": 200, "watch": ["INC0001234"],
          "columns": ["priority", "region", "n"], "mask": ["caller_email"], "store": "s3://lake/_sip/"}
}
```

**The SQL is plain SQL** — one `SELECT` per job, from exactly one of
`notebook` (its `%%sql` cells), `sql_file` (a `.sql` file) or `sql` (the query
in the JSON). The job is the **last** query; earlier ones (a notebook's
exploration cells) never run in the pipeline. Steps inside a job are written
the usual way, as `WITH`, and each one becomes a step the sip follows:

```sql
SELECT * FROM servicenow.incident LIMIT 10;      -- exploration: not the job

WITH enriched AS (
  SELECT i.*, a.region FROM lake.silver.incidents i LEFT JOIN lake.silver.assets a ON i.cmdb_ci = a.sys_id
  WHERE i.priority < 3
)
SELECT region, count(*) AS n FROM enriched GROUP BY region
```

A `WITH` that can't be a step (`RECURSIVE`, a column list, a name taken by a
registered table) simply stays inside the query. `CREATE VIEW x AS …` is still
accepted when you want named steps (and then `"output"` / `"targets":
{"x": …}` pick which ones are written). `{{ name }}` is a parameter
(`run_date`, `run_at`, `run_id`, `pipeline`, `watermark`, `last_success_at`
built in; `{{ run_date - 1d }}`, `- 2h`, `+ 1w` shift dates). Anything that
writes (`INSERT`, `COPY`…) is refused: writes come from the target only.

**`primary_key`** is a column or a list of them (`["order_id", "line"]`): a
composite key is merged on all its columns and followed by the sip as one
(`A-1|3`).

### Several tables in one file, grouped by domain — and the class that runs them

A file can hold every ingestion of a domain, each table controlling its own
behaviour — load, target, key, its `description`. Only `domain` (+
`domain_description`), `layer` and `sip` may sit next to `"tables"`, and a table
can set any of those itself too (its `sip` goes key by key over the file's;
`"sip": false` turns it off):

```json
{
  "domain": "inventory",
  "domain_description": "Everything about hosts and who owns them.",
  "layer": "raw",
  "sip": {"rate": 0.02, "max_rows": 50},
  "tables": {
    "assets": {"description": "The assets API.", "primary_key": "hostname", "sql": "SELECT * FROM assets",
               "load": "full", "target": {"mode": "append", "partition_by": "_load_date"},
               "sip": {"watch": ["web-0001"]}},
    "owners": {"description": "Who owns each IP.", "primary_key": "ip", "sql": "SELECT * FROM owners",
               "load": {"type": "incremental", "columns": ["updated_at"]}, "target": {"mode": "merge"}}
  }
}
```

Anything else next to `"tables"` is refused, naming the keys to move into the
tables. A table in a layer is written to `database` = its domain, `table_name` = its name
(`lake/raw/inventory/assets`, registered as `inventory.assets`) unless its
target says otherwise (a table with its own `path` stays out of the layer); its pipeline name — its state file and sip folder — is
`{layer}_{domain}_{table}` (`raw_inventory_assets`), so the same domain in raw
and silver never shares a watermark. A plain pipeline file (`"pipeline": …`)
still works: a domain of one table.

```python
from blendhouse.pipeline import Pipelines

pipelines = Pipelines(config="blendhouse.json")   # the connectors + the "lake" settings
raw = pipelines.domain("raw_inventory.json")
raw.tables                   # ['assets', 'owners']
raw.run()                    # every table, in order — .report() for all of them
raw.run("assets")            # one
raw.plan("owners").report()  # what it would do, nothing runs
pipelines.sip(key="web-0001")
```

Each run gets the connectors as the lake is now (a table reads what the one
before it wrote); `Pipelines(duck=…)` shares one instead, `spark=` gives the
session for `"engine": "spark"` tables. From the shell: `run FILE --table assets`.

### One job per layer, each on its own schedule — full or incremental

Bronze, silver and gold are separate files, run separately — bronze can load
every 15 minutes while silver merges every hour. What links them is the lake:
silver reads the bronze table. Each job says how much it reads with `load`:

```json
{"pipeline": "incidents_raw", "layer": "raw", "primary_key": "sys_id",
 "sql": "SELECT * FROM servicenow.incident",
 "load": {"type": "incremental", "columns": ["sys_updated_on"]},
 "target": {"database": "servicenow", "table_name": "incident", "mode": "append", "partition_by": "_load_date"}}
```

```json
{"pipeline": "incidents_silver", "layer": "silver", "primary_key": ["sys_id"],
 "sql": "SELECT * FROM raw.servicenow.incident",
 "load": "incremental",
 "target": {"database": "servicenow", "table_name": "incident", "format": "delta", "mode": "merge"}}
```

The paths, the catalog and the state folder come from `blendhouse.json` (below):
the raw job writes `s3://raw-layer/servicenow/incident`, silver
`s3://silver-layer/servicenow/incident`. With one catalog for every layer,
give each layer's targets their own `"database"` (`raw_servicenow`,
`silver_servicenow`) — two layers registering the same `database.table`
would take turns pointing it at their files.

### A table too big for memory: `batch_rows`, and a failed run that picks up where it stopped

By default a step reads its sources into memory before writing. For a big
table give the run a batch size — the sources are read page by page and every
`batch_rows` rows go to a Parquet file in the staging folder (local or S3); the
step reads the files back as a dataset, DuckDB spills joins and sorts to local
disk, and the target is written as a stream. Memory holds one batch, never the
table:

```python
run_pipeline("incidents_raw.json", batch_rows=100_000)               # or "batch_rows": 100000 in the file
Pipelines().domain("raw_inventory.json").run(batch_rows=100_000, staging="/data/staging")
```
```bash
python -m blendhouse.pipeline run incidents_raw.json --batch-rows 100000 [--staging DIR] [--no-resume]
```

The batches go under `staging` in `{pipeline}/{run_id}/` and are removed when
the run succeeds. `staging` is the call's, the file's, or the lake's
(`"lake": {"staging": "s3://my-lake/_staging"}` in blendhouse.json); without one,
`{state}/_staging` — so with the state in S3 the batches are in S3 too, written
with the lake's AWS account (`lake.aws`), and a run on another machine (a new
container) finishes the one that died. Without a state, the temp folder.

The batches are a **staging area, not the target**: the target (the layer's
table) is written once, at the end of the step, from the batches. That's what
keeps the lake clean when a run fails half-way — no table ever holds half a
run — and what lets the next run finish it without duplicates.

**A run that fails is finished by the next one** (needs `"state"`): the run
records in its state file that it's pending — its id, its clock, the targets
it already wrote. The next run *is* that run: same `run_id` and parameters
(`run_date` too), the targets already written are skipped, an append replaces
the files (or the Delta rows with its `_run_id`) the failed attempt wrote — so
nothing lands twice. Sources it had read completely come from their batches;
the one it was reading continues **only if its connector says it can**:

| Connector | After a failure | Why |
|---|---|---|
| ServiceNow | continues after `sys_created_on` (needs the connector's `timezone` for the date to reach the API) | pages sort by a date field, a date filter reaches the API |
| Airflow `dag_runs` | continues after `logical_date` | sorted, and a logical-date filter reaches the API |
| database, Glue, Blob Storage, local files | continues after the column you name | ORDER BY + `col > value` run in the database / the scan |
| InsightVM, SharePoint, Axonius, NVD, Athena, ADX, REST Countries, Python | reads that source again from the start | no sort, cursor pages, one response… |

That's each connector's `IDEMPOTENCY` attribute. Name the column with
`"resume": {"column": "id"}` (a key or a date every row has and that only
grows); an incremental load's column is used when the source sorts by it.
`"resume": false` (or `resume=False`, `--no-resume`) drops a failed run and
starts a new one; a `run_id=` of your own does too. `blendhouse.pipeline_runs`
shows `pending_run_id`. A batched read checks as it goes: pages that aren't
sorted, or a row without the column, turn the checkpoint off (said in the run's
report) — it then reads again rather than risk losing rows.

### Reading the lake: tables, not connectors

Past raw, a job reads what's **in the lake** — by the table's name, the way
Athena or Spark would:

```sql
SELECT * FROM servicenow.incident          -- a table of the lake's catalog (or, with no catalog, the one layer that has it)
SELECT * FROM raw.servicenow.incident      -- that layer's table (layer.database.table)
```

How it's read is `"read_engine"` (in the pipeline file, else `lake.read_engine`):

| `read_engine` | Reads |
|---|---|
| `"duckdb"` (default) | the files themselves — Parquet (partitions too), Delta, Iceberg — with the lake's AWS account (`lake.aws`); the WHERE, an incremental load's `_loaded_at > …` included, prunes files and row groups before anything is read, and a big table comes a batch at a time. No DuckDB extension to download |
| `"athena"` | on Athena: the WHERE written in Athena's SQL, results through UNLOAD. `lake.athena` = `{"workgroup", "output_location", "region", "catalog", "results", "reuse_minutes", "timeout"}`; needs a Glue catalog |

With `"engine": "spark"` it's Spark's own read: by the name when the session's
catalog has the table (a Glue job with the Data Catalog as metastore), else
its files. Each table read shows in the log (`-v`): `reads the lake:
raw.servicenow.incident → s3://… (parquet, duckdb)`. On Azure the same applies to
a Unity Catalog's Delta tables on ADLS (credentials from the environment /
managed identity); there's no Athena counterpart built in.

**A layer past ingestion reads only the lake.** Every layer but the first of
`lake.layers` (or `lake.ingestion_layers`: `["raw", "landing"]`) refuses a
table that isn't the lake's — a connector's table, a saved table, a file:
*virtualized*, it never went through raw:

```
silver reads only the lake: axonius_devices is not a table of the lake (a connector's table, …),
so it never went through raw. Ingest it there and read <database>.<table> (or raw.<database>.<table>),
or say it's on purpose: "virtualized_table": true (or ["axonius_devices"])
```

`"virtualized_table": true` (any) or a list of the ones it may read makes it
explicit — a lookup file in gold, say.

- **`"load": "full"`** (the default): every run reads everything.
- **`"load": {"type": "incremental", "columns": [...]}`**: the SQL stays as
  written; the runner adds `WHERE <column> > <its max at the last successful
  run>` to the step that reads the source (the first one; `"step"` picks
  another), so it reaches the connector as push-down. Several columns → any of
  them moved (`a > … OR b > …`). The first run (no state yet) reads everything,
  unless `"initial"` says where to start (`"2026-01-01"`, or per column).
  `"lookback": "10m"` re-reads a little before the mark, for late rows (a merge
  dedups them). After a successful run, each column's new max is kept.
- **`"load": "incremental"`** with no columns reads on `_loaded_at` — the
  column the layer below stamped on every row (below). That's the usual
  silver: `SELECT * FROM <raw table>`, nothing else.
- **A merge keeps one row per key by itself**: when the rows read hold the
  same key more than once (raw appended the same incident twice), the newest
  by `_loaded_at` wins. No `QUALIFY`, no `EXCLUDE` in the SQL — the internal
  columns (`_loaded_at`, `_load_date`, `_run_id`) are replaced on write
  anyway.
- **`state`** (usually set once, in `blendhouse.json`'s `lake`): a folder where each job keeps one small JSON —
  `{state}/{pipeline}.json` — with its last successful run and watermarks. A
  failed or dry run never moves them. `params={"watermark": "…"}`
  (`--param watermark=…`) reads from that point instead (a backfill, or a
  re-read); `{{ watermark }}`, `{{ last_success_at }}` and `{{ last_run_id }}`
  are there for SQL that wants them.
- An append / merge / partition overwrite with no rows (nothing new) writes
  nothing — and never touches the table's schema.

The `plan` shows the WHERE a run would add; the run's report says what it read
and where each column's mark moved.

### Shared settings: layers, catalog, state — and what every row gets

`blendhouse.json` holds what every pipeline shares, in a top-level `lake` block:

```json
"lake": {
  "catalog": "glue",
  "layers": {"raw": "s3://raw-layer", "silver": "s3://silver-layer", "gold": "s3://gold-layer"},
  "state": "s3://raw-layer/_blendhouse/state",
  "sip_store": "s3://raw-layer/_blendhouse/sip",
  "aws": {"profile": "data-prod", "region": "us-east-1"},
  "read_engine": "duckdb",
  "athena": {"workgroup": "primary", "output_location": "s3://athena-results/"}
}
```

**The AWS account the lake is written with** is `lake.aws` (or a pipeline
file's own `"aws"`, to write somewhere else):

| `aws` | Writes with |
|---|---|
| `{"profile": "data-prod"}` | a profile of `~/.aws` — one machine, several accounts |
| `{"role_arn": "arn:aws:iam::123456789012:role/lake-writer"}` (+ `external_id`, `session_name`) | that role, assumed with the profile / keys / default chain — the usual way into another account |
| `{"authentication": {"type": "aws", "secret_id": "prod/lake-writer"}}` | keys from a secret (any connector-style block: `aws_access_key_id`, `aws_secret_access_key`, `aws_session_token`) |
| `{"region": "us-east-1"}` | the default chain (environment, default profile, the machine's role) in that region |
| nothing | the default chain, as before |

It covers everything the pipeline writes and reads in the lake — the files
(Parquet through pyarrow, Delta through deltalake), the state, the sip and a
Glue catalog that doesn't name its own `profile` / `authentication` — and the
run's report says which account it used (`aws: role … · us-east-1`). The
connectors the SQL reads keep their own credentials, and a Spark job writes
with the cluster's.

A target then says only where in the lake it belongs — `"layer"` (on the target
or for the whole file), `"database"` and `"table_name"`: the files always go to
`{layer prefix}/{database}/{table_name}` (a `path` next to a layer is refused)
and, with a `catalog`, the table is registered as `database.table_name`
(created, evolved, its partitions kept — see the catalog section). Without a
catalog only the files are written. A pipeline file's own `state` / `sip.store`
/ `catalog` win over the shared ones.

**Every row written gets three columns**, added by the runner (never in the
SQL): `_loaded_at` (the run's time, UTC), `_load_date` (the run's date in the
job's `timezone`) and `_run_id`. A source that already has them (silver reading
raw) gets them replaced — they say when *this* table got the row, so the next
layer's incremental load reads on them. `"audit_columns": false` (or a list,
`["_run_id"]`) turns them off. A `_load_date=…` partition folder isn't hidden
(Spark's rule: `_` hides a folder only when it isn't `k=v`).

**Timezones.** `"timezone": "America/Sao_Paulo"` in a pipeline file is the job's
clock: `{{ run_at }}` (with its offset) and `{{ run_date }}` / `_load_date` (its
local date); `_loaded_at` stays UTC. A source's own timezone belongs to its
connector in `blendhouse.json`. ServiceNow reads a date in a filter in the API
user's own timezone, so a date comparison (an incremental load on
`sys_updated_on`) is sent only when the connector says which one:

```json
"servicenow": {"connector": "servicenow", "instance": "acme", "timezone": "America/Sao_Paulo", "authentication": {…}}
```

The value (`'2026-10-01 12:00:00'`, UTC when it has no offset) is converted to
that timezone and sent as `gs.dateGenerate('2026-10-01','09:00:00')`, rounded
so the server returns a superset (DuckDB re-applies the exact comparison).
Without `timezone` the date stays with DuckDB — correct, but read in full.

**Targets**: a `path` (a folder in the lake: `s3://…`, `abfs://…`, a local
folder — relative to the pipeline file), a table in one of the pipeline's
`catalogs` (below — any engine), or, with Spark, a table of the Spark
session's own catalog;
`format` `parquet` (default), `delta` or `iceberg` (Spark); `mode` `append`,
`overwrite`, `overwrite_partitions` (with `partition_by`) or `merge` (on the
key — a source with two rows for one key is refused unless `"unique": false`).
On Parquet a merge rewrites the table; use Delta for real upserts.

**Engines**: `duckdb` runs each view through `duck.sql()` (connectors,
addresses, push-down, join narrowing) and writes with pyarrow / deltalake;
`spark` runs them through `SparkReader` and writes with `df.write` /
`saveAsTable` / `MERGE INTO`. The same file runs on either.

```bash
python -m blendhouse.pipeline plan gold/risk_by_region.json              # what a run would do
python -m blendhouse.pipeline run gold/risk_by_region.json --param since=2026-09-01 -v
python -m blendhouse.pipeline sip s3://lake/_sip/ --key INC0001234       # one row's whole way
```

| CLI | Python (`pipelines = Pipelines(config=…)`) |
|---|---|
| `python -m blendhouse.pipeline plan FILE [--table T] [--config]` | `pipelines.domain(FILE).plan(T).report()` |
| `python -m blendhouse.pipeline run FILE [--table T …] [--config] [--param k=v] [--dry-run]` | `pipelines.domain(FILE).run(T, params=, dry_run=).report()` |
| `python -m blendhouse.pipeline sip STORE [--pipeline] [--key] [--run-id] [--config]` | `pipelines.sip(key=)` / `read_sip(STORE, pipeline=, key=, run_id=, aws=)` |
| `python -m blendhouse.pipeline run|plan jobs.py [--table Job]` | `Job().run(spark=, config_path=)` / `Job().plan(…).report()` (a `SparkJob`) |

`run_pipeline(FILE, duck=, spark=, params=, dry_run=)` / `plan_pipeline(…)` still run one pipeline file directly.

### PySpark instead of SQL: `SparkJob` (the engineer writes only the transformation)

When a step is easier in PySpark than in SQL, write it as a class. The engineer
writes `transform()`, and that's all; everything around it is the framework's,
the same code a SQL pipeline runs:

- reading the inputs (lake tables by name, connectors, or a query whose filters
  reach the source);
- the incremental load (the input is filtered; the watermark goes into the state);
- the target (layer, catalog, format, mode, schema evolution, merge, partitions);
- the audit columns `_loaded_at` / `_load_date` / `_run_id`;
- the state, finishing a run that failed, and the sip.

```python
from pyspark.sql import functions as F
from blendhouse.pipeline import SparkJob

def risk_by_department(assets, owners, params):   # a plain function: DataFrames in, a DataFrame out
    exposed = (assets.filter(F.col("risk") >= int(params["min_risk"]))
               .join(owners.select("ip", "owner", "department"), "ip", "left"))
    return (exposed.groupBy(F.coalesce("department", F.lit("unknown")).alias("department"), "os")
            .agg(F.count("*").alias("hosts"), F.round(F.avg("risk"), 1).alias("avg_risk")))

class RiskByDepartment(SparkJob):
    pipeline = "gold_risk_spark"
    inputs = ["silver.inventory.assets", "silver.inventory.owners"]   # arguments: assets, owners
    target = {"layer": "gold", "database": "inventory", "table_name": "risk_by_department_spark",
              "mode": "overwrite"}
    primary_key = ["department", "os"]
    parameters = {"min_risk": 50}

    transform = risk_by_department

    def check(self, df):                           # optional: your data rules, before anything is written
        bad = df.filter(F.col("hosts") <= 0).count()
        return [f"{bad} empty group(s)"] if bad else []
```

```bash
python -m blendhouse.pipeline plan examples/pipeline/gold_risk_job.py --config examples/pipeline/blendhouse.pipeline.json
python -m blendhouse.pipeline run  examples/pipeline/gold_risk_job.py --config examples/pipeline/blendhouse.pipeline.json
```

Or, from Python: `RiskByDepartment().run(spark=spark, config_path="blendhouse.json")`,
which returns the same `PipelineRun` and report as a pipeline file.

- **Inputs by table name:** a list of tables gives each argument the name of its
  table — `inputs = ["silver.cmdb.assets_cmdb_ci"]` → `transform(assets_cmdb_ci)`.
  To name an argument yourself, or to read a query, use a dict:
  `{"asset": "silver.cmdb.assets_cmdb_ci", "open": "SELECT … WHERE state = '1'"}`.
  Two tables with the same last name in a list fail, asking for the dict.
- **`transform` outside the class:** `transform = my_function` takes a plain
  function (no `self`), so it can be imported, unit-tested and stepped through
  on its own. It gets the inputs by name, plus `params` (the run's parameters)
  and `spark` (the session) when it declares them; a method can declare them too.
- **More methods:** only `transform` is required. Any other method or function
  is yours (helpers `transform` calls, `check`); only the framework's names
  (`run`, `plan`, `spec`, `debug`…) are locked.
- **Debugging:** `job.debug(config_path=…)` reads what the next run would
  (incremental load included), runs `transform` and the checks, and returns the
  Spark DataFrame — nothing written, no state changed.
  `job.debug(inputs={"assets": df, "owners": df2})` runs on DataFrames of your own,
  with no lake and no connector.
- **What the engineer declares:** `inputs`, `target`, `primary_key`, `load`
  (`"incremental"` filters the input; `{"step": "<input>"}` picks which),
  `parameters` (`self.params` in `transform`, with `run_date`, `run_id`…) and
  `settings`, for any other pipeline-file key (`layer`, `sip`, `state`,
  `schema_evolution`, `timezone`, `catalog`…). `self.spark` is the session.
- **Guardrails:**
  - a class that redefines `run`, `plan`, `spec`, `debug`… fails as soon as it's defined;
  - a class without `transform` can't be created;
  - `transform`'s arguments must be the inputs' names;
  - the result must be a Spark DataFrame, with no duplicated columns and with
    the `primary_key` columns, and must pass `check()`. Otherwise the run stops
    and nothing is written. Don't call `df.write`: the framework writes it.

### Catalog apart from storage: Glue, Unity Catalog (Azure), Iceberg catalogs

The files are the **storage** — written by the engine (DuckDB through pyarrow /
deltalake / pyiceberg, Spark through `df.write`). The **catalog** says the table
exists, where its files are, its columns and partitions — and blendhouse keeps it
through the catalog's own API, never the engine's, so a table written by Spark
today and by DuckDB tomorrow stays one table.

```json
{
  "catalogs": {
    "lake":   {"type": "glue", "region": "us-east-1", "warehouse": "s3://lake/"},
    "azure":  {"type": "unity", "host": "https://adb-….azuredatabricks.net", "catalog_name": "main",
               "warehouse": "abfss://lake@acct.dfs.core.windows.net/", "authentication": {…}},
    "ice":    {"type": "iceberg", "uri": "https://polaris…/api/catalog", "warehouse": "prod", "authentication": {…}}
  },
  "targets": {
    "bronze": {"catalog": "lake", "table": "bronze.incidents", "mode": "append", "partition_by": "load_date"},
    "silver": {"catalog": "lake", "table": "silver.incidents", "format": "delta", "mode": "merge"},
    "gold":   {"catalog": "ice",  "table": "gold.risk", "format": "iceberg", "mode": "overwrite"}
  }
}
```

`catalogs` can live in the pipeline file or in `blendhouse.json` (shared by every
pipeline; credentials through the same `authentication` blocks as the
connectors); `"catalog": "lake"` at the top makes it every target's default.

| | AWS Glue (`glue`) | Unity Catalog (`unity`, Azure Databricks or the open-source server) | Iceberg REST / Glue / Hive / SQL (`iceberg`, via pyiceberg) |
|---|---|---|---|
| **Parquet** | table + columns + partitions (`BatchCreatePartition`; an overwrite drops the gone ones; projection tables need none) | external table; new columns need `"recreate_on_schema_change": true` (drop + create: the files stay, the grants don't); no partition API — prefer Delta | — |
| **Delta** | registered for Athena (`table_type=DELTA`) and Spark (`spark.sql.sources.provider` + `path`); the log holds the schema, Glue's columns follow | external Delta table; the log holds the schema | — |
| **Iceberg** | through pyiceberg's Glue catalog | point an `iceberg` catalog at Unity's Iceberg REST endpoint | create, `union_by_name` schema evolution, append / overwrite / dynamic partition overwrite / merge |

A table the catalog doesn't have is **created** at the target's `path`, else
`{warehouse}/{database}/{table}` (and its database/schema/namespace too).
**Schema evolution** is on by default; `"schema_evolution": false` turns it off
for the whole file, or on one target (a target's own setting wins). Finer
control with `"schema"` on the target:

- `evolve` (default) — the view's new columns join the table (Glue
  `UpdateTable`, Delta's schema merge, Iceberg `union_by_name`); a column the
  view lacks is written as NULL; a value is cast to the table's type when that
  loses nothing (int → bigint, float → double, a wider decimal, an all-NULL
  column to anything). Any other type change fails **before anything is
  written**, naming the column.
- `fixed` (= `"schema_evolution": false`) — the same, but the table never
  changes: a new column in the view fails the run before writing.
- `strict` — any difference fails.
- `overwrite` — with `"mode": "overwrite"`, the table takes the view's schema.

A merge replaces the whole row of each key (columns the view lacks become
NULL). Iceberg on the Spark engine goes through the driver (Arrow → pyiceberg).

### The sip: following rows without slowing the pipeline

A key is followed when the first 8 hex digits of `md5(key)` fall under
`rate` — a SQL filter every engine runs, so **every step, every run, every
pipeline and every engine picks the same keys**: the silver file and the gold
file follow the same rows without talking to each other (give them the same
`rate`). `watch` keys are always followed — a composite key as a list in the key's
order (`["A-1", 3]`) or by column (`{"order_id": "A-1", "line": 3}`), the same
as the text the sip compares, `A-1|3`; `max_rows` caps a run by keeping
the smallest hashes. The cost is one filtered read of each followed view
(kept in the engine meanwhile) and, with `null_keys`, a count of keyless rows.

The key is followed **by name** through the views: `SELECT *`, `t.*` and
renames (`sys_id AS id`) keep it; so does an expression over the key alone
(`CASE WHEN id = '123' THEN 'other' ELSE id END AS id`) — the sip works out
what each followed key became, so `watch: ["123"]` still follows that row and
its `stage_key` reads `other`. A `GROUP BY` (or a `SELECT DISTINCT`
without the key) folds each followed row into its group — one small query over
the view's input learns which. The first table of a view's FROM is the one
followed. A view on the way to a target that loses the key is left out of the
sip with a warning saying what to write (`"keys": {"view": ["column"]}`) —
the run goes on.

Each event: `key` (the key the row started with), `stage`, `position`,
`stage_key` (the key there — the group after a GROUP BY), `event` (`seen`,
`duplicated`, `changed` + `changed` columns, `dropped` + where, `new`,
`grouped`, `null_keys`, `lineage_break`, `sip_error`, `failed`), `n`, `row`
(JSON of the key + the `columns` allow-list, `mask`ed ones hashed — nothing
else leaves the pipeline). Written per run to
`{store}/{pipeline}/run_date=…/run-{run_id}.parquet`, so a `files` / `glue`
connector over the store queries it like any table. The sip never fails a
run: a problem is an event and a warning; a failed run still writes what it
saw, ending with `failed`.

### In Jupyter

```python
from blendhouse.pipeline import notebook
nb = notebook("gold/risk_by_region.json")       # key, sip, parameters, engine from the pipeline file
```

Then each `%%sql` cell runs; one that makes a view prints its rows and what
happened to the followed keys there (`%%blendhouse` is the same magic, for when
another library owns `%%sql`). Running a cell again replaces its view;
nothing is written. `nb.sip` holds every event so far, `nb.view("x")` a view's
rows. The pipeline run reads the same cells.

See `examples/pipeline/` for bronze → silver (inline SQL) and gold (a
notebook), offline.

## Adding your own API wrapper

Any Python object works as long as its methods follow the convention:
required positional args for structural (URL-building) parameters,
`Optional[X] = None` for column filters, and `limit: Optional[int] = None`
last. See the "Adding a new API wrapper" and "Auto-registration" sections
of `CLAUDE.md` for the full contract, including how to plug a new wrapper
into `auto_register()`.

## Development

```bash
pip install -e ".[dev]"
python -m pytest tests/

# Also the tests that start a local Spark (slow; off by default)
BLENDHOUSE_SPARK_TESTS=1 python -m pytest tests/
```

Where things are:

```
blendhouse/
  core.py           DuckAPI: SQL in, push-down, rewrite, DuckDB out
  addresses.py      connector.table / connector.database.table names
  views.py          saved tables          cache.py   the source cache
  kql.py            KQL → SQL             system.py  the blendhouse.* tables
  spark.py          SparkReader
  connectors/
    registry.py     connector name (blendhouse.json) → class
    api/            HTTP APIs: servicenow, insightvm, axonius, sharepoint, nvd, restcountries, airflow
    lake/           files on object storage: glue, blob_storage (+ lakehouse, s3layout: shared plumbing)
    databases/      query engines: sql (SQLAlchemy), adx, athena
    local/          this machine: files, python_source
  common/           what connectors and the engine are built with: pushdown, slicing (pages),
                    retry, progress, logs, kinds (@catalog…), sparkplan (@spark_plan),
                    batches (reading to Parquet on disk), idempotency (resume or restart)
  secrets/          aws (Secrets Manager), azure (Key Vault)
  pipeline/         ingestion jobs, the lake, the sip
  pgserver/         PostgreSQL wire protocol
  semantic/         questions in words
```

The flat names from before the folders (`blendhouse.servicenow`,
`blendhouse.pushdown`, `blendhouse.secrets`…) still import — each is the same
module at its new place (`blendhouse/_moved.py`) — so older scripts and
notebooks keep working; new code imports the new names
(`from blendhouse.connectors.api.servicenow import ServiceNow`, or simply
`from blendhouse import ServiceNow`).

`CLAUDE.md` documents the internal architecture (push-down flow, SQL
rewriting, streaming contract) in more depth — read it before making
changes to `blendhouse/core.py` or adding a new wrapper.
