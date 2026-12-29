"""Unit tests for app.handler.MetabaseHandler (v3 typed contracts)."""

import io
import time
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from application_sdk.handler.contracts import (
    AuthInput,
    AuthStatus,
    BaseMetadataConfig,
    HandlerCredential,
    MetadataInput,
    PreflightCheck,
    PreflightInput,
    PreflightStatus,
)

# Loguru's logger, where the app's ``get_logger`` output lands (see
# tests/unit/test_preflight_conformance.py for why ``caplog`` would be vacuous).
from application_sdk.observability import logger_adaptor

from app.client import MetabaseApiClient
from app.credentials import parse_metabase_credentials
from app.errors import (
    MetabaseApiKeyAuthError,
    MetabaseApiKeyMissingError,
    MetabaseApiKeyPermissionError,
    MetabaseCollectionAccessError,
    MetabaseNativeQueryPermissionError,
    MetabaseSessionAuthError,
    MetabaseSourceUnavailableError,
)
from app.handler import MetabaseHandler


def _creds(**overrides):
    """Build a HandlerCredential list with sensible defaults for handler tests."""
    defaults = {
        "host": "https://myinstance.metabaseapp.com",
        "port": "443",
        "username": "u",
        "password": "p",
    }
    defaults.update(overrides)
    return [HandlerCredential(key=k, value=str(v)) for k, v in defaults.items()]


class TestMetabaseHandlerTestAuth:
    """Tests for MetabaseHandler.test_auth()."""

    @pytest.fixture
    def mock_client(self):
        return MagicMock(spec=MetabaseApiClient)

    @pytest.fixture
    def handler(self, mock_client):
        return MetabaseHandler(client=mock_client)

    @pytest.fixture
    def handler_no_client(self):
        return MetabaseHandler(client=None)

    async def test_auth_success_returns_true(self, handler, mock_client):
        """test_auth returns SUCCESS when the client authenticates."""
        mock_client.test_connection = AsyncMock(return_value=True)

        result = await handler.test_auth(AuthInput(credentials=_creds()))

        assert result.status == AuthStatus.SUCCESS
        assert result.message == "Authentication successful"
        mock_client.test_connection.assert_called_once()

    async def test_auth_failure_raises_when_no_token(self, handler, mock_client):
        """An untyped failure reports the host as unreachable, as preflight does."""
        mock_client.test_connection = AsyncMock(
            side_effect=Exception("No session token available")
        )

        result = await handler.test_auth(AuthInput(credentials=_creds()))

        assert result.status == AuthStatus.FAILED
        assert result.message == "Could not reach the Metabase host."
        assert result.error is not None
        assert result.error.code == MetabaseSourceUnavailableError.code
        assert "No session token available" not in result.message

    async def test_auth_rejected_session_reports_the_auth_failure(
        self, handler, mock_client
    ):
        mock_client.test_connection = AsyncMock(side_effect=MetabaseSessionAuthError())

        result = await handler.test_auth(AuthInput(credentials=_creds()))

        assert result.status == AuthStatus.FAILED
        assert result.message == MetabaseSessionAuthError().message
        assert result.error is not None
        assert result.error.code == MetabaseSessionAuthError.code

    async def test_auth_no_client_raises(self, handler_no_client):
        """test_auth returns FAILED when there is no client and no credentials."""
        result = await handler_no_client.test_auth(AuthInput(credentials=[]))

        assert result.status == AuthStatus.FAILED
        assert result.message == "Metabase client not initialized"


class TestMetabaseHandlerFetchMetadata:
    """Tests for MetabaseHandler.fetch_metadata()."""

    @pytest.fixture
    def mock_client(self):
        client = MagicMock(spec=MetabaseApiClient)
        client.host = "https://myinstance.metabaseapp.com"
        client.port = 443
        return client

    @pytest.fixture
    def handler(self, mock_client):
        return MetabaseHandler(client=mock_client)

    @pytest.fixture
    def handler_no_client(self):
        return MetabaseHandler(client=None)

    async def test_fetch_metadata_returns_value_title_children_shape(
        self, handler, mock_client
    ):
        """fetch_metadata returns ApiMetadataOutput with value/title/node_type per object."""
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.json.return_value = [
            {"id": 1, "name": "Engineering", "personal_owner_id": None},
            {"id": 2, "name": "Marketing", "personal_owner_id": None},
        ]
        mock_client.execute_http_get_request = AsyncMock(return_value=mock_response)

        result = await handler.fetch_metadata(MetadataInput(credentials=_creds()))

        assert len(result.objects) == 2
        for obj in result.objects:
            assert obj.value
            assert obj.title
            assert obj.node_type == "collection"

    async def test_fetch_metadata_maps_id_to_value(self, handler, mock_client):
        """The 'value' field is the stringified collection id."""
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.json.return_value = [
            {"id": 42, "name": "My Collection", "personal_owner_id": None},
        ]
        mock_client.execute_http_get_request = AsyncMock(return_value=mock_response)

        result = await handler.fetch_metadata(MetadataInput(credentials=_creds()))

        assert result.objects[0].value == "42"

    async def test_fetch_metadata_maps_name_to_title(self, handler, mock_client):
        """The 'title' field is the collection name."""
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.json.return_value = [
            {"id": 1, "name": "Engineering", "personal_owner_id": None},
        ]
        mock_client.execute_http_get_request = AsyncMock(return_value=mock_response)

        result = await handler.fetch_metadata(MetadataInput(credentials=_creds()))

        assert result.objects[0].title == "Engineering"

    async def test_fetch_metadata_filters_out_personal_collections(
        self, handler, mock_client
    ):
        """Personal collections (personal_owner_id is not None) are excluded."""
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.json.return_value = [
            {"id": 1, "name": "Engineering", "personal_owner_id": None},
            {"id": 2, "name": "Personal", "personal_owner_id": 99},
        ]
        mock_client.execute_http_get_request = AsyncMock(return_value=mock_response)

        result = await handler.fetch_metadata(MetadataInput(credentials=_creds()))

        assert len(result.objects) == 1
        assert result.objects[0].value == "1"

    async def test_fetch_metadata_api_failure_raises(self, handler, mock_client):
        """Non-success API response raises an exception."""
        mock_response = MagicMock()
        mock_response.is_success = False
        mock_response.status_code = 500
        mock_client.execute_http_get_request = AsyncMock(return_value=mock_response)

        with pytest.raises(Exception):
            await handler.fetch_metadata(MetadataInput(credentials=_creds()))

    async def test_fetch_metadata_no_client_raises(self, handler_no_client):
        """fetch_metadata raises when there's no client AND no credentials."""
        with pytest.raises(Exception, match="Metabase client not initialized"):
            await handler_no_client.fetch_metadata(MetadataInput(credentials=[]))


