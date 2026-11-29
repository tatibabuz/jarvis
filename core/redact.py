"""Secret redaction applied to anything leaving the process
(Claude prompts and evidence, Telegram messages, audit log)."""
from __future__ import annotations
import re
from typing import Any

_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_\-]{16,}"),                       # OpenAI-style keys
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{16,}"),                   # Anthropic keys
    re.compile(r"(?<!\d)\d{8,12}:[A-Za-z0-9_\-]{30,}"),          # Telegram bot tokens (also inside /bot<token>/ URLs)
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),               # GitHub tokens
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b"),  # JWTs
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),                         # AWS access key IDs
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\b(password|passwd|secret|api[_-]?key|token|service_role_key)\s*[=:]\s*['\"]?[^\s'\"]{6,}"),
]

REDACTED = "[REDACTED]"


def redact(text: str) -> str:
    if not text:
        return text
    for p in _PATTERNS:
        text = p.sub(REDACTED, text)
    return text


def redact_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, dict):
        return {k: redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact_obj(v) for v in obj]
    return obj
