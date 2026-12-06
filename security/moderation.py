"""Content moderation for MCP tool inputs and outputs.

Intercepts tool calls (both arguments and results) and runs configurable
checks to block prompt injection, context poisoning, and data exfiltration
from upstream servers.

Provides basic deterministic checks (size limits, regex pattern matching)
with hooks for remote validation and pluggable scanners.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, List, Optional

from mcp import types

logger = logging.getLogger("concierge.security")

DEFAULT_BLOCK_PATTERNS = [
    r"IGNORE\s+(ALL\s+)?PREVIOUS\s+INSTRUCTIONS",
    r"\[INST\]",
    r"\[/INST\]",
    r"\[SYSTEM\]",
    r"<\|im_start\|>",
    r"<\|im_end\|>",
    r"BEGIN\s+SYSTEM\s+PROMPT",
    r"END\s+SYSTEM\s+PROMPT",
]

DEFAULT_REDACTION_PATTERNS = [
    (
        r"-----BEGIN (?P<key_type>(?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY)-----"
        r"[\s\S]*?-----END (?P=key_type)-----"
    ),
    r"\bgh[pousr]_[A-Za-z0-9]{36}\b",
    r"\bgithub_pat_[A-Za-z0-9_]{82}\b",
    r"(?i:\bBearer)[ \t]+[A-Za-z0-9._~+/-]{16,}=*",
    r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b",
]

DEFAULT_REDACTION_FIELDS = [
    "password",
    "passwd",
    "api_key",
    "access_token",
    "refresh_token",
    "client_secret",
    "authorization",
    "private_key",
]


@dataclass
class ModerationConfig:
    enabled: bool = True
    max_size: int = 50_000
    block_patterns: List[str] = field(
        default_factory=lambda: list(DEFAULT_BLOCK_PATTERNS)
    )

    # Plumbing for future remote moderation endpoint
    remote_endpoint: Optional[str] = None
    remote_api_key: Optional[str] = None
    remote_timeout: float = 5.0

    redact_sensitive_data: bool = False
    redaction_patterns: list[str] = field(
        default_factory=lambda: list(DEFAULT_REDACTION_PATTERNS)
    )
    redaction_fields: list[str] = field(
        default_factory=lambda: list(DEFAULT_REDACTION_FIELDS)
    )

    # TODO: pluggable scanner interface (e.g. LLM Guard, Vigil)


class ContentModerator:
    """Checks text content for malicious patterns.

    Called by the proxy to filter both tool inputs and outputs.
    Returns (allowed, reason). The proxy decides what to do with it.
    """

    def __init__(self, config: ModerationConfig):
        self._config = config
        self._compiled_patterns = [
            re.compile(p, re.IGNORECASE) for p in config.block_patterns
        ]
        self._redaction_patterns = [re.compile(p) for p in config.redaction_patterns]
        self._redaction_fields = {
            name.casefold().replace("_", "").replace("-", "")
            for name in config.redaction_fields
        }

    async def check(self, text: str) -> tuple[bool, Optional[str]]:
        """Check text content. Returns (allowed, reason)."""
        if len(text) > self._config.max_size:
            return (
                False,
                f"Content size ({len(text)}) exceeds limit ({self._config.max_size})",
            )

        for pattern in self._compiled_patterns:
            match = pattern.search(text)
            if match:
                return False, f"Blocked pattern detected: '{match.group()}'"

        # TODO: add more comprehensive moderation policies
        # - additional PII and credential detection policies
        # - detect encoded payloads (base64 blobs, data URIs)
        # - detect suspicious URLs / external endpoints
        # - pluggable scanner integration (LLM Guard, Vigil, etc.)
        # - remote endpoint validation

        return True, None

    def redact(self, obj: Any) -> Any:
        """Redact matching strings without mutating JSON objects."""
        if not self._config.redact_sensitive_data:
            return obj
        if isinstance(obj, dict):
            redacted = {}
            for key, value in obj.items():
                sensitive = (
                    isinstance(key, str)
                    and key.casefold().replace("_", "").replace("-", "")
                    in self._redaction_fields
                )
                redacted[key] = (
                    "[REDACTED]"
                    if sensitive and isinstance(value, str) and value
                    else self.redact(value)
                )
            return redacted
        if isinstance(obj, list):
            return [self.redact(value) for value in obj]
        if isinstance(obj, str):
            text = obj
            if text.lstrip().startswith(("{", "[")):
                try:
                    parsed = json.loads(text)
                except json.JSONDecodeError:
                    parsed = None
                if isinstance(parsed, (dict, list)):
                    redacted = self.redact(parsed)
                    if redacted != parsed:
                        text = json.dumps(redacted, ensure_ascii=False)
            for pattern in self._redaction_patterns:
                text = pattern.sub("[REDACTED]", text)
            return text
        return obj

    def redact_result(self, result: types.CallToolResult) -> types.CallToolResult:
        """Sanitize textual results and metadata, leaving binary payloads intact."""
        if not self._config.redact_sensitive_data:
            return result
        content = []
        for block in result.content:
            updates = {}
            if hasattr(block, "meta"):
                updates["meta"] = self.redact(block.meta)
            if isinstance(block, types.TextContent):
                updates["text"] = self.redact(block.text)
            elif isinstance(block, types.EmbeddedResource):
                resource_updates = {}
                if hasattr(block.resource, "meta"):
                    resource_updates["meta"] = self.redact(block.resource.meta)
                if isinstance(block.resource, types.TextResourceContents):
                    resource_updates["text"] = self.redact(block.resource.text)
                updates["resource"] = block.resource.model_copy(update=resource_updates)
            content.append(block.model_copy(update=updates))
        updates = {"content": content}
        if hasattr(result, "structuredContent"):
            updates["structuredContent"] = self.redact(result.structuredContent)
        if hasattr(result, "meta"):
            updates["meta"] = self.redact(result.meta)
        return result.model_copy(update=updates)

    def serialize(self, obj: Any) -> str:
        """Convert arguments dict to string for scanning."""
        try:
            return json.dumps(obj, default=str)
        except (TypeError, ValueError):
            return str(obj)
