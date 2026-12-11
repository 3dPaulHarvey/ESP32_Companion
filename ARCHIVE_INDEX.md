# AICompanion_OLD preserved source and build archive

Historical record of the December 8 archive operation. Development resumed in this workspace afterward; see [the current README](README.md) and [test history](docs/TEST_LOG.md) for the December 10 voice bridge and firmware state. The cleanup and project-direction statements below describe that earlier archive operation.

The working companion core code, configuration, tests and cloud implementation were frozen and hash-verified on December 8, 2026. Git history and the current working-tree documentation changes were preserved separately. No production service, credential or device was changed.

Use the [CHARLZ software archive](C:/Dropbox/_PROJECTZ_/CHARLZ/archive/software/2026-12-08/README.md) for complete source/build inputs, exact dependencies, wake assets, release/recovery material and evidence; see [rebuild instructions](C:/Dropbox/_PROJECTZ_/CHARLZ/archive/software/2026-12-08/REBUILD.md) and [behavior/cloud baseline](C:/Dropbox/_PROJECTZ_/CHARLZ/docs/SOFTWARE_BEHAVIOR_BASELINE.md).

Cleanup removed installed `Source/esp32-companion/managed_components`, Worker `node_modules`, local Worker `.wrangler` state, Python bytecode and the generated external `build-standalone` tree. Restore exact dependency ZIPs from the archive, or regenerate managed components through the locked ESP-IDF build and Worker dependencies with `tools/worker.ps1 -Action install`.

Original source, locks, tests, `.git`, portable Node, upstream reference code, logs, recovery and private `.dev.vars` remain here. Public diagnostic PCM fixtures in `logs/` are build inputs and were retained. Old documentation describes the pre-cleanup installations; this index records their archival/restoration location.

New CHARLZ code belongs in `C:/Dropbox/_PROJECTZ_/CHARLZ/_CODE`, with a separate future cloud environment. This project's worker/deploy configuration continues to identify the existing old service.
