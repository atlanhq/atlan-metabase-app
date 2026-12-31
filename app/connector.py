"""Metabase v3 connector — single ``run()`` orchestrator.

Architecture mirrors ``atlan-openapi-app``: one ``App`` subclass with one
``async def run()`` override and a flat fan-out of ``@task`` methods.

The platform dispatches Metabase as **one** workflow instance with
extract→publish as nested DAG nodes (not two separate workflow submissions),
so a single entrypoint matches the platform shape exactly. The previous two-``@entrypoint`` shape (extract_metadata,
transform_metadata) is replaced by inline orchestration inside ``run()``.

The ``MetabaseHandler`` (imported below to register it for the SDK)
serves the platform endpoints: ``/workflows/v1/auth``,
``/workflows/v1/check``, ``/workflows/v1/metadata``.
"""

from __future__ import annotations

import os
import shutil
import time
from typing import Any

import msgspec
from application_sdk.app import App, entrypoint, task
from application_sdk.contracts.base import OutputStatus
from application_sdk.contracts.storage import DeclaredFile, UploadInput, UploadRefsInput
from application_sdk.contracts.types import FileReference, StorageTier
from application_sdk.credentials import route_credentials
from application_sdk.observability.logger_adaptor import get_logger

from app.api_types import (
    BIProcessLineageRecord,
    CollectionRecord,
    DashboardRecord,
    QuestionRecord,
)
from app.asset_mapper import (
    map_bi_process,
    map_collection,
    map_dashboard,
    map_question,
    serialize_entity,
)
from app.client import MetabaseApiClient, build_client
from app.contracts import (
    TRANSFORM_ASSET_TYPES,
    CollectResidualsInput,
    CollectResidualsOutput,
    FetchDetailInput,
    FetchInput,
    FetchOutput,
    FilterInput,
    FilterOutput,
    LineageInputTaskInput,
    LineageInputTaskOutput,
    MetabaseInput,
    MetabaseOutput,
    ProcessInput,
    ProcessOutput,
    TransformTaskInput,
    TransformTaskOutput,
)
from app.credentials import parse_metabase_credentials
from app.errors import MetabaseCredentialInputError, MissingTypenameInputError
from app.extracts.collections import fetch_collections_summaries
from app.extracts.dashboards import fetch_dashboards_details, fetch_dashboards_summaries
from app.extracts.databases import fetch_databases_details, fetch_databases_summaries
from app.extracts.filter import (
    build_accepted_collection_ids,
    filter_collections,
    filter_dashboards,
    filter_questions,
)
from app.extracts.process import (
    generate_collections_map,
    generate_databases_map,
    generate_questions_query_map,
    process_assets,
)
from app.extracts.questions import fetch_question_queries, fetch_questions_summaries
from app.handler import MetabaseHandler  # noqa: F401 — registers handler
from app.lineage.keifu_records import build_etl_record
from app.paths import (
    processed_file,
    raw_file,
    task_scratch_dir,
    transformed_file,
    transformed_leaf,
)
from app.residuals import RESIDUAL_DIR, RESIDUAL_FAILURES_FILE, residual_ref
from app.utils import iter_jsonl, read_jsonl, write_jsonl

logger = get_logger(__name__)


def _ref(local_path: str) -> FileReference:
    return FileReference(local_path=local_path, tier=StorageTier.RETAINED)


def _copy_file(src: str, dst: str) -> None:
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copyfile(src, dst)


def _map_one_record(
    typename: str, raw: dict[str, Any], ctx: dict[str, Any]
) -> bytes | None:
    """Dispatch a raw record through the right typed mapper and serialize it.

    Returns ``None`` only when ``typename`` is unrecognized — callers log
    and skip. Per-record exceptions bubble up so a single bad record fails
    the activity loudly rather than silently dropping data.
    """
    if typename == "METABASECOLLECTION":
        return serialize_entity(map_collection(CollectionRecord.from_dict(raw), **ctx))
    if typename == "METABASEDASHBOARD":
        return serialize_entity(map_dashboard(DashboardRecord.from_dict(raw), **ctx))
    if typename == "METABASEQUESTION":
        return serialize_entity(map_question(QuestionRecord.from_dict(raw), **ctx))
    if typename == "BIPROCESS":
        return serialize_entity(
            map_bi_process(BIProcessLineageRecord.from_dict(raw), **ctx)
        )
    logger.warning("transform_data: unknown typename=%s; skipping record", typename)
    return None


