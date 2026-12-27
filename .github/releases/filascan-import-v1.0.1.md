# Spool Scanner 1.0.1

The FilaMan plugin formerly named FilaScan Spool Import is now **Spool Scanner**.
It imports Bambu and OpenPrintTag spools from authorized NFC scanners, supports
review of uncertain imports, and manages spool locations and native RFID tags.

This update changes the display name without changing the plugin key, API
routes, inventory data or device configuration. Install the ZIP over the
existing plugin under **Admin → Plugins** in FilaMan; no uninstall is needed.
Existing compatible scanner firmware keeps working.

Requires **FilaMan 3.14.0 or newer**. For scanner-side review of uncertain
matches, use compatible scanner firmware, such as
[0.3.0-beta.18](https://github.com/MasonVX/FilaScan/releases/tag/filascan-v0.3.0-beta.18).
