"""Delete a slice's raw spectral tiles, always as the slice's last operation.

sweep-spectral-cleanup (served every SWEEP_INTERVAL_SECONDS by `ops oct serve all
<project>`) deletes a slice's spectral files once all of these hold:

1. The acquisition preview has finished for every mosaic of the slice. It records
   each mosaic's input folder, acquisition label and image range in the mosaic's
   progress.json, which is how the files are found.
2. With archive_path set, every tile of the slice has an archive copy and hash.
3. Every milestone of the slice, its mosaics and its batches that this block's
   settings produce (MILESTONE_RULES) is done: processing, stitching, registration,
   archiving and DANDI uploads. Nothing in the slice's state is running or failed.
4. No Prefect flow run that refers to the slice is unfinished or ended within
   QUIET_SECONDS. The quiet window gives events emitted at the end of a run time to
   create the runs they trigger.

New work cannot slip past the deletion. A state milestone field without a rule
blocks deletion until MILESTONE_RULES says when it is produced (tests check that
every field has one). Rule 4 covers any flow whose parameters carry the slice's
identifiers (an ident or payload with project_name and slice_id), including flows
added later. A slice whose files were deleted gets a marker file and is skipped.
"""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from prefect import flow
from prefect.logging import get_run_logger

from opticstream.config.psoct_scan_config import PSOCTScanConfigModel, get_psoct_scan_config
from opticstream.flows.psoct.acquisition_preview_flow import list_names, preview_dir, progress_path
from opticstream.flows.psoct.utils import (
    first_mosaic_for_slice,
    get_slice_paths,
    mosaic_context_from_ids,
)
from opticstream.state.oct_project_state import (
    OCT_STATE_SERVICE,
    OCTBatchStateView,
    OCTMosaicId,
    OCTMosaicStateView,
    OCTSliceStateView,
)
from opticstream.state.project_state_core import ProcessingState
from opticstream.utils.oct_input_naming import compile_pattern

SWEEP_INTERVAL_SECONDS = 300
QUIET_SECONDS = 120
DELETED_MARKER = "spectral_deleted.json"
# Cleanup runs refer to the slice too; they never block each other.
CLEANUP_FLOWS = ("delete-slice-spectral", "sweep-spectral-cleanup")
ACTIVE_STATES = ("SCHEDULED", "PENDING", "RUNNING", "PAUSED", "CANCELLING")
TERMINAL_STATES = ("COMPLETED", "FAILED", "CANCELLED", "CRASHED")


def _matlab(config):
    return config.matlab_processing_enabled


def _archive(config):
    return bool(config.archive_path)


def _complex_archive(config):
    """process_tile_batch archives (and BATCH_COMPLEX_ARCHIVED uploads) complex tiles."""
    from opticstream.flows.psoct.tile_batch_process_flow import _determine_processing_mode

    mode = _determine_processing_mode(tile_saving_type=config.acquisition.tile_saving_type)
    return (_matlab(config) and _archive(config) and config.processing.save_complex_outputs
            and mode == "spectral")


def _volumes(config):
    return _matlab(config) and config.processing.save_volume_outputs and config.stitch_3d_volumes


def _never(config):
    return False


# When each boolean state milestone is produced. Every bool field of the batch,
# mosaic and slice state views needs an entry; one without blocks deletion.
MILESTONE_RULES = {
    "batch": {
        "enface_processed": _matlab,
        "archived": _archive,
        # BATCH_ARCHIVED triggers the raw-tile DANDI upload.
        "uploaded": _archive,
        "complex_uploaded": _complex_archive,
        # No flow sets these.
        "complexed": _never,
        "volume_processed": _never,
    },
    "mosaic": {
        "enface_stitched": _matlab,
        "enface_uploaded": _matlab,
        "volume_stitched": _volumes,
        "volume_uploaded": _volumes,
    },
    "slice": {
        "registered": _matlab,
        # No flow sets it.
        "uploaded": _never,
    },
}
# Levels whose processing_state must reach completed: MATLAB batch processing,
# mosaic stitching (stitch-volume marks it, also when skipping) and registration.
COMPLETION_RULES = {"batch": _matlab, "mosaic": _matlab, "slice": _matlab}
STATE_VIEWS = {"batch": OCTBatchStateView, "mosaic": OCTMosaicStateView,
               "slice": OCTSliceStateView}


