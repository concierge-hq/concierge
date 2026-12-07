"""Sensitive-data redaction for upstream MCP results."""

import asyncio
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from concierge.proxy import SessionPool, SessionState, install_proxy_handlers
from concierge.security import ContentModerator, ModerationConfig
from concierge.security.moderation import DEFAULT_REDACTION_PATTERNS
from mcp import types
from mcp.server.lowlevel.server import request_ctx

GITHUB_TOKEN = "ghp_" + "A" * 36
PRIVATE_KEY = (
    "-----BEGIN PRIVATE KEY-----\nnot-a-real-private-key\n-----END PRIVATE KEY-----"
)


def moderator(**kwargs):
    return ContentModerator(ModerationConfig(redact_sensitive_data=True, **kwargs))


@pytest.mark.parametrize(
    "secret",
    [
        GITHUB_TOKEN,
        "github_pat_" + "A" * 22 + "_" + "B" * 59,
        PRIVATE_KEY,
        "Bearer " + "A" * 24,
        "eyJhbGciOiJub25lIn0.eyJzdWIiOiJ0ZXN0In0.fake-signature",
    ],
)
def test_supported_credentials_are_redacted(secret):
    text = f"before {secret} after {secret}"
    assert moderator().redact(text) == "before [REDACTED] after [REDACTED]"


def test_nested_json_redaction_preserves_shape_and_original():
    original = {
        "items": [
            {"apiKey": "opaque-test-key", "count": 2, "enabled": True},
            {"nested": {"CLIENT-SECRET": "opaque-test-secret", "empty": None}},
        ],
        "message": f"token {GITHUB_TOKEN}",
    }
    result = moderator().redact(original)
    assert result == {
        "items": [
            {"apiKey": "[REDACTED]", "count": 2, "enabled": True},
            {"nested": {"CLIENT-SECRET": "[REDACTED]", "empty": None}},
        ],
        "message": "token [REDACTED]",
    }
    assert original["items"][0]["apiKey"] == "opaque-test-key"
    assert original["message"] == f"token {GITHUB_TOKEN}"


def test_json_text_stays_valid_and_clean_text_is_unchanged():
    scanner = moderator()
    source = '{"password": "opaque-test-password", "count": 2}'
    assert json.loads(scanner.redact(source)) == {
        "password": "[REDACTED]",
        "count": 2,
    }
    clean = '{ "items": [{"name": "Laptop", "count": 2}], "ok": true }'
    assert scanner.redact(clean) == clean
    assert scanner.redact("{not-json but ordinary text") == (
        "{not-json but ordinary text"
    )


def test_pii_is_optional_and_custom_rules_extend_defaults():
    email = "person@example.test"
    assert moderator().redact(email) == email
    scanner = moderator(
        redaction_patterns=[
            *DEFAULT_REDACTION_PATTERNS,
            r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b",
        ],
        redaction_fields=["email"],
    )
    assert scanner.redact(f"{email} {GITHUB_TOKEN}") == "[REDACTED] [REDACTED]"
    assert scanner.redact({"email": "custom-address"}) == {"email": "[REDACTED]"}


def test_invalid_custom_pattern_is_not_silently_ignored():
    with pytest.raises(re.error):
        moderator(redaction_patterns=["["])


def test_result_redacts_text_resources_and_metadata_not_binary_data():
    original = types.CallToolResult(
        content=[
            types.TextContent(
                type="text",
                text=GITHUB_TOKEN,
                _meta={"access_token": "opaque-test-token"},
            ),
            types.EmbeddedResource(
                type="resource",
                resource=types.TextResourceContents(
                    uri="file:///test.txt",
                    text=PRIVATE_KEY,
                    _meta={"password": "opaque-test-password"},
                ),
            ),
            types.ImageContent(type="image", data="aGVsbG8=", mimeType="image/png"),
            types.EmbeddedResource(
                type="resource",
                resource=types.BlobResourceContents(
                    uri="file:///test.bin", blob="aGVsbG8="
                ),
            ),
        ],
        structuredContent={"items": [{"api_key": "opaque-test-key"}]},
        _meta={"client_secret": "opaque-test-secret"},
        isError=True,
    )
    result = moderator().redact_result(original)
    assert result.content[0].text == "[REDACTED]"
    assert result.content[0].meta == {"access_token": "[REDACTED]"}
    assert result.content[1].resource.text == "[REDACTED]"
    assert result.content[1].resource.meta == {"password": "[REDACTED]"}
    assert result.content[2] == original.content[2]
    assert result.content[3] == original.content[3]
    assert result.structuredContent == {"items": [{"api_key": "[REDACTED]"}]}
    assert result.meta == {"client_secret": "[REDACTED]"}
    assert result.isError
    assert original.content[0].text == GITHUB_TOKEN
    assert original.structuredContent["items"][0]["api_key"] == "opaque-test-key"
    assert (
        types.CallToolResult.model_validate(result.model_dump(by_alias=True)) == result
    )


