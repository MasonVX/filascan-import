"""Read-only inventory checks and explicit corrections of known legacy values."""
import hashlib
import json
import re
from math import pi

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.orm import selectinload

from app.models import Color, Filament, FilamentColor, Manufacturer, Spool

from .schemas import LEGACY_DIAMETER
from .service import BAMBU_EXTERNAL_ID_PREFIX, _publish_changes

LEGACY_WIDTH = 11.489999771118164
NARROW_SPOOL_WIDTH = 20
BAMBU_MANUFACTURERS = ("bambu", "bambu lab")
BAMBU_TRAY_ID = re.compile(r"bambulab:[0-9a-fA-F]{32}")
DIMENSION_FIELDS = {"diameter_mm", "spool_width_mm"}


class CleanupSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tokens: list[str] = Field(min_length=1, max_length=500)


def _imported(spool):
    fields = spool.custom_fields or {}
    return (BAMBU_TRAY_ID.fullmatch(spool.external_id or "")
            and not fields.get("filascan_selected_id")
            and "bambu_filament_length_m" in fields
            and "bambu_production_date" in fields)


def _generated(f, all_spools_imported):
    fields = f.custom_fields or {}
    material = fields.get("bambu_material_id")
    variant = fields.get("bambu_variant_id")
    label = f.manufacturer_color_name
    return (material and variant
            and f.manufacturer.name.casefold() in BAMBU_MANUFACTURERS
            and (f.designation.endswith(f"[{material}-{variant}]")
                 or (label and (f.designation == label or f.designation.endswith(" - " + label))))
            and all_spools_imported)


def _unlinked_unprotected():
    # Protect the profile's own links, not a catalog link on its manufacturer.
    # Use the same rule for opening a proposal and in the conditional UPDATE.
    catalog_id = Filament.custom_fields["filamentdb_id"].as_string()
    source_id = Filament.custom_fields[("catalog_sources", "filamentdb", "id")].as_string()
    return and_(
        or_(catalog_id.is_(None), catalog_id == ""),
        or_(source_id.is_(None), source_id == ""),
        Filament.filamentdb_spool_profile_id.is_(None),
        Filament.fdb_protected.is_(False),
        ~Filament.manufacturer.has(and_(Manufacturer.fdb_protected.is_(True),
                                       Manufacturer.fdb_protect_filaments.is_(True))),
    )


def _dimension_findings(f, spools, imports):
    imported_ids = {s.id for s in imports}
    diameter = f.diameter_mm
    if diameter == LEGACY_DIAMETER:
        yield f, "diameter_mm", diameter, 1.75, True, not imports
    elif imports and diameter is not None and not 1 <= diameter <= 5:
        yield f, "diameter_mm", diameter, None, False, False

    bambu_manufacturer = f.manufacturer.name.strip().casefold() in BAMBU_MANUFACTURERS
    bambu_spool_ids = (
        {s.id for s in spools if BAMBU_TRAY_ID.fullmatch(s.external_id or "")}
        if not bambu_manufacturer else set()
    )
    for target in [f, *spools]:
        width = target.spool_width_mm
        if width is None or not width < NARROW_SPOOL_WIDTH:
            continue
        imported = bool(imports) if target is f else target.id in imported_ids
        bambu = bambu_manufacturer or (bool(bambu_spool_ids) if target is f
                                       else target.id in bambu_spool_ids)
        if imported or width == LEGACY_WIDTH or bambu:
            yield target, "spool_width_mm", width, None, width == LEGACY_WIDTH, not imported


def _other_findings(f, spools):
    diameter = 1.75 if f.diameter_mm == LEGACY_DIAMETER else f.diameter_mm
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
                yield link, key, rgb, tag, True


async def review(db):
    # Exact signatures do not need a manufacturer or an import marker.
    candidates = or_(
        Filament.spools.any(Spool.external_id.startswith(BAMBU_EXTERNAL_ID_PREFIX)),
        and_(
            Filament.manufacturer.has(func.lower(func.trim(Manufacturer.name)).in_(BAMBU_MANUFACTURERS)),
            or_(Filament.spool_width_mm < NARROW_SPOOL_WIDTH,
                Filament.spools.any(Spool.spool_width_mm < NARROW_SPOOL_WIDTH)),
        ),
        Filament.diameter_mm == LEGACY_DIAMETER,
        Filament.spool_width_mm == LEGACY_WIDTH,
        Filament.spools.any(Spool.spool_width_mm == LEGACY_WIDTH),
    )
    query = (select(Filament, _unlinked_unprotected().label("locally_editable"))
             .where(candidates)
             .options(selectinload(Filament.spools), selectinload(Filament.manufacturer),
                      selectinload(Filament.filament_colors).selectinload(FilamentColor.color))
             .order_by(Filament.id).execution_options(populate_existing=True))
    rows, changes = [], {}
    checked = imports_checked = 0
    for f, locally_editable in (await db.execute(query)).all():
        spools = sorted(f.spools, key=lambda s: s.id)
        imports = [s for s in spools if _imported(s)]
        checked += 1
        imports_checked += bool(imports)
        generated = bool(imports and _generated(f, len(imports) == len(spools)))
        findings = list(_dimension_findings(f, spools, imports))
        if imports:
            findings.extend((*finding, False) for finding in _other_findings(f, imports))
        for obj, field, before, after, fixable, inventory_only in findings:
            is_dimension = field in DIMENSION_FIELDS
            editable = locally_editable and (is_dimension or generated)
            affected = [obj] if isinstance(obj, Spool) else spools
            row = dict(filament_id=f.id, name=f.designation, field=field,
                       before=before, after=after, spool_ids=[s.id for s in affected],
                       spool_id=obj.id if isinstance(obj, Spool) else None)
            if is_dimension:
                row["known_signature"] = fixable
            if not locally_editable:
                row["protected"] = True
            elif inventory_only and not fixable:
                row["inventory_only"] = True
            elif not editable:
                row["protected"] = True
            if isinstance(obj, FilamentColor):
                row.update(position=obj.position, color_id=obj.color_id, color_name=obj.color.name)
            if editable and fixable:
                snapshot = [row, f.updated_at, [(s.id, s.updated_at) for s in spools]]
                token = hashlib.sha256(json.dumps(snapshot, default=str, sort_keys=True).encode()).hexdigest()
                changes[token] = (obj, row)
                row["token"] = token
            rows.append(row)
    return {"checked": checked, "imports_checked": imports_checked, "rows": rows}, changes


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
            model = type(obj)
            # Compare the old value and current catalog/safety state at write time.
            # Also reject a spool or color link re-assigned to another profile.
            local_guard = _unlinked_unprotected() if model is Filament else and_(
                model.filament_id == row["filament_id"], model.filament.has(_unlinked_unprotected())
            )
            result = await db.execute(
                update(model).where(model.id == obj.id, column == old, local_guard)
                .values({column: new}).execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                raise HTTPException(409, "Preview expired")
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    await _publish_changes()
    return {"applied": len(tokens)}
