"""
Event name constants following the design document naming convention.

All events follow the pattern: linc.opticstream.psoct.{hierarchy}.{state}

Current PS-OCT chain (see docs/developer/oct_events_and_state.md):

    watcher: BATCH_READY -> archive -> BATCH_ARCHIVED -> DANDI upload -> BATCH_DANDI_UPLOADED
    watcher: MOSAIC_READY (all batches ready) -> en-face stitch + Slack QC -> MOSAIC_ENFACE_STITCHED
    hook:    SLICE_READY (all mosaics of the slice en-face stitched)

Constants marked "not emitted" are kept for the processing that will replace the
removed MATLAB pipeline.
"""

# Batch-Level Events
BATCH_READY = "linc.opticstream.psoct.batch.ready"  # Watcher: every tile of the batch has its raw spectral file and en-face maps (triggers archiving)
BATCH_COMPLEXED = "linc.opticstream.psoct.batch.complexed"  # Not emitted: batch converted to complex data
BATCH_PROCESSED = "linc.opticstream.psoct.batch.processed"  # Not emitted: batch reconstructed
BATCH_ARCHIVED = "linc.opticstream.psoct.batch.archived"  # Raw tiles archived and compressed (triggers the DANDI upload)
BATCH_COMPLEX_ARCHIVED = "linc.opticstream.psoct.batch.complex_archived"  # Not emitted: complex tiles archived
BATCH_UPLOADED = "linc.opticstream.psoct.batch.uploaded"  # Not emitted; superseded by BATCH_DANDI_UPLOADED
BATCH_DANDI_UPLOADED = "linc.opticstream.psoct.batch.dandi_uploaded"  # Archived raw tiles uploaded to DANDI

# Mosaic-Level Events
MOSAIC_READY = "linc.opticstream.psoct.mosaic.ready"  # Watcher: every batch of the mosaic is ready (triggers the en-face stitch)
MOSAIC_VOLUME_STITCHED = "linc.opticstream.psoct.mosaic.volume_stitched"  # Not emitted: volume modalities stitched
MOSAIC_VOLUME_UPLOADED = "linc.opticstream.psoct.mosaic.volume_uploaded"  # Not emitted: stitched volumes uploaded
MOSAIC_ENFACE_STITCHED = "linc.opticstream.psoct.mosaic.enface_stitched"  # En-face maps stitched and posted to Slack for QC
MOSAIC_ENFACE_UPLOADED = "linc.opticstream.psoct.mosaic.enface_uploaded"  # Not emitted: stitched en-face maps uploaded

# Slice-Level Events
SLICE_READY = "linc.opticstream.psoct.slice.ready"  # All mosaics of the slice are en-face stitched
SLICE_REGISTERED = "linc.opticstream.psoct.slice.registered"  # Not emitted: slice registration complete
SLICE_OPTIC_AXIS_3D = "linc.opticstream.psoct.slice.optic_axis_3d"  # Two-view 3D optic axis fitted (triggered by SLICE_READY)
