"""Unit tests for app/credentials.py."""

from __future__ import annotations

import pytest
from application_sdk.credentials import expand_dotted_keys, route_credentials
from application_sdk.credentials.ref import CredentialRef
from application_sdk.credentials.spec import AgentCredentialSpec
from application_sdk.errors import InvalidInputError
from application_sdk.handler.contracts import HandlerCredential

from app.contracts import MetabaseInput
from app.credentials import MetabaseCredential, parse_metabase_credentials
from app.errors import MetabaseApiKeyMissingError


class TestRouteCredentials:
    """``MetabaseInput`` routes through the SDK's ``route_credentials`` (FND-2949)."""

    def test_metabase_credential_ref_takes_precedence(self):
        ref = CredentialRef(name="x", credential_type="basic", credential_guid="g")
        inp = MetabaseInput(metabase_credential=ref, credential_guid="other")
        out_ref, inline = route_credentials(inp)
        assert out_ref is ref
        assert inline == {}

    def test_credential_guid_creates_ref(self):
        inp = MetabaseInput(credential_guid="guid-123")
        out_ref, inline = route_credentials(inp)
        assert out_ref is not None
        # The auth scheme is decided at resolution time from the credential
        # row, so the routed ref carries credential_type="unknown".
        assert out_ref.credential_type == "unknown"
        assert out_ref.credential_guid == "guid-123"
        assert inline == {}

    def test_agent_json_routes_agent(self):
        spec = AgentCredentialSpec.model_validate(
            {
                "agent-name": "some-agent",
                "secret-manager": "awssecretmanager",
                "secret-path": "atlan/dev/test",
                "auth-type": "basic",
            }
        )
        inp = MetabaseInput(extraction_method="agent", agent_json=spec)
        out_ref, _ = route_credentials(inp)
        assert out_ref is not None
        assert out_ref.agent_spec == spec

    def test_credentials_list_flattens_to_inline(self):
        inp = MetabaseInput(
            credentials=[
                {"key": "host", "value": "http://localhost"},
                {"key": "port", "value": "3000"},
                {"key": "username", "value": "u"},
                {"key": "password", "value": "p"},
            ]
        )
        out_ref, inline = route_credentials(inp)
        assert out_ref is None
        assert inline == {
            "host": "http://localhost",
            "port": "3000",
            "username": "u",
            "password": "p",
        }

    def test_credentials_dict_passes_through(self):
        inp = MetabaseInput(credentials={"host": "h", "port": 3000})
        out_ref, inline = route_credentials(inp)
        assert out_ref is None
        assert inline == {"host": "h", "port": 3000}

    def test_extra_prefixed_pairs_parse_after_expansion(self):
        # The HTTP-layer ``extra.<k>`` convention now works on the inline path:
        # inline credentials travel flat and expand back to a nested ``extra``,
        # the shape parse_metabase_credentials reads on the credential-ref path.
        inp = MetabaseInput(
            credentials=[
                {"key": "host", "value": "http://x"},
                {"key": "extra.username", "value": "u"},
                {"key": "extra.password", "value": "p"},
            ]
        )
        _, inline = route_credentials(inp)
        cred = parse_metabase_credentials(expand_dotted_keys(inline))
        assert (cred.host, cred.username, cred.password) == ("http://x", "u", "p")

    def test_no_credentials_returns_empty_inline(self):
        out_ref, inline = route_credentials(MetabaseInput())
        assert out_ref is None
        assert inline == {}


