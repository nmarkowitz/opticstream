---
title: OCT events and state management
---

# OCT events and state management

## Workflow orchestration and event model

### The PS-OCT chain

```text
ops oct watch (one watcher)
  batch ready: every tile has its raw spectral file and en-face maps, stable
    ├─ BATCH_READY ─► archive-tile-batch ─► BATCH_ARCHIVED ─► upload-to-dandi ─► BATCH_DANDI_UPLOADED
    └─ last batch of a mosaic ─► MOSAIC_READY
                                     └─► preview-enface-mosaic: stitch JPEGs, post to Slack
                                           ─► MOSAIC_ENFACE_STITCHED
                                           completion hook: every mosaic of the slice stitched
                                           ─► SLICE_READY  (no listener yet)
```

Each arrow after the watcher is a Prefect event and an event-triggered deployment served by
`ops oct serve all` (`ops oct run` starts both the deployments and the watcher). Flows never
call downstream flows directly, so uploads and QC never block the watcher.

There is no tile processing in the pipeline: the PS-OCT reconstruction that ran in MATLAB was
removed, and the en-face maps come from the acquisition software. Replacement processing will
hook into these events later.

### Flow granularity

* **Batch-level flows**: archiving of the raw tiles and their DANDI upload.
* **Mosaic-level flows**: the en-face stitch and Slack QC, once every batch is ready.
* **Slice-level**: `SLICE_READY` is emitted once every mosaic of the slice is stitched.
* **Uploads**: always isolated and event-triggered.

### Event-driven architecture

Downstream flows start from **Prefect events**, not synchronous waits:

* **Decoupling**: flows don't wait for downstream processing.
* **Resilience**: a failed downstream flow can be rerun without redoing upstream work.
* **Flexibility**: new listeners can subscribe to an event without changing its emitter.

## Event design

### Event naming convention

Events follow `linc.opticstream.psoct.{hierarchy}.{state}`, with hierarchy `batch`, `mosaic`
or `slice`. The constants are in `opticstream/events/psoct_events.py`; emitters are in
`psoct_event_emitters.py`.

### Event catalog

| Event | Emitted by | Triggers |
|---|---|---|
| `batch.ready` (`BATCH_READY`) | `ops oct watch`, once per complete, stable batch | `archive-tile-batch-event-flow` |
| `batch.archived` (`BATCH_ARCHIVED`) | `archive_tile_batch` after the gzip archives validate | `upload-to-dandi-batch-event-flow` |
| `batch.dandi_uploaded` (`BATCH_DANDI_UPLOADED`) | `upload_to_dandi_tile_batch` (milestone `dandi_uploaded`) | nothing yet |
| `mosaic.ready` (`MOSAIC_READY`) | `ops oct watch`, when the mosaic's last batch is dispatched | `preview-enface-mosaic-event-flow` |
| `mosaic.enface_stitched` (`MOSAIC_ENFACE_STITCHED`) | `preview-enface-mosaic` (milestone `enface_stitched`) | nothing yet |
| `slice.ready` (`SLICE_READY`) | `check_slice_ready_hook`, on completion of `preview-enface-mosaic` | nothing yet |

These constants are kept but nothing emits them now: `BATCH_COMPLEXED`, `BATCH_PROCESSED`,
`BATCH_COMPLEX_ARCHIVED`, `BATCH_UPLOADED` (superseded by `BATCH_DANDI_UPLOADED`),
`MOSAIC_VOLUME_STITCHED`, `MOSAIC_VOLUME_UPLOADED`, `MOSAIC_ENFACE_UPLOADED`,
`SLICE_REGISTERED`.

### When a batch and a mosaic are ready

* **Batch**: every one of its `grid_size_y` (or `grid_size_y_tilted`) tiles has:
  * its raw file (`spectral`, or `complex` when `tile_saving_type` is `complex`);
  * the en-face maps mapped in `acquisition.filename_modality_map`: aip, mip, ori, ret, and
    surf when mapped.

  The files must also be unchanged for `--stability-seconds`. `ops oct watch` refuses to start
  when `filename_pattern` has no `{modality}` or the maps are not mapped.
