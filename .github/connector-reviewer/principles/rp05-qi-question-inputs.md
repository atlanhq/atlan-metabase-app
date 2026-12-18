---
id: RP05
applies-to: [app, contract]
---
# Each question's Keifu record hands QueryIntelligence its SQL, scope and dialect

Principle: The `qi` node in `contract/app.pkl` runs Keifu on the records in `lineage-input/`,
one per question with SQL on a warehouse Atlan catalogues, built by `build_etl_record` in
`app/lineage/keifu_records.py`. Each record carries the question's SQL, its default database and schema, and a dialect name
QueryIntelligence knows, mapped from the Metabase engine through `METABASE_ATLAN_SOURCE_ENGINE_MAP`.
A missing database or schema is left out rather than sent as an empty string. A question with no
SQL, no engine, or the `h2` engine (Metabase's sample database) gets no record.
QueryIntelligence reads nothing from the question asset.
Why: QueryIntelligence does not fail on a missing or unknown value. It falls back to a default
parser, and a past release lost about half of all SQL lineage because every query was parsed as the
wrong dialect.
Ask:
- Does the diff rename, drop or move a record field, or change the `lineage-input/` prefix or a `qi` node arg, without changing the other side?
- For a new or changed Metabase engine, which dialect name reaches QueryIntelligence, and is an unmapped engine passed through raw?
- Can an empty string reach a record's dialect, database or schema where leaving the field out, or skipping the record, was intended?
Don't flag: manifest and form-key drift, which conformance reports (`K006`, `K019`), and stale
generated files (`K003`, `K004`). Do not flag an engine added to the map with a stated dialect name.
Severity: High when SQL lineage for a supported engine would be dropped or parsed as the wrong
dialect under a green run. Medium for an engine few customers use.
