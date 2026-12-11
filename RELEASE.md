# Release checklist

The repository is prepared for `filascan-import-v0.3.0`.
The workflow publishes this version as a GitHub pre-release for the NFC
firmware beta. The stable release remains the default GitHub download.

1. Confirm that `filascan_import/plugin.json`, `filascan_import/__init__.py`
   and `pyproject.toml` contain the same version.
2. Run the complete test suite against a current FilaMan backend checkout.
3. Build and verify the release artifacts:

   ```bash
   python3 scripts/build_release.py
   ```

4. Inspect `dist/filascan-import-0.3.0.zip` and its SHA-256 file.
5. Open a release pull request against `main`, then merge it after review and CI.
6. From the reviewed version commit on `main`, create and push the release tag:

   ```bash
   git tag -a filascan-import-v0.3.0 -m "FilaScan Import 0.3.0"
   git push origin filascan-import-v0.3.0
   ```

The release workflow reruns the tests, validates the tag against the manifest,
builds the ZIP, and publishes both the ZIP and checksum. Never reuse a release
tag for changed code; increment the plugin patch version instead.
