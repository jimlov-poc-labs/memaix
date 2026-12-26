# SPDX-License-Identifier: AGPL-3.0-or-later
"""Input screening for kollega_ask text fields (question, context, expected_output).

Three independent checks, all of them fail closed with a FIXED error code (the text itself is never put in an error,
the audit log or the queue when a check fails):
  * size caps (characters);
  * control characters: C0/C1 controls other than tab/newline/CR, lone surrogates, the bidirectional overrides and the
    invisible Unicode tag characters (they can hide or reorder text for a human reader) are refused;
  * secret scan: well-known key shapes, JWTs, private keys, URLs with a password and secret-NAMED assignments with a
    secret-LOOKING value are refused with `secret_suspected`, after normalising the text (see `normalise`). This is a
    help, not a guarantee: a secret in a shape we do not know passes. The point is that ChatGPT/Claude should not be
    able to ship credentials through the relay by accident."""

from __future__ import annotations

import re
import unicodedata

from .store import KollegaError

_ALLOWED_CONTROL = {"\n", "\r", "\t"}
_BIDI = set("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\u200e\u200f\u061c")

# ---- secret scan ---------------------------------------------------------------------------------------------------
# Two kinds of rule. (1) Fixed shapes of well-known credentials: any occurrence is refused. (2) "name = value"
# assignments: refused only when the NAME says secret AND the VALUE looks like one (see _value_looks_secret), so code
# such as `token = get_access_token()`, `token: string` or `secret = os.environ[...]` passes while
# `DB_PASSWORD=Xk3...` or `"password": "..."` does not.
_SHAPE_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}"),  # JWT
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),  # AWS access key id
    re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}"),  # OpenAI / Anthropic style
    re.compile(r"\b[sr]k_live_[A-Za-z0-9]{16,}"),  # Stripe-style live secret / restricted keys
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"),  # GitHub tokens
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),  # Slack
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"),  # Google API key
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{20,}"),
    # user:password@host inside a URL (database, broker, git remote ...): a non-empty password part
    re.compile(r"(?i)\b[a-z][a-z0-9+.-]{1,20}://[^\s/:@]{1,64}:[^\s/@{}<>$]{3,128}@[^\s/@]+"),
)

# The NAME of an assignment. The prefix (DB_, AWS_, my...) and a quote around the name (JSON) are allowed; both are
# bounded so a long run of name characters cannot make the regex slow. The suffix is only `_`/`-` parts (_KEY, _ID).
_NAME = (
    r"""["']?[A-Za-z0-9_.-]{0,40}?"""
    r"""(?:passw(?:or)?d|passphrase|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|credential|\bpass\b)"""
    r"""(?:[_-][A-Za-z0-9_-]{0,30})?["']?"""
)
_ASSIGN = re.compile(r"(?i)(?<![A-Za-z0-9])" + _NAME + r"""\s{0,3}[:=]\s{0,3}(?P<q>["']?)(?P<value>[^\s"',;`]{4,200})""")
_CODEISH = set("()[]{}<>$")  # call, index, template/placeholder: a reference to a value, not the value
_SYMBOLS = set("!@#%^&*+/=~?|\\:-")

# Tag characters (U+E0000-U+E007F) are invisible and used to smuggle instructions; they are refused outright.
_TAG_LOW, _TAG_HIGH = 0xE0000, 0xE007F


def _value_looks_secret(value: str, quoted: bool) -> bool:
    """A secret-looking assignment value: at least 8 characters, no call/index/placeholder syntax, and either a digit or
    a symbol in it (random-looking), or quoted and 12+ characters. Identifiers and type names (`string`,
    `get_access_token`, `process.env.TOKEN`) have neither digits nor symbols, so they pass."""
    value = value.rstrip(".!?:")  # sentence punctuation after a value in prose is not part of it
    # A URL, a file path or a dotted attribute chain (`self.token_v2`, `process.env.TOKEN`) is code or a reference, not a
    # secret value.
    if re.match(r"(?i)https?://|[/~]|\./", value) or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+", value):
        return False
    if len(value) < 8 or any(ch in _CODEISH for ch in value):
        return False
    if any(ch.isdigit() for ch in value) or any(ch in _SYMBOLS for ch in value):
        return True
    return quoted and len(value) >= 12


def normalise(text: str) -> str:
    """The text as the scanner sees it: NFKC (fullwidth letters become ASCII) with every format character (Unicode
    category Cf: zero-width space/joiner, soft hyphen, BOM, word joiner, tag characters ...) removed, so a key padded
    with such invisible characters is still found (other tricks, such as homoglyphs, are not handled). Only used for
    scanning: the stored text is exactly what was sent, so an emoji sequence with a joiner still reaches the colleague
    intact."""
    return "".join(ch for ch in unicodedata.normalize("NFKC", text) if unicodedata.category(ch) != "Cf")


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
        if (cat == "Cc" and ch not in _ALLOWED_CONTROL) or cat == "Cs" or ch in _BIDI or _TAG_LOW <= ord(ch) <= _TAG_HIGH:
            raise KollegaError("bad_chars")


def scan_secret(text: str) -> None:
    """Raise ``secret_suspected`` (a fixed code; the text is never echoed or stored) if the normalised text holds a
    known credential shape or a secret-looking assignment."""
    seen = normalise(text)
    if any(pattern.search(seen) for pattern in _SHAPE_PATTERNS):
        raise KollegaError("secret_suspected")
    for match in _ASSIGN.finditer(seen):
        if _value_looks_secret(match.group("value"), bool(match.group("q"))):
            raise KollegaError("secret_suspected")


def scan_fields(*fields: str | None) -> None:
    """Scan every free-text field on its own AND all of them joined, so an assignment whose NAME ends one field and
    whose VALUE starts the next is still seen. This is a help against careless pasting, not a guarantee: a key split
    in the middle by the sender is not found. Empty and missing fields are skipped."""
    present = [f for f in fields if f]
    for text in present:
        scan_secret(text)
    if len(present) > 1:
        scan_secret("\n".join(present))
