# SPDX-License-Identifier: AGPL-3.0-or-later
import pytest


@pytest.fixture(autouse=True)
def _clear_free_window_cache():
    from memaix_gateway.booking import routes

    routes._free_cache.clear()
    yield
    routes._free_cache.clear()


@pytest.fixture(autouse=True)
def _reset_write_breaker():
    from memaix_gateway import write_breaker

    write_breaker.DEFAULT.reset()
    yield
    write_breaker.DEFAULT.reset()


@pytest.fixture(autouse=True)
def _reset_file_store_singletons():
    """The sync manager and the health monitor are process-wide and remember refusals: no test may inherit another's."""
    from memaix_gateway import server

    server._nc_sync = None
    server._file_health = None
    yield
    server._nc_sync = None
    server._file_health = None