class TestParseMetabaseCredentials:
    def test_empty_dict_returns_default_credential(self):
        cred = parse_metabase_credentials({})
        assert isinstance(cred, MetabaseCredential)
        assert cred.host == ""
        assert cred.port == 443
        assert cred.username == ""
        assert cred.password == ""

    def test_flat_dict_shape(self):
        cred = parse_metabase_credentials(
            {"host": "http://x", "port": 3000, "username": "u", "password": "p"}
        )
        assert cred.host == "http://x"
        assert cred.port == 3000
        assert cred.username == "u"
        assert cred.password == "p"

    def test_nested_extra_dict_shape(self):
        cred = parse_metabase_credentials(
            {"host": "h", "extra": {"username": "u", "password": "p"}}
        )
        assert cred.host == "h"
        assert cred.username == "u"
        assert cred.password == "p"

    def test_string_json_extra_is_decoded(self):
        cred = parse_metabase_credentials(
            {"host": "h", "extra": '{"username": "u", "password": "p"}'}
        )
        assert cred.username == "u"
        assert cred.password == "p"

    def test_invalid_string_extra_is_ignored(self):
        cred = parse_metabase_credentials(
            {"host": "h", "username": "u", "extra": "not-json"}
        )
        assert cred.host == "h"
        assert cred.username == "u"

    def test_port_under_extra_is_picked_up(self):
        cred = parse_metabase_credentials(
            {"host": "h", "extra": {"port": "8080", "username": "u"}}
        )
        assert cred.port == 8080
        assert cred.username == "u"

    def test_none_port_falls_back_to_443(self):
        cred = parse_metabase_credentials({"host": "h", "port": None})
        assert cred.port == 443

    def test_unparseable_port_falls_back_to_443(self):
        cred = parse_metabase_credentials({"host": "h", "port": "abc"})
        assert cred.port == 443

    def test_handler_credential_list_with_extra_prefix(self):
        raw = [
            HandlerCredential(key="host", value="h"),
            HandlerCredential(key="extra.username", value="u"),
            HandlerCredential(key="extra.password", value="p"),
            HandlerCredential(key="extra.port", value="9000"),
        ]
        cred = parse_metabase_credentials(raw)
        assert cred.host == "h"
        assert cred.username == "u"
        assert cred.password == "p"
        assert cred.port == 9000

    def test_handler_credential_list_flat_keys(self):
        raw = [
            HandlerCredential(key="host", value="h"),
            HandlerCredential(key="username", value="u"),
        ]
        cred = parse_metabase_credentials(raw)
        assert cred.host == "h"
        assert cred.username == "u"

    def test_already_typed_credential_passes_through(self):
        original = MetabaseCredential(host="h", username="u", password="p", port=1234)
        result = parse_metabase_credentials(original)
        assert result is original

    def test_unsupported_payload_type_raises(self):
        with pytest.raises(InvalidInputError, match="Unsupported credentials payload"):
            parse_metabase_credentials(42)  # type: ignore[arg-type]


