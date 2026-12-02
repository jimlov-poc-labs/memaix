# SPDX-License-Identifier: AGPL-3.0-or-later
"""Project creation, project-scoped membership and invitations.

Model: a global admin (``admin: true``) is implicit owner everywhere and the
only one who may create projects. A project owner may manage members of that
project and nothing else. Every method takes the *actor* explicitly and
re-checks the permission against a fresh ACL snapshot, so callers (MCP tools,
web routes) cannot forget to.

Callers must call server.reload_acl() after a successful write.
"""

from __future__ import annotations

import logging
import re
import shutil
from pathlib import Path

from . import gitvault
from .acl import ROLES, AccessDenied, Acl
from .cli import hash_password
from .invites import DEFAULT_TTL_S, InviteStore
from .nextcloud_folder import FolderResult, valid_nc_user
from .nextcloud_provision import ProvisionError, ensure_files_possible, provision_project_files
from .web.acl_writer import AclWriter

log = logging.getLogger(__name__)
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{1,31}")
_ADMIN_LOCKED = "a system admin's access cannot be changed here"
_INVALID_INVITATION = "invalid or expired invitation"
_RESERVED_USERS = {"admin", "root", "system", "memaix", "anonymous"}
MIN_PASSWORD_LEN = 12


class AccessError(Exception):
    """Invalid request (bad name, unknown target, rule violation)."""


def _require_actor_owns_all(acl: Acl, actor: str, grants: dict, user: str) -> None:
    """Raise unless *actor* owns every project in *grants* (admins are checked by caller)."""
    actor_grants = acl.grants(actor)
    if any(actor_grants.get(p) != "owner" for p in grants):
        # Accepting the token would set the password on an account
        # that reaches projects the actor does not own.
        raise AccessError(f"{user} also has access to projects you do not own")


def _check_issuer_still_owns(data: dict, issuer: str | None, target: dict) -> None:
    """Fail closed (invalid invitation) unless the issuer exists, is enabled
    and is admin or owns every project the target reaches."""
    actor = data.get("users", {}).get(issuer) if issuer else None
    if actor is None or actor.get("disabled"):
        raise AccessError(_INVALID_INVITATION)
    if actor.get("admin") is not True:
        agr = actor.get("grants") or {}
        if any(agr.get(p) != "owner" for p in target.get("grants") or {}):
            raise AccessError(_INVALID_INVITATION)


def _folder_report(folder: FolderResult | None) -> dict:
    """What create_project says about the project folder: whether it exists and was shared, and why not."""
    if folder is None:
        return {"folder": False, "shared": False}
    notes = {k: v for k, v in (("folder_note", folder.folder_note), ("share_note", folder.share_note)) if v}
    return {"folder": folder.folder, "shared": folder.shared, **notes}


def _live_admin(acl: Acl, actor: str) -> bool:
    return actor in acl.users and not acl.is_disabled(actor) and acl.is_admin(actor)


def _apply_member(data: dict, actor_is_admin: bool, project: str, user: str, role: str | None) -> None:
    users = data["users"]
    if user not in users or project not in data.get("projects", {}):
        raise AccessError("user or project vanished")
    if users[user].get("admin") is True:
        raise AccessError(_ADMIN_LOCKED)
    grants = users[user].setdefault("grants", {})
    if not actor_is_admin and grants.get(project) == "owner" and role != "owner":
        if not _other_owners(users, user, project):
            raise AccessError("cannot remove the last project owner; add another owner first")
    if role is None:
        grants.pop(project, None)
    else:
        grants[project] = role


def _other_owners(users: dict, user: str, project: str) -> list[str]:
    return [
        uid for uid, u in users.items()
        if uid != user and u.get("admin") is not True
        and (u.get("grants") or {}).get(project) == "owner"
    ]


def _require_inviteable_user(acl: Acl, user: str) -> None:
    """Fail closed unless *user* is a well-formed, non-reserved, non-admin id."""
    if not isinstance(user, str) or not _NAME.fullmatch(user) or user in _RESERVED_USERS:
        raise AccessError("user id must be 2-32 chars of a-z, 0-9, '-' or '_' and not reserved")
    if acl.is_admin(user):
        raise AccessError(_ADMIN_LOCKED)


def _apply_invite(data: dict, acl: Acl, actor: str, project: str, user: str, role: str, email: str | None) -> str:
    """Write the invited grant into *data*; return "granted" or "invited"."""
    users = data.setdefault("users", {})
    existing = users.get(user)
    if existing is not None and existing.get("admin") is True:
        raise AccessError(_ADMIN_LOCKED)
    if existing is not None and existing.get("password_hash"):
        existing.setdefault("grants", {})[project] = role
        return "granted"
    if existing is not None and not acl.is_admin(actor):
        _require_actor_owns_all(acl, actor, existing.get("grants") or {}, user)
    entry: dict = existing if existing is not None else {"oauth_subjects": [user]}
    entry.setdefault("grants", {})[project] = role
    if email:
        entry["email"] = email
    users[user] = entry
    return "invited"


