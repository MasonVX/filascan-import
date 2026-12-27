# FilaScan Import 1.0.0

The first stable release of the current FilaScan integration packages the
features exercised in the 0.7.x previews:

- Import Bambu and OpenPrintTag spools from explicitly authorized FilaScan
  devices. Review uncertain matches and choose an existing profile or confirm
  a new one.
- Move, archive and restore spools and manage native FilaMan RFID tags.
- Follow FilaMan's theme and profile language.
- Review known legacy dimension errors and correct selected values on eligible
  profiles and spools only after explicit confirmation.

Requires **FilaMan 3.14.0 or newer**. For scanner-side review of uncertain
matches, use compatible FilaScan firmware, such as
[0.3.0-beta.18](https://github.com/MasonVX/FilaScan/releases/tag/filascan-v0.3.0-beta.18).
Older firmware may report a conflict in those cases. This is a plugin
release, not a scanner firmware update.

Upload **filascan-import-1.0.0.zip** under **Admin → Plugins** in FilaMan.
Configure the registered scanner in the plugin's allow-list. Upgrading from
0.7.3 does not run an inventory migration or change the import protocol.
