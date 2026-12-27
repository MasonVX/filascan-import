import asyncio
import hashlib
import json
import logging
import subprocess
import sys
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from sqlalchemy import event, func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import deps as deps_module
from app.api.v1.filaments import router as router_manufacturers, router_filaments
from app.api.v1.devices import router as native_devices_router
from app.api.v1.spools import router_spools, router_locations
from app.core import middleware as middleware_module
from app.core.middleware import AuthMiddleware, invalidate_auth_caches
from app.core.security import hash_token
from app.models import (
    Base,
    Color,
    Device,
    Filament,
    FilamentColor,
    Location,
    Manufacturer,
    Spool,
    SpoolEvent,
    SpoolStatus,
    SystemExtraField,
)
from app.services.plugin_service import PluginInstallService

from spool_scanner_plugin import admin as admin_module
from spool_scanner_plugin import cleanup as cleanup_module
from spool_scanner_plugin import service as service_module
from spool_scanner_plugin import state as state_module
from spool_scanner_plugin.router import router


TRAY_UUID = "5332FC68F1A34865838C48D43615E74B"
OPENPRINTTAG_UUID = "8bc3b75d-4702-4c46-a9c1-2fc81ec03ebf"
DEVICE_SECRET = "scanner-secret"


def spool_payload(**overrides):
    payload = {
        "location_id": 1,
        "external_id": TRAY_UUID,
        "manufacturer": "Bambu Lab",
        "material_id": "GFA06",
        "variant_id": "A06-D1",
        "filament_type": "PLA",
        "detailed_filament_type": "PLA Silk+",
        "official_material_name": "Bambu PLA Silk+",
        "color_name": "Silver",
        "bambu_color_code": "13109",
        "primary_rgba": "#C8C8C8FF",
        "secondary_rgba": None,
        "product_image_url": "https://store.bblcdn.eu/example.png",
        "weight_g": 1000,
        "diameter_mm": 1.75,
        "drying_temperature_c": 55,
        "drying_time_h": 8,
        "bed_temperature_c": 55,
        "nozzle_temperature_min_c": 190,
        "nozzle_temperature_max_c": 240,
        "spool_width_mm": 66.25,
        "filament_length_m": 330,
        "production_date": "2025_03_15_09_34",
    }
    payload.update(overrides)
    return payload


def openprinttag_payload(**overrides):
    payload = {
        "location_id": 1,
        "external_id": OPENPRINTTAG_UUID,
        "manufacturer": "Prusament",
        "material_type": "PETG",
        "material_name": "PETG Prusa Galaxy Black",
        "color_name": "Prusa Galaxy Black",
        "primary_rgba": "#3D3E3DFF",
        "secondary_rgba": None,
        "product_url": "https://openprinttag.org/t/8bc3b75d-4702-4c46-a9c1-2fc81ec03ebf",
        "weight_g": 1000,
        "remaining_weight_g": 875,
        "diameter_mm": 1.75,
    }
    payload.update(overrides)
    return payload


