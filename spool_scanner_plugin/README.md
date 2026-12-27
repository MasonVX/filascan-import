# Spool Scanner 1.0.0 for FilaMan

The FilaMan companion plugin for the
[Spool Scanner firmware](https://github.com/MasonVX/spool-scanner-firmware). It imports
decoded Bambu and OpenPrintTag spools from devices running that firmware,
and supports moving and archiving spools and managing native FilaMan RFID
tags. It is not a generic NFC reader integration.

## Requirements and installation

Requires FilaMan **3.14.0 or newer** and
[Spool Scanner firmware 1.0.1](https://github.com/MasonVX/spool-scanner-firmware/releases/tag/filascan-v1.0.1)
or a compatible later version. Firmware and plugin must both use
`/api/v1/devices/spool-scanner/`. The old `/api/v1/devices/filascan/` routes
are not available. Update both components together.

1. If FilaScan Import (`filascan_import`) is already installed, note which
   scanners are authorized. Remove the old plugin **without deleting its
   data** and restart FilaMan. The two plugins share admin routes and must
   not run together.
2. Upload `spool-scanner-plugin-1.0.0.zip` under **Admin → Plugins → Upload ZIP**.
   The ZIP contains the `spool_scanner_plugin/` directory. Enable the plugin
   if needed and restart FilaMan when prompted.
3. If the scanner is not registered, add a device under **Admin → Devices**.
   In the scanner's web interface, enter the FilaMan URL and the six-character
   registration code under **FilaMan integration**, then click **Register
   device**. Existing registrations can be reused.
4. On the scanner, turn on **Enable FilaMan integration** and save. In
   FilaMan, open **Spool Scanner → Authorized devices**, select the scanner
   and save.

FilaMan treats the new key `spool_scanner_plugin` as a separate installation.
The old allow-list is not copied. Installation does not migrate or rewrite
inventory records. For a rollback, remove the new plugin without deleting
data, restart FilaMan, and restore the previous plugin ZIP and the matching
firmware together.

## Optional automatic label printing

With [Label Printer](https://github.com/MasonVX/filaman-label-printer) 0.4.0
or later, grant the scanner print access and `spools:read` and share the
desired template in FilaMan. Swipe up on the handheld scanner and open
**Label printer**. Select a template and enable **On creation** (off by default).
Only the first confirmed online creation of a spool triggers a print.
Rescans, moves and offline synchronization do not.

## Appearance and language

In FilaMan's same-origin frame, the page follows **Brand, Light or Dark** and
updates when the host theme or styles change. It loads FilaMan's Space
Grotesk font via `/plugin-fonts.css`. Without access to the host it uses its
local palette for the saved theme, or Brand by default, and falls back to
system fonts if needed. FilaMan provides the sidebar.

The page follows the signed-in FilaMan user's English or German language
setting. There is no separate language switch.

## Scanner API and inventory

Device routes are under `/api/v1/devices/spool-scanner/`. They use
`Authorization: Device dev.<id>.<secret>` and require that the active device
be explicitly allowed. `GET /api/v1/devices/spool-scanner/status` reports
the plugin version, key and supported actions. The separately authenticated
admin API remains at `/api/v1/filascan-import/`.

The scanner previews the import with `POST /match-spool` and submits it
with `POST /import-reviewed?type=bambu` (or `type=openprinttag`). An
uncertain match requires explicit selection of a filament or confirmation
of a new profile. Canceling saves nothing. The direct `POST /import-spool`
route also rejects unresolved imports without a decision.

The Bambu Tray UUID is stored as `external_id=bambulab:<TRAY_UUID>`;
OpenPrintTag uses `external_id=openprinttag:<instance-uuid>`. Import payloads
do not accept physical chip UIDs. New spools require a regular user-managed
storage location. Re-importing the same identity does not move the spool or
overwrite user-maintained weights.

To move or archive an existing spool, use `POST /spools/{spool_id}/location`
or `POST /spools/{spool_id}/archive`. Moving it to its current location or
archiving it again creates no duplicate event. A deliberate re-import can
restore the archived record without moving it or creating another spool.

## Native RFID binding

The RFID endpoints bind chip UIDs to existing spools without changing their
weight. A chip UID must contain 4, 7 or 10 bytes (8, 14 or 20 hexadecimal
characters). The response names FilaMan's native slots `rfid_uid` and
`rfid_uid_2`.

`POST /api/v1/devices/spool-scanner/rfid-tags/check` is a non-mutating preflight:

```json
{"spool_id": 42, "chip_uid": "04A1B2C3D4E5F6"}
```

It returns `status: "ready"` plus the first free native FilaMan slot, or
`status: "already_bound"` when this exact chip is already assigned to that
spool. The check is not a reservation. The device must call
`POST /api/v1/devices/spool-scanner/rfid-tags/bind` only after a successful physical
write and read-back verification. Bind rechecks current ownership and returns
`status: "bound"` or the idempotent `"already_bound"`. It does not replace
occupied slots or transfer a UID without explicit reuse. Ownership conflicts
and full spools return `409`. Archived spools also reject new bindings.

`POST /api/v1/devices/spool-scanner/rfid-tags/resolve` accepts `{"chip_uid": "..."}`
and resolves the UID through FilaMan's native `Spool.rfid_uid` and
`Spool.rfid_uid_2` fields. An unassigned UID returns `status: "not_found"`.
Explicit reuse and release require the scanner to verify the tag. See the
[project README](https://github.com/MasonVX/spool-scanner-plugin#reuse-a-sticker)
for the full flow.

## Filament metadata and data cleanup

Spool Scanner shares the Bambu plugin's `article_number` product-code field
on the filament. Filament colors use FilaMan's native records. The visible
spool fields are `bambu_filament_length_m` and `bambu_production_date`.
OpenPrintTag does not register additional system fields.

**Data cleanup → Check imports** is read-only and flags known legacy
measurements, including records without import markers. Exact legacy
diameter and width values can be corrected on unlinked, unprotected profiles
and their spools only after exporting the JSON preview, selecting the
individual changes and confirming them. Other unusually narrow widths
remain review-only. Nothing is sent to FilaMan-DB.

See the [project README](https://github.com/MasonVX/spool-scanner-plugin)
for all API operations and the [plugin releases](https://github.com/MasonVX/spool-scanner-plugin/releases)
for ZIPs and checksums. The MIT License is included in the ZIP.
