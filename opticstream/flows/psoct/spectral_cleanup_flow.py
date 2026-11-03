"""Delete a slice's raw spectral tiles once its acquisition previews and archive are done.

preview-enface-acquisition records each finished mosaic (input folder, acquisition
label, image range) in the mosaic's progress.json. When every mosaic of the slice
has finished and, with archive_path set, every tile of the slice is archived,
delete-slice-spectral removes the spectral files in those image ranges. Enface
maps and every other file are kept. It runs after each acquisition preview and
each batch archive, so whichever finishes last triggers the deletion.

MATLAB processing and DANDI uploads of the same spectral files are not checked.
"""
import json
from pathlib import Path

from prefect import flow
from prefect.logging import get_run_logger

from opticstream.config.psoct_scan_config import PSOCTScanConfigModel
from opticstream.flows.psoct.acquisition_preview_flow import list_names, progress_path
from opticstream.flows.psoct.utils import first_mosaic_for_slice, mosaic_context_from_ids
from opticstream.state.oct_project_state import OCT_STATE_SERVICE, OCTMosaicId
from opticstream.utils.oct_input_naming import compile_pattern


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
    the gzip). Batches being archived again (archived flag cleared) also count as
    unarchived. Empty when archive_path is unset, since nothing is archived then.
    """
    if not config.archive_path:
        return []
    reasons = []
    for mosaic_id, source in sources.items():
        mosaic = OCT_STATE_SERVICE.peek_mosaic_by_parts(
            project_name=config.project_name, slice_id=slice_id, mosaic_id=mosaic_id)
        busy = sorted(b for b, batch in (mosaic.batches if mosaic else {}).items()
                      if not batch.archived)
        if busy:
            reasons.append(f"mosaic {mosaic_id} batches {busy} not archived")
        missing = [tile for tile in range(1, source["tiles"] + 1)
                   if not archived_tile(config, slice_id, mosaic_id, tile)
                   .with_suffix(".sha256").is_file()]
        if missing:
            reasons.append(f"mosaic {mosaic_id}: {len(missing)} tiles have no archive "
                           f"(first: tile {missing[0]})")
    return reasons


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


@flow(name="delete-slice-spectral")
def delete_slice_spectral(config: PSOCTScanConfigModel, slice_id: int) -> list[str]:
    """Delete the slice's spectral tiles once its acquisition previews and archive are done.

    Does nothing while any mosaic's acquisition preview is unfinished or, with
    archive_path set, any tile of the slice is not archived. Files already gone
    are skipped, so running it again is safe.
    """
    logger = get_run_logger()
    sources = finished_mosaics(config, slice_id)
    if sources is None:
        logger.info("Slice %s: acquisition previews not finished for every mosaic; "
                    "keeping its spectral files", slice_id)
        return []
    reasons = unarchived(config, slice_id, sources)
    if reasons:
        logger.info("Slice %s: archive not finished (%s); keeping its spectral files",
                    slice_id, "; ".join(reasons))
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
    return deleted
