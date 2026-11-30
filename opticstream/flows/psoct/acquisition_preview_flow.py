"""Mosaic en-face stitch and Slack QC from the acquisition's own en-face tiles.

MOSAIC_READY (emitted by `ops oct watch` once every batch of a mosaic is ready)
triggers preview-enface-mosaic. It stitches the mosaic's aip, mip, ori, ret (and
surf, when mapped) tiles into JPEGs with linc-convert, posts them to Slack, sets the
mosaic's enface_stitched milestone and emits MOSAIC_ENFACE_STITCHED. Its completion
hook emits SLICE_READY once every mosaic of the slice is stitched.

The maps are found through the project's input naming: acquisition.filename_pattern
(with a {modality} placeholder) and filename_modality_map labels mapped to aip, mip,
ori and ret (required) and surf (when mapped). Only JPEGs are written. A local
progress.json checkpoints stitched and uploaded modalities, so a rerun resumes.
"""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time

import nibabel as nib
import numpy as np
from typing import Any

from prefect import flow, get_run_logger, task
import yaml

from opticstream.config.psoct_scan_config import PSOCTScanConfigModel
from opticstream.events import MOSAIC_READY, get_event_trigger
from opticstream.events.psoct_event_emitters import emit_mosaic_psoct_event
from opticstream.events.psoct_events import MOSAIC_ENFACE_STITCHED
from opticstream.flows.psoct.utils import (
    get_slice_paths,
    load_scan_config_for_payload,
    mosaic_context_from_ident,
    mosaic_ident_from_payload,
)
from opticstream.hooks.check_slice_ready_hook import check_slice_ready_hook
from opticstream.hooks.publish_hooks import publish_oct_mosaic_hook, publish_oct_project_hook
from opticstream.hooks.slack_notification_hook import slack_notification_hook
from opticstream.state.milestone_wrappers_psoct import oct_mosaic_processing_milestone
from opticstream.state.oct_project_state import OCT_STATE_SERVICE, OCTMosaicId
from opticstream.state.state_guards import (
    enter_flow_stage,
    force_rerun_from_payload,
    should_skip_run,
)
from opticstream.tasks.slack_notification import enface_order_line, upload_multiple_files_to_slack
from opticstream.utils.oct_input_naming import compile_pattern
from opticstream.utils.slack_settings import slack_notifications_enabled

REQUIRED_MODALITIES = ("aip", "mip", "ori", "ret")
# Previewed only when filename_modality_map has a label for it.
OPTIONAL_MODALITIES = ("surf",)
MODALITIES = REQUIRED_MODALITIES + OPTIONAL_MODALITIES

# linc-convert traversal of the acquisition grid: strips of grid_size_y tiles,
# snake by rows, starting at the left and going down. The same for every scanner.
GRID_TYPE = "snake-by-rows"
GRID_ORDER = "left-down"


def preview_modalities(config):
    """Modalities previewed for this project: the required four plus mapped optional ones."""
    mapped = set(config.acquisition.filename_modality_map.values())
    return REQUIRED_MODALITIES + tuple(m for m in OPTIONAL_MODALITIES if m in mapped)


def naming_error(config):
    """Why the input naming cannot locate enface maps, or None when it can."""
    pattern = config.acquisition.filename_pattern
    if not pattern:
        return "acquisition.filename_pattern is not set"
    if "modality" not in compile_pattern(pattern).groupindex:
        return "acquisition.filename_pattern has no {modality} placeholder"
    mapped = set(config.acquisition.filename_modality_map.values())
    missing = [m for m in REQUIRED_MODALITIES if m not in mapped]
    if missing:
        return f"acquisition.filename_modality_map has no label for {', '.join(missing)}"
    return None


def list_names(root):
    """File names in ``root`` (empty if it does not exist yet)."""
    try:
        return [entry.name for entry in os.scandir(root)]
    except FileNotFoundError:
        return []


