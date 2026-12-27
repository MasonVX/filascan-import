"""Device-authenticated API routes for FilaScan imports."""

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Query, Request, Response, status

from sqlalchemy import select

from app.api.deps import DBSession
from app.models import Filament, Manufacturer

from . import __version__
from .admin import admin_router
from .auto_assign import arm_scan
from .auth import AuthorizedFilaScanDevice
from .schemas import (
    ArchiveSpoolRequest,
    ArchiveSpoolResponse,
    BambuSpoolImport,
    CreateSpoolRequest,
    CreateSpoolResponse,
    ImportResponse,
    MoveLocationRequest,
    MoveLocationResponse,
    OpenPrintTagSpoolImport,
    StickerReleaseRequest,
    LocationReleaseRequest,
    RfidTagCheckRequest,
    RfidTagBindingResponse,
    RfidTagResolveRequest,
    RfidTagResolveResponse,
    StatusResponse,
    WebWriteResponse,
)
from .service import (
    ArchiveUnavailable,
    ImportConflict,
    MissingDiameter,
    ImportUnavailable,
    InvalidStorageLocation,
    RfidTagConflict,
    SpoolNotFound,
    StorageLocationNotFound,
    archive_spool,
    bind_rfid_tag,
    check_rfid_tag_binding,
    create_manual_spool,
    preview_import,
    import_bambu_spool,
    import_openprinttag_spool,
    move_spool_location,
    resolve_rfid_tag,
    release_sticker,
    release_location_sticker,
)


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/devices/spool-scanner", tags=["Spool Scanner"])


def _validate_spool_type(spool_type: str | None) -> None:
    if spool_type not in {"bambu", "openprinttag"}:
        display = spool_type if spool_type else "<missing>"
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "unsupported_spool_type",
                "message": f"Unsupported spool type: {display}",
            },
        )


@router.get("/status", response_model=StatusResponse)
async def filascan_status(
    device: AuthorizedFilaScanDevice,
):
    return StatusResponse(version=__version__, device_id=device.id,
                          auto_assign=bool(getattr(device, "auto_assign_enabled", False)))


@router.post("/spools/{spool_id}/auto-assign")
async def auto_assign(spool_id: int, request: Request, db: DBSession,
                      device: AuthorizedFilaScanDevice):
    if not getattr(device, "auto_assign_enabled", False):
        return {"armed": False}
    from app.api.v1.devices import _is_primary_worker

    if not _is_primary_worker():
        from app.api.v1.printers import _proxy_to_primary

        return await _proxy_to_primary(
            request, method="POST",
            path=f"/api/v1/devices/spool-scanner/spools/{spool_id}/auto-assign",
            json_body={},
        )
    return {"armed": await arm_scan(db, spool_id, device.auto_assign_timeout or 60)}


@router.get("/catalog")
async def catalog(db: DBSession, device: AuthorizedFilaScanDevice):
    rows = await db.execute(
        select(Manufacturer.id, Manufacturer.name, Filament.material_type)
        .join(Filament, Filament.manufacturer_id == Manufacturer.id)
        .distinct().order_by(Manufacturer.name, Filament.material_type)
    )
    makers = {}
    for key, name, material in rows:
        if material:
            makers.setdefault(key, {"value": str(key), "label": name, "materials": []})["materials"].append(material)
    return {"manufacturers": list(makers.values())}


@router.post("/spools", response_model=CreateSpoolResponse)
async def create_spool(payload: CreateSpoolRequest, response: Response, db: DBSession,
                       device: AuthorizedFilaScanDevice):
    device_id = device.id
    try:
        result = await create_manual_spool(db, payload)
    except ImportConflict as exc:
        raise HTTPException(409, detail={"code": "create_conflict", "message": str(exc)}) from exc
    except InvalidStorageLocation as exc:
        raise HTTPException(422, detail={"code": "invalid_storage_location", "message": str(exc)}) from exc
    except ImportUnavailable as exc:
        raise HTTPException(500, detail={"code": "create_unavailable", "message": str(exc)}) from exc
    except Exception as exc:
        await db.rollback()
        logger.exception("FilaScan spool creation failed device_id=%s", device_id)
        raise HTTPException(500, detail={"code": "create_failed", "message": "Spool creation failed"}) from exc
    response.status_code = 201 if result.status == "created" else 200
    return result


@router.get("/web-write/{spool_id}", response_model=WebWriteResponse, response_model_exclude_none=True)
async def web_write_pending(spool_id: int, device: AuthorizedFilaScanDevice):
    result = (device.custom_fields or {}).get("last_write_result")
    pending = False
    if isinstance(result, dict) and result.get("status") == "pending" and result.get("spool_id") == spool_id and result.get("replace_slot") is None:
        try:
            timestamp = datetime.fromisoformat(result["timestamp"])
            age = (datetime.now(timezone.utc) - timestamp).total_seconds()
            pending = 0 <= age <= 90
        except (KeyError, TypeError, ValueError):
            pass
    return WebWriteResponse(pending=pending, issued_at=result["timestamp"] if pending else None)


