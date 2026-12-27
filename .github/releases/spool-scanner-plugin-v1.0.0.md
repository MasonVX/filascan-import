Spool Scanner 1.0.0 is the FilaMan companion plugin for the
[Spool Scanner firmware](https://github.com/MasonVX/FilaScan). It imports
Bambu and OpenPrintTag spools and supports NFC stickers and location
management. It is not a generic NFC reader integration.

Requires FilaMan 3.14.0 or later and
[Spool Scanner firmware 1.0.1](https://github.com/MasonVX/FilaScan/releases/tag/filascan-v1.0.1)
or a compatible later version using the `/api/v1/devices/spool-scanner/` routes.

**Switching from FilaScan Import** requires a fresh installation. Note your
authorized scanners, uninstall the old plugin without deleting its data, and
restart FilaMan. Upload `spool-scanner-plugin-1.0.0.zip` under **Admin → Plugins** and restart when
prompted. Select your registered scanners in Spool Scanner and save.
The new key is `spool_scanner_plugin`. Existing device tokens remain valid.
