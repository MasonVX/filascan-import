# Spool Scanner for FilaMan

[![CI](https://github.com/MasonVX/spool-scanner-plugin/actions/workflows/ci.yml/badge.svg)](https://github.com/MasonVX/spool-scanner-plugin/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/MasonVX/spool-scanner-plugin?display_name=tag)](https://github.com/MasonVX/spool-scanner-plugin/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

An independent FilaMan integration plugin that imports decoded Bambu and
OpenPrintTag spool data from an authorized NFC scanner. The scanner uses its
existing Device token; the plugin handles the inventory changes without
granting general-purpose inventory permissions.

**Breaking change:** Update the scanner firmware and plugin together.
All device routes now use `/api/v1/devices/spool-scanner/`. Older scanner
firmware cannot access the plugin. The new plugin key is `spool_scanner_plugin`.
FilaMan treats this as a separate installation. See [Installation](#installation).

[Downloads and release notes](https://github.com/MasonVX/spool-scanner-plugin/releases)

With 0.5.0 and compatible firmware, enabling Auto-assignment on the FilaMan device
advertises `auto_assign` in the status response. After an online scan the device
calls `POST /api/v1/devices/spool-scanner/spools/{spool_id}/auto-assign` with `{}`.
The plugin rechecks the device setting, loads the active spool from FilaMan and
uses the configured timeout. An `armed` response means a connected printer driver
accepted the pending scan. No weight or opening event is recorded. Drivers that
support a shared claim can wait together. Otherwise only the first eligible
driver is armed. Printer writes follow the driver's read-only setting.

Authorized devices can create an unbound spool with
`POST /api/v1/devices/spool-scanner/spools`. Supply `filament_id`, `location_id`,
`filament_weight_g` (net grams), and a unique UUID `request_id`. Reuse the
same request ID and parameters after an uncertain response. The response
contains `status` (created or existing) and `spool_id`. The catalog's
default spool weight supplies the tare, with a 250 g fallback. Only new
spools and user-managed locations are supported.

`GET /api/v1/devices/spool-scanner/web-write/{spool_id}` returns
`pending: true` and the original `issued_at` timestamp only for the authorized device's matching pending write
within 90 seconds, with no replacement slot requested. Otherwise it returns
`pending: false` without `issued_at`. RFID binding remains a
separate operation after the device confirms the write.

## Features

- Idempotent import of decoded Bambu and OpenPrintTag spool data.
- Explicit allow-list of registered FilaMan devices.
- Required location selection for new spools.
- Controlled moves of existing spools between regular storage locations.
- Idempotent soft archival and restoration of existing spools.
- Strict device-authorized binding and lookup for native FilaMan RFID tags.
- Add-only support for FilaMan's two native RFID slots; occupied slots are never replaced.
- English and German plugin UI using the signed-in FilaMan user's language.
- Responsive plugin page that follows FilaMan's Brand, Light and Dark themes.
- Preservation of user-maintained weight, location and inventory data during
  repeated scans.

## Identity

For Bambu spools, the request carries the 32-character Tray UUID and stores it
as:

```text
bambulab:<TRAY_UUID>
```

For OpenPrintTag spools, the tag's instance UUID is stored as:

```text
openprinttag:<instance-uuid>
```

The Bambu identity is shared with Bambu Cloud Connect and the Bambu MQTT
driver. Physical RFID UIDs are never accepted in Bambu or OpenPrintTag import
payloads. The separate native RFID routes below use them only for explicit,
allow-listed device binding and resolution.

## Authorization

FilaMan's normal `Authorization: Device dev.<id>.<secret>` authentication is
used. Generic inventory permissions are not required.

After installation, open **Spool Scanner** in FilaMan's navigation. The
page lists the already registered devices. Select your scanner and save
the allow-list. No `device_type`, environment variable or generic inventory
scope is required. Until at least one device is selected, every import request
is denied with HTTP 403.

## Endpoints

```http
GET /api/v1/devices/spool-scanner/status
Authorization: Device dev.<id>.<secret>
```

```http
POST /api/v1/devices/spool-scanner/import-spool?type=bambu
Authorization: Device dev.<id>.<secret>
Content-Type: application/json
```

OpenPrintTag uses the same endpoint with `type=openprinttag`. The status flag
`openprinttag_metadata` enables separate nominal and actual weights, tare, length,
temperature ranges, drying values, minimum nozzle diameter and up to six ordered
colors. Without a tag diameter, an existing matching product can be used.
Creating an unknown product requires a diameter (HTTP 422, `missing_filament_diameter`).

New imports treat full and remaining filament weights as net. Initial gross
weight adds the tag tare, the filament profile tare or FilaMan's 250 g fallback,
in that order. Spool width, outer diameter and material come from the filament
profile. Legacy Bambu block 10 widths are ignored. Only the exact old zero-padded
1.75 mm encoding is recovered. Other diameters outside 1–5 mm are rejected.
A Bambu length implying density outside 0.1–5 g/cm³ is omitted.
No migration runs on installation.

### Review legacy Bambu imports

Open **Data cleanup** on the plugin page. **Check imports** reads local records
without changing them. The known misdecoded diameter and exact legacy width
are reported even without an import marker. Other widths below 20 mm are
flagged for review on Bambu records. This includes archived spools and does
not infer any replacement width or prove where the value came from. Profile
findings list all linked spool IDs.

The two exact legacy dimension values can be selected for correction even
without import markers. Profiles linked to FilaMan-DB or protected in
FilaMan, and their spools, stay read-only. A catalog link on the manufacturer
alone does not block corrections to otherwise unlinked profiles. Review
each proposal and its affected records before applying.

- Correct only the known misdecoded diameter to 1.75 mm.
- Clear the exact legacy width 11.489999771118164 mm separately on a spool
  or filament. No replacement width is inferred.
- Only for an unlinked, unprotected generated profile with exclusively
  verified FilaScan imports, supplement matching RGB with recorded alpha
  if all linked scans agree. Shared RGB colors remain unchanged.
- Other suspicious measurements, including temperature, length and tare,
  are for manual review only. No weights or assignments are changed.

Download the JSON preview with original values, select individual changes and
confirm. This is a field-level record for manual recovery, not a database
backup. POST rechecks the preview and verifies the old value, catalog links
and protection when writing. It rejects a stale selection as a whole.
GET and POST `/api/v1/filascan-import/cleanup` require device administration
and filament and spool update permissions. POST also requires color creation.
No data is submitted to FilaMan-DB.

### Create a spool from the scanner

An authorized scanner can send `POST /api/v1/devices/spool-scanner/spools` with
`filament_id`, `location_id`, `filament_weight_g` and a UUID in `request_id`.
The scanner includes `chip_uid` to reject a sticker already assigned to a
spool or location before creating the spool. The endpoint returns `spool_id`.
Retry the same payload with the same UUID after a timeout. The UID is bound
separately after the scanner verifies the written sticker.

### Reuse a sticker

With `location_sticker_clear` (0.6.0+), the scanner checks the location ID and chip UID at
`POST /api/v1/devices/spool-scanner/rfid-tags/release-location` before clearing the sticker.
Only a verified empty sticker releases the matching identifier on a regular storage location.

With `sticker_clear` (0.4.2+), the scanner checks ownership at
`POST /devices/spool-scanner/rfid-tags/release` with `verified_empty=false`.
Only after explicit confirmation, erasing the scanner's record and verifying
readback does it send `verified_empty=true` to release the single matching
UID. Active and archived spools keep their history and other identifiers.

When status advertises `sticker_reuse`, an authorized scanner can explicitly
supply `previous_spool_id` alongside the seven-byte `chip_uid` during creation,
check and bind. The previous slot remains populated during creation and
preflight. After NFC verification, bind transfers only this UID in one
transaction. The other slot, both spool records and their external IDs remain
intact. A location, ambiguous owner, changed source or full destination blocks
the transfer. Older clients omit the field and retain add-only behavior.

### Native RFID binding

```http
POST /api/v1/devices/spool-scanner/rfid-tags/check
POST /api/v1/devices/spool-scanner/rfid-tags/bind
POST /api/v1/devices/spool-scanner/rfid-tags/resolve
Authorization: Device dev.<id>.<secret>
Content-Type: application/json
```

Preflight and bind requests use `{ "spool_id": 42, "chip_uid": "04A1B2C3D4E5F6" }`;
resolve uses `{ "chip_uid": "04A1B2C3D4E5F6" }` and may also include
`spool_id` to require an exact UID/spool pair. The plugin accepts 4, 7 or
10 byte UIDs, normalizes them to uppercase contiguous hexadecimal, and requires
the authenticated device to be explicitly allow-listed. Check is a
non-reserving preflight. Firmware calls bind only after a successful tag write
and read-back. Bind rechecks ownership, is idempotent for the same spool and
UID. Without explicit reuse, it returns `409` if the UID belongs to another spool or location or if
both tag slots are occupied. It never replaces an existing slot. Resolve
returns the owning spool ID or `not_found`. FilaMan's native fields
`rfid_uid` and `rfid_uid_2` back this feature; no weight or spool metadata is
changed by tag operations. Archived spools cannot receive new bindings.

### Review a scanned filament

The status flag `import_review` enables the following device routes under
`/api/v1/devices/spool-scanner`. Both accept the existing Bambu or OpenPrintTag scan payload.

1. `POST /match-spool` is read-only. A known external ID or a single safe product
   returns `matched`. Otherwise the result is `selection_required` with up to five
   suggestions, or `not_found`. Each suggestion includes its ID, designation,
   ordered colors, product codes, reason and differences.
2. `POST /import-reviewed?type=bambu` (or `openprinttag`) checks the catalog again.
   For an automatic match send the original payload. For a confirmed selection add
   `"decision":{"revision":"<preview revision>","filament_id":42}`. For an explicitly
   confirmed new product use `"decision":{"revision":"<preview revision>","create":true}`.
   Manual selection is restricted to the scanned manufacturer and material.
   Changed scans or catalog data require a fresh preview. Cancel sends no import.
3. Repeating a completed import resolves the same external ID. The legacy
   `/import-spool` route also returns HTTP 409 for unresolved scans without a decision.

Bambu requires a matching product code or reliable material and variant IDs,
compatible ordered colors and no conflicting identity data. OpenPrintTag requires
a normalized product name and compatible ordered colors. Similarity only ranks
suggestions. An explicit selection applies to one spool.

```http
POST /api/v1/devices/spool-scanner/spools/<spool_id>/location
Authorization: Device dev.<id>.<secret>
Content-Type: application/json

{"location_id": 12}
```

```http
POST /api/v1/devices/spool-scanner/spools/<spool_id>/archive
Authorization: Device dev.<id>.<secret>
Content-Type: application/json

{}
```

Every import payload must include a positive `location_id`. For a new spool, the
plugin verifies that the selected location exists and is a regular,
user-managed storage location; printer-driver locations such as Bambu AMS slots
are rejected. The selected location is stored as part of the same transaction
as manufacturer, ordered colors, filament and spool creation.

The import resolves the spool first. Repeated or concurrent requests for the
same source identity return the existing spool and never move it to the newly
submitted location. Existing user-maintained weight, location and native
inventory fields are not overwritten; missing source metadata may be added.

For an existing spool, the location endpoint moves it through FilaMan's
`SpoolService`. This records a `move_location` event attributed to the
authorized scanner and publishes the normal `spools_changed` event.
Selecting the current location succeeds without creating a duplicate movement
event. The response still uses `status: "moved"` for firmware compatibility.

The archive endpoint changes the spool to FilaMan's system `archived` status
through the normal status-event service and attributes the event to the
authorized scanner. Archiving an already archived spool succeeds
without creating another event. The spool and its external Tray UID remain in
the database. A later deliberate import of that Tray UID restores the same
record to an active status without moving it or creating a duplicate spool.

After explicit confirmation of a new Bambu filament, the plugin creates a predictable FilamentDB-style fallback such as
`Pure - Pure White (17100)`. A structurally verified fallback from an older
plugin version is renamed to this form on the next scan, even if the scanner's
material label has changed in the meantime; user-created and catalog names are
never rewritten. The normalized five-digit product identity is also written as
`article_number`, the same canonical field used by the independent Bambu plugin.
The human-readable color remains available through FilaMan's native color and
`manufacturer_color_name` fields.

## Shared metadata fields

Spool Scanner keeps the visible extra-field list intentionally small and follows the
same metadata contract as the Bambu Lab plugin:

| Field | Target | Purpose |
|---|---|---|
| `article_number` | Filament | Visible five-digit Bambu color/product code. |
| `bambu_filament_length_m` | Spool | Visible source filament length in metres. |
| `bambu_production_date` | Spool | Visible Bambu production timestamp. |

The Tray UUID is stored canonically in the spool's native `external_id` rather
than duplicated as an extra field. Color names and hex colors use FilaMan's
native color records. Material identity and temperature/drying metadata remain
on the shared filament record for integration compatibility but are not
registered as additional visible fields. The plugin binds own physical tags
through FilaMan's native `rfid_uid` and `rfid_uid_2` fields; Bambu chip metadata
remains in its separate `bambu_rfid_tag_1/2` custom fields.

Bambu imports also populate FilaMan's native nozzle and bed temperature
ranges and drying temperature and time when the backend supports them.
Rescans fill missing values without overwriting existing values. The plugin
still keeps the legacy custom metadata for compatibility with older backends.

OpenPrintTag does not register additional system fields. Its instance UUID is
stored in native `external_id`. Spool custom fields preserve source RGBA values
for both formats, OpenPrintTag length and minimum nozzle diameter. New native
colors use `#RRGGBB` for opaque filament and `#RRGGBBAA` otherwise. Matching
prefers exact alpha and accepts legacy RGB if no exact match exists. Different
explicit alpha values never match. Existing catalog colors, temperature fields
and spool weights are preserved.

Upgrading removes obsolete plugin-owned field definitions on the next scan
while retaining existing record data. Legacy `bambu_color_code` and
`bambu_product_code` values remain readable, but new imports write only the
canonical `article_number`.

## Installation

**Switching from FilaScan Import:** Note the scanners you authorized, remove
the old `filascan_import` plugin without deleting its data, and restart
FilaMan before installing Spool Scanner 1.0.0.
The two plugins share admin routes and must not run together. Keep the
existing device registrations and tokens. Authorize the scanners again
in the new plugin. It does not read the previous allow-list.

Download `spool-scanner-plugin-<version>.zip` from the
[GitHub Releases page](https://github.com/MasonVX/spool-scanner-plugin/releases) and
upload it in FilaMan under **System → Plugins**. The ZIP contains the required
top-level `spool_scanner_plugin/` directory. Installed integration routers are
mounted under `/api/v1` by FilaMan.

After installation:

1. Restart FilaMan when requested.
2. Open **Spool Scanner** from FilaMan's plugin navigation.
3. Select the registered scanner and save the allow-list.
4. Configure the matching FilaMan URL and Device token on the scanner.

## Compatibility and independence

Version 1.0.0 requires FilaMan 3.14.0 or newer and scanner firmware containing
the new `/api/v1/devices/spool-scanner/` routes (firmware commit `3cae8f8` or
a compatible successor). There is no alias for `/api/v1/devices/filascan/`.
Firmware using the old routes needs the previous plugin (1.0.1). Keep a copy
of its ZIP before upgrading. Update both components together and roll back
both if needed.

This repository contains only the FilaMan integration plugin. The scanner
firmware is maintained separately in [MasonVX/FilaScan](https://github.com/MasonVX/FilaScan).
The plugin is independent of the Bambu Cloud Connect integration and the Bambu
Lab printer driver. Bambu integrations share `external_id=bambulab:<TRAY_UUID>`;
OpenPrintTag inventory uses its separate `openprinttag:<instance-uuid>` namespace.

FilaMan loads integration plugins against its own backend APIs. Continuous
integration therefore checks this plugin against the current public
[Fire-Devils/filaman-system](https://github.com/Fire-Devils/filaman-system)
backend before building a release artifact.

The configuration page follows FilaMan's Brand, Light and Dark themes while
embedded in its same-origin frame. It loads Space Grotesk from
`/plugin-fonts.css` and has local color and system font fallbacks for standalone
use and older installations.

## Local tests

The tests need a FilaMan backend checkout on `PYTHONPATH`:

```bash
PYTHONPATH=/path/to/filaman/backend:. \
  /path/to/filaman/backend/.venv/bin/python -m unittest discover -s tests -v
```

Run the browser regression with Chrome and the FilaMan frontend dependencies
installed. Set `FILAMAN_FRONTEND` if the checkout is elsewhere.

```bash
NODE_PATH=../filaman-system/frontend/node_modules node tests/theme-frame.cjs
```

## Building a release

The release builder validates all version declarations, required manifest and
page metadata, archive layout, licensing, and ZIP integrity. It produces a
deterministic ZIP and SHA-256 checksum:

```bash
python3 scripts/build_release.py
```

Artifacts are written to `dist/`. Pushing a tag named
`spool-scanner-plugin-v<version>` runs the complete test suite and publishes the ZIP
and checksum as a GitHub release. See [RELEASE.md](RELEASE.md) for the maintainer
checklist and [CHANGELOG.md](CHANGELOG.md) for release notes.

## Security

Do not commit FilaMan Device tokens, database files, environment files, or
deployment secrets. Please report a security issue privately to the repository
owner rather than opening a public issue with credentials or RFID data.

## AI-assisted development

Generative AI tools, including OpenAI Codex, assisted with parts of the
implementation, testing and documentation. The human maintainer remains
responsible for reviewing and publishing all changes.

## License

Spool Scanner is released under the [MIT License](LICENSE). FilaMan, FilaScan,
Bambu Lab and related product names remain the property of their respective
owners. This community plugin is not affiliated with or endorsed by Bambu Lab.