class AccessAdmin:
    def __init__(
        self, writer: AclWriter, invites: InviteStore, vaults_dir: Path, provisioner=provision_project_files,
        preflight=ensure_files_possible, folder_setup=None,
    ) -> None:
        self._writer = writer
        self._invites = invites
        self._vaults = Path(vaults_dir)
        self._provision = provisioner
        self._preflight = preflight
        self._folder_setup = folder_setup  # (project, files, owner_nc_user=) -> FolderResult; None = no folder step

    # ----------------------------------------------------------- permissions

    def _require_project_owner(self, acl: Acl, actor: str, project: str) -> None:
        if actor not in acl.users or acl.is_disabled(actor):
            raise AccessDenied(f"{actor} may not manage access")
        if project not in acl.projects:
            if acl.is_admin(actor):
                raise AccessError(f"unknown project: {project}")
            raise AccessDenied(f"{actor} has no access to {project}")
        acl.enforce(actor, project, "owner")

    # -------------------------------------------------------------- projects

    def create_project(self, acl: Acl, actor: str, name: str) -> dict:
        if not _live_admin(acl, actor):
            raise AccessDenied("only a system admin may create projects")
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise AccessError("project name must be 2-32 chars of a-z, 0-9, '-' or '_'")
        vault = self._vaults / name
        if vault.exists():
            raise AccessError(f"vault directory already exists for {name}")
        # Fail before anything is created when the file area is required but
        # cannot be made; the rollback below stays as a second line of defence.
        try:
            self._preflight()
        except ProvisionError as exc:
            raise AccessError(f"could not create {name}: {exc}") from None
        except Exception:
            raise AccessError(f"could not create {name}: unexpected error checking file-area config") from None

        def check_and_add(data: dict) -> None:
            projects = data.setdefault("projects", {})
            if name in projects:
                raise AccessError(f"project already exists: {name}")
            projects[name] = {"vault": str(vault), "allow_send": False}
            grants = data["users"][actor].setdefault("grants", {})
            grants[name] = "owner"

        # Write ACL first under the lock (rejects duplicates), then build the
        # vault and the project's Nextcloud account; roll everything back if
        # either cannot be created.
        self._writer.update(check_and_add)
        try:
            self._build_vault(vault)
            has_files, folder = self._add_files(name, valid_nc_user(acl.users.get(actor, {}).get("nextcloud_user")))
        except BaseException:
            try:
                self._rollback_project(actor, name, vault)
            except Exception:
                log.error("rollback of project %s failed; check acl.yaml and the vault", name)
            raise
        return {"project": name, "vault": str(vault), "owner": actor, "files": has_files, **_folder_report(folder)}

    def _make_folder(self, name: str, files: dict, owner_nc_user: str | None) -> FolderResult | None:
        """The `Memaix – <projekt>` folder and the share to the owner; None when no folder step is wired. Never raises:
        a failed step leaves the project as it was (account root, not activated) and is reported."""
        if self._folder_setup is None:
            return None
        try:
            return self._folder_setup(name, files, owner_nc_user=owner_nc_user)
        except Exception:  # noqa: BLE001
            log.warning("the project folder step for %s failed", name)
            return FolderResult(files, False, False, "the project folder could not be made")

    def _add_files(self, name: str, owner_nc_user: str | None = None) -> tuple[bool, FolderResult | None]:
        """Provision the project's Nextcloud account (when configured), make its folder and record the result as the
        project's `files:` resource. A new project has an empty vault, so with the folder in place it is activated at
        once (`file_store_active`); the gate (`memaix.file_store_routing`, default off) decides whether that matters."""
        try:
            files = self._provision(name)
        except ProvisionError as exc:
            raise AccessError(f"could not create the file area for {name}: {exc}") from None
        except Exception:
            raise AccessError(f"could not create the file area for {name}: unexpected error") from None
        if files is None:
            return False, None
        folder = self._make_folder(name, files, owner_nc_user)
        recorded, in_folder = (folder.files, True) if folder is not None and folder.folder else (files, False)
        try:
            def record(data: dict) -> None:
                data["projects"][name]["files"] = recorded
                # A project created with a file area keeps user files there only.
                data["projects"][name]["single_file_store"] = True
                if in_folder:
                    data["projects"][name]["file_store_active"] = True

            self._writer.update(record)
        except Exception:
            raise AccessError(
                f"the file area for {name} was created but could not be recorded; "
                f"remove the Nextcloud account {files['user']} and its secret before retrying"
            ) from None
        return True, folder

    def _rollback_project(self, actor: str, name: str, vault: Path) -> None:
        def undo(data: dict) -> None:
            data.get("projects", {}).pop(name, None)
            data["users"][actor].get("grants", {}).pop(name, None)

        self._writer.update(undo)
        shutil.rmtree(vault, ignore_errors=True)

    @staticmethod
    def _build_vault(vault: Path) -> None:
        vault.mkdir(parents=True)
        for sub in ("memory", "backlog"):
            (vault / sub).mkdir()
            (vault / sub / ".gitkeep").write_text("")
        (vault / ".gitignore").write_text(".memaix.db*\n")
        gitvault.init(vault)
        gitvault.commit(vault, [".gitignore", "memory/.gitkeep", "backlog/.gitkeep"], "Initial vault")

    # --------------------------------------------------------------- members

    def list_members(self, acl: Acl, actor: str, project: str) -> list[dict]:
        self._require_project_owner(acl, actor, project)
        members = [
            {"user": uid, "role": u["grants"][project], "disabled": bool(u.get("disabled"))}
            for uid, u in acl.users.items()
            if project in (u.get("grants") or {})
        ]
        return sorted(members, key=lambda m: m["user"])

    def set_member(self, acl: Acl, actor: str, project: str, user: str, role: str | None) -> dict:
        self._require_project_owner(acl, actor, project)
        if role is not None and role not in ROLES:
            raise AccessError(f"unknown role: {role}")
        if user not in acl.users:
            raise AccessError(f"unknown user: {user}")
        if acl.is_admin(user):
            raise AccessError(_ADMIN_LOCKED)
        actor_is_admin = acl.is_admin(actor)

        self._writer.update(lambda data: _apply_member(data, actor_is_admin, project, user, role))
        return {"project": project, "user": user, "role": role}

    # ------------------------------------------------------------ invitations

    def invite(
        self,
        acl: Acl,
        actor: str,
        project: str,
        user: str,
        role: str,
        *,
        email: str | None = None,
        ttl_s: int = DEFAULT_TTL_S,
    ) -> dict:
        self._require_project_owner(acl, actor, project)
        if role not in ROLES:
            raise AccessError(f"unknown role: {role}")
        _require_inviteable_user(acl, user)

        status = self._writer.update(lambda data: _apply_invite(data, acl, actor, project, user, role, email))
        if status == "granted":
            return {"status": status, "project": project, "user": user, "role": role}
        token = self._invites.issue(user, actor, ttl_s)
        return {"status": status, "project": project, "user": user, "role": role, "token": token}

    def reset_link(
        self, acl: Acl, actor: str, project: str, user: str, *, ttl_s: int = DEFAULT_TTL_S
    ) -> dict:
        """Issue a set-new-password link for an existing member of ``project``.

        The target must be a non-admin whose every grant lies in projects the
        actor owns, so a project owner cannot take over an account that also
        reaches projects they do not control.
        """
        self._require_project_owner(acl, actor, project)
        target = acl.users.get(user)
        if target is None:
            raise AccessError(f"unknown user: {user}")
        if acl.is_admin(user):
            raise AccessError(_ADMIN_LOCKED)
        grants = acl.grants(user)
        if project not in grants:
            raise AccessError(f"{user} is not a member of {project}")
        if not acl.is_admin(actor):
            _require_actor_owns_all(acl, actor, grants, user)
        token = self._invites.issue(user, actor, ttl_s, reset=True)
        return {"status": "reset", "project": project, "user": user, "token": token}

    def accept_invite(self, token: str, password: str) -> str:
        found = self._invites.lookup(token)
        if found is None:
            raise AccessError(_INVALID_INVITATION)
        user, is_reset = found
        if not isinstance(password, str) or len(password) < MIN_PASSWORD_LEN:
            raise AccessError(f"password must be at least {MIN_PASSWORD_LEN} characters")
        hashed = hash_password(password)
        issuer = self._invites.issuer(token)

        def apply(data: dict) -> None:
            u = data.get("users", {}).get(user)
            if u is None or u.get("disabled") or u.get("admin") is True:
                raise AccessError(_INVALID_INVITATION)
            # Re-check ownership at redemption: grants may have changed since
            # the token was issued. Fail closed on unknown/disabled issuer.
            # A user redeeming a reset they issued for themselves is fine.
            if not (is_reset and issuer == user):
                _check_issuer_still_owns(data, issuer, u)
            if u.get("password_hash") and not is_reset:
                raise AccessError(_INVALID_INVITATION)
            u["password_hash"] = hashed

        self._writer.update(apply)
        self._invites.revoke_user(user)
        return user
