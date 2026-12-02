# SPDX-License-Identifier: AGPL-3.0-or-later
"""files_migrate v2 (PR 8): the dry run reads Nextcloud and reports, compare() is green only at 100 %, the collision
revision, and reverse() (Nextcloud -> vault) that only rewrites a vault copy that is still the manifest's."""

from __future__ import annotations

import hashlib
import unicodedata

import pytest

from memaix_gateway import files_migrate as fm
from memaix_gateway.connectors.adapters import files_webdav as dav


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FakeBackend:
    """Just the adapter methods files_migrate uses; counts every call so pacing and 'nothing written' can be asserted."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.calls: list[tuple] = []
        self.etag = '"root-1"'
        self.fail_read: set[str] = set()
        self.tree_error: Exception | None = None

    def put(self, rel: str, data: bytes) -> None:
        self.files[rel] = data

    def walk_tree(self, path, *, max_entries=None, allow_root=False, max_folders=None):
        self.calls.append(("walk", path))
        if self.tree_error is not None:
            raise self.tree_error
        out, seen = [], set()
        for rel in sorted(self.files):
            parts = rel.split("/")
            for i in range(1, len(parts)):
                d = "/".join(parts[:i])
                if d not in seen:
                    seen.add(d)
                    out.append({"path": d, "type": "dir", "size": None})
            out.append({"path": rel, "type": "file", "size": len(self.files[rel])})
        return out

    def read_binary(self, path, max_bytes=None):
        self.calls.append(("read", path))
        rel = path.strip("/")
        if rel in self.fail_read:
            raise dav.AdapterError("storage request failed")
        if rel not in self.files:
            raise dav.NotFound("nf")
        return self.files[rel]

    def write_binary(self, path, data, *, create_only=False):
        self.calls.append(("write", path))
        rel = path.strip("/")
        if create_only and rel in self.files:
            raise dav.FileExists(rel)
        self.files[rel] = bytes(data)
        return "ok"

    def stat_info(self, path):
        self.calls.append(("stat", path))
        return {"type": "dir", "size": None, "etag": self.etag, "modified": None}

    def methods(self) -> list[str]:
        return [c[0] for c in self.calls]


@pytest.fixture()
def vault(tmp_path):
    v = tmp_path / "vault"
    (v / "memory").mkdir(parents=True)
    (v / "backlog").mkdir()
    (v / "docs").mkdir()
    (v / "README.md").write_text("# book")
    (v / "docs" / "a.md").write_text("alpha")
    (v / "memory" / "note.md").write_text("state")
    return v


# ------------------------------------------------------------------ dry run


def test_dry_run_is_default_and_writes_nothing_to_either_side(vault):
    nc = FakeBackend()
    rep = fm.migrate(vault, nc)
    assert rep["apply"] is False
    assert "write" not in nc.methods()
    assert nc.files == {}
    assert rep["counts"] == {"would_migrate": 2}


def test_dry_run_reports_files_bytes_and_sha256_match(vault):
    nc = FakeBackend()
    nc.put("README.md", b"# book")  # identical
    nc.put("docs/a.md", b"someone edited this")  # differs
    rep = fm.migrate(vault, nc)
    assert rep["counts"] == {"already": 1, "conflict": 1}
    assert rep["files_total"] == 2
    assert rep["bytes"] == len(b"# book") + len(b"alpha")
    assert rep["sha256_match"] == 1
    assert {f["path"]: f["sha256"] for f in rep["files"]}["README.md"] == _sha(b"# book")
    assert "write" not in nc.methods()


def test_dry_run_reports_collisions_without_changing_anything(vault):
    nc = FakeBackend()
    nc.put("memory/x.md", b"human made")  # shadowed by the router: state lives in the vault
    rep = fm.migrate(vault, nc)
    assert {"kind": fm.COLLISION_SHADOWED, "path": "memory"} in rep["collisions"]
    assert "write" not in nc.methods()


def test_dry_run_read_error_is_an_error_row_not_would_migrate(vault):
    nc = FakeBackend()
    nc.fail_read.add("README.md")
    rep = fm.migrate(vault, nc)
    assert rep["counts"].get("error") == 1
    assert rep["counts"].get("would_migrate") == 1


def test_apply_paces_every_nextcloud_call(vault):
    nc, paced = FakeBackend(), []
    fm.migrate(vault, nc, apply=True, pace=lambda: paced.append(len(nc.calls)))
    assert len(paced) == len(nc.calls)
    assert paced == list(range(len(nc.calls)))  # called before each call, never after


# ------------------------------------------------------------------ compare


def _copied(vault):
    nc = FakeBackend()
    nc.put("README.md", b"# book")
    nc.put("docs/a.md", b"alpha")
    return nc


def test_compare_green_only_when_both_sides_match_exactly(vault):
    rep = fm.compare(vault, _copied(vault))
    assert rep["green"] is True
    assert rep["vault_files"] == 2
    assert rep["matching"] == 2
    assert rep["missing_in_nc"] == []
    assert rep["differing"] == []
    assert rep["root_etag"] == '"root-1"'
    assert rep["manifest"] == {"README.md": _sha(b"# book"), "docs/a.md": _sha(b"alpha")}


def test_compare_reads_both_sides_not_only_what_was_just_written(vault):
    nc = _copied(vault)
    fm.compare(vault, nc)
    assert [c for c in nc.calls if c[0] == "read"] == [("read", "/README.md"), ("read", "/docs/a.md")]


def test_compare_red_for_a_missing_file(vault):
    nc = _copied(vault)
    del nc.files["docs/a.md"]
    rep = fm.compare(vault, nc)
    assert rep["green"] is False
    assert rep["missing_in_nc"] == ["docs/a.md"]


def test_compare_red_for_a_differing_file(vault):
    nc = _copied(vault)
    nc.put("README.md", b"changed")
    rep = fm.compare(vault, nc)
    assert rep["green"] is False
    assert rep["differing"] == ["README.md"]


def test_compare_extra_nextcloud_files_are_listed_but_not_red(vault):
    nc = _copied(vault)
    nc.put("notes/human.md", b"hello")
    rep = fm.compare(vault, nc)
    assert rep["extra_in_nc"] == ["notes/human.md"]
    assert rep["green"] is True


SHADOWED = {  # the shallowest shadowed name is the one reported: the files below a shadowed folder go with it
    "memory/x.md": "memory", "Memory/x.md": "Memory", "backlog/b.md": "backlog", "pm/p.md": "pm", "shared/om-bob.md": "shared/om-bob.md",
}


@pytest.mark.parametrize("name", sorted(SHADOWED))
def test_compare_red_for_a_nextcloud_name_the_router_shadows_or_refuses(vault, name):
    nc = _copied(vault)
    nc.put(name, b"x")
    rep = fm.compare(vault, nc)
    assert rep["green"] is False
    assert {"kind": fm.COLLISION_SHADOWED, "path": SHADOWED[name]} in rep["collisions"]


def test_collision_audit_names_nfc_nfd_twins_in_the_vault():
    """Nextcloud normalises NFD to NFC, so these two vault files would become one (Wash, 2026-12-02). Pure function:
    the test filesystem may itself fold the two spellings into one file."""
    composed, decomposed = "docs/caf\u00e9.md", unicodedata.normalize("NFD", "docs/caf\u00e9.md")
    assert composed != decomposed
    found = fm.collision_audit([composed, decomposed, "docs/other.md"], [])
    assert [c["kind"] for c in found] == [fm.COLLISION_NFC_TWINS]


def test_compare_red_for_a_file_over_the_cap(vault, monkeypatch):
    monkeypatch.setattr(fm, "MAX_MIGRATE_BYTES", 3)
    rep = fm.compare(vault, _copied(vault))
    assert rep["green"] is False
    assert rep["too_large"]


def test_compare_red_when_the_tree_listing_fails_never_an_empty_tree(vault):
    nc = _copied(vault)
    nc.tree_error = dav.TreeTooLarge("too many")
    rep = fm.compare(vault, nc)
    assert rep["green"] is False
    assert rep["errors"]


def test_compare_red_on_a_read_error(vault):
    nc = _copied(vault)
    nc.fail_read.add("README.md")
    rep = fm.compare(vault, nc)
    assert rep["green"] is False
    assert rep["errors"]


def test_compare_red_over_the_file_cap(vault):
    rep = fm.compare(vault, _copied(vault), max_files=1)
    assert rep["green"] is False
    assert rep["errors"]


def test_compare_red_when_the_root_etag_cannot_be_read(vault):
    nc = _copied(vault)
    nc.etag = None
    assert fm.compare(vault, nc)["green"] is False


def test_compare_empty_vault_and_empty_nextcloud_is_green(tmp_path):
    v = tmp_path / "v"
    (v / "memory").mkdir(parents=True)
    rep = fm.compare(v, FakeBackend())
    assert rep["green"] is True
    assert rep["vault_files"] == 0


def test_compare_never_writes(vault):
    nc = _copied(vault)
    fm.compare(vault, nc)
    assert "write" not in nc.methods()


def test_compare_paces_each_call(vault):
    nc, paced = _copied(vault), []
    fm.compare(vault, nc, pace=lambda: paced.append(1))
    assert len(paced) == len(nc.calls)


def test_vault_digest_changes_with_any_vault_file(vault):
    first = fm.compare(vault, _copied(vault))["vault_digest"]
    (vault / "docs" / "a.md").write_text("alpha!")
    assert fm.compare(vault, _copied(vault))["vault_digest"] != first
    assert fm.vault_digest(fm.vault_manifest(vault)[0]) == fm.compare(vault, _copied(vault))["vault_digest"]


# ------------------------------------------------------------------ reverse


def _manifest(vault):
    return fm.vault_manifest(vault)[0]


def test_reverse_is_a_dry_run_by_default(vault):
    nc = _copied(vault)
    manifest = _manifest(vault)
    nc.put("README.md", b"newer in nextcloud")
    rep = fm.reverse(vault, nc, manifest)
    assert rep["apply"] is False
    assert rep["counts"].get("would_restore") == 1
    assert (vault / "README.md").read_text() == "# book"


def test_reverse_apply_restores_only_what_changed_and_keeps_the_rest(vault):
    nc = _copied(vault)
    manifest = _manifest(vault)
    nc.put("README.md", b"newer in nextcloud")
    rep = fm.reverse(vault, nc, manifest, apply=True)
    assert rep["counts"] == {"restored": 1, "unchanged": 1}
    assert (vault / "README.md").read_bytes() == b"newer in nextcloud"
    assert (vault / "docs" / "a.md").read_text() == "alpha"
    assert rep["clean"] is True


def test_reverse_vault_changed_since_the_manifest_is_a_conflict_and_untouched(vault):
    nc = _copied(vault)
    manifest = _manifest(vault)
    (vault / "README.md").write_text("edited in the vault after activation")
    nc.put("README.md", b"newer in nextcloud")
    rep = fm.reverse(vault, nc, manifest, apply=True)
    assert rep["counts"].get("conflict") == 1
    assert (vault / "README.md").read_text() == "edited in the vault after activation"
    assert rep["clean"] is False


def test_reverse_new_file_in_nextcloud_is_created_exclusively(vault):
    nc = _copied(vault)
    manifest = _manifest(vault)
    nc.put("new/b.md", b"brand new")
    rep = fm.reverse(vault, nc, manifest, apply=True)
    assert rep["counts"].get("created") == 1
    assert (vault / "new" / "b.md").read_bytes() == b"brand new"


def test_reverse_new_file_over_an_existing_untracked_vault_file_is_a_conflict(vault):
    nc = _copied(vault)
    manifest = _manifest(vault)
    (vault / "new").mkdir()
    (vault / "new" / "b.md").write_text("already here")
    nc.put("new/b.md", b"brand new")
    rep = fm.reverse(vault, nc, manifest, apply=True)
    assert rep["counts"].get("conflict") == 1
    assert (vault / "new" / "b.md").read_text() == "already here"


def test_reverse_never_deletes_a_vault_copy_that_is_gone_from_nextcloud(vault):
    nc = _copied(vault)
    manifest = _manifest(vault)
    del nc.files["docs/a.md"]
    rep = fm.reverse(vault, nc, manifest, apply=True)
    assert rep["gone_in_nc"] == ["docs/a.md"]
    assert (vault / "docs" / "a.md").read_text() == "alpha"


@pytest.mark.parametrize("name", ["memory/injected.md", "backlog/x.md", "shared/om-alice.md", "Memory/x.md", "shared/onboarding-interview.md"])
def test_reverse_never_writes_a_nextcloud_name_into_vault_state(vault, name):
    nc = _copied(vault)
    manifest = _manifest(vault)
    nc.put(name, b"injected")
    rep = fm.reverse(vault, nc, manifest, apply=True)
    assert rep["counts"].get("skipped") == 1
    assert not (vault / name).exists()


def test_reverse_vault_copy_missing_is_a_conflict_not_a_silent_recreate(vault):
    nc = _copied(vault)
    manifest = _manifest(vault)
    (vault / "README.md").unlink()
    nc.put("README.md", b"newer")
    rep = fm.reverse(vault, nc, manifest, apply=True)
    assert rep["counts"].get("conflict") == 1
    assert not (vault / "README.md").exists()


def test_reverse_refuses_a_bad_manifest(vault):
    nc = _copied(vault)
    for bad in (None, [], {"a": 5}, {"a": "nothex"}, {5: "0" * 64}):
        with pytest.raises(ValueError):
            fm.reverse(vault, nc, bad, apply=True)


def test_reverse_one_bad_read_does_not_hide_the_rest_and_is_not_clean(vault):
    nc = _copied(vault)
    manifest = _manifest(vault)
    nc.put("README.md", b"newer")
    nc.put("docs/a.md", b"newer too")
    nc.fail_read.add("README.md")
    rep = fm.reverse(vault, nc, manifest, apply=True)
    assert rep["counts"].get("error") == 1
    assert rep["counts"].get("restored") == 1
    assert rep["clean"] is False


def test_reverse_listing_failure_is_an_error_never_an_empty_nextcloud(vault):
    nc = _copied(vault)
    nc.tree_error = dav.TreeTooLarge("too many")
    with pytest.raises(dav.AdapterError):
        fm.reverse(vault, nc, _manifest(vault), apply=True)
    assert (vault / "README.md").read_text() == "# book"


def test_reverse_holds_the_vault_lock(vault, monkeypatch):
    from memaix_gateway import vault_fs

    held = []
    nc = _copied(vault)
    manifest = _manifest(vault)
    nc.put("README.md", b"newer")
    real = vault_fs.write_bytes

    def spy(*a, **k):
        held.append(vault_fs.vault_lock(vault.resolve()).locked())
        return real(*a, **k)

    monkeypatch.setattr(vault_fs, "write_bytes", spy)
    fm.reverse(vault, nc, manifest, apply=True)
    assert held == [True]


def test_reverse_paces_each_call(vault):
    nc, paced = _copied(vault), []
    fm.reverse(vault, nc, _manifest(vault), pace=lambda: paced.append(1))
    assert len(paced) == len(nc.calls)


def test_write_bytes_refuses_a_symlink_and_reserved_names(vault):
    from memaix_gateway import vault_fs

    (vault / "link.md").symlink_to(vault / "README.md")
    with pytest.raises(vault_fs.VaultPathError):
        vault_fs.write_bytes(vault, "link.md", b"x")
    with pytest.raises(vault_fs.VaultPathError):
        vault_fs.write_bytes(vault, ".git/config", b"x")
    assert (vault / "README.md").read_text() == "# book"


# ------------------------------------------------------------------ against the real adapter (fake server)


def test_compare_and_reverse_work_with_the_real_adapter(vault):
    from memaix_gateway.connectors.adapters.files_webdav import WebDavFilesAdapter
    from tests.fake_nc_tree import URL, FakeNcTree

    server = FakeNcTree()
    adapter = WebDavFilesAdapter(URL, "memaix-proj", "pw", _http=server)
    assert fm.migrate(vault, adapter, apply=True)["counts"] == {"migrated": 2}
    rep = fm.compare(vault, adapter)
    assert rep["green"] is True
    assert rep["root_etag"]
    manifest = rep["manifest"]
    server.put("docs/a.md", b"edited in nextcloud")
    out = fm.reverse(vault, adapter, manifest, apply=True)
    assert out["counts"] == {"restored": 1, "unchanged": 1}
    assert (vault / "docs" / "a.md").read_bytes() == b"edited in nextcloud"
    assert fm.migrate(vault, adapter)["counts"] == {"already": 2}