def _rfid_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, SpoolNotFound):
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "spool_not_found", "message": str(exc)},
        )
    if isinstance(exc, RfidTagConflict):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "rfid_tag_conflict", "message": str(exc)},
        )
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail={
            "code": "rfid_tag_operation_failed",
            "message": "RFID tag operation failed",
        },
    )


@router.post("/rfid-tags/check", response_model=RfidTagBindingResponse)
async def check_rfid_tag(
    payload: RfidTagCheckRequest,
    db: DBSession,
    device: AuthorizedFilaScanDevice,
):
    """Check spool and slot availability before a device writes a tag."""
    device_id = device.id
    try:
        result = await check_rfid_tag_binding(
            db, spool_id=payload.spool_id, chip_uid=payload.chip_uid,
            previous_spool_id=payload.previous_spool_id,
        )
    except (SpoolNotFound, RfidTagConflict) as exc:
        raise _rfid_http_error(exc) from exc
    except Exception as exc:
        await db.rollback()
        logger.error(
            "FilaScan RFID tag preflight failed device_id=%s spool_id=%s error_type=%s",
            device_id,
            payload.spool_id,
            type(exc).__name__,
        )
        raise _rfid_http_error(exc) from exc
    logger.info(
        "FilaScan RFID tag preflight device_id=%s spool_id=%s status=%s slot=%s",
        device_id,
        result.spool_id,
        result.status,
        result.slot,
    )
    return result


@router.post("/rfid-tags/bind", response_model=RfidTagBindingResponse)
async def bind_written_rfid_tag(
    payload: RfidTagCheckRequest,
    db: DBSession,
    device: AuthorizedFilaScanDevice,
):
    """Bind only after the device confirms the tag write and read-back."""
    device_id = device.id
    try:
        result = await bind_rfid_tag(
            db, spool_id=payload.spool_id, chip_uid=payload.chip_uid,
            previous_spool_id=payload.previous_spool_id,
        )
    except (SpoolNotFound, RfidTagConflict) as exc:
        raise _rfid_http_error(exc) from exc
    except Exception as exc:
        logger.error(
            "FilaScan RFID tag bind failed device_id=%s spool_id=%s error_type=%s",
            device_id,
            payload.spool_id,
            type(exc).__name__,
        )
        raise _rfid_http_error(exc) from exc
    logger.info(
        "FilaScan RFID tag bind completed device_id=%s spool_id=%s status=%s slot=%s",
        device_id,
        result.spool_id,
        result.status,
        result.slot,
    )
    return result


@router.post("/rfid-tags/release-location")
async def release_verified_location(
    payload: LocationReleaseRequest,
    db: DBSession,
    device: AuthorizedFilaScanDevice,
):
    try:
        await release_location_sticker(db, **payload.model_dump())
    except (InvalidStorageLocation, RfidTagConflict) as exc:
        raise _rfid_http_error(RfidTagConflict(str(exc))) from exc
    except Exception as exc:
        await db.rollback()
        raise _rfid_http_error(exc) from exc
    return {"status": "released" if payload.verified_empty else "ready",
            "location_id": payload.location_id, "chip_uid": payload.chip_uid}


@router.post("/rfid-tags/release")
async def release_verified_sticker(
    payload: StickerReleaseRequest,
    db: DBSession,
    device: AuthorizedFilaScanDevice,
):
    """Check ownership, then release only after the scanner verifies an empty sticker."""
    try:
        await release_sticker(db, spool_id=payload.spool_id, chip_uid=payload.chip_uid,
                              verified_empty=payload.verified_empty)
    except (SpoolNotFound, RfidTagConflict) as exc:
        raise _rfid_http_error(exc) from exc
    except Exception as exc:
        await db.rollback()
        raise _rfid_http_error(exc) from exc
    return {"status": "released" if payload.verified_empty else "ready",
            "spool_id": payload.spool_id, "chip_uid": payload.chip_uid}


@router.post("/rfid-tags/resolve", response_model=RfidTagResolveResponse)
async def resolve_bound_rfid_tag(
    payload: RfidTagResolveRequest,
    db: DBSession,
    device: AuthorizedFilaScanDevice,
):
    """Resolve a tag UID through the native FilaMan spool RFID slots."""
    device_id = device.id
    try:
        result = await resolve_rfid_tag(
            db, chip_uid=payload.chip_uid, spool_id=payload.spool_id
        )
    except RfidTagConflict as exc:
        raise _rfid_http_error(exc) from exc
    except Exception as exc:
        await db.rollback()
        logger.error(
            "FilaScan RFID tag resolve failed device_id=%s error_type=%s",
            device_id,
            type(exc).__name__,
        )
        raise _rfid_http_error(exc) from exc
    logger.info(
        "FilaScan RFID tag resolve device_id=%s status=%s spool_id=%s",
        device_id,
        result.status,
        result.spool_id,
    )
    return result