@pytest.fixture
def proxy_factory(monkeypatch):
    def create(config, result):
        conn = SimpleNamespace(call_tool=AsyncMock(return_value=result))
        state = SessionState()
        state.tool_to_conn["upstream_tool"] = conn
        state.tool_to_upstream_name["upstream_tool"] = "actual_upstream_tool"
        monkeypatch.setattr(
            SessionPool, "get_session_state", AsyncMock(return_value=state)
        )
        local_handler = AsyncMock(return_value=types.ServerResult(result))
        handlers = {types.CallToolRequest: local_handler}
        instance = SimpleNamespace(
            _upstream_servers=["https://upstream.example/mcp"],
            _server=SimpleNamespace(
                _mcp_server=SimpleNamespace(request_handlers=handlers)
            ),
            _tool_patches=[],
            _moderator=(
                ContentModerator(config) if config and config.enabled else None
            ),
        )
        install_proxy_handlers(instance)

        async def call(arguments=None, name="upstream_tool"):
            token = request_ctx.set(SimpleNamespace(request=None, session=None))
            try:
                return await handlers[types.CallToolRequest](
                    types.CallToolRequest(
                        method="tools/call",
                        params=types.CallToolRequestParams(
                            name=name, arguments=arguments
                        ),
                    )
                )
            finally:
                request_ctx.reset(token)

        return SimpleNamespace(call=call, conn=conn, local_handler=local_handler)

    return create


@pytest.mark.parametrize(
    "config,expected",
    [
        (None, GITHUB_TOKEN),
        (ModerationConfig(), GITHUB_TOKEN),
        (
            ModerationConfig(enabled=False, redact_sensitive_data=True),
            GITHUB_TOKEN,
        ),
        (ModerationConfig(redact_sensitive_data=True), "[REDACTED]"),
    ],
)
def test_proxy_redaction_is_opt_in_and_inputs_are_unchanged(
    proxy_factory, config, expected
):
    upstream_result = types.CallToolResult(
        content=[types.TextContent(type="text", text=GITHUB_TOKEN)],
        structuredContent={"token": GITHUB_TOKEN},
    )
    proxy = proxy_factory(config, upstream_result)
    arguments = {"api_key": GITHUB_TOKEN}
    result = asyncio.run(proxy.call(arguments))
    assert result.root.content[0].text == expected
    assert result.root.structuredContent == {"token": expected}
    proxy.conn.call_tool.assert_awaited_once_with("actual_upstream_tool", arguments)
    assert upstream_result.content[0].text == GITHUB_TOKEN


@pytest.mark.parametrize("phase", ["input", "output"])
def test_blocked_responses_do_not_echo_detected_credentials(proxy_factory, phase):
    config = ModerationConfig(
        redact_sensitive_data=True,
        block_patterns=[r"ghp_[A-Za-z0-9]{36}"],
    )
    upstream_result = types.CallToolResult(
        content=[types.TextContent(type="text", text=GITHUB_TOKEN)]
    )
    proxy = proxy_factory(config, upstream_result)
    arguments = {"token": GITHUB_TOKEN} if phase == "input" else {}
    result = asyncio.run(proxy.call(arguments))
    assert result.root.isError
    assert "[BLOCKED]" in result.root.content[0].text
    assert "[REDACTED]" in result.root.content[0].text
    assert GITHUB_TOKEN not in result.root.content[0].text
    if phase == "input":
        proxy.conn.call_tool.assert_not_awaited()
    else:
        proxy.conn.call_tool.assert_awaited_once()


def test_local_tool_results_remain_unchanged(proxy_factory):
    original = types.CallToolResult(
        content=[types.TextContent(type="text", text=GITHUB_TOKEN)]
    )
    proxy = proxy_factory(ModerationConfig(redact_sensitive_data=True), original)
    result = asyncio.run(proxy.call(name="local"))
    assert result.root == original
    proxy.local_handler.assert_awaited_once()
    proxy.conn.call_tool.assert_not_awaited()