class TestMetabaseHandlerValidators:
    """Tests for MetabaseHandler preflight check static validators (return PreflightCheck)."""

    @pytest.fixture
    def mock_client(self):
        client = MagicMock(spec=MetabaseApiClient)
        client.host = "https://myinstance.metabaseapp.com"
        client.port = 443
        return client

    # _validate_collection_count -------------------------------------------------

    @patch.object(MetabaseHandler, "_fetch_collections", new_callable=AsyncMock)
    async def test_validate_collection_count_success(self, mock_fetch, mock_client):
        mock_fetch.return_value = [
            {"id": 1, "name": "Engineering", "personal_owner_id": None},
            {"id": 2, "name": "Marketing", "personal_owner_id": None},
        ]

        result = await MetabaseHandler._validate_collection_count(mock_client, {}, {})

        assert isinstance(result, PreflightCheck)
        assert result.name == "collectionCountCheck"
        assert result.passed is True
        assert "2" in result.message

    @patch.object(MetabaseHandler, "_fetch_collections", new_callable=AsyncMock)
    async def test_validate_collection_count_skips_personal_collections(
        self, mock_fetch, mock_client
    ):
        mock_fetch.return_value = [
            {"id": 1, "name": "Engineering", "personal_owner_id": None},
            {"id": 2, "name": "Personal", "personal_owner_id": 99},
        ]

        result = await MetabaseHandler._validate_collection_count(mock_client, {}, {})

        assert result.passed is True
        assert "1" in result.message

    @patch.object(MetabaseHandler, "_fetch_collections", new_callable=AsyncMock)
    async def test_validate_collection_count_with_include_filter(
        self, mock_fetch, mock_client
    ):
        mock_fetch.return_value = [
            {"id": 1, "name": "Engineering", "personal_owner_id": None},
            {"id": 2, "name": "Marketing", "personal_owner_id": None},
        ]

        result = await MetabaseHandler._validate_collection_count(
            mock_client, {"1": "Engineering"}, {}
        )

        assert result.passed is True
        assert "1" in result.message

    @patch.object(MetabaseHandler, "_fetch_collections", new_callable=AsyncMock)
    async def test_validate_collection_count_api_failure_returns_typed_source_error(
        self, mock_fetch, mock_client
    ):
        """An unexpected fetch error becomes a typed SOURCE_UNAVAILABLE failure."""
        mock_fetch.side_effect = Exception("connection refused")

        result = await MetabaseHandler._validate_collection_count(mock_client, {}, {})

        assert result.passed is False
        assert result.error is not None
        assert result.error.category.name == "SOURCE_UNAVAILABLE"
        assert result.error.code == "SOURCE_UNAVAILABLE_METABASE"
        assert result.error.suggested_action
        assert "connection refused" not in result.message

    @patch.object(MetabaseHandler, "_fetch_collections", new_callable=AsyncMock)
    async def test_validate_collection_count_403_maps_to_permission(
        self, mock_fetch, mock_client
    ):
        """A 401/403 on /api/collection maps to a PERMISSION failure, not source."""
        mock_fetch.side_effect = MetabaseSourceUnavailableError(
            message="Failed to fetch collections — HTTP 403",
            source_type="metabase",
            endpoint="/api/collection",
            http_status=403,
        )

        result = await MetabaseHandler._validate_collection_count(mock_client, {}, {})

        assert result.passed is False
        assert result.error is not None
        assert result.error.category.name == "PERMISSION"
        assert result.error.code == "PERMISSION_METABASE_COLLECTION"

    # _validate_dashboard_count -------------------------------------------------

    @patch.object(MetabaseHandler, "_fetch_collections", new_callable=AsyncMock)
    async def test_validate_dashboard_count_success(self, mock_fetch, mock_client):
        mock_fetch.return_value = [
            {"id": 1, "name": "Engineering", "personal_owner_id": None},
        ]
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.json.return_value = [
            {"id": 10, "name": "Sales Dash", "collection_id": 1},
            {"id": 11, "name": "Ops Dash", "collection_id": 1},
        ]
        mock_client.execute_http_get_request = AsyncMock(return_value=mock_response)

        result = await MetabaseHandler._validate_dashboard_count(mock_client, {}, {})

        assert result.name == "dashboardCountCheck"
        assert result.passed is True
        assert "2" in result.message

    @patch.object(MetabaseHandler, "_fetch_collections", new_callable=AsyncMock)
    async def test_validate_dashboard_count_excludes_personal_collection_dashboards(
        self, mock_fetch, mock_client
    ):
        mock_fetch.return_value = [
            {"id": 1, "name": "Engineering", "personal_owner_id": None},
            {"id": 99, "name": "Personal", "personal_owner_id": 5},
        ]
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.json.return_value = [
            {"id": 10, "name": "Sales Dash", "collection_id": 1},
            {"id": 11, "name": "Personal Dash", "collection_id": 99},
        ]
        mock_client.execute_http_get_request = AsyncMock(return_value=mock_response)

        result = await MetabaseHandler._validate_dashboard_count(mock_client, {}, {})

        assert result.passed is True
        assert "1" in result.message

    @patch.object(MetabaseHandler, "_fetch_collections", new_callable=AsyncMock)
    async def test_validate_dashboard_count_api_failure_returns_failure(
        self, mock_fetch, mock_client
    ):
        mock_fetch.return_value = []
        mock_response = MagicMock()
        mock_response.is_success = False
        mock_response.status_code = 500
        mock_client.execute_http_get_request = AsyncMock(return_value=mock_response)

        result = await MetabaseHandler._validate_dashboard_count(mock_client, {}, {})

        assert result.passed is False
        assert result.error is not None
        assert result.error.category.name == "SOURCE_UNAVAILABLE"
        assert result.error.code == "SOURCE_UNAVAILABLE_METABASE"
        assert result.error.suggested_action

    # _validate_question_count -------------------------------------------------

    @patch.object(MetabaseHandler, "_fetch_collections", new_callable=AsyncMock)
    async def test_validate_question_count_success(self, mock_fetch, mock_client):
        mock_fetch.return_value = [
            {"id": 1, "name": "Engineering", "personal_owner_id": None},
        ]
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.json.return_value = [
            {"id": 20, "name": "Revenue Q", "collection_id": 1},
            {"id": 21, "name": "Retention Q", "collection_id": 1},
            {"id": 22, "name": "Churn Q", "collection_id": 1},
        ]
        mock_client.execute_http_get_request = AsyncMock(return_value=mock_response)

        result = await MetabaseHandler._validate_question_count(mock_client, {}, {})

        assert result.name == "questionCountCheck"
        assert result.passed is True
        assert "3" in result.message

    @patch.object(MetabaseHandler, "_fetch_collections", new_callable=AsyncMock)
    async def test_validate_question_count_api_failure_returns_failure(
        self, mock_fetch, mock_client
    ):
        mock_fetch.return_value = []
        mock_response = MagicMock()
        mock_response.is_success = False
        mock_response.status_code = 403
        mock_client.execute_http_get_request = AsyncMock(return_value=mock_response)

        result = await MetabaseHandler._validate_question_count(mock_client, {}, {})

        assert result.passed is False
        assert result.error is not None
        assert result.error.category.name == "SOURCE_UNAVAILABLE"
        assert result.error.code == "SOURCE_UNAVAILABLE_METABASE"
        assert result.error.suggested_action

    # _validate_native_query_permission ----------------------------------------

    async def test_validate_native_query_permission_all_write_returns_success(
        self, mock_client
    ):
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.json.return_value = {
            "data": [
                {"id": 1, "name": "Snowflake", "native_permissions": "write"},
                {"id": 2, "name": "Postgres", "native_permissions": "write"},
            ]
        }
        mock_client.execute_http_get_request = AsyncMock(return_value=mock_response)

        result = await MetabaseHandler._validate_native_query_permission(mock_client)

        assert result.name == "nativeQueryPermissionCheck"
        assert result.passed is True
        assert "Check successful" in result.message

    async def test_validate_native_query_permission_missing_write_returns_failure(
        self, mock_client
    ):
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.json.return_value = {
            "data": [
                {"id": 1, "name": "Snowflake", "native_permissions": "write"},
                {"id": 2, "name": "BigQuery", "native_permissions": "read"},
            ]
        }
        mock_client.execute_http_get_request = AsyncMock(return_value=mock_response)

        result = await MetabaseHandler._validate_native_query_permission(mock_client)

        assert result.passed is False
        assert result.error is not None
        assert result.error.code == "PERMISSION_METABASE_NATIVE_QUERY"
        assert result.error.category.name == "PERMISSION"
        assert result.error.audience.name == "USER"
        assert "BigQuery" in result.error.evidence["missing_databases"]
        assert result.error.suggested_action is not None
        # DB names ride in evidence, never the user-facing message.
        assert "BigQuery" not in result.message

    async def test_validate_native_query_permission_api_failure_returns_failure(
        self, mock_client
    ):
        mock_response = MagicMock()
        mock_response.is_success = False
        mock_response.status_code = 503
        mock_client.execute_http_get_request = AsyncMock(return_value=mock_response)

        result = await MetabaseHandler._validate_native_query_permission(mock_client)

        assert result.passed is False
        assert result.error is not None
        assert result.error.category.name == "SOURCE_UNAVAILABLE"
        assert result.error.code == "SOURCE_UNAVAILABLE_METABASE"
        assert result.error.suggested_action

    async def test_validate_native_query_permission_accepts_bare_list_response(
        self, mock_client
    ):
        """Older Metabase returns a bare list (no ``{"data": ...}``) — handle it."""
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.json.return_value = [
            {"id": 1, "name": "Snowflake", "native_permissions": "write"},
        ]
        mock_client.execute_http_get_request = AsyncMock(return_value=mock_response)

        result = await MetabaseHandler._validate_native_query_permission(mock_client)

        assert result.passed is True
        assert "Check successful" in result.message

    # duration measurement -----------------------------------------------------

    @patch.object(MetabaseHandler, "_elapsed_ms", return_value=42.0)
    @patch.object(MetabaseHandler, "_fetch_collections", new_callable=AsyncMock)
    async def test_validator_stamps_measured_duration_ms(
        self, mock_fetch, mock_elapsed, mock_client
    ):
        """A check stamps the measured elapsed time onto ``duration_ms``."""
        mock_fetch.return_value = [{"id": 1, "personal_owner_id": None}]

        result = await MetabaseHandler._validate_collection_count(mock_client, {}, {})

        assert result.duration_ms == 42.0
        mock_elapsed.assert_called_once()