* **Mosaic**: batches 1..`grid_size_x` all have batch state, i.e. `BATCH_READY` has been emitted
  for each (`OCTMosaicStateView.all_batches_ready`). `MOSAIC_READY` does not wait for archiving
  or uploads.
* **Slice**: every one of `mosaics_per_slice` mosaics (2: normal and tilted; 3: normal, tiltPos
  and tiltNeg) has `enface_stitched` set (`OCTSliceStateView.all_mosaics_enface_stitched`).

### Event payloads

Every event carries the typed identifier (`batch_ident`, `mosaic_ident` or `slice_ident`),
which parses into `OCTBatchId` / `OCTMosaicId` / `OCTSliceId`. The resource carries
`linc.opticstream.project`, which deployment triggers match on when served for one project.

| Event | Extra payload keys |
|---|---|
| `BATCH_READY` | `file_list` (raw files and en-face maps), `project_base_path`, `force_rerun` (with `--force-resend`) |
| `BATCH_ARCHIVED` | `file_list` (archives and BIDS sidecars to upload) |
| `MOSAIC_READY` | `input_dir`, `acquisition` (label), `image_offset` (continuous numbering: tile 1 is image `1 + image_offset`), `project_base_path`, `force_rerun` |
| `MOSAIC_ENFACE_STITCHED` | `enface_outputs`: modality → JPEG path |

The event-flow wrappers (`*_event_flow`) turn the payload into flow parameters; the scan config
comes from the project's `PSOCTScanConfig` block.

## State management and observability

Project state lives in PostgreSQL (see the [state design](prefect_state_design.md)). Each
level has a `processing_state` (pending, running, completed, failed) and boolean milestones:

| Level | Milestones | Set by |
|---|---|---|
| Batch | `archived` | `archive_tile_batch` |
| | `dandi_uploaded` | `upload_to_dandi_tile_batch` (skipped, and not set, when the `dandi-uploads-enabled` Variable is false) |
| Mosaic | `enface_stitched` | `preview-enface-mosaic` |

* **Batch state** is created by the watcher when it emits `BATCH_READY`, and marked completed
  then. A recorded batch is never dispatched again unless `--force-resend` is given.
* **Mosaic processing state** follows `preview-enface-mosaic`: running while it stitches,
  completed once `MOSAIC_ENFACE_STITCHED` is emitted, failed on an error. A completed mosaic is
  skipped unless `force_rerun`.
* **Old rows**: state saved by earlier versions still loads. Removed fields (`complexed`,
  `enface_processed`, `volume_stitched`, `registered`, ...) are ignored, and the old batch
  `uploaded` flag reads as `dandi_uploaded`.
* **Resets**: `reset_archived` also clears `dandi_uploaded`.

`ops oct progress <project>` shows, per slice and mosaic label, the batches archived, the
batches uploaded to DANDI, and the stitch status ("done", "stitching" once every batch is
ready, or "n/N batches"). `ops oct state show|reset|mark` inspect and edit the rows.

### Prefect artifacts

Prefect artifacts give human-readable progress tables in the Prefect UI. They are published by
the completion hooks of the archive, upload and stitch flows (`hooks/publish_hooks.py`):

* **Per-mosaic artifact** (`{project}-mosaic-{id}-progress`): one row per batch, showing
  processing state, archived and DANDI uploaded.
* **Project artifact** (`{project}-all-mosaics-progress`): one row per mosaic, showing batches,
  archived, DANDI uploaded and en-face stitched.

### Slack

* **En-face QC**: `preview-enface-mosaic` posts the mosaic's JPEGs (aip, mip, orientation,
  retardance, surface) when the `slack-notifications-enabled` Variable is on. Uploads are
  checkpointed per modality in the mosaic's `progress.json`. If any upload fails, the flow
  fails and does not emit `MOSAIC_ENFACE_STITCHED`; a rerun posts only the missing ones.
* **Failures**: flows notify through `slack_notification_hook` on failure.
* **Reused file numbers**: the watcher warns through the webhook when files appear for a batch
  that was already recorded.
