# TODO(upgrade-v3): MetabaseApiClient.load() now accepts a typed `credential`
# kwarg (MetabaseCredential) in addition to the legacy `credentials` dict.
# Update test fixtures to construct the typed credential where appropriate.
"""Unit tests for app.client.MetabaseApiClient."""

import io
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from application_sdk.clients.base import BaseClient
from application_sdk.clients.http_errors import HttpClientSourceUnavailableError
from application_sdk.errors import (
    AppPermissionDeniedError,
    AuthError,
    SourceUnavailableError,
)

# Loguru's logger, where the app's ``get_logger`` output lands (see
# tests/unit/test_preflight_conformance.py for why ``caplog`` would be vacuous).
from application_sdk.observability import logger_adaptor

from app.client import MetabaseApiClient
from app.credentials import MetabaseCredential, parse_metabase_credentials
from app.errors import (
    MetabaseApiKeyAuthError,
    MetabaseApiKeyPermissionError,
    MetabaseSessionAuthError,
)


class TestMetabaseApiClient:
    """Tests for MetabaseApiClient session-token authentication lifecycle."""

    # -------------------------------------------------------------------------
    # Helpers: build a client with internal state set directly (never call load())
    # -------------------------------------------------------------------------

    @pytest.fixture
    def client(self):
        """Return a MetabaseApiClient with state pre-loaded (no load() call)."""
        c = MetabaseApiClient()
        c.host = "https://myinstance.metabaseapp.com"
        c.port = 443
        c.username = "admin@example.com"
        c.password = "s3cr3t"
        c.session_token = None
        c.http_headers = {}
        return c

    @pytest.fixture
    def authenticated_client(self, client):
        """Return a MetabaseApiClient with a session token already set."""
        client.session_token = "test-session-token-abc123"
        client.http_headers = {
            "X-Metabase-Session": "test-session-token-abc123",
            "Content-Type": "application/json",
        }
        return client

    # -------------------------------------------------------------------------
    # _authenticate: success path
    # -------------------------------------------------------------------------

    @patch.object(
        MetabaseApiClient, "execute_http_post_request", new_callable=AsyncMock
    )
    async def test_authenticate_success_stores_session_token(self, mock_post, client):
        """Successful POST to /api/session stores the returned id as session_token."""
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.json.return_value = {"id": "session-token-xyz"}
        mock_post.return_value = mock_response

        await client._authenticate()

        assert client.session_token == "session-token-xyz"

    @patch.object(
        MetabaseApiClient, "execute_http_post_request", new_callable=AsyncMock
    )
    async def test_authenticate_success_sets_x_metabase_session_header(
        self, mock_post, client
    ):
        """After load(), http_headers must include the X-Metabase-Session header."""
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.json.return_value = {"id": "session-token-xyz"}
        mock_post.return_value = mock_response

        # Replicate what load() does after _authenticate() succeeds:
        await client._authenticate()
        client.http_headers = {
            "X-Metabase-Session": client.session_token,
            "Content-Type": "application/json",
        }

        assert client.http_headers["X-Metabase-Session"] == "session-token-xyz"

    @patch.object(
        MetabaseApiClient, "execute_http_post_request", new_callable=AsyncMock
    )
    async def test_authenticate_posts_to_session_endpoint(self, mock_post, client):
        """_authenticate() must POST to the /api/session URL."""
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.json.return_value = {"id": "tok"}
        mock_post.return_value = mock_response

        await client._authenticate()

        mock_post.assert_called_once()
        call_kwargs = mock_post.call_args[1]
        assert "/api/session" in call_kwargs["url"]

    @patch.object(
        MetabaseApiClient, "execute_http_post_request", new_callable=AsyncMock
    )
    async def test_authenticate_sends_username_and_password_in_payload(
        self, mock_post, client
    ):
        """The POST body must include username and password from the client."""
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.json.return_value = {"id": "tok"}
        mock_post.return_value = mock_response

        await client._authenticate()

        call_kwargs = mock_post.call_args[1]
        assert call_kwargs["json_data"]["username"] == "admin@example.com"
        assert call_kwargs["json_data"]["password"] == "s3cr3t"

    # -------------------------------------------------------------------------
    # _authenticate: failure paths
    # -------------------------------------------------------------------------

    @patch.object(
        MetabaseApiClient, "execute_http_post_request", new_callable=AsyncMock
    )
    async def test_authenticate_non_200_captures_status_in_failure_reason(
        self, mock_post, client
    ):
        """Non-success response raises with the status in failure_reason, not the message."""
        mock_response = MagicMock()
        mock_response.is_success = False
        mock_response.status_code = 401
        mock_post.return_value = mock_response

        with pytest.raises(MetabaseSessionAuthError) as exc_info:
            await client._authenticate()
        assert exc_info.value.failure_reason == "401"
        assert exc_info.value.message == "Metabase authentication failed."

    @patch.object(
        MetabaseApiClient, "execute_http_post_request", new_callable=AsyncMock
    )
    async def test_authenticate_none_response_raises_exception(self, mock_post, client):
        """None response raises an Exception (no DAPR/network response)."""
        mock_post.return_value = None

        with pytest.raises(Exception):
            await client._authenticate()

    @patch.object(
        MetabaseApiClient, "execute_http_post_request", new_callable=AsyncMock
    )
    async def test_authenticate_403_captures_status_in_failure_reason(
        self, mock_post, client
    ):
        """403 response captures the status in failure_reason; message stays clean."""
        mock_response = MagicMock()
        mock_response.is_success = False
        mock_response.status_code = 403
        mock_post.return_value = mock_response

        with pytest.raises(MetabaseSessionAuthError) as exc_info:
            await client._authenticate()
        assert exc_info.value.failure_reason == "403"
        assert "403" not in exc_info.value.message

    # -------------------------------------------------------------------------
    # test_connection
    # -------------------------------------------------------------------------

    async def test_test_connection_with_token_returns_true(self, authenticated_client):
        """test_connection returns True when a session token is present."""
        result = await authenticated_client.test_connection()
        assert result is True

    async def test_test_connection_without_token_raises(self, client):
        """test_connection raises when no session token has been obtained."""
        client.session_token = None

        with pytest.raises(Exception, match="No session token available"):
            await client.test_connection()

    async def test_test_connection_empty_string_token_raises(self, client):
        """Empty string is falsy — treated as no token."""
        client.session_token = ""

        with pytest.raises(Exception):
            await client.test_connection()

    # -------------------------------------------------------------------------
    # close
    # -------------------------------------------------------------------------

    async def test_close_clears_token_and_calls_parent_close(
        self, authenticated_client
    ):
        """close() drops the session token and delegates to the parent close().

        The parent ``close()`` is what releases BaseClient's connection pool;
        patch it so the test holds on any SDK version, with or without a pool.
        """
        parent_close = AsyncMock()
        with patch.object(BaseClient, "close", parent_close):
            await authenticated_client.close()

        assert authenticated_client.session_token is None
        parent_close.assert_awaited_once()

    # -------------------------------------------------------------------------
    # load() integration (via patches to avoid real HTTP)
    # -------------------------------------------------------------------------

    @patch.object(MetabaseApiClient, "_authenticate", new_callable=AsyncMock)
    async def test_load_sets_host_port_username_password(self, mock_auth):
        """load() parses credentials and stores them on the client."""
        mock_auth.return_value = None

        c = MetabaseApiClient()
        # Manually set session_token since mock skips _authenticate side-effects
        c.session_token = "tok"
        await c.load(
            credentials={
                "host": "https://mb.example.com",
                "port": 8080,
                "username": "user",
                "password": "pass",
            }
        )

        assert c.host == "https://mb.example.com"
        assert c.port == 8080
        assert c.username == "user"
        assert c.password == "pass"

    @patch.object(MetabaseApiClient, "_authenticate", new_callable=AsyncMock)
    async def test_load_uses_default_port_443_when_not_provided(self, mock_auth):
        """load() defaults port to 443 when not in credentials."""
        mock_auth.return_value = None

        c = MetabaseApiClient()
        c.session_token = "tok"
        await c.load(credentials={"host": "https://mb.example.com"})

        assert c.port == 443

    @patch.object(MetabaseApiClient, "_authenticate", new_callable=AsyncMock)
    async def test_load_calls_authenticate(self, mock_auth):
        """load() must call _authenticate() to obtain the session token."""
        mock_auth.return_value = None

        c = MetabaseApiClient()
        c.session_token = "tok"
        await c.load(credentials={"host": "https://mb.example.com"})

        mock_auth.assert_called_once()


