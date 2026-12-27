# Release checklist

Spool Scanner starts at `spool-scanner-plugin-v1.0.0` with the plugin key
`spool_scanner_plugin`. It requires FilaMan 3.14.0 or later and firmware
using `/api/v1/devices/spool-scanner/`. Confirm the compatible firmware
release is available, and do not tag or publish without approval.

1. Confirm that `spool_scanner_plugin/plugin.json`, `spool_scanner_plugin/__init__.py`
   and `pyproject.toml` contain the same version.
2. Run the complete test suite against a current FilaMan backend checkout and
   check the final ZIP against the minimum supported version.
3. Build and verify the release artifacts:

   ```bash
   python3 scripts/build_release.py
   ```

4. Inspect `dist/spool-scanner-plugin-1.0.0.zip` and its SHA-256 file.
5. Open a release pull request against `main`, then merge it after review and CI.
6. From the reviewed version commit on `main`, create and push the release tag:

   ```bash
   git tag -a spool-scanner-plugin-v1.0.0 -m "Spool Scanner 1.0.0"
   git push origin spool-scanner-plugin-v1.0.0
   ```

The release workflow reruns the tests, validates the tag against the manifest,
builds the ZIP, and publishes both the ZIP and checksum. Never reuse a release
tag for changed code; assign a new version instead.
