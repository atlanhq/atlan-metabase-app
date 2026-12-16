"""Pure functions mapping typed Metabase records to pyatlan_v9 assets.

Replaces the v2 ``MetabaseTransformer``/YAML/Daft pipeline. Each ``map_*``
function takes a typed record + connection context and returns the
populated pyatlan asset. Sync-stamp metadata (last_sync_*, tenant_id) is
applied via :func:`_apply_sync_metadata` so every mapper carries the same
shape.

All functions are pure: no I/O, no side effects, deterministic. Temporal
may replay them during retries; the activity boundary owns I/O.

Serialization goes through the SDK's ``entity_bytes`` seam (see
:func:`serialize_entity`) under this connector's declared
:data:`ENTITY_ENVELOPE`, emitting the flattened ``{typeName, status,
attributes}`` shape the publish layer reads.
"""

from __future__ import annotations

from typing import Any

import msgspec
from application_sdk.common.asset_serialization import entity_bytes
from application_sdk.common.entity_envelope import EntityEnvelopePolicy, EnvelopeShape
from pyatlan_v9.model.assets import (
    BIProcess,
    MetabaseCollection,
    MetabaseDashboard,
    MetabaseQuestion,
)
from pyatlan_v9.model.assets.metabase_related import (
    RelatedMetabaseCollection,
    RelatedMetabaseDashboard,
    RelatedMetabaseQuestion,
)

from app.api_types import (
    BIProcessLineageRecord,
    CollectionRecord,
    DashboardRecord,
    QuestionRecord,
)

# QN helpers for referenced (not built) assets live in app.qualified_names.
# Aliased to the previous private names so the mapper call sites (and the local
# ``collection_qn`` variables below) stay unchanged.
from app.qualified_names import collection_qn as _collection_qn
from app.qualified_names import dashboard_qn as _dashboard_qn
from app.qualified_names import question_qn as _question_qn

# ---------------------------------------------------------------------------
# Shared sync-stamp helper
# ---------------------------------------------------------------------------


def _apply_sync_metadata(
    asset: Any,
    *,
    connector_name: str,
    connection_name: str,
    workflow_id: str,
    workflow_run_id: str,
    last_sync_run_at_ms: int,
    tenant_id: str,
) -> None:
    """Stamp the sync metadata every Metabase asset carries.

    The publish layer keys cache state off ``last_sync_run`` /
    ``last_sync_workflow_name`` and the connection identity fields, so this
    must be applied uniformly across all four mappers. ``status`` is set on
    the asset because the flattened envelope emits only what the asset holds.
    """
    asset.status = "ACTIVE"
    asset.connector_name = connector_name
    asset.connection_name = connection_name
    asset.last_sync_workflow_name = workflow_id
    asset.last_sync_run = workflow_run_id
    asset.last_sync_run_at = last_sync_run_at_ms
    asset.tenant_id = tenant_id


def _name_or_id(name: str, metabase_id: Any) -> str:
    """Return ``name``, or the Metabase id when ``name`` is blank.

    ``api_types`` defaults a missing Metabase name to ``""``, and the pyatlan
    ``.creator()`` factories reject a blank name, so one unnamed record would
    otherwise fail the whole transform activity.
    """
    return name if name.strip() else str(metabase_id)


# ---------------------------------------------------------------------------
# Mappers — one per Atlan asset type
# ---------------------------------------------------------------------------


def map_collection(
    record: CollectionRecord,
    *,
    connection_qualified_name: str,
    connection_name: str,
    connector_name: str,
    workflow_id: str,
    workflow_run_id: str,
    last_sync_run_at_ms: int,
    tenant_id: str,
) -> MetabaseCollection:
    asset = MetabaseCollection.creator(
        name=_name_or_id(record.name, record.id),
        connection_qualified_name=connection_qualified_name,
        metabase_id=str(record.id),
    )
    if record.description is not None:
        asset.description = record.description
    if record.source_url is not None:
        asset.source_url = record.source_url
    if record.slug is not None:
        asset.metabase_slug = record.slug
    if record.color is not None:
        asset.metabase_color = record.color
    if record.namespace is not None:
        asset.metabase_namespace = record.namespace
    asset.metabase_is_personal_collection = record.is_personal
    _apply_sync_metadata(
        asset,
        connector_name=connector_name,
        connection_name=connection_name,
        workflow_id=workflow_id,
        workflow_run_id=workflow_run_id,
        last_sync_run_at_ms=last_sync_run_at_ms,
        tenant_id=tenant_id,
    )
    return asset


