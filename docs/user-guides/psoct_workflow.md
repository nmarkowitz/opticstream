---
title: PS-OCT Workflow
---

# PS-OCT processing workflow

This guide outlines the PS-OCT pipeline driven by the `PSOCTScanConfig` block in
`opticstream.config.psoct_scan_config`.

**What the pipeline does.** The acquisition software writes each tile's raw spectral file and its
en-face maps (AIP, MIP, orientation, retardance, surface). OpticStream:

1. detects complete batches (`BATCH_READY`);
2. archives the raw tiles (`BATCH_ARCHIVED`) and uploads them to DANDI (`BATCH_DANDI_UPLOADED`);
3. once every batch of a mosaic is ready (`MOSAIC_READY`), stitches the mosaic's en-face maps
   into JPEGs and posts them to Slack for QC (`MOSAIC_ENFACE_STITCHED`);
4. emits `SLICE_READY` once every mosaic of the slice is stitched.

The full event chain is in [OCT events and state](../developer/oct_events_and_state.md).

**Key concepts:**

- the grid and tile layout across normal / tilted illuminations;
- the input naming (`filename_pattern` with `{modality}`, `filename_modality_map`);
- archiving, DANDI upload, and spectral cleanup;
- OCT project state backing via `opticstream.state.oct_project_state`.

**Project state.** The PS-OCT flows track progress in the OCT project-state service:

- **Batch level** (`OCTBatchState`): `archived` and `dandi_uploaded`.
- **Mosaic level** (`OCTMosaicState` / `OCTMosaicStateView`): `enface_stitched`, and the
  `all_batches_ready()` helper that decides `MOSAIC_READY`.
- **Slice level** (`OCTSliceStateView`): `all_mosaics_enface_stitched()` decides `SLICE_READY`.

**Flow modules:**

- `opticstream.flows.psoct.tile_batch_archive_flow`: raw-tile archive (`BATCH_READY`).
- `opticstream.flows.psoct.tile_batch_upload_flow`: DANDI upload (`BATCH_ARCHIVED`).
- `opticstream.flows.psoct.acquisition_preview_flow`: en-face stitch and Slack QC
  (`MOSAIC_READY`).
- `opticstream.flows.psoct.spectral_cleanup_flow`: deletes spectral files as a slice's last
  operation.

## Running

1. Create or update the project block with **`opticstream oct setup`** (see that command's help
   for paths and grid sizes).
2. Start the deployments and the watcher together:

   ```bash
   opticstream oct run PROJECT_NAME /path/to/acquisition/folder
   ```

   This is the same as running `opticstream oct serve all PROJECT_NAME` in one terminal and
   `opticstream oct watch PROJECT_NAME /path/to/acquisition/folder` in another.

**Useful options:**

- **`--stability-seconds`**: how long each batch's file fingerprint (paths, sizes, mtimes) must
  stay unchanged before the batch is dispatched.
- **`--poll-interval`**: seconds between full discovery passes (default 5).
- **`--slice` / `--mosaic` / `--acquisition`**: where the folder starts.
- **`--refresh`**: an optional disk refresh hook after each dispatched batch, e.g. **`sas2`** on
  acquisition hosts; see **`opticstream.utils.refresh_disk`**.
- **`--force-resend`**: retry batches that already have state.

Each iteration can dispatch **all** complete batches that have become stable.

**In one sentence:** the watcher repeatedly scans the folder, considers only **readable** files,
groups them into full batches (a tile needs its spectral file and its en-face maps), waits until
each batch's on-disk state is **stable** for the configured window, emits `BATCH_READY`, and
emits `MOSAIC_READY` after a mosaic's last batch.

For **design intent** (stability vs readability, state gate, discovery patterns), see
[Acquisition watchers (design layer)](../concepts/acquisition_watchers.md). For
**implementation detail** (readable checks, disk refresh scripts, config loading), see
[LSM and OCT acquisition watchers (design)](../developer/watcher_design_lsm_oct.md).