def milestone_fields(level):
    return sorted(name for name, field in STATE_VIEWS[level].model_fields.items()
                  if field.annotation is bool)


def finished_mosaics(config, slice_id):
    """Mosaic id -> recorded source of each finished acquisition preview of the slice.

    None while any mosaic of the slice has no finished acquisition preview.
    """
    first = first_mosaic_for_slice(slice_id, config.mosaics_per_slice)
    sources = {}
    for mosaic_id in range(first, first + config.mosaics_per_slice):
        ident = OCTMosaicId(project_name=config.project_name, slice_id=slice_id,
                            mosaic_id=mosaic_id)
        try:
            progress = json.loads(progress_path(config, ident).read_text())
        except (FileNotFoundError, ValueError):
            return None
        if not progress.get("complete") or "source" not in progress:
            return None
        sources[mosaic_id] = progress["source"]
    return sources


def archived_tile(config, slice_id, mosaic_id, tile):
    """Archive copy of one raw tile (as archive_tile_batch names it)."""
    context = mosaic_context_from_ids(
        slice_id=slice_id, mosaic_id=mosaic_id, mosaics_per_slice=config.mosaics_per_slice,
        acquisition_mosaic_map=config.acquisition.acquisition_mosaic_map)
    path = Path(config.archive_path) / config.archive_tile_name_format.format(
        project_name=config.project_name, slice_id=slice_id, tile_id=tile,
        acq=context.acq_for_filenames)
    return path if path.suffix.lower() == ".gz" else path.with_name(path.name + ".gz")


def unarchived(config, slice_id, sources):
    """Why the slice's raw tiles are not all archived yet; empty when they are.

    A tile counts as archived once its .sha256 exists (archive_file writes it after
    the gzip). Counting tiles rather than batches keeps slices batched under an
    earlier grid setting eligible. Empty when archive_path is unset.
    """
    if not config.archive_path:
        return []
    reasons = []
    for mosaic_id, source in sources.items():
        missing = [tile for tile in range(1, source["tiles"] + 1)
                   if not archived_tile(config, slice_id, mosaic_id, tile)
                   .with_suffix(".sha256").is_file()]
        if missing:
            reasons.append(f"mosaic {mosaic_id}: {len(missing)} tiles have no archive "
                           f"(first: tile {missing[0]})")
    return reasons


def _unfinished(label, view, fields, complete):
    if view is None:
        return [f"{label} has no state"] if fields or complete else []
    reasons = []
    missing = [name for name in fields if not getattr(view, name)]
    if missing:
        reasons.append(f"{label} not {', '.join(missing)}")
    state = view.processing_state
    if state in (ProcessingState.RUNNING, ProcessingState.FAILED) or (
            complete and state != ProcessingState.COMPLETED):
        reasons.append(f"{label} is {state.value}")
    return reasons


def pending_milestones(config, slice_id, slice_view):
    """Why the slice's state milestones are not all done; empty when they are."""
    reasons = [f"no cleanup rule for {level}.{name}; add it to MILESTONE_RULES"
               for level in STATE_VIEWS for name in milestone_fields(level)
               if name not in MILESTONE_RULES[level]]
    fields = {level: [name for name, rule in rules.items() if rule(config)]
              for level, rules in MILESTONE_RULES.items()}
    complete = {level: rule(config) for level, rule in COMPLETION_RULES.items()}
    reasons += _unfinished(f"slice {slice_id}", slice_view, fields["slice"], complete["slice"])
    batch_work = bool(fields["batch"]) or complete["batch"]
    first = first_mosaic_for_slice(slice_id, config.mosaics_per_slice)
    for mosaic_id in range(first, first + config.mosaics_per_slice):
        mosaic = slice_view.mosaics.get(mosaic_id) if slice_view else None
        label = f"mosaic {mosaic_id}"
        reasons += _unfinished(label, mosaic, fields["mosaic"], complete["mosaic"])
        batches = mosaic.batches if mosaic else {}
        if batch_work and not batches:
            reasons.append(f"{label} has no batch state")
        for batch_id, batch in sorted(batches.items()):
            reasons += _unfinished(f"{label} batch {batch_id}", batch, fields["batch"],
                                   complete["batch"])
    return reasons


