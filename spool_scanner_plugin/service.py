"""Transactional, idempotent FilaScan inventory import."""

import hashlib
import json
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import JSON, String, case, cast, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import flag_modified

from app.core.event_bus import event_bus
from app.core.security import Principal
from app.models import (
    Color,
    Device,
    Filament,
    FilamentColor,
    Location,
    Manufacturer,
    Spool,
    SpoolStatus,
    SystemExtraField,
)
from app.services.spool_service import SpoolService


from .schemas import (
    ArchiveSpoolResponse,
    BambuSpoolImport,
    CreateSpoolRequest,
    CreateSpoolResponse,
    ImportResponse,
    MoveLocationResponse,
    OpenPrintTagSpoolImport,
    RfidTagBindingResponse,
    RfidTagResolveResponse,
)


logger = logging.getLogger(__name__)
PLUGIN_KEY = "spool_scanner_plugin"
BAMBU_EXTERNAL_ID_PREFIX = "bambulab:"
OPENPRINTTAG_EXTERNAL_ID_PREFIX = "openprinttag:"
ARTICLE_NUMBER_FIELD = "article_number"
FILAMENT_IMAGE_URL_FIELD = "filament_image_url"
FILAMENT_IMAGE_PROVIDER_FIELD = "filament_image_provider"
_BAMBU_PRODUCT_CODE_RE = re.compile(r"(?<!\d)(\d{5})(?!\d)")
_FILAMENT_FAMILY_NAMES = {
    "hf": "Hf",
    "silk+": "Silk Plus",
    "silk plus": "Silk Plus",
}


class MissingDiameter(Exception):
    """No matching local product supplies a required filament diameter."""


class ImportConflict(Exception):
    """The Tray UUID already belongs to incompatible inventory data."""


class ImportUnavailable(Exception):
    """FilaMan is missing a prerequisite required for the import."""


class InvalidStorageLocation(Exception):
    """The selected location cannot hold a user-managed spool."""


class SpoolNotFound(Exception):
    """The requested spool does not exist."""


class StorageLocationNotFound(Exception):
    """The requested storage location does not exist."""


class ArchiveUnavailable(Exception):
    """FilaMan is missing the system status required for archiving."""


class RfidTagConflict(Exception):
    """A physical tag cannot be bound without replacing an existing identity."""


@dataclass
class ImportResult:
    response: ImportResponse
    http_status: int


def canonical_external_id(tray_uuid: str) -> str:
    return f"{BAMBU_EXTERNAL_ID_PREFIX}{tray_uuid.upper()}"


def canonical_openprinttag_external_id(instance_uuid: str) -> str:
    return f"{OPENPRINTTAG_EXTERNAL_ID_PREFIX}{instance_uuid.lower()}"


def _legacy_filament_designation(data: BambuSpoolImport) -> str:
    return (
        f"{data.official_material_name} · {data.color_name} "
        f"[{data.material_id}-{data.variant_id}]"
    )


def _is_legacy_generated_designation(
    filament: Filament, data: BambuSpoolImport
) -> bool:
    """Recognize the old technical fallback even if its material label changed."""
    suffix = re.escape(f"[{data.material_id}-{data.variant_id}]")
    match = re.fullmatch(
        rf".+ · (?P<color>.+) {suffix}",
        filament.designation,
        flags=re.IGNORECASE,
    )
    return bool(
        match
        and match.group("color").strip().casefold()
        == data.color_name.strip().casefold()
    )


def _filament_family(data: BambuSpoolImport) -> str:
    """Return the FilamentDB-style family name for generated Bambu entries."""
    value = data.detailed_filament_type or data.official_material_name
    value = re.sub(r"^Bambu(?:\s+Lab)?\s+", "", value, flags=re.IGNORECASE)
    value = re.sub(
        rf"^{re.escape(data.filament_type)}(?:\s+|-)?",
        "",
        value,
        flags=re.IGNORECASE,
    ).strip(" -")
    if value.casefold() == "basic":
        return ""
    return _FILAMENT_FAMILY_NAMES.get(value.casefold(), value)


def _color_label(data: BambuSpoolImport) -> str:
    product_code = _product_code(data.bambu_color_code)
    if product_code and _product_code(data.color_name) != product_code:
        return f"{data.color_name} ({product_code})"
    return data.color_name


def _material_subgroup(data: BambuSpoolImport) -> str | None:
    family = _filament_family(data)
    if not family:
        return None
    return re.sub(r"[^a-z0-9]+", "-", family.casefold()).strip("-")


def _filament_designation(data: BambuSpoolImport) -> str:
    family = _filament_family(data)
    color_label = _color_label(data)
    return f"{family} - {color_label}" if family else color_label


def _native_hex(rgba: str) -> str:
    return rgba[:7] if len(rgba) == 9 and rgba.endswith("FF") else rgba


def _ordered_hex(filament: Filament) -> list[str]:
    return [
        item.color.hex_code.upper()
        for item in sorted(filament.filament_colors, key=lambda item: item.position)
        if item.color is not None
    ]


def _compatible_colors(stored: list[str], scanned: list[str]) -> bool:
    # Old RGB records lack alpha. Never match different explicit alpha values.
    return len(stored) == len(scanned) and all(
        color in (rgba, rgba[:7]) for color, rgba in zip(stored, scanned)
    )


def _product_code(value: object) -> str | None:
    match = _BAMBU_PRODUCT_CODE_RE.search(str(value or ""))
    return match.group(1) if match else None


def _filament_product_codes(filament: Filament) -> set[str]:
    values = (
        filament.designation,
        filament.manufacturer_color_name,
        (filament.custom_fields or {}).get(ARTICLE_NUMBER_FIELD),
        (filament.custom_fields or {}).get("bambu_color_code"),
        (filament.custom_fields or {}).get("bambu_product_code"),
    )
    return {code for value in values for code in _BAMBU_PRODUCT_CODE_RE.findall(str(value or ""))}


def _filament_custom_fields(data: BambuSpoolImport) -> dict:
    return {
        ARTICLE_NUMBER_FIELD: _product_code(data.bambu_color_code),
        "bambu_material_id": data.material_id,
        "bambu_variant_id": data.variant_id,
        "bambu_detailed_filament_type": data.detailed_filament_type,
        "bambu_nozzle_temperature_min_c": data.nozzle_temperature_min_c,
        "bambu_nozzle_temperature_max_c": data.nozzle_temperature_max_c,
        "bambu_bed_temperature_c": data.bed_temperature_c,
        "bambu_drying_temperature_c": data.drying_temperature_c,
        "bambu_drying_time_h": data.drying_time_h,
        FILAMENT_IMAGE_URL_FIELD: data.product_image_url,
        FILAMENT_IMAGE_PROVIDER_FIELD: (
            "bambulab" if data.product_image_url else None
        ),
    }