def map_dashboard(
    record: DashboardRecord,
    *,
    connection_qualified_name: str,
    connection_name: str,
    connector_name: str,
    workflow_id: str,
    workflow_run_id: str,
    last_sync_run_at_ms: int,
    tenant_id: str,
) -> MetabaseDashboard:
    asset = MetabaseDashboard.creator(
        name=_name_or_id(record.name, record.id),
        connection_qualified_name=connection_qualified_name,
        metabase_id=str(record.id),
    )
    if record.description is not None:
        asset.description = record.description
    if record.source_url is not None:
        asset.source_url = record.source_url
    if record.certificate_status is not None:
        asset.certificate_status = record.certificate_status
    if record.certificate_status_message is not None:
        asset.certificate_status_message = record.certificate_status_message
    if record.source_created_at is not None:
        asset.source_created_at = record.source_created_at
    if record.source_updated_at is not None:
        asset.source_updated_at = record.source_updated_at
    if record.source_updated_by is not None:
        asset.source_updated_by = record.source_updated_by
    asset.metabase_question_count = record.cards_count
    if record.collection_id is not None:
        collection_qn = _collection_qn(connection_qualified_name, record.collection_id)
        asset.metabase_collection_qualified_name = collection_qn
        if record.collection_name is not None:
            asset.metabase_collection_name = record.collection_name
        asset.metabase_collection = RelatedMetabaseCollection(
            qualified_name=collection_qn
        )
    _apply_sync_metadata(
        asset,
        connector_name=connector_name,
        connection_name=connection_name,
        workflow_id=workflow_id,
        workflow_run_id=workflow_run_id,
        last_sync_run_at_ms=last_sync_run_at_ms,
        tenant_id=tenant_id,
    )
    return asset


def map_question(
    record: QuestionRecord,
    *,
    connection_qualified_name: str,
    connection_name: str,
    connector_name: str,
    workflow_id: str,
    workflow_run_id: str,
    last_sync_run_at_ms: int,
    tenant_id: str,
) -> tuple[MetabaseQuestion, dict[str, Any]]:
    """Build a MetabaseQuestion plus the QI-specific extra attributes.

    Returns ``(asset, extras)``. ``extras`` carries Atlan custom attributes
    the platform's QueryIntelligenceNode reads via JSONPath on
    ``attributes.*``:

    - ``metabaseSourceDatabaseName`` — catalog scope for SQL parsing.
    - ``metabaseSourceSchemaName`` — schema scope for SQL parsing.
    - ``metabaseSourceEngine`` — per-query SQL dialect (snowflake,
      redshift, postgres, h2, …) read via ``vendorKey`` so QI picks the
      right parser. Without this, the contract's ``vendorName = "metabase"``
      falls through to the Oracle default and ``LIMIT n`` syntax explodes.

    None of these fields are in the pyatlan_v9 model, so the transform task
    injects them after :func:`serialize_entity`.
    """
    asset = MetabaseQuestion.creator(
        name=_name_or_id(record.name, record.id),
        connection_qualified_name=connection_qualified_name,
        metabase_id=str(record.id),
    )
    if record.description is not None:
        asset.description = record.description
    if record.source_url is not None:
        asset.source_url = record.source_url
    if record.metabase_query is not None:
        asset.metabase_query = record.metabase_query
    if record.query_type is not None:
        asset.metabase_query_type = record.query_type
    if record.certificate_status is not None:
        asset.certificate_status = record.certificate_status
    if record.certificate_status_message is not None:
        asset.certificate_status_message = record.certificate_status_message
    if record.source_created_at is not None:
        asset.source_created_at = record.source_created_at
    if record.source_updated_at is not None:
        asset.source_updated_at = record.source_updated_at
    if record.source_created_by is not None:
        asset.source_created_by = record.source_created_by
    if record.source_updated_by is not None:
        asset.source_updated_by = record.source_updated_by
    asset.metabase_dashboard_count = record.dashboard_count

    if record.collection_id is not None:
        collection_qn = _collection_qn(connection_qualified_name, record.collection_id)
        asset.metabase_collection_qualified_name = collection_qn
        if record.collection_name is not None:
            asset.metabase_collection_name = record.collection_name
        asset.metabase_collection = RelatedMetabaseCollection(
            qualified_name=collection_qn
        )

    # NOTE: deliberately do NOT populate ``asset.metabase_dashboards``.
    #
    # The publish-app's dependency-ordering layer treats MetabaseQuestion as
    # depending only on MetabaseCollection (the typedef's explicit outgoing
    # edge). Populating ``metabase_dashboards`` here would silently make
    # Question depend on Dashboard too, but the publish ordering still
    # schedules Question (Layer 2) before Dashboard (Layer 3) — at which
    # point Atlas rejects the unresolvable refs with
    # ``ATLAS-404-00-00A: Referenced entity ... not found``.
    #
    # ``metabaseDashboardCount`` (int, already set above) still surfaces
    # the count in the UI, and the question→dashboard tie itself is carried
    # by the BIProcess lineage records this connector emits. Equivalent
    # information, no cyclic publish ordering hazard.

    _apply_sync_metadata(
        asset,
        connector_name=connector_name,
        connection_name=connection_name,
        workflow_id=workflow_id,
        workflow_run_id=workflow_run_id,
        last_sync_run_at_ms=last_sync_run_at_ms,
        tenant_id=tenant_id,
    )
    extras: dict[str, Any] = {}
    if record.metabase_database_name is not None:
        extras["metabaseSourceDatabaseName"] = record.metabase_database_name
    if record.metabase_schema_name is not None:
        extras["metabaseSourceSchemaName"] = record.metabase_schema_name
    if record.metabase_source_engine:
        extras["metabaseSourceEngine"] = record.metabase_source_engine
    return asset, extras