def refers_to_slice(parameters, project_name, slice_id):
    """Whether flow run parameters carry this slice's identifiers.

    Matches any mapping with slice_id (idents, payloads) under the project, where
    the project is the mapping's own project_name or the nearest enclosing one,
    starting from a top-level project_name or config.project_name.
    """
    def walk(value, project):
        if isinstance(value, dict):
            project = value.get("project_name", project)
            try:
                if project == project_name and int(value["slice_id"]) == slice_id:
                    return True
            except (KeyError, TypeError, ValueError):
                pass
            return any(walk(item, project) for item in value.values())
        if isinstance(value, (list, tuple)):
            return any(walk(item, project) for item in value)
        return False

    parameters = parameters or {}
    config = parameters.get("config")
    project = parameters.get("project_name") or (
        config.get("project_name") if isinstance(config, dict) else None)
    return walk(parameters, project)


def slice_activity(project_name, slice_id, quiet_seconds=QUIET_SECONDS, page=200):
    """Flow runs that refer to the slice and are unfinished or ended within quiet_seconds."""
    from prefect.client.orchestration import get_client
    from prefect.client.schemas.filters import (
        FlowFilter, FlowFilterName, FlowRunFilter, FlowRunFilterState,
        FlowRunFilterStateType,
    )
    from prefect.client.schemas.sorting import FlowRunSort

    since = datetime.now(timezone.utc) - timedelta(seconds=quiet_seconds)
    runs = []
    with get_client(sync_client=True) as client:
        cleanup_ids = {f.id for f in client.read_flows(
            flow_filter=FlowFilter(name=FlowFilterName(any_=list(CLEANUP_FLOWS))))}

        def read(states, sort):
            return lambda offset: client.read_flow_runs(
                flow_run_filter=FlowRunFilter(state=FlowRunFilterState(
                    type=FlowRunFilterStateType(any_=list(states)))),
                sort=sort, limit=page, offset=offset)

        for fetch, recent_only in ((read(ACTIVE_STATES, FlowRunSort.ID_DESC), False),
                                   (read(TERMINAL_STATES, FlowRunSort.END_TIME_DESC), True)):
            offset = 0
            while True:
                batch = fetch(offset)
                if recent_only:
                    kept = [r for r in batch if r.end_time and r.end_time >= since]
                    runs += kept
                    if len(kept) < len(batch):
                        break
                else:
                    runs += batch
                if len(batch) < page:
                    break
                offset += page
    busy, seen = [], set()
    for run in runs:
        if run.id in seen or run.flow_id in cleanup_ids:
            continue
        seen.add(run.id)
        if refers_to_slice(run.parameters, project_name, slice_id):
            state = run.state_type.value if run.state_type else "unknown"
            busy.append(f"flow run {run.name} ({state})")
    return busy


def cleanup_blockers(config, slice_id):
    """(sources, reasons): reasons is empty when the spectral files may go now.

    sources is None while an acquisition preview of the slice is unfinished.
    """
    sources = finished_mosaics(config, slice_id)
    if sources is None:
        return None, ["acquisition previews not finished for every mosaic"]
    slice_view = OCT_STATE_SERVICE.peek_slice_by_parts(config.project_name, slice_id=slice_id)
    reasons = unarchived(config, slice_id, sources)
    reasons += pending_milestones(config, slice_id, slice_view)
    if not reasons:
        reasons = slice_activity(config.project_name, slice_id)
    return sources, reasons