def _spool_custom_fields(data: BambuSpoolImport) -> dict:
    return {
        "bambu_primary_rgba": data.primary_rgba,
        "bambu_secondary_rgba": data.secondary_rgba,
        "bambu_filament_length_m": data.filament_length_m,
        "bambu_production_date": data.production_date,
    }


EXTRA_FIELD_DEFINITIONS = (
    (
        "filament",
        ARTICLE_NUMBER_FIELD,
        "Bambu Color Code (Article Number)",
        "text",
        {"max_length": 5},
    ),
    (
        "spool",
        "bambu_filament_length_m",
        "Filament Length",
        "number",
        {"unit": "m", "decimal_places": 2, "min_bound": 0},
    ),
    (
        "spool",
        "bambu_production_date",
        "Bambu Production Date",
        "text",
        {"max_length": 64},
    ),
)


async def _ensure_extra_fields(db: AsyncSession) -> None:
    result = await db.execute(select(SystemExtraField))
    fields = list(result.scalars().all())
    desired = {
        (target_type, key)
        for target_type, key, _label, _field_type, _config in EXTRA_FIELD_DEFINITIONS
    }
    for field in fields:
        if field.source == PLUGIN_KEY and (field.target_type, field.key) not in desired:
            await db.delete(field)

    existing = {(field.target_type, field.key): field for field in fields}
    for target_type, key, label, field_type, config in EXTRA_FIELD_DEFINITIONS:
        field = existing.get((target_type, key))
        if field is None:
            db.add(
                SystemExtraField(
                    target_type=target_type,
                    key=key,
                    label=label,
                    field_type=field_type,
                    source=PLUGIN_KEY,
                    config=config,
                )
            )
        elif field.source == PLUGIN_KEY:
            field.label = label
            field.field_type = field_type
            field.config = config


async def _load_spool(db: AsyncSession, external_id: str) -> Spool | None:
    result = await db.execute(
        select(Spool)
        .where(Spool.external_id == external_id)
        .options(
            selectinload(Spool.filament).selectinload(Filament.manufacturer),
            selectinload(Spool.filament)
            .selectinload(Filament.filament_colors)
            .selectinload(FilamentColor.color),
        )
    )
    return result.scalar_one_or_none()


def _words(text):
    return " ".join(re.findall(r"[^\W_]+", (text or "").casefold().replace("+", " plus ")))


def _identity(data):
    if isinstance(data, BambuSpoolImport):
        return canonical_external_id(data.external_id)
    return canonical_openprinttag_external_id(data.external_id)


def _rank(f, data):
    bambu = isinstance(data, BambuSpoolImport)
    scan = data.ordered_rgba()
    colors = _ordered_hex(f)
    exact = list(map(_native_hex, colors)) == list(map(_native_hex, scan))
    compatible = exact or _compatible_colors(colors, scan)
    distance = 999999
    if len(colors) == len(scan) and all(re.fullmatch(r"#[A-F0-9]{6}(?:[A-F0-9]{2})?", c) for c in colors):
        # Weight green more than blue. Proximity is only a suggestion, never a match.
        distance = max(sum(weight * (int(a[i:i+2], 16) - int(b[i:i+2], 16)) ** 2
                           for i, weight in ((1, 2), (3, 4), (5, 1)))
                       for a, b in zip(colors, scan))
    fields = f.custom_fields or {}
    codes = _filament_product_codes(f) if bambu else set()
    code = _product_code(data.bambu_color_code) if bambu else None
    same_code = code in codes
    product = (data.detailed_filament_type or data.official_material_name) if bambu else data.material_name
    name = _words(f.designation)
    material = _words(f.material_type)
    def stripped(value):
        return _words(value).removeprefix(_words(data.manufacturer) + " ").removeprefix(material + " ")
    same_name = stripped(f.designation) == stripped(_filament_designation(data) if bambu else product)
    color_name = _words(f.manufacturer_color_name) == _words(data.color_name)
    families = {"basic", "matte", "silk", "cf", "translucent", "hf", "metal", "tough", "gf"}
    scanned_family = set(_words(product).split()) & families
    family = set((name + " " + _words(f.material_subgroup)).split()) & families
    differences = []
    if family and family != scanned_family:
        differences.append("family")
    if data.diameter_mm and f.diameter_mm and abs(f.diameter_mm - data.diameter_mm) > .01:
        differences.append("diameter")
    ids = False
    if bambu:
        mid = str(fields.get("bambu_material_id") or "").upper()
        vid = str(fields.get("bambu_variant_id") or "").upper()
        ids = ((mid, vid) == (data.material_id, data.variant_id)
               and bool(re.fullmatch(r"[A-Z0-9]+-[A-Z0-9]+", vid))
               and bool(re.fullmatch(r"G[A-Z0-9]+", mid)))
        if mid and mid != data.material_id or vid and vid != data.variant_id:
            differences.append("variant")
        if len(codes) > 1 or code and codes and not same_code:
            differences.append("code")
    if not compatible:
        differences.append("alpha" if distance == 0 else "colors")
    if not (same_code or ids or same_name or color_name or distance <= 11000):
        return None
    if bambu:
        safe = same_code or ids
    else:
        safe = same_name and stripped(product) not in ("", material)
    safe = safe and not differences
    reason = ("code" if same_code else "ids" if ids else "name" if same_name or color_name
              else "color" if compatible else "near")
    rank = (not safe, not same_code, not ids, not exact, not compatible, not same_name, distance, name, f.id)
    return rank, safe, exact, dict(filament_id=f.id, name=f.designation, colors=colors,
                                   reason=reason, differences=differences, codes=sorted(codes))


