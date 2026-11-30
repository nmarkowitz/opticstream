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
4. emits `SLICE_READY` once every mosaic of the slice is stitched;
5. when the project's `optic_axis_3d.enabled` is set, fits the slice's two-view 3D optic axis
   with PSOCTRec (`SLICE_OPTIC_AXIS_3D`; see [3D optic axis](#3d-optic-axis)).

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
- **Slice level** (`OCTSliceStateView`): `all_mosaics_enface_stitched()` decides `SLICE_READY`;
  `optic_axis_3d` is set by the 3D optic-axis fit.

**Flow modules:**

- `opticstream.flows.psoct.tile_batch_archive_flow`: raw-tile archive (`BATCH_READY`).
- `opticstream.flows.psoct.tile_batch_upload_flow`: DANDI upload (`BATCH_ARCHIVED`).
- `opticstream.flows.psoct.acquisition_preview_flow`: en-face stitch and Slack QC
  (`MOSAIC_READY`).
- `opticstream.flows.psoct.optic_axis_3d_flow`: two-view 3D optic axis of a slice
  (`SLICE_READY`, opt-in).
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

## 3D optic axis

`fit-optic-axis-3d-slice` (`opticstream.flows.psoct.optic_axis_3d_flow`) runs on `SLICE_READY`,
i.e. once every batch of every mosaic of the slice is in and previewed. It runs PSOCTRec's
two-view fit with Julia on the acquisition's own en-face tiles. The steps are stitch, register tilted
to normal, 3D axis, and DEC map. The Julia script ships as
`opticstream/data_processing/optic_axis_3d/run_3daxis.jl`. When the fit succeeds, the flow sets the slice's `optic_axis_3d`
milestone, emits `SLICE_OPTIC_AXIS_3D` and posts the DEC quick look to Slack.

**Tiles.** The flow finds each tile exactly as the acquisition previews do. It reads the folder, acquisition
label and image offset that `preview-enface-mosaic` recorded for each mosaic, through
`acquisition.filename_pattern` and `filename_modality_map`. It reads aip, mip, ori, ret and
**biref**, plus surf when mapped (quick looks only). It lists them in
`slice-NN/optic_axis_3d/job/tiles.tsv` (with `settings.tsv`) for the Julia script.

**Requirements:**

- `mosaics_per_slice = 2` (one normal and one tilted mosaic) and `acquisition.mechanical_tilt_deg`.
- A `filename_modality_map` label for biref. The default has `processed_biref: biref`, which matches
  OCTAcquisition's `spectral_####_processed_biref.nii`. Blocks saved earlier need this label added.
- OCTAcquisition settings: `SaveBirefringence` on, `OrientationMethod = 1` (circular mean) with
  `OrientationKappa = 0.341`, and the en-face window set to surface offset 5 and depth 31. The
  source changes are in `3d_optic-axis_calc_test/octacq_app_changes`.
- `acquisition.grid_size_y` / `grid_size_y_tilted` give the tiles per column. PSOCTRec's
  LincHumanSystem preset tile steps are used; a different column count than the preset (19 / 27)
  is logged as a warning.

**Config (`optic_axis_3d`):**

| Field | Default | Meaning |
|---|---|---|
| `enabled` | false | Run the fit on `SLICE_READY` |
| `julia_path` | `/usr/pubsw/packages/julia/1.12.6/bin/julia` | Julia executable |
| `psoctrec_project` | — | PSOCTRec project folder (`--project`), e.g. PSOCTRec-linc-human-system |
| `julia_depot` | — | `JULIA_DEPOT_PATH` with PSOCTRec's packages installed |
| `threads` | 8 | Julia threads |
| `tissue_refractive_index` | 1.46 | Tilt in tissue = asin(sin(mechanical_tilt_deg) / n) |
| `tilt_direction_deg` | −90 | Direction the tilted beam leans (PSOCTRec registration) |

**Outputs** are written to `{project_base_path}/slice-NN/optic_axis_3d/`:

- `stitched/{normal,tilted}_{aip,mip,ret,ori,dn,surf}.nii.gz`
- `registration/`
- `fit3d/{theta_deg,alpha_deg,biref3d}.nii.gz` and the DEC map
- `quicklook/*.png`
- `logs/pipeline.log`

Each Julia step whose outputs exist is skipped. To redo a slice, delete its `optic_axis_3d`
folder and rerun the manual deployment `fit-optic-axis-3d-slice` with `force_rerun`.

Spectral cleanup does not wait for this fit, because it reads only en-face maps, which cleanup keeps. Cleanup
still holds off while a fit for the slice is running.