def _write_transformed_records(
    out_file: str, records: list[dict[str, Any]], typename: str, ctx: dict[str, Any]
) -> int:
    """Map + write one typename's records to Atlas JSON (sync helper).

    Both the per-record mapper dispatch and the file write are synchronous
    and scale with tenant record count, so ``transform_data`` offloads this
    whole pass via ``self.run_in_thread`` instead of blocking the event loop
    for the duration of the write.
    """
    count = 0
    with open(out_file, "wb") as fh:
        for raw in records:
            line = _map_one_record(typename, raw, ctx)
            if line is None:
                continue
            fh.write(line + b"\n")
            count += 1
    return count


def _write_lineage_input(
    out_file: str, questions_file: str | None, connection_qualified_name: str
) -> int:
    """Build one Keifu record per eligible question and write them as NDJSON.

    Streams: each question is read, turned into its record and written before
    the next is read, so memory stays bounded by one question however large
    the catalog or its SQL.
    """
    os.makedirs(os.path.dirname(out_file), exist_ok=True)
    count = 0
    with open(out_file, "wb") as fh:
        for raw in iter_jsonl(questions_file):
            record = build_etl_record(
                QuestionRecord.from_dict(raw), connection_qualified_name
            )
            if record is None:
                continue
            fh.write(msgspec.json.encode(record) + b"\n")
            count += 1
    return count


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------