async def _catalog(db, data):
    material = data.filament_type if isinstance(data, BambuSpoolImport) else data.material_type
    rows = (await db.scalars(select(Filament).join(Filament.manufacturer).where(
        func.lower(Manufacturer.name) == data.manufacturer.lower(),
        func.lower(Filament.material_type) == material.lower()
    ).options(selectinload(Filament.filament_colors).selectinload(FilamentColor.color))
      .order_by(Filament.id).execution_options(populate_existing=True))).all()
    ranked = sorted(r for f in rows if (r := _rank(f, data)))
    # A repeated ID pair in this catalog needs an independent product code.
    pairs = []
    if isinstance(data, BambuSpoolImport):
        pairs = [f for f in rows
                 if str((f.custom_fields or {}).get("bambu_material_id")).upper() == data.material_id
                 and str((f.custom_fields or {}).get("bambu_variant_id")).upper() == data.variant_id]
    safe = [r for r in ranked if r[1] and (len(pairs) <= 1 or r[3]["reason"] != "ids")]
    exact = [r for r in safe if r[2]]
    best = exact or safe
    match = best[0][3]["filament_id"] if len(best) == 1 else None
    snapshot = [(f.id, f.manufacturer_id, f.material_type, f.designation, f.manufacturer_color_name, f.material_subgroup,
                 f.diameter_mm, f.custom_fields, _ordered_hex(f), f.updated_at) for f in rows]
    revision = hashlib.sha256(json.dumps([data.model_dump(exclude={"decision"}), snapshot],
                                         sort_keys=True, default=str).encode()).hexdigest()
    return dict(manufacturer_id=rows[0].manufacturer_id if rows else None,
                material=rows[0].material_type if rows else material,
                status="matched" if match else "selection_required" if ranked else "not_found",
                revision=revision, filament_id=match, candidates=[r[3] for r in ranked[:5]]), {f.id: f for f in rows}


async def preview_import(db, data):
    existing = await _load_spool(db, _identity(data))
    if existing:
        if isinstance(data, BambuSpoolImport):
            _assert_compatible(existing, data)
        else:
            _assert_openprinttag_compatible(existing, data)
        return dict(status="matched", filament_id=existing.filament_id, spool_id=existing.id, candidates=[])
    await _validate_storage_location(db, data.location_id)
    return (await _catalog(db, data))[0]


async def _chosen_filament(db, data):
    preview, rows = await _catalog(db, data)
    decision = data.decision
    if decision:
        if decision.revision != preview["revision"]:
            raise ImportConflict("Catalog or scan changed. Review again")
        if decision.create:
            if preview["status"] == "matched":
                raise ImportConflict("A matching filament exists")
            return None
        fid = decision.filament_id
    else:
        fid = preview["filament_id"]
    if fid not in rows:
        raise ImportConflict("Filament selection required")
    return rows[fid]


def _ordered_color_ids(filament: Filament) -> list[int]:
    return [
        item.color_id
        for item in sorted(filament.filament_colors, key=lambda item: item.position)
    ]


def _assert_compatible(spool: Spool, data: BambuSpoolImport) -> None:
    filament = spool.filament
    manufacturer = filament.manufacturer
    if manufacturer.name.casefold() != data.manufacturer.casefold():
        raise ImportConflict(
            "Existing spool belongs to an incompatible manufacturer"
        )
    if filament.material_type.casefold() != data.filament_type.casefold():
        raise ImportConflict("Existing spool belongs to an incompatible material type")

    manual = (spool.custom_fields or {}).get("filascan_selected_id") == filament.id
    existing = _ordered_hex(filament)
    if not manual and existing and not _compatible_colors(existing, data.ordered_rgba()):
        raise ImportConflict("Existing spool has incompatible ordered colors")

    fields = {**({} if manual else spool.filament.custom_fields or {}), **(spool.custom_fields or {})}
    comparisons = {
        "bambu_material_id": data.material_id,
        "bambu_variant_id": data.variant_id,
        "bambu_primary_rgba": data.primary_rgba,
        "bambu_secondary_rgba": data.secondary_rgba,
    }
    for key, expected in comparisons.items():
        actual = fields.get(key)
        if actual not in (None, "") and str(actual).upper() != str(expected or "").upper():
            raise ImportConflict(
                f"Existing spool has incompatible {key} for this Tray UUID"
            )


def _merge_missing(target: dict | None, incoming: dict) -> tuple[dict, bool]:
    merged = dict(target or {})
    changed = False
    for key, value in incoming.items():
        if value is not None and merged.get(key) in (None, ""):
            merged[key] = value
            changed = True
    return merged, changed


def _is_filascan_generated_filament(
    filament: Filament, data: BambuSpoolImport
) -> bool:
    fields = filament.custom_fields or {}
    return (
        (
            filament.designation.casefold() == _filament_designation(data).casefold()
            or _is_legacy_generated_designation(filament, data)
        )
        and str(fields.get("bambu_material_id") or "").upper() == data.material_id
        and str(fields.get("bambu_variant_id") or "").upper() == data.variant_id
    )


def _migrate_legacy_generated_filament(
    filament: Filament, data: BambuSpoolImport
) -> bool:
    """Rename only a structurally verified legacy fallback created by this plugin."""
    if (
        not _is_legacy_generated_designation(filament, data)
        or not _is_filascan_generated_filament(filament, data)
    ):
        return False
    filament.designation = _filament_designation(data)
    filament.manufacturer_color_name = _color_label(data)
    filament.material_subgroup = _material_subgroup(data)
    return True


def _native_temperatures(data: BambuSpoolImport | OpenPrintTagSpoolImport) -> dict:
    nozzle_min = data.nozzle_temperature_min_c
    nozzle_max = data.nozzle_temperature_max_c
    if isinstance(data, BambuSpoolImport):
        bed_min = bed_max = data.bed_temperature_c
    else:
        bed_min, bed_max = data.bed_min_c, data.bed_max_c
    fields = {
        "extruder_temp_range_c": (
            {"min": nozzle_min, "max": nozzle_max}
            if nozzle_min is not None or nozzle_max is not None
            else None
        ),
        "bed_temp_range_c": (
            {"min": bed_min, "max": bed_max}
            if bed_min is not None or bed_max is not None
            else None
        ),
        "drying_temp_c": data.drying_temperature_c,
        "drying_time_hours": data.drying_time_h,
    }
    # Older FilaMan models only support the legacy custom fields.
    return {
        field: value
        for field, value in fields.items()
        if value is not None and hasattr(Filament, field)
    }


async def _fill_native_temperatures(
    db: AsyncSession, filament: Filament, data: BambuSpoolImport | OpenPrintTagSpoolImport
) -> bool:
    changed = False
    for field, value in _native_temperatures(data).items():
        if getattr(filament, field) is not None:
            continue
        column = getattr(Filament, field)
        empty = column.is_(None)
        if isinstance(column.type, JSON):
            empty |= cast(column, String) == "null"
        # Check at write time in case another request filled the field after our read.
        result = await db.execute(
            update(Filament)
            .where(Filament.id == filament.id, empty)
            .values({column: value})
            .execution_options(synchronize_session=False)
        )
        changed = changed or result.rowcount > 0
    return changed


