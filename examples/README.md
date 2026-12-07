# Examples

| Folder / file | What it shows | Needs |
|---|---|---|
| [`local/`](local/) | Virtualization only: a synthetic "API" + local CSV/JSONL files, joined with SQL | nothing — offline |
| [`semantic/`](semantic/) with `blendhouse.local.json` | Natural-language questions over 5 synthetic security sources | nothing — offline |
| [`semantic/`](semantic/) with `blendhouse.online.json` | The same, with an LLM (catalog drafting + value extraction) and Jev (decisions) | `ANTHROPIC_API_KEY`, `JEV_API_KEY` |
| [`pipeline/`](pipeline/) | Declarative pipelines: bronze → silver (inline SQL) and gold (a notebook), with the sip following hosts through both | nothing — offline |
| [`aws/`](aws/) | A raw pipeline writing to S3 and registering its tables in Glue, with the AWS account declared once | AWS access + a ServiceNow instance |
| [`../blendhouse.example.json`](../blendhouse.example.json) | Reference for every real connector and every `semantic` option | your own credentials — copy it to `blendhouse.json` and edit |

Every config here uses relative paths, resolved against the config file's
own folder, so all commands below work from any directory (paths shown
from the repo root).

## `local/` — virtualization, offline

| File | |
|---|---|
| `blendhouse.local.json` | two services: `python` (→ `synthetic.py`) and `files` (→ `data/`), no table prefix |
| `synthetic.py` | `tables(rows, seed)` → a synthetic `assets` table with real push-down params (`os`, `hostname_ilike`, `risk_gte`) |
| `data/` | `owners.csv`, `alerts.jsonl` — each file is a table |
| `run.py` | `SHOW TABLES` + a 3-source join, with verbose output |

```bash
python examples/local/run.py
```

```python
from blendhouse import DuckAPI

duck = DuckAPI(verbose=True)
duck.auto_register(config_path="examples/local/blendhouse.local.json")
duck.sql("SHOW TABLES")
duck.sql("SELECT a.hostname, o.owner FROM assets a JOIN owners o ON a.ip = o.ip WHERE a.os = 'linux'").df()
```

## `pipeline/` — raw → silver → gold, offline

