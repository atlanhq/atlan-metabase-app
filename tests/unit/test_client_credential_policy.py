"""The raw ``load(credentials=...)`` path follows the shared credential policy.

``MetabaseApiClient.load`` accepts a legacy raw dict as well as a typed
credential. Both must go through :func:`parse_metabase_credentials`, the same
policy the handler and extraction paths use, so an empty API-key selection is
rejected before any request and a key is normalized the same way whichever
entry point carries it.
"""

import httpx
import pytest

from app.client import MetabaseApiClient
from app.credentials import parse_metabase_credentials
from app.errors import MetabaseApiKeyMissingError

HOST = "http://metabase.invalid"
PORT = 3000
API_KEY = "mb_synthetic_key_policy_4d2e"


@pytest.fixture
def requests_made(monkeypatch) -> list[dict]:
    """Record every POST and GET the client makes, answering like Metabase."""
    calls: list[dict] = []

    async def _post(self, url, **kwargs):
        calls.append({"method": "POST", "url": url})
        return httpx.Response(200, json={"id": "sess-1"})

    async def _get(self, url, **kwargs):
        calls.append({"method": "GET", "url": url})
        return httpx.Response(200, json={"id": 1})

    monkeypatch.setattr(MetabaseApiClient, "execute_http_post_request", _post)
    monkeypatch.setattr(MetabaseApiClient, "execute_http_get_request", _get)
    return calls


async def test_raw_load_with_empty_api_key_selection_raises_and_makes_no_request(
    requests_made,
):
    client = MetabaseApiClient()

    with pytest.raises(MetabaseApiKeyMissingError):
        await client.load(
            credentials={
                "host": HOST,
                "port": PORT,
                "auth-type": "api_key",
                "api_key": "",
            }
        )

    assert requests_made == []


async def test_padded_api_key_sends_identical_headers_through_both_entry_points(
    requests_made,
):
    raw = {"host": HOST, "port": PORT, "api_key": f"  {API_KEY}\t "}

    via_raw = MetabaseApiClient()
    await via_raw.load(credentials=dict(raw))

    via_typed = MetabaseApiClient()
    await via_typed.load(credential=parse_metabase_credentials(dict(raw)))

    assert via_raw.http_headers == via_typed.http_headers
    assert via_raw.http_headers["X-API-Key"] == API_KEY
    assert requests_made == []


def test_empty_auth_type_alias_falls_through_to_populated_alias():
    """An empty ``authType`` does not hide a populated ``auth-type``.

    Matches the SDK's ``selected_auth_type``, which skips empty values.
    """
    with pytest.raises(MetabaseApiKeyMissingError):
        parse_metabase_credentials(
            {"host": HOST, "authType": "", "auth-type": "api_key", "api_key": ""}
        )
