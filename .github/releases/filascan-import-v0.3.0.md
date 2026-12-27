# FilaScan Import 0.3.0 preview

Use this plugin with [FilaScan firmware 0.3.0 Beta 1](https://github.com/MasonVX/FilaScan/releases/tag/filascan-v0.3.0-beta.1) to test writing and assigning additional NFC stickers to existing FilaMan spools.

1. Download `filascan-import-0.3.0.zip` from the release assets and upload it in FilaMan under **System → Plugins**. Restart FilaMan when prompted.
2. Open **FilaScan Spool Import** in FilaMan and make sure your registered FilaScan is authorized.
3. On FilaScan, choose an existing spool, open **Write NFC**, and confirm a blank, writable NTAG213, NTAG215 or NTAG216 sticker.

FilaScan rereads the sticker before the plugin assigns its UID to the selected spool. Existing Bambu and OpenPrintTag import, location and archive interfaces are still available to older FilaScan firmware.
