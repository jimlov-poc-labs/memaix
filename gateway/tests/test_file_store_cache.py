# SPDX-License-Identifier: AGPL-3.0-or-later
"""The read cache of the file store (PR 3): TTL for metadata, validator-only text, normalised keys,
invalidation, bounds and the generation guard against a stale put."""

from __future__ import annotations

import pytest

from memaix_gateway.file_store_cache import KIND_LIST, KIND_STAT, ReadCache


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture()
def clock():
    return Clock()


@pytest.fixture()
def cache(clock):
    return ReadCache(clock=clock)


def _put(cache, project, kind, rel, value="v"):
    cache.put_meta(project, kind, rel, value, 10, cache.generation())


def test_meta_hit_reports_its_age(cache, clock):
    _put(cache, "p", KIND_STAT, "a/b")
    clock.now += 4.2
    assert cache.get_meta("p", KIND_STAT, "a/b") == ("v", 4)


def test_meta_expires_after_ttl(cache, clock):
    _put(cache, "p", KIND_STAT, "a")
    clock.now += 10.0
    assert cache.get_meta("p", KIND_STAT, "a") is None


def test_a_clock_that_runs_backwards_is_a_miss(cache, clock):
    _put(cache, "p", KIND_STAT, "a")
    clock.now -= 5
    assert cache.get_meta("p", KIND_STAT, "a") is None


def test_unknown_kind_is_never_cached(cache):
    cache.put_meta("p", "bogus", "a", "v", 10, cache.generation())
    assert len(cache) == 0


@pytest.mark.parametrize("project", ["", None, 5])
def test_bad_project_is_never_cached(cache, project):
    cache.put_meta(project, KIND_STAT, "a", "v", 10, cache.generation())  # type: ignore[arg-type]
    assert len(cache) == 0


def test_key_is_normalised_slashes_and_nfc(cache):
    _put(cache, "p", KIND_STAT, "/café/x/")
    assert cache.get_meta("p", KIND_STAT, "café/x") == ("v", 0)  # NFD spelling, same entry


def test_case_is_not_folded(cache):
    _put(cache, "p", KIND_STAT, "A/b")
    assert cache.get_meta("p", KIND_STAT, "a/b") is None


def test_projects_are_isolated(cache):
    _put(cache, "p", KIND_STAT, "a")
    assert cache.get_meta("q", KIND_STAT, "a") is None


def test_text_is_kept_without_ttl_and_needs_a_validator(cache, clock):
    gen = cache.generation()
    cache.put_text("p", "a.md", '"e1"', "hello", gen)
    clock.now += 3600
    assert cache.get_text("p", "a.md") == ('"e1"', "hello")


@pytest.mark.parametrize("etag", [None, ""])
def test_text_without_etag_is_not_kept(cache, etag):
    cache.put_text("p", "a.md", etag, "hello", cache.generation())
    assert cache.get_text("p", "a.md") is None


def test_oversized_text_is_read_through(cache):
    cache.put_text("p", "big", '"e"', "x" * (3 * 1024 * 1024), cache.generation())
    assert cache.get_text("p", "big") is None


def test_invalidate_drops_path_parent_and_ancestors(cache):
    for rel in ("a/b/c.md", "a/b", "a", ""):
        _put(cache, "p", KIND_STAT, rel)
        _put(cache, "p", KIND_LIST, rel)
    cache.put_text("p", "a/b/c.md", '"e"', "t", cache.generation())
    cache.invalidate("p", "a/b/c.md")
    assert len(cache) == 0


def test_invalidate_keeps_unrelated_paths(cache):
    _put(cache, "p", KIND_STAT, "other/x")
    cache.invalidate("p", "a/b.md")
    assert cache.get_meta("p", KIND_STAT, "other/x") == ("v", 0)


def test_invalidate_through_another_spelling(cache):
    _put(cache, "p", KIND_STAT, "café/x")
    cache.invalidate("p", "/café/x/")
    assert cache.get_meta("p", KIND_STAT, "café/x") is None


def test_invalidate_tree_drops_the_children_of_a_folder(cache):
    for rel in ("a/b/c.md", "a/b/d/e.md", "a/b", "a", "ab/x", "other"):
        _put(cache, "p", KIND_STAT, rel)
        _put(cache, "p", KIND_LIST, rel)
    cache.put_text("p", "a/b/c.md", '"e"', "t", cache.generation())
    _put(cache, "q", KIND_STAT, "a/b/c.md")
    cache.invalidate_tree("p", "a/b")
    for gone in ("a/b/c.md", "a/b/d/e.md", "a/b", "a"):
        assert cache.get_meta("p", KIND_STAT, gone) is None and cache.get_meta("p", KIND_LIST, gone) is None
    assert cache.get_text("p", "a/b/c.md") is None
    assert cache.get_meta("p", KIND_STAT, "ab/x") == ("v", 0)  # a sibling whose name starts the same is not a child
    assert cache.get_meta("p", KIND_STAT, "other") == ("v", 0)
    assert cache.get_meta("q", KIND_STAT, "a/b/c.md") == ("v", 0)


def test_invalidate_tree_goes_through_another_spelling_and_bumps_the_generation(cache):
    _put(cache, "p", KIND_STAT, "café/x")
    gen = cache.generation()
    cache.invalidate_tree("p", "/cafe\u0301/")
    assert cache.get_meta("p", KIND_STAT, "café/x") is None
    cache.put_meta("p", KIND_STAT, "café/y", "v", 10, gen)  # a read that began before: dropped
    assert cache.get_meta("p", KIND_STAT, "café/y") is None


def test_invalidate_project_leaves_other_projects(cache):
    _put(cache, "p", KIND_STAT, "a")
    _put(cache, "q", KIND_STAT, "a")
    cache.invalidate_project("p")
    assert cache.get_meta("q", KIND_STAT, "a") == ("v", 0)


def test_a_put_that_started_before_an_invalidation_is_dropped(cache):
    gen = cache.generation()
    cache.invalidate("p", "a")
    cache.put_meta("p", KIND_STAT, "a", "stale", 10, gen)
    assert cache.get_meta("p", KIND_STAT, "a") is None


def test_entry_count_is_bounded_lru(clock):
    small = ReadCache(max_entries=2, clock=clock)
    for rel in ("a", "b"):
        _put(small, "p", KIND_STAT, rel)
    small.get_meta("p", KIND_STAT, "a")  # a is now the most recent
    _put(small, "p", KIND_STAT, "c")
    assert small.get_meta("p", KIND_STAT, "b") is None


def test_byte_budget_is_bounded(clock):
    small = ReadCache(max_bytes=1000, clock=clock)
    for rel in "abcdefgh":
        small.put_meta("p", KIND_STAT, rel, "v", 300, small.generation())
    assert len(small) <= 3


def test_an_entry_larger_than_the_budget_is_refused(clock):
    small = ReadCache(max_bytes=1000, clock=clock)
    small.put_meta("p", KIND_STAT, "a", "v", 5000, small.generation())
    assert len(small) == 0


def test_clear_empties_everything(cache):
    _put(cache, "p", KIND_STAT, "a")
    cache.clear()
    assert len(cache) == 0
