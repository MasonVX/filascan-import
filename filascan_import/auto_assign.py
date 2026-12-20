"""Arm FilaMan's existing printer drivers without recording a measurement."""

import inspect
import logging
from functools import partial
from threading import Lock

from fastapi import HTTPException
from sqlalchemy import select

from app.models import Color, Filament, FilamentColor, Spool, SpoolStatus

logger = logging.getLogger(__name__)


async def arm_scan(db, spool_id: int, timeout: int) -> bool:
    # Load optional host APIs only for enabled devices.
    from app.plugins.manager import plugin_manager
    from app.utils.colors import visible_rgb_hex_or_legacy

    spool = await db.get(Spool, spool_id)
    if spool is None:
        raise HTTPException(404, "Spool not found")
    status = await db.get(SpoolStatus, spool.status_id)
    if spool.archived_at is not None or status is None or status.key == "archived":
        raise HTTPException(409, "Spool is not active")
    filament = await db.get(Filament, spool.filament_id)
    if not filament:
        raise HTTPException(409, "Missing filament")
    color = await db.scalar(
        select(Color.hex_code)
        .join(FilamentColor, FilamentColor.color_id == Color.id)
        .where(FilamentColor.filament_id == filament.id)
        .order_by(FilamentColor.position)
        .limit(1)
    )
    base = {
        "tray_info_idx": "GFL99",
        "nozzle_temp_min": 190,
        "nozzle_temp_max": 230,
        "material_type": filament.material_type,
        "color": visible_rgb_hex_or_legacy(color).lstrip("#") if color else "FFFFFF",
    }

    # As in FilaMan's scale handler, only drivers supporting a shared claim
    # can safely wait for the same scan on more than one printer.
    candidates = []
    for printer_id, driver in list(plugin_manager.drivers.items()):
        assign = getattr(driver, "assign_pending_spool", None)
        if not callable(assign):
            continue
        try:
            health = driver.health()
            if health.get("connected") is False or health.get("auto_assign_confirm") == "off":
                continue
            data = await plugin_manager.enrich_filament_data(
                spool_id=spool_id, printer_id=printer_id, filament_data=base.copy()
            )
            shared = "claim" in inspect.signature(assign).parameters
            candidates.append((shared, printer_id, driver, data))
        except Exception:
            logger.exception("Could not prepare printer %s", printer_id)

    lock = Lock()
    claim = partial(lock.acquire, False)
    armed = False
    for shared, printer_id, driver, data in sorted(candidates, key=lambda x: not x[0]):
        if lock.locked() or (armed and not shared):
            break
        if plugin_manager.drivers.get(printer_id) is not driver:
            continue
        if not shared and not claim():
            break
        try:
            await driver.assign_pending_spool(
                spool_id=spool_id, filament_data=data, timeout_seconds=timeout,
                **({"claim": claim} if shared else {}),
            )
            armed = True
        except Exception:
            logger.exception("Could not arm printer %s", printer_id)
    return armed
