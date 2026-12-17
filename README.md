# Metabase Connector

Crawls Collections, Dashboards, Questions, and Question↔Dashboard relationships from a Metabase instance and publishes them to Atlan. Questions with SQL (native, or GUI questions compiled to SQL by Metabase) also get lineage from the upstream tables and columns in the underlying database connector (Snowflake, Postgres, BigQuery, MySQL, …), built by Keifu in the Query Intelligence app.

---

## What it does

1. **Extract** — fetches collections, dashboards, questions (cards), and databases from Metabase's REST API into per-entity JSONL files under `raw/`.
2. **Filter** — applies `include_collections` / `exclude_collections` to drop personal collections and anything outside the selection; cascades to dashboards and questions by collection id.
3. **Detail-fetch** — per-id calls for each filtered dashboard (ordered cards), database (schemas/tables), and question (native SQL string).
4. **Enrich** — joins the streams, stamps each question with its SQL (`metabaseQuery`) and its source database, schema and engine for the lineage records, and emits `BIProcess` records for pinned-card relationships.
5. **Transform** — runs each record through a typed pyatlan asset mapper and writes the final Atlas JSON to `transformed/<TYPENAME>/result-0.json`.
6. **Upload** — `self.upload(UploadInput(...))` ships the `transformed/` tree to object storage; the prefix is handed to the Automation Engine's publish node.
7. **Lineage records** — writes one Keifu record per SQL-backed question (its SQL, dialect and default database/schema, targeting the question) to `lineage-input/`. The DAG's `qi` node (Keifu) resolves them after the asset publish and writes `Process` / `ColumnProcess` to `lineage-output/`, which `lineage-publish` publishes.

### Assets produced

| Asset | Atlan type | QN pattern | Count |
|---|---|---|---|
| Collection | `MetabaseCollection` | `{connection_qn}/collection/{id}` | 1 per non-filtered collection |
| Dashboard | `MetabaseDashboard` | `{connection_qn}/dashboard/{id}` | 1 per dashboard in selected collections |
| Question | `MetabaseQuestion` | `{connection_qn}/question/{id}` | 1 per card in selected collections |
| BI process | `BIProcess` | `{connection_qn}/bi-process/{question_id}/{dashboard_id}` | 1 per pinned card on a dashboard |
| Process / ColumnProcess | `Process` / `ColumnProcess` | `{connection_qn}/process/{hash of question QN}` | Built by Keifu: 1 Process per question with resolved upstream tables, 1 ColumnProcess (upstream columns → question) |

---

## Input

Input is defined in [`contract/app.pkl`](contract/app.pkl) and code-generated into [`app/generated/_input.py`](app/generated/_input.py). To regenerate after editing the pkl:

```
pkl eval -m . --project-dir contract contract/app.pkl
```

### Credential channels

Credentials can arrive on three paths (resolved by [`build_credential_ref`](app/credentials.py)):

| Channel | Field on input | When it is set |
|---|---|---|
| Pkl `CredentialRef` | `metabase_credential` | v3 native marketplace path — the secret store key is resolved at task time via `self.context.resolve_credential_raw`. |
| Legacy GUID | `credential_guid` | Older platform builds — a `CredentialRef` is synthesised from the GUID. |
| Inline | `credentials` (`list[{key,value}]` or `dict`) | Local dev / direct API consumers — passed through as `inline_credentials` to every `@task`. |

Per-task inputs (`FetchInput`, `FilterInput`, `FetchDetailInput`, `ProcessInput`) carry `credential_ref` + `inline_credentials` so each Temporal activity rebuilds its own client.

### `extract_metadata` input fields ([`MetabaseInput`](app/contracts.py))

| Field | Type | Default | Description |
|---|---|---|---|
| `workflow_id` | `str` | `""` | Temporal workflow id. Threaded into output paths. |
| `metabase_credential` | `CredentialRef \| None` | `None` | Pkl-contract credential reference. |
| `credential_guid` | `str` | `""` | Legacy credential GUID. |
| `credentials` | `list[dict] \| dict` | `[]` | Inline credentials (local dev). |
| `extraction_method` | `str` | `"direct"` | Always `"direct"` for Metabase. |
| `agent_json` | `str` | `""` | Reserved for agent-based credential resolution. |
| `connection` | `ConnectionRef` | empty | The Atlan connection assets are written under. |
| `include_collections` | `dict[str, CollectionSelection]` | `{}` | Collection ids to include. Empty = include all non-personal. |
| `exclude_collections` | `dict[str, CollectionSelection]` | `{}` | Collection ids to skip. |
| `output_prefix` | `str` | `""` | Object-store prefix for the `transformed/` upload. |
| `chunk_start` | `int` | `0` | Chunk index threaded into output filenames. |