def enface_files(config, names, *, acquisition=None, slice_id=None, modalities=MODALITIES):
    """Map (modality, image number) -> file name for the enface maps in ``names``.

    Names are parsed with acquisition.filename_pattern; the {modality} label is
    translated by filename_modality_map. When the pattern has {acq} or
    {slice}, only names for ``acquisition`` / ``slice_id`` are kept.
    ``modalities`` limits the maps kept (default: the previewed ones).
    """
    error = naming_error(config)
    if error:
        raise ValueError(f"Enface previews need the input naming to cover them: {error}")
    acq = config.acquisition
    regex = compile_pattern(acq.filename_pattern)
    found = {}
    for name in names:
        match = regex.fullmatch(name)
        if match is None:
            continue
        values = match.groupdict()
        modality = acq.filename_modality_map.get(values["modality"])
        if modality not in modalities:
            continue
        if acquisition is not None and values.get("acq", acquisition) != acquisition:
            continue
        if slice_id is not None and int(values.get("slice", slice_id)) != slice_id:
            continue
        key = (modality, int(values["image"]))
        if key in found:
            raise ValueError(f"Several {modality} files for image {key[1]}: {found[key]}, {name}")
        found[key] = name
    return found


def expected_tiles(config, mosaic_ident, input_dir, acquisition, *, image_offset=0, names=None,
                   modalities=None):
    """Return exact expected paths of the mosaic's tiles, never inferring completeness from counts.

    ``image_offset`` shifts filename image numbers for continuously numbered
    acquisitions (tile 1 of this mosaic is image 1 + image_offset).
    ``names`` is an optional pre-read listing of ``input_dir``.
    ``modalities`` selects the maps (default: preview_modalities(config)).
    Missing tiles get a path that does not exist, so callers see them as absent.
    """
    context = mosaic_context_from_ident(mosaic_ident, config)
    rows = context.grid_size_y(config)
    columns = context.grid_size_x(config)
    indices = range(columns * rows)
    root = Path(input_dir).resolve()
    if names is None:
        names = list_names(root)
    if modalities is None:
        modalities = preview_modalities(config)
    found = enface_files(config, names, acquisition=acquisition, slice_id=mosaic_ident.slice_id,
                         modalities=modalities)
    result = {}
    for modality in modalities:
        paths = {}
        for index in indices:
            image = index + 1 + image_offset
            paths[index] = root / (found.get((modality, image)) or f"missing_{modality}_image_{image:04d}")
        result[modality] = paths
    return result


def fingerprint(config, files):
    records = []
    for modality, paths in files.items():
        for index, path in paths.items():
            stat = path.stat()
            if not path.is_file() or stat.st_size == 0:
                raise ValueError(f"Empty or invalid tile: {path}")
            records.append((modality, index, str(path), stat.st_size, stat.st_mtime_ns))
    settings = (GRID_TYPE, GRID_ORDER, config.acquisition.model_dump(mode="json"))
    return hashlib.sha256(json.dumps([records, settings], sort_keys=True).encode()).hexdigest()


def preview_dir(config, mosaic_ident):
    """``{project_base}/slice-NN/acquisition_previews``, shared by all mosaics of a slice."""
    slice_path, *_ = get_slice_paths(config.project_base_path, mosaic_ident.slice_id)
    return slice_path / "acquisition_previews"


def preview_path(config, mosaic_ident, name):
    """Mosaic-prefixed file, e.g. ``mosaic_001_aip.jpg``."""
    return preview_dir(config, mosaic_ident) / f"mosaic_{mosaic_ident.mosaic_id:03d}_{name}"


def progress_path(config, mosaic_ident):
    return preview_path(config, mosaic_ident, "progress.json")


def read_progress(path, signature):
    try:
        data = json.loads(Path(path).read_text())
    except (FileNotFoundError, ValueError):
        return {"signature": signature, "stitched": [], "uploaded": []}
    if data.get("signature") != signature:
        return {"signature": signature, "stitched": [], "uploaded": []}
    return data


def save_progress(path, progress):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(progress, indent=2))
    # Windows indexers/antivirus may briefly hold the replaced file open.
    for attempt in range(5):
        try:
            temporary.replace(path)
            break
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.1 * (attempt + 1))


