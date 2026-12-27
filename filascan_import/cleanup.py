"""Explicit, local review of legacy FilaScan Bambu measurements."""
import hashlib
import json
import re
from math import pi

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.orm import selectinload

from app.models import Color, Filament, FilamentColor, Spool

from .schemas import LEGACY_DIAMETER
from .service import BAMBU_EXTERNAL_ID_PREFIX, _publish_changes


class CleanupSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tokens: list[str] = Field(min_length=1, max_length=500)


def _imported(spool):
    fields = spool.custom_fields or {}
    return (re.fullmatch(r"bambulab:[0-9a-fA-F]{32}", spool.external_id or "")
            and not fields.get("filascan_selected_id")
            and "bambu_filament_length_m" in fields
            and "bambu_production_date" in fields)


def _generated(f):
    fields = f.custom_fields or {}
    material = fields.get("bambu_material_id")
    variant = fields.get("bambu_variant_id")
    label = f.manufacturer_color_name
    return (material and variant and not fields.get("filamentdb_id")
            and f.manufacturer.name.casefold() in {"bambu", "bambu lab"}
            and (f.designation.endswith(f"[{material}-{variant}]")
                 or (label and (f.designation == label or f.designation.endswith(" - " + label))))
            and all(_imported(s) for s in f.spools))


def _findings(f, spools, editable):
    diameter = f.diameter_mm
    if diameter == LEGACY_DIAMETER:
        yield f, "diameter_mm", diameter, 1.75, editable
        diameter = 1.75
    elif diameter is not None and not 1 <= diameter <= 5:
        yield f, "diameter_mm", diameter, None, False
    for target in [f, *spools]:
        width = target.spool_width_mm
        if width is not None and width < 20:
            yield target, "spool_width_mm", width, None, editable and width == 11.489999771118164
    for field, limit in [("drying_temp_c", 200), ("drying_time_hours", 168)]:
        value = getattr(f, field, None)
        if value is not None and not 0 < value <= limit:
            yield f, field, value, None, False
    for field, limit in [("extruder_temp_range_c", 500), ("bed_temp_range_c", 200)]:
        values = getattr(f, field, None) or {}
        if not isinstance(values, dict):
            yield f, field, values, None, False
            continue
        bounds = [values.get(k) for k in ("min", "max") if values.get(k) is not None]
        if any(not isinstance(v, (float, int)) or not 0 < v <= limit for v in bounds) or bounds != sorted(bounds):
            yield f, field, values, None, False
    for s in spools:
        length = s.custom_fields.get("bambu_filament_length_m")
        if isinstance(length, (int, float)) and diameter and 1 <= diameter <= 5 and f.raw_material_weight_g:
            volume = pi / 4 * diameter**2 * length
            if not 0.1 * volume <= f.raw_material_weight_g <= 5 * volume:
                yield s, "bambu_filament_length_m", length, None, False
        gross, tare = s.initial_total_weight_g, s.empty_spool_weight_g
        if tare is None or tare <= 0 or (gross is not None and
                (gross <= tare or (s.remaining_weight_g or 0) > gross - tare + 1)):
            yield s, "empty_spool_weight_g", tare, None, False

    # Only supplement matching RGB when every linked scan agrees on the alpha.
    for link in f.filament_colors:
        if link.position not in (1, 2):
            continue
        key = "bambu_primary_rgba" if link.position == 1 else "bambu_secondary_rgba"
        tags = {str(s.custom_fields.get(key) or "").upper() for s in spools}
        rgb = link.color.hex_code.upper()
        if len(rgb) == 7 and len(tags) == 1:
            tag = tags.pop()
            if tag.startswith(rgb) and re.fullmatch(r"#[0-9A-F]{8}", tag) and not tag.endswith("FF"):
                yield link, key, rgb, tag, editable


async def review(db):
    query = (select(Filament)
             .where(Filament.spools.any(Spool.external_id.startswith(BAMBU_EXTERNAL_ID_PREFIX)))
             .options(selectinload(Filament.spools), selectinload(Filament.manufacturer),
                      selectinload(Filament.filament_colors).selectinload(FilamentColor.color))
             .order_by(Filament.id).execution_options(populate_existing=True))
    rows, changes = [], {}
    checked = 0
    for f in (await db.scalars(query)).all():
        spools = sorted((s for s in f.spools if _imported(s)), key=lambda s: s.id)
        if not spools:
            continue
        checked += 1
        editable = bool(_generated(f))
        for obj, field, before, after, allowed in _findings(f, spools, editable):
            row = dict(filament_id=f.id, name=f.designation, field=field,
                       before=before, after=after, spool_ids=[s.id for s in spools],
                       spool_id=obj.id if isinstance(obj, Spool) else None)
            if not editable:
                row["protected"] = True
            if isinstance(obj, FilamentColor):
                row.update(position=obj.position, color_id=obj.color_id, color_name=obj.color.name)
            if allowed:
                snapshot = [row, f.updated_at, [(s.id, s.updated_at) for s in spools]]
                token = hashlib.sha256(json.dumps(snapshot, default=str, sort_keys=True).encode()).hexdigest()
                changes[token] = (obj, row)
                row["token"] = token
            rows.append(row)
    return {"checked": checked, "rows": rows}, changes


async def apply_selection(db, selection):
    try:
        _, changes = await review(db)
        tokens = set(selection.tokens)
        if len(tokens) != len(selection.tokens) or not tokens.issubset(changes):
            raise HTTPException(409, "Preview expired")
        for token in tokens:
            obj, row = changes[token]
            if isinstance(obj, FilamentColor):
                # Never edit a shared RGB color in place.
                color = await db.scalar(select(Color).where(
                    Color.name == row["color_name"], Color.hex_code == row["after"]))
                if color is None:
                    color = Color(name=row["color_name"], hex_code=row["after"])
                    db.add(color)
                    await db.flush()
                column, old, new = FilamentColor.color_id, row["color_id"], color.id
            else:
                column = getattr(type(obj), row["field"])
                old, new = row["before"], row["after"]
            result = await db.execute(update(type(obj)).where(
                type(obj).id == obj.id, column == old).values({column: new}))
            if result.rowcount != 1:
                raise HTTPException(409, "Preview expired")
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    await _publish_changes()
    return {"applied": len(tokens)}
