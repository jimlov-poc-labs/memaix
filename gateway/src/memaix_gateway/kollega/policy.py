# SPDX-License-Identifier: AGPL-3.0-or-later
"""Who may use the kollegarelä, read from memaix.yaml ``kollega`` on EVERY call (so the kill switch needs no restart).

Everything fails closed: the feature is on only for ``enabled: true`` (the real boolean), with exactly one named owner
user and at least one pinned ChatGPT client id. An empty client list means the tools are off, not open."""

from __future__ import annotations

import hmac
from dataclasses import dataclass

from .. import config
from ..acl import AccessDenied, Acl
from .store import KollegaError

PROJECT = "kollega"
DEFAULT_MAX_OPEN = 2
DEFAULT_DAILY_CAP = 50
DENIED = "kollega: denied"


@dataclass(frozen=True)
class KollegaConfig:
    enabled: bool = False
    owner: str = ""
    client_ids: tuple[str, ...] = ()
    worker_client_id: str = ""
    max_open: int = DEFAULT_MAX_OPEN
    daily_cap: int = DEFAULT_DAILY_CAP


def _positive(value, default: int) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else default


def parse(raw) -> KollegaConfig:
    if not isinstance(raw, dict) or raw.get("enabled") is not True:
        return KollegaConfig()
    ids = raw.get("allowed_client_ids")
    clients = tuple(i for i in ids if isinstance(i, str) and i) if isinstance(ids, list) else ()
    owner = raw.get("owner_user")
    worker = raw.get("worker_client_id")
    return KollegaConfig(
        enabled=True,
        owner=owner if isinstance(owner, str) else "",
        client_ids=clients,
        worker_client_id=worker if isinstance(worker, str) else "",
        max_open=_positive(raw.get("max_open"), DEFAULT_MAX_OPEN),
        daily_cap=_positive(raw.get("daily_cap"), DEFAULT_DAILY_CAP),
    )


def load_config() -> KollegaConfig:
    mem = config.load().get("memaix")
    return parse(mem.get("kollega") if isinstance(mem, dict) else None)


def same(a: str, b: str) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def client_pinned(cfg: KollegaConfig, client_id: str) -> bool:
    """True only when the caller's token client is one of the configured ids. Empty list or empty id: False."""
    hit = False
    for allowed in cfg.client_ids:  # no early exit: constant work per listed id
        hit = same(allowed, client_id) or hit
    return hit


def check_caller(acl: Acl, user: str, project: str, client_id: str, via_service_client: bool, cfg: KollegaConfig) -> None:
    """Gate for kollega_ask and kollega_result. Raises KollegaError('disabled') when off, else AccessDenied with a
    fixed text (no hint which check failed). Every one of these is required, admin does not substitute for any."""
    if not cfg.enabled:
        raise KollegaError("disabled")
    if (
        project != PROJECT
        or via_service_client
        or not same(user, cfg.owner)
        or not client_pinned(cfg, client_id)
    ):
        raise AccessDenied(DENIED)
    try:
        acl.enforce(user, PROJECT, "owner")  # also refuses a disabled user and an unknown project
    except AccessDenied as exc:
        raise AccessDenied(DENIED) from exc
    if acl.grants(user).get(PROJECT) != "owner":  # explicit grant: being admin is not enough
        raise AccessDenied(DENIED)