async def _merge_filament_metadata(
    db: AsyncSession, filament: Filament, data: BambuSpoolImport
) -> bool:
    fields, changed = _merge_missing(
        filament.custom_fields, _filament_custom_fields(data)
    )
    if changed:
        filament.custom_fields = fields
        flag_modified(filament, "custom_fields")
    if data.product_image_url and filament.shop_url == data.product_image_url:
        filament.shop_url = None
        changed = True
    if await _fill_native_temperatures(db, filament, data):
        changed = True
    return changed


def _existing_response(spool: Spool, data: BambuSpoolImport, status: str) -> ImportResponse:
    return ImportResponse(
        status=status,
        spool_id=spool.id,
        filament_id=spool.filament_id,
        manufacturer_id=spool.filament.manufacturer_id,
        color_ids=_ordered_color_ids(spool.filament),
        external_id=spool.external_id or canonical_external_id(data.external_id),
        tray_uuid=data.external_id,
    )


async def _resolve_existing(
    db: AsyncSession,
    spool: Spool,
    data: BambuSpoolImport,
    device: Device,
) -> tuple[ImportResponse, bool]:
    _assert_compatible(spool, data)
    await _ensure_extra_fields(db)
    changed = False
    # Keep legacy repairs limited to our own matching, generated records.
    if (not (spool.custom_fields or {}).get("filascan_selected_id")
            and _is_filascan_generated_filament(spool.filament, data)
            and not (_filament_product_codes(spool.filament) - {_product_code(data.bambu_color_code)})):
        changed = _migrate_legacy_generated_filament(spool.filament, data)
        changed |= await _merge_filament_metadata(db, spool.filament, data)

    spool_fields, spool_changed = _merge_missing(
        spool.custom_fields, _spool_custom_fields(data)
    )
    if spool_changed:
        spool.custom_fields = spool_fields
        flag_modified(spool, "custom_fields")
        changed = True

    archived_status = await _get_status_by_key(db, "archived")
    if archived_status is not None and spool.status_id == archived_status.id:
        active_status = await _resolve_status(db)
        await SpoolService(db).change_status(
            spool=spool,
            status_key=active_status.key,
            event_at=datetime.now(timezone.utc),
            principal=_device_principal(device),
            source="filascan",
            note=f"Restored by Spool Scanner device {device.name}",
        )
        changed = True

    return _existing_response(spool, data, "updated" if changed else "existing"), changed


async def _get_status_by_key(
    db: AsyncSession, status_key: str
) -> SpoolStatus | None:
    result = await db.execute(
        select(SpoolStatus).where(SpoolStatus.key == status_key)
    )
    return result.scalar_one_or_none()


async def _resolve_status(db: AsyncSession) -> SpoolStatus:
    result = await db.execute(
        select(SpoolStatus)
        .where(SpoolStatus.key != "archived")
        .order_by(
            case(
                (SpoolStatus.key == "new", 0),
                (SpoolStatus.key == "opened", 1),
                else_=2,
            ),
            SpoolStatus.id,
        )
    )
    status = result.scalars().first()
    if status is None:
        raise ImportUnavailable("FilaMan has no spool statuses")
    return status


def _is_bambu_driver_managed(location: Location) -> bool:
    managed_by = str((location.custom_fields or {}).get("managed_by") or "")
    return managed_by.strip().casefold() in {
        "bambulab",
        "bambulab_plugin",
        "bambu_lab",
        "bambu_lab_plugin",
    }


def _device_principal(device: Device) -> Principal:
    return Principal(
        auth_type="device",
        device_id=device.id,
        scopes=device.scopes,
    )


def _assert_storage_location(location: Location) -> None:
    identifier = str(location.identifier or "").strip()
    if identifier.casefold().startswith(BAMBU_EXTERNAL_ID_PREFIX.rstrip(":")):
        raise InvalidStorageLocation(
            "The selected location is managed by a printer driver"
        )
    if location.is_driver_managed or _is_bambu_driver_managed(location):
        raise InvalidStorageLocation(
            "The selected location is managed by a printer driver"
        )


async def _validate_storage_location(
    db: AsyncSession, location_id: int
) -> Location:
    location = await db.get(Location, location_id)
    if location is None:
        raise InvalidStorageLocation("The selected storage location does not exist")

    _assert_storage_location(location)
    return location


async def create_manual_spool(db: AsyncSession, data: CreateSpoolRequest) -> CreateSpoolResponse:
    """Create one unbound spool, using the request UUID for safe retries."""
    external_id = f"filascan-request:{data.request_id}"
    fingerprint = {
        "filament_id": data.filament_id,
        "location_id": data.location_id,
        "filament_weight_g": data.filament_weight_g,
    }
    if data.previous_spool_id is not None:
        if not data.chip_uid or len(data.chip_uid) != 14:
            raise ImportConflict("Sticker reuse requires a seven-byte UID")
        fingerprint["previous_spool_id"] = data.previous_spool_id
    if data.chip_uid is not None:
        fingerprint["chip_uid"] = data.chip_uid
    try:
        await _lock_rfid_binding(db)
        existing = await _load_spool(db, external_id)
        if existing is not None:
            if (existing.custom_fields or {}).get("filascan_create_request") != fingerprint:
                raise ImportConflict("Request ID was used with different parameters")
            response = CreateSpoolResponse(status="existing", spool_id=existing.id)
            await db.rollback()
            return response
        if data.chip_uid is not None:
            spool_owners, location_owners = await _rfid_owners(db, data.chip_uid)
            if data.previous_spool_id is not None:
                if location_owners or [owner.id for owner, _ in spool_owners] != [data.previous_spool_id]:
                    raise ImportConflict("Sticker ownership changed")
            elif spool_owners or location_owners:
                raise ImportConflict(
                    "This RFID chip is already assigned to another spool or location"
                )
        await _validate_storage_location(db, data.location_id)
        filament = await db.get(Filament, data.filament_id)
        if filament is None:
            raise ImportConflict("Selected filament does not exist")
        status = await _resolve_status(db)
        if status.key != "new":
            raise ImportUnavailable("FilaMan has no new spool status")
        tare = filament.default_spool_weight_g
        if tare is None:
            tare = 250
        spool = Spool(
            filament_id=filament.id,
            location_id=data.location_id,
            status_id=status.id,
            external_id=external_id,
            stocked_in_at=datetime.now(timezone.utc),
            initial_total_weight_g=data.filament_weight_g + tare,
            empty_spool_weight_g=tare,
            remaining_weight_g=data.filament_weight_g,
            spool_outer_diameter_mm=filament.spool_outer_diameter_mm,
            spool_width_mm=filament.spool_width_mm,
            spool_material=filament.spool_material,
            custom_fields={"filascan_create_request": fingerprint},
        )
        db.add(spool)
        await db.flush()
        response = CreateSpoolResponse(status="created", spool_id=spool.id)
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    await _publish_changes()
    return response