def tile_shape(path):
    """In-plane (x, y) size of an enface tile, from the NIfTI header when possible."""
    # Treat only the final extension as a format indicator; acquisition labels
    # may contain dots (e.g. tilted12.5deg).
    if path.name.lower().endswith((".nii", ".nii.gz")):
        shape = nib.load(path).shape
    else:
        from opticstream.data_processing.qc.convert_image import load_data
        shape = np.shape(load_data(input_path=path, mat_variable=None))
    if len(shape) < 2 or any(size != 1 for size in shape[2:]):
        raise ValueError(f"Expected 2D enface map (or singleton trailing axes): {path}, {shape}")
    return tuple(shape[:2])


def tile_config(config, files, shape, overlap, out, per_strip=None):
    """Write a linc-convert tile YAML for ``files`` (acquisition index -> path).

    ``overlap`` is the (x, y) overlap as fractions. ``per_strip`` is the mosaic's
    tiles per strip (default: grid_size_y).

    The full grid comes from linc-convert's generate_tile_config; entries are then
    limited to ``files`` (a single batch keeps the direction its strip has in the
    full snake), pointed at the resolved paths, and shifted to start at (0, 0).
    """
    from linc_convert.modalities.psoct.generate_tile_config import generate_tile_config

    per_strip = per_strip or config.acquisition.grid_size_y
    strips = max(files) // per_strip + 1
    generate_tile_config(columns=strips, rows=per_strip, tile_size_x=shape[0], tile_size_y=shape[1],
                         base_dir="", naming_format="{tile_number}", grid_type=GRID_TYPE,
                         order=GRID_ORDER, overlap_percentage=overlap, out=str(out))
    spec = yaml.safe_load(Path(out).read_text())
    tiles = [tile for tile in spec["tiles"] if tile["tile_number"] - 1 in files]
    x0 = min(tile["x"] for tile in tiles)
    y0 = min(tile["y"] for tile in tiles)
    for tile in tiles:
        index = tile["tile_number"] - 1
        # Round like pixel offsets; mosaic2d truncates, so 20.999... would become 20.
        tile.update(filepath=str(files[index]), tile_number=index + 1,
                    x=round(tile["x"] - x0), y=round(tile["y"] - y0))
    spec["tiles"] = tiles
    spec["metadata"].update(base_dir="", scan_resolution=list(config.acquisition.scan_resolution_3d[:2]))
    Path(out).write_text(yaml.safe_dump(spec))
    return out


@task
def stitch_preview_modality(config: PSOCTScanConfigModel, files: dict[int, Path],
                            modality: str, output: Path,
                            per_strip: int | None = None,
                            overlap: tuple[float, float] | None = None) -> Path:
    """Stitch acquisition tiles in place with linc-convert generate_tile_config + mosaic2d.

    mosaic2d writes only the ``output`` JPEG (no NIfTI). Orientation is coloured by
    angle with a colour wheel, read in degrees; radian maps
    (acquisition.orientation_units) are converted by mosaic2d. Non-NIfTI tiles are
    copied to a scratch NIfTI first, since mosaic2d reads them differently.
    ``overlap`` is the mosaic's (x, y) tile overlap in percent (default: the
    normal-illumination overlap).
    """
    from opticstream.data_processing.qc.convert_image import load_data
    from linc_convert.modalities.psoct.mosaic import mosaic2d

    acq = config.acquisition
    if overlap is None:
        overlap = (acq.tile_overlap_x_normal, acq.tile_overlap_y_normal)
    if not all(0 <= value < 100 for value in overlap):
        raise ValueError(f"Preview tile overlap must be percentages in [0, 100): {overlap}")
    # mosaic2d reads floats as fractions and ints as pixels, so no overlap is int 0.
    overlap = tuple(value / 100.0 if value else 0 for value in overlap)
    output.parent.mkdir(parents=True, exist_ok=True)
    shapes = {index: tile_shape(path) for index, path in files.items()}
    shape = next(iter(shapes.values()))
    for index, other in shapes.items():
        if other != shape:
            raise ValueError(f"Tile dimensions differ: {files[index]}, {other} != {shape}")
    orientation = modality == "ori"
    if output.exists():
        output.unlink()
    with tempfile.TemporaryDirectory(prefix="enface-preview-", dir=output.parent) as scratch:
        sources = dict(files)
        for index, path in files.items():
            if path.name.lower().endswith((".nii", ".nii.gz")):
                continue
            array = np.asarray(load_data(input_path=path, mat_variable=None))
            sources[index] = Path(scratch) / f"tile-{index}.nii"
            nib.save(nib.Nifti1Image(array.reshape(shape).astype(np.float32), np.eye(4)),
                     sources[index])
        spec = tile_config(config, sources, shape, overlap, Path(scratch) / "tiles.yaml",
                           per_strip)
        mosaic2d(
            tile_info_file=str(spec),
            jpeg_output=str(output),
            tile_overlap=overlap,
            circular_mean=orientation,
            angle_to_rgb=orientation,
            angle_units="rad" if config.acquisition.orientation_units == "radians" else "deg",
            color_wheel=orientation,
            voxel_size_xyz=list(config.acquisition.scan_resolution_3d[:2]),
        )
    if not output.is_file():
        raise RuntimeError(f"mosaic2d did not produce {output}")
    return output


