"""Integration tests for API-key authentication against the Metabase testcontainer.

The key is created on the seeded admin (``metabase_api_key`` in conftest), so
these exercise the real ``X-API-Key`` path: the full extraction workflow with a
key-based credential ref, and the handler's ``test_auth`` / ``preflight_check``
with a valid and a rejected key.

Run tests with: uv run pytest tests/integration/test_metabase_api_key.py -v
"""

from __future__ import annotations

import msgspec
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
from application_sdk.contracts.types import ConnectionRef
from application_sdk.handler.contracts import (
    AuthInput,
    AuthStatus,
    HandlerCredential,
    PreflightInput,
)

from app.connector import MetabaseApp
from app.contracts import MetabaseInput, MetabaseOutput
from app.handler import MetabaseHandler

if TYPE_CHECKING:
    from application_sdk.credentials.ref import CredentialRef

    from tests.integration.conftest import AppExecutor

# Distinct from the basic-credential workflow test so the two runs never share
# a connection's published state.
_CONNECTION_NAME = "test-metabase-api-key"
_CONNECTION_QN = f"default/metabase/{_CONNECTION_NAME}"

_CONNECTION = ConnectionRef.model_validate(
    {
        "typeName": "Connection",
        "attributes": {"qualifiedName": _CONNECTION_QN, "name": _CONNECTION_NAME},
    }
)


def _read_transformed_jsonl(
    store_root: Path, result: MetabaseOutput, typename: str
) -> list[dict]:
    """Records delivered to ``<TYPENAME>/result-0.json``, empty if none."""
    f = store_root / result.transformed_data_prefix / typename / "result-0.json"
    if not f.exists():
        return []
    return [
        msgspec.json.decode(line) for line in f.read_text().splitlines() if line.strip()
    ]


def _api_key_credentials(
    metabase_credentials: dict[str, Any], api_key: str
) -> list[HandlerCredential]:
    """The pairs the HTTP layer hands the handler for an API-key credential."""
    return [
        HandlerCredential(key="host", value=str(metabase_credentials["host"])),
        HandlerCredential(key="port", value=str(metabase_credentials["port"])),
        HandlerCredential(key="authType", value="api_key"),
        HandlerCredential(key="extra.api_key", value=api_key),
    ]


@pytest.mark.integration
class TestMetabaseApiKeyExtraction:
    """Full ``extract_metadata`` workflow authenticated with an API key."""

    @pytest.fixture(scope="class")
    async def extraction_result(
        self,
        metabase_executor: "AppExecutor",
        metabase_api_key_credential_ref: "CredentialRef",
    ) -> MetabaseOutput:
        return cast(
            "MetabaseOutput",
            await metabase_executor.execute_app(
                MetabaseApp,
                MetabaseInput(
                    workflow_id="integration-api-key",
                    metabase_credential=metabase_api_key_credential_ref,
                    connection=_CONNECTION,
                ),
                entry_point="extract-metadata",
                execution_id_prefix=f"metabase-int-key-{uuid.uuid4().hex[:8]}",
            ),
        )

    @pytest.mark.asyncio
    async def test_workflow_completes_with_api_key(
        self, extraction_result: MetabaseOutput
    ) -> None:
        assert isinstance(extraction_result, MetabaseOutput)
        assert extraction_result.connection_qualified_name == _CONNECTION_QN

    @pytest.mark.asyncio
    async def test_api_key_run_extracts_records(
        self, extraction_result: MetabaseOutput
    ) -> None:
        assert extraction_result.total_records >= 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "typename", ["METABASECOLLECTION", "METABASEDASHBOARD", "METABASEQUESTION"]
    )
    async def test_api_key_run_transforms_each_asset_type(
        self, extraction_result: MetabaseOutput, store_root: Path, typename: str
    ) -> None:
        records = _read_transformed_jsonl(store_root, extraction_result, typename)
        assert records, f"expected at least one {typename} record"


@pytest.mark.integration
class TestMetabaseApiKeyHandler:
    """``test_auth`` and ``preflight_check`` against the live container."""

    @pytest.mark.asyncio
    async def test_auth_succeeds_with_valid_api_key(
        self, metabase_credentials: dict[str, Any], metabase_api_key: str
    ) -> None:
        result = await MetabaseHandler().test_auth(
            AuthInput(
                credentials=_api_key_credentials(metabase_credentials, metabase_api_key)
            )
        )
        assert result.status == AuthStatus.SUCCESS

    @pytest.mark.asyncio
    async def test_auth_rejects_invalid_api_key_without_echoing_it(
        self, metabase_credentials: dict[str, Any], metabase_api_key: str
    ) -> None:
        result = await MetabaseHandler().test_auth(
            AuthInput(
                credentials=_api_key_credentials(metabase_credentials, "mb_invalid")
            )
        )
        assert result.status == AuthStatus.FAILED
        assert result.error is not None
        assert result.error.code == "AUTH_METABASE_API_KEY"
        # A failure report must never carry the real key, even by accident.
        assert metabase_api_key not in repr(result)

    @pytest.mark.asyncio
    async def test_preflight_authentication_check_passes_with_api_key(
        self, metabase_credentials: dict[str, Any], metabase_api_key: str
    ) -> None:
        result = await MetabaseHandler().preflight_check(
            PreflightInput(
                credentials=_api_key_credentials(metabase_credentials, metabase_api_key)
            )
        )
        auth = next(c for c in result.checks if c.name == "authenticationCheck")
        assert auth.passed
