# Spool Scanner for FilaMan

Requires scanner firmware using `/api/v1/devices/spool-scanner/`. Update both components together.

FilaMan integration plugin providing:

- `GET /api/v1/devices/spool-scanner/status`
- `POST /api/v1/devices/spool-scanner/import-spool?type=bambu`
- `POST /api/v1/devices/spool-scanner/spools/{spool_id}/location`
- `POST /api/v1/devices/spool-scanner/spools/{spool_id}/archive`
- `POST /api/v1/devices/spool-scanner/rfid-tags/check`
- `POST /api/v1/devices/spool-scanner/rfid-tags/bind`
- `POST /api/v1/devices/spool-scanner/rfid-tags/resolve`

Requests authenticate with an existing FilaMan Device token. Open the plugin
page in FilaMan, select the already registered Spool Scanner device, and save the
allow-list. Until a device is explicitly selected, every import is denied.

The request's 32-character Block-9 Tray UUID is normalized and stored as
`external_id=bambulab:<TRAY_UUID>`. Physical RFID UIDs remain excluded from
inventory import requests and logs; only the separate native-tag endpoints
accept them for explicit spool binding and lookup. A required positive `location_id` selects a
regular user-managed storage location for newly created spools. Bambu and other
printer-driver-managed locations are rejected. Manufacturer, ordered colors,
filament, location and spool are resolved or created in a single idempotent
transaction; re-importing an existing Tray UUID never moves its spool.

Existing spools can be moved explicitly through the location endpoint. The
plugin validates the destination again, records the move against the authorized
FilaScan device, and emits `spools_changed`. Choosing the current location is
an idempotent success and creates no duplicate movement event.

The archive endpoint performs a soft archive through FilaMan's normal status
event path. The event is attributed to the authorized FilaScan device. Repeated
archive calls create no duplicate event, and re-importing the same Tray UUID
restores the archived record without changing its location or creating another
spool.

## Native RFID binding

The tag endpoints use the same device-token authentication and explicit plugin
allow-list as the import endpoints. They bind the chip UID only to an existing
`spool_id`; they never create a spool or update weight. UIDs are normalized to
uppercase contiguous hexadecimal and accept only 4, 7, or 10 byte identifiers
(8, 14, or 20 hex characters). The administrator must enable the device in the
FilaScan plugin configuration before any route is available to it.

`POST /api/v1/devices/spool-scanner/rfid-tags/check` is a non-mutating preflight:

```json
{"spool_id": 42, "chip_uid": "04A1B2C3D4E5F6"}
```

It returns `status: "ready"` plus the first free native FilaMan slot, or
`status: "already_bound"` when this exact chip is already assigned to that
spool. The check is not a reservation. The device must call
`POST /api/v1/devices/spool-scanner/rfid-tags/bind` only after a successful physical
write and read-back verification. Bind rechecks current ownership and returns
`status: "bound"` or the idempotent `"already_bound"`. It never steals a UID
from another spool or location and never replaces an occupied slot; conflicts
and a full spool return `409`. Archived spools also reject new tag bindings.

`POST /api/v1/devices/spool-scanner/rfid-tags/resolve` accepts `{"chip_uid": "..."}`
and resolves the UID through FilaMan's native `Spool.rfid_uid` and
`Spool.rfid_uid_2` fields. An unassigned UID returns `status: "not_found"`.
The slot names in the response are `rfid_uid` and `rfid_uid_2`. On older
FilaMan models without the second native field, only the primary slot is used.
These routes deliberately do not call FilaMan's generic RFID assignment helper,
which can remove a UID from another owner or replace a used slot.

For Bambu imports carrying a five-digit product/color code, an existing Bambu
Lab filament with the same code and material type is reused even when its
FilamentDB display name differs. Duplicate FilamentDB rows for the same product
are resolved deterministically in favor of the canonical FilamentDB record.
Explicitly conflicting Bambu material or variant metadata is never merged.

FilaScan shares the Bambu plugin's canonical `article_number` product-code
field on the filament. The color name and RGB values use FilaMan's native
filament/color records. Only `article_number`, `bambu_filament_length_m`, and
`bambu_production_date` are registered as visible FilaScan field keys; legacy
definitions are removed without deleting retained record metadata.

The configuration page follows the signed-in FilaMan user's English or German
language preference and defaults to FilaScan's dark brand theme. It remains a
standalone plugin page and does not render a duplicate FilaMan sidebar.

This plugin is distributed under the MIT License included in the release ZIP.