async def move_spool_location(
    db: AsyncSession,
    spool_id: int,
    location_id: int,
    device: Device,
) -> MoveLocationResponse:
    spool = await db.get(Spool, spool_id)
    if spool is None:
        raise SpoolNotFound("The requested spool does not exist")

    location = await db.get(Location, location_id)
    if location is None:
        raise StorageLocationNotFound("The selected storage location does not exist")

    _assert_storage_location(location)

    response = MoveLocationResponse(
        spool_id=spool.id,
        location_id=location.id,
        location_name=location.name,
    )
    if spool.location_id == location.id:
        return response

    await SpoolService(db).move_location(
        spool=spool,
        to_location_id=location.id,
        event_at=datetime.now(timezone.utc),
        principal=_device_principal(device),
        source="filascan",
        note=f"Located by Spool Scanner device {device.name}",
    )
    try:
        await event_bus.publish({"event": "spools_changed"})
    except Exception:
        logger.warning(
            "FilaScan location move committed but spools_changed publication failed"
        )
    return response


async def archive_spool(
    db: AsyncSession,
    spool_id: int,
    device: Device,
) -> ArchiveSpoolResponse:
    spool = await db.get(Spool, spool_id)
    if spool is None:
        raise SpoolNotFound("The requested spool does not exist")

    archived_status = await _get_status_by_key(db, "archived")
    if archived_status is None:
        raise ArchiveUnavailable("FilaMan has no archived spool status")

    response = ArchiveSpoolResponse(spool_id=spool.id)
    if spool.status_id == archived_status.id:
        return response

    await SpoolService(db).change_status(
        spool=spool,
        status_key="archived",
        event_at=datetime.now(timezone.utc),
        principal=_device_principal(device),
        source="filascan",
        note=f"Archived by Spool Scanner device {device.name}",
    )
    try:
        await event_bus.publish({"event": "spools_changed"})
    except Exception:
        logger.warning(
            "FilaScan spool archive committed but spools_changed publication failed"
        )
    return response


async def _resolve_manufacturer(
    db: AsyncSession, data: BambuSpoolImport
) -> tuple[Manufacturer, bool]:
    result = await db.execute(
        select(Manufacturer).where(
            func.lower(Manufacturer.name) == data.manufacturer.casefold()
        )
    )
    manufacturer = result.scalar_one_or_none()
    if manufacturer is not None:
        return manufacturer, False
    manufacturer = Manufacturer(
        name=data.manufacturer,
        url="https://bambulab.com" if data.manufacturer == "Bambu Lab" else None,
    )
    db.add(manufacturer)
    await db.flush()
    return manufacturer, True


async def _resolve_color(
    db: AsyncSession, name: str, rgba: str
) -> tuple[Color, bool]:
    native = _native_hex(rgba)
    # Reuse an existing explicit opaque color before creating another RGB row.
    result = await db.execute(
        select(Color)
        .where(
            func.lower(Color.name) == name.casefold(),
            func.upper(Color.hex_code).in_((native, rgba)),
        )
        .order_by((func.upper(Color.hex_code) == native).desc(), Color.id)
    )
    color = result.scalars().first()
    if color is not None:
        return color, False
    color = Color(name=name, hex_code=native)
    db.add(color)
    await db.flush()
    return color, True


async def _create_bambu_filament(
    db: AsyncSession, manufacturer: Manufacturer, colors: list[Color], data: BambuSpoolImport
) -> Filament:
    filament = Filament(
        manufacturer_id=manufacturer.id,
        designation=_filament_designation(data),
        material_type=data.filament_type.upper(),
        material_subgroup=_material_subgroup(data),
        diameter_mm=data.diameter_mm,
        manufacturer_color_name=_color_label(data),
        raw_material_weight_g=data.weight_g,
        shop_url=None,
        color_mode="multi" if len(colors) > 1 else "single",
        multi_color_style="striped" if len(colors) > 1 else None,
        custom_fields=_filament_custom_fields(data),
        **_native_temperatures(data),
    )
    db.add(filament)
    await db.flush()
    for position, color in enumerate(colors, start=1):
        db.add(
            FilamentColor(
                filament_id=filament.id,
                color_id=color.id,
                position=position,
            )
        )
    await db.flush()
    await db.refresh(filament, attribute_names=["filament_colors"])
    return filament


def _new_spool_measurements(
    filament: Filament, data: BambuSpoolImport | OpenPrintTagSpoolImport
) -> dict:
    """Tag weights are net. FilaMan stores initial gross and remaining net."""
    full = remaining = data.weight_g
    tare = None
    if isinstance(data, OpenPrintTagSpoolImport):
        full = full or data.nominal_weight_g
        remaining = data.remaining_weight_g if data.remaining_weight_g is not None else full
        tare = data.empty_spool_weight_g
    if tare is None:
        tare = filament.default_spool_weight_g
    if tare is None:
        tare = 250  # Same fallback as native FilaMan and manual creation.
    return {
        "initial_total_weight_g": full + tare if full is not None else None,
        "remaining_weight_g": remaining,
        "empty_spool_weight_g": tare,
        "spool_width_mm": filament.spool_width_mm,
        "spool_outer_diameter_mm": filament.spool_outer_diameter_mm,
        "spool_material": filament.spool_material,
    }


def _create_spool_record(
    db: AsyncSession,
    filament: Filament,
    status: SpoolStatus,
    external_id: str,
    data: BambuSpoolImport,
) -> Spool:
    spool = Spool(
        filament_id=filament.id,
        status_id=status.id,
        location_id=data.location_id,
        external_id=external_id,
        stocked_in_at=datetime.now(timezone.utc),
        **_new_spool_measurements(filament, data),
        custom_fields=_spool_custom_fields(data),
    )
    db.add(spool)
    return spool