class TestMetabaseHandlerPreflightCheck:
    """Verdict-path tests for MetabaseHandler.preflight_check().

    The gate tree is: authentication → collection (blocking) → native-query
    (blocking) → dashboard/question (advisory). NOT_READY only via a
    short-circuit; PARTIAL if an advisory check fails; READY otherwise.
    """

    @pytest.fixture
    def mock_client(self):
        client = MagicMock(spec=MetabaseApiClient)
        client.host = "https://myinstance.metabaseapp.com"
        client.port = 443
        # Authentication tier passes by default; failure tests override this.
        client.test_connection = AsyncMock(return_value=True)
        return client

    @pytest.fixture
    def handler(self, mock_client):
        return MetabaseHandler(client=mock_client)

    @pytest.fixture
    def handler_no_client(self):
        return MetabaseHandler(client=None)

    @staticmethod
    def _check(name, passed, message="", error=None) -> PreflightCheck:
        return PreflightCheck(name=name, passed=passed, message=message, error=error)

    @patch.object(
        MetabaseHandler, "_validate_native_query_permission", new_callable=AsyncMock
    )
    @patch.object(MetabaseHandler, "_validate_question_count", new_callable=AsyncMock)
    @patch.object(MetabaseHandler, "_validate_dashboard_count", new_callable=AsyncMock)
    @patch.object(MetabaseHandler, "_validate_collection_count", new_callable=AsyncMock)
    async def test_all_pass_returns_ready_in_tier_order(
        self, mock_collection, mock_dashboard, mock_question, mock_native, handler
    ):
        """All checks pass → READY, five checks in canonical tier order."""
        mock_collection.return_value = self._check(
            "collectionCountCheck", True, "Total collections: 3"
        )
        mock_dashboard.return_value = self._check(
            "dashboardCountCheck", True, "Total dashboards: 2"
        )
        mock_question.return_value = self._check(
            "questionCountCheck", True, "Total questions: 5"
        )
        mock_native.return_value = self._check(
            "nativeQueryPermissionCheck", True, "Check successful"
        )

        result = await handler.preflight_check(PreflightInput(credentials=_creds()))

        assert result.status == PreflightStatus.READY
        assert [c.name for c in result.checks] == [
            "authenticationCheck",
            "collectionCountCheck",
            "nativeQueryPermissionCheck",
            "dashboardCountCheck",
            "questionCountCheck",
        ]
        assert all(c.passed for c in result.checks)

    async def test_auth_failure_bad_credentials_blocks_and_short_circuits(
        self, handler, mock_client
    ):
        """Rejected credentials → NOT_READY with a typed AUTH/USER error, no later checks."""
        mock_client.test_connection = AsyncMock(
            side_effect=MetabaseSessionAuthError(
                auth_method="session-token",
                principal="u",
                failure_reason="401",
            )
        )

        result = await handler.preflight_check(PreflightInput(credentials=_creds()))

        assert result.status == PreflightStatus.NOT_READY
        assert [c.name for c in result.checks] == ["authenticationCheck"]
        err = result.checks[0].error
        assert err is not None
        assert err.category.name == "AUTH"
        assert err.audience.name == "USER"
        # Clean default message renders on the gate; status stays out of it.
        assert err.message == "Metabase authentication failed."
        assert err.suggested_action is not None
        assert "401" not in err.message

    async def test_auth_failure_unreachable_maps_to_source_unavailable(
        self, handler, mock_client
    ):
        """A transport error → NOT_READY with a SOURCE_UNAVAILABLE error, no leak."""
        mock_client.test_connection = AsyncMock(
            side_effect=ConnectionError("connection refused")
        )

        result = await handler.preflight_check(PreflightInput(credentials=_creds()))

        assert result.status == PreflightStatus.NOT_READY
        assert [c.name for c in result.checks] == ["authenticationCheck"]
        assert result.checks[0].error.category.name == "SOURCE_UNAVAILABLE"
        assert result.checks[0].error.code == "SOURCE_UNAVAILABLE_METABASE"
        assert result.checks[0].error.suggested_action
        assert "reachable" in result.checks[0].error.suggested_action.lower()
        assert "connection refused" not in result.checks[0].message

    @patch.object(
        MetabaseHandler, "_validate_native_query_permission", new_callable=AsyncMock
    )
    @patch.object(MetabaseHandler, "_validate_collection_count", new_callable=AsyncMock)
    async def test_collection_failure_blocks_and_short_circuits(
        self, mock_collection, mock_native, handler
    ):
        """Collection read failure → NOT_READY; native-query check never runs."""
        mock_collection.return_value = self._check(
            "collectionCountCheck",
            False,
            "denied",
            error=MetabaseCollectionAccessError().to_failure_details(),
        )

        result = await handler.preflight_check(PreflightInput(credentials=_creds()))

        assert result.status == PreflightStatus.NOT_READY
        assert [c.name for c in result.checks] == [
            "authenticationCheck",
            "collectionCountCheck",
        ]
        mock_native.assert_not_called()
        assert result.checks[1].error.category.name == "PERMISSION"

    @patch.object(MetabaseHandler, "_validate_question_count", new_callable=AsyncMock)
    @patch.object(MetabaseHandler, "_validate_dashboard_count", new_callable=AsyncMock)
    @patch.object(
        MetabaseHandler, "_validate_native_query_permission", new_callable=AsyncMock
    )
    @patch.object(MetabaseHandler, "_validate_collection_count", new_callable=AsyncMock)
    async def test_native_query_failure_blocks_before_advisory_tier(
        self, mock_collection, mock_native, mock_dashboard, mock_question, handler
    ):
        """Native-query permission is blocking: NOT_READY, advisory checks never run."""
        mock_collection.return_value = self._check(
            "collectionCountCheck", True, "Total collections: 3"
        )
        mock_native.return_value = self._check(
            "nativeQueryPermissionCheck",
            False,
            "missing native query permission",
            error=MetabaseNativeQueryPermissionError(
                missing_databases=["BigQuery"]
            ).to_failure_details(),
        )

        result = await handler.preflight_check(PreflightInput(credentials=_creds()))

        assert result.status == PreflightStatus.NOT_READY
        assert [c.name for c in result.checks] == [
            "authenticationCheck",
            "collectionCountCheck",
            "nativeQueryPermissionCheck",
        ]
        mock_dashboard.assert_not_called()
        mock_question.assert_not_called()
        err = result.checks[2].error
        assert err.code == "PERMISSION_METABASE_NATIVE_QUERY"
        assert "BigQuery" in err.evidence["missing_databases"]
        assert err.suggested_action is not None

    @patch.object(
        MetabaseHandler, "_validate_native_query_permission", new_callable=AsyncMock
    )
    @patch.object(MetabaseHandler, "_validate_question_count", new_callable=AsyncMock)
    @patch.object(MetabaseHandler, "_validate_dashboard_count", new_callable=AsyncMock)
    @patch.object(MetabaseHandler, "_validate_collection_count", new_callable=AsyncMock)
    async def test_dashboard_advisory_failure_returns_ready_and_proceeds(
        self, mock_collection, mock_dashboard, mock_question, mock_native, handler
    ):
        """An advisory dashboard failure keeps the verdict READY — the run proceeds.

        The failed row is still reported; only mandatory checks decide the
        verdict. (``PreflightStatus.PARTIAL`` was the old answer here and is
        deprecated — removed in SDK v3.40.0.)
        """
        mock_collection.return_value = self._check(
            "collectionCountCheck", True, "Total collections: 3"
        )
        mock_native.return_value = self._check(
            "nativeQueryPermissionCheck", True, "Check successful"
        )
        mock_question.return_value = self._check(
            "questionCountCheck", True, "Total questions: 5"
        )
        mock_dashboard.return_value = self._check(
            "dashboardCountCheck",
            False,
            "dashboards unavailable",
            error=MetabaseSourceUnavailableError(
                message="Failed to fetch Metabase dashboards.", source_type="metabase"
            ).to_failure_details(),
        )

        result = await handler.preflight_check(PreflightInput(credentials=_creds()))

        assert result.status == PreflightStatus.READY
        assert len(result.checks) == 5
        dashboard = next(c for c in result.checks if c.name == "dashboardCountCheck")
        assert dashboard.passed is False

    @patch.object(
        MetabaseHandler, "_validate_native_query_permission", new_callable=AsyncMock
    )
    @patch.object(MetabaseHandler, "_validate_question_count", new_callable=AsyncMock)
    @patch.object(MetabaseHandler, "_validate_dashboard_count", new_callable=AsyncMock)
    @patch.object(MetabaseHandler, "_validate_collection_count", new_callable=AsyncMock)
    async def test_both_advisory_failures_return_ready(
        self, mock_collection, mock_dashboard, mock_question, mock_native, handler
    ):
        """Both advisory checks failing still leaves the verdict READY."""
        mock_collection.return_value = self._check(
            "collectionCountCheck", True, "Total collections: 3"
        )
        mock_native.return_value = self._check(
            "nativeQueryPermissionCheck", True, "Check successful"
        )
        mock_dashboard.return_value = self._check("dashboardCountCheck", False, "down")
        mock_question.return_value = self._check("questionCountCheck", False, "down")

        result = await handler.preflight_check(PreflightInput(credentials=_creds()))

        assert result.status == PreflightStatus.READY
        assert len(result.checks) == 5

    async def test_no_client_no_credentials_blocks_at_authentication(
        self, handler_no_client
    ):
        """No client and no credentials → blocked at the authentication tier.

        The typed message stays a clean sentence — no raw exception text (E019).
        """
        result = await handler_no_client.preflight_check(PreflightInput(credentials=[]))

        assert result.status == PreflightStatus.NOT_READY
        assert result.checks[0].name == "authenticationCheck"
        assert result.checks[0].passed is False
        assert result.checks[0].error is not None
        assert "not initialized" in result.checks[0].message.lower()
        assert (
            result.checks[0].error.code
            == "INVALID_INPUT_METABASE_CLIENT_NOT_INITIALIZED"
        )
        assert result.checks[0].error.suggested_action
        assert "credentials" in result.checks[0].error.suggested_action.lower()

    @patch.object(
        MetabaseHandler, "_validate_native_query_permission", new_callable=AsyncMock
    )
    @patch.object(MetabaseHandler, "_validate_question_count", new_callable=AsyncMock)
    @patch.object(MetabaseHandler, "_validate_dashboard_count", new_callable=AsyncMock)
    @patch.object(MetabaseHandler, "_validate_collection_count", new_callable=AsyncMock)
    async def test_gate_path_reads_underscore_filter_contract_fields(
        self, mock_collection, mock_dashboard, mock_question, mock_native, handler
    ):
        """Regression for the silent-drift audit.

        On the gate path the typed input carries only the underscore contract
        fields (``include_collections`` / ``exclude_collections``); the handler
        must parse them and pass them to the validators.
        """
        for mock, name in (
            (mock_collection, "collectionCountCheck"),
            (mock_dashboard, "dashboardCountCheck"),
            (mock_question, "questionCountCheck"),
            (mock_native, "nativeQueryPermissionCheck"),
        ):
            mock.return_value = self._check(name, True, "ok")

        gate_input = PreflightInput(
            credentials=_creds(),
            metadata=BaseMetadataConfig.model_validate(
                {
                    "include_collections": {"1": "Engineering"},
                    "exclude_collections": {"9": "Archived"},
                }
            ),
        )

        await handler.preflight_check(gate_input)

        include_arg = mock_collection.call_args.args[1]
        exclude_arg = mock_collection.call_args.args[2]
        assert include_arg == {"1": "Engineering"}
        assert exclude_arg == {"9": "Archived"}