@router.post("/spools/{spool_id}/location", response_model=MoveLocationResponse)
async def move_existing_spool(
    spool_id: int,
    payload: MoveLocationRequest,
    db: DBSession,
    device: AuthorizedFilaScanDevice,
):
    logger.info(
        "FilaScan location move requested device_id=%s spool_id=%s location_id=%s",
        device.id,
        spool_id,
        payload.location_id,
    )
    try:
        result = await move_spool_location(
            db,
            spool_id=spool_id,
            location_id=payload.location_id,
            device=device,
        )
    except SpoolNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "spool_not_found", "message": str(exc)},
        ) from exc
    except StorageLocationNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "storage_location_not_found", "message": str(exc)},
        ) from exc
    except InvalidStorageLocation as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "invalid_storage_location", "message": str(exc)},
        ) from exc
    except Exception as exc:
        await db.rollback()
        logger.exception(
            "FilaScan location move failed device_id=%s spool_id=%s location_id=%s",
            device.id,
            spool_id,
            payload.location_id,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "code": "location_move_failed",
                "message": "Spool location update failed",
            },
        ) from exc

    logger.info(
        "FilaScan location move completed device_id=%s spool_id=%s location_id=%s",
        device.id,
        result.spool_id,
        result.location_id,
    )
    return result


@router.post("/spools/{spool_id}/archive", response_model=ArchiveSpoolResponse)
async def archive_existing_spool(
    spool_id: int,
    payload: ArchiveSpoolRequest,
    db: DBSession,
    device: AuthorizedFilaScanDevice,
):
    logger.info(
        "FilaScan spool archive requested device_id=%s spool_id=%s",
        device.id,
        spool_id,
    )
    try:
        result = await archive_spool(db, spool_id=spool_id, device=device)
    except SpoolNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "spool_not_found", "message": str(exc)},
        ) from exc
    except ArchiveUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"code": "archive_unavailable", "message": str(exc)},
        ) from exc
    except Exception as exc:
        await db.rollback()
        logger.exception(
            "FilaScan spool archive failed device_id=%s spool_id=%s",
            device.id,
            spool_id,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "code": "spool_archive_failed",
                "message": "Spool archive failed",
            },
        ) from exc

    logger.info(
        "FilaScan spool archive completed device_id=%s spool_id=%s",
        device.id,
        result.spool_id,
    )
    return result


@router.post("/match-spool")
async def match_spool(
    payload: BambuSpoolImport | OpenPrintTagSpoolImport,
    db: DBSession,
    device: AuthorizedFilaScanDevice,
):
    try:
        return await preview_import(db, payload)
    except (InvalidStorageLocation, ImportConflict) as exc:
        raise HTTPException(409, detail=str(exc)) from exc


@router.post("/import-reviewed", response_model=ImportResponse)
@router.post("/import-spool", response_model=ImportResponse)
async def import_spool(
    payload: BambuSpoolImport | OpenPrintTagSpoolImport,
    response: Response,
    db: DBSession,
    device: AuthorizedFilaScanDevice,
    spool_type: str | None = Query(default=None, alias="type"),
):
    _validate_spool_type(spool_type)
    if spool_type == "bambu" and not isinstance(payload, BambuSpoolImport):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "invalid_payload", "message": "Expected a Bambu spool payload"},
        )
    if spool_type == "openprinttag" and not isinstance(payload, OpenPrintTagSpoolImport):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "invalid_payload", "message": "Expected an OpenPrintTag spool payload"},
        )
    device_id = device.id
    logger.info(
        "FilaScan import requested device_id=%s type=%s source_id=%s",
        device_id,
        spool_type,
        payload.external_id,
    )
    try:
        if isinstance(payload, BambuSpoolImport):
            result = await import_bambu_spool(db, payload, device)
        else:
            result = await import_openprinttag_spool(db, payload, device)
    except MissingDiameter as exc:
        await db.rollback()
        raise HTTPException(
            status_code=422,
            detail={"code": "missing_filament_diameter", "message": str(exc)},
        ) from exc
    except ImportConflict as exc:
        logger.warning(
            "FilaScan import conflict device_id=%s source_id=%s",
            device_id,
            payload.external_id,
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "spool_identity_conflict", "message": str(exc)},
        ) from exc
    except InvalidStorageLocation as exc:
        logger.warning(
            "FilaScan import rejected invalid location device_id=%s source_id=%s location_id=%s",
            device_id,
            payload.external_id,
            payload.location_id,
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "invalid_storage_location", "message": str(exc)},
        ) from exc
    except ImportUnavailable as exc:
        logger.error(
            "FilaScan import unavailable device_id=%s source_id=%s",
            device_id,
            payload.external_id,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"code": "import_unavailable", "message": str(exc)},
        ) from exc
    except Exception as exc:
        await db.rollback()
        logger.exception(
            "FilaScan import failed device_id=%s type=%s source_id=%s",
            device_id,
            spool_type,
            payload.external_id,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"code": "import_failed", "message": "Transactional spool import failed"},
        ) from exc

    response.status_code = result.http_status
    logger.info(
        "FilaScan import completed device_id=%s external_id=%s status=%s spool_id=%s",
        device_id,
        result.response.external_id,
        result.response.status,
        result.response.spool_id,
    )
    return result.response
