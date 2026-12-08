"""Keifu ``EtlRecord``s for question lineage: the question's SQL feeds the question.

Keifu (Query Intelligence) parses the SQL, resolves the source tables and columns
against the catalog and emits Process / ColumnProcess. Schema:
``docs/keifu/input-contract-etl.md`` in atlan-query-intelligence-app.
"""

from __future__ import annotations

import uuid
from typing import Any

from pydantic import BaseModel, ConfigDict

from app.api_types import QuestionRecord
from app.qualified_names import question_qn


class _Block(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EtlSource(_Block):
    sql: str
    vendor: str
    databaseVendor: str
    databaseName: str | None = None
    schemaName: str | None = None
    # Parsed identifiers keep their SQL quoting; catalog names don't.
    assetMatchRules: list[str] = ["matchSansQuotes"]


class EtlTarget(_Block):
    targetName: str
    assetTypes: list[str] = ["MetabaseQuestion"]
    assetMatchRules: list[str] = ["matchFullQualifiedName"]


# A question has no columns: the source columns of its whole SELECT map onto it.
_ALL_COLUMNS_ONTO_TARGET = {
    "targetFieldName": "",
    "sourceFieldRefs": [{"select": "all"}],
}


class EtlRecord(_Block):
    schemaVersion: str = "1.0.0"
    id: str
    source: EtlSource
    target: EtlTarget
    fieldMappings: list[dict[str, Any]] = [_ALL_COLUMNS_ONTO_TARGET]


def build_etl_record(
    question: QuestionRecord, connection_qualified_name: str
) -> dict[str, Any] | None:
    """One record per question with SQL on a warehouse Atlan catalogues, else ``None``."""
    engine = question.metabase_source_engine
    if not question.metabase_query or not engine or engine == "h2":
        return None
    target_qn = question_qn(connection_qualified_name, question.id)
    record = EtlRecord(
        id=str(uuid.uuid5(uuid.NAMESPACE_URL, target_qn)),
        source=EtlSource(
            sql=question.metabase_query,
            vendor=engine,
            databaseVendor=engine,
            databaseName=question.metabase_database_name or None,
            schemaName=question.metabase_schema_name or None,
        ),
        target=EtlTarget(targetName=target_qn),
    )
    return record.model_dump(exclude_none=True)