def spectral_files(config, source, slice_id):
    """Spectral files in one finished mosaic's image range and input folder."""
    acq = config.acquisition
    regex = compile_pattern(acq.filename_pattern)
    root = Path(source["input_dir"])
    first = source["image_offset"] + 1
    last = source["image_offset"] + source["tiles"]
    found = []
    for name in list_names(root):
        match = regex.fullmatch(name)
        if match is None:
            continue
        values = match.groupdict()
        label = values.get("modality") or acq.filename_default_modality
        if acq.filename_modality_map.get(label) != "spectral":
            continue
        if values.get("acq", source["acquisition"]) != source["acquisition"]:
            continue
        if int(values.get("slice", slice_id)) != slice_id:
            continue
        if first <= int(values["image"]) <= last:
            found.append(root / name)
    return sorted(found)


def deleted_marker(config, slice_id):
    slice_path, *_ = get_slice_paths(config.project_base_path, slice_id)
    return slice_path / "acquisition_previews" / DELETED_MARKER


def candidate_slices(config):
    """Slices with acquisition previews whose spectral files were not deleted yet."""
    root = Path(config.project_base_path)
    slices = []
    for folder in sorted(root.glob("slice-*")):
        try:
            slice_id = int(folder.name.removeprefix("slice-"))
        except ValueError:
            continue
        previews = preview_dir(config, OCTMosaicId(
            project_name=config.project_name, slice_id=slice_id, mosaic_id=1))
        if previews.is_dir() and not deleted_marker(config, slice_id).exists():
            slices.append(slice_id)
    return slices


@flow(name="delete-slice-spectral")
def delete_slice_spectral(config: PSOCTScanConfigModel, slice_id: int) -> list[str]:
    """Delete the slice's spectral tiles if every other operation of the slice is done.

    Does nothing while any condition in this module's docstring is unmet. Files
    already gone are skipped, so running it again is safe. Ignores
    delete_spectral_after_previews, so it can be run by hand for one slice.
    """
    logger = get_run_logger()
    sources, reasons = cleanup_blockers(config, slice_id)
    if reasons:
        logger.info("Slice %s: keeping spectral files: %s", slice_id, "; ".join(reasons[:10]))
        return []
    deleted, failed = [], []
    for source in sources.values():
        for path in spectral_files(config, source, slice_id):
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            except OSError as error:
                failed.append(f"{path}: {error}")
                continue
            deleted.append(str(path))
    logger.info("Slice %s: deleted %d spectral files", slice_id, len(deleted))
    if failed:
        raise RuntimeError(f"Could not delete {len(failed)} spectral files: "
                           + "; ".join(failed[:5]))
    marker = deleted_marker(config, slice_id)
    marker.write_text(json.dumps({"deleted_at": datetime.now().isoformat(),
                                  "files": len(deleted), "sources": sources}, indent=2))
    return deleted


@flow(name="sweep-spectral-cleanup")
def sweep_spectral_cleanup(project_name: str) -> dict[int, int]:
    """Delete spectral files of each slice whose other operations are all done.

    Returns slice id -> number of files deleted. Does nothing unless the block's
    delete_spectral_after_previews is true.
    """
    logger = get_run_logger()
    config = get_psoct_scan_config(project_name)
    if not config.delete_spectral_after_previews:
        logger.info("delete_spectral_after_previews is off for %s", project_name)
        return {}
    results = {}
    for slice_id in candidate_slices(config):
        try:
            _, reasons = cleanup_blockers(config, slice_id)
            if reasons:
                logger.info("Slice %s: keeping spectral files: %s", slice_id,
                            "; ".join(reasons[:10]))
                continue
            results[slice_id] = len(delete_slice_spectral(config=config, slice_id=slice_id))
        except Exception:
            logger.exception("Spectral cleanup of slice %s failed", slice_id)
    return results


def to_deployment(*, project_name=None, deployment_name="local", extra_tags=()):
    """Manual delete-slice-spectral, plus the scheduled sweep for one project."""
    tags = ["spectral-cleanup", *extra_tags]
    deployments = [delete_slice_spectral.to_deployment(
        name=deployment_name, tags=tags, concurrency_limit=1)]
    if project_name is not None:
        deployments.append(sweep_spectral_cleanup.to_deployment(
            name=deployment_name, tags=tags, interval=SWEEP_INTERVAL_SECONDS,
            parameters={"project_name": project_name}, concurrency_limit=1))
    return deployments