async def _import_once(
    db: AsyncSession,
    data: BambuSpoolImport,
    external_id: str,
    device: Device,
) -> tuple[ImportResponse, bool]:
    existing = await _load_spool(db, external_id)
    if existing is not None:
        response, changed = await _resolve_existing(db, existing, data, device)
        logger.info(
            "FilaScan inventory resolution external_id=%s manufacturer=resolved colors=resolved filament=resolved spool=%s",
            external_id,
            response.status,
        )
        return response, changed

    await _validate_storage_location(db, data.location_id)
    filament = await _chosen_filament(db, data)
    await _ensure_extra_fields(db)
    status = await _resolve_status(db)
    manufacturer_created = False
    if filament is not None:
        colors = [
            item.color
            for item in sorted(
                filament.filament_colors, key=lambda item: item.position
            )
            if item.color is not None
        ]
        color_created = False
        filament_created = False
    else:
        manufacturer, manufacturer_created = await _resolve_manufacturer(db, data)
        primary, primary_created = await _resolve_color(
            db, data.color_name, data.primary_rgba
        )
        colors = [primary]
        color_created = primary_created
        if data.secondary_rgba:
            secondary, secondary_created = await _resolve_color(
                db, f"{data.color_name} (secondary)", data.secondary_rgba
            )
            colors.append(secondary)
            color_created = color_created or secondary_created

        filament = await _create_bambu_filament(db, manufacturer, colors, data)
        filament_created = True
    spool = _create_spool_record(db, filament, status, external_id, data)
    if data.decision and data.decision.filament_id:
        spool.custom_fields["filascan_selected_id"] = filament.id
    await db.flush()
    await db.refresh(spool)
    logger.info(
        "FilaScan inventory resolution external_id=%s manufacturer=%s colors=%s filament=%s spool=created",
        external_id,
        "created" if manufacturer_created else "resolved",
        "created" if color_created else "resolved",
        "created" if filament_created else "resolved",
    )
    return (
        ImportResponse(
            status="created",
            spool_id=spool.id,
            filament_id=filament.id,
            manufacturer_id=filament.manufacturer_id,
            color_ids=[color.id for color in colors],
            external_id=external_id,
            tray_uuid=data.external_id,
        ),
        True,
    )


async def import_bambu_spool(
    db: AsyncSession, data: BambuSpoolImport, device: Device
) -> ImportResult:
    external_id = canonical_external_id(data.external_id)
    for attempt in range(2):
        try:
            response, changed = await _import_once(db, data, external_id, device)
            await db.commit()
            if changed:
                await _publish_changes()
            return ImportResult(
                response=response,
                http_status=201 if response.status == "created" else 200,
            )
        except ImportConflict:
            await db.rollback()
            raise
        except IntegrityError:
            await db.rollback()
            existing = await _load_spool(db, external_id)
            if existing is not None:
                response, changed = await _resolve_existing(
                    db, existing, data, device
                )
                await db.commit()
                if changed:
                    await _publish_changes()
                return ImportResult(response=response, http_status=200)
            if attempt == 0:
                continue
            raise
        except Exception:
            await db.rollback()
            raise
    raise RuntimeError("FilaScan import retry exhausted")


def _openprinttag_response(
    spool: Spool, data: OpenPrintTagSpoolImport, status: str
) -> ImportResponse:
    return ImportResponse(
        status=status,
        spool_id=spool.id,
        filament_id=spool.filament_id,
        manufacturer_id=spool.filament.manufacturer_id,
        color_ids=_ordered_color_ids(spool.filament),
        external_id=spool.external_id
        or canonical_openprinttag_external_id(data.external_id),
        tray_uuid=data.external_id,
    )


def _assert_openprinttag_compatible(
    spool: Spool, data: OpenPrintTagSpoolImport
) -> None:
    filament = spool.filament
    if filament.manufacturer.name.casefold() != data.manufacturer.casefold():
        raise ImportConflict(
            "Existing spool belongs to an incompatible manufacturer"
        )
    if filament.material_type.casefold() != data.material_type.casefold():
        raise ImportConflict("Existing spool belongs to an incompatible material type")
    manual = (spool.custom_fields or {}).get("filascan_selected_id") == filament.id
    existing = _ordered_hex(filament)
    if not manual and existing and not _compatible_colors(existing, data.ordered_rgba()):
        raise ImportConflict("Existing spool has incompatible ordered colors")
    fields = spool.custom_fields or {}
    if fields.get("openprinttag_primary_rgba"):
        original = [fields["openprinttag_primary_rgba"]]
        if fields.get("openprinttag_secondary_rgba"):
            original.append(fields["openprinttag_secondary_rgba"])
        original.extend(fields.get("openprinttag_additional_rgba") or [])
        if original != data.ordered_rgba():
            raise ImportConflict("Existing spool has incompatible OpenPrintTag colors")


async def _resolve_openprinttag_existing(
    db: AsyncSession,
    spool: Spool,
    data: OpenPrintTagSpoolImport,
    device: Device,
) -> tuple[ImportResponse, bool]:
    _assert_openprinttag_compatible(spool, data)
    changed = False
    archived_status = await _get_status_by_key(db, "archived")
    if archived_status is not None and spool.status_id == archived_status.id:
        active_status = await _resolve_status(db)
        await SpoolService(db).change_status(
            spool=spool,
            status_key=active_status.key,
            event_at=datetime.now(timezone.utc),
            principal=_device_principal(device),
            source="filascan",
            note=f"Restored by Spool Scanner device {device.name}",
        )
        changed = True
    return _openprinttag_response(
        spool, data, "updated" if changed else "existing"
    ), changed


async def _create_openprinttag_filament(
    db: AsyncSession,
    manufacturer: Manufacturer,
    colors: list[Color],
    data: OpenPrintTagSpoolImport,
) -> Filament:

    filament = Filament(
        manufacturer_id=manufacturer.id,
        designation=data.material_name,
        material_type=data.material_type.upper(),
        diameter_mm=data.diameter_mm,
        manufacturer_color_name=data.color_name,
        raw_material_weight_g=data.nominal_weight_g or data.weight_g,
        **_native_temperatures(data),
        shop_url=data.product_url,
        color_mode="multi" if len(colors) > 1 else "single",
        multi_color_style="striped" if len(colors) > 1 else None,
        custom_fields=None,
    )
    db.add(filament)
    await db.flush()
    for position, color in enumerate(colors, start=1):
        db.add(
            FilamentColor(
                filament_id=filament.id,
                color_id=color.id,
                position=position,
            )
        )
    await db.flush()
    await db.refresh(filament, attribute_names=["filament_colors"])
    return filament