def run_preview(config, mosaic_ident, input_dir, acquisition, *, image_offset=0):
    """Stitch the mosaic's en-face JPEGs and post them to Slack; returns modality -> JPEG path.

    Raises when a tile is missing or changes while stitching, or when a Slack upload
    fails (successful stitches and uploads are checkpointed in progress.json).
    """
    files = expected_tiles(config, mosaic_ident, input_dir, acquisition, image_offset=image_offset)
    missing = [str(path) for paths in files.values() for path in paths.values() if not path.is_file()]
    if missing:
        raise FileNotFoundError(f"{len(missing)} en-face tiles missing, e.g. {missing[0]}")
    signature = fingerprint(config, files)
    progress_file = progress_path(config, mosaic_ident)
    progress = read_progress(progress_file, signature)
    modalities = list(files)
    outputs = {m: preview_path(config, mosaic_ident, f"{m}.jpg") for m in modalities}
    context = mosaic_context_from_ident(mosaic_ident, config)
    per_strip = context.grid_size_y(config)
    for modality in modalities:
        output = outputs[modality]
        if modality not in progress["stitched"] or not output.exists():
            stitch_preview_modality(config, files[modality], modality, output,
                                    per_strip=per_strip, overlap=context.tile_overlap(config))
            if fingerprint(config, files) != signature:
                raise RuntimeError("Acquisition files changed while stitching; wait for stability and retry")
            if modality not in progress["stitched"]:
                progress["stitched"].append(modality)
            save_progress(progress_file, progress)
    if slack_notifications_enabled():
        remaining = [m for m in modalities if m not in progress["uploaded"]]
        if remaining:
            paths = [str(outputs[m]) for m in remaining]
            label = f"{mosaic_ident.project_name}, slice {mosaic_ident.slice_id}, mosaic {mosaic_ident.mosaic_id}, {acquisition}"
            results = upload_multiple_files_to_slack(filepaths=paths,
                titles=[f"{label} - {m.upper()}" for m in remaining],
                initial_comment=f"{label}\n{enface_order_line(remaining)}")
            for modality, path in zip(remaining, paths):
                if results.get(path):
                    progress["uploaded"].append(modality)
            save_progress(progress_file, progress)
            if any(not results.get(path) for path in paths):
                raise RuntimeError("Some preview Slack uploads failed; successful uploads are checkpointed")
    # Where this mosaic's tiles are, for delete-slice-spectral.
    progress.update(complete=True, source=dict(
        input_dir=str(Path(input_dir).resolve()), acquisition=acquisition,
        image_offset=image_offset, tiles=len(files[modalities[0]])))
    save_progress(progress_file, progress)
    return {m: str(outputs[m]) for m in modalities}