class FilaScanPluginTests(unittest.IsolatedAsyncioTestCase):
    async def test_catalog_access_without_native_creation_permission(self):
        self.app.include_router(router_manufacturers, prefix="/api/v1")
        self.app.include_router(router_spools, prefix="/api/v1")
        self.app.include_router(router_locations, prefix="/api/v1")
        existing = (await self.import_request()).json()
        url = "/api/v1/devices/spool-scanner/catalog"
        denied = await self.client.get(url, headers=self.device_header(2, "scale-secret"))
        self.assertEqual(denied.status_code, 403)
        index = await self.client.get(url, headers=self.device_header())
        maker = index.json()["manufacturers"][0]
        filtered = await self.client.get("/api/v1/filaments", headers=self.device_header(),
            params={"manufacturer_id": maker["value"], "type": maker["materials"][0], "sort_by": "id"})
        self.assertEqual(filtered.json()["items"][0]["id"], existing["filament_id"])
        for path in ["manufacturers", "filaments", "locations"]:
            response = await self.client.get(
                f"/api/v1/{path}?page=1&page_size=1", headers=self.device_header()
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertGreater(response.json()["total"], 0)
            item = response.json()["items"][0]
            self.assertGreater(item["id"], 0)
            if path == "filaments":
                self.assertTrue(item["designation"])
                self.assertTrue(item["material_type"])
                self.assertTrue(item["manufacturer"]["name"])
                self.assertTrue(item["colors"][0]["color"]["hex_code"])
            else:
                self.assertTrue(item["name"])
        for path in ["filaments/types", f"spools/{existing['spool_id']}"]:
            response = await self.client.get(f"/api/v1/{path}", headers=self.device_header())
            self.assertEqual(response.status_code, 200, response.text)
        denied = await self.client.post("/api/v1/spools", headers=self.device_header(),
                                        json={"filament_id": existing["filament_id"]})
        self.assertEqual(denied.status_code, 403, denied.text)

    async def test_create_spool_and_retry(self):
        imported = await self.import_request()
        self.assertEqual(imported.status_code, 201)
        filament_id = imported.json()["filament_id"]
        payload = {
            "filament_id": filament_id, "location_id": 1,
            "filament_weight_g": 850,
            "request_id": "8bc3b75d-4702-4c46-a9c1-2fc81ec03ebf",
        }
        url = "/api/v1/devices/spool-scanner/spools"
        denied = await self.client.post(url, json=payload, headers=self.device_header(2, "scale-secret"))
        self.assertEqual(denied.status_code, 403)
        for invalid in [{"location_id": 999}, {"filament_weight_g": 0}]:
            rejected = await self.client.post(url, json={**payload, **invalid}, headers=self.device_header())
            self.assertEqual(rejected.status_code, 422, rejected.text)
        first = await self.client.post(url, json=payload, headers=self.device_header())
        self.assertEqual(first.status_code, 201, first.text)
        retry = await self.client.post(url, json=payload, headers=self.device_header())
        self.assertEqual(retry.status_code, 200, retry.text)
        self.assertEqual(first.json()["spool_id"], retry.json()["spool_id"])
        conflict = await self.client.post(url, json={**payload, "filament_weight_g": 900}, headers=self.device_header())
        self.assertEqual(conflict.status_code, 409)
        async with self.sessions() as db:
            spool = await db.get(Spool, first.json()["spool_id"])
            self.assertEqual(spool.remaining_weight_g, 850)
            self.assertEqual(spool.initial_total_weight_g, 850 + spool.empty_spool_weight_g)
            self.assertIsNone(spool.rfid_uid)

    async def test_create_spool_chip_uid_conflicts_and_retry_after_binding(self):
        imported = await self.import_request()
        owner_id = imported.json()["spool_id"]
        payload = {
            "filament_id": imported.json()["filament_id"], "location_id": 1,
            "filament_weight_g": 850,
            "request_id": "8bc3b75d-4702-4c46-a9c1-2fc81ec03ebf",
            "chip_uid": "04a1b2c3d4e5f6",
        }
        url = "/api/v1/devices/spool-scanner/spools"
        async def create(**changes):
            return await self.client.post(url, json={**payload, **changes}, headers=self.device_header())

        for invalid in ("00000000", "04:A1:B2:C3:D4:E5:F6", "123456789", "GGGGGGGG"):
            self.assertEqual((await create(chip_uid=invalid)).status_code, 422)
        async with self.sessions() as db:
            owner = await db.get(Spool, owner_id)
            owner.rfid_uid = "04:A1:B2:C3:D4:E5:F6"
            await db.commit()
        self.assertEqual((await create()).status_code, 409)
        async with self.sessions() as db:
            owner = await db.get(Spool, owner_id)
            owner.rfid_uid = None
            location = await db.get(Location, 1)
            location.identifier = "04-A1-B2-C3-D4-E5-F6"
            await db.commit()
        self.assertEqual((await create()).status_code, 409)
        async with self.sessions() as db:
            location = await db.get(Location, 1)
            location.identifier = "shelf-a"
            await db.commit()
        created = await create()
        self.assertEqual(created.status_code, 201, created.text)
        spool_id = created.json()["spool_id"]
        async with self.sessions() as db:
            spool = await db.get(Spool, spool_id)
            self.assertIsNone(spool.rfid_uid)
            await service_module.bind_rfid_tag(db, spool_id=spool_id, chip_uid="04A1B2C3D4E5F6")
        retry = await create(chip_uid="04A1B2C3D4E5F6")
        self.assertEqual(retry.status_code, 200, retry.text)
        self.assertEqual(retry.json()["spool_id"], spool_id)
        self.assertEqual((await create(chip_uid="04A1B2C3D4E5F7")).status_code, 409)

    async def test_concurrent_create_retries_share_one_spool(self):
        imported = await self.import_request()
        payload = {
            "filament_id": imported.json()["filament_id"], "location_id": 1,
            "filament_weight_g": 850,
            "request_id": "8bc3b75d-4702-4c46-a9c1-2fc81ec03ebf",
        }
        url = "/api/v1/devices/spool-scanner/spools"
        responses = await asyncio.gather(*(
            self.client.post(url, json=payload, headers=self.device_header())
            for _ in range(4)
        ))
        self.assertEqual(sorted(r.status_code for r in responses), [200, 200, 200, 201])
        self.assertEqual(len({r.json()["spool_id"] for r in responses}), 1)
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Spool)), 2)

    async def test_native_web_result_after_binding_preserves_other_owner(self):
        first = await self.import_request()
        spool_id = first.json()["spool_id"]
        second = await self.import_request(spool_payload(external_id="A" * 32))
        other_id = second.json()["spool_id"]
        uid = "04AABBCCDDEEFF"
        async with self.sessions() as db:
            device = await db.get(Device, 1)
            device.ip_address = "192.0.2.10"
            operator = await db.get(Device, 2)
            operator.scopes = ["spools:update", "spools:read"]
            other = await db.get(Spool, other_id)
            other.rfid_uid = "04112233445566"
            await db.commit()
        operator_headers = self.device_header(2, "scale-secret")
        with patch("app.api.v1.devices.httpx.AsyncClient") as http:
            trigger = await self.client.post("/api/v1/devices/1/write-tag", headers=operator_headers,
                                             json={"spool_id": spool_id})
            self.assertEqual(trigger.status_code, 200, trigger.text)
            call = http.return_value.__aenter__.return_value.post.await_args
            self.assertEqual(str(call.args[0]), "http://192.0.2.10/api/v1/rfid/write")
            self.assertEqual(call.kwargs["json"], {"spool_id": spool_id})
        pending_url = f"/api/v1/devices/spool-scanner/web-write/{spool_id}"
        pending = await self.client.get(pending_url, headers=self.device_header())
        self.assertTrue(pending.json()["pending"])
        async with self.sessions() as db:
            result = await service_module.bind_rfid_tag(db, spool_id=spool_id, chip_uid=uid)
            self.assertEqual(result.status, "bound")
        response = await self.client.post(
            "/api/v1/devices/rfid-result",
            json={"success": True, "tag_uuid": uid},
            headers=self.device_header(),
        )
        self.assertEqual(response.status_code, 200, response.text)
        status = await self.client.get("/api/v1/devices/1/write-status", headers=operator_headers)
        self.assertEqual(status.json()["status"], "success")
        self.assertFalse((await self.client.get(pending_url, headers=self.device_header())).json()["pending"])
        async with self.sessions() as db:
            self.assertEqual((await db.get(Spool, spool_id)).rfid_uid, uid)
            self.assertEqual((await db.get(Spool, other_id)).rfid_uid, "04112233445566")

    async def test_web_write_pending(self):
        url = "/api/v1/devices/spool-scanner/web-write/66"
        for seconds, replacement, expected in [(10, None, True), (100, None, False), (10, "rfid_uid", False)]:
            async with self.sessions() as db:
                device = await db.get(Device, 1)
                device.custom_fields = {"last_write_result": {
                    "status": "pending", "spool_id": 66, "replace_slot": replacement,
                    "timestamp": (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat(),
                }}
                await db.commit()
            response = await self.client.get(url, headers=self.device_header())
            self.assertEqual(response.json()["pending"], expected)
            if expected:
                self.assertIn("issued_at", response.json())
            else:
                self.assertNotIn("issued_at", response.json())

    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        database_path = Path(self.temporary.name) / "filaman.db"
        state_dir = Path(self.temporary.name) / "plugin_state"
        self.state_patchers = [
            patch.object(state_module, "STATE_DIR", state_dir),
            patch.object(state_module, "STATE_FILE", state_dir / "spool_scanner_plugin.json"),
        ]
        for patcher in self.state_patchers:
            patcher.start()
        self.engine = create_async_engine(
            f"sqlite+aiosqlite:///{database_path}",
            connect_args={"timeout": 30},
        )

        @event.listens_for(self.engine.sync_engine, "connect")
        def configure_sqlite(connection, _record):
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()

        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

        async with self.sessions() as db:
            db.add_all(
                [
                    Device(
                        id=1,
                        name="FilaScan",
                        device_type="filascan",
                        token_hash=hash_token(DEVICE_SECRET),
                        scopes=None,
                        is_active=True,
                    ),
                    Device(
                        id=2,
                        name="Unrelated Scale",
                        device_type="scale",
                        token_hash=hash_token("scale-secret"),
                        scopes=["spools:create"],
                        is_active=True,
                    ),
                    Location(
                        id=1,
                        name="Shelf A",
                        identifier="shelf-a",
                    ),
                    SpoolStatus(
                        key="new", label="New", sort_order=1, is_system=True
                    ),
                    SpoolStatus(
                        key="opened", label="Opened", sort_order=2, is_system=True
                    ),
                    SpoolStatus(
                        key="archived",
                        label="Archived",
                        sort_order=6,
                        is_system=True,
                    ),
                ]
            )
            await db.commit()
        state_module.save_allowed_device_ids({1})

        async def override_get_db():
            async with self.sessions() as db:
                yield db

        self.app = FastAPI()
        self.app.include_router(router, prefix="/api/v1")
        self.app.include_router(router_filaments, prefix="/api/v1")
        self.app.include_router(native_devices_router, prefix="/api/v1")
        self.app.dependency_overrides[deps_module.get_db] = override_get_db
        self.app.add_middleware(AuthMiddleware)
        self.middleware_patch = patch.object(
            middleware_module, "async_session_maker", self.sessions
        )
        self.middleware_patch.start()
        invalidate_auth_caches()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test"
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        invalidate_auth_caches()
        self.middleware_patch.stop()
        await self.engine.dispose()
        for patcher in reversed(self.state_patchers):
            patcher.stop()
        self.temporary.cleanup()

    @staticmethod
    def device_header(device_id=1, secret=DEVICE_SECRET):
        return {"Authorization": f"Device dev.{device_id}.{secret}"}

    async def preview(self, payload):
        return await self.client.post("/api/v1/devices/spool-scanner/match-spool", headers=self.device_header(), json=payload)

    async def import_request(self, payload=None, spool_type="bambu", headers=None, confirm=True):
        payload = payload or spool_payload()
        if confirm and not headers and "decision" not in payload:
            review = await self.preview(payload)
            if review.status_code == 200 and review.json()["status"] == "not_found":
                payload = dict(payload, decision=dict(revision=review.json()["revision"], create=True))
        suffix = "" if spool_type is None else f"?type={spool_type}"
        return await self.client.post(
            f"/api/v1/devices/spool-scanner/import-spool{suffix}",
            headers=headers or self.device_header(),
            json=payload or spool_payload(),
        )

    async def move_request(self, spool_id, location_id, headers=None):
        return await self.client.post(
            f"/api/v1/devices/spool-scanner/spools/{spool_id}/location",
            headers=headers or self.device_header(),
            json={"location_id": location_id},
        )

    async def archive_request(self, spool_id, payload=None, headers=None):
        return await self.client.post(
            f"/api/v1/devices/spool-scanner/spools/{spool_id}/archive",
            headers=headers or self.device_header(),
            json={} if payload is None else payload,
        )

    async def test_retired_device_routes_are_not_aliased(self):
        for route in router.routes:
            path = route.path.replace("/devices/spool-scanner/", "/devices/filascan/", 1)
            path = path.replace("{spool_id}", "1")
            for method in route.methods:
                with self.subTest(method=method, path=path):
                    response = await self.client.request(
                        method, "/api/v1" + path, headers=self.device_header()
                    )
                    self.assertEqual(response.status_code, 404)

    async def test_authorized_device_status(self):
        response = await self.client.get(
            "/api/v1/devices/spool-scanner/status", headers=self.device_header()
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "status": "ready",
                "plugin": "spool_scanner_plugin",
                "version": "1.0.0",
                "device_id": 1,
                "bambu_import": True,
                "openprinttag_import": True,
                "import_review": True,
                "openprinttag_metadata": True,
                "location_selection": True,
                "location_management": True,
                "spool_archiving": True,
                "native_rfid_tag_binding": True,
                "sticker_reuse": True,
                "sticker_clear": True,
                "location_sticker_clear": True,
                "create_spool": True,
                "web_write": True,
                "auto_assign": False,
            },
        )

    async def enable_auto_assign(self):
        async with self.sessions() as db:
            device = await db.get(Device, 1)
            device.auto_assign_enabled = True
            device.auto_assign_timeout = 37
            await db.commit()

    async def test_auto_assign_device_switch_and_primary_proxy(self):
        path = "/api/v1/devices/spool-scanner/spools/4/auto-assign"
        headers = self.device_header()
        with patch("app.api.v1.devices._is_primary_worker", return_value=False), patch(
            "app.api.v1.printers._proxy_to_primary", return_value={"armed": True}
        ) as proxy:
            result = await self.client.post(path, headers=headers)
            self.assertEqual(result.json(), {"armed": False})
            await self.enable_auto_assign()
            denied = await self.client.post(path, headers=self.device_header(2))
            self.assertIn(denied.status_code, (401, 403))
            proxy.assert_not_awaited()
            status = await self.client.get("/api/v1/devices/spool-scanner/status", headers=headers)
            self.assertTrue(status.json()["auto_assign"])
            result = await self.client.post(path, headers=headers)
            self.assertEqual(result.json(), {"armed": True})
            self.assertEqual(proxy.await_args.kwargs["path"], path)

    async def test_auto_assign_read_only_without_measurement(self):
        from app.plugins.manager import plugin_manager
        from unittest.mock import Mock

        spool_id = await self.create_imported_spool()
        path = f"/api/v1/devices/spool-scanner/spools/{spool_id}/auto-assign"
        await self.enable_auto_assign()
        async with self.sessions() as db:
            spool = await db.get(Spool, spool_id)
            before = (spool.remaining_weight_g, spool.location_id, spool.opened_at)
        driver = Mock()
        driver.health.return_value = {"connected": True, "read_only": True}
        driver.assign_pending_spool = AsyncMock()
        second = Mock()
        second.health.return_value = {"connected": True}
        second.assign_pending_spool = AsyncMock()
        with patch("app.api.v1.devices._is_primary_worker", return_value=True), patch.object(
            plugin_manager, "drivers", {3: driver, 4: second}
        ), patch.object(plugin_manager, "enrich_filament_data",
                        side_effect=lambda **kw: kw["filament_data"]):
            result = await self.client.post(path, headers=self.device_header())
            self.assertEqual(result.json(), {"armed": True})
            second.assign_pending_spool.assert_not_awaited()
            args = driver.assign_pending_spool.await_args.kwargs
            self.assertEqual(args["spool_id"], spool_id)
            self.assertEqual(args["timeout_seconds"], 37)
            self.assertTrue(args["filament_data"]["material_type"])
            async with self.sessions() as db:
                spool = await db.get(Spool, spool_id)
                self.assertEqual(before, (spool.remaining_weight_g, spool.location_id, spool.opened_at))
                spool.archived_at = datetime.now(timezone.utc)
                await db.commit()
            result = await self.client.post(path, headers=self.device_header())
            self.assertEqual(result.status_code, 409)
            driver.assign_pending_spool.assert_awaited_once()

    async def create_imported_spool(self, tray_uuid=TRAY_UUID):
        response = await self.import_request(spool_payload(external_id=tray_uuid))
        self.assertIn(response.status_code, (200, 201))
        return response.json()["spool_id"]

    async def test_preview_is_read_only_and_legacy_import_fails_closed(self):
        payload = spool_payload()
        review = (await self.preview(payload)).json()
        self.assertEqual(review["status"], "not_found")
        self.assertEqual((await self.import_request(payload, confirm=False)).status_code, 409)
        async with self.sessions() as db:
            for model in (Spool, Manufacturer, Color, Filament, SystemExtraField):
                self.assertEqual(await db.scalar(select(func.count()).select_from(model)), 0)
        decision = dict(revision=review["revision"], create=True)
        for status in (201, 200):
            result = await self.client.post("/api/v1/devices/spool-scanner/import-reviewed?type=bambu",
                headers=self.device_header(), json=dict(payload, decision=decision))
            self.assertEqual(result.status_code, status, result.text)
        known = (await self.preview(payload)).json()
        self.assertEqual(known["spool_id"], result.json()["spool_id"])
        second = dict(payload, external_id="C" * 32)
        self.assertEqual((await self.preview(second)).json()["status"], "matched")
        created = await self.import_request(second, confirm=False)
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.json()["filament_id"], known["filament_id"])

    async def test_yellows_stale_decision_and_manual_retry(self):
        lemon = spool_payload(material_id="GFA01", variant_id="A01-Y2", color_name="Lemon Yellow",
            detailed_filament_type="PLA Matte", bambu_color_code="11400", primary_rgba="#F7D959FF")
        first = await self.import_request(lemon)
        fid = first.json()["filament_id"]
        sunflower = dict(lemon, external_id="D" * 32, material_id="GFA00", variant_id="A00-Y2",
            color_name="Sunflower Yellow", detailed_filament_type="PLA Basic",
            bambu_color_code="10402", primary_rgba="#FEC600FF")
        review = (await self.preview(sunflower)).json()
        self.assertEqual(review["status"], "selection_required")
        self.assertIn("code", review["candidates"][0]["differences"])
        self.assertIn("variant", review["candidates"][0]["differences"])
        self.assertEqual((await self.import_request(sunflower, confirm=False)).status_code, 409)
        decision = dict(filament_id=fid, revision=review["revision"])
        async with self.sessions() as db:
            row = await db.get(Filament, fid)
            row.designation = "Lemon Yellow (11400)"
            await db.commit()
        self.assertEqual((await self.import_request(dict(sunflower, decision=decision))).status_code, 409)
        decision["revision"] = (await self.preview(sunflower)).json()["revision"]
        for status in (201, 200):
            response = await self.import_request(dict(sunflower, decision=decision))
            self.assertEqual(response.status_code, status, response.text)
        async with self.sessions() as db:
            self.assertEqual((await db.get(Filament, fid)).custom_fields["article_number"], "11400")
            self.assertEqual(await db.scalar(select(func.count()).select_from(Spool)), 2)

    async def test_palette_white_and_code_color_conflict(self):
        white = spool_payload(color_name="Palette White", material_id="GFA00", variant_id="A00-W1",
                              detailed_filament_type="PLA Basic", primary_rgba="#FFFFFFFF", bambu_color_code="10100")
        fid = (await self.import_request(white)).json()["filament_id"]
        async with self.sessions() as db:
            row = await db.get(Filament, fid)
            row.designation = "PLA Basic - Weiß"
            row.manufacturer_color_name = "Weiß"
            await db.commit()
        second = dict(white, external_id="E" * 32)
        self.assertEqual((await self.preview(second)).json()["filament_id"], fid)
        for rgba in ["#EEEEEEFF", "#000000FF"]:
            result = (await self.preview(dict(second, primary_rgba=rgba))).json()
            self.assertEqual(result["status"], "selection_required")
            self.assertIn("colors", result["candidates"][0]["differences"])

    async def test_manual_search_outside_top_five_and_catalog_guard(self):
        async with self.sessions() as db:
            maker = Manufacturer(name="Bambu Lab")
            db.add(maker)
            await db.flush()
            ids = []
            for n in range(8):
                item = Filament(manufacturer_id=maker.id, material_type="PETG" if n == 7 else "PLA",
                    diameter_mm=1.75, designation=f"Silver {n}", manufacturer_color_name="Silver",
                    custom_fields={"bambu_material_id":"GFA06", "bambu_variant_id":"A06-D1"})
                db.add(item)
                await db.flush()
                ids.append(item.id)
            await db.commit()
        payload = spool_payload(bambu_color_code=None)
        review = (await self.preview(payload)).json()
        self.assertEqual(len(review["candidates"]), 5)
        self.assertEqual(review["status"], "selection_required")
        for fid, status in [(ids[7], 409), (99999, 409), (ids[6], 201)]:
            response = await self.import_request(dict(payload, decision=dict(
                revision=review["revision"], filament_id=fid)))
            self.assertEqual(response.status_code, status, response.text)

    async def test_openprinttag_normalized_name_and_order(self):
        scan = openprinttag_payload(secondary_rgba="#00112280")
        first = await self.import_request(scan, "openprinttag")
        other = dict(scan, external_id="04fd3069-2fca-4913-96d2-e5b3fe3621e7",
                     material_name="PETG  Prusa-Galaxy BLACK")
        self.assertEqual((await self.preview(other)).json()["filament_id"], first.json()["filament_id"])
        for changes in (dict(secondary_rgba=None), dict(primary_rgba="#00112280", secondary_rgba="#3D3E3DFF"),
                        dict(secondary_rgba="#00112270"), dict(material_name="PETG Prusa Galaxy Black CF")):
            preview = (await self.preview(dict(other, **changes))).json()
            self.assertEqual(preview["status"], "selection_required")

    async def test_native_rfid_check_then_bind_is_strict_and_idempotent(self):
        spool_id = await self.create_imported_spool()
        chip_uid = "04a1b2c3d4e5f6"
        async with self.sessions() as db:
            spool = await db.get(Spool, spool_id)
            spool.remaining_weight_g = 321
            await db.commit()

        check = await self.client.post(
            "/api/v1/devices/spool-scanner/rfid-tags/check",
            headers=self.device_header(),
            json={"spool_id": spool_id, "chip_uid": chip_uid},
        )
        self.assertEqual(check.status_code, 200)
        self.assertEqual(
            check.json(),
            {
                "status": "ready",
                "spool_id": spool_id,
                "chip_uid": "04A1B2C3D4E5F6",
                "slot": "rfid_uid",
            },
        )
        async with self.sessions() as db:
            spool = await db.get(Spool, spool_id)
            self.assertIsNone(spool.rfid_uid)
            self.assertIsNone(spool.rfid_uid_2)

        bind = await self.client.post(
            "/api/v1/devices/spool-scanner/rfid-tags/bind",
            headers=self.device_header(),
            json={"spool_id": spool_id, "chip_uid": "04A1B2C3D4E5F6"},
        )
        self.assertEqual(bind.status_code, 200)
        self.assertEqual(bind.json()["status"], "bound")
        self.assertEqual(bind.json()["slot"], "rfid_uid")

        retry = await self.client.post(
            "/api/v1/devices/spool-scanner/rfid-tags/bind",
            headers=self.device_header(),
            json={"spool_id": spool_id, "chip_uid": chip_uid},
        )
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(retry.json()["status"], "already_bound")
        async with self.sessions() as db:
            spool = await db.get(Spool, spool_id)
            self.assertEqual(spool.rfid_uid, "04A1B2C3D4E5F6")
            self.assertEqual(spool.remaining_weight_g, 321)

    async def test_release_location_sticker(self):
        uid, other = "04AABBCCDDEEFF", "04010203040506"
        sid = await self.create_imported_spool("A" * 32)
        async def send(verified=False, **extra):
            return await self.client.post("/api/v1/devices/spool-scanner/rfid-tags/release-location",
                headers=self.device_header(), json={"chip_uid": uid, "location_id": 1,
                    "verified_empty": verified, **extra})
        async with self.sessions() as db:
            location = await db.get(Location, 1)
            location.identifier = uid
            spool = await db.get(Spool, sid)
            spool.location_id = 1
            spool.rfid_uid = other
            await db.commit()
        self.assertEqual((await send()).json()["status"], "ready")
        self.assertEqual((await send(True, chip_uid=other)).status_code, 409)
        self.assertEqual((await send("true")).status_code, 422)
        self.assertEqual((await send(True, location_id=99)).status_code, 409)
        async with self.sessions() as db:
            location = await db.get(Location, 1)
            self.assertEqual(location.identifier, uid)
            location.identifier = "04000000000001"
            await db.commit()
        self.assertEqual((await send(True)).status_code, 409)
        async with self.sessions() as db:
            location = await db.get(Location, 1)
            self.assertEqual(location.identifier, "04000000000001")
            location.identifier = uid
            await db.commit()
        for _ in range(2):
            self.assertEqual((await send(True)).json()["status"], "released")
        self.assertEqual((await send()).status_code, 409)
        async with self.sessions() as db:
            self.assertIsNone((await db.get(Location, 1)).identifier)
            spool = await db.get(Spool, sid)
            self.assertEqual((spool.location_id, spool.rfid_uid), (1, other))

    async def test_clear_only_the_confirmed_slot_on_active_or_archived_spools(self):
        uid, other = "04AABBCCDDEEFF", "04010203040506"
        route = "/api/v1/devices/spool-scanner/rfid-tags/release"
        for archived in (False, True):
            sid = await self.create_imported_spool(("B" if archived else "A") * 32)
            async with self.sessions() as db:
                row = await db.get(Spool, sid)
                row.rfid_uid, row.rfid_uid_2 = other, uid
                original = row.external_id
                await db.commit()
            if archived:
                response = await self.client.post(f"/api/v1/devices/spool-scanner/spools/{sid}/archive",
                                                  headers=self.device_header(), json={})
                self.assertEqual(response.status_code, 200)
            async def send(verified=False, **extra):
                return await self.client.post(route, headers=self.device_header(), json={
                    "chip_uid": uid, "spool_id": sid, "verified_empty": verified, **extra})
            self.assertEqual((await send()).json()["status"], "ready")
            self.assertEqual((await send(True, chip_uid="04010203")).status_code, 422)
            self.assertEqual((await send("true")).status_code, 422)
            self.assertEqual((await send(True, spool_id=999999)).status_code, 404)
            async with self.sessions() as db:
                row = await db.get(Spool, sid)
                self.assertEqual(row.rfid_uid_2, uid)
                before = row.status_id
            for _ in range(2):
                self.assertEqual((await send(True)).json()["status"], "released")
            self.assertEqual((await send()).status_code, 409)
            async with self.sessions() as db:
                row = await db.get(Spool, sid)
                self.assertEqual((row.rfid_uid, row.rfid_uid_2, row.external_id, row.status_id),
                                 (other, None, original, before))
                row.rfid_uid = None
                await db.commit()

    async def test_reuse_requires_exact_owner_and_free_slot(self):
        old = await self.create_imported_spool()
        new = await self.create_imported_spool("A" * 32)
        uid, other = "04AABBCCDDEEFF", "04010203040506"
        async with self.sessions() as db:
            row = await db.get(Spool, old)
            row.rfid_uid, row.rfid_uid_2 = other, uid
            original = row.external_id
            await db.commit()
        async def send(action, **extra):
            return await self.client.post("/api/v1/devices/spool-scanner/rfid-tags/" + action,
                headers=self.device_header(), json={"spool_id": new, "chip_uid": uid, **extra})
        self.assertEqual((await send("bind")).status_code, 409)
        self.assertEqual((await send("bind", previous_spool_id=999)).status_code, 409)
        self.assertEqual((await send("check", previous_spool_id=old)).json()["status"], "ready")
        async with self.sessions() as db:
            self.assertEqual((await db.get(Spool, old)).rfid_uid_2, uid)
            target = await db.get(Spool, new)
            target.rfid_uid, target.rfid_uid_2 = "04112233445566", "04665544332211"
            await db.commit()
        self.assertEqual((await send("bind", previous_spool_id=old)).status_code, 409)
        async with self.sessions() as db:
            self.assertEqual((await db.get(Spool, old)).rfid_uid_2, uid)
            (await db.get(Spool, new)).rfid_uid_2 = None
            await db.commit()
        self.assertEqual((await send("bind", previous_spool_id=old)).json()["status"], "bound")
        self.assertEqual((await send("bind", previous_spool_id=old)).json()["status"], "already_bound")
        async with self.sessions() as db:
            row = await db.get(Spool, old)
            self.assertEqual((row.rfid_uid, row.rfid_uid_2, row.external_id), (other, None, original))
            self.assertEqual((await db.get(Spool, new)).rfid_uid_2, uid)

    async def test_reuse_with_new_spool_preserves_old_until_verified(self):
        old = (await self.import_request()).json()
        uid = "04112233445566"
        payload = {
            "filament_id": old["filament_id"], "location_id": 1, "filament_weight_g": 500,
            "request_id": "8bc3b75d-4702-4c46-a9c1-2fc81ec03ebf", "chip_uid": uid,
            "previous_spool_id": old["spool_id"],
        }
        async def create():
            return await self.client.post("/api/v1/devices/spool-scanner/spools", json=payload,
                                          headers=self.device_header())
        self.assertEqual((await create()).status_code, 409)
        async with self.sessions() as db:
            (await db.get(Spool, old["spool_id"])).rfid_uid = uid
            (await db.get(Location, 1)).identifier = uid
            await db.commit()
        self.assertEqual((await create()).status_code, 409)
        async with self.sessions() as db:
            (await db.get(Location, 1)).identifier = None
            await db.commit()
        new = (await create()).json()["spool_id"]
        self.assertEqual((await create()).json()["spool_id"], new)
        async with self.sessions() as db:
            self.assertEqual((await db.get(Spool, old["spool_id"])).rfid_uid, uid)
            self.assertIsNone((await db.get(Spool, new)).rfid_uid)
            await service_module.bind_rfid_tag(db, spool_id=new, chip_uid=uid,
                                               previous_spool_id=old["spool_id"])
        self.assertEqual((await create()).json()["spool_id"], new)

    async def test_native_rfid_binding_fills_two_slots_but_never_replaces(self):
        spool_id = await self.create_imported_spool()
        uids = ["04A1B2C3D4E5F6", "04778899AABBCC", "04112233445566"]
        for expected_slot, chip_uid in zip(("rfid_uid", "rfid_uid_2"), uids[:2]):
            response = await self.client.post(
                "/api/v1/devices/spool-scanner/rfid-tags/bind",
                headers=self.device_header(),
                json={"spool_id": spool_id, "chip_uid": chip_uid},
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["slot"], expected_slot)

        full = await self.client.post(
            "/api/v1/devices/spool-scanner/rfid-tags/bind",
            headers=self.device_header(),
            json={"spool_id": spool_id, "chip_uid": uids[2]},
        )
        self.assertEqual(full.status_code, 409)
        self.assertEqual(full.json()["detail"]["code"], "rfid_tag_conflict")
        async with self.sessions() as db:
            spool = await db.get(Spool, spool_id)
            self.assertEqual(spool.rfid_uid, uids[0])
            self.assertEqual(spool.rfid_uid_2, uids[1])

    async def test_native_rfid_preflight_rejects_other_spool_and_location_owners(self):
        first_id = await self.create_imported_spool(TRAY_UUID)
        second_id = await self.create_imported_spool(
            "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        )
        chip_uid = "04A1B2C3D4E5F6"
        async with self.sessions() as db:
            first = await db.get(Spool, first_id)
            first.rfid_uid = chip_uid
            await db.commit()

        response = await self.client.post(
            "/api/v1/devices/spool-scanner/rfid-tags/check",
            headers=self.device_header(),
            json={"spool_id": second_id, "chip_uid": chip_uid},
        )
        self.assertEqual(response.status_code, 409)

        async with self.sessions() as db:
            first = await db.get(Spool, first_id)
            first.rfid_uid = None
            location = await db.get(Location, 1)
            location.identifier = "04:A1:B2:C3:D4:E5:F6"
            await db.commit()
        response = await self.client.post(
            "/api/v1/devices/spool-scanner/rfid-tags/check",
            headers=self.device_header(),
            json={"spool_id": second_id, "chip_uid": chip_uid},
        )
        self.assertEqual(response.status_code, 409)

    async def test_native_rfid_resolve_matches_existing_native_field_spellings(self):
        spool_id = await self.create_imported_spool()
        async with self.sessions() as db:
            spool = await db.get(Spool, spool_id)
            spool.rfid_uid_2 = "04:A1:B2:C3:D4:E5:F6"
            await db.commit()
        response = await self.client.post(
            "/api/v1/devices/spool-scanner/rfid-tags/resolve",
            headers=self.device_header(),
            json={"chip_uid": "04a1b2c3d4e5f6"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "found")
        self.assertEqual(response.json()["spool_id"], spool_id)
        self.assertEqual(response.json()["slot"], "rfid_uid_2")
        mismatched_pair = await self.client.post(
            "/api/v1/devices/spool-scanner/rfid-tags/resolve",
            headers=self.device_header(),
            json={"spool_id": spool_id + 100, "chip_uid": "04A1B2C3D4E5F6"},
        )
        self.assertEqual(mismatched_pair.status_code, 409)

    async def test_native_rfid_routes_require_allowlisted_device_and_canonical_uid(self):
        spool_id = await self.create_imported_spool()
        route = "/api/v1/devices/spool-scanner/rfid-tags/check"
        unauthorized = await self.client.post(
            route,
            headers=self.device_header(2, "scale-secret"),
            json={"spool_id": spool_id, "chip_uid": "04A1B2C3D4E5F6"},
        )
        malformed = await self.client.post(
            route,
            headers=self.device_header(),
            json={"spool_id": spool_id, "chip_uid": "04:A1:B2:C3:D4:E5:F6"},
        )
        self.assertEqual(unauthorized.status_code, 403)
        self.assertEqual(malformed.status_code, 422)

    async def test_native_rfid_binding_rejects_archived_spools(self):
        spool_id = await self.create_imported_spool()
        archived = await self.archive_request(spool_id)
        self.assertEqual(archived.status_code, 200)
        payload = {"spool_id": spool_id, "chip_uid": "04A1B2C3D4E5F6"}
        check = await self.client.post(
            "/api/v1/devices/spool-scanner/rfid-tags/check",
            headers=self.device_header(),
            json=payload,
        )
        bind = await self.client.post(
            "/api/v1/devices/spool-scanner/rfid-tags/bind",
            headers=self.device_header(),
            json=payload,
        )
        self.assertEqual(check.status_code, 409)
        self.assertEqual(bind.status_code, 409)
        async with self.sessions() as db:
            spool = await db.get(Spool, spool_id)
            self.assertIsNone(spool.rfid_uid)
            self.assertIsNone(spool.rfid_uid_2)

    async def test_missing_malformed_wrong_and_revoked_tokens_return_401(self):
        requests = [
            await self.client.get("/api/v1/devices/spool-scanner/status"),
            await self.client.get(
                "/api/v1/devices/spool-scanner/status",
                headers={"Authorization": "Device malformed"},
            ),
            await self.client.get(
                "/api/v1/devices/spool-scanner/status",
                headers=self.device_header(secret="wrong-secret"),
            ),
        ]
        async with self.sessions() as db:
            device = await db.get(Device, 1)
            device.is_active = False
            await db.commit()
        invalidate_auth_caches()
        requests.append(
            await self.client.get(
                "/api/v1/devices/spool-scanner/status", headers=self.device_header()
            )
        )
        self.assertEqual([response.status_code for response in requests], [401] * 4)

    async def test_rotated_token_is_rejected_even_if_middleware_cache_is_warm(self):
        first = await self.client.get(
            "/api/v1/devices/spool-scanner/status", headers=self.device_header()
        )
        self.assertEqual(first.status_code, 200)
        async with self.sessions() as db:
            device = await db.get(Device, 1)
            device.token_hash = hash_token("new-secret")
            await db.commit()

        old_token = await self.client.get(
            "/api/v1/devices/spool-scanner/status", headers=self.device_header()
        )
        new_token = await self.client.get(
            "/api/v1/devices/spool-scanner/status",
            headers=self.device_header(secret="new-secret"),
        )
        self.assertEqual(old_token.status_code, 401)
        self.assertEqual(new_token.status_code, 200)

    async def test_valid_unrelated_device_is_forbidden_despite_crud_scope(self):
        response = await self.client.get(
            "/api/v1/devices/spool-scanner/status",
            headers=self.device_header(2, "scale-secret"),
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["detail"]["code"], "filascan_device_not_allowed")

    async def test_saved_allowlist_can_authorize_selected_device_id(self):
        state_module.save_allowed_device_ids({2})
        response = await self.client.get(
            "/api/v1/devices/spool-scanner/status",
            headers=self.device_header(2, "scale-secret"),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["device_id"], 2)

    async def test_empty_allowlist_denies_even_a_valid_registered_device(self):
        state_module.save_allowed_device_ids(set())
        response = await self.client.get(
            "/api/v1/devices/spool-scanner/status", headers=self.device_header()
        )
        self.assertEqual(response.status_code, 403)

    async def test_admin_config_lists_and_persists_selected_devices(self):
        async with self.sessions() as db:
            before = await admin_module.get_config(db, principal=object())
            result = await admin_module.update_config(
                admin_module.AllowlistUpdate(allowed_device_ids=[2]),
                db,
                principal=object(),
            )
            after = await admin_module.get_config(db, principal=object())

        self.assertEqual(before["allowed_device_ids"], [1])
        self.assertEqual(result, {"allowed_device_ids": [2]})
        self.assertEqual(after["allowed_device_ids"], [2])
        selected = {item["id"]: item["allowed"] for item in after["devices"]}
        self.assertEqual(selected, {1: False, 2: True})

    async def test_admin_config_rejects_unknown_or_inactive_device(self):
        async with self.sessions() as db:
            with self.assertRaises(Exception) as caught:
                await admin_module.update_config(
                    admin_module.AllowlistUpdate(allowed_device_ids=[999]),
                    db,
                    principal=object(),
                )
        self.assertEqual(caught.exception.status_code, 422)

    async def test_missing_or_unsupported_type_returns_structured_400(self):
        missing = await self.import_request(spool_type=None)
        unsupported = await self.import_request(spool_type="example")
        self.assertEqual(missing.status_code, 400)
        self.assertEqual(unsupported.status_code, 400)
        self.assertEqual(
            unsupported.json()["detail"]["code"], "unsupported_spool_type"
        )

    async def test_malformed_or_zero_tray_uuid_is_rejected(self):
        malformed = await self.import_request(
            spool_payload(external_id="NOT-A-VALID-TRAY-UUID")
        )
        zero = await self.import_request(
            spool_payload(external_id="0" * 32)
        )
        self.assertEqual(malformed.status_code, 422)
        self.assertEqual(zero.status_code, 422)

    async def test_bambu_format_cannot_create_an_unrelated_manufacturer(self):
        response = await self.import_request(
            spool_payload(manufacturer="Unrelated Vendor")
        )
        self.assertEqual(response.status_code, 422)
        async with self.sessions() as db:
            self.assertEqual(
                await db.scalar(select(func.count()).select_from(Manufacturer)), 0
            )

    async def cleanup_fixture(self):
        sid = await self.create_imported_spool()
        async with self.sessions() as db:
            s = await db.get(Spool, sid)
            f = await db.get(Filament, s.filament_id)
            f.diameter_mm = 5.29462817e-315
            f.spool_width_mm = s.spool_width_mm = 11.489999771118164
            s.custom_fields = {"bambu_filament_length_m": 2, "bambu_production_date": None}
            await db.commit()
        return sid

    async def test_cleanup_review_selective_apply_and_retry(self):
        sid = await self.cleanup_fixture()
        async with self.sessions() as db:
            preview = await admin_module.preview_cleanup(db)
            self.assertEqual(preview["checked"], 1)
            rows = preview["rows"]
            self.assertEqual(sum("token" in r for r in rows), 3, rows)
            self.assertTrue(any(r["field"] == "bambu_filament_length_m" and "token" not in r for r in rows))
            s = await db.get(Spool, sid)
            fid = s.filament_id
            self.assertEqual((await db.get(Filament, fid)).diameter_mm, 5.29462817e-315)
            selection = admin_module.CleanupSelection(tokens=[r["token"] for r in rows
                if r["field"] == "diameter_mm" or (r["field"] == "spool_width_mm" and r["spool_id"])])
            self.assertEqual(await admin_module.apply_cleanup(selection, db), {"applied": 2})
            with self.assertRaises(admin_module.HTTPException) as exc:
                await admin_module.apply_cleanup(selection, db)
            self.assertEqual(exc.exception.status_code, 409)
        async with self.sessions() as db:
            f = await db.get(Filament, fid)
            self.assertEqual(f.diameter_mm, 1.75)
            self.assertEqual(f.spool_width_mm, 11.489999771118164)
            self.assertIsNone((await db.get(Spool, sid)).spool_width_mm)

    async def test_cleanup_rejects_entire_stale_batch_and_protects_catalog(self):
        sid = await self.cleanup_fixture()
        async with self.sessions() as db:
            rows = (await admin_module.preview_cleanup(db))["rows"]
            tokens = [r["token"] for r in rows if "token" in r]
            s = await db.get(Spool, sid)
            s.spool_width_mm = 68
            await db.commit()
            with self.assertRaises(admin_module.HTTPException):
                await admin_module.apply_cleanup(admin_module.CleanupSelection(tokens=tokens), db)
            s = await db.get(Spool, sid)
            f = await db.get(Filament, s.filament_id)
            self.assertEqual(f.diameter_mm, 5.29462817e-315)
            f.custom_fields = {**f.custom_fields, "filamentdb_id": 321}
            await db.commit()
            rows = (await admin_module.preview_cleanup(db))["rows"]
            self.assertTrue(rows)
            self.assertFalse(any("token" in r for r in rows))
            s.custom_fields = {**s.custom_fields, "filascan_selected_id": f.id}
            await db.commit()
            preview = await admin_module.preview_cleanup(db)
            self.assertEqual(preview["imports_checked"], 0)
            self.assertTrue(preview["rows"])
            self.assertTrue(all(r["protected"] and "token" not in r for r in preview["rows"]))

    async def test_cleanup_finds_unmarked_and_archived_dimensions_without_writing(self):
        sid = await self.cleanup_fixture()
        async with self.sessions() as db:
            s = await db.get(Spool, sid)
            f = await db.get(Filament, s.filament_id)
            s.custom_fields = {"bambu_rfid_tag_1": "an-old-tag"}
            s.archived_at = datetime.now(timezone.utc)
            f.custom_fields = {"filamentdb_id": 321}
            other = Spool(filament_id=f.id, status_id=s.status_id, spool_width_mm=6.659999847412109)
            normal = Spool(filament_id=f.id, status_id=s.status_id, spool_width_mm=67)
            db.add_all([other, normal])
            await db.commit()
            fid, oid, nid = f.id, other.id, normal.id

            preview = await admin_module.preview_cleanup(db)
            self.assertEqual(preview["checked"], 1)
            self.assertEqual(preview["imports_checked"], 0)
            self.assertEqual([(r["field"], r["spool_id"]) for r in preview["rows"]], [
                ("diameter_mm", None), ("spool_width_mm", None),
                ("spool_width_mm", sid), ("spool_width_mm", oid),
            ])
            self.assertTrue(all(r["protected"] and "token" not in r for r in preview["rows"]))
            self.assertEqual(preview["rows"][0]["spool_ids"], sorted([sid, oid, nid]))
            self.assertEqual(preview["rows"][0]["after"], 1.75)
            self.assertEqual(preview["rows"][2]["spool_ids"], [sid])
            self.assertEqual([r["known_signature"] for r in preview["rows"]], [True, True, True, False])
            with self.assertRaises(admin_module.HTTPException) as exc:
                await admin_module.apply_cleanup(admin_module.CleanupSelection(tokens=["unverified"]), db)
            self.assertEqual(exc.exception.status_code, 409)

        async with self.sessions() as db:
            self.assertEqual((await db.get(Filament, fid)).diameter_mm, 5.29462817e-315)
            self.assertEqual((await db.get(Spool, sid)).spool_width_mm, 11.489999771118164)

    async def test_cleanup_exact_signatures_need_no_bambu_identity(self):
        async with self.sessions() as db:
            vendor = Manufacturer(name="Other vendor")
            db.add(vendor)
            await db.flush()
            bad = Filament(manufacturer_id=vendor.id, designation="Unlinked", material_type="PLA",
                           diameter_mm=5.29462817e-315)
            normal = Filament(manufacturer_id=vendor.id, designation="Normal", material_type="PLA",
                              diameter_mm=1.75, spool_width_mm=18)
            db.add_all([bad, normal])
            await db.flush()
            exact = Spool(filament_id=normal.id, status_id=1, spool_width_mm=11.489999771118164)
            narrow = Spool(filament_id=normal.id, status_id=1, spool_width_mm=18)
            db.add_all([exact, narrow])
            await db.commit()
            rows = (await admin_module.preview_cleanup(db))["rows"]
            self.assertEqual([(r["filament_id"], r["spool_id"]) for r in rows],
                             [(bad.id, None), (normal.id, exact.id)])
            self.assertEqual(rows[0]["spool_ids"], [])
            self.assertTrue(all(r["known_signature"] and "token" in r for r in rows))

    async def test_cleanup_applies_only_selected_exact_values_without_import_markers(self):
        sid = await self.cleanup_fixture()
        async with self.sessions() as db:
            s = await db.get(Spool, sid)
            f = await db.get(Filament, s.filament_id)
            manufacturer = await db.get(Manufacturer, f.manufacturer_id)
            manufacturer.custom_fields = {"filamentdb_id": 119}
            f.custom_fields = {}
            s.custom_fields = {"bambu_rfid_tag_1": "an-old-tag"}
            narrow = Spool(filament_id=f.id, status_id=s.status_id, spool_width_mm=11.49)
            db.add(narrow)
            await db.commit()
            fid, nid = f.id, narrow.id
        async with self.sessions() as db:
            preview = await admin_module.preview_cleanup(db)
            self.assertEqual(preview["imports_checked"], 0)
            self.assertEqual((await db.get(Filament, fid)).diameter_mm, 5.29462817e-315)
            rows = preview["rows"]
            self.assertEqual(sum("token" in r for r in rows), 3)
            near = next(r for r in rows if r["spool_id"] == nid)
            self.assertTrue(near["inventory_only"])
            self.assertNotIn("token", near)
            tokens = [r["token"] for r in rows if r["field"] == "diameter_mm" or r["spool_id"] == sid]
            self.assertEqual(await admin_module.apply_cleanup(
                admin_module.CleanupSelection(tokens=tokens), db), {"applied": 2})
        async with self.sessions() as db:
            f = await db.get(Filament, fid)
            self.assertEqual(f.diameter_mm, 1.75)
            self.assertEqual(f.spool_width_mm, 11.489999771118164)
            self.assertIsNone((await db.get(Spool, sid)).spool_width_mm)
            self.assertEqual((await db.get(Spool, nid)).spool_width_mm, 11.49)

    async def test_cleanup_apply_revalidates_catalog_and_native_protection(self):
        sid = await self.cleanup_fixture()
        async with self.sessions() as db:
            rows = (await admin_module.preview_cleanup(db))["rows"]
            tokens = [r["token"] for r in rows if "token" in r]
            self.assertEqual(len(tokens), 3)
            s = await db.get(Spool, sid)
            f = await db.get(Filament, s.filament_id)
            f.fdb_protected = True
            await db.commit()
            protected = (await admin_module.preview_cleanup(db))["rows"]
            self.assertTrue(protected and all(r["protected"] and "token" not in r for r in protected))
            f.fdb_protected = False
            f.custom_fields = {**f.custom_fields, "catalog_sources": {"filamentdb": {"id": 321}}}
            await db.commit()
            with self.assertRaises(admin_module.HTTPException) as exc:
                await admin_module.apply_cleanup(admin_module.CleanupSelection(tokens=tokens), db)
            self.assertEqual(exc.exception.status_code, 409)
            self.assertEqual((await db.get(Spool, sid)).spool_width_mm, 11.489999771118164)
            self.assertFalse(any("token" in row for row in (await admin_module.preview_cleanup(db))["rows"]))

    async def test_cleanup_blocks_catalog_spool_links_and_inherited_protection(self):
        sid = await self.cleanup_fixture()
        async with self.sessions() as db:
            s = await db.get(Spool, sid)
            f = await db.get(Filament, s.filament_id)
            manufacturer = await db.get(Manufacturer, f.manufacturer_id)
            f.filamentdb_spool_profile_id = 123
            await db.commit()
            self.assertFalse(any("token" in row for row in (await admin_module.preview_cleanup(db))["rows"]))
            f.filamentdb_spool_profile_id = None
            manufacturer.fdb_protected = manufacturer.fdb_protect_filaments = True
            await db.commit()
            self.assertFalse(any("token" in row for row in (await admin_module.preview_cleanup(db))["rows"]))

    async def test_cleanup_write_guard_checks_protection_after_preview_recheck(self):
        sid = await self.cleanup_fixture()
        async with self.sessions() as db:
            s = await db.get(Spool, sid)
            fid = s.filament_id
            rows = (await admin_module.preview_cleanup(db))["rows"]
            token = next(r["token"] for r in rows if r["spool_id"] == sid and r["field"] == "spool_width_mm")
            real_review = cleanup_module.review

            async def review_then_protect(session):
                result = await real_review(session)
                await session.execute(update(Filament).where(Filament.id == fid).values(fdb_protected=True))
                return result

            with patch.object(cleanup_module, "review", review_then_protect):
                with self.assertRaises(admin_module.HTTPException) as exc:
                    await admin_module.apply_cleanup(admin_module.CleanupSelection(tokens=[token]), db)
            self.assertEqual(exc.exception.status_code, 409)
            self.assertEqual((await db.get(Spool, sid)).spool_width_mm, 11.489999771118164)

    async def test_cleanup_alpha_keeps_original_color(self):
        sid = await self.create_imported_spool()
        async with self.sessions() as db:
            s = await db.get(Spool, sid)
            s.custom_fields = {**s.custom_fields, "bambu_primary_rgba": "#C8C8C880"}
            await db.commit()
            rows = (await admin_module.preview_cleanup(db))["rows"]
            row = next(r for r in rows if r["field"] == "bambu_primary_rgba")
            await admin_module.apply_cleanup(admin_module.CleanupSelection(tokens=[row["token"]]), db)
            self.assertEqual((await db.get(Color, row["color_id"])).hex_code, "#C8C8C8")
            self.assertEqual(await db.scalar(select(Color.hex_code).join(FilamentColor)), "#C8C8C880")
            self.assertFalse((await admin_module.preview_cleanup(db))["rows"])

    async def test_legacy_bambu_dimensions_and_profile_weights(self):
        first = await self.import_request(spool_payload(
            diameter_mm=5.29462817e-315, spool_width_mm=11.489999771118164,
            filament_length_m=2, primary_rgba="#C8C8C880",
        ))
        self.assertEqual(first.status_code, 201, first.text)
        async with self.sessions() as db:
            spool = await db.get(Spool, first.json()["spool_id"])
            filament = await db.get(Filament, spool.filament_id)
            self.assertEqual(filament.diameter_mm, 1.75)
            self.assertIsNone(filament.spool_width_mm)
            self.assertIsNone(spool.spool_width_mm)
            self.assertIsNone(spool.custom_fields["bambu_filament_length_m"])
            self.assertEqual(spool.custom_fields["bambu_primary_rgba"], "#C8C8C880")
            self.assertEqual((spool.initial_total_weight_g, spool.empty_spool_weight_g,
                              spool.remaining_weight_g), (1250, 250, 1000))
            filament.default_spool_weight_g = 215
            filament.spool_width_mm = 68
            filament.spool_outer_diameter_mm = 200
            filament.spool_material = "Plastic"
            await db.commit()
        second = await self.import_request(spool_payload(
            external_id="BA" * 16, spool_width_mm=2.01, primary_rgba="#C8C8C880",
        ))
        self.assertEqual(second.status_code, 201, second.text)
        async with self.sessions() as db:
            spool = await db.get(Spool, second.json()["spool_id"])
            self.assertEqual((spool.initial_total_weight_g, spool.empty_spool_weight_g,
                              spool.remaining_weight_g), (1215, 215, 1000))
            self.assertEqual((spool.spool_width_mm, spool.spool_outer_diameter_mm,
                              spool.spool_material), (68, 200, "Plastic"))

    async def test_bad_measurements_are_rejected(self):
        for invalid in [dict(diameter_mm=1e-310), dict(weight_g=-1), dict(drying_time_h=169),
                        dict(drying_temperature_c=201), dict(bed_temperature_c=201),
                        dict(nozzle_temperature_min_c=280)]:
            response = await self.import_request(spool_payload(**invalid))
            self.assertEqual(response.status_code, 422, invalid)
        for invalid in [dict(diameter_mm=0.01), dict(bed_min_c=90, bed_max_c=50),
                        dict(remaining_weight_g=1001), dict(empty_spool_weight_g=-1)]:
            response = await self.import_request(openprinttag_payload(**invalid), spool_type="openprinttag")
            self.assertEqual(response.status_code, 422, invalid)

    async def test_openprinttag_without_diameter_requires_known_product(self):
        payload = openprinttag_payload(diameter_mm=None)
        result = await self.import_request(payload, spool_type="openprinttag")
        self.assertEqual(result.status_code, 422, result.text)
        self.assertEqual(result.json()["detail"]["code"], "missing_filament_diameter")
        async with self.sessions() as db:
            for model in (Manufacturer, Color, Filament, Spool):
                self.assertEqual(await db.scalar(select(func.count()).select_from(model)), 0)
        first = await self.import_request(openprinttag_payload(), spool_type="openprinttag")
        payload["external_id"] = "04fd3069-2fca-4913-96d2-e5b3fe3621e7"
        result = await self.import_request(payload, spool_type="openprinttag")
        self.assertEqual(result.status_code, 201, result.text)
        self.assertEqual(result.json()["filament_id"], first.json()["filament_id"])

    async def test_openprinttag_extended_measurements_and_rescan(self):
        payload = openprinttag_payload(
            nominal_weight_g=1000, weight_g=1012, remaining_weight_g=0, empty_spool_weight_g=100,
            minimum_nozzle_mm=0.4, filament_length_m=335, drying_temperature_c=55, drying_time_h=4.5,
            nozzle_temperature_min_c=205, nozzle_temperature_max_c=220, bed_min_c=40, bed_max_c=60,
            secondary_rgba="#00112280", additional_rgba=["#1234ab80"],
        )
        result = await self.import_request(payload, spool_type="openprinttag")
        self.assertEqual(result.status_code, 201, result.text)
        payload["remaining_weight_g"] = 900
        retry = await self.import_request(payload, spool_type="openprinttag")
        self.assertEqual(retry.status_code, 200, retry.text)
        async with self.sessions() as db:
            spool = await db.get(Spool, result.json()["spool_id"])
            filament = await db.get(Filament, spool.filament_id)
            self.assertEqual(filament.raw_material_weight_g, 1000)
            self.assertEqual((spool.initial_total_weight_g, spool.empty_spool_weight_g,
                              spool.remaining_weight_g), (1112, 100, 0))
            self.assertEqual(filament.bed_temp_range_c, {"min": 40, "max": 60})
            self.assertEqual(filament.extruder_temp_range_c, {"min": 205, "max": 220})
            self.assertEqual((filament.drying_temp_c, filament.drying_time_hours), (55, 4.5))
            self.assertEqual(spool.custom_fields["openprinttag_minimum_nozzle_mm"], 0.4)
            self.assertEqual(spool.custom_fields["openprinttag_filament_length_m"], 335)
            self.assertEqual(spool.custom_fields["openprinttag_secondary_rgba"], "#00112280")
            self.assertEqual(spool.custom_fields["openprinttag_additional_rgba"], ["#1234AB80"])
            colors = [await db.get(Color, id_) for id_ in result.json()["color_ids"]]
            self.assertEqual([c.hex_code for c in colors], ["#3D3E3D", "#00112280", "#1234AB80"])

    async def test_bambu_rgba_and_conflicting_tag_alpha(self):
        payload = spool_payload(primary_rgba="#F74E0280", secondary_rgba="#CCFFFF00")
        result = await self.import_request(payload)
        self.assertEqual(result.status_code, 201, result.text)
        self.assertEqual((await self.import_request(payload)).status_code, 200)
        async with self.sessions() as db:
            colors = [await db.get(Color, id_) for id_ in result.json()["color_ids"]]
            self.assertEqual([c.hex_code for c in colors], ["#F74E0280", "#CCFFFF00"])
        for uid in (TRAY_UUID, "BA" * 16):
            conflict = await self.import_request(dict(payload, external_id=uid, primary_rgba="#F74E0240"))
            self.assertEqual(conflict.status_code, 409, conflict.text)

    async def test_legacy_named_rgb_product_keeps_color_and_spool_alpha(self):
        first = await self.import_request(spool_payload(bambu_color_code=None))
        payload = spool_payload(external_id="BA" * 16, bambu_color_code=None, primary_rgba="#C8C8C880")
        second = await self.import_request(payload)
        self.assertEqual(second.status_code, 201, second.text)
        self.assertEqual(second.json()["filament_id"], first.json()["filament_id"])
        self.assertEqual(second.json()["color_ids"], first.json()["color_ids"])
        async with self.sessions() as db:
            color = (await db.scalars(select(Color))).one()
            self.assertEqual(color.hex_code, "#C8C8C8")
            spool = await db.get(Spool, second.json()["spool_id"])
            self.assertEqual(spool.custom_fields["bambu_primary_rgba"], "#C8C8C880")

    async def test_openprinttag_prefers_exact_alpha_then_legacy_rgb(self):
        async with self.sessions() as db:
            maker = Manufacturer(name="Prusament")
            db.add(maker)
            await db.flush()
            ids = []
            for index, code in enumerate(["#3D3E3D", "#3D3E3D40", "#3D3E3D80"]):
                color = Color(name="Black", hex_code=code)
                filament = Filament(manufacturer_id=maker.id, material_type="PETG",
                                    diameter_mm=1.75, designation="Prusa Galaxy Black")
                db.add_all([color, filament])
                await db.flush()
                db.add(FilamentColor(filament_id=filament.id, color_id=color.id, position=1))
                ids.append(filament.id)
            await db.commit()
        first = await self.import_request(openprinttag_payload(primary_rgba="#3D3E3D80"),
                                          spool_type="openprinttag")
        self.assertEqual(first.json()["filament_id"], ids[2])
        payload = openprinttag_payload(external_id="04fd3069-2fca-4913-96d2-e5b3fe3621e7",
                                        primary_rgba="#3D3E3D70")
        second = await self.import_request(payload, spool_type="openprinttag")
        self.assertEqual(second.json()["filament_id"], ids[0])
        conflict = await self.import_request(dict(payload, primary_rgba="#3D3E3D80"), spool_type="openprinttag")
        self.assertEqual(conflict.status_code, 409)

    async def test_explicit_opaque_rgba_library_entry_is_reused(self):
        async with self.sessions() as db:
            color = Color(name="Silver", hex_code="#C8C8C8FF")
            db.add(color)
            await db.commit()
            color_id = color.id
        result = await self.import_request()
        self.assertEqual(result.json()["color_ids"], [color_id])

    async def test_openprinttag_import_is_idempotent(self):
        first = await self.import_request(
            openprinttag_payload(), spool_type="openprinttag"
        )
        second = await self.import_request(
            openprinttag_payload(), spool_type="openprinttag"
        )

        self.assertEqual(first.status_code, 201, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()["status"], "existing")
        self.assertEqual(second.json()["spool_id"], first.json()["spool_id"])
        self.assertEqual(
            first.json()["external_id"],
            f"openprinttag:{OPENPRINTTAG_UUID}",
        )

        async with self.sessions() as db:
            spool = await db.get(Spool, first.json()["spool_id"])
            filament = await db.get(Filament, first.json()["filament_id"])
            manufacturer = await db.get(Manufacturer, first.json()["manufacturer_id"])

        self.assertEqual(manufacturer.name, "Prusament")
        self.assertEqual(filament.material_type, "PETG")
        self.assertEqual(filament.manufacturer_color_name, "Prusa Galaxy Black")
        self.assertEqual(spool.remaining_weight_g, 875)
        self.assertEqual(spool.custom_fields, {"openprinttag_primary_rgba": "#3D3E3DFF"})
        self.assertIsNone(filament.custom_fields)

    async def test_openprinttag_requires_confirmation_for_color_alone(self):
        async with self.sessions() as db:
            manufacturer = Manufacturer(
                name="Prusament", custom_fields={"filamentdb_id": 689}
            )
            color = Color(name="Galaxy Black", hex_code="#3D3E3D")
            db.add_all([manufacturer, color])
            await db.flush()
            filament = Filament(
                manufacturer_id=manufacturer.id,
                designation="Galaxy - Galaxy Black",
                material_type="PETG",
                diameter_mm=1.75,
                manufacturer_color_name="Galaxy Black",
                custom_fields={"filamentdb_id": 2541},
            )
            db.add(filament)
            await db.flush()
            db.add(
                FilamentColor(
                    filament_id=filament.id, color_id=color.id, position=1
                )
            )
            await db.commit()
            filament_id = filament.id

        response = await self.import_request(
            openprinttag_payload(), spool_type="openprinttag"
        )

        self.assertEqual(response.status_code, 409)
        preview = (await self.preview(openprinttag_payload())).json()
        self.assertEqual(preview["status"], "selection_required")
        response = await self.import_request(openprinttag_payload(
            decision=dict(revision=preview["revision"], filament_id=filament_id)), "openprinttag")
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["filament_id"], filament_id)
        async with self.sessions() as db:
            self.assertEqual(
                await db.scalar(select(func.count()).select_from(Filament)), 1
            )
            self.assertEqual(
                await db.scalar(select(func.count()).select_from(Color)), 1
            )

    async def test_openprinttag_requires_selection_for_multiple_color_matches(self):
        async with self.sessions() as db:
            manufacturer = Manufacturer(name="Prusament")
            color = Color(name="Galaxy Black", hex_code="#3D3E3D")
            db.add_all([manufacturer, color])
            await db.flush()
            galaxy = Filament(
                manufacturer_id=manufacturer.id,
                designation="Galaxy - Galaxy Black",
                material_type="PETG",
                diameter_mm=1.75,
                manufacturer_color_name="Galaxy Black",
            )
            other = Filament(
                manufacturer_id=manufacturer.id,
                designation="Special - Anthracite",
                material_type="PETG",
                diameter_mm=1.75,
                manufacturer_color_name="Anthracite",
            )
            db.add_all([galaxy, other])
            await db.flush()
            db.add_all(
                [
                    FilamentColor(
                        filament_id=galaxy.id, color_id=color.id, position=1
                    ),
                    FilamentColor(
                        filament_id=other.id, color_id=color.id, position=1
                    ),
                ]
            )
            await db.commit()
            galaxy_id = galaxy.id

        response = await self.import_request(
            openprinttag_payload(), spool_type="openprinttag"
        )

        self.assertEqual(response.status_code, 409)
        preview = (await self.preview(openprinttag_payload())).json()
        self.assertEqual(preview["status"], "selection_required")
        response = await self.import_request(openprinttag_payload(
            decision=dict(revision=preview["revision"], filament_id=galaxy_id)), "openprinttag")
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["filament_id"], galaxy_id)

    async def test_spool_type_must_match_payload(self):
        bambu_as_openprinttag = await self.import_request(
            spool_payload(), spool_type="openprinttag"
        )
        openprinttag_as_bambu = await self.import_request(
            openprinttag_payload(), spool_type="bambu"
        )
        self.assertEqual(bambu_as_openprinttag.status_code, 422)
        self.assertEqual(openprinttag_as_bambu.status_code, 422)

    async def test_location_id_is_required_and_must_be_positive(self):
        missing_payload = spool_payload()
        del missing_payload["location_id"]

        missing = await self.import_request(missing_payload)
        zero = await self.import_request(spool_payload(location_id=0))

        self.assertEqual(missing.status_code, 422)
        self.assertEqual(zero.status_code, 422)

    async def test_new_spool_is_stored_at_selected_regular_location(self):
        response = await self.import_request()

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["status"], "created")
        async with self.sessions() as db:
            spool = await db.get(Spool, response.json()["spool_id"])
        self.assertEqual(spool.location_id, 1)

    async def test_nonexistent_location_is_rejected_without_inventory_changes(self):
        response = await self.import_request(spool_payload(location_id=999))

        self.assertEqual(response.status_code, 422)
        self.assertEqual(
            response.json()["detail"]["code"], "invalid_storage_location"
        )
        async with self.sessions() as db:
            for model in (
                Manufacturer,
                Color,
                Filament,
                FilamentColor,
                Spool,
                SystemExtraField,
            ):
                self.assertEqual(
                    await db.scalar(select(func.count()).select_from(model)), 0
                )

    async def test_bambulab_identifier_is_rejected_case_insensitively(self):
        async with self.sessions() as db:
            db.add_all(
                [
                    Location(
                        id=2,
                        name="AMS Slot",
                        identifier="bambulab_1_0_0",
                    ),
                    Location(
                        id=3,
                        name="Uppercase AMS Slot",
                        identifier="BAMBuLab_1_0_1",
                    ),
                ]
            )
            await db.commit()

        lower = await self.import_request(spool_payload(location_id=2))
        upper = await self.import_request(spool_payload(location_id=3))

        self.assertEqual(lower.status_code, 422)
        self.assertEqual(upper.status_code, 422)
        self.assertEqual(
            lower.json()["detail"]["code"], "invalid_storage_location"
        )

    async def test_driver_managed_location_is_rejected(self):
        async with self.sessions() as db:
            db.add(
                Location(
                    id=2,
                    name="Driver Slot",
                    identifier="printer-slot",
                    custom_fields={"managed_by": "moonraker_plugin"},
                )
            )
            await db.commit()

        response = await self.import_request(spool_payload(location_id=2))

        self.assertEqual(response.status_code, 422)
        self.assertEqual(
            response.json()["detail"],
            {
                "code": "invalid_storage_location",
                "message": "The selected location is managed by a printer driver",
            },
        )

    async def test_bambu_managed_by_marker_is_rejected(self):
        async with self.sessions() as db:
            db.add(
                Location(
                    id=2,
                    name="Legacy Bambu Slot",
                    identifier="printer-slot",
                    custom_fields={"managed_by": "BambuLab_Plugin"},
                )
            )
            await db.commit()

        response = await self.import_request(spool_payload(location_id=2))

        self.assertEqual(response.status_code, 422)
        self.assertEqual(
            response.json()["detail"]["code"], "invalid_storage_location"
        )

    async def test_repeat_import_does_not_move_existing_spool(self):
        first = await self.import_request()
        async with self.sessions() as db:
            db.add(
                Location(
                    id=2,
                    name="Shelf B",
                    identifier="shelf-b",
                )
            )
            await db.commit()

        second = await self.import_request(spool_payload(location_id=2))

        self.assertEqual(second.status_code, 200)
        self.assertIn(second.json()["status"], {"existing", "updated"})
        self.assertEqual(second.json()["spool_id"], first.json()["spool_id"])
        async with self.sessions() as db:
            spool = await db.get(Spool, first.json()["spool_id"])
        self.assertEqual(spool.location_id, 1)

    async def test_device_endpoint_moves_spool_and_records_attributed_event(self):
        imported = await self.import_request()
        async with self.sessions() as db:
            db.add(Location(id=2, name="Shelf B", identifier="shelf-b"))
            await db.commit()

        with patch.object(
            service_module.event_bus, "publish", new_callable=AsyncMock
        ) as publish:
            response = await self.move_request(imported.json()["spool_id"], 2)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "status": "moved",
                "spool_id": imported.json()["spool_id"],
                "location_id": 2,
                "location_name": "Shelf B",
            },
        )
        publish.assert_awaited_once_with({"event": "spools_changed"})

        async with self.sessions() as db:
            spool = await db.get(Spool, imported.json()["spool_id"])
            events = list(
                (
                    await db.execute(
                        select(SpoolEvent).where(
                            SpoolEvent.spool_id == imported.json()["spool_id"]
                        )
                    )
                ).scalars()
            )
        self.assertEqual(spool.location_id, 2)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, "move_location")
        self.assertEqual(events[0].from_location_id, 1)
        self.assertEqual(events[0].to_location_id, 2)
        self.assertEqual(events[0].device_id, 1)
        self.assertIsNone(events[0].user_id)
        self.assertEqual(events[0].source, "filascan")

    async def test_move_rejects_ams_and_other_driver_managed_locations(self):
        imported = await self.import_request()
        async with self.sessions() as db:
            db.add_all(
                [
                    Location(
                        id=2,
                        name="AMS Slot",
                        identifier="BAMBuLab_1_0_0",
                    ),
                    Location(
                        id=3,
                        name="Moonraker Toolhead",
                        identifier="toolhead",
                        custom_fields={"managed_by": "moonraker_plugin"},
                    ),
                ]
            )
            await db.commit()

        ams = await self.move_request(imported.json()["spool_id"], 2)
        driver = await self.move_request(imported.json()["spool_id"], 3)

        self.assertEqual(ams.status_code, 422)
        self.assertEqual(driver.status_code, 422)
        self.assertEqual(
            ams.json()["detail"]["code"], "invalid_storage_location"
        )
        self.assertEqual(
            driver.json()["detail"]["code"], "invalid_storage_location"
        )
        async with self.sessions() as db:
            spool = await db.get(Spool, imported.json()["spool_id"])
            event_count = await db.scalar(
                select(func.count()).select_from(SpoolEvent)
            )
        self.assertEqual(spool.location_id, 1)
        self.assertEqual(event_count, 0)

    async def test_move_to_current_location_is_success_without_duplicate_event(self):
        imported = await self.import_request()

        with patch.object(
            service_module.event_bus, "publish", new_callable=AsyncMock
        ) as publish:
            response = await self.move_request(imported.json()["spool_id"], 1)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "moved")
        self.assertEqual(response.json()["location_name"], "Shelf A")
        publish.assert_not_awaited()
        async with self.sessions() as db:
            event_count = await db.scalar(
                select(func.count()).select_from(SpoolEvent)
            )
        self.assertEqual(event_count, 0)

    async def test_move_returns_404_for_unknown_spool_or_location(self):
        imported = await self.import_request()

        unknown_spool = await self.move_request(999, 1)
        unknown_location = await self.move_request(
            imported.json()["spool_id"], 999
        )

        self.assertEqual(unknown_spool.status_code, 404)
        self.assertEqual(unknown_location.status_code, 404)
        self.assertEqual(
            unknown_spool.json()["detail"]["code"], "spool_not_found"
        )
        self.assertEqual(
            unknown_location.json()["detail"]["code"],
            "storage_location_not_found",
        )

    async def test_archive_changes_status_and_records_attributed_event(self):
        imported = await self.import_request()

        with patch.object(
            service_module.event_bus, "publish", new_callable=AsyncMock
        ) as publish:
            response = await self.archive_request(imported.json()["spool_id"])

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "status": "archived",
                "spool_id": imported.json()["spool_id"],
            },
        )
        publish.assert_awaited_once_with({"event": "spools_changed"})

        async with self.sessions() as db:
            spool = await db.get(Spool, imported.json()["spool_id"])
            archived_status = (
                await db.execute(
                    select(SpoolStatus).where(SpoolStatus.key == "archived")
                )
            ).scalar_one()
            events = list(
                (
                    await db.execute(
                        select(SpoolEvent).where(
                            SpoolEvent.spool_id == imported.json()["spool_id"]
                        )
                    )
                ).scalars()
            )
        self.assertEqual(spool.status_id, archived_status.id)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, "archived")
        self.assertEqual(events[0].device_id, 1)
        self.assertIsNone(events[0].user_id)
        self.assertEqual(events[0].source, "filascan")
        self.assertEqual(events[0].to_status_id, archived_status.id)

    async def test_archive_is_idempotent_without_duplicate_event_or_publication(self):
        imported = await self.import_request()
        first = await self.archive_request(imported.json()["spool_id"])

        with patch.object(
            service_module.event_bus, "publish", new_callable=AsyncMock
        ) as publish:
            second = await self.archive_request(imported.json()["spool_id"])

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["status"], "archived")
        publish.assert_not_awaited()
        async with self.sessions() as db:
            event_count = await db.scalar(
                select(func.count()).select_from(SpoolEvent)
            )
        self.assertEqual(event_count, 1)

    async def test_archive_rejects_unknown_spool_and_nonempty_body(self):
        unknown = await self.archive_request(999)
        unexpected_body = await self.archive_request(999, {"force": True})

        self.assertEqual(unknown.status_code, 404)
        self.assertEqual(
            unknown.json()["detail"]["code"], "spool_not_found"
        )
        self.assertEqual(unexpected_body.status_code, 422)

    async def test_reimport_restores_archived_spool_without_duplicate_or_move(self):
        imported = await self.import_request()
        spool_id = imported.json()["spool_id"]
        archived = await self.archive_request(spool_id)
        self.assertEqual(archived.status_code, 200)

        async with self.sessions() as db:
            db.add(Location(id=2, name="Shelf B", identifier="shelf-b"))
            await db.commit()

        restored = await self.import_request(spool_payload(location_id=2))

        self.assertEqual(restored.status_code, 200)
        self.assertEqual(restored.json()["status"], "updated")
        self.assertEqual(restored.json()["spool_id"], spool_id)
        async with self.sessions() as db:
            spool = await db.get(Spool, spool_id)
            status_row = await db.get(SpoolStatus, spool.status_id)
            spool_count = await db.scalar(select(func.count()).select_from(Spool))
            events = list(
                (
                    await db.execute(
                        select(SpoolEvent)
                        .where(SpoolEvent.spool_id == spool_id)
                        .order_by(SpoolEvent.id)
                    )
                ).scalars()
            )
        self.assertEqual(spool_count, 1)
        self.assertEqual(spool.location_id, 1)
        self.assertEqual(status_row.key, "new")
        self.assertEqual([item.event_type for item in events], ["archived", "new"])
        self.assertEqual(events[-1].device_id, 1)
        self.assertEqual(events[-1].source, "filascan")

    async def test_lowercase_tray_uuid_is_normalized_and_optional_zeroes_are_unknown(self):
        response = await self.import_request(
            spool_payload(
                external_id=TRAY_UUID.lower(),
                drying_temperature_c=0,
                drying_time_h=0,
                bed_temperature_c=0,
                nozzle_temperature_min_c=0,
                nozzle_temperature_max_c=0,
                spool_width_mm=0,
                filament_length_m=0,
            )
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["external_id"], f"bambulab:{TRAY_UUID}")
        async with self.sessions() as db:
            spool = await db.get(Spool, response.json()["spool_id"])
            filament = await db.get(Filament, response.json()["filament_id"])
        self.assertIsNone(spool.spool_width_mm)
        self.assertIsNone(spool.custom_fields["bambu_filament_length_m"])
        self.assertIsNone(
            filament.custom_fields["bambu_nozzle_temperature_min_c"]
        )

    @unittest.skipUnless(
        hasattr(Filament, "extruder_temp_range_c"), "requires native temperatures"
    )
    async def test_bambu_import_populates_native_filament_temperatures(self):
        imported = await self.import_request(
            spool_payload(
                nozzle_temperature_min_c=210,
                nozzle_temperature_max_c=230,
                bed_temperature_c=55,
                drying_temperature_c=50,
                drying_time_h=6,
            )
        )
        self.assertEqual(imported.status_code, 201, imported.text)

        response = await self.client.get(
            f"/api/v1/filaments/{imported.json()['filament_id']}",
            headers=self.device_header(),
        )
        self.assertEqual(response.status_code, 200, response.text)
        filament = response.json()
        self.assertEqual(filament["extruder_temp_range_c"], {"min": 210, "max": 230})
        self.assertEqual(filament["bed_temp_range_c"], {"min": 55, "max": 55})
        self.assertEqual(filament["drying_temp_c"], 50)
        self.assertEqual(filament["drying_time_hours"], 6)

    @unittest.skipUnless(
        hasattr(Filament, "extruder_temp_range_c"), "requires native temperatures"
    )
    async def test_rescan_fills_only_blank_native_temperatures_on_legacy_filament(self):
        imported = await self.import_request()
        self.assertEqual(imported.status_code, 201, imported.text)
        spool_id = imported.json()["spool_id"]
        filament_id = imported.json()["filament_id"]
        async with self.sessions() as db:
            filament = await db.get(Filament, filament_id)
            filament.extruder_temp_range_c = {"min": 205, "max": None}
            filament.bed_temp_range_c = None
            filament.drying_temp_c = 45
            filament.drying_time_hours = None
            await db.commit()

        rescanned = await self.import_request()
        self.assertEqual(rescanned.status_code, 200, rescanned.text)
        self.assertEqual(rescanned.json()["status"], "updated")
        self.assertEqual(rescanned.json()["spool_id"], spool_id)
        self.assertEqual(rescanned.json()["filament_id"], filament_id)

        async with self.sessions() as db:
            filament = await db.get(Filament, filament_id)
            self.assertEqual(filament.extruder_temp_range_c, {"min": 205, "max": None})
            self.assertEqual(filament.bed_temp_range_c, {"min": 55, "max": 55})
            self.assertEqual(filament.drying_temp_c, 45)
            self.assertEqual(filament.drying_time_hours, 8)
            self.assertEqual(await db.scalar(select(func.count()).select_from(Filament)), 1)
            self.assertEqual(await db.scalar(select(func.count()).select_from(Spool)), 1)

        repeated = await self.import_request()
        self.assertEqual(repeated.status_code, 200, repeated.text)
        self.assertEqual(repeated.json()["status"], "existing")

    @unittest.skipUnless(
        hasattr(Filament, "extruder_temp_range_c"), "requires native temperatures"
    )
    async def test_rescan_preserves_native_temperatures_set_after_it_reads_the_filament(self):
        imported = await self.import_request()
        self.assertEqual(imported.status_code, 201, imported.text)
        filament_id = imported.json()["filament_id"]
        async with self.sessions() as db:
            filament = await db.get(Filament, filament_id)
            filament.extruder_temp_range_c = None
            filament.bed_temp_range_c = None
            filament.drying_temp_c = None
            filament.drying_time_hours = None
            await db.commit()

        load_spool = service_module._load_spool

        async def load_spool_before_edit(*args):
            spool = await load_spool(*args)
            async with self.sessions() as db:
                filament = await db.get(Filament, filament_id)
                filament.extruder_temp_range_c = {"min": 205, "max": None}
                filament.drying_temp_c = 45
                await db.commit()
            return spool

        with patch.object(service_module, "_load_spool", load_spool_before_edit):
            rescanned = await self.import_request()

        self.assertEqual(rescanned.status_code, 200, rescanned.text)
        self.assertEqual(rescanned.json()["status"], "updated")
        async with self.sessions() as db:
            filament = await db.get(Filament, filament_id)
        self.assertEqual(filament.extruder_temp_range_c, {"min": 205, "max": None})
        self.assertEqual(filament.bed_temp_range_c, {"min": 55, "max": 55})
        self.assertEqual(filament.drying_temp_c, 45)
        self.assertEqual(filament.drying_time_hours, 8)

    @unittest.skipUnless(
        hasattr(Filament, "extruder_temp_range_c"), "requires native temperatures"
    )
    async def test_bambu_import_preserves_partial_nozzle_range_and_missing_temperatures(self):
        for index, (minimum, maximum, expected) in enumerate(
            [
                (215, None, {"min": 215, "max": None}),
                (None, 240, {"min": None, "max": 240}),
                (None, None, None),
            ],
            start=1,
        ):
            with self.subTest(minimum=minimum, maximum=maximum):
                imported = await self.import_request(
                    spool_payload(
                        external_id=f"{index:032x}",
                        color_name=f"Test color {index}",
                        primary_rgba=f"#{index*60:02X}{index*60:02X}00FF", variant_id=f"A06-D{index}",
                        bambu_color_code=None,
                        nozzle_temperature_min_c=minimum,
                        nozzle_temperature_max_c=maximum,
                        bed_temperature_c=None,
                        drying_temperature_c=None,
                        drying_time_h=None,
                    )
                )
                self.assertEqual(imported.status_code, 201, imported.text)
                async with self.sessions() as db:
                    filament = await db.get(Filament, imported.json()["filament_id"])
                self.assertEqual(filament.extruder_temp_range_c, expected)
                self.assertIsNone(filament.bed_temp_range_c)
                self.assertIsNone(filament.drying_temp_c)
                self.assertIsNone(filament.drying_time_hours)

    @unittest.skipUnless(
        hasattr(Filament, "extruder_temp_range_c"), "requires native temperatures"
    )
    async def test_new_spool_preserves_native_temperatures_on_matching_filament_without_catalog_code(self):
        first = await self.import_request(
            spool_payload(bambu_color_code=None, bed_temperature_c=None)
        )
        self.assertEqual(first.status_code, 201, first.text)

        second = await self.import_request(
            spool_payload(bambu_color_code=None, external_id="A" * 32)
        )
        self.assertEqual(second.status_code, 201, second.text)
        self.assertNotEqual(second.json()["spool_id"], first.json()["spool_id"])
        self.assertEqual(second.json()["filament_id"], first.json()["filament_id"])
        async with self.sessions() as db:
            filament = await db.get(Filament, second.json()["filament_id"])
        self.assertIsNone(filament.bed_temp_range_c)

    async def test_first_import_creates_inventory_and_repeat_is_idempotent(self):
        first = await self.import_request()
        second = await self.import_request()

        self.assertEqual(first.status_code, 201)
        self.assertEqual(first.json()["status"], "created")
        self.assertEqual(first.json()["external_id"], f"bambulab:{TRAY_UUID}")
        self.assertEqual(first.json()["tray_uuid"], TRAY_UUID)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["status"], "existing")
        self.assertEqual(second.json()["spool_id"], first.json()["spool_id"])

        async with self.sessions() as db:
            counts = {
                "manufacturers": await db.scalar(
                    select(func.count()).select_from(Manufacturer)
                ),
                "colors": await db.scalar(select(func.count()).select_from(Color)),
                "filaments": await db.scalar(
                    select(func.count()).select_from(Filament)
                ),
                "spools": await db.scalar(select(func.count()).select_from(Spool)),
            }
            spool = (await db.execute(select(Spool))).scalar_one()
            filament = (await db.execute(select(Filament))).scalar_one()
            color = (await db.execute(select(Color))).scalar_one()
            extra_fields = list(
                (
                    await db.execute(
                        select(SystemExtraField).order_by(
                            SystemExtraField.target_type,
                            SystemExtraField.key,
                        )
                    )
                ).scalars()
            )
        self.assertEqual(
            counts,
            {"manufacturers": 1, "colors": 1, "filaments": 1, "spools": 1},
        )
        self.assertEqual(spool.external_id, f"bambulab:{TRAY_UUID}")
        self.assertIsNone(spool.rfid_uid)
        self.assertEqual(
            spool.custom_fields,
            {
                "bambu_primary_rgba": "#C8C8C8FF",
                "bambu_secondary_rgba": None,
                "bambu_filament_length_m": 330.0,
                "bambu_production_date": "2025_03_15_09_34",
            },
        )
        self.assertEqual(filament.custom_fields["article_number"], "13109")
        self.assertEqual(filament.custom_fields["bambu_material_id"], "GFA06")
        self.assertEqual(filament.custom_fields["bambu_variant_id"], "A06-D1")
        self.assertEqual(filament.custom_fields["bambu_nozzle_temperature_min_c"], 190)
        self.assertEqual(filament.custom_fields["bambu_nozzle_temperature_max_c"], 240)
        self.assertEqual(filament.custom_fields["bambu_bed_temperature_c"], 55)
        self.assertEqual(filament.custom_fields["bambu_drying_temperature_c"], 55)
        self.assertEqual(filament.custom_fields["bambu_drying_time_h"], 8)
        self.assertEqual(
            filament.custom_fields["filament_image_url"],
            "https://store.bblcdn.eu/example.png",
        )
        self.assertEqual(
            filament.custom_fields["filament_image_provider"], "bambulab"
        )
        self.assertIsNone(filament.shop_url)
        for redundant_key in (
            "bambu_color_code",
            "bambu_product_code",
            "bambu_primary_rgba",
            "bambu_secondary_rgba",
        ):
            self.assertNotIn(redundant_key, filament.custom_fields)
        self.assertEqual(color.name, "Silver")
        self.assertIsNone(color.custom_fields)
        definitions = {
            (field.target_type, field.key): field for field in extra_fields
        }
        self.assertEqual(
            definitions[("filament", "article_number")].label,
            "Bambu Color Code (Article Number)",
        )
        self.assertEqual(
            set(definitions),
            {
                (target_type, key)
                for target_type, key, _label, _field_type, _config
                in service_module.EXTRA_FIELD_DEFINITIONS
            },
        )

    async def test_extra_field_migration_removes_only_obsolete_owned_definitions(self):
        first = await self.import_request()
        self.assertEqual(first.status_code, 201)

        async with self.sessions() as db:
            current = list((await db.execute(select(SystemExtraField))).scalars())
            for field in current:
                await db.delete(field)
            await db.flush()
            db.add_all(
                [
                    SystemExtraField(
                        target_type="spool",
                        key="bambu_tray_uuid",
                        label="Bambu Tray UUID",
                        field_type="text",
                        source="spool_scanner_plugin",
                    ),
                    SystemExtraField(
                        target_type="filament",
                        key="article_number",
                        label="Manufacturer Article Number",
                        field_type="text",
                        source="bambulab",
                    ),
                ]
            )
            await db.commit()

        response = await self.import_request()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "existing")

        async with self.sessions() as db:
            fields = list(
                (
                    await db.execute(
                        select(SystemExtraField).order_by(
                            SystemExtraField.target_type,
                            SystemExtraField.key,
                        )
                    )
                ).scalars()
            )
        self.assertEqual(
            {(field.target_type, field.key, field.source) for field in fields},
            {
                ("filament", "article_number", "bambulab"),
                *{
                    (target_type, key, "spool_scanner_plugin")
                    for target_type, key, _label, _field_type, _config
                    in service_module.EXTRA_FIELD_DEFINITIONS
                    if (target_type, key) != ("filament", "article_number")
                },
            },
        )
        self.assertEqual(fields[0].label, "Manufacturer Article Number")

    async def test_reuses_existing_filamentdb_product_by_bambu_color_code(self):
        async with self.sessions() as db:
            manufacturer = Manufacturer(name="Bambu Lab")
            color = Color(name="Grass Green", hex_code="#61C680")
            db.add_all([manufacturer, color])
            await db.flush()
            catalog = Filament(
                manufacturer_id=manufacturer.id,
                designation="Matte - Grass Green",
                manufacturer_color_name="Grass Green",
                material_type="PLA",
                material_subgroup="matte",
                diameter_mm=1.75,
                custom_fields={"filamentdb_id": 149, "article_number": "11500"},
            )
            db.add(catalog)
            await db.flush()
            db.add(
                FilamentColor(
                    filament_id=catalog.id, color_id=color.id, position=1
                )
            )
            await db.commit()
            catalog_id = catalog.id
            color_id = color.id

        response = await self.import_request(
            spool_payload(
                material_id="GFA01",
                variant_id="A01-G1",
                detailed_filament_type="PLA Matte",
                official_material_name="Bambu PLA Matte",
                color_name="Grass Green",
                bambu_color_code="11500",
                primary_rgba="#61C680FF",
            )
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["filament_id"], catalog_id)
        self.assertEqual(response.json()["color_ids"], [color_id])
        async with self.sessions() as db:
            self.assertEqual(
                await db.scalar(select(func.count()).select_from(Filament)), 1
            )
            self.assertEqual(await db.scalar(select(func.count()).select_from(Color)), 1)
            enriched = await db.get(Filament, catalog_id)
        self.assertEqual(enriched.custom_fields["filamentdb_id"], 149)
        if hasattr(Filament, "extruder_temp_range_c"):
            self.assertIsNone(enriched.extruder_temp_range_c)
        self.assertEqual(enriched.custom_fields["article_number"], "11500")
        self.assertNotIn("bambu_color_code", enriched.custom_fields)
        self.assertNotIn("bambu_material_id", enriched.custom_fields)

    async def test_legacy_image_in_shop_url_moves_to_shared_image_metadata(self):
        payload = spool_payload(product_image_url=None)
        first = await self.import_request(payload)
        image_url = "https://store.bblcdn.eu/example.png"
        async with self.sessions() as db:
            filament = await db.get(Filament, first.json()["filament_id"])
            filament.shop_url = image_url
            fields = dict(filament.custom_fields or {})
            fields.pop("filament_image_url", None)
            fields.pop("filament_image_provider", None)
            filament.custom_fields = fields
            await db.commit()

        second = await self.import_request(
            spool_payload(product_image_url=image_url)
        )

        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["status"], "updated")
        async with self.sessions() as db:
            filament = await db.get(Filament, first.json()["filament_id"])
        self.assertIsNone(filament.shop_url)
        self.assertEqual(filament.custom_fields["filament_image_url"], image_url)
        self.assertEqual(
            filament.custom_fields["filament_image_provider"], "bambulab"
        )

    async def test_unknown_pla_pure_uses_filamentdb_style_fallback(self):
        response = await self.import_request(
            spool_payload(
                material_id="GFA19",
                variant_id="A19-W00",
                detailed_filament_type="PLA Pure",
                official_material_name="Bambu PLA Pure",
                color_name="Pure White",
                bambu_color_code="17100",
                primary_rgba="#FFFFFFFF",
                product_image_url=None,
            )
        )

        self.assertEqual(response.status_code, 201)
        async with self.sessions() as db:
            filament = await db.get(Filament, response.json()["filament_id"])
        self.assertEqual(filament.designation, "Pure - Pure White (17100)")
        self.assertEqual(filament.manufacturer_color_name, "Pure White (17100)")
        self.assertEqual(filament.material_subgroup, "pure")
        self.assertIsNone(filament.shop_url)
        self.assertEqual(filament.custom_fields["article_number"], "17100")
        self.assertNotIn("bambu_product_code", filament.custom_fields)

        async with self.sessions() as db:
            spool = await db.get(Spool, response.json()["spool_id"])
        self.assertNotIn("bambu_product_code", spool.custom_fields)

    async def test_repeat_scan_migrates_exact_legacy_fallback_name(self):
        payload = spool_payload(
            material_id="GFA19",
            variant_id="A19-W00",
            detailed_filament_type="PLA Pure",
            official_material_name="Bambu PLA Pure",
            color_name="Pure White",
            bambu_color_code="17100",
            primary_rgba="#FFFFFFFF",
            product_image_url=None,
        )
        first = await self.import_request(payload)
        async with self.sessions() as db:
            filament = await db.get(Filament, first.json()["filament_id"])
            filament.designation = (
                "Bambu PLA Pure · Pure White [GFA19-A19-W00]"
            )
            filament.manufacturer_color_name = "Pure White"
            filament.material_subgroup = "Bambu PLA Pure"
            await db.commit()

        second = await self.import_request(payload)

        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["status"], "updated")
        async with self.sessions() as db:
            filament = await db.get(Filament, first.json()["filament_id"])
        self.assertEqual(filament.designation, "Pure - Pure White (17100)")
        self.assertEqual(filament.manufacturer_color_name, "Pure White (17100)")
        self.assertEqual(filament.material_subgroup, "pure")

    async def test_repeat_scan_migrates_legacy_name_after_material_label_changes(self):
        original = spool_payload(
            material_id="GFA19",
            variant_id="A19-W00",
            detailed_filament_type="PLA Pure",
            official_material_name="PLA Pure",
            color_name="Pure White",
            bambu_color_code="17100",
            primary_rgba="#FFFFFFFF",
            product_image_url=None,
        )
        first = await self.import_request(original)
        async with self.sessions() as db:
            filament = await db.get(Filament, first.json()["filament_id"])
            filament.designation = "PLA Pure · Pure White [GFA19-A19-W00]"
            filament.manufacturer_color_name = "Pure White"
            filament.material_subgroup = "PLA Pure"
            await db.commit()

        changed_label = dict(original, official_material_name="Bambu PLA Pure")
        second = await self.import_request(changed_label)

        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["status"], "updated")
        async with self.sessions() as db:
            filament = await db.get(Filament, first.json()["filament_id"])
        self.assertEqual(filament.designation, "Pure - Pure White (17100)")
        self.assertEqual(filament.manufacturer_color_name, "Pure White (17100)")
        self.assertEqual(filament.material_subgroup, "pure")

    async def test_repeat_scan_does_not_rename_a_custom_filament_name(self):
        payload = spool_payload(
            material_id="GFA19",
            variant_id="A19-W00",
            detailed_filament_type="PLA Pure",
            official_material_name="Bambu PLA Pure",
            color_name="Pure White",
            bambu_color_code="17100",
            primary_rgba="#FFFFFFFF",
            product_image_url=None,
        )
        first = await self.import_request(payload)
        async with self.sessions() as db:
            filament = await db.get(Filament, first.json()["filament_id"])
            filament.designation = "My AMS White"
            await db.commit()

        second = await self.import_request(payload)

        self.assertEqual(second.status_code, 200)
        async with self.sessions() as db:
            filament = await db.get(Filament, first.json()["filament_id"])
        self.assertEqual(filament.designation, "My AMS White")

    async def test_duplicate_filamentdb_rows_with_same_code_require_selection(self):
        async with self.sessions() as db:
            manufacturer = Manufacturer(name="Bambu Lab")
            color = Color(name="Silver (13109)", hex_code="#C8C8C8")
            db.add_all([manufacturer, color])
            await db.flush()
            duplicate = Filament(
                manufacturer_id=manufacturer.id,
                designation="Silk Plus - Silver (13109)",
                manufacturer_color_name="Silver (13109)",
                material_type="PLA",
                diameter_mm=1.75,
                custom_fields={"filamentdb_id": 22174},
            )
            canonical = Filament(
                manufacturer_id=manufacturer.id,
                designation="Silk Plus - Silver (13109)",
                manufacturer_color_name="Silver (13109)",
                material_type="PLA",
                diameter_mm=1.75,
                custom_fields={"filamentdb_id": 2850},
            )
            db.add_all([duplicate, canonical])
            await db.flush()
            db.add_all(
                [
                    FilamentColor(
                        filament_id=filament.id,
                        color_id=color.id,
                        position=1,
                    )
                    for filament in (duplicate, canonical)
                ]
            )
            await db.commit()
            canonical_id = canonical.id

        response = await self.import_request()

        self.assertEqual(response.status_code, 409)
        preview = (await self.preview(spool_payload())).json()
        self.assertEqual(preview["status"], "selection_required")
        self.assertEqual({c["filament_id"] for c in preview["candidates"]}, {canonical_id, duplicate.id})

    async def test_same_code_in_different_material_type_is_not_reused(self):
        async with self.sessions() as db:
            manufacturer = Manufacturer(name="Bambu Lab")
            color = Color(name="Silver (13109)", hex_code="#C8C8C8")
            db.add_all([manufacturer, color])
            await db.flush()
            incompatible = Filament(
                manufacturer_id=manufacturer.id,
                designation="ABS Silver (13109)",
                manufacturer_color_name="Silver (13109)",
                material_type="ABS",
                diameter_mm=1.75,
                custom_fields={"filamentdb_id": 999},
            )
            db.add(incompatible)
            await db.flush()
            db.add(
                FilamentColor(
                    filament_id=incompatible.id, color_id=color.id, position=1
                )
            )
            await db.commit()
            incompatible_id = incompatible.id

        response = await self.import_request()

        self.assertEqual(response.status_code, 201)
        self.assertNotEqual(response.json()["filament_id"], incompatible_id)
        async with self.sessions() as db:
            self.assertEqual(
                await db.scalar(select(func.count()).select_from(Filament)), 2
            )

    async def test_repeat_scan_keeps_original_filament(self):
        first = await self.import_request()
        generated_id = first.json()["filament_id"]
        async with self.sessions() as db:
            generated = await db.get(Filament, generated_id)
            manufacturer = await db.get(Manufacturer, generated.manufacturer_id)
            color = Color(name="Silver (13109)", hex_code="#C8C8C8")
            db.add(color)
            await db.flush()
            catalog = Filament(
                manufacturer_id=manufacturer.id,
                designation="Silk Plus - Silver (13109)",
                manufacturer_color_name="Silver (13109)",
                material_type="PLA",
                diameter_mm=1.75,
                custom_fields={"filamentdb_id": 2850},
            )
            db.add(catalog)
            await db.flush()
            db.add(
                FilamentColor(
                    filament_id=catalog.id, color_id=color.id, position=1
                )
            )
            await db.commit()
            catalog_id = catalog.id

        second = await self.import_request()

        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["status"], "existing")
        self.assertNotEqual(second.json()["filament_id"], catalog_id)
        async with self.sessions() as db:
            spool = await db.get(Spool, first.json()["spool_id"])
        self.assertEqual(spool.filament_id, first.json()["filament_id"])

    async def test_existing_spool_is_enriched_without_overwriting_weight(self):
        first = await self.import_request()
        async with self.sessions() as db:
            spool = await db.get(Spool, first.json()["spool_id"])
            spool.remaining_weight_g = 412
            spool.custom_fields = {
                "user_note": "keep",
                "article_number": "13109",
            }
            filament = await db.get(Filament, spool.filament_id)
            filament.custom_fields = None
            await db.commit()

        response = await self.import_request()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "updated")
        async with self.sessions() as db:
            spool = await db.get(Spool, first.json()["spool_id"])
            filament = await db.get(Filament, spool.filament_id)
        self.assertEqual(spool.remaining_weight_g, 412)
        self.assertEqual(spool.custom_fields["user_note"], "keep")
        self.assertEqual(spool.custom_fields["article_number"], "13109")
        self.assertNotIn("bambu_material_id", spool.custom_fields)
        self.assertIsNone(filament.custom_fields)

    async def test_incompatible_existing_identity_returns_409(self):
        await self.import_request()
        response = await self.import_request(
            spool_payload(variant_id="A06-DIFFERENT")
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "spool_identity_conflict")

    async def test_external_id_cannot_claim_unrelated_existing_spool(self):
        first = await self.import_request()
        async with self.sessions() as db:
            spool = await db.get(Spool, first.json()["spool_id"])
            filament = await db.get(Filament, spool.filament_id)
            filament.material_type = "ABS"
            filament.custom_fields = None
            spool.custom_fields = None
            await db.commit()

        response = await self.import_request()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "spool_identity_conflict")

    async def test_broad_pla_type_does_not_collapse_variants_or_named_colors(self):
        first = await self.import_request()
        payload = spool_payload(
                external_id="85F131573411401CA37A26A27631E21B",
                material_id="GFA01",
                variant_id="A01-K1",
                official_material_name="Bambu PLA Matte",
                detailed_filament_type="PLA Matte",
                color_name="Charcoal",
                primary_rgba="#C8C8C8FF",
                bambu_color_code="11101",
            )
        review = (await self.preview(payload)).json()
        self.assertEqual(review["status"], "selection_required")
        second = await self.import_request(dict(payload, decision=dict(revision=review["revision"], create=True)))
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        self.assertNotEqual(first.json()["filament_id"], second.json()["filament_id"])
        async with self.sessions() as db:
            self.assertEqual(
                await db.scalar(select(func.count()).select_from(Filament)), 2
            )
            self.assertEqual(await db.scalar(select(func.count()).select_from(Color)), 2)

    async def test_multicolor_preserves_primary_secondary_order(self):
        response = await self.import_request(
            spool_payload(secondary_rgba="#FF0000FF")
        )
        self.assertEqual(response.status_code, 201)
        color_ids = response.json()["color_ids"]
        self.assertEqual(len(color_ids), 2)
        async with self.sessions() as db:
            filament_id = response.json()["filament_id"]
            associations = list(
                (
                    await db.execute(
                        select(FilamentColor)
                        .where(FilamentColor.filament_id == filament_id)
                        .order_by(FilamentColor.position)
                    )
                ).scalars()
            )
        self.assertEqual([item.color_id for item in associations], color_ids)
        self.assertEqual([item.position for item in associations], [1, 2])

    async def test_concurrent_identical_requests_create_at_most_one_spool(self):
        first, second = await asyncio.gather(
            self.import_request(), self.import_request()
        )
        self.assertEqual({first.status_code, second.status_code}, {200, 201})
        self.assertEqual(first.json()["spool_id"], second.json()["spool_id"])
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Spool)), 1)
            self.assertEqual(
                await db.scalar(select(func.count()).select_from(Filament)), 1
            )

    async def test_failure_rolls_back_every_inventory_record(self):
        with patch.object(
            service_module,
            "_create_spool_record",
            side_effect=RuntimeError("simulated database failure"),
        ):
            response = await self.import_request()
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json()["detail"]["code"], "import_failed")

        async with self.sessions() as db:
            for model in (
                Manufacturer,
                Color,
                Filament,
                FilamentColor,
                Spool,
                SystemExtraField,
            ):
                self.assertEqual(
                    await db.scalar(select(func.count()).select_from(model)), 0
                )

    async def test_physical_tag_uid_is_rejected_not_logged_or_stored(self):
        physical_uid = "6BEBCDFE"
        with self.assertLogs(level=logging.INFO) as captured:
            response = await self.import_request(
                spool_payload(tag_uid=physical_uid)
            )
            logging.getLogger("spool_scanner_plugin").info("validation completed")
        self.assertEqual(response.status_code, 422)
        self.assertNotIn(physical_uid, "\n".join(captured.output))

        async with self.sessions() as db:
            stored = []
            for model in (Manufacturer, Color, Filament, Spool):
                items = list((await db.execute(select(model))).scalars())
                stored.extend(getattr(item, "custom_fields", None) for item in items)
        self.assertNotIn(physical_uid, json.dumps(stored))


