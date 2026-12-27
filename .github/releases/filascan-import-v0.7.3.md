# FilaScan Import 0.7.3 preview

- **Check imports** now shows known legacy diameter and width values even
  when the original FilaScan import markers are no longer available.
- For unlinked, unprotected profiles and their spools, select individual fixes
  to restore the known misdecoded diameter to 1.75 mm or clear the exact
  legacy width. Other unusually narrow widths are reported for review only.
- Checking, installing and upgrading do not change inventory. To apply a fix,
  download the JSON preview, select the changes and confirm in the plugin
  page. The plugin checks eligibility and existing values again before writing.
- The plugin follows your FilaMan profile language. The separate EN/DE switch
  has been removed.

Install **filascan-import-0.7.3.zip** in FilaMan. This is a plugin update, not
a FilaScan firmware update. Compatibility with the NFC firmware preview is
unchanged from 0.7.1. Older firmware cannot resolve uncertain imports and
may report a conflict.