class MetabaseApp(App):
    """Metabase connector — extracts collections, dashboards, questions and
    databases via the REST API, then transforms them into Atlas JSON.

    Single ``run()`` orchestrator. ``run()`` dispatches every step as a
    ``@task`` (Temporal activity), so each step has its own retry policy,
    heartbeat, and timeout. Credentials are resolved once and threaded
    through every task input.
    """

    # Preflight gate posture. Hard: the checks are trusted to block real runs, so a
    # NOT_READY verdict aborts the workflow instead of only being reported.
    preflight_gate_mode = "hard"

    name = "metabase"
    passthrough_modules = {"app.lineage"}

    # ------------------------------------------------------------------
    # Client + credential resolution
    # ------------------------------------------------------------------
    # NOTE: We intentionally do NOT cache the client in ``app_state``. Each
    # @task is dispatched as its own Temporal activity, so ``app_state`` only
    # spans a single activity execution — there is no cross-activity reuse to
    # be had. Building per-task is simple, deterministic, and avoids the
    # ``AppContextError`` raised when ``get_app_state`` is invoked outside the
    # activity context.

    async def _build_client(self, input: Any) -> MetabaseApiClient:
        """Build a Metabase client from the credential ref or inline creds.

        Resolves credentials via the SDK typed pathway:

        - ``input.credential_ref`` (``CredentialRef``) — pulled from secret
          store via ``self.context.resolve_credential_raw``.
        - ``input.inline_credentials`` — local-dev fallback.

        Raises:
            ValueError: When both fields are absent or empty.
        """
        cred_ref = getattr(input, "credential_ref", None)
        inline = getattr(input, "inline_credentials", {}) or {}
        if cred_ref is None and not inline:
            raise MetabaseCredentialInputError(
                message="_build_client: no credential_ref or inline_credentials",
                field="credentials",
            )
        # One call for both paths: the ref resolves from the secret store, and
        # the flat dotted-key inline dict expands to the same nested shape.
        raw_creds = await self.context.resolve_credential_raw_or_inline(
            cred_ref, inline
        )

        credential = parse_metabase_credentials(raw_creds)
        return await build_client(credential)

    # ------------------------------------------------------------------
    # EXTRACTION @tasks
    # ------------------------------------------------------------------

    @task(timeout_seconds=600)
    async def extract_collections(self, input: FetchInput) -> FetchOutput:
        """Fetch all collections → ``raw/collections/result-0.json``."""
        client = await self._build_client(input)
        scratch = task_scratch_dir("extract-collections", self.run_scratch_dir)
        records = await fetch_collections_summaries(client, scratch)
        out = raw_file(scratch, "collections")
        await self.run_in_thread(write_jsonl, out, records)
        logger.info("extract_collections: wrote %d records", len(records))
        return FetchOutput(
            typename="collections",
            record_count=len(records),
            output_file=_ref(out),
            residual_file=residual_ref(scratch),
        )

    @task(timeout_seconds=600)
    async def extract_dashboards(self, input: FetchInput) -> FetchOutput:
        """Fetch dashboard summaries → ``raw/dashboards/result-0.json``."""
        client = await self._build_client(input)
        scratch = task_scratch_dir("extract-dashboards", self.run_scratch_dir)
        records = await fetch_dashboards_summaries(client, scratch)
        out = raw_file(scratch, "dashboards")
        await self.run_in_thread(write_jsonl, out, records)
        logger.info("extract_dashboards: wrote %d records", len(records))
        return FetchOutput(
            typename="dashboards",
            record_count=len(records),
            output_file=_ref(out),
            residual_file=residual_ref(scratch),
        )

    @task(timeout_seconds=600)
    async def extract_questions(self, input: FetchInput) -> FetchOutput:
        """Fetch question (card) summaries → ``raw/questions/result-0.json``."""
        client = await self._build_client(input)
        scratch = task_scratch_dir("extract-questions", self.run_scratch_dir)
        records = await fetch_questions_summaries(client, scratch)
        out = raw_file(scratch, "questions")
        await self.run_in_thread(write_jsonl, out, records)
        logger.info("extract_questions: wrote %d records", len(records))
        return FetchOutput(
            typename="questions",
            record_count=len(records),
            output_file=_ref(out),
            residual_file=residual_ref(scratch),
        )

    @task(timeout_seconds=600)
    async def extract_databases(self, input: FetchInput) -> FetchOutput:
        """Fetch database summaries → ``raw/databases/result-0.json``."""
        client = await self._build_client(input)
        scratch = task_scratch_dir("extract-databases", self.run_scratch_dir)
        records = await fetch_databases_summaries(client, scratch)
        out = raw_file(scratch, "databases")
        await self.run_in_thread(write_jsonl, out, records)
        logger.info("extract_databases: wrote %d records", len(records))
        return FetchOutput(
            typename="databases",
            record_count=len(records),
            output_file=_ref(out),
            residual_file=residual_ref(scratch),
        )

    @task(timeout_seconds=600)
    async def filter_data(self, input: FilterInput) -> FilterOutput:
        """Apply include/exclude filters to the four raw files."""
        raw_collections = await self.run_in_thread(
            read_jsonl,
            input.collections_file.local_path if input.collections_file else "",
        )
        raw_dashboards = await self.run_in_thread(
            read_jsonl,
            input.dashboards_file.local_path if input.dashboards_file else "",
        )
        raw_questions = await self.run_in_thread(
            read_jsonl, input.questions_file.local_path if input.questions_file else ""
        )
        raw_databases = await self.run_in_thread(
            read_jsonl, input.databases_file.local_path if input.databases_file else ""
        )

        logger.info(
            "filter_data: include=%s, exclude=%s",
            input.include_collections,
            input.exclude_collections,
        )

        filtered_collections = filter_collections(
            raw_collections,
            include_collections=input.include_collections,
            exclude_collections=input.exclude_collections,
        )
        accepted_ids = build_accepted_collection_ids(filtered_collections)
        filtered_dashboards = filter_dashboards(raw_dashboards, accepted_ids)
        filtered_questions = filter_questions(raw_questions, accepted_ids)

        scratch = task_scratch_dir("filter-data", self.run_scratch_dir)
        c_out = raw_file(scratch, "collections_filtered")
        d_out = raw_file(scratch, "dashboards_filtered")
        q_out = raw_file(scratch, "questions_filtered")
        db_out = raw_file(scratch, "databases_filtered")

        await self.run_in_thread(write_jsonl, c_out, filtered_collections)
        await self.run_in_thread(write_jsonl, d_out, filtered_dashboards)
        await self.run_in_thread(write_jsonl, q_out, filtered_questions)
        # Databases pass through unfiltered (matches v2).
        await self.run_in_thread(write_jsonl, db_out, raw_databases)

        total = (
            len(filtered_collections)
            + len(filtered_dashboards)
            + len(filtered_questions)
            + len(raw_databases)
        )
        logger.info(
            "filter_data: collections=%d, dashboards=%d, questions=%d, databases=%d",
            len(filtered_collections),
            len(filtered_dashboards),
            len(filtered_questions),
            len(raw_databases),
        )

        return FilterOutput(
            collections_filtered_file=_ref(c_out),
            dashboards_filtered_file=_ref(d_out),
            questions_filtered_file=_ref(q_out),
            databases_filtered_file=_ref(db_out),
            total_records=total,
        )

    @task(
        timeout_seconds=3600, heartbeat_timeout_seconds=120, auto_heartbeat_seconds=30
    )
    async def extract_individual_dashboards(
        self, input: FetchDetailInput
    ) -> FetchOutput:
        """Fetch per-dashboard detail (incl. ``ordered_cards``)."""
        client = await self._build_client(input)
        filtered_dashboards = await self.run_in_thread(
            read_jsonl, input.source_file.local_path if input.source_file else ""
        )
        logger.info(
            "extract_individual_dashboards: fetching detail for %d dashboards",
            len(filtered_dashboards),
        )
        scratch = task_scratch_dir(
            "extract-individual-dashboards", self.run_scratch_dir
        )
        records = await fetch_dashboards_details(client, filtered_dashboards, scratch)
        out = raw_file(scratch, "dashboard_details")
        await self.run_in_thread(write_jsonl, out, records)
        logger.info("extract_individual_dashboards: wrote %d records", len(records))
        return FetchOutput(
            typename="dashboard_details",
            record_count=len(records),
            output_file=_ref(out),
            residual_file=residual_ref(scratch),
        )

    @task(
        timeout_seconds=3600, heartbeat_timeout_seconds=120, auto_heartbeat_seconds=30
    )
    async def extract_individual_databases(
        self, input: FetchDetailInput
    ) -> FetchOutput:
        """Fetch per-database schema/table metadata."""
        client = await self._build_client(input)
        databases = await self.run_in_thread(
            read_jsonl, input.source_file.local_path if input.source_file else ""
        )
        logger.info(
            "extract_individual_databases: fetching metadata for %d databases",
            len(databases),
        )
        scratch = task_scratch_dir("extract-individual-databases", self.run_scratch_dir)
        records = await fetch_databases_details(client, databases, scratch)
        out = raw_file(scratch, "database_metadata")
        await self.run_in_thread(write_jsonl, out, records)
        logger.info("extract_individual_databases: wrote %d records", len(records))
        return FetchOutput(
            typename="database_metadata",
            record_count=len(records),
            output_file=_ref(out),
            residual_file=residual_ref(scratch),
        )

    @task(
        timeout_seconds=3600, heartbeat_timeout_seconds=120, auto_heartbeat_seconds=30
    )
    async def fetch_question_queries_activity(
        self, input: FetchDetailInput
    ) -> FetchOutput:
        """Fetch the native SQL string for each filtered question."""
        client = await self._build_client(input)
        questions = await self.run_in_thread(
            read_jsonl, input.source_file.local_path if input.source_file else ""
        )
        logger.info(
            "fetch_question_queries_activity: fetching queries for %d questions",
            len(questions),
        )
        scratch = task_scratch_dir("fetch-question-queries", self.run_scratch_dir)
        records = await fetch_question_queries(client, questions, scratch)
        out = raw_file(scratch, "question_queries")
        await self.run_in_thread(write_jsonl, out, records)
        logger.info("fetch_question_queries_activity: wrote %d records", len(records))
        return FetchOutput(
            typename="question_queries",
            record_count=len(records),
            output_file=_ref(out),
            residual_file=residual_ref(scratch),
        )

    @task(timeout_seconds=1800)
    async def process_metabaseprocess(self, input: ProcessInput) -> ProcessOutput:
        """Enrich filtered records into the four ``processed/*`` JSONL outputs."""
        filtered_collections = await self.run_in_thread(
            read_jsonl,
            input.collections_filtered_file.local_path
            if input.collections_filtered_file
            else "",
        )
        database_details = await self.run_in_thread(
            read_jsonl,
            input.databases_filtered_file.local_path
            if input.databases_filtered_file
            else "",
        )
        question_queries = await self.run_in_thread(
            read_jsonl,
            input.question_queries_file.local_path
            if input.question_queries_file
            else "",
        )
        dashboard_details = await self.run_in_thread(
            read_jsonl,
            input.dashboard_details_file.local_path
            if input.dashboard_details_file
            else "",
        )
        filtered_questions = await self.run_in_thread(
            read_jsonl,
            input.questions_filtered_file.local_path
            if input.questions_filtered_file
            else "",
        )

        # Resolve metabase_host via the same credential path every other
        # @task uses. The host is needed for sourceURL fields on enriched
        # assets; threading it as a separate field would diverge from the
        # CredentialRef pipeline.
        client = await self._build_client(input)
        metabase_host = client.host or ""
        if not metabase_host:
            logger.warning(
                "process_metabaseprocess: metabase_host is empty; sourceURL "
                "fields will be empty"
            )

        collections_map = generate_collections_map(filtered_collections, metabase_host)
        databases_map = generate_databases_map(database_details, metabase_host)
        questions_query_map = generate_questions_query_map(question_queries)

        (
            enriched_dashboards,
            enriched_questions,
            questions_dashboards_lineage,
        ) = process_assets(
            collections_map=collections_map,
            databases_map=databases_map,
            questions_query_map=questions_query_map,
            dashboard_details=dashboard_details,
            filtered_questions=filtered_questions,
            metabase_host=metabase_host,
            connection_qualified_name=input.connection_qualified_name,
        )

        scratch = task_scratch_dir("process-metabaseprocess", self.run_scratch_dir)
        c_out = processed_file(scratch, "collections")
        d_out = processed_file(scratch, "dashboards")
        q_out = processed_file(scratch, "questions")
        qd_out = processed_file(scratch, "questions_dashboards")

        await self.run_in_thread(write_jsonl, c_out, filtered_collections)
        await self.run_in_thread(write_jsonl, d_out, enriched_dashboards)
        await self.run_in_thread(write_jsonl, q_out, enriched_questions)
        await self.run_in_thread(write_jsonl, qd_out, questions_dashboards_lineage)

        total = (
            len(filtered_collections)
            + len(enriched_dashboards)
            + len(enriched_questions)
            + len(questions_dashboards_lineage)
        )
        logger.info(
            "process_metabaseprocess: collections=%d, dashboards=%d, "
            "questions=%d, questions_dashboards=%d",
            len(filtered_collections),
            len(enriched_dashboards),
            len(enriched_questions),
            len(questions_dashboards_lineage),
        )

        return ProcessOutput(
            collections_processed_file=_ref(c_out),
            dashboards_processed_file=_ref(d_out),
            questions_processed_file=_ref(q_out),
            questions_dashboards_processed_file=_ref(qd_out),
            total_records=total,
        )

    @task(timeout_seconds=600)
    async def collect_residuals(
        self, input: CollectResidualsInput
    ) -> CollectResidualsOutput:
        """Gather the tasks' tolerated-failure files into one ``residual/`` tree.

        Each file was written on the pod of the task that tolerated the
        failure and arrives here as that task's reference, materialised on
        this pod by the interceptor. Laid out as
        ``residual/<producer>/failures.jsonl`` so every producer keeps its
        own file. The returned directory reference is what the entrypoint
        uploads — the same stage-then-upload shape as
        ``build_lineage_input``.
        """
        if not input.residual_files:
            return CollectResidualsOutput()
        residual_dir = os.path.join(
            task_scratch_dir("collect-residuals", self.run_scratch_dir), RESIDUAL_DIR
        )
        for producer, ref in sorted(input.residual_files.items()):
            await self.run_in_thread(
                _copy_file,
                ref.local_path or "",
                os.path.join(residual_dir, producer, RESIDUAL_FAILURES_FILE),
            )
        return CollectResidualsOutput(
            residual_dir=FileReference.from_local(
                residual_dir, tier=StorageTier.RETAINED
            )
        )

    # ------------------------------------------------------------------
    # TRANSFORM @task — called once per asset typename from run()
    # ------------------------------------------------------------------
    # SQL lineage (Process / ColumnProcess) is NOT produced here: Keifu builds
    # it downstream from the records ``build_lineage_input`` writes. See the
    # ``extraNodes`` block in ``contract/app.pkl``.

    @task(timeout_seconds=1800)
    async def transform_data(self, input: TransformTaskInput) -> TransformTaskOutput:
        """Transform processed JSONL data into Atlas JSON for one asset typename.

        Reads the enriched records through ``input.processed_file`` — the
        reference ``process_metabaseprocess`` returned — runs each one
        through a typed pyatlan_v9 asset mapper, writes the serialized
        entities to ``<scratch>/transformed/<typename>/result-<chunk>``
        in this task's own scratch directory, and hands that tree back as a ``FileReference`` for the
        entrypoint to publish.

        Asset-mapper migration: this used to consume YAML + Daft via
        ``MetabaseTransformer``. The new path is pure Python — each
        ``app/asset_mapper.py`` function is type-checked end-to-end, so
        attribute drift (the v2 BIProcess.name failure mode) is now a
        compile-time error.
        """
        typename = (input.typename or "").upper()
        if not typename:
            raise MissingTypenameInputError(
                message="transform_data: 'typename' is required",
                field="typename",
            )
        # Read through the reference the producer handed us, not a path
        # rebuilt from a shared directory. process_metabaseprocess runs as its own
        # activity, so its `processed/` tree lives on that activity's pod;
        # rebuilding the path here found an empty directory — and returned
        # zero records under a SUCCESS status — whenever the two activities
        # landed on different pods.
        input_file = (
            input.processed_file.local_path if input.processed_file else ""
        ) or ""

        logger.info("transform_data: typename=%s, input_file=%s", typename, input_file)

        records = await self.run_in_thread(read_jsonl, input_file) if input_file else []
        if not records:
            logger.info("transform_data: no records found for %s", typename)
            return TransformTaskOutput(typename=typename, record_count=0)

        out_file = transformed_file(
            task_scratch_dir("transform-data", self.run_scratch_dir),
            typename,
            input.chunk_start,
        )
        os.makedirs(os.path.dirname(out_file), exist_ok=True)

        ctx = dict(
            connection_qualified_name=input.connection_qualified_name,
            connection_name=input.connection_name,
            connector_name="metabase",
            workflow_id=input.workflow_id,
            workflow_run_id=input.workflow_id,
            last_sync_run_at_ms=int(time.time() * 1000),
            tenant_id="default",
        )

        count = await self.run_in_thread(
            _write_transformed_records, out_file, records, typename, ctx
        )

        logger.info("transform_data complete: typename=%s, records=%d", typename, count)
        # Declare the FILE this task wrote, not the directory it sits in. The
        # interceptor persists the reference on task completion, which is what
        # lets the entrypoint assemble the published `transformed/` prefix
        # without needing this pod's disk.
        #
        # A directory reference would over-declare: `transformed/<typename>/`
        # accumulates every chunk that ran on this pod, so the ref would claim
        # files this invocation did not produce. It also reads as a prefix
        # rather than an object, which is not something a HEAD can confirm —
        # and `App.upload_refs` checks its delivery back against exactly these
        # references before handing the prefix downstream.
        return TransformTaskOutput(
            typename=typename,
            record_count=count,
            output_file=FileReference.from_local(out_file, tier=StorageTier.RETAINED),
        )

    @task(timeout_seconds=1800)
    async def build_lineage_input(
        self, input: LineageInputTaskInput
    ) -> LineageInputTaskOutput:
        """Write one Keifu record per SQL-backed question to ``lineage-input/``."""
        lineage_dir = os.path.join(
            task_scratch_dir("lineage-input", self.run_scratch_dir), "lineage-input"
        )
        count = await self.run_in_thread(
            _write_lineage_input,
            os.path.join(lineage_dir, "chunk-0.json"),
            input.questions_processed_file.local_path
            if input.questions_processed_file
            else None,
            input.connection_qualified_name,
        )
        logger.info("build_lineage_input: wrote %d records", count)
        return LineageInputTaskOutput(
            lineage_input=FileReference.from_local(
                lineage_dir, tier=StorageTier.RETAINED
            ),
            record_count=count,
        )

    # ==================================================================
    # @entrypoint
    # ==================================================================

    @entrypoint
    async def extract_metadata(  # type: ignore[override]
        self, input: MetabaseInput
    ) -> MetabaseOutput:
        """End-to-end Metabase metadata extraction + transform.

        Orchestration:
          1. (No shared output path: each @task makes its own scratch dir)
          2. Resolve credential routing (CredentialRef vs inline)
          3. Extract: collections, dashboards, questions, databases
          4. Filter: apply include/exclude (collection-level; cascades to
             dashboards/questions; databases pass through)
          5. Detail fetch: per-dashboard, per-database, per-question SQL
          6. Enrich: inject sourceURL, source DB/schema, BIProcess records
          7. Transform: fan out across the 4 owned asset typenames
          8. Deliver the ``transformed/`` declaration to one object-store
             prefix via ``App.upload_refs`` (verified against the refs the
             transform tasks returned)
          9. Write and upload the Keifu ``lineage-input/`` records
         10. Return MetabaseOutput
        """
        # Resolve credentials ONCE and thread through every @task input.
        cred_ref, inline_creds = route_credentials(input)

        fetch_input = FetchInput(
            credential_ref=cred_ref,
            inline_credentials=inline_creds,
        )

        # --- 3. Extract -------------------------------------------------
        collections = await self.extract_collections(fetch_input)
        dashboards = await self.extract_dashboards(fetch_input)
        questions = await self.extract_questions(fetch_input)
        databases = await self.extract_databases(fetch_input)

        # --- 4. Filter --------------------------------------------------
        filtered = await self.filter_data(
            FilterInput(
                include_collections=input.include_collections,
                exclude_collections=input.exclude_collections,
                collections_file=collections.output_file,
                dashboards_file=dashboards.output_file,
                questions_file=questions.output_file,
                databases_file=databases.output_file,
                credential_ref=cred_ref,
                inline_credentials=inline_creds,
            )
        )

        # --- 5. Detail fetch -------------------------------------------
        dashboard_details = await self.extract_individual_dashboards(
            FetchDetailInput(
                source_file=filtered.dashboards_filtered_file,
                credential_ref=cred_ref,
                inline_credentials=inline_creds,
            )
        )
        # extract_individual_databases is run for parity with the v2
        # marketplace-scripts pipeline (and to keep ``raw/database_metadata/``
        # available in the artifact bundle for diagnostics). Its result file
        # is not consumed downstream — Keifu resolves source tables against
        # Atlan-known assets directly, not against
        # raw Metabase database metadata. Its result is kept only for the
        # failures it tolerated (fanned in with the others below).
        database_details = await self.extract_individual_databases(
            FetchDetailInput(
                source_file=filtered.databases_filtered_file,
                credential_ref=cred_ref,
                inline_credentials=inline_creds,
            )
        )
        question_queries = await self.fetch_question_queries_activity(
            FetchDetailInput(
                source_file=filtered.questions_filtered_file,
                credential_ref=cred_ref,
                inline_credentials=inline_creds,
            )
        )

        # --- 6. Enrich --------------------------------------------------
        # The returned ProcessOutput is load-bearing, not informational: its
        # four `*_processed_file` references are what transform_data reads.
        # This result used to be discarded and transform_data rebuilt the
        # path from processed_data_path instead, which only worked while
        # every activity happened to share one pod's filesystem.
        processed = await self.process_metabaseprocess(
            ProcessInput(
                collections_filtered_file=filtered.collections_filtered_file,
                databases_filtered_file=filtered.databases_filtered_file,
                question_queries_file=question_queries.output_file,
                dashboard_details_file=dashboard_details.output_file,
                questions_filtered_file=filtered.questions_filtered_file,
                credential_ref=cred_ref,
                inline_credentials=inline_creds,
                connection_qualified_name=input.connection.attributes.qualified_name,
            )
        )

        # --- 7. Transform (fan-out) ------------------------------------
        connection_qn = input.connection.attributes.qualified_name
        connection_name = input.connection.attributes.name
        # Each typename reads the enriched file its own producer wrote.
        processed_by_typename: dict[str, FileReference | None] = {
            "METABASECOLLECTION": processed.collections_processed_file,
            "METABASEDASHBOARD": processed.dashboards_processed_file,
            "METABASEQUESTION": processed.questions_processed_file,
            "BIPROCESS": processed.questions_dashboards_processed_file,
        }
        total_transformed = 0
        transformed_refs: list[tuple[str, FileReference]] = []
        for typename in TRANSFORM_ASSET_TYPES:
            stats = await self.transform_data(
                TransformTaskInput(
                    workflow_id=input.workflow_id,
                    processed_file=processed_by_typename.get(typename),
                    connection_qualified_name=connection_qn,
                    connection_name=connection_name,
                    typename=typename,
                    chunk_start=input.chunk_start,
                )
            )
            total_transformed += stats.record_count
            if stats.output_file is not None and stats.record_count:
                # ``stats.typename`` rather than the loop variable: the task
                # normalises the typename before choosing its output directory,
                # so the producer's value is the one that matches the key the
                # fan-in below labels the ref with.
                transformed_refs.append((stats.typename, stats.output_file))

        # --- 8. Deliver transformed/ tree ------------------------------
        # ``App.upload_refs`` is the SDK's fan-in task (application-sdk
        # #3700 / FND-1790). It takes the declaration the transform
        # activities returned and lands every ref under one destination
        # prefix *by reference*, so PublishNode still receives a single
        # tree. This used to be a hand-rolled ``self.upload(...)`` loop
        # here; the framework task is the same shape with the correctness
        # rules made non-optional rather than remembered:
        #
        #   * every file uploaded with ``raise_on_empty=True`` — a
        #     typename that transformed records but contributed zero
        #     objects is a hole in the published tree, not a quiet day;
        #   * an empty declaration comes back as an **empty prefix**,
        #     never one naming an empty tree — PublishNode diffs the
        #     tenant against this prefix, so present-but-empty publishes
        #     as "delete everything";
        #   * new here: the delivered tree is verified back against the
        #     declaration before the prefix is returned, so a partial
        #     delivery raises ``StorageHandoffIncompleteError`` instead of
        #     being handed on as a short prefix nobody can distinguish
        #     from a small run.
        #
        # What it does not do is scan a local ``transformed/`` directory.
        # That tree is written by the transform activities, each in its own
        # scratch directory on whichever pod it ran on — this one holds none
        # of it.
        #
        # The label is the full ``<TYPENAME>/result-<chunk>.json`` leaf, from
        # the same ``transformed_leaf`` the producing task wrote to, so the
        # delivered key equals the local key and PublishNode sees the tree it
        # has always seen. Naming it explicitly is required: the SDK refuses
        # to guess a leaf, because a rule that recovers the typename segment
        # from four refs and flattens it from one reshapes the tree on
        # exactly the small runs nobody inspects.
        delivered = await self.upload_refs(
            UploadRefsInput(
                files=[
                    DeclaredFile(
                        ref=ref, label=transformed_leaf(typename, input.chunk_start)
                    )
                    for typename, ref in transformed_refs
                ],
                prefix=(
                    f"artifacts/apps/metabase/workflows/{input.workflow_id}/"
                    f"{self.run_id}/transformed"
                ),
                tier=StorageTier.RETAINED,
            )
        )
        transformed_data_prefix = delivered.prefix

        # Deliver residual/ (tolerated-failure records — see app/residuals.py).
        # Each file was written on the pod of the task that tolerated the
        # failure, so it arrives as that task's `residual_file` reference,
        # never by scanning this pod's disk. Scanning found only the failures
        # of tasks that happened to run here, so a fanned-out run could lose
        # them and report SUCCESS over a gap. collect_residuals gathers the
        # references into one tree and the upload makes it durable, the same
        # stage-then-upload shape build_lineage_input uses. Absent when nothing
        # was tolerated.
        residual_files = {
            out.typename: out.residual_file
            for out in (
                collections,
                dashboards,
                questions,
                databases,
                dashboard_details,
                database_details,
                question_queries,
            )
            if out.residual_file is not None
        }
        residual_failures = None
        if residual_files:
            collected = await self.collect_residuals(
                CollectResidualsInput(residual_files=residual_files)
            )
            if collected.residual_dir is not None:
                residual_upload = await self.upload(
                    UploadInput(
                        ref=collected.residual_dir,
                        local_path=collected.residual_dir.local_path or "",
                        tier=StorageTier.RETAINED,
                        # Failures were recorded, so an empty upload means
                        # the evidence never reached the store.
                        raise_on_empty=True,
                    )
                )
                residual_failures = residual_upload.ref

        # --- 9. Keifu lineage-input/ ------------------------------------
        # Uploaded even when empty: Keifu then emits nothing and the lineage
        # publish retires lineage of questions that lost their SQL.
        run_prefix = (
            f"artifacts/apps/metabase/workflows/{input.workflow_id}/{self.run_id}"
        )
        lineage = await self.build_lineage_input(
            LineageInputTaskInput(
                questions_processed_file=processed.questions_processed_file,
                connection_qualified_name=connection_qn,
            )
        )
        lineage_input_prefix = f"{run_prefix}/lineage-input"
        if lineage.lineage_input is not None:
            await self.upload(
                UploadInput(
                    ref=lineage.lineage_input,
                    local_path=lineage.lineage_input.local_path or "",
                    storage_path=lineage_input_prefix,
                    tier=StorageTier.RETAINED,
                )
            )
        publish_state_prefix = (
            f"persistent-artifacts/apps/atlan-publish-app/state/"
            f"{connection_qn}/publish-state"
        )
        current_state_prefix = f"argo-artifacts/{connection_qn}/current-state"
        lineage_publish_state_prefix = (
            f"persistent-artifacts/apps/atlan-publish-app/state/"
            f"{connection_qn}/lineage/publish-state"
        )
        lineage_current_state_prefix = (
            f"argo-artifacts/{connection_qn}/lineage/current-state"
        )

        # --- 10. Return -------------------------------------------------
        # Declare the degradation. `residual_failures` is set only when at
        # least one tolerated failure was recorded, which means some entities
        # are absent from this run's output. Reporting SUCCESS with a gap is
        # how downstream diffing comes to read that gap as an intentional
        # delete: the typed-error catches in `app/extracts/` sanction
        # *tolerating* the failure, not *claiming the run was complete*.
        # PARTIAL_SUCCESS is the SDK's channel for exactly this
        # ("some entities were skipped or degraded" — OutputStatus).
        return MetabaseOutput(
            status=(
                OutputStatus.PARTIAL_SUCCESS
                if residual_failures is not None
                else OutputStatus.SUCCESS
            ),
            transformed_data_prefix=transformed_data_prefix,
            connection_qualified_name=connection_qn,
            connection_name=connection_name,
            publish_state_prefix=publish_state_prefix,
            current_state_prefix=current_state_prefix,
            lineage_input_prefix=lineage_input_prefix,
            lineage_output_prefix=f"{run_prefix}/lineage-output",
            lineage_publish_state_prefix=lineage_publish_state_prefix,
            lineage_current_state_prefix=lineage_current_state_prefix,
            total_records=total_transformed,
            residual_failures=residual_failures,
        )