class TestProbeTimeout:
    """Boundary shapes for ``MetabaseHandler._probe_timeout``.

    The F016 ``budget_retry`` scenario in ``test_preflight_conformance.py``
    covers the ordinary range end-to-end (60 / 10 / 3 second budgets). These
    pin the two clamps it cannot reach: the cap that keeps a generous budget
    from lengthening a probe beyond the historical 30s, and the floor that
    still attempts one request on an exhausted budget rather than skipping the
    probe and reporting no evidence at all.
    """

    def test_generous_budget_is_capped_at_the_historical_timeout(self):
        """A large remaining budget must not lengthen a probe past 30s — the
        value every probe used before the budget was threaded through."""
        deadline = time.monotonic() + 3600

        assert MetabaseHandler._probe_timeout(deadline) == 30

    @pytest.mark.parametrize("remaining", [10, 3])
    def test_ordinary_budget_stays_strictly_inside_the_remainder(self, remaining):
        """A probe deadline equal to the budget makes the gate's cancel
        decorative: the handler is killed mid-probe with no check evidence."""
        deadline = time.monotonic() + remaining

        assert 0 < MetabaseHandler._probe_timeout(deadline) < remaining

    @pytest.mark.parametrize("remaining", [0, -5])
    def test_exhausted_budget_still_attempts_one_request(self, remaining):
        """An elapsed or negative remainder floors at 1s rather than 0 or a
        negative timeout, which httpx would reject outright."""
        deadline = time.monotonic() + remaining

        assert MetabaseHandler._probe_timeout(deadline) == 1

    def test_deadline_shrinks_as_the_budget_is_consumed(self):
        """Two probes in one run: the later one gets the smaller deadline,
        because the remainder it is measured against has shrunk."""
        deadline = time.monotonic() + 20

        first = MetabaseHandler._probe_timeout(deadline)
        second = MetabaseHandler._probe_timeout(deadline - 10)

        assert second < first