class TestApiKeyCredential:
    """``api_key`` parsing and the credential's reported auth mode."""

    KEY = "mb_synthetic_key_k1_7f3a9c"

    def test_flat_api_key_is_read_and_selects_api_key_mode(self):
        cred = parse_metabase_credentials({"host": "h", "api_key": self.KEY})
        assert cred.api_key == self.KEY
        assert cred.credential_type == "api_key"

    def test_nested_extra_api_key_is_read(self):
        cred = parse_metabase_credentials(
            {"host": "h", "authType": "api_key", "extra": {"api_key": self.KEY}}
        )
        assert cred.api_key == self.KEY
        assert cred.credential_type == "api_key"

    def test_extra_prefixed_handler_credential_api_key_is_read(self):
        raw = [
            HandlerCredential(key="host", value="h"),
            HandlerCredential(key="authType", value="api_key"),
            HandlerCredential(key="extra.api_key", value=self.KEY),
        ]
        cred = parse_metabase_credentials(raw)
        assert cred.host == "h"
        assert cred.api_key == self.KEY
        assert cred.credential_type == "api_key"

    def test_extra_prefixed_inline_api_key_parses_after_expansion(self):
        inp = MetabaseInput(
            credentials=[
                {"key": "host", "value": "http://x"},
                {"key": "extra.api_key", "value": self.KEY},
            ]
        )
        _, inline = route_credentials(inp)
        cred = parse_metabase_credentials(expand_dotted_keys(inline))
        assert cred.api_key == self.KEY
        assert cred.credential_type == "api_key"

    def test_no_api_key_is_basic(self):
        cred = parse_metabase_credentials(
            {"host": "h", "extra": {"username": "u", "password": "p"}}
        )
        assert cred.api_key == ""
        assert cred.credential_type == "basic"

    def test_empty_payload_is_basic(self):
        assert parse_metabase_credentials({}).credential_type == "basic"

    def test_null_api_key_without_auth_type_is_basic(self):
        cred = parse_metabase_credentials(
            {"host": "h", "username": "u", "password": "p", "api_key": None}
        )
        assert cred.api_key == ""
        assert cred.credential_type == "basic"

    def test_without_auth_type_a_key_selects_api_key_mode(self):
        cred = parse_metabase_credentials(
            {"host": "h", "username": "u", "password": "p", "api_key": self.KEY}
        )
        assert cred.credential_type == "api_key"

    @pytest.mark.parametrize("auth_key", ["authType", "auth-type", "auth_type"])
    @pytest.mark.parametrize("key_in_extra", [False, True])
    def test_explicit_basic_ignores_a_leftover_api_key(self, auth_key, key_in_extra):
        creds = {"username": "u", "password": "p", "api_key": self.KEY}
        raw = {
            "host": "h",
            auth_key: "basic",
            **({"extra": creds} if key_in_extra else creds),
        }
        cred = parse_metabase_credentials(raw)
        assert cred.credential_type == "basic"
        assert cred.api_key == ""
        assert cred.username == "u"

    @pytest.mark.parametrize("auth_key", ["authType", "auth-type", "auth_type"])
    def test_explicit_api_key_type_selects_api_key_mode_with_basic_fields_set(
        self, auth_key
    ):
        cred = parse_metabase_credentials(
            {
                "host": "h",
                auth_key: "api_key",
                "extra": {"username": "u", "password": "p", "api_key": self.KEY},
            }
        )
        assert cred.credential_type == "api_key"
        assert cred.api_key == self.KEY

    def test_handler_credential_basic_ignores_a_leftover_api_key(self):
        raw = [
            HandlerCredential(key="host", value="h"),
            HandlerCredential(key="authType", value="basic"),
            HandlerCredential(key="extra.username", value="u"),
            HandlerCredential(key="extra.password", value="p"),
            HandlerCredential(key="extra.api_key", value=self.KEY),
        ]
        cred = parse_metabase_credentials(raw)
        assert cred.credential_type == "basic"
        assert cred.api_key == ""

    def test_typed_credential_reports_its_mode(self):
        assert MetabaseCredential(api_key=self.KEY).credential_type == "api_key"
        assert MetabaseCredential(username="u", password="p").credential_type == (
            "basic"
        )

    @pytest.mark.parametrize("auth_key", ["authType", "auth-type", "auth_type"])
    @pytest.mark.parametrize("api_key", [None, "", "   "])
    def test_api_key_mode_without_a_key_raises_typed_missing_error(
        self, auth_key, api_key
    ):
        raw = {"host": "h", auth_key: "api_key", "extra": {"api_key": api_key}}
        with pytest.raises(MetabaseApiKeyMissingError) as exc_info:
            parse_metabase_credentials(raw)
        assert isinstance(exc_info.value, InvalidInputError)
        assert exc_info.value.code == "INVALID_INPUT_METABASE_API_KEY"
        assert exc_info.value.message

    def test_api_key_mode_with_absent_key_field_raises_missing_error(self):
        raw = [
            HandlerCredential(key="host", value="h"),
            HandlerCredential(key="authType", value="api_key"),
        ]
        with pytest.raises(MetabaseApiKeyMissingError):
            parse_metabase_credentials(raw)


class TestApiKeyFromPasswordField:
    """The credential form delivers the API key as ``password``."""

    KEY = "mb_synthetic_key_k2_41d8e0"

    def test_handler_credential_list_password_is_the_api_key(self):
        raw = [
            HandlerCredential(key="host", value="https://h"),
            HandlerCredential(key="port", value="443"),
            HandlerCredential(key="authType", value="api_key"),
            HandlerCredential(key="password", value=self.KEY),
        ]
        cred = parse_metabase_credentials(raw)
        assert cred.credential_type == "api_key"
        assert cred.api_key == self.KEY
        assert cred.password == ""
        assert cred.username == ""

    def test_dict_password_is_the_api_key(self):
        cred = parse_metabase_credentials(
            {
                "host": "https://h",
                "port": 443,
                "authType": "api_key",
                "password": self.KEY,
                "extra": {},
            }
        )
        assert cred.credential_type == "api_key"
        assert cred.api_key == self.KEY
        assert cred.password == ""

    @pytest.mark.parametrize("password", [None, "", "   "])
    def test_api_key_mode_with_empty_password_and_no_key_raises(self, password):
        raw = {"host": "h", "authType": "api_key", "password": password, "extra": {}}
        with pytest.raises(MetabaseApiKeyMissingError):
            parse_metabase_credentials(raw)

    def test_basic_mode_keeps_username_and_password(self):
        cred = parse_metabase_credentials(
            {"host": "h", "authType": "basic", "username": "u", "password": "p"}
        )
        assert cred.credential_type == "basic"
        assert cred.username == "u"
        assert cred.password == "p"
        assert cred.api_key == ""
