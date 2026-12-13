# SPDX-License-Identifier: AGPL-3.0-or-later
"""Background upkeep of the kollegarelä queue: lease timeouts, expiry, TTL clearing, and the kill switch sweep.

Touches the database only if it already exists (a gateway that never used the feature creates no file)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path

from .policy import KollegaConfig
from .store import KollegaStore

INTERVAL_S = 60


def tick(path: Path, cfg: KollegaConfig) -> None:
    """One round. Feature off: every open job is invalidated (queued -> expired, claimed -> failed). On: normal sweep."""
    if not Path(path).exists():
        return
    store = KollegaStore.for_path(path)
    if not cfg.enabled:
        store.expire_open("disabled")
    store.sweep()


async def purge_loop(path_fn: Callable[[], Path], cfg_fn: Callable[[], KollegaConfig], *, interval_s: int = INTERVAL_S) -> None:
    while True:
        try:
            await asyncio.to_thread(lambda: tick(path_fn(), cfg_fn()))
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).exception("kollega: upkeep tick failed")  # no question text in scope
        await asyncio.sleep(interval_s)
