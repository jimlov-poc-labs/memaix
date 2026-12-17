# SPDX-License-Identifier: AGPL-3.0-or-later
"""Who may use the castle inbox, read from memaix.yaml ``castle`` on EVERY call (the kill switch needs no restart).

Two directions, two disjoint client lists, compared with the client id of the verified token:
  sender  (Claude clients)  : castle_send, castle_replies
  reader  (ChatGPT clients) : castle_inbox, castle_reply
A client id that appears in both lists is dropped from both, so no client can ever hold both directions. Everything
fails closed: on only for ``enabled: true`` (the real boolean), exactly one named owner user, an explicit owner grant
on the project ``castle``, and a client id listed for the requested direction. An empty list means off for that
direction, never open."""

from __future__ import annotations

import hmac
from dataclasses import dataclass

from .. import config
from ..acl import AccessDenied, Acl
from .store import CastleError

PROJECT = "castle"
DEFAULT_MAX_OPEN = 2
DEFAULT_DAILY_CAP = 50
DENIED = "castle: denied"
SENDER = "sender"
READER = "reader"


@dataclass(frozen=True)
class CastleConfig:
    enabled: bool = False
    owner: str = ""
    sender_client_ids: tuple[str, ...] = ()
    reader_client_ids: tuple[str, ...] = ()
    max_open: int = DEFAULT_MAX_OPEN
    daily_cap: int = DEFAULT_DAILY_CAP


def _positive(value, default: int) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else default


def _ids(value) -> tuple[str, ...]:
    return tuple(i for i in value if isinstance(i, str) and i) if isinstance(value, list) else ()


def parse(raw) -> CastleConfig:
    if not isinstance(raw, dict) or raw.get("enabled") is not True:
        return CastleConfig()
    senders = _ids(raw.get("sender_client_ids"))
    readers = _ids(raw.get("reader_client_ids"))
    both = set(senders) & set(readers)  # misconfiguration: such a client could forge both directions, so neither
    owner = raw.get("owner_user")
    return CastleConfig(
        enabled=True,
        owner=owner if isinstance(owner, str) else "",
        sender_client_ids=tuple(i for i in senders if i not in both),
        reader_client_ids=tuple(i for i in readers if i not in both),
        max_open=_positive(raw.get("max_open"), DEFAULT_MAX_OPEN),
        daily_cap=_positive(raw.get("daily_cap"), DEFAULT_DAILY_CAP),
    )


def load_config() -> CastleConfig:
    mem = config.load().get("memaix")
    return parse(mem.get("castle") if isinstance(mem, dict) else None)


def same(a: str, b: str) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def client_listed(allowed: tuple[str, ...], client_id: str) -> bool:
    """True only when the caller's token client is in ``allowed``. Empty list or empty id: False."""
    hit = False
    for one in allowed:  # no early exit: constant work per listed id
        hit = same(one, client_id) or hit
    return hit


def check_caller(
    acl: Acl, user: str, project: str, client_id: str, via_service_client: bool, cfg: CastleConfig, direction: str,
) -> None:
    """Gate for all four tools. Raises CastleError('disabled') when off, else AccessDenied with a fixed text (no hint
    which check failed). Every check is required; admin does not substitute for any."""
    if not cfg.enabled:
        raise CastleError("disabled")
    if direction == SENDER:
        allowed = cfg.sender_client_ids
    elif direction == READER:
        allowed = cfg.reader_client_ids
    else:
        raise AccessDenied(DENIED)
    if (
        project != PROJECT
        or via_service_client
        or not same(user, cfg.owner)
        or not client_listed(allowed, client_id)
    ):
        raise AccessDenied(DENIED)
    try:
        acl.enforce(user, PROJECT, "owner")  # also refuses a disabled user and an unknown project
    except AccessDenied as exc:
        raise AccessDenied(DENIED) from exc
    if acl.grants(user).get(PROJECT) != "owner":  # explicit grant: being admin is not enough
        raise AccessDenied(DENIED)
