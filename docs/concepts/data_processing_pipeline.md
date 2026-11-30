---
title: Data processing pipeline
---

# Data processing pipeline

The data processing pipeline combines lower-level numeric/image utilities in
`opticstream.data_processing` with Prefect flow orchestration in
`opticstream.flows`.

## LSM processing stages

Typical strip processing stages are:

- watch/discovery (`opticstream cli lsm watch`) -> strip identity parsing
- strip conversion/compression (`opticstream.flows.lsm.strip_process_flow`)
- optional MIP generation and archive handling
- channel-level stitching (`opticstream.flows.lsm.channel_process_flow`)
- optional channel volume stitching/upload (`channel_volume_flow.py`,
  `channel_upload_flow.py`)

## PS-OCT processing stages

The PS-OCT reconstruction that ran in MATLAB was removed; the en-face maps come from the
acquisition software. The stages are:

- batch discovery from spectral files and en-face maps (`opticstream oct watch`, `BATCH_READY`)
- raw-tile archive and DANDI upload (`tile_batch_archive_flow.py`, `tile_batch_upload_flow.py`)
- mosaic en-face stitch and Slack QC (`acquisition_preview_flow.py`, on `MOSAIC_READY`)
- `SLICE_READY` once every mosaic of a slice is stitched (no listener yet)
- spectral cleanup (`spectral_cleanup_flow.py`)

## Data-processing utility modules

Lower-level PS-OCT modules kept for the replacement processing (not used by the current
flows):

- `opticstream.data_processing.psoct_recon` (numpy ports of spectral → complex → volume → enface)
- `opticstream.data_processing.stitch` (tile grids, coordinate fitting, Fiji helpers, blending)

Used by the current flows:

- `opticstream.data_processing.qc.convert_image`
- linc-convert `generate_tile_config` / `mosaic2d` (en-face stitch)

These modules are intentionally lower-level; pipeline sequencing, retries, and
state transitions happen in Prefect flow modules.

