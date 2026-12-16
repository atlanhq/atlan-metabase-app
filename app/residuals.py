"""Purely-additive residual-failure tracking.

Some extract paths deliberately tolerate individual API failures — the
failed response is raised as a typed ``MetabaseSourceUnavailableError``
(``app/extracts/responses.py``), and the extract function catches it and
returns an empty list or ``None`` — rather than aborting the whole workflow
over one flaky endpoint or one bad record. Logging the failure and moving on
risks it never being reviewed, since worker-pod logs are easy to miss and don't
aggregate per-workflow-run.

This module gives those call sites a second, additive output: a local JSONL
file recording every tolerated failure, written into the calling task's own
scratch directory (alongside ``raw/``). The catching call sites still return
their empty/None sentinel; this only adds a side file.

The file lives on the pod the task ran on, so it cannot be collected by
scanning a directory later: each task hands it back as a durable
``FileReference`` (:func:`residual_ref`) on its output, and the entrypoint
fans those references in. That is also what makes the run's
``PARTIAL_SUCCESS`` declaration hold when tasks land on different pods.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

import msgspec
from application_sdk.contracts.types import FileReference, StorageTier
from application_sdk.observability.logger_adaptor import get_logger

logger = get_logger(__name__)

RESIDUAL_DIR = "residual"
RESIDUAL_FAILURES_FILE = "failures.jsonl"


def record_residual_failure(output_path: str, category: str, **detail: Any) -> None:
    """Append one JSONL record describing a tolerated (non-fatal) failure.

    Best-effort: a failure to write the residual record must never itself
    fail the calling task — this is observability, not part of the task's
    contract.

    Args:
        output_path: The task's local staging directory (``input.output_path``).
        category: Short machine-readable failure category, e.g.
            ``"dashboard_detail_fetch_failed"``.
        **detail: Additional structured fields describing the failure (e.g.
            ``endpoint=``, ``http_status=``, ``record_id=``).
    """
    try:
        residual_dir = os.path.join(output_path, RESIDUAL_DIR)
        os.makedirs(residual_dir, exist_ok=True)
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "category": category,
            **detail,
        }
        path = os.path.join(residual_dir, RESIDUAL_FAILURES_FILE)
        with open(path, "ab") as fh:
            fh.write(msgspec.json.encode(record) + b"\n")
    except OSError:
        logger.warning(
            "Failed to write residual-failure record for category=%s",
            category,
            exc_info=True,
        )


def residual_ref(output_path: str) -> FileReference | None:
    """Return a durable reference to the task's residual file, if one was written.

    ``RETAINED`` so the records survive pod teardown and stay reviewable
    after the run. ``None`` when the task tolerated no failure — the absence
    is what lets the entrypoint report plain ``SUCCESS``.

    Args:
        output_path: The task's local scratch directory.
    """
    path = os.path.join(output_path, RESIDUAL_DIR, RESIDUAL_FAILURES_FILE)
    if not os.path.isfile(path):
        return None
    return FileReference.from_local(path, tier=StorageTier.RETAINED)
