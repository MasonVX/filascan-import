# Release checklist

The next version is planned as `filascan-import-v2.0.0` because the scanner
device API paths change without aliases. The supported FilaMan minimum is
3.14.0. Do not tag or publish it without approval and a compatible firmware
release using `/api/v1/devices/spool-scanner/`. Keep the 1.0.1 release
available for users on the old firmware before publishing 2.0.0.

1. Confirm that `filascan_import/plugin.json`, `filascan_import/__init__.py`
   and `pyproject.toml` contain the same version.
2. Run the complete test suite against a current FilaMan backend checkout and
   check the final ZIP against the minimum supported version.
3. Build and verify the release artifacts:

   ```bash
   python3 scripts/build_release.py
   ```

4. Inspect `dist/filascan-import-2.0.0.zip` and its SHA-256 file.
5. Open a release pull request against `main`, then merge it after review and CI.
6. From the reviewed version commit on `main`, create and push the release tag:

   ```bash
   git tag -a filascan-import-v2.0.0 -m "Spool Scanner 2.0.0"
   git push origin filascan-import-v2.0.0
   ```

The release workflow reruns the tests, validates the tag against the manifest,
builds the ZIP, and publishes both the ZIP and checksum. Never reuse a release
tag for changed code; assign a new version instead.
