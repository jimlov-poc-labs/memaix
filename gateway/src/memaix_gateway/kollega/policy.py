# SPDX-License-Identifier: AGPL-3.0-or-later
"""Who may use the kollegarelä, and who may talk to whom. Read from memaix.yaml ``kollega`` on EVERY call (so the kill
switch needs no restart).

Everything fails closed:
  * the feature is on only for ``enabled: true`` (the real boolean) with exactly one named owner user;
  * every sender client is PINNED to one role (``web``, ``claude_code``, ``codex_cli``). Pins come from TWO sources that
    are read together on every call: memaix.yaml (``kollega.clients``/``allowed_client_ids``) and the owner's approvals
    in the web UI (table ``kollega_pins``, see pairing.py). The role is taken from the verified token's client id, never
    from a request parameter. An unknown, unpinned, malformed or ambiguous client gets no role and is refused. A client
    the two sources give DIFFERENT roles gets no role at all;
  * the SEND MATRIX below decides which role may address which target. It is an explicit allowlist: a role that is
    not listed, or a target that is not listed for it, is refused.

Why the matrix looks like it does (Jimmy's decision 2026-12-26): ``web`` is ChatGPT in the browser, i.e. input from the
outside world. Whatever ChatGPT read on a web page could steer it, so it may only address ``claude``, which the worker
runs WITHOUT tools. ``codex`` runs with full access on the user's machine and is therefore reachable only from local,
pinned clients (Claude Code and the Codex CLI itself). A lone ``claude_code -> claude`` or ``codex_cli -> codex`` edge
would be a self-loop and is not allowed either.

The disabled switch is checked AFTER identity (L5): a caller who is not the owner through a pinned client learns
nothing about whether the feature is on."""

from __future__ import annotations

import hmac
import os
from dataclasses import dataclass
from pathlib import Path

from .. import config
from ..acl import AccessDenied, Acl
from ..paths import data_dir
from .store import KollegaError

PROJECT = "kollega"
DEFAULT_MAX_OPEN = 2
DEFAULT_DAILY_CAP = 50
DENIED = "kollega: denied"

# ---- the closed vocabularies -------------------------------------------------------------------------------------
ROLES = ("web", "claude_code", "codex_cli")
TARGETS = ("claude", "codex")
MODES = ("ask", "review", "second_opinion", "discuss")
# discuss needs both targets live in production (planned, see docs/KOLLEGARELA.md). It is a valid value that is
# refused with the fixed error `mode_not_supported` until then.
SUPPORTED_MODES = frozenset({"ask", "review", "second_opinion"})

# The send matrix: sender role -> targets it may address. Anything not listed is refused (`.get(..., empty)`).
SEND_MATRIX: dict[str, frozenset[str]] = {
    "web": frozenset({"claude"}),
    "claude_code": frozenset({"codex"}),
    "codex_cli": frozenset({"claude"}),
}


def kollega_db_path() -> Path:
    """The queue database (also holds the approved pins). One definition for server.py, the web UI and this module."""
    return Path(os.environ.get("MEMAIX_KOLLEGA_DB", str(data_dir() / "memaix-kollega.db")))


def roles_for_target(target: str) -> frozenset[str]:
    """The sender roles that may address ``target`` (what a worker for that target is allowed to hand out)."""
    return frozenset(role for role, targets in SEND_MATRIX.items() if target in targets)


def may_send(role: str, target: str) -> bool:
    return target in SEND_MATRIX.get(role, frozenset())


