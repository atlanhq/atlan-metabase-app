# AUTO-GENERATED from contract/app.pkl — DO NOT EDIT MANUALLY.
# To regenerate: pkl eval -m . contract/app.pkl
from __future__ import annotations

from typing import Any, ClassVar

import msgspec
from application_sdk.contracts.types import TreeSelection
from application_sdk.credentials.ref import CredentialRef
from application_sdk.observability.logger_adaptor import get_logger
from application_sdk.templates.contracts import ExtractionInput
from pydantic import Field, field_validator

logger = get_logger(__name__)


class AppInputContract(ExtractionInput):
    _config_hash_exclude: ClassVar[set[str]] = {
        "output_dir",
        "checkpoint_dir",
        "load_to_atlan",
        "publish_dry_run",
    }

    include_collections: TreeSelection = Field(default_factory=dict)
    exclude_collections: TreeSelection = Field(default_factory=dict)
    preflight_check: str = ""

    @field_validator("include_collections", "exclude_collections", mode="before")
    @classmethod
    def _coerce_json_object_strings(cls, value: Any) -> Any:
        if value is None or isinstance(value, dict):
            return value
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return {}
            try:
                parsed = msgspec.json.decode(stripped)
            except msgspec.DecodeError:
                logger.debug(
                    "Coercion input was not valid JSON; passing the raw "
                    "string through for downstream validation."
                )
                return value
            if isinstance(parsed, dict):
                return parsed
        return value

    metabase_credential: CredentialRef | None = None
    output_dir: str = ""
    """Directory for output JSONL files."""
    checkpoint_dir: str = ""
    """Directory for checkpoint database. If provided, enables incremental extraction."""
    load_to_atlan: bool = True
    """If True, load extracted metadata to Atlan via publish-app."""
    publish_dry_run: bool = False
    """When True, skip the Atlas publish step (executor_enabled=False)."""