| File | |
|---|---|
| `blendhouse.pipeline.json` | the connectors (`local/`'s synthetic API and files) and the shared `lake` settings: a folder per layer, `state`, `sip_store`. Silver and gold read the lake by name — `raw.inventory.assets`, `silver.inventory.assets` — never a connector |
| `raw_inventory.json` | raw, a domain of two tables — `assets` from the API, `owners` from the file — each with its own description / load / target / sip (only `domain`, `layer` and `sip` are shared): the sources as they came (`"load": "full"`), appended to `lake/raw/inventory/<table>` with a partition per `_load_date` — the audit columns are added by the runner |
| `silver_inventory.json` | silver, the same domain: each table `SELECT * FROM raw_<table>` merged from what raw loaded since its last run (`"load": "incremental"` — on `_loaded_at`; duplicates per key and the internal columns handled by the runner) — its own schedule |
| `gold_risk.json` + `gold_risk.ipynb` | gold: silver's assets joined to silver's owners, risky hosts per department — the notebook's last `%%sql` query, its `WITH` a step the sip follows |
| `run.py` | `Pipelines(config=…)` and a `domain(...)` per file: raw (every table, then `assets` again), silver (every table, then `assets` again — nothing new), gold, then `web-0001`'s way through them all |
| `python_api.py` | the command line's `plan` / `run` / `sip` through the class: tables, a plan, params, a dry run, results as data, the sip |

```bash
python examples/pipeline/run.py
python -m blendhouse.pipeline plan examples/pipeline/gold_risk.json --config examples/pipeline/blendhouse.pipeline.json
python -m blendhouse.pipeline run examples/pipeline/raw_inventory.json --table owners --config examples/pipeline/blendhouse.pipeline.json
python examples/pipeline/python_api.py        # the same, from Python
```

Everything is written under `examples/pipeline/lake/` (git-ignored), the sip
in `lake/_sip/`.

## `aws/` — a pipeline that writes to S3 and Glue

| File | |
|---|---|
| `blendhouse.aws.json` | the connector (ServiceNow, its secret in Secrets Manager), the Glue catalog and the `lake`: a bucket per layer, `state`, `sip_store`, and `aws` — the account it writes with (`profile`, or `role_arn`, or keys from a secret) |
| `raw_servicenow.json` | the `servicenow` domain in raw: `incident` (incremental on `sys_updated_on`, appended, partitioned by `_load_date`) and `change_request` (full, overwritten, Delta) |
| `run.py` | the plan of each table, or `--run` to write: `Pipelines(config=…).domain(…).run()` |

A template: copy `blendhouse.aws.json` to your own `blendhouse.json` and change the
buckets, the account and the instance. A run writes
`s3://meu-lake-raw/servicenow/incident/_load_date=…/part-….parquet`,
registers `servicenow.incident` in Glue (database created if missing, columns
and partitions kept up to date) and keeps the watermark in
`s3://meu-lake-raw/_blendhouse/state/raw_servicenow_incident.json`.

**Permissions** of the profile / role that writes: on the lake buckets
`s3:ListBucket`, `s3:GetObject`, `s3:PutObject`, `s3:DeleteObject` (overwrite and
merge replace files); in Glue `glue:GetDatabase`, `glue:CreateDatabase`,
`glue:GetTable`, `glue:CreateTable`, `glue:UpdateTable`, `glue:GetPartitions`,
`glue:BatchCreatePartition`, `glue:BatchDeletePartition`; with `role_arn`,
`sts:AssumeRole` on that role.

```bash
pip install "blendhouse[pipeline,aws,delta]"
BLENDHOUSE_CONFIG=blendhouse.json python examples/aws/run.py          # the plan
BLENDHOUSE_CONFIG=blendhouse.json python examples/aws/run.py --run    # every table
```

## `semantic/` — natural-language search

| File | |
|---|---|
| `catalog.yaml` | the hand-written semantic catalog for the 5 sample sources |
| `sample_sources.py` | the 5 synthetic sources (proxy, DNS, firewall, auth, asset inventory); `tables(now=None)` for the `python` connector |
| `evaluation.json` | the 6 MVP questions with their expected answers |
| `demo.py` | answers + scores the 6 questions (fixed clock, so the expected answers always hold) |
| `blendhouse.local.json` | offline: lexical decision engine + rule-based extraction |
| `blendhouse.online.json` | everything declared under `ai_providers`: Jev (TypeSafe's API, with a `jev_openrouter` entry to switch to) and two Claude models (`claude_strong` by default and for catalog drafting, `claude_fast` for extraction); drafts into `generated_catalog.yaml` (git-ignored) |
| `prompts/` | the default system prompts, as files to customize (used by `blendhouse.online.json`) |

### Offline

```bash
python examples/semantic/demo.py
python -m blendhouse.semantic --config examples/semantic/blendhouse.local.json ask "Which machines communicated with 203.0.113.9?"
```

```python
from blendhouse.semantic import ask

result = ask("Which machines communicated with 203.0.113.9?",
             config_path="examples/semantic/blendhouse.local.json")
print(result.report())
result.results
```

`generate-catalog` needs an LLM, so it isn't available with this config
(you get an error saying which block to add) — use the online one.

### Online (LLM + Jev)

```bash
pip install -e ".[semantic,llm]"
export ANTHROPIC_API_KEY=...        # or an "authentication" block in its "ai_providers" entry
export JEV_API_KEY=...              # same; for Jev on OpenRouter instead: OPENROUTER_API_KEY and
                                    # "decision_engine": {"ai_provider": "jev_openrouter"}
```

```bash
python -m blendhouse.semantic --config examples/semantic/blendhouse.online.json jev-check
python -m blendhouse.semantic --config examples/semantic/blendhouse.online.json generate-catalog
python -m blendhouse.semantic --config examples/semantic/blendhouse.online.json -v ask "Which users accessed github in the last 24hrs?"
```

```python
from blendhouse.semantic import ask, generate_catalog, jev_check

CONFIG = "examples/semantic/blendhouse.online.json"

print(jev_check(config_path=CONFIG).ranked())

draft = generate_catalog(config_path=CONFIG)     # → examples/semantic/generated_catalog.yaml
print(draft.summary())                           # compare it with the hand-written catalog.yaml

print(ask("Which users accessed github in the last 24hrs?", config_path=CONFIG, verbose="info").report())
```

Without `catalog_generation.tables`, the draft covers every plain table plus every table
discovered through connector catalogs (Glue, ADX, SQL databases); `include` / `exclude` /
`max_tables` narrow it down (see the main README). Here the sample sources are plain tables.

This config sets `output_path`, so drafts go to their own file instead of
`catalog.yaml` (the hand-written catalog `demo.py` and the tests rely on).
Review it, then point `catalog_path` at it once you trust it. Without
`output_path`, generation maintains `catalog_path` itself: it drafts only
what's new or expired and keeps your hand-written sources and `notes` (see
"Keeping the catalog up to date" in the main README). The keys
never live in the file: without an `authentication` block, the LLM key
comes from `ANTHROPIC_API_KEY` and the Jev key from `JEV_API_KEY`. In a
real setup, use `authentication` blocks pointing at AWS Secrets Manager
or Azure Key Vault, as in `blendhouse.example.json`.

## `blendhouse.example.json` — reference for real connectors

Every connector (SharePoint, InsightVM, SQL databases, ServiceNow Basic +
OAuth2, Axonius, S3/Glue, Azure Blob, ADX with app registration and
managed identity) and a full `semantic` section. Copy it to
`blendhouse.json` at your project root (git-ignored — it may end up holding
secrets), delete what you don't use, fill in the rest.
