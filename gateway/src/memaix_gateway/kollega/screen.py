# SPDX-License-Identifier: AGPL-3.0-or-later
"""Input screening for kollega_ask text fields (question, context, expected_output).

Three independent checks, all of them fail closed with a FIXED error code (the text itself is never put in an error,
the audit log or the queue when a check fails):
  * size caps (characters);
  * control characters: C0/C1 controls other than tab/newline/CR, lone surrogates and the bidirectional overrides
    (they can hide or reorder text for a human reader) are refused;
  * secret scan: well-known key shapes, JWTs, private keys and ``password=``-style assignments are refused with
    `secret_suspected`. This is a help, not a guarantee: a secret in a shape we do not know passes. The point is that
    ChatGPT/Claude should not be able to ship credentials through the relay by accident."""

from __future__ import annotations

import re
import unicodedata

from .store import KollegaError

_ALLOWED_CONTROL = {"\n", "\r", "\t"}
_BIDI = set("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\u200e\u200f\u061c")

_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}"),  # JWT
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),  # AWS access key id
    re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}"),  # OpenAI / Anthropic style
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"),  # GitHub tokens
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}"),
    re.compile(r"\bxox[abpsr]-[A-Za-z0-9-]{10,}"),  # Slack
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"),  # Google API key
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{20,}"),
    re.compile(
        r"(?i)\b(?:pass(?:word|wd)?|secret|token|api[_-]?key|client[_-]?secret|private[_-]?key)\b\s*[:=]\s*[\"']?[^\s\"']{6,}"
    ),
)


def check_text(text: str, *, code: str, limit: int, required: bool) -> None:
    """Raise KollegaError(``code``-specific) for a bad string. ``code`` is the field's `bad_<field>` code."""
    if not isinstance(text, str):
        raise KollegaError(code)
    if required and not text.strip():
        raise KollegaError(code)
    if len(text) > limit:
        raise KollegaError("too_long")
    for ch in text:
        cat = unicodedata.category(ch)
        if (cat == "Cc" and ch not in _ALLOWED_CONTROL) or cat == "Cs" or ch in _BIDI:
            raise KollegaError("bad_chars")


def scan_secret(text: str) -> None:
    for pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            raise KollegaError("secret_suspected")