`output_path` and `processed_data_path` are retired (`sunset` in
[`contract_schema.lock.json`](contract_schema.lock.json)). Every `@task`
creates its own scratch directory and every hand-off travels as a
`FileReference`, so no working directory is passed in. Payloads that still
carry these fields are accepted and the fields are ignored. The same
applies to `output_path` on `MetabaseOutput`.

---

## Output

### `extract_metadata` output fields ([`MetabaseOutput`](app/contracts.py))

| Field | Type | Description |
|---|---|---|
| `transformed_data_prefix` | `str` | Object-store prefix of the uploaded `transformed/` tree. Read by the publish node. |
| `connection_qualified_name` | `str` | Echoed from `input.connection`. Used to scope downstream state buckets. |
| `connection_name` | `str` | Echoed from `input.connection`. Stamped on Keifu's lineage entities. |
| `publish_state_prefix` | `str` | Blue-green publish state prefix derived under `persistent-artifacts/`. |
| `current_state_prefix` | `str` | Current-state cache prefix derived under `argo-artifacts/`. |
| `lineage_publish_state_prefix` | `str` | Lineage-scoped publish state prefix. |
| `lineage_current_state_prefix` | `str` | Lineage-scoped current-state cache prefix. |
| `lineage_input_prefix` | `str` | Prefix of the uploaded Keifu records (`lineage-input/`). Read by the `qi` node. |
| `lineage_output_prefix` | `str` | Prefix Keifu writes `Process` / `ColumnProcess` to. Read by the lineage-publish node. |
| `total_records` | `int` | Total transformed assets across the four typenames. |

---

## Local development

### Prerequisites

- Python 3.11+, [`uv`](https://github.com/astral-sh/uv)
- [`pkl`](https://pkl-lang.org/) — only if you edit `contract/app.pkl` (`brew install pkl`)
- Docker — only for the live e2e harness in `tests/e2e/`

The SDK boots embedded Temporal in-process via `run_dev_combined`, so the Temporal CLI and a Dapr sidecar are **not** required for local dev.

### Setup

```bash
uv sync --all-extras --all-groups
```

### Run

```bash
# Boots the SDK's combined HTTP handler + worker on http://localhost:8000.
# In-process Temporal, in-process backends — no external services required.
uv run python -m app.run_dev
```

### Trigger a run

```bash
# Start an extract_metadata workflow
curl -X POST http://localhost:8000/workflows/v1/start \
  -H "Content-Type: application/json" \
  -d '{
    "workflow_type": "metabase:extract-metadata",
    "credentials": [
      {"key": "host",     "value": "https://your-metabase.example.com"},
      {"key": "port",     "value": "443"},
      {"key": "username", "value": "service-account@example.com"},
      {"key": "password", "value": "<your-password>"}
    ],
    "connection": {
      "attributes": {"name": "metabase-local", "qualified_name": "default/metabase/local"}
    },
    "include_collections": {},
    "exclude_collections": {}
  }'
# → {"success": true, "data": {"workflow_id": "metabase-...", ...}}

# Check result (use workflow_id from the response above)
curl http://localhost:8000/workflows/v1/result/<workflow_id>
```

No Metabase handy? The repo ships an end-to-end harness that spins up `metabase/metabase` in Docker, seeds it, and runs the connector against it — see [`tests/e2e/`](tests/e2e/README.md).

### Tests

```bash
uv run python -m pytest tests/unit -q
```

### Regenerate contract artifacts

```bash
pkl eval -m . --project-dir contract contract/app.pkl
```

Regenerates `atlan.yaml`, `app/generated/_input.py`, `app/generated/manifest.json`, and the workflow + credential configmap JSONs from `contract/app.pkl`. Commit the outputs.

### Container

```bash
docker build --no-cache -t atlan-metabase-app:latest .
```

In production the SDK runtime is invoked via `ATLAN_APP_MODULE=app.connector:MetabaseApp` (set in `atlan.yaml` → `deploy.env`); the image is built from `Dockerfile` by the shared build-and-publish workflow.