@dataclass(frozen=True)
class KollegaConfig:
    enabled: bool = False
    owner: str = ""
    # (client id, role) pairs. Ids with an invalid role or conflicting roles between the sources are dropped, never downgraded.
    clients: tuple[tuple[str, str], ...] = ()
    # Every client id that appears in ANY pin source, even one dropped as conflicting or invalid. Such an id is "known":
    # it is never offered for pairing, so a conflict cannot be repaired by approving over it.
    known_client_ids: frozenset[str] = frozenset()
    # The ids pinned in memaix.yaml: the file wins, the web UI may not approve or change these.
    config_client_ids: frozenset[str] = frozenset()
    # (service client id, allowed targets). A worker can only ever fetch jobs for its own targets.
    workers: tuple[tuple[str, frozenset[str]], ...] = ()
    max_open: int = DEFAULT_MAX_OPEN
    daily_cap: int = DEFAULT_DAILY_CAP
    max_open_per_target: int = DEFAULT_MAX_OPEN
    daily_cap_per_target: int = DEFAULT_DAILY_CAP

    def role_of(self, client_id: str) -> str:
        """The pinned role of a token client, or "" (no role = refused). Constant work per listed id."""
        found = ""
        for cid, role in self.clients:
            if same(cid, client_id):
                found = role
        return found

    def worker_targets(self, client_id: str) -> frozenset[str]:
        """The targets a worker service client may serve; empty when the client is not a configured worker."""
        found: frozenset[str] = frozenset()
        for cid, targets in self.workers:
            if same(cid, client_id):
                found = targets
        return found


def _positive(value, default: int) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else default


def _yaml_client_ids(raw: dict) -> frozenset[str]:
    """Every client id named in the two YAML pin sources, valid or not."""
    ids: set[str] = set()
    legacy = raw.get("allowed_client_ids")
    if isinstance(legacy, list):
        ids.update(cid for cid in legacy if isinstance(cid, str) and cid)
    mapped = raw.get("clients")
    if isinstance(mapped, dict):
        ids.update(cid for cid in mapped if isinstance(cid, str) and cid)
    return frozenset(ids)


def _pin_clients(raw: dict, table_pins: tuple[tuple[str, str], ...] = ()) -> tuple[tuple[str, str], ...]:
    """Merge the three pin sources: the legacy ``allowed_client_ids`` (role web), the v2 ``clients`` map (id -> role)
    and the pins the owner approved in the web UI (``table_pins``, from the database).
    An id that the sources disagree about, or with an invalid role, is removed altogether: an ambiguous pin is no pin.
    The same role in two sources is fine. Limit: this cannot see a key written twice INSIDE ``clients:``. YAML has already
    collapsed that to the LAST row before this code runs (see "Kända risker" in docs/KOLLEGARELA.md), so a client can
    never be pinned to two roles."""
    pins: dict[str, set[str]] = {}
    legacy = raw.get("allowed_client_ids")
    if isinstance(legacy, list):
        for cid in legacy:
            if isinstance(cid, str) and cid:
                pins.setdefault(cid, set()).add("web")
    mapped = raw.get("clients")
    if isinstance(mapped, dict):
        for cid, role in mapped.items():
            if isinstance(cid, str) and cid:
                pins.setdefault(cid, set()).add(role if isinstance(role, str) and role in ROLES else "")
    for cid, role in table_pins:
        if isinstance(cid, str) and cid:
            pins.setdefault(cid, set()).add(role if isinstance(role, str) and role in ROLES else "")
    return tuple((cid, next(iter(roles))) for cid, roles in pins.items() if len(roles) == 1 and next(iter(roles)) in ROLES)


def _pin_workers(raw: dict) -> tuple[tuple[str, frozenset[str]], ...]:
    """Merge the legacy ``worker_client_id`` (target claude only) and the v2 ``workers`` map (id -> [targets])."""
    pins: dict[str, set[str] | None] = {}  # None = poisoned by an invalid or conflicting entry
    legacy = raw.get("worker_client_id")
    if isinstance(legacy, str) and legacy:
        pins[legacy] = {"claude"}
    mapped = raw.get("workers")
    if isinstance(mapped, dict):
        for cid, targets in mapped.items():
            if not isinstance(cid, str) or not cid:
                continue
            ok = isinstance(targets, list) and targets and all(isinstance(t, str) and t in TARGETS for t in targets)
            wanted = set(targets) if ok else set()
            # Invalid, or in conflict with another entry for the same id: poisoned, the id serves nothing.
            if not ok or (cid in pins and pins[cid] != wanted):
                pins[cid] = None
            else:
                pins[cid] = wanted
    return tuple((cid, frozenset(t)) for cid, t in pins.items() if t)


