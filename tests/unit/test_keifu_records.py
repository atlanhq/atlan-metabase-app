"""Keifu record mapping for questions (``app/lineage/keifu_records.py``).

The schema fixture is QI's ``docs/keifu/input-contract-etl.schema.json`` at
atlan-query-intelligence-app 06c96b9d (PR #894).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from app.api_types import QuestionRecord
from app.extracts.process import METABASE_ATLAN_SOURCE_ENGINE_MAP
from app.lineage.keifu_records import build_etl_record

CONN = "default/metabase/1700000000"
SCHEMA = json.loads(
    (
        Path(__file__).parent / "fixtures" / "keifu-input-contract-etl.schema.json"
    ).read_text()
)


def _question(**overrides: Any) -> QuestionRecord:
    raw = {
        "id": 42,
        "name": "Revenue by region",
        "metabase_query": 'SELECT "region", SUM(amount) FROM "sales"."orders" GROUP BY 1',
        "metabase_source_engine": "postgres",
        "metabase_database_name": "analytics",
        "metabase_schema_name": "public",
        **overrides,
    }
    return QuestionRecord.from_dict(raw)


def test_native_question_maps_to_one_record_targeting_the_question():
    record = build_etl_record(_question(), CONN)

    assert record == {
        "schemaVersion": "1.0.0",
        "id": record["id"],
        "source": {
            "sql": 'SELECT "region", SUM(amount) FROM "sales"."orders" GROUP BY 1',
            "vendor": "postgres",
            "databaseVendor": "postgres",
            "databaseName": "analytics",
            "schemaName": "public",
            "assetMatchRules": ["matchSansQuotes"],
        },
        "target": {
            "targetName": f"{CONN}/questions/42",
            "assetTypes": ["MetabaseQuestion"],
            "assetMatchRules": ["matchFullQualifiedName"],
        },
        "fieldMappings": [
            {"targetFieldName": "", "sourceFieldRefs": [{"columns": "all"}]}
        ],
    }
    jsonschema.validate(record, SCHEMA)


def test_record_id_is_stable_per_question():
    assert (
        build_etl_record(_question(), CONN)["id"]
        == build_etl_record(_question(metabase_query="SELECT 1 FROM t"), CONN)["id"]
    )
    assert (
        build_etl_record(_question(), CONN)["id"]
        != build_etl_record(_question(id=43), CONN)["id"]
    )


def test_missing_default_database_and_schema_are_left_out():
    record = build_etl_record(
        _question(metabase_database_name="", metabase_schema_name=None), CONN
    )

    assert "databaseName" not in record["source"]
    assert "schemaName" not in record["source"]
    jsonschema.validate(record, SCHEMA)


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"metabase_query": ""}, id="no-sql"),
        pytest.param({"metabase_source_engine": ""}, id="no-engine"),
        pytest.param({"metabase_source_engine": "h2"}, id="h2-sample-database"),
    ],
)
def test_questions_without_catalogued_sql_get_no_record(overrides):
    assert build_etl_record(_question(**overrides), CONN) is None


@pytest.mark.parametrize(
    "engine, connector",
    [
        ("postgres", "postgres"),
        ("sqlserver", "mssql"),
        ("sparksql", "databricks"),
        ("bigquery-cloud-sdk", "bigquery"),
        ("starburst", "trino"),
    ],
)
def test_metabase_engines_map_to_atlan_connector_names(engine, connector):
    mapped = METABASE_ATLAN_SOURCE_ENGINE_MAP[engine]
    record = build_etl_record(_question(metabase_source_engine=mapped), CONN)

    assert mapped == connector
    assert record["source"]["vendor"] == connector
    assert record["source"]["databaseVendor"] == connector