def _emit_enface_stitched(mosaic_ident: OCTMosaicId, outputs: dict[str, str]) -> None:
    emit_mosaic_psoct_event(MOSAIC_ENFACE_STITCHED, mosaic_ident,
                            extra_payload={"enface_outputs": outputs})
    get_run_logger().info("Emitted %s for %s", MOSAIC_ENFACE_STITCHED, mosaic_ident)


@oct_mosaic_processing_milestone(field_name="enface_stitched", on_success=_emit_enface_stitched)
def stitch_mosaic_enfaces(*, mosaic_ident: OCTMosaicId, config: PSOCTScanConfigModel,
                          input_dir: Path, acquisition: str, image_offset: int = 0,
                          force_rerun: bool = False) -> dict[str, str]:
    """run_preview as the enface_stitched milestone; on success emits MOSAIC_ENFACE_STITCHED."""
    return run_preview(config, mosaic_ident, input_dir, acquisition, image_offset=image_offset)


@flow(
    name="preview-enface-mosaic",
    flow_run_name="preview-enface-{mosaic_ident}",
    on_completion=[check_slice_ready_hook, publish_oct_mosaic_hook, publish_oct_project_hook],
    on_failure=[slack_notification_hook],
)
def preview_enface_mosaic(config: PSOCTScanConfigModel, mosaic_ident: OCTMosaicId,
                          input_dir: Path, acquisition: str, image_offset: int = 0,
                          force_rerun: bool = False):
    """Stitch a mosaic's en-face maps, post them to Slack, emit MOSAIC_ENFACE_STITCHED.

    ``input_dir`` holds the acquisition's en-face tiles; with continuous numbering,
    tile 1 of this mosaic is image ``1 + image_offset``. A mosaic already completed
    is skipped unless ``force_rerun``. Spectral files are deleted later by
    sweep-spectral-cleanup, once everything else for the slice is done.
    """
    mosaic_view = OCT_STATE_SERVICE.peek_mosaic(mosaic_ident=mosaic_ident)
    decision = enter_flow_stage(mosaic_view, force_rerun=force_rerun, skip_if_running=False,
                                item_ident=mosaic_ident)
    if should_skip_run(decision):
        return None
    try:
        outputs = stitch_mosaic_enfaces(mosaic_ident=mosaic_ident, config=config,
                                        input_dir=Path(input_dir), acquisition=acquisition,
                                        image_offset=image_offset, force_rerun=force_rerun)
    except Exception:
        with OCT_STATE_SERVICE.open_mosaic(mosaic_ident=mosaic_ident) as mosaic:
            mosaic.mark_failed()
        raise
    with OCT_STATE_SERVICE.open_mosaic(mosaic_ident=mosaic_ident) as mosaic:
        mosaic.mark_completed()
    return outputs


@flow
def preview_enface_mosaic_event_flow(payload: dict[str, Any]):
    """Event-driven wrapper for ``preview_enface_mosaic``, triggered by MOSAIC_READY."""
    return preview_enface_mosaic(
        config=load_scan_config_for_payload(payload),
        mosaic_ident=mosaic_ident_from_payload(payload),
        input_dir=Path(payload["input_dir"]),
        acquisition=str(payload["acquisition"]),
        image_offset=int(payload.get("image_offset", 0)),
        force_rerun=force_rerun_from_payload(payload),
    )


def to_deployment(*, project_name=None, deployment_name="local", extra_tags=()):
    """Manual preview-enface-mosaic (reruns) and its MOSAIC_READY-triggered event flow."""
    tags = ["acquisition-preview", "mosaic", *extra_tags]
    manual = preview_enface_mosaic.to_deployment(
        name=deployment_name, tags=tags, concurrency_limit=1)
    event = preview_enface_mosaic_event_flow.to_deployment(
        name=deployment_name, tags=["event-driven", *tags],
        triggers=[get_event_trigger(MOSAIC_READY, project_name=project_name)],
        concurrency_limit=1)
    return [manual, event]