async def _import_openprinttag_once(
    db: AsyncSession,
    data: OpenPrintTagSpoolImport,
    external_id: str,
    device: Device,
) -> tuple[ImportResponse, bool]:
    existing = await _load_spool(db, external_id)
    if existing is not None:
        return await _resolve_openprinttag_existing(db, existing, data, device)

    await _validate_storage_location(db, data.location_id)
    filament = await _chosen_filament(db, data)
    await _ensure_extra_fields(db)
    status = await _resolve_status(db)
    if filament is None:
        manufacturer, _ = await _resolve_manufacturer(db, data)
        if data.diameter_mm is None:
            raise MissingDiameter("Select or create a matching filament with a known diameter before import")
        colors = []
        for position, rgba in enumerate(data.ordered_rgba(), start=1):
            suffix = {1: "", 2: " (secondary)"}.get(position, f" ({position})")
            color, _ = await _resolve_color(db, data.color_name + suffix, rgba)
            colors.append(color)
        filament = await _create_openprinttag_filament(
            db, manufacturer, colors, data
        )
    metadata = {
        "openprinttag_primary_rgba": data.primary_rgba,
        "openprinttag_secondary_rgba": data.secondary_rgba,
        "openprinttag_additional_rgba": data.additional_rgba or None,
        "openprinttag_filament_length_m": data.filament_length_m,
        "openprinttag_minimum_nozzle_mm": data.minimum_nozzle_mm,
    }
    spool = Spool(
        filament_id=filament.id,
        status_id=status.id,
        location_id=data.location_id,
        external_id=external_id,
        stocked_in_at=datetime.now(timezone.utc),
        **_new_spool_measurements(filament, data),
        custom_fields={key: value for key, value in metadata.items() if value is not None},
    )
    if data.decision and data.decision.filament_id:
        spool.custom_fields["filascan_selected_id"] = filament.id
    db.add(spool)
    await db.flush()
    await db.refresh(spool)
    return _openprinttag_response(spool, data, "created"), True


async def import_openprinttag_spool(
    db: AsyncSession, data: OpenPrintTagSpoolImport, device: Device
) -> ImportResult:
    external_id = canonical_openprinttag_external_id(data.external_id)
    for attempt in range(2):
        try:
            response, changed = await _import_openprinttag_once(
                db, data, external_id, device
            )
            await db.commit()
            if changed:
                await _publish_changes()
            return ImportResult(
                response=response,
                http_status=201 if response.status == "created" else 200,
            )
        except ImportConflict:
            await db.rollback()
            raise
        except IntegrityError:
            await db.rollback()
            existing = await _load_spool(db, external_id)
            if existing is not None:
                response, changed = await _resolve_openprinttag_existing(
                    db, existing, data, device
                )
                await db.commit()
                if changed:
                    await _publish_changes()
                return ImportResult(response=response, http_status=200)
            if attempt == 0:
                continue
            raise
        except Exception:
            await db.rollback()
            raise
    raise RuntimeError("FilaScan OpenPrintTag import retry exhausted")


async def _publish_changes() -> None:
    try:
        await event_bus.publish({"event": "filaments_changed"})
        await event_bus.publish({"event": "spools_changed"})
    except Exception:
        # Inventory is already committed. A best-effort UI refresh must never
        # turn a successful idempotent import into a misleading HTTP 500.
        logger.warning("FilaScan import committed but change event publication failed")


def _canonical_rfid_uid(value: str | None) -> str | None:
    """Normalize common FilaMan UID spellings for safe ownership comparisons."""
    if not value:
        return None
    normalized = re.sub(r"[:\-\s]", "", value).upper()
    if len(normalized) not in {8, 14, 20} or not re.fullmatch(
        r"[0-9A-F]+", normalized
    ):
        return None
    return normalized


def _rfid_slots(spool: Spool) -> list[tuple[str, str | None]]:
    """Read the native RFID fields supported by this FilaMan backend model."""
    slots = [("rfid_uid", getattr(spool, "rfid_uid", None))]
    if hasattr(Spool, "rfid_uid_2"):
        slots.append(("rfid_uid_2", getattr(spool, "rfid_uid_2", None)))
    return slots


async def _rfid_owners(
    db: AsyncSession, chip_uid: str
) -> tuple[list[tuple[Spool, str]], list[Location]]:
    """Find every current spool-slot and location owner of a canonical UID."""
    conditions = [Spool.rfid_uid.is_not(None)]
    if hasattr(Spool, "rfid_uid_2"):
        conditions.append(Spool.rfid_uid_2.is_not(None))
    spool_result = await db.execute(select(Spool).where(or_(*conditions)))
    spool_owners: list[tuple[Spool, str]] = []
    for candidate in spool_result.scalars().all():
        for slot, stored_uid in _rfid_slots(candidate):
            if _canonical_rfid_uid(stored_uid) == chip_uid:
                spool_owners.append((candidate, slot))

    location_result = await db.execute(
        select(Location).where(Location.identifier.is_not(None))
    )
    location_owners = [
        location
        for location in location_result.scalars().all()
        if _canonical_rfid_uid(location.identifier) == chip_uid
    ]
    return spool_owners, location_owners


async def _lock_rfid_binding(db: AsyncSession) -> None:
    """Serialize binds so concurrent requests cannot duplicate one UID."""
    if db.get_bind().dialect.name == "sqlite":
        # SQLite ignores FOR UPDATE. A no-op UPDATE obtains its writer lock as
        # the first statement, avoiding a stale read snapshot under WAL mode.
        await db.execute(
            update(Device)
            .where(Device.id == select(func.min(Device.id)).scalar_subquery())
            .values(id=Device.id)
            .execution_options(synchronize_session=False)
        )
        return
    result = await db.execute(
        select(Device.id).order_by(Device.id).limit(1).with_for_update()
    )
    if result.scalar_one_or_none() is None:
        raise ImportUnavailable("No device row is available for RFID binding")


async def _ensure_spool_can_receive_rfid(db: AsyncSession, spool: Spool) -> None:
    """Keep archived inventory from receiving a new physical identifier."""
    if getattr(spool, "archived_at", None) is not None:
        raise RfidTagConflict("Archived spools cannot receive RFID tags")
    status = await db.get(SpoolStatus, spool.status_id)
    if status is not None and status.key == "archived":
        raise RfidTagConflict("Archived spools cannot receive RFID tags")


