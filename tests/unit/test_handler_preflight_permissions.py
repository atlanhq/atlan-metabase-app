"""AC57: an HTTP 403 in a preflight tier is a typed permission failure.

An API-key client whose Metabase group may not read a tier's endpoint gets a
403 there. Preflight must name the failing check, attribute it to the
PERMISSION category with a permission-specific code and guidance, and keep the
synthetic key out of every message and log line. The tier's role is unchanged:
the database tier still blocks, the dashboard tier stays advisory.
"""

import io
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from application_sdk.handler.contracts import (
    HandlerCredential,
    PreflightInput,
    PreflightStatus,
)

# Loguru's logger, where the app's ``get_logger`` output lands.
from application_sdk.observability import logger_adaptor

from app.client import MetabaseApiClient
from app.credentials import parse_metabase_credentials
from app.handler import MetabaseHandler

# Synthetic only, never a real key.
API_KEY = "mb_synthetic_key_tier403_5d2e8b"
HOST = "http://metabase.invalid"
PORT = 3000


def _api_key_creds() -> list[HandlerCredential]:
    return [
        HandlerCredential(key="host", value=HOST),
        HandlerCredential(key="port", value=str(PORT)),
        HandlerCredential(key="authType", value="api_key"),
        HandlerCredential(key="extra.api_key", value=API_KEY),
    ]


class _FakeMetabase:
    """Answers GETs by path; every endpoint succeeds unless overridden."""

    def __init__(self, overrides: dict[str, httpx.Response]) -> None:
        self.responses: dict[str, httpx.Response] = {
            "/api/user/current": httpx.Response(200, json={"id": 1}),
            "/api/collection": httpx.Response(
                200, json=[{"id": 1, "name": "Eng", "personal_owner_id": None}]
            ),
            "/api/database": httpx.Response(
                200,
                json={"data": [{"id": 1, "name": "wh", "native_permissions": "write"}]},
            ),
            "/api/dashboard": httpx.Response(200, json=[{"collection_id": 1}]),
            "/api/card": httpx.Response(200, json=[{"collection_id": 1}]),
        }
        self.responses.update(overrides)

    async def get(self, url: str) -> httpx.Response:
        return self.responses[httpx.URL(url).path]


@pytest.fixture
def captured_logs() -> Iterator[io.StringIO]:
    buffer = io.StringIO()
    sink = logger_adaptor.logger.add(buffer, level="DEBUG", format="{message}")
    try:
        yield buffer
    finally:
        logger_adaptor.logger.remove(sink)


async def _preflight_with_403_at(monkeypatch, path: str) -> Any:
    fake = _FakeMetabase({path: httpx.Response(403, text="Forbidden")})

    async def _get(self, url, **kwargs):
        return await fake.get(url)

    async def _post(self, url, **kwargs):  # API-key mode never logs in
        raise AssertionError("API-key mode must not POST a session")

    monkeypatch.setattr(MetabaseApiClient, "execute_http_get_request", _get)
    monkeypatch.setattr(MetabaseApiClient, "execute_http_post_request", _post)

    client = MetabaseApiClient()
    await client.load(
        credential=parse_metabase_credentials(_api_key_creds()), timeout=30
    )
    return await MetabaseHandler(client=client).preflight_check(
        PreflightInput(credentials=_api_key_creds())
    )


def _assert_typed_permission_failure(
    result: Any,
    captured_logs: io.StringIO,
    *,
    check_name: str,
    code: str,
    guidance_term: str,
) -> None:
    failed = [c for c in result.checks if not c.passed]
    assert [c.name for c in failed] == [check_name]
    err = failed[0].error
    assert err is not None
    assert err.category.name == "PERMISSION"
    assert err.code == code
    assert err.audience.name == "USER"
    assert err.retryable is False
    # Actionable, permission-specific guidance naming what to grant.
    guidance = (err.suggested_action or "").lower()
    assert "grant" in guidance or "permission" in guidance
    assert guidance_term in guidance
    # The synthetic key appears in no message and no log line.
    assert API_KEY not in (err.message or "")
    assert API_KEY not in failed[0].message
    assert API_KEY not in result.model_dump_json()
    assert API_KEY not in captured_logs.getvalue()


class TestApiKeyTierDenial:
    async def test_403_at_database_is_a_blocking_permission_failure(
        self, monkeypatch, captured_logs
    ):
        result = await _preflight_with_403_at(monkeypatch, "/api/database")

        _assert_typed_permission_failure(
            result,
            captured_logs,
            check_name="nativeQueryPermissionCheck",
            code="PERMISSION_METABASE_DATABASE",
            guidance_term="database",
        )
        # The database tier is mandatory: it blocks and short-circuits.
        assert result.status == PreflightStatus.NOT_READY
        assert [c.name for c in result.checks] == [
            "authenticationCheck",
            "collectionCountCheck",
            "nativeQueryPermissionCheck",
        ]

    async def test_403_at_dashboard_is_an_advisory_permission_failure(
        self, monkeypatch, captured_logs
    ):
        result = await _preflight_with_403_at(monkeypatch, "/api/dashboard")

        _assert_typed_permission_failure(
            result,
            captured_logs,
            check_name="dashboardCountCheck",
            code="PERMISSION_METABASE_DASHBOARD",
            guidance_term="dashboard",
        )
        # The dashboard tier stays advisory: the verdict is still READY and
        # the question tier below it still runs.
        assert result.status == PreflightStatus.READY
        assert [(c.name, c.passed) for c in result.checks][-1] == (
            "questionCountCheck",
            True,
        )
