"""Metabase REST API client with session-token or API-key authentication."""

from __future__ import annotations

from typing import Any, Optional

from application_sdk.clients.base import BaseClient
from application_sdk.credentials.types import ApiKeyCredential
from application_sdk.observability.logger_adaptor import get_logger

from app.constants import MetabaseUrls
from app.contracts import MetabaseCredential
from app.credentials import parse_metabase_credentials
from app.errors import (
    MetabaseApiKeyAuthError,
    MetabaseApiKeyPermissionError,
    MetabaseSessionAuthError,
    MetabaseSessionMissingError,
    MetabaseSourceUnavailableError,
)

logger = get_logger(__name__)


class MetabaseApiClient(BaseClient):
    """Client for Metabase API interactions.

    Basic (username + password) flow, mirroring ``restCredentialTemplate`` curl:

    1. ``load()`` calls ``_authenticate()``, which POSTs credentials to
       ``/api/session`` and stores the returned session token.
    2. All subsequent requests include the header
       ``X-Metabase-Session: <token>`` via ``self.http_headers``.
    3. ``test_connection()`` verifies that a session token was obtained.

    API-key flow, when the credential's ``credential_type`` is ``api_key``:

    1. ``load()`` makes no login call; every request carries ``X-API-Key``
       from the SDK's ``ApiKeyCredential.to_headers()``.
    2. ``test_connection()`` probes ``GET /api/user/current``, bounded by
       ``auth_timeout``: ``401`` is an auth failure, ``403`` a permission one.
    """

    #: Deadline for the session POST, in seconds. A class attribute, not set
    #: only in ``load()``, so ``_authenticate`` is well-defined for a client
    #: built directly (the extraction tasks and this app's client tests both
    #: do that). ``load(timeout=...)`` overrides it per instance.
    auth_timeout: int = 30

    #: True once ``load()`` saw an API-key credential. A class attribute for
    #: the same reason as ``auth_timeout``: a client built directly is basic.
    api_key_mode: bool = False

    async def load(self, **kwargs: Any) -> None:
        """Initialize the client with a typed ``MetabaseCredential``.

        Accepts either ``credential`` (preferred, typed) or ``credentials``
        (legacy dict). The legacy dict form is kept for backward compatibility
        with tests; new code paths should pass the typed credential. It goes
        through :func:`parse_metabase_credentials`, the same policy as the
        handler and extraction paths, so an empty API-key selection raises
        :class:`MetabaseApiKeyMissingError` before any request.
        """
        credential = kwargs.get("credential")
        if credential is None:
            credential = parse_metabase_credentials(kwargs.get("credentials", {}))

        self.host: str = credential.host
        self.port: int = credential.port
        self.username: Optional[str] = credential.username
        self.password: Optional[str] = credential.password
        self.session_token: Optional[str] = None
        self.api_key_mode = credential.credential_type == "api_key"
        # Preflight hands down what remains of ``PreflightInput.timeout_seconds``
        # so authentication is bounded by the gate's budget like every other
        # probe; every other caller keeps the class default.
        self.auth_timeout = int(kwargs.get("timeout", type(self).auth_timeout))

        if self.api_key_mode:
            self.http_headers = {
                **ApiKeyCredential(api_key=credential.api_key).to_headers(),
                "Content-Type": "application/json",
            }
            logger.info("MetabaseApiClient loaded for host: %s (API key)", self.host)
            return

        await self._authenticate()

        self.http_headers = {
            "X-Metabase-Session": self.session_token,
            "Content-Type": "application/json",
        }
        logger.info("MetabaseApiClient loaded for host: %s", self.host)

    async def _authenticate(self) -> None:
        """Obtain a Metabase session token via ``POST /api/session``."""
        url = MetabaseUrls.session(self.host, self.port)
        payload = {"username": self.username, "password": self.password}

        response = await self.execute_http_post_request(
            url=url,
            json_data=payload,
            timeout=self.auth_timeout,
        )

        if response is None or not response.is_success:
            status = response.status_code if response else "No response"
            raise MetabaseSessionAuthError(
                auth_method="session-token",
                principal=self.username,
                failure_reason=str(status),
            )

        self.session_token = response.json()["id"]
        logger.info("Metabase session token obtained successfully")

    async def test_connection(self) -> bool:
        """Verify that the client is authenticated.

        Basic mode checks that a session token is held. API-key mode probes
        ``GET /api/user/current`` with the key: a ``401`` raises
        :class:`MetabaseApiKeyAuthError`, a ``403``
        :class:`MetabaseApiKeyPermissionError`, and a host that does not answer
        in ``auth_timeout`` a ``SourceUnavailableError`` from the SDK helper.
        """
        if self.api_key_mode:
            await self._probe_api_key()
            return True
        if not self.session_token:
            raise MetabaseSessionMissingError(
                message="No session token available — authentication did not succeed",
                auth_method="session-token",
                principal=self.username,
            )
        return True

    async def _probe_api_key(self) -> None:
        """Make one authenticated request with the API key; raise typed on failure."""
        response = await self.execute_http_get_request(
            url=MetabaseUrls.current_user(self.host, self.port),
            timeout=self.auth_timeout,
            raise_on_error=True,
        )
        if response.status_code == 401:
            raise MetabaseApiKeyAuthError(
                auth_method="api-key", failure_reason=str(response.status_code)
            )
        if response.status_code == 403:
            raise MetabaseApiKeyPermissionError(resource="/api/user/current")
        if not response.is_success:
            raise MetabaseSourceUnavailableError(
                message=f"Metabase API-key check failed — HTTP {response.status_code}",
                source_type="metabase",
                endpoint="/api/user/current",
                http_status=response.status_code,
            )

    async def close(self) -> None:
        """Clear the session token and release the HTTP connection pool.

        Metabase has no logout endpoint, so the token is just dropped. The
        parent ``close()`` then releases ``BaseClient``'s shared connection
        pool. Called by ``MetabaseHandler`` in ``finally`` blocks once it is
        done with a client it built.
        """
        self.session_token = None
        await super().close()


# ---------------------------------------------------------------------------
# Module-level factory — single source of truth used by handler and app.
# ---------------------------------------------------------------------------


async def build_client(
    credential: MetabaseCredential, *, timeout: int = 30
) -> MetabaseApiClient:
    """Build and authenticate a :class:`MetabaseApiClient` from a typed credential.

    Defined at module level (not on the handler / app) so the handler and the
    workflow tasks share one credential → client path. Reviewers on the MSSQL
    v3 PR flagged a duplicated ``_build_client`` body as a top-finding;
    this helper avoids that.

    ``timeout`` bounds the session POST. Preflight passes what remains of the
    gate's budget so authentication cannot outlive it; extraction tasks keep
    the 30s default.
    """
    client = MetabaseApiClient()
    await client.load(credential=credential, timeout=timeout)
    return client
