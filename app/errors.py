"""Domain-specific typed error subclasses for the Metabase connector.

The SDK's categorical leaf errors (``AuthError``, ``InvalidInputError``,
``SourceUnavailableError``, ...) are deliberately generic — each app is
expected to subclass the leaf that matches its failure's category and
override ``code`` so failures group meaningfully on dashboards instead of
collapsing every raise site of a category into one bucket.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

from application_sdk.errors import (
    AppPermissionDeniedError,
    AuthError,
    InvalidInputError,
    SourceUnavailableError,
)


@dataclass(kw_only=True)
class MetabaseSessionAuthError(AuthError):
    """``POST /api/session`` did not return a successful response.

    Carries a clean default ``message`` so the gate surfaces a stable sentence;
    the HTTP status rides in ``failure_reason`` / the ``cause`` chain, never the
    user-facing message.
    """

    message: str = "Metabase authentication failed."
    suggested_action: str | None = (
        "Verify the Metabase host, port, and credentials, then re-run preflight."
    )
    code: ClassVar[str] = "AUTH_METABASE_SESSION"


@dataclass(kw_only=True)
class MetabaseSessionMissingError(AuthError):
    """No Metabase session token is held (authentication did not complete)."""

    code: ClassVar[str] = "AUTH_METABASE_SESSION_MISSING"


@dataclass(kw_only=True)
class MetabaseClientNotInitializedError(InvalidInputError):
    """A Metabase client was requested but no credentials were supplied."""

    suggested_action: str | None = (
        "Provide valid Metabase credentials for this connection, then re-run preflight."
    )
    code: ClassVar[str] = "INVALID_INPUT_METABASE_CLIENT_NOT_INITIALIZED"


@dataclass(kw_only=True)
class MetabaseCredentialInputError(InvalidInputError):
    """Neither ``credential_ref`` nor ``inline_credentials`` was supplied."""

    code: ClassVar[str] = "INVALID_INPUT_METABASE_CREDENTIAL"


@dataclass(kw_only=True)
class UnsupportedCredentialsPayloadError(InvalidInputError):
    """The credentials payload is not a supported shape (dict / list)."""

    code: ClassVar[str] = "INVALID_INPUT_CREDENTIALS_PAYLOAD"


@dataclass(kw_only=True)
class MissingTypenameInputError(InvalidInputError):
    """``transform_data`` was called without a ``typename``."""

    code: ClassVar[str] = "INVALID_INPUT_MISSING_TYPENAME"


@dataclass(kw_only=True)
class MetabaseSourceUnavailableError(SourceUnavailableError):
    """A Metabase REST API call failed with a non-success HTTP response.

    Metabase is the customer-controlled source system this connector
    extracts from — not an Atlan-internal platform dependency — so this
    subclasses ``SourceUnavailableError`` (routes to ``Audience.USER``,
    retryable) rather than ``DependencyUnavailableError``.
    """

    suggested_action: str | None = (
        "Verify the Metabase host is reachable and the service is responding, "
        "then re-run preflight."
    )
    code: ClassVar[str] = "SOURCE_UNAVAILABLE_METABASE"


@dataclass(kw_only=True)
class MetabaseCollectionAccessError(AppPermissionDeniedError):
    """Metabase rejected the collection listing with 401/403 during preflight.

    Read access to ``/api/collection`` is the authorization gate for the whole
    run — collections are the root asset type. A permission failure here is
    the customer's to fix, so this inherits ``AppPermissionDeniedError``'s
    PERMISSION category / USER audience.
    """

    message: str = "Metabase denied access to the collection listing."
    suggested_action: str | None = (
        "Grant the connector's user read access to collections in Metabase, "
        "then re-run preflight."
    )
    code: ClassVar[str] = "PERMISSION_METABASE_COLLECTION"


@dataclass(kw_only=True)
class MetabaseNativeQueryPermissionError(AppPermissionDeniedError):
    """One or more databases lack native-query ``write`` permission.

    The connector needs native query editing permission to extract question
    SQL; a missing grant is customer-fixable, so this inherits
    ``AppPermissionDeniedError``'s PERMISSION category / USER audience. The
    offending database names ride in ``evidence`` via ``missing_databases``.
    """

    message: str = (
        "One or more Metabase databases are missing native query editing permission."
    )
    suggested_action: str | None = (
        "Grant native query editing (write) permission on the affected "
        "databases in Metabase, then re-run preflight."
    )
    code: ClassVar[str] = "PERMISSION_METABASE_NATIVE_QUERY"

    missing_databases: list[str] | None = None


@dataclass(kw_only=True)
class MetabaseDatabaseAccessError(AppPermissionDeniedError):
    """Metabase rejected the database listing with 403 during preflight.

    The native-query tier reads ``/api/database`` to check each database's
    native-query grant; a 403 there means the connector's user or API-key
    group may not see the databases at all. That is the customer's to fix, so
    this inherits ``AppPermissionDeniedError``'s PERMISSION category / USER
    audience.
    """

    message: str = "Metabase denied access to the database listing."
    suggested_action: str | None = (
        "Grant the connector's user or API-key group data access to the "
        "databases in Metabase, then re-run preflight."
    )
    code: ClassVar[str] = "PERMISSION_METABASE_DATABASE"


@dataclass(kw_only=True)
class MetabaseDashboardAccessError(AppPermissionDeniedError):
    """Metabase rejected the dashboard listing with 403 during preflight."""

    message: str = "Metabase denied access to the dashboard listing."
    suggested_action: str | None = (
        "Grant the connector's user or API-key group view access to the "
        "collections holding the dashboards in Metabase, then re-run preflight."
    )
    code: ClassVar[str] = "PERMISSION_METABASE_DASHBOARD"


@dataclass(kw_only=True)
class MetabaseApiKeyAuthError(AuthError):
    """Metabase rejected the API key (``401`` on the ``/api/user/current`` probe).

    The message never carries the key; the HTTP status rides in
    ``failure_reason``.
    """

    message: str = "Metabase rejected the API key."
    suggested_action: str | None = (
        "Verify the Metabase API key is correct and has not been revoked, "
        "then re-run preflight."
    )
    code: ClassVar[str] = "AUTH_METABASE_API_KEY"


@dataclass(kw_only=True)
class MetabaseApiKeyPermissionError(AppPermissionDeniedError):
    """Metabase accepted the API key but its group may not call the API (``403``)."""

    message: str = "Metabase denied the API key access to the API."
    suggested_action: str | None = (
        "Assign the API key to a Metabase group with access to the API, "
        "then re-run preflight."
    )
    code: ClassVar[str] = "PERMISSION_METABASE_API_KEY"


@dataclass(kw_only=True)
class MetabaseApiKeyMissingError(InvalidInputError):
    """The credential selects API-key mode but carries no key."""

    message: str = (
        "The Metabase credential uses API-key authentication but has no API key."
    )
    suggested_action: str | None = (
        "Enter the Metabase API key in the credential, then re-run preflight."
    )
    code: ClassVar[str] = "INVALID_INPUT_METABASE_API_KEY"