def parse(raw, table_pins: tuple[tuple[str, str], ...] = ()) -> KollegaConfig:
    """Parse the ``kollega`` section. Owner, pins and workers are kept even when ``enabled`` is not true, so the
    identity check can come BEFORE the disabled answer (L5); ``enabled`` alone gates the feature.
    ``table_pins`` are the owner's web-UI approvals, already filtered to this owner by pairing.read_pins."""
    if not isinstance(raw, dict):
        return KollegaConfig()
    owner = raw.get("owner_user")
    max_open = _positive(raw.get("max_open"), DEFAULT_MAX_OPEN)
    daily_cap = _positive(raw.get("daily_cap"), DEFAULT_DAILY_CAP)
    return KollegaConfig(
        enabled=raw.get("enabled") is True,
        owner=owner if isinstance(owner, str) else "",
        clients=_pin_clients(raw, table_pins),
        known_client_ids=_yaml_client_ids(raw) | frozenset(cid for cid, _ in table_pins if isinstance(cid, str) and cid),
        config_client_ids=_yaml_client_ids(raw),
        workers=_pin_workers(raw),
        max_open=max_open,
        daily_cap=daily_cap,
        max_open_per_target=_positive(raw.get("max_open_per_target"), max_open),
        daily_cap_per_target=_positive(raw.get("daily_cap_per_target"), daily_cap),
    )


def load_config() -> KollegaConfig:
    """The current config: memaix.yaml plus the owner's web-UI approvals, read together on EVERY call. A removed or
    changed pin therefore takes effect on the very next call, and the kill switch needs no restart."""
    from . import pairing  # lazy: keeps the import graph acyclic (pairing only needs the store)

    mem = config.load().get("memaix")
    raw = mem.get("kollega") if isinstance(mem, dict) else None
    owner = raw.get("owner_user") if isinstance(raw, dict) else None
    table = pairing.read_pins(kollega_db_path(), owner) if isinstance(owner, str) and owner else ()
    return parse(raw, table)


def same(a: str, b: str) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def may_register_pending(acl: Acl, user: str, project: str, client_id: str, via_service_client: bool, cfg: KollegaConfig) -> bool:
    """True when this call is from the OWNER's own, verified, ACL-checked client that simply has no pin yet: only then
    is its client id worth noting as "waiting for approval" (pairing.note_pending). Everything check_caller demands is
    demanded here too except the pin, and the feature must be switched on, so a stranger, another user, a service client
    or a disabled feature leaves no trace. A client with ANY pin entry (even a conflicting one) is not offered."""
    if (
        not cfg.enabled
        or project != PROJECT
        or via_service_client
        or not client_id
        or not same(user, cfg.owner)
        or cfg.role_of(client_id)
        or client_id in cfg.known_client_ids
    ):
        return False
    try:
        acl.enforce(user, PROJECT, "owner")
    except AccessDenied:
        return False
    return acl.grants(user).get(PROJECT) == "owner"


def check_caller(acl: Acl, user: str, project: str, client_id: str, via_service_client: bool, cfg: KollegaConfig) -> str:
    """Gate for kollega_ask and kollega_result. Returns the caller's pinned role.

    Order matters (L5): identity first, the kill switch last. Identity failures raise AccessDenied with a fixed text
    (no hint which check failed); only a fully identified owner learns that the feature is `disabled`. Every check is
    required, admin does not substitute for any."""
    role = cfg.role_of(client_id)
    if (
        project != PROJECT
        or via_service_client
        or not same(user, cfg.owner)
        or not role
    ):
        raise AccessDenied(DENIED)
    try:
        acl.enforce(user, PROJECT, "owner")  # also refuses a disabled user and an unknown project
    except AccessDenied as exc:
        raise AccessDenied(DENIED) from exc
    if acl.grants(user).get(PROJECT) != "owner":  # explicit grant: being admin is not enough
        raise AccessDenied(DENIED)
    if not cfg.enabled:
        raise KollegaError("disabled")
    return role
