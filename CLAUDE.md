# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

OpticStream is a set of Prefect 3 workflows for processing large microscopy datasets. It runs two pipelines: **LSM** (light-sheet strips → channels → volumes) and **PS-OCT** (tile batches → mosaics → slices). The CLI is `opticstream`, also available as `ops` (Cyclopts, `opticstream/cli`).

## Commands

```bash
uv sync --extra dev                  # install (Python >=3.11; git-pinned deps: linc-convert, nifti-zarr)
uv run pytest -ra                    # unit tests (integration tests are excluded by default via addopts)
uv run pytest tests/test_state_guards.py::TestName::test_name   # single test
uv run pytest -o addopts= -m integration -ra   # integration tests; need a Prefect server + Postgres:
docker compose --profile server up -d          #   Prefect at :4200, then: prefect config set PREFECT_API_URL=http://127.0.0.1:4200/api
uv run ruff check opticstream        # lint (ruff is in dev extras; no project-specific ruff config)
mkdocs serve                         # docs (mkdocs.yml, docs/)
```


## Architecture

**Event-driven flow graph.** Flows do not call downstream flows directly. Each stage emits a Prefect event named `linc.opticstream.{pipeline}.{hierarchy}.{state}` (constants live in `opticstream/events/{lsm,psoct}_events.py`, and emitters in `*_event_emitters.py`). Deployments subscribe to those events through `get_event_trigger` / `create_event_deployment` (`opticstream/utils/deployment_utils.py`), and Jinja templates map the event payload into flow parameters. For example, PS-OCT runs `batch.ready → archive → batch.archived → DANDI upload → batch.dandi_uploaded`, and `mosaic.ready → en-face stitch + Slack QC → mosaic.enface_stitched → slice.ready → 3D optic axis (opt-in)` (details below). Uploads always run as separate event-triggered flows, so they never block compute. Deployments are served through `ops lsm serve` / `ops oct serve all` (`ops oct run` serves and watches together), and watchers (`ops lsm|oct watch`, `opticstream/utils/directory_watch.py`, `polling_watcher.py`) watch acquisition directories and emit the first events.

**Payload conventions.** Event payloads carry typed identifiers such as `mosaic_ident` and `strip_ident`, which parse into `OCTMosaicId`, `LSMStripId`, and so on. Most processing parameters come from the project's scan-config **Prefect Block**: `PSOCTScanConfig` saved as `"{project_name}-psoct-config"`, or `LSMScanConfig` saved as `"{project_name}-lsm-config"`, both in `opticstream/config/`. Fields removed from a config model must be added to its legacy-key drop list (`REMOVED_FIELDS` in `psoct_scan_config.py`) so saved blocks still load. `force_rerun` in a payload bypasses the skip guards.

**Project state (PostgreSQL).** `opticstream/state/` stores per-project state as JSONB rows keyed by `(project_type, project_name)` and accessed through a Prefect `SqlAlchemyConnector` block (`project_state_postgres.py`). Every mutation takes a project-scoped Prefect global concurrency lock (limit 1), then loads, mutates, and saves. The services are `OCT_STATE_SERVICE` and `LSM_STATE_SERVICE`, and they expose three kinds of access:
- `open_*`: locked context manager that yields a **mutable** model and saves on exit.
- `read_*`: locked read that returns a frozen **View** model.
- `peek_*`: unlocked, best-effort read.

Mutable models only exist inside `open_*` scopes; use `to_view()` to take a snapshot. See `docs/developer/prefect_state_design.md`.

**Idempotency / milestones.** Flows call `state_guards.should_skip_run` / `enter_flow_stage` to skip work that is already done or to restart it. Milestone decorators (`state/milestone_wrappers_{psoct,lsm}.py`, built on `milestone_runtime.guarded_milestone`) set a boolean field through `set_<field>()` on success and optionally emit the next event. When you add a milestone field, the state model needs matching `set_<field>` and `reset_<field>` methods. Flow hooks in `opticstream/hooks/` (such as `check_mosaic_ready_hook` and `check_slice_ready_hook`) check whether a parent level is complete and emit its `ready` event. Other hooks handle Slack notifications and publishing artifacts.

**PS-OCT chain.** There is no tile reconstruction in the pipeline: the MATLAB processing (psoct-toolbox), Fiji stitching, volume stitching and slice registration were removed, and replacement processing will subscribe to the events later (all event constants are kept, some unemitted). The steps are:

1. `ops oct watch` (one watcher, `cli/oct/watch.py`) counts a tile once it has its raw spectral file **and** the acquisition's en-face maps (aip/mip/ori/ret, plus surf when mapped in `acquisition.filename_modality_map`). It emits `BATCH_READY` for each complete, stable batch and records the batch. When it records a mosaic's last batch, it emits `MOSAIC_READY` with `input_dir`, `acquisition` and `image_offset`.
2. `BATCH_READY` → `tile_batch_archive_flow` → `BATCH_ARCHIVED` → `tile_batch_upload_flow` (milestone `dandi_uploaded`, event `BATCH_DANDI_UPLOADED`).
3. `MOSAIC_READY` → `acquisition_preview_flow.preview_enface_mosaic`. It stitches the maps into JPEGs with linc-convert `mosaic2d`, posts them to Slack, and only then sets `enface_stitched` and emits `MOSAIC_ENFACE_STITCHED`.
4. Its `check_slice_ready_hook` emits `SLICE_READY` once all `mosaics_per_slice` mosaics are stitched.
   `SLICE_READY` → `optic_axis_3d_flow.fit_optic_axis_3d_slice` (opt-in via the block's `optic_axis_3d.enabled`). It lists the slice's en-face tiles as the previews found them, runs `data_processing/optic_axis_3d/run_3daxis.jl` with Julia/PSOCTRec, then sets the slice milestone `optic_axis_3d` and emits `SLICE_OPTIC_AXIS_3D`.
5. `spectral_cleanup_flow` deletes a slice's spectral files last; every state milestone needs a `MILESTONE_RULES` entry there.

`data_processing/psoct_recon` (numpy ports) and `data_processing/stitch` are kept as building blocks but are unused by the flows.

**Uploads.** `tasks/dandi_upload.py` handles DANDI and LINC uploads, and `tasks/archive_file.py` handles archiving.

## Notes

- Dependencies are pinned to specific git commits in `pyproject.toml`. Local editable overrides go in `[tool.uv.sources]` (commented out by default). Don't commit machine-specific `path =` entries.
- Deeper design docs are in `docs/developer/`: `oct_*.md`, `watcher_design_lsm_oct.md`, and `prefect_state_design.md`. Concept docs are in `docs/concepts/`.