# =============================================================================
# API-key credential mode
# =============================================================================

# Synthetic only, never a real key.
API_KEY = "mb_synthetic_key_k1_7f3a9c"
HOST = "http://metabase.invalid"
PORT = 3000


def _api_key_creds(api_key: str = API_KEY) -> list[HandlerCredential]:
    """The ``[{key, value}]`` shape the HTTP layer sends for an API-key credential."""
    return [
        HandlerCredential(key="host", value=HOST),
        HandlerCredential(key="port", value=str(PORT)),
        HandlerCredential(key="authType", value="api_key"),
        HandlerCredential(key="extra.api_key", value=api_key),
    ]


_COLLECTIONS = [
    {"id": 1, "name": "Engineering", "personal_owner_id": None},
    {"id": 2, "name": "Jane's Personal", "personal_owner_id": 9},
]
_DATABASES = {"data": [{"id": 1, "name": "warehouse", "native_permissions": "write"}]}


class _FakeMetabase:
    """Answers GETs by path, the way a Metabase reached with an API key would.

    Installed in place of the SDK GET helper, the client's one network
    boundary. ``requests`` is everything that crossed it.
    """

    def __init__(self, overrides: dict[str, httpx.Response] | None = None) -> None:
        self.requests: list[dict[str, Any]] = []
        self.responses: dict[str, httpx.Response] = {
            "/api/user/current": httpx.Response(200, json={"id": 1}),
            "/api/collection": httpx.Response(200, json=_COLLECTIONS),
            "/api/database": httpx.Response(200, json=_DATABASES),
            "/api/dashboard": httpx.Response(200, json=[{"collection_id": 1}]),
            "/api/card": httpx.Response(200, json=[{"collection_id": 1}] * 2),
        }
        self.responses.update(overrides or {})

    async def get(self, client, url, **kwargs):
        path = httpx.URL(url).path
        self.requests.append({"path": path, **kwargs})
        return self.responses[path]


