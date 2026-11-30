---
title: Flows and state models
---

# Flows and state models

OpticStream orchestrates both LSM and PS-OCT pipelines using Prefect flows and
hierarchical project state services.

## Flow families

### LSM flow modules (`opticstream.flows.lsm`)

Primary flow entrypoints include:

- `archive_tile_batch_flow` / `archive_tile_batch_event_flow` (`tile_batch_archive_flow.py`,
  on `BATCH_READY`)
- `upload_to_dandi_tile_batch` / `upload_to_dandi_batch_event_flow`
  (`tile_batch_upload_flow.py`, on `BATCH_ARCHIVED`)
- `preview_enface_mosaic` / `preview_enface_mosaic_event_flow`
  (`acquisition_preview_flow.py`, on `MOSAIC_READY`)
- `delete_slice_spectral` / `sweep_spectral_cleanup` (`spectral_cleanup_flow.py`)

## State hierarchies

State is stored as project JSON in PostgreSQL and accessed through strongly
typed service APIs.

- LSM hierarchy: `project -> slice -> channel -> strip`
- PS-OCT hierarchy: `project -> slice -> mosaic -> batch`

Core lifecycle status uses `ProcessingState`:

- `pending`
- `running`
- `completed`
- `failed`

## Event model

Canonical event names follow:

- PS-OCT: `linc.opticstream.psoct.{batch|mosaic|slice}.{state}`
- LSM: `linc.opticstream.lsm.{strip|channel}.{state}`

Examples:

- `linc.opticstream.psoct.batch.ready`
- `linc.opticstream.psoct.mosaic.enface_stitched`
- `linc.opticstream.lsm.strip.ready`
- `linc.opticstream.lsm.channel.volume_uploaded`

