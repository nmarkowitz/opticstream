---
title: OCT data flow and folder layout
---

# OCT data flow and folder layout

## High-level architecture

### Core components

* **Prefect Server & Scheduler**
  * Runs on the primary processing host (Zircon)
  * Manages flow deployments, event triggers, state, and artifacts

* **Processing Workers**
  * Serve the event-triggered deployments (`ops oct serve all`)

* **Event Bus (Prefect Events)**
  * Coordinates downstream workflows when upstream flows complete (see
    [OCT events and state](oct_events_and_state.md))

* **Storage Backends**
  * Local high-speed SSDs (acquisition folder, previews)
  * External raw data archiving drives
  * DANDI storage

## Data processing flow

Processing is organized hierarchically: **Tile → Batch → Mosaic → Slice**. The acquisition
software (OCTAcquisition) writes each tile's raw spectral file and its en-face maps; opticstream
archives and uploads the raw tiles and stitches the maps for QC. The reconstruction that used to
run in MATLAB (spectral → complex → volumes → en-face maps, mosaic stitching with Fiji, slice
registration) was removed and will be replaced later.

### Tile and batch level

#### Inputs

Per tile, as named by `acquisition.filename_pattern` and `filename_modality_map`. For example,
with OCTAcquisition's defaults:

* the raw spectral file, `spectral_####.nii`;
* the en-face maps, `spectral_####_processed_{aip,mip,orientation,retardance,surface_finding}.nii`;
* the intensity volume, `spectral_####_processed.nii`, which is not used.

A batch is one strip of `grid_size_y` tiles. It is ready once every tile has its raw file and
its en-face maps and the files are stable (see the [watcher design](watcher_design_lsm_oct.md)).

#### Steps

1. **Detection**: `ops oct watch` emits `BATCH_READY` with the batch's files.
2. **Integrity and compression** (`archive-tile-batch`, when `archive_path` is set):
   * gzip each tile's raw file into the archive, named by `archive_tile_name_format`;
   * write a SHA-256 checksum next to each archive;
   * validate the archives;
   * optionally write BIDS sidecars;
   * emit `BATCH_ARCHIVED`.
3. **Archival upload** (`upload-to-dandi`): upload the archives (and sidecars) to DANDI, set
   `dandi_uploaded`, and emit `BATCH_DANDI_UPLOADED`.

### Mosaic level

A mosaic is all tiles of one slice and illumination (normal or tilted). When the watcher
dispatches a mosaic's last batch, it emits `MOSAIC_READY`, and `preview-enface-mosaic`:

1. **Collects the tiles.** These are the mosaic's aip, mip, ori, ret (and surf) tiles from the
   acquisition folder.
2. **Stitches each modality to a JPEG.** It uses linc-convert's `generate_tile_config` and
   `mosaic2d`:
   * the grid is the nominal one, snake by rows starting left-down, with the scan config's X/Y
     overlaps;
   * orientation is coloured by angle.
3. **Posts the JPEGs to Slack** for QC.
4. **Records the result.** It sets the mosaic's `enface_stitched` and emits
   `MOSAIC_ENFACE_STITCHED`.

### Slice level

Once every mosaic of the slice is stitched, `SLICE_READY` is emitted. Nothing listens yet.

### Spectral cleanup

With `delete_spectral_after_previews` on, `sweep-spectral-cleanup` deletes a slice's spectral
files as its last operation. The conditions are listed in
`opticstream/flows/psoct/spectral_cleanup_flow.py`:

* every mosaic is stitched;
* every tile has an archive and its hash;
* every batch's DANDI upload is done;
* no flow run for the slice is active.

The en-face maps are kept.

## Upload strategy

Uploads are handled by dedicated, event-triggered flows that run independently of the rest of
the pipeline:

* **Event-triggered**: `BATCH_ARCHIVED` starts the DANDI upload of the batch's archives.
* **Non-blocking**: uploads never hold up the watcher or the en-face stitch.
* **Isolated**: upload failures don't affect the other flows, and an upload can be rerun on its
  own (the manual `upload-to-dandi-tile-batch` deployment).
* **Switchable**: the `dandi-uploads-enabled` Prefect Variable turns uploads off without
  marking them done.

DANDI uploads use the `dandi` Python API with the nearest `dandiset.yaml`
(`opticstream/tasks/dandi_upload.py`). The deprecated LINC instance is refused.

## Folder structure

### Project directory structure

```text
{project_base_path}/
└─ slice-{slice_id:02d}/
   └─ acquisition_previews/
      ├─ mosaic_{mosaic_id:03d}_{aip,mip,ori,ret,surf}.jpg   # stitched en-face QC images
      ├─ mosaic_{mosaic_id:03d}_progress.json                 # stitch/upload checkpoint, tile source
      └─ spectral_deleted.json                                # written by spectral cleanup
```

### DANDI storage structure

```text
DANDISET/
└─ rawdata/
   └─ sub-{subject_id}/
      └─ ..._sample-slice{slice_id:04d}_acq-{acq}_chunk-{tile_id:04d}_OCT.nii.gz   # raw tiles
```

The archive layout follows `archive_path` and `archive_tile_name_format`. For BIDS
compatibility, use `<archive_path>/rawdata/sub-<subject_id>/micr`.