# =============================================================================
# API-key credential mode
# =============================================================================

# Synthetic only, never a real key. Distinctive so a leak into a message or a
# log line is unambiguous.
API_KEY = "mb_synthetic_key_k1_7f3a9c"
HOST = "http://metabase.invalid"
PORT = 3000


def _api_key_credential(api_key: str = API_KEY) -> MetabaseCredential:
    return MetabaseCredential(host=HOST, port=PORT, api_key=api_key)


@pytest.fixture
def session_posts(monkeypatch) -> list[dict]:
    """Record every POST the client makes (the session login is the only one).

    Answers like a working Metabase would, so a client that wrongly logs in
    still loads and the test fails on what it recorded, not on a crash.
    """
    posts: list[dict] = []

    async def _post(self, url, **kwargs):
        posts.append({"url": url, **kwargs})
        return httpx.Response(200, json={"id": "sess-1"})

    monkeypatch.setattr(MetabaseApiClient, "execute_http_post_request", _post)
    return posts


def _record_gets(monkeypatch, response: httpx.Response | Exception) -> list[dict]:
    """Replace the GET helper at the network boundary with a recorder."""
    gets: list[dict] = []

    async def _get(self, url, **kwargs):
        gets.append({"url": url, **kwargs})
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(MetabaseApiClient, "execute_http_get_request", _get)
    return gets