async def check_rfid_tag_binding(
    db: AsyncSession, *, spool_id: int, chip_uid: str, previous_spool_id: int | None = None
) -> RfidTagBindingResponse:
    """Check whether a tag may be written without reserving or changing it."""
    spool = await db.get(Spool, spool_id)
    if spool is None:
        raise SpoolNotFound(f"Spool #{spool_id} not found")
    await _ensure_spool_can_receive_rfid(db, spool)
    spool_owners, location_owners = await _rfid_owners(db, chip_uid)
    matching = [
        (owner, slot) for owner, slot in spool_owners if owner.id == spool_id
    ]
    other_owners = [
        (owner, slot) for owner, slot in spool_owners if owner.id != spool_id
    ]
    if previous_spool_id is not None:
        if len(chip_uid) != 14 or previous_spool_id == spool_id or len(spool_owners) != 1:
            raise RfidTagConflict("Invalid or ambiguous sticker owner")
        if not matching and other_owners[0][0].id != previous_spool_id:
            raise RfidTagConflict("Sticker ownership changed")
        other_owners = []
    if other_owners or location_owners:
        raise RfidTagConflict(
            "This RFID chip is already assigned to another spool or location"
        )
    if len(matching) > 1:
        raise RfidTagConflict("This RFID chip appears in more than one slot on the spool")
    if matching:
        return RfidTagBindingResponse(
            status="already_bound",
            spool_id=spool_id,
            chip_uid=chip_uid,
            slot=matching[0][1],
        )

    slots = _rfid_slots(spool)
    for slot, stored_uid in slots:
        if not stored_uid:
            return RfidTagBindingResponse(
                status="ready", spool_id=spool_id, chip_uid=chip_uid, slot=slot
            )
    raise RfidTagConflict("Both RFID slots are already occupied")


async def bind_rfid_tag(
    db: AsyncSession, *, spool_id: int, chip_uid: str, previous_spool_id: int | None = None
) -> RfidTagBindingResponse:
    """Only transfer the explicitly named owner, and only into a free target slot."""
    try:
        await _lock_rfid_binding(db)
        result = await db.execute(
            select(Spool).where(Spool.id == spool_id).with_for_update()
        )
        spool = result.scalar_one_or_none()
        if spool is None:
            raise SpoolNotFound(f"Spool #{spool_id} not found")
        checked = await check_rfid_tag_binding(
            db, spool_id=spool_id, chip_uid=chip_uid, previous_spool_id=previous_spool_id
        )
        if checked.status == "already_bound":
            await db.rollback()
            return checked
        free_slot = checked.slot
        if previous_spool_id is not None:
            source = await db.get(Spool, previous_spool_id, with_for_update=True, populate_existing=True)
            if source is None:
                raise RfidTagConflict("Sticker owner no longer exists")
            slots = [slot for slot, uid in _rfid_slots(source) if _canonical_rfid_uid(uid) == chip_uid]
            if len(slots) != 1:
                raise RfidTagConflict("Sticker ownership changed")
            setattr(source, slots[0], None)
            await db.flush()
        setattr(spool, free_slot, chip_uid)
        await db.flush()
        await db.commit()
        await _publish_changes()
        return RfidTagBindingResponse(
            status="bound", spool_id=spool_id, chip_uid=chip_uid, slot=free_slot
        )
    except IntegrityError as exc:
        await db.rollback()
        spool_owners, location_owners = await _rfid_owners(db, chip_uid)
        if not location_owners and any(
            owner.id == spool_id for owner, _slot in spool_owners
        ):
            existing_slot = next(
                slot for owner, slot in spool_owners if owner.id == spool_id
            )
            return RfidTagBindingResponse(
                status="already_bound",
                spool_id=spool_id,
                chip_uid=chip_uid,
                slot=existing_slot,
            )
        raise RfidTagConflict("This RFID chip was claimed by another spool") from exc
    except Exception:
        await db.rollback()
        raise


async def release_location_sticker(
    db: AsyncSession, *, location_id: int, chip_uid: str, verified_empty: bool
) -> None:
    if verified_empty:
        await _lock_rfid_binding(db)
    location = await db.get(Location, location_id, with_for_update=verified_empty, populate_existing=True)
    if location is None:
        raise RfidTagConflict("Unknown location")
    _assert_storage_location(location)
    owners, locations = await _rfid_owners(db, chip_uid)
    if owners or len(chip_uid) != 14:
        raise RfidTagConflict("Not a location sticker")
    if verified_empty and not locations and location.identifier is None:
        return  # Lost response after commit.
    if len(locations) != 1 or locations[0].id != location_id:
        raise RfidTagConflict("Location assignment changed")
    if verified_empty:
        location.identifier = None
        await db.commit()
        try:
            await event_bus.publish({"event": "locations_changed"})
        except Exception:
            logger.warning("Location sticker released but change event failed")


async def release_sticker(
    db: AsyncSession, *, spool_id: int, chip_uid: str, verified_empty: bool
) -> None:
    """An archived spool may give up a sticker, but never a different identifier."""
    if verified_empty:
        await _lock_rfid_binding(db)
    spool = await db.get(Spool, spool_id, with_for_update=verified_empty, populate_existing=True)
    if spool is None:
        raise SpoolNotFound(f"Spool #{spool_id} not found")
    owners, locations = await _rfid_owners(db, chip_uid)
    if locations or len(chip_uid) != 14:
        raise RfidTagConflict("Not a spool sticker")
    if not owners and verified_empty:
        return  # A previous release succeeded and its response was lost.
    if len(owners) != 1 or owners[0][0].id != spool_id:
        raise RfidTagConflict("Sticker ownership changed")
    if verified_empty:
        setattr(spool, owners[0][1], None)
        await db.commit()
        await _publish_changes()


async def resolve_rfid_tag(
    db: AsyncSession, *, chip_uid: str, spool_id: int | None = None
) -> RfidTagResolveResponse:
    """Resolve a canonical chip UID against FilaMan's two native spool slots."""
    spool_owners, location_owners = await _rfid_owners(db, chip_uid)
    if location_owners:
        raise RfidTagConflict("This RFID chip belongs to a storage location")
    if not spool_owners:
        return RfidTagResolveResponse(status="not_found", chip_uid=chip_uid)
    if len({owner.id for owner, _slot in spool_owners}) != 1:
        raise RfidTagConflict("This RFID chip is assigned to multiple spools")
    owner, slot = spool_owners[0]
    if spool_id is not None and owner.id != spool_id:
        raise RfidTagConflict("This RFID chip is not bound to the requested spool")
    return RfidTagResolveResponse(
        status="found", spool_id=owner.id, chip_uid=chip_uid, slot=slot
    )
