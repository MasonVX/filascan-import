Spool Scanner 1.0.0 for FilaMan 3.14.0 or later supports Bambu and OpenPrintTag
imports, NFC stickers and location management. Use Spool Scanner firmware
1.0.1 or later with the `/api/v1/devices/spool-scanner/` routes.

**Switching from FilaScan Import** requires a fresh installation. Note your
authorized scanners, uninstall the old plugin without deleting its data, and
restart FilaMan. Upload
`spool-scanner-plugin-1.0.0.zip` under **System → Plugins** and restart when
prompted. Select your registered scanners in Spool Scanner and save.
The new key is `spool_scanner_plugin`. Existing device tokens remain valid.
