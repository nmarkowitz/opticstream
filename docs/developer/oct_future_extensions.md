---
title: OCT future extensions
---

# OCT future extensions

## Replacing the removed MATLAB processing

The MATLAB reconstruction (spectral → complex → volumes → en-face maps), Fiji tile-coordinate
stitching, 3D volume stitching and slice registration were removed. The pipeline now archives
the raw tiles and stitches the acquisition's own en-face maps for QC. Replacement processing can
subscribe to the events that are kept:

* **Batch processing**: on `BATCH_READY`; may emit `BATCH_COMPLEXED` / `BATCH_PROCESSED`.
* **Mosaic stitching**: on `MOSAIC_READY` or `MOSAIC_ENFACE_STITCHED`; may emit
  `MOSAIC_VOLUME_STITCHED`, `MOSAIC_VOLUME_UPLOADED` and `MOSAIC_ENFACE_UPLOADED`.
* **Slice registration**: on `SLICE_READY`; may emit `SLICE_REGISTERED`.
* **Building blocks**: the numpy ports in `opticstream.data_processing.psoct_recon` and the
  stitching helpers in `opticstream.data_processing.stitch`.
* **Bookkeeping**: a new state milestone needs a rule in the spectral cleanup's
  `MILESTONE_RULES`.

## Enhanced retry policies

Possible future work:

* **Flag file-based retries**: Add retry policies that check flag-file state before retrying
* **Intelligent retries**: Retry only failed work, not completed work
* **Exponential backoff**: Implement exponential backoff for retries
* **Failure analysis**: Analyze failure patterns to improve retry strategies

## Real-time dashboarding

Ideas for richer observability beyond Prefect UI:

* **Additional dashboards**: Integrate real-time dashboarding tools (e.g., Grafana, custom dashboards)
* **Processing metrics**: Track processing metrics (throughput, latency, error rates)
* **Resource monitoring**: Monitor resource utilization (CPU, memory, disk, network)
* **Custom visualizations**: Custom visualizations for processing progress and QC results

## Summary

The OCT design provides a robust, scalable framework for distributed OCT data processing. The system is built on several key architectural principles:

* **Event-driven orchestration**: Downstream flows are triggered by events, not synchronous waits, enabling decoupling, scalability, and resilience
* **Hierarchical data organization**: Clear hierarchy of Tile → Mosaic → Slice → All-Slices, with tiles as the atomic data unit
* **Batches as acquisition strips**: a batch is one strip of `grid_size_y` tiles, the unit the watcher detects, archives and uploads
* **PostgreSQL project state**: project state rows are the source of truth for processing state, enabling idempotency and crash recovery
* **Hybrid host strategy**: Optimize for different workload characteristics (high I/O vs compute-intensive)