class PluginPackageTests(unittest.TestCase):
    def test_manifest_registers_visible_configuration_page(self):
        plugin_dir = Path(__file__).resolve().parents[1] / "spool_scanner_plugin"
        manifest = json.loads((plugin_dir / "plugin.json").read_text())
        self.assertEqual(manifest["plugin_key"], "spool_scanner_plugin")
        self.assertEqual(plugin_dir.name, manifest["plugin_key"])
        self.assertEqual(service_module.PLUGIN_KEY, manifest["plugin_key"])
        self.assertEqual(state_module.STATE_FILE.stem, manifest["plugin_key"])
        self.assertEqual(manifest["name"], "Spool Scanner")
        self.assertEqual(manifest["version"], "1.0.0")
        self.assertEqual(
            manifest["homepage"], "https://github.com/MasonVX/spool-scanner-plugin"
        )
        self.assertEqual(manifest["license"], "MIT")
        self.assertEqual(manifest["page_url"], "/plugin-page/spool_scanner_plugin")
        self.assertTrue(manifest["show_in_nav"])
        self.assertTrue(manifest["capabilities"]["location_selection"])
        self.assertTrue(manifest["capabilities"]["location_management"])
        self.assertTrue(manifest["capabilities"]["spool_archiving"])
        self.assertTrue(manifest["capabilities"]["native_rfid_tag_binding"])
        self.assertTrue((plugin_dir / "page.html").is_file())

    def test_configuration_page_uses_standalone_layout_and_user_language(self):
        plugin_dir = Path(__file__).resolve().parents[1] / "spool_scanner_plugin"
        page = (plugin_dir / "page.html").read_text()

        self.assertIn('class="page-shell"', page)
        self.assertIn('class="topbar"', page)
        self.assertNotIn('class="language-switch"', page)
        self.assertNotIn('class="fm-sidebar"', page)
        self.assertNotIn('class="fm-content"', page)
        self.assertNotIn("/api/v1/plugin-nav", page)
        self.assertIn("/api/v1/me", page)
        self.assertIn("supportedLanguage(user.language)", page)
        self.assertIn("en: {", page)
        self.assertIn("de: {", page)
        self.assertIn('data-i18n="pageTitle"', page)
        self.assertNotIn('data-lang=', page)
        self.assertIn('data-i18n="authorizedDevices"', page)
        self.assertIn("/api/v1/filascan-import/config", page)
        self.assertIn('href="/plugin-fonts.css"', page)
        self.assertIn(':root[data-theme="light"]', page)
        self.assertIn(':root[data-theme="dark"]', page)
        self.assertIn("function syncHostTheme()", page)
        self.assertIn("observer.observe(themeHost", page)
        self.assertIn("onStylesheetLoad", page)
        self.assertIn("'--font-sans'", page)

    def test_public_and_admin_routes_are_exported(self):
        from spool_scanner_plugin import router as router_module

        public_paths = {route.path for route in router_module.router.routes}
        admin_paths = {route.path for route in router_module.admin_router.routes}
        self.assertIn("/devices/spool-scanner/import-spool", public_paths)
        self.assertIn("/devices/spool-scanner/status", public_paths)
        self.assertIn("/devices/spool-scanner/web-write/{spool_id}", public_paths)
        self.assertIn("/devices/spool-scanner/spools", public_paths)
        self.assertIn("/devices/spool-scanner/spools/{spool_id}/location", public_paths)
        self.assertIn("/devices/spool-scanner/spools/{spool_id}/archive", public_paths)
        self.assertIn("/devices/spool-scanner/rfid-tags/check", public_paths)
        self.assertIn("/devices/spool-scanner/rfid-tags/bind", public_paths)
        self.assertIn("/devices/spool-scanner/rfid-tags/resolve", public_paths)
        self.assertIn("/filascan-import/config", admin_paths)

    def test_release_builder_creates_installable_archive_and_checksum(self):
        project_dir = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temporary:
            output_dir = Path(temporary)
            subprocess.run(
                [
                    sys.executable,
                    str(project_dir / "scripts" / "build_release.py"),
                    "--output-dir",
                    str(output_dir),
                ],
                cwd=project_dir,
                check=True,
                capture_output=True,
                text=True,
            )

            archive_path = output_dir / "spool-scanner-plugin-1.0.0.zip"
            checksum_path = archive_path.with_suffix(".zip.sha256")
            self.assertTrue(archive_path.is_file())
            self.assertTrue(checksum_path.is_file())

            digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
            self.assertEqual(
                checksum_path.read_text(encoding="utf-8"),
                f"{digest}  {archive_path.name}\n",
            )
            with zipfile.ZipFile(archive_path) as archive:
                names = archive.namelist()
                self.assertIsNone(archive.testzip())
            self.assertTrue(names)
            self.assertTrue(
                all(name.startswith("spool_scanner_plugin/") for name in names)
            )
            self.assertIn("spool_scanner_plugin/plugin.json", names)
            self.assertIn("spool_scanner_plugin/LICENSE", names)
            self.assertFalse(any("__pycache__" in name for name in names))

            installer = PluginInstallService(db=None)
            archive_data = archive_path.read_bytes()
            installer._validate_zip(archive_data)
            with tempfile.TemporaryDirectory() as install_temp:
                extracted = installer._extract_zip(archive_data, install_temp)
                manifest = installer._validate_manifest(extracted)
                installer._validate_structure(extracted, manifest["plugin_type"])
                installer._validate_security(extracted)


if __name__ == "__main__":
    unittest.main()
