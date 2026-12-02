# SPDX-License-Identifier: AGPL-3.0-or-later
"""Provisioning R4 (PR 8): the `Memaix – <projekt>` folder, the share to the owner with the role's rights, and
`file_store_active` for a new project. Default off: with the gate off the marker changes nothing, and nothing is ever
deleted in Nextcloud when a step fails."""

from __future__ import annotations

from urllib.parse import unquote

import pytest
import yaml

from memaix_gateway import file_store
from memaix_gateway import nextcloud_folder as nf
from memaix_gateway.access_admin import AccessAdmin
from memaix_gateway.acl import Acl
from memaix_gateway.connectors.adapters import files_webdav as dav
from memaix_gateway.connectors.adapters.files_webdav import WebDavFilesAdapter
from memaix_gateway.invites import InviteStore
from memaix_gateway.web.acl_writer import AclWriter

ROOT = "https://nc.example/remote.php/dav/files/memaix-itsq/"
FILES = {"url": ROOT, "user": "memaix-itsq", "password_ref": "file:/cfg/secrets/nc-itsq"}
FOLDER = "Memaix – itsq"


class _Resp:
    def __init__(self, status=201, body=None):
        self.status_code = status
        self._body = body
        self.text = ""
        self.headers = {}

    def json(self):
        return self._body

    def close(self):
        pass

    def raise_for_status(self):
        pass