def map_bi_process(
    record: BIProcessLineageRecord,
    *,
    connection_qualified_name: str,
    connection_name: str,
    connector_name: str,
    workflow_id: str,
    workflow_run_id: str,
    last_sync_run_at_ms: int,
    tenant_id: str,
) -> BIProcess:
    # BIProcess.creator requires a non-blank name and non-empty inputs/outputs.
    # process_assets only emits a record for a question on at least one
    # dashboard, so an empty ``dashboard_ids`` is a real defect and is left to
    # fail loudly; a blank question name falls back to its id, as the
    # qualified_names helpers do, rather than failing the whole activity.
    asset = BIProcess.creator(
        name=record.name or str(record.question_id),
        connection_qualified_name=connection_qualified_name,
        inputs=[
            RelatedMetabaseQuestion(
                qualified_name=_question_qn(
                    connection_qualified_name, record.question_id
                )
            )
        ],
        outputs=[
            RelatedMetabaseDashboard(
                qualified_name=_dashboard_qn(connection_qualified_name, did)
            )
            for did in record.dashboard_ids
        ],
        process_id=f"questions_dashboards/{record.question_id}",
    )
    _apply_sync_metadata(
        asset,
        connector_name=connector_name,
        connection_name=connection_name,
        workflow_id=workflow_id,
        workflow_run_id=workflow_run_id,
        last_sync_run_at_ms=last_sync_run_at_ms,
        tenant_id=tenant_id,
    )
    return asset


# ---------------------------------------------------------------------------
# Serialization — through the SDK's entity_bytes seam
# ---------------------------------------------------------------------------

#: This connector's entity envelope. FLATTENED puts every relationship ref in
#: ``attributes`` beside the scalars and emits no ``relationshipAttributes`` key:
#: BIProcess ``inputs``/``outputs`` land where the publish-app's ARS resolver
#: reads them, on one channel only (the ATLAS-400-00-108 guard), and the
#: ``metabaseCollection`` ref travels the same way. It is the SDK default;
#: declared explicitly because the shape is a published contract, not a
#: formatting preference. No ``sql_dialect``: no Metabase asset carries DDL.
ENTITY_ENVELOPE = EntityEnvelopePolicy(shape=EnvelopeShape.FLATTENED)


def serialize_entity(
    asset: Any, extra_attributes: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Encode a pyatlan_v9 asset to the Atlas wire shape the publish layer reads.

    Serialization itself is :func:`entity_bytes` under :data:`ENTITY_ENVELOPE`,
    which owns the dispatch (raising ``UnserializableMapperResultError`` on a
    shape it does not recognise) and strips pyatlan's placeholder ``guid``. No
    ``connection_name`` / ``last_sync``: :func:`_apply_sync_metadata` already
    stamps both on every asset.

    ``extra_attributes`` are Atlan custom attributes pyatlan_v9 does not model
    (see :func:`map_question`); they have no field on the asset, so they are
    merged into ``attributes`` after serialization.
    """
    entity: dict[str, Any] = msgspec.json.decode(
        entity_bytes(asset, entity_type=asset.type_name, envelope=ENTITY_ENVELOPE)
    )
    if extra_attributes:
        entity.setdefault("attributes", {}).update(extra_attributes)
    return entity
