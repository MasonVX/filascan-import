Spool Scanner 1.0.0 is the FilaMan companion plugin for the
[Spool Scanner firmware](https://github.com/MasonVX/spool-scanner-firmware). It imports
Bambu and OpenPrintTag spools and supports NFC stickers and location
management. It is not a generic NFC reader integration.

Requires FilaMan 3.14.0 or later and
[Spool Scanner firmware 1.0.1](https://github.com/MasonVX/spool-scanner-firmware/releases/tag/filascan-v1.0.1)
or a compatible later version using the `/api/v1/devices/spool-scanner/` routes.

**Switching from FilaScan Import** requires a fresh installation. Note your
authorized scanners, uninstall the old plugin without deleting its data, and
restart FilaMan. Upload `spool-scanner-plugin-1.0.0.zip` under **Admin → Plugins** and restart when
prompted. Select your registered scanners in Spool Scanner and save.
The new key is `spool_scanner_plugin`. Existing device tokens remain valid.

The [setup guide](https://github.com/MasonVX/spool-scanner-plugin#installation)
covers registration with a one-time FilaMan code. With the optional
[Label Printer plugin](https://github.com/MasonVX/filaman-label-printer), the
handheld scanner can automatically print a label when a spool is first created
online. See [label printing setup](https://github.com/MasonVX/spool-scanner-plugin#optional-automatic-label-printing).
