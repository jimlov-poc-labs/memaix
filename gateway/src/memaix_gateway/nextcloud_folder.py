# SPDX-License-Identifier: AGPL-3.0-or-later
"""The `Memaix – <projekt>` folder of a new project, shared with its owner (design 8, PR 8).

A new project's Nextcloud account (nextcloud_provision.py) gets one folder at its root, named `Memaix – <projekt>`
(en dash), and the project's `files.url` is pointed at it, so everything the gateway writes lives in that folder and
the owner sees it in the Nextcloud app. The folder is shared with the owner's own Nextcloud user (acl.yaml
`users.<id>.nextcloud_user`, strict string; without it nothing is shared) with the rights of the owner's role.

The gateway stays the ACL authority for MCP and the web; the share only decides what a person can do directly in
Nextcloud. Nothing here deletes anything in Nextcloud, ever: a step that fails is reported and left for a person.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from types import MappingProxyType
from urllib.parse import quote

from . import config
from .connectors.adapters.files_webdav import WebDavFilesAdapter

logger = logging.getLogger(__name__)

# Beslutat 2026-12-01 (design 12.3 punkt 6): reader = 1, collaborator = 15, owner = 31.
ROLE_PERMISSIONS = MappingProxyType({"reader": 1, "collaborator": 15, "owner": 31})
FOLDER_PREFIX = "Memaix \u2013 "
NOTE_NO_USER = "no nextcloud_user for the owner: nothing was shared"
NOTE_SHARE_FAILED = "the folder was made but could not be shared with the owner"
NOTE_FOLDER_FAILED = "the project folder could not be made: the project keeps the account root and is not activated"
_PROJECT = re.compile(r"[a-z0-9][a-z0-9_-]{1,31}")
_NC_USER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,63}", re.ASCII)


def folder_name(project: str) -> str:
    return f"{FOLDER_PREFIX}{project}"


def valid_nc_user(value: object) -> str | None:
    """The Nextcloud user id when it is a clean string, else None (nothing is shared for an unusable value)."""
    if isinstance(value, str) and _NC_USER.fullmatch(value):
        return value
    return None


@dataclass(frozen=True)
class FolderResult:
    files: dict  # the project's `files:` resource: its url points at the folder when `folder` is True
    folder: bool
    shared: bool
    folder_note: str | None = None
    share_note: str | None = None


def default_adapter(files: dict) -> WebDavFilesAdapter:
    """The adapter of the freshly provisioned account, at the account root."""
    return WebDavFilesAdapter(files["url"], files["user"], config.secret(files.get("password_ref")) or "")


def _folder_url(root_url: str, project: str) -> str:
    return root_url.rstrip("/") + "/" + quote(folder_name(project), safe="") + "/"


def _share(adapter, project: str, owner_nc_user: str | None) -> tuple[bool, str | None]:
    user = valid_nc_user(owner_nc_user)
    if user is None:
        return False, NOTE_NO_USER
    try:
        adapter.share_with_user(folder_name(project), user, ROLE_PERMISSIONS["owner"])
    except Exception as exc:  # noqa: BLE001
        logger.warning("project folder: the share to the owner failed (%s)", type(exc).__name__)
        return False, NOTE_SHARE_FAILED
    return True, None


def setup_project_folder(project: str, files: dict, *, owner_nc_user: str | None, adapter_for=default_adapter) -> FolderResult:
    """Make the folder, share it with the owner, and return `files` with its url pointing at the folder. Never raises
    and never deletes: a failed MKCOL returns the files unchanged (folder=False), a failed share keeps the folder."""
    failed = FolderResult(files, False, False, NOTE_FOLDER_FAILED)
    if not isinstance(project, str) or not _PROJECT.fullmatch(project):
        return failed
    try:
        adapter = adapter_for(files)
        adapter.make_folder(folder_name(project))
        new_url = _folder_url(files["url"], project)
    except Exception as exc:  # noqa: BLE001
        logger.warning("project folder: could not be made (%s)", type(exc).__name__)
        return failed
    shared, note = _share(adapter, project, owner_nc_user)
    return FolderResult({**files, "url": new_url}, True, shared, None, note)
