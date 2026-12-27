# Changelog

All notable changes to this project are documented in this file.

## Spool Scanner 1.0.0

- Breaking: move all 15 scanner device routes to
  `/api/v1/devices/spool-scanner/` without aliases. Update the scanner
  firmware and the plugin together.
- Change the plugin key and status identifier to `spool_scanner_plugin`.
  Remove the old plugin before installation and authorize registered scanners
  again. Device tokens and admin API routes remain unchanged.
- Link to the firmware repository and document device registration with the
  scanner's one-time code and optional automatic label printing.

## FilaScan Import history

### [1.0.1]

- Rename the plugin to **Spool Scanner** in FilaMan and in the documentation.
- Preserve the plugin key, device compatibility, settings and API routes so
  existing installations can upgrade in place.

### [1.0.0]

- First stable release of the current FilaScan integration, including Bambu
  and OpenPrintTag import review, native FilaMan themes and profile language,
  and opt-in cleanup of known legacy measurements.
- Set FilaMan 3.14.0 as the supported minimum for this release.
- Keep the inventory and firmware behavior of 0.7.3. No migration runs on
  upgrade.

### [0.7.3]

- Allow individually confirmed fixes to exact legacy dimensions on unlinked,
  unprotected profiles and their spools, even without import markers.
- Use the signed-in FilaMan user's language without a separate switch.
  Show the cleanup confirmation in the embedded page.

### [0.7.2] (local test build)

- Flag known legacy diameter and width values without requiring FilaScan
  import markers and show unusually narrow Bambu spools for manual review.
- List all linked spools on profile findings. Inventory-only findings cannot
  be applied as corrections.

### [0.7.1]

- Match FilaMan's Brand, Light and Dark themes and shared plugin fonts in the
  embedded page, with live updates and a fallback for standalone use.

### [0.7.0]

- Review uncertain Bambu and OpenPrintTag matches before adding a spool. Choose a suggestion, search the catalog or confirm a new filament.
- Preserve translucent colors and validate scanned measurements.
- Review older Bambu measurement errors in Data cleanup. Corrections require explicit selection.

### [0.6.0]

- Release a verified location sticker while keeping the location and its spools.

### [0.5.0]

- Arm automatic printer slot assignment from an authorized FilaScan scan using
  the device's existing switch and timeout, without a scale measurement.

### [0.4.2]

- Release one verified FilaScan sticker from an active or archived spool.
  Preserve the second UID, external ID, spool status and history.

### [0.4.1]

- Support explicitly confirmed sticker transfers between spools. Recheck
  the previous owner and destination before changing either RFID slot.
- Keep existing clients on the original add-only behavior.

### [0.4.0]

- Add idempotent creation of unbound spools and a device-scoped pending web-write check.

### [0.3.0]

### Added

- Authenticated, allow-listed preflight, bind and resolve endpoints for native
  FilaMan RFID tags.
- Add-only binding to the native `rfid_uid` and `rfid_uid_2` spool fields. A
  UID already owned by another spool or location, or a full pair of slots,
  returns a conflict instead of stealing or replacing a tag.
- Idempotent binding retries and canonical UID normalization for 4, 7 and 10
  byte chip identifiers.

### Security

- Native tag binding never uses FilaMan's generic RFID reassignment helper and
  does not alter spool weights.

### [0.2.1]

### Fixed

- Bambu spool imports now populate FilaMan's native nozzle and bed temperature
  ranges and drying temperature and time where supported.
- Rescans fill missing native values without overwriting saved or concurrently
  updated values. Older backends continue to use legacy custom metadata.

### [0.2.0] - 2026-09-12

### Added

- Idempotent OpenPrintTag spool import through `type=openprinttag`.
- Namespaced OpenPrintTag instance identity using FilaMan's native
  `external_id` field.
- Reuse of the existing FilaScan location selection, movement, archival and
  restoration workflow for OpenPrintTag spools.
- Matching of OpenPrintTag materials against existing FilamentDB imports by
  manufacturer, material type and RGB colors, with fuzzy name disambiguation.

OpenPrintTag imports do not create additional FilaMan system fields.

### [0.1.13] - 2026-08-30

### Changed

- Removed the short-lived spool-level `article_number` mirror. The canonical
  product/color code is stored only once on the shared filament again.
- Kept existing spool custom-field values untouched; no data cleanup migration
  is performed.

### [0.1.12] - 2026-08-30

### Fixed

- Registered `article_number` for spools as well as filaments so FilaMan's
  spool detail page displays the Bambu color/product code.
- Mirrored the authoritative filament article number into new and rescanned
  spools only when the spool field is empty.

### [0.1.11] - 2026-08-30

### Changed

- Aligned Bambu product metadata with the Bambu Lab plugin by writing the
  five-digit product/color code to canonical `article_number`.
- Reduced FilaScan's visible system extra fields from fifteen to three:
  `article_number`, `bambu_filament_length_m`, and `bambu_production_date`.
- Kept the color name and RGB color in FilaMan's native filament/color records
  instead of duplicating them as spool and filament extra fields.
- Kept material and temperature/drying metadata only on the shared filament,
  avoiding repeated copies on every physical spool.
- Stored product images in shared `filament_image_*` metadata instead of using
  the product-page `shop_url` field.

### Compatibility

- Obsolete FilaScan-owned field definitions are removed on the next scan while
  existing record metadata remains intact.
- Legacy `bambu_color_code` and `bambu_product_code` values remain accepted for
  matching existing records.

### [0.1.10] - 2026-08-22

### Added

- English and German translations for the complete plugin page, including
  dynamic status and validation messages.
- Automatic language selection from the signed-in FilaMan user profile with a
  local browser preference as fallback.
- Explicit location selection for newly imported spools.
- An authenticated endpoint for moving existing FilaScan spools between
  regular user-managed locations.
- Idempotent soft archival and restoration of existing spools.
- Release validation and deterministic ZIP packaging for GitHub releases.

### Changed

- Restored the standalone plugin-page layout without a duplicated FilaMan
  sidebar.
- Restored FilaScan's dark brand theme as the default while retaining explicit
  FilaMan light and dark theme preferences.
- Standardized physical spool identity on the normalized Bambu Tray UUID.

### Security

- Device access is denied until an administrator explicitly selects an active
  registered FilaScan device on the plugin page.
- Physical RFID chip UIDs are rejected and are neither logged nor stored.
