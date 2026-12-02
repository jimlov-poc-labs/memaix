# SPDX-License-Identifier: AGPL-3.0-or-later
"""The migration record of a project: the last comparison, the manifest of the vault it compared, and the activation.

One small JSON file per project under the data directory (`<data>/file-store/<project>.json`, mode 0600), written
whole and put in place atomically. It is deliberately not a database table (no schema change) and never lives in the
vault (it would be migrated as a user file). A missing or damaged file reads as no record, and no record means nothing
is green: activation and rollback refuse without it.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from datetime import datetime
from pathlib import Path

_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{1,31}")
_SHA = re.compile(r"[0-9a-f]{64}", re.ASCII)
_SUMMARY_KEYS = (
    "green", "vault_files", "bytes", "nc_files", "matching", "missing_in_nc", "differing", "extra_in_nc", "collisions",
    "too_large", "errors", "root_etag", "vault_digest", "legacy_trash",
)


def _valid_manifest(raw: object) -> dict[str, str] | None:
    """The manifest as {path: sha256}, or None when it is not one (an empty manifest is valid: an empty vault)."""
    if not isinstance(raw, dict):
        return None
    if not all(isinstance(k, str) and isinstance(v, str) and _SHA.fullmatch(v) for k, v in raw.items()):
        return None
    return dict(raw)


class StateStore:
    def __init__(self, base: Path) -> None:
        self._base = Path(base)
        self._lock = threading.Lock()

    def _path(self, project: object) -> Path:
        if not isinstance(project, str) or not _NAME.fullmatch(project):
            raise ValueError("invalid project name")
        return self._base / f"{project}.json"

    def get(self, project: str) -> dict:
        """The record (only well-formed sections), or {} when it is missing or damaged."""
        path = self._path(project)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        out: dict = {k: data[k] for k in ("compare", "activation") if isinstance(data.get(k), dict)}
        manifest = _valid_manifest(data.get("manifest"))
        if manifest is not None:
            out["manifest"] = manifest
        return out

    def manifest(self, project: str) -> dict[str, str]:
        return self.get(project).get("manifest") or {}

    def _write(self, project: str, data: dict) -> None:
        path = self._path(project)
        self._base.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(dir=self._base, prefix=".tmp-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        finally:
            Path(tmp).unlink(missing_ok=True)

    def _update(self, project: str, **sections: object) -> None:
        with self._lock:
            data = self.get(project)
            data.update(sections)
            self._write(project, data)

    def save_compare(self, project: str, report: dict, now: datetime) -> None:
        """Keep the summary of a comparison; the manifest only when the comparison was green (the last green one stays)."""
        summary = {k: report.get(k) for k in _SUMMARY_KEYS}
        summary["at"] = now.isoformat()
        sections: dict[str, object] = {"compare": summary}
        if report.get("green") is True:
            sections["manifest"] = _valid_manifest(report.get("manifest")) or {}
        self._update(project, **sections)

    def save_activation(self, project: str, by: str, now: datetime) -> None:
        self._update(project, activation={"at": now.isoformat(), "by": by})
