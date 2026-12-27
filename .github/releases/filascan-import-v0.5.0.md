# FilaScan Import 0.5.0 preview

Use this preview with [FilaScan 0.3.0 Beta 11](https://github.com/MasonVX/FilaScan/releases/tag/filascan-v0.3.0-beta.11) or later to assign a scanned spool to a printer slot without weighing it.

1. Install **filascan-import-0.5.0.zip** under **System → Plugins** in FilaMan. Restart when prompted and check that the scanner is authorized in **FilaScan Spool Import**.
2. Enable automatic assignment for the scanner in FilaMan and set the timeout.
3. Scan an active, registered spool online and load it before the timeout expires.

The Bambu driver can update the slot and storage location in FilaMan while the printer is in read-only mode. If the AMS reports no material type, set it manually on the printer before the timeout. Change only the intended slot while a scan is pending. The driver accepts the first qualifying change without checking that the material matches.

The scan records no weight measurement. Existing scan and import functions remain available with older firmware.