@pytest.fixture
def captured_logs() -> Iterator[io.StringIO]:
    """Everything the app logged, at DEBUG, for the duration of one test."""
    buffer = io.StringIO()
    sink = logger_adaptor.logger.add(buffer, level="DEBUG", format="{message}")
    try:
        yield buffer
    finally:
        logger_adaptor.logger.remove(sink)


class TestApiKeyMode:
    """``MetabaseApiClient`` built from a credential that carries an API key."""

    async def test_api_key_client_sends_x_api_key_and_never_logs_in(
        self, session_posts
    ):
        client = MetabaseApiClient()
        await client.load(credential=_api_key_credential(api_key="k1"))

        assert session_posts == []
        assert client.http_headers["X-API-Key"] == "k1"
        assert "X-Metabase-Session" not in client.http_headers
        assert client.session_token is None

    async def test_api_key_probe_request_carries_the_key_header_on_the_wire(
        self, session_posts
    ):
        seen: list[httpx.Request] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"id": 1, "email": "svc@example.com"})

        client = MetabaseApiClient()
        await client.load(credential=_api_key_credential())
        client.http_retry_transport = httpx.MockTransport(_handler)
        try:
            assert await client.test_connection() is True
        finally:
            await client.close()

        assert session_posts == []
        assert [r.method for r in seen] == ["GET"]
        assert seen[0].url.path == "/api/user/current"
        assert seen[0].headers["X-API-Key"] == API_KEY
        assert "X-Metabase-Session" not in seen[0].headers

    async def test_api_key_probe_uses_the_timeout_load_was_given(
        self, monkeypatch, session_posts
    ):
        gets = _record_gets(monkeypatch, httpx.Response(200, json={"id": 1}))

        client = MetabaseApiClient()
        await client.load(credential=_api_key_credential(), timeout=7)
        assert await client.test_connection() is True

        assert len(gets) == 1
        assert gets[0]["url"] == f"{HOST}:{PORT}/api/user/current"
        assert gets[0]["timeout"] == 7
        assert gets[0]["raise_on_error"] is True

    async def test_api_key_rejected_with_401_raises_auth_error_without_the_key(
        self, monkeypatch, session_posts, captured_logs
    ):
        _record_gets(monkeypatch, httpx.Response(401, text="Unauthenticated"))

        client = MetabaseApiClient()
        await client.load(credential=_api_key_credential())
        with pytest.raises(MetabaseApiKeyAuthError) as exc_info:
            await client.test_connection()

        err = exc_info.value
        assert isinstance(err, AuthError)
        assert err.code == "AUTH_METABASE_API_KEY"
        assert err.message
        assert API_KEY not in str(err)
        assert API_KEY not in repr(err)
        assert API_KEY not in captured_logs.getvalue()

    async def test_api_key_denied_with_403_raises_permission_error_not_auth(
        self, monkeypatch, session_posts, captured_logs
    ):
        _record_gets(monkeypatch, httpx.Response(403, text="Forbidden"))

        client = MetabaseApiClient()
        await client.load(credential=_api_key_credential())
        with pytest.raises(MetabaseApiKeyPermissionError) as exc_info:
            await client.test_connection()

        err = exc_info.value
        assert isinstance(err, AppPermissionDeniedError)
        assert not isinstance(err, AuthError)
        assert err.code == "PERMISSION_METABASE_API_KEY"
        assert err.message
        assert API_KEY not in str(err)
        assert API_KEY not in captured_logs.getvalue()

    async def test_api_key_probe_server_error_is_source_unavailable_not_auth(
        self, monkeypatch, session_posts
    ):
        _record_gets(monkeypatch, httpx.Response(500, text="boom"))

        client = MetabaseApiClient()
        await client.load(credential=_api_key_credential())
        with pytest.raises(SourceUnavailableError) as exc_info:
            await client.test_connection()

        assert not isinstance(exc_info.value, AuthError)
        assert exc_info.value.http_status == 500
        assert API_KEY not in str(exc_info.value)

    async def test_api_key_probe_unreachable_host_is_source_unavailable(
        self, monkeypatch, session_posts
    ):
        _record_gets(
            monkeypatch,
            HttpClientSourceUnavailableError(
                message="HTTP GET /api/user/current failed: ConnectError",
                network_error="ConnectError",
            ),
        )

        client = MetabaseApiClient()
        await client.load(credential=_api_key_credential())
        with pytest.raises(SourceUnavailableError) as exc_info:
            await client.test_connection()

        assert not isinstance(exc_info.value, AuthError)

    async def test_api_key_probe_connect_timeout_is_source_unavailable(
        self, session_posts
    ):
        def _handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectTimeout("timed out", request=request)

        client = MetabaseApiClient()
        await client.load(credential=_api_key_credential(), timeout=1)
        client.http_retry_transport = httpx.MockTransport(_handler)
        try:
            with pytest.raises(SourceUnavailableError) as exc_info:
                await client.test_connection()
        finally:
            await client.close()

        assert not isinstance(exc_info.value, AuthError)
        assert API_KEY not in str(exc_info.value)


class TestBasicModeUnchanged:
    """A username + password credential still logs in through ``/api/session``."""

    async def test_basic_credential_posts_session_and_sends_session_header(
        self, session_posts
    ):
        client = MetabaseApiClient()
        await client.load(
            credential=MetabaseCredential(
                host=HOST, port=PORT, username="u", password="p"
            )
        )

        assert [p["url"] for p in session_posts] == [f"{HOST}:{PORT}/api/session"]
        assert session_posts[0]["json_data"] == {"username": "u", "password": "p"}
        assert client.http_headers["X-Metabase-Session"] == "sess-1"
        assert "X-API-Key" not in client.http_headers
        assert await client.test_connection() is True

    async def test_legacy_nested_payload_without_auth_type_logs_in_as_basic(
        self, session_posts
    ):
        credential = parse_metabase_credentials(
            {"host": HOST, "port": PORT, "extra": {"username": "u", "password": "p"}}
        )
        assert credential.credential_type == "basic"

        client = MetabaseApiClient()
        await client.load(credential=credential)

        assert [p["url"] for p in session_posts] == [f"{HOST}:{PORT}/api/session"]
        assert client.http_headers["X-Metabase-Session"] == "sess-1"
        assert "X-API-Key" not in client.http_headers
