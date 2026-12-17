# SPDX-License-Identifier: AGPL-3.0-or-later
"""Background upkeep of the castle queue: expiry, TTL clearing, and the kill switch sweep.

Touches the database only if it already exists (a gateway that never used the feature creates no file)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path

from .policy import CastleConfig
from .store import CastleStore

INTERVAL_S = 60


def tick(path: Path, cfg: CastleConfig) -> None:
    """One round. Feature off: every open job is invalidated. On: normal sweep."""
    if not Path(path).exists():
        return
    store = CastleStore.for_path(path)
    if not cfg.enabled:
        store.expire_open("disabled")
    store.sweep()


async def purge_loop(path_fn: Callable[[], Path], cfg_fn: Callable[[], CastleConfig], *, interval_s: int = INTERVAL_S) -> None:
    while True:
        try:
            await asyncio.to_thread(lambda: tick(path_fn(), cfg_fn()))
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).exception("castle: upkeep tick failed")  # no message text in scope
        await asyncio.sleep(interval_s)
