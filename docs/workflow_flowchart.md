# OCT Pipeline Workflow Flowchart

This document gives a visual representation of the event-driven PS-OCT workflow.

## Workflow Overview

The pipeline handles OCT data in a hierarchical structure:
- **Batch level**: one strip of `grid_size_y` tiles; each tile is a raw spectral file plus the
  acquisition's en-face maps
- **Mosaic level**: all batches of one slice and illumination (normal or tilted)
- **Slice level**: the slice's mosaics (2: normal + tilted; 3: normal, tiltPos, tiltNeg)

The PS-OCT reconstruction that ran in MATLAB was removed. The pipeline archives and uploads the
raw tiles and stitches the acquisition's en-face maps for QC. Replacement processing will hook
into these events later.

## Flowchart

```mermaid
flowchart TD
    Watch([ops oct watch]) --> CheckBatch{Every tile of the batch has<br/>spectral + aip/mip/ori/ret maps,<br/>files stable?}
    CheckBatch -->|No| Watch
    CheckBatch -->|Yes| BatchReady[Emit: linc.opticstream.psoct.batch.ready<br/>record batch state]

    BatchReady --> Archive[archive_tile_batch_flow<br/>gzip + sha256 + BIDS sidecars]
    Archive --> BatchArchived[Emit: linc.opticstream.psoct.batch.archived]
    BatchArchived --> Upload[upload_to_dandi_tile_batch]
    Upload --> BatchUploaded[Emit: linc.opticstream.psoct.batch.dandi_uploaded<br/>milestone dandi_uploaded]

    BatchReady --> CheckMosaic{All grid_size_x batches<br/>of the mosaic recorded?}
    CheckMosaic -->|No| Watch
    CheckMosaic -->|Yes| MosaicReady[Emit: linc.opticstream.psoct.mosaic.ready<br/>input_dir, acquisition, image_offset]

    MosaicReady --> Stitch[preview_enface_mosaic<br/>linc-convert mosaic2d JPEGs]
    Stitch --> Slack[Post JPEGs to Slack for QC]
    Slack --> MosaicStitched[Emit: linc.opticstream.psoct.mosaic.enface_stitched<br/>milestone enface_stitched]

    MosaicStitched --> CheckSlice{All mosaics_per_slice mosaics<br/>enface_stitched?}
    CheckSlice -->|No| Wait[Wait for the slice's other mosaics]
    CheckSlice -->|Yes| SliceReady[Emit: linc.opticstream.psoct.slice.ready]
    SliceReady --> Later[Future slice processing]

    classDef eventNode fill:#e1f5ff,stroke:#01579b,stroke-width:2px
    classDef conditionNode fill:#fff3e0,stroke:#e65100,stroke-width:2px
    classDef taskNode fill:#f3e5f5,stroke:#4a148c,stroke-width:2px

    class BatchReady,BatchArchived,BatchUploaded,MosaicReady,MosaicStitched,SliceReady eventNode
    class CheckBatch,CheckMosaic,CheckSlice conditionNode
    class Archive,Upload,Stitch,Slack taskNode
```

## Event Flow Details

### Batch-Level Events

1. **Batch ready** (`linc.opticstream.psoct.batch.ready`)
   - **Emitted by**: `ops oct watch`
   - **Condition**: every tile of the batch has its raw file and en-face maps, and the
     batch's files have been unchanged for `--stability-seconds`
   - **Triggers**: `archive_tile_batch_event_flow`

2. **Batch archived** (`linc.opticstream.psoct.batch.archived`)
   - **Emitted by**: `archive_tile_batch` once the archives validate
   - **Triggers**: `upload_to_dandi_batch_event_flow`

3. **Batch DANDI uploaded** (`linc.opticstream.psoct.batch.dandi_uploaded`)
   - **Emitted by**: `upload_to_dandi_tile_batch` (sets `dandi_uploaded`)
   - **Triggers**: nothing yet

### Mosaic-Level Events

1. **Mosaic ready** (`linc.opticstream.psoct.mosaic.ready`)
   - **Emitted by**: `ops oct watch`, when it records the mosaic's last batch
   - **Triggers**: `preview_enface_mosaic_event_flow`

2. **Mosaic en-face stitched** (`linc.opticstream.psoct.mosaic.enface_stitched`)
   - **Emitted by**: `preview_enface_mosaic`, after the JPEGs are stitched and posted to Slack
   - **Triggers**: nothing yet; the flow's completion hook checks the slice

### Slice-Level Events

1. **Slice ready** (`linc.opticstream.psoct.slice.ready`)
   - **Emitted by**: `check_slice_ready_hook`, on completion of `preview_enface_mosaic`
   - **Condition**: every one of the slice's `mosaics_per_slice` mosaics is `enface_stitched`
   - **Triggers**: nothing yet

Defined but not emitted: `batch.complexed`, `batch.processed`, `batch.complex_archived`,
`batch.uploaded`, `mosaic.volume_stitched`, `mosaic.volume_uploaded`,
`mosaic.enface_uploaded`, `slice.registered`.

## Event-Driven Architecture Benefits

- **Decoupling**: Flows are independent and triggered by events
- **Scalability**: Multiple instances can process different batches/mosaics simultaneously
- **Resilience**: Failed flows can be retried without affecting others
- **Monitoring**: Events provide clear progress tracking at each level
- **Flexibility**: Easy to add new event listeners without modifying existing flows