@pytest.fixture
def no_session_login(monkeypatch) -> list[str]:
    """Record any session POST; API-key mode must never make one."""
    posts: list[str] = []

    async def _post(self, url, **kwargs):
        posts.append(url)
        return httpx.Response(200, json={"id": "sess-1"})

    monkeypatch.setattr(MetabaseApiClient, "execute_http_post_request", _post)
    return posts


def _install(monkeypatch, fake: _FakeMetabase) -> None:
    async def _get(self, url, **kwargs):
        return await fake.get(self, url, **kwargs)

    monkeypatch.setattr(MetabaseApiClient, "execute_http_get_request", _get)


async def _api_key_client() -> MetabaseApiClient:
    client = MetabaseApiClient()
    await client.load(
        credential=parse_metabase_credentials(_api_key_creds()), timeout=30
    )
    return client


@pytest.fixture
def captured_logs() -> Iterator[io.StringIO]:
    buffer = io.StringIO()
    sink = logger_adaptor.logger.add(buffer, level="DEBUG", format="{message}")
    try:
        yield buffer
    finally:
        logger_adaptor.logger.remove(sink)


class TestApiKeyPreflight:
    """``preflight_check`` with a client loaded from an API-key credential."""

    async def test_api_key_client_runs_every_permission_tier(
        self, monkeypatch, no_session_login
    ):
        fake = _FakeMetabase()
        _install(monkeypatch, fake)
        handler = MetabaseHandler(client=await _api_key_client())

        result = await handler.preflight_check(
            PreflightInput(credentials=_api_key_creds())
        )

        assert result.status == PreflightStatus.READY
        assert [(c.name, c.passed) for c in result.checks] == [
            ("authenticationCheck", True),
            ("collectionCountCheck", True),
            ("nativeQueryPermissionCheck", True),
            ("dashboardCountCheck", True),
            ("questionCountCheck", True),
        ]
        assert result.checks[1].message == "Total collections: 1"
        assert result.checks[3].message == "Total dashboards: 1"
        assert result.checks[4].message == "Total questions: 2"
        assert {r["path"] for r in fake.requests} == {
            "/api/user/current",
            "/api/collection",
            "/api/database",
            "/api/dashboard",
            "/api/card",
        }
        assert no_session_login == []

    async def test_key_group_without_collection_access_names_the_collection_check(
        self, monkeypatch, no_session_login
    ):
        fake = _FakeMetabase({"/api/collection": httpx.Response(403)})
        _install(monkeypatch, fake)
        handler = MetabaseHandler(client=await _api_key_client())

        result = await handler.preflight_check(
            PreflightInput(credentials=_api_key_creds())
        )

        assert result.status == PreflightStatus.NOT_READY
        assert [c.name for c in result.checks] == [
            "authenticationCheck",
            "collectionCountCheck",
        ]
        err = result.checks[1].error
        assert err is not None
        assert err.code == MetabaseCollectionAccessError.code
        assert err.category.name == "PERMISSION"
        assert API_KEY not in err.message

    async def test_key_group_without_native_query_names_the_native_query_check(
        self, monkeypatch, no_session_login
    ):
        fake = _FakeMetabase(
            {
                "/api/database": httpx.Response(
                    200,
                    json={
                        "data": [
                            {"id": 1, "name": "warehouse", "native_permissions": "none"}
                        ]
                    },
                )
            }
        )
        _install(monkeypatch, fake)
        handler = MetabaseHandler(client=await _api_key_client())

        result = await handler.preflight_check(
            PreflightInput(credentials=_api_key_creds())
        )

        assert result.status == PreflightStatus.NOT_READY
        native = result.checks[2]
        assert native.name == "nativeQueryPermissionCheck"
        assert native.error is not None
        assert native.error.code == MetabaseNativeQueryPermissionError.code
        assert API_KEY not in native.error.message

    async def test_probe_403_fails_authentication_with_typed_permission_error(
        self, monkeypatch, no_session_login, captured_logs
    ):
        fake = _FakeMetabase({"/api/user/current": httpx.Response(403)})
        _install(monkeypatch, fake)

        result = await MetabaseHandler(client=None).preflight_check(
            PreflightInput(credentials=_api_key_creds())
        )

        assert result.status == PreflightStatus.NOT_READY
        assert [c.name for c in result.checks] == ["authenticationCheck"]
        err = result.checks[0].error
        assert err is not None
        assert err.code == MetabaseApiKeyPermissionError.code
        assert err.category.name == "PERMISSION"
        assert API_KEY not in err.message
        assert API_KEY not in captured_logs.getvalue()

    async def test_probe_401_fails_authentication_without_the_key_in_logs(
        self, monkeypatch, no_session_login, captured_logs
    ):
        fake = _FakeMetabase({"/api/user/current": httpx.Response(401)})
        _install(monkeypatch, fake)

        result = await MetabaseHandler(client=None).preflight_check(
            PreflightInput(credentials=_api_key_creds())
        )

        assert result.status == PreflightStatus.NOT_READY
        err = result.checks[0].error
        assert err is not None
        assert err.code == MetabaseApiKeyAuthError.code
        assert err.category.name == "AUTH"
        assert API_KEY not in err.message
        assert API_KEY not in captured_logs.getvalue()

    @pytest.mark.parametrize("api_key", ["", "   "])
    async def test_api_key_mode_with_empty_key_fails_before_any_request(
        self, monkeypatch, no_session_login, api_key
    ):
        fake = _FakeMetabase()
        _install(monkeypatch, fake)

        result = await MetabaseHandler(client=None).preflight_check(
            PreflightInput(credentials=_api_key_creds(api_key=api_key))
        )

        assert result.status == PreflightStatus.NOT_READY
        assert [c.name for c in result.checks] == ["authenticationCheck"]
        assert result.checks[0].passed is False
        assert result.checks[0].error is not None
        assert result.checks[0].error.code == MetabaseApiKeyMissingError.code
        assert fake.requests == []
        assert no_session_login == []


