# SPDX-License-Identifier: AGPL-3.0-or-later
"""AclWriter: the write lock is shared by every writer of one file."""

from __future__ import annotations


def test_two_writers_on_the_same_file_do_not_lose_each_others_updates(tmp_path):
    """Every call site makes its own AclWriter (web admin, project creation, file_store_switch). The write lock is
    per file, not per instance, so a read-modify-write from one cannot overwrite a change from another."""
    import threading

    import yaml

    from memaix_gateway.web.acl_writer import AclWriter

    path = tmp_path / "acl.yaml"
    path.write_text(yaml.safe_dump({"users": {}, "projects": {"p": {"n": 0}}}))
    first, second = AclWriter(path), AclWriter(path)

    def bump(writer):
        for _ in range(25):
            writer.update(lambda data: data["projects"]["p"].__setitem__("n", data["projects"]["p"]["n"] + 1))

    threads = [threading.Thread(target=bump, args=(w,)) for w in (first, second)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert yaml.safe_load(path.read_text())["projects"]["p"]["n"] == 50