class FakeServer:
    """Records every request; answers MKCOL and the OCS share POST."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.mkcol_status = 201
        self.share_status = 200
        self.share_code = 200

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        if "/ocs/" in url:
            body = {"ocs": {"meta": {"statuscode": self.share_code}, "data": {"id": "77"}}}
            return _Resp(self.share_status, body)
        assert method == "MKCOL", method
        return _Resp(self.mkcol_status)

    def methods(self) -> list[str]:
        return [c[0] for c in self.calls]


@pytest.fixture()
def server():
    return FakeServer()


@pytest.fixture()
def adapter(server):
    return WebDavFilesAdapter(ROOT, "memaix-itsq", "pw", _http=server)


# ------------------------------------------------------------------ rights and names


def test_role_permissions_are_the_decided_bitmasks():
    assert dict(nf.ROLE_PERMISSIONS) == {"reader": 1, "collaborator": 15, "owner": 31}


def test_folder_name_uses_an_en_dash():
    assert nf.folder_name("itsq") == FOLDER


@pytest.mark.parametrize("value", [None, "", 5, ["a"], "a b", "a/b", "a\nb", "x" * 65, " alice", "al;ice", "..", "-x"])
def test_invalid_nextcloud_user_is_none(value):
    assert nf.valid_nc_user(value) is None


@pytest.mark.parametrize("value", ["alice", "Jimmy.Loven", "jimmy@example.test", "a_b-c"])
def test_valid_nextcloud_user_is_kept(value):
    assert nf.valid_nc_user(value) == value


# ------------------------------------------------------------------ adapter


def test_make_folder_sends_one_mkcol_of_the_encoded_name(adapter, server):
    adapter.make_folder(FOLDER)
    assert server.methods() == ["MKCOL"]
    url = server.calls[0][1]
    assert url.isascii()
    assert unquote(url) == ROOT + FOLDER


def test_make_folder_that_exists_is_fine(adapter, server):
    server.mkcol_status = 405
    adapter.make_folder(FOLDER)


def test_make_folder_failure_raises_without_server_text(adapter, server):
    server.mkcol_status = 500
    with pytest.raises(dav.AdapterError):
        adapter.make_folder(FOLDER)


@pytest.mark.parametrize("bad", [".trash", "../x", "a\\b", ""])
def test_make_folder_refuses_a_bad_path_before_any_request(adapter, server, bad):
    with pytest.raises(ValueError):
        adapter.make_folder(bad)
    assert server.calls == []


def test_share_with_user_posts_a_user_share_with_the_given_rights(adapter, server):
    out = adapter.share_with_user(FOLDER, "alice", 31)
    method, url, kw = server.calls[0]
    assert method == "POST"
    assert url.endswith("/ocs/v2.php/apps/files_sharing/api/v1/shares")
    assert kw["data"] == {"path": "/" + FOLDER, "shareType": 0, "shareWith": "alice", "permissions": 31}
    assert out == {"id": "77"}


@pytest.mark.parametrize("rights", [0, 2, 7, 16, 17, 30, 32, 63, 31.0, True, "31", None, -1])
def test_share_with_user_refuses_rights_that_are_not_a_role_before_any_request(adapter, server, rights):
    with pytest.raises(ValueError):
        adapter.share_with_user(FOLDER, "alice", rights)
    assert server.calls == []


@pytest.mark.parametrize("user", ["", "a b", "a/b", "x\ny", None, 5])
def test_share_with_user_refuses_a_bad_user_before_any_request(adapter, server, user):
    with pytest.raises(ValueError):
        adapter.share_with_user(FOLDER, user, 31)
    assert server.calls == []


def test_share_refused_by_nextcloud_is_an_error(adapter, server):
    server.share_code = 403
    with pytest.raises(ValueError):
        adapter.share_with_user(FOLDER, "alice", 31)


def test_share_http_failure_is_an_error(adapter, server):
    server.share_status = 500
    with pytest.raises(dav.AdapterError):
        adapter.share_with_user(FOLDER, "alice", 31)


def test_share_unreadable_answer_is_an_error(adapter, server):
    server.request = lambda m, u, **kw: _Resp(200, {"nope": 1})
    with pytest.raises(dav.AdapterError):
        adapter.share_with_user(FOLDER, "alice", 31)


# ------------------------------------------------------------------ setup_project_folder


def test_setup_makes_the_folder_shares_it_and_points_url_at_it(adapter, server):
    out = nf.setup_project_folder("itsq", FILES, owner_nc_user="alice", adapter_for=lambda f: adapter)
    assert out.folder is True
    assert out.shared is True
    assert out.files["url"].startswith(ROOT)
    assert unquote(out.files["url"]) == ROOT + FOLDER + "/"
    assert out.files["url"].isascii()
    assert out.files["user"] == FILES["user"]
    assert out.files["password_ref"] == FILES["password_ref"]
    assert server.methods() == ["MKCOL", "POST"]
    assert server.calls[1][2]["data"]["permissions"] == 31
    assert FILES["url"] == ROOT  # the input is not changed


def test_setup_without_a_nextcloud_user_shares_nothing(adapter, server):
    out = nf.setup_project_folder("itsq", FILES, owner_nc_user=None, adapter_for=lambda f: adapter)
    assert out.folder is True
    assert out.shared is False
    assert out.share_note == nf.NOTE_NO_USER
    assert server.methods() == ["MKCOL"]


def test_setup_with_a_bad_nextcloud_user_shares_nothing(adapter, server):
    out = nf.setup_project_folder("itsq", FILES, owner_nc_user="a b", adapter_for=lambda f: adapter)
    assert out.shared is False
    assert server.methods() == ["MKCOL"]


def test_setup_share_failure_keeps_the_folder_and_says_so(adapter, server):
    server.share_status = 500
    out = nf.setup_project_folder("itsq", FILES, owner_nc_user="alice", adapter_for=lambda f: adapter)
    assert out.folder is True
    assert out.shared is False
    assert out.share_note == nf.NOTE_SHARE_FAILED
    assert unquote(out.files["url"]) == ROOT + FOLDER + "/"


def test_setup_folder_failure_leaves_files_untouched_and_shares_nothing(adapter, server):
    server.mkcol_status = 500
    out = nf.setup_project_folder("itsq", FILES, owner_nc_user="alice", adapter_for=lambda f: adapter)
    assert out.folder is False
    assert out.files == FILES
    assert server.methods() == ["MKCOL"]
    assert out.folder_note == nf.NOTE_FOLDER_FAILED


def test_setup_never_deletes_anything_in_nextcloud(adapter, server):
    server.mkcol_status = 500
    nf.setup_project_folder("itsq", FILES, owner_nc_user="alice", adapter_for=lambda f: adapter)
    server.mkcol_status = 201
    server.share_status = 500
    nf.setup_project_folder("itsq", FILES, owner_nc_user="alice", adapter_for=lambda f: adapter)
    assert "DELETE" not in server.methods()


def test_setup_unexpected_error_is_a_failed_folder_not_a_crash():
    def boom(_files):
        raise RuntimeError("secret ref https://nc.example/ pw")

    out = nf.setup_project_folder("itsq", FILES, owner_nc_user="alice", adapter_for=boom)
    assert out.folder is False
    assert out.folder_note == nf.NOTE_FOLDER_FAILED


def test_setup_with_a_trailing_newline_in_the_name_does_nothing(adapter, server):
    out = nf.setup_project_folder("itsq\n", FILES, owner_nc_user="alice", adapter_for=lambda f: adapter)
    assert out.folder is False
    assert server.calls == []


def test_setup_with_an_invalid_project_name_does_nothing(adapter, server):
    out = nf.setup_project_folder("../x", FILES, owner_nc_user="alice", adapter_for=lambda f: adapter)
    assert out.folder is False
    assert server.calls == []


# ------------------------------------------------------------------ create_project


_BASE = {
    "users": {
        "root": {"admin": True, "grants": {}, "nextcloud_user": "jimmy"},
        "anna": {"admin": True, "grants": {}},
    },
    "projects": {},
}


@pytest.fixture()
def env(tmp_path):
    acl_path = tmp_path / "acl.yaml"
    acl_path.write_text(yaml.safe_dump(_BASE), encoding="utf-8")
    vaults = tmp_path / "vaults"
    vaults.mkdir()

    class Env:
        pass

    e = Env()
    e.path = acl_path
    e.vaults = vaults
    e.writer = AclWriter(acl_path)
    e.invites = InviteStore(tmp_path / "invites.db")
    e.acl = lambda: Acl.from_config(yaml.safe_load(acl_path.read_text(encoding="utf-8")))
    return e


def _admin(env, folder_setup, provisioner=lambda name: dict(FILES)):
    return AccessAdmin(env.writer, env.invites, env.vaults, provisioner=provisioner, folder_setup=folder_setup)


def test_create_project_sets_the_marker_and_the_folder_url_for_a_new_project(env, adapter, server):
    seen = []

    def setup(name, files, *, owner_nc_user):
        seen.append((name, owner_nc_user))
        return nf.setup_project_folder(name, files, owner_nc_user=owner_nc_user, adapter_for=lambda f: adapter)

    out = _admin(env, setup).create_project(env.acl(), "root", "itsq")
    project = env.acl().projects["itsq"]
    assert seen == [("itsq", "jimmy")]  # the actor's own Nextcloud user
    assert project["file_store_active"] is True
    assert project["single_file_store"] is True
    assert unquote(project["files"]["url"]) == ROOT + FOLDER + "/"
    assert out["folder"] is True
    assert out["shared"] is True


def test_the_marker_changes_nothing_while_the_gate_is_off(env, adapter):
    def setup(name, files, *, owner_nc_user):
        return nf.setup_project_folder(name, files, owner_nc_user=owner_nc_user, adapter_for=lambda f: adapter)

    _admin(env, setup).create_project(env.acl(), "root", "itsq")
    assert file_store.file_store_mode(env.acl(), "itsq", {}) == file_store.LAYER_VAULT
    assert file_store.file_store_mode(env.acl(), "itsq", {"file_store_routing": True}) == file_store.LAYER_NEXTCLOUD


def test_create_project_without_a_nextcloud_user_for_the_actor_still_makes_the_folder(env, adapter, server):
    def setup(name, files, *, owner_nc_user):
        return nf.setup_project_folder(name, files, owner_nc_user=owner_nc_user, adapter_for=lambda f: adapter)

    out = _admin(env, setup).create_project(env.acl(), "anna", "itsq")
    assert out["folder"] is True
    assert out["shared"] is False
    assert server.methods() == ["MKCOL"]


def test_a_failed_folder_step_keeps_the_project_in_the_old_mode_and_reports_it(env, adapter, server):
    server.mkcol_status = 500

    def setup(name, files, *, owner_nc_user):
        return nf.setup_project_folder(name, files, owner_nc_user=owner_nc_user, adapter_for=lambda f: adapter)

    out = _admin(env, setup).create_project(env.acl(), "root", "itsq")
    project = env.acl().projects["itsq"]
    assert out["folder"] is False
    assert "file_store_active" not in project
    assert project["files"] == FILES
    assert project["single_file_store"] is True
    assert "DELETE" not in server.methods()


def test_a_crashing_folder_step_never_aborts_or_activates(env):
    def setup(name, files, *, owner_nc_user):
        raise RuntimeError("boom")

    out = _admin(env, setup).create_project(env.acl(), "root", "itsq")
    assert out["folder"] is False
    assert "file_store_active" not in env.acl().projects["itsq"]


def test_without_a_folder_step_nothing_changes_for_the_project(env):
    out = _admin(env, None).create_project(env.acl(), "root", "itsq")
    assert "file_store_active" not in env.acl().projects["itsq"]
    assert env.acl().projects["itsq"]["files"] == FILES
    assert out["folder"] is False


def test_no_files_no_folder_step_no_marker(env):
    called = []
    out = _admin(env, lambda *a, **k: called.append(1), provisioner=lambda n: None).create_project(env.acl(), "root", "itsq")
    assert called == []
    assert "file_store_active" not in env.acl().projects["itsq"]
    assert out["files"] is False


def test_the_real_admin_wires_the_folder_step(tmp_path, monkeypatch):
    from memaix_gateway.tools import access as t_access

    monkeypatch.setattr(t_access.config, "CONFIG_DIR", tmp_path)
    monkeypatch.setenv("MEMAIX_VAULTS_DIR", str(tmp_path))
    monkeypatch.setenv("MEMAIX_INVITES_DB", str(tmp_path / "i.db"))
    assert t_access._admin()._folder_setup is nf.setup_project_folder