class TestApiKeyTestAuth:
    """``test_auth`` with an API-key credential."""

    async def test_auth_rejected_api_key_reports_the_auth_failure(self):
        mock_client = MagicMock(spec=MetabaseApiClient)
        mock_client.test_connection = AsyncMock(side_effect=MetabaseApiKeyAuthError())
        handler = MetabaseHandler(client=mock_client)

        result = await handler.test_auth(AuthInput(credentials=_api_key_creds()))

        assert result.status == AuthStatus.FAILED
        assert result.message == MetabaseApiKeyAuthError().message
        assert result.error is not None
        assert result.error.code == MetabaseApiKeyAuthError.code

    async def test_auth_rejected_api_key_end_to_end_keeps_the_key_out_of_logs(
        self, monkeypatch, no_session_login, captured_logs
    ):
        fake = _FakeMetabase({"/api/user/current": httpx.Response(401)})
        _install(monkeypatch, fake)

        result = await MetabaseHandler(client=None).test_auth(
            AuthInput(credentials=_api_key_creds())
        )

        assert result.status == AuthStatus.FAILED
        assert result.error is not None
        assert result.error.code == MetabaseApiKeyAuthError.code
        assert API_KEY not in result.message
        assert API_KEY not in captured_logs.getvalue()
        assert no_session_login == []

    async def test_auth_api_key_without_group_access_is_a_permission_failure(
        self, monkeypatch, no_session_login
    ):
        fake = _FakeMetabase({"/api/user/current": httpx.Response(403)})
        _install(monkeypatch, fake)

        result = await MetabaseHandler(client=None).test_auth(
            AuthInput(credentials=_api_key_creds())
        )

        assert result.status == AuthStatus.FAILED
        assert result.error is not None
        assert result.error.code == MetabaseApiKeyPermissionError.code
        assert API_KEY not in result.message

    async def test_auth_accepted_api_key_succeeds(self, monkeypatch, no_session_login):
        _install(monkeypatch, _FakeMetabase())

        result = await MetabaseHandler(client=None).test_auth(
            AuthInput(credentials=_api_key_creds())
        )

        assert result.status == AuthStatus.SUCCESS
        assert no_session_login == []
