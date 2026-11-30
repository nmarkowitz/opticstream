"""Two-view 3D optic axis of a slice from the acquisition's own en-face tiles (PSOCTRec, Julia).

SLICE_READY (emitted once every mosaic of the slice has its en-face preview, i.e. once
every batch of every mosaic is in) triggers fit-optic-axis-3d-slice when the project's
``optic_axis_3d.enabled`` is set. The flow finds each tile's maps exactly as the
acquisition previews do: the source folder, acquisition label and image offset that
preview-enface-mosaic recorded in each mosaic's progress.json, read through
acquisition.filename_pattern and filename_modality_map (aip, mip, ori, ret, biref, and
surf when mapped). It lists them in ``slice-NN/optic_axis_3d/job/{tiles,settings}.tsv`` and
runs ``run_3daxis.jl`` (this package's data_processing/optic_axis_3d) with Julia under the
configured PSOCTRec project: stitch, register tilted to normal, 3D axis, DEC map, quick looks,
written to ``slice-NN/optic_axis_3d/``. On success it sets the slice's optic_axis_3d
milestone, emits SLICE_OPTIC_AXIS_3D and posts the DEC quick look to Slack.

Needs mosaics_per_slice = 2 (normal and tilted mosaics) and
acquisition.mechanical_tilt_deg. The biref map comes from OCTAcquisition_nm with
SaveBirefringence on (3d_optic-axis_calc_test/octacq_app_changes).
"""
from __future__ import annotations

import os
import subprocess
from importlib import resources
from pathlib import Path
from typing import Any

from prefect import flow, get_run_logger, task

from opticstream.config.psoct_scan_config import PSOCTScanConfigModel
from opticstream.events import SLICE_READY, get_event_trigger
from opticstream.events.psoct_events import SLICE_OPTIC_AXIS_3D
from opticstream.flows.psoct.acquisition_preview_flow import expected_tiles
from opticstream.flows.psoct.spectral_cleanup_flow import finished_mosaics
from opticstream.flows.psoct.utils import (
    get_slice_paths,
    load_scan_config_for_payload,
    mosaic_context_from_ident,
    slice_ident_from_payload,
)
from opticstream.hooks.slack_notification_hook import slack_notification_hook
from opticstream.state.milestone_wrappers_psoct import oct_slice_processing_milestone
from opticstream.state.oct_project_state import OCTMosaicId, OCTSliceId
from opticstream.state.state_guards import force_rerun_from_payload
from opticstream.tasks.slack_notification import upload_multiple_files_to_slack
from opticstream.utils.slack_settings import slack_notifications_enabled

# opticstream modality -> map name in run_3daxis.jl
REQUIRED_MAPS = {"aip": "aip", "mip": "mip", "ret": "ret", "ori": "ori", "biref": "dn"}
OPTIONAL_MAPS = {"surf": "surf"}
VIEWS = ("normal", "tilted")
SCRIPT_NAME = "run_3daxis.jl"
# Outputs that must exist after a successful Julia run (relative to the output folder).
EXPECTED_OUTPUTS = (
    "fit3d/theta_deg.nii.gz",
    "fit3d/alpha_deg.nii.gz",
    "fit3d/biref3d.nii.gz",
    "quicklook/dec_decG.png",
)


def output_dir(config: PSOCTScanConfigModel, slice_id: int) -> Path:
    """``{project_base}/slice-NN/optic_axis_3d``."""
    slice_path, *_ = get_slice_paths(config.project_base_path, slice_id)
    return slice_path / "optic_axis_3d"


def fit_modalities(config: PSOCTScanConfigModel) -> tuple[str, ...]:
    """Modalities the fit reads: the required ones plus surf when it has a label."""
    mapped = set(config.acquisition.filename_modality_map.values())
    missing = [m for m in REQUIRED_MAPS if m not in mapped]
    if missing:
        raise ValueError(
            "The 3D optic-axis fit needs acquisition.filename_modality_map labels for "
            f"{', '.join(missing)} (e.g. processed_biref: biref for OCTAcquisition's _biref.nii)"
        )
    return tuple(REQUIRED_MAPS) + tuple(m for m in OPTIONAL_MAPS if m in mapped)


def check_fit_settings(config: PSOCTScanConfigModel) -> None:
    """Raise when the project cannot run the two-view fit."""
    if config.mosaics_per_slice != 2:
        raise ValueError("The 3D optic-axis fit needs mosaics_per_slice = 2 (one normal and one tilted mosaic)")
    if not config.acquisition.mechanical_tilt_deg:
        raise ValueError("Set acquisition.mechanical_tilt_deg (the tilted mosaic's tilt) for the 3D optic-axis fit")
    if config.optic_axis_3d.psoctrec_project is None:
        raise ValueError("Set optic_axis_3d.psoctrec_project (the PSOCTRec Julia project folder)")


def slice_tile_list(config: PSOCTScanConfigModel, slice_id: int):
    """Tiles of the slice's two mosaics, found as the acquisition previews found them.

    Returns ``(rows, tiles_per_column)``: rows of (view, chunk, map, path) with chunk the
    1-based tile number in acquisition order, and view -> tiles per column (grid_size_y).
    """
    check_fit_settings(config)
    modalities = fit_modalities(config)
    sources = finished_mosaics(config, slice_id)
    if sources is None:
        raise RuntimeError(f"Slice {slice_id}: not every mosaic has a finished acquisition preview yet")
    rows = []
    tiles_per_column = {}
    for mosaic_id, source in sorted(sources.items()):
        ident = OCTMosaicId(project_name=config.project_name, slice_id=slice_id, mosaic_id=mosaic_id)
        context = mosaic_context_from_ident(ident, config)
        view = context.acquisition_label
        if view not in VIEWS:
            raise ValueError(f"Mosaic {mosaic_id}: unsupported acquisition layout {view!r}")
        if view in tiles_per_column:
            raise ValueError(f"Slice {slice_id}: two {view} mosaics")
        tiles_per_column[view] = context.grid_size_y(config)
        files = expected_tiles(config, ident, source["input_dir"], source["acquisition"],
                               image_offset=int(source.get("image_offset", 0)),
                               modalities=modalities)
        missing = [str(p) for m in REQUIRED_MAPS for p in files[m].values() if not p.is_file()]
        if missing:
            raise FileNotFoundError(f"Mosaic {mosaic_id}: {len(missing)} en-face tiles missing, e.g. {missing[0]}")
        for modality, paths in files.items():
            name = REQUIRED_MAPS.get(modality) or OPTIONAL_MAPS[modality]
            if modality in OPTIONAL_MAPS and not all(p.is_file() for p in paths.values()):
                continue  # surf is optional: used only for quick looks
            rows.extend((view, index + 1, name, str(path)) for index, path in sorted(paths.items()))
    return rows, tiles_per_column


def write_job(config: PSOCTScanConfigModel, slice_id: int, rows, tiles_per_column) -> Path:
    """Write tiles.tsv and settings.tsv for run_3daxis.jl; returns the job folder."""
    job = output_dir(config, slice_id) / "job"
    job.mkdir(parents=True, exist_ok=True)
    with open(job / "tiles.tsv", "w") as out:
        out.write("view\tchunk\tmap\tpath\n")
        for view, chunk, name, path in rows:
            out.write(f"{view}\t{chunk}\t{name}\t{path}\n")
    params = config.optic_axis_3d
    settings = {
        "slice": f"{slice_id:04d}",
        "tilt_deg_air": config.acquisition.mechanical_tilt_deg,
        "tissue_index": params.tissue_refractive_index,
        "tilt_direction_deg": params.tilt_direction_deg,
        "orientation_units": config.acquisition.orientation_units,
        **{f"tiles_per_column_{view}": n for view, n in tiles_per_column.items()},
    }
    with open(job / "settings.tsv", "w") as out:
        out.write("key\tvalue\n")
        for key, value in settings.items():
            out.write(f"{key}\t{value}\n")
    return job


def julia_command(config: PSOCTScanConfigModel, script: Path, job: Path, out: Path) -> list[str]:
    params = config.optic_axis_3d
    return [str(params.julia_path), f"--project={params.psoctrec_project}", "-t", str(params.threads),
            str(script), str(job), str(out)]


def julia_env(config: PSOCTScanConfigModel) -> dict[str, str]:
    env = dict(os.environ, GKSwstype="100", PSOCT_NO_DISPLAY="1")
    if config.optic_axis_3d.julia_depot is not None:
        env["JULIA_DEPOT_PATH"] = str(config.optic_axis_3d.julia_depot)
    return env


@task(task_run_name="run-3daxis-julia-slice-{slice_id}")
def run_julia(config: PSOCTScanConfigModel, slice_id: int, job: Path, out: Path) -> dict[str, str]:
    """Run run_3daxis.jl; returns name -> path of the expected outputs."""
    logger = get_run_logger()
    with resources.as_file(resources.files("opticstream.data_processing.optic_axis_3d") / SCRIPT_NAME) as script:
        command = julia_command(config, script, job, out)
        logger.info("Running %s", " ".join(command))
        process = subprocess.Popen(command, env=julia_env(config), stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True)
        for line in process.stdout:
            logger.info(line.rstrip())
        code = process.wait()
    if code != 0:
        raise RuntimeError(f"run_3daxis.jl failed with exit code {code}; see {out / 'logs' / 'pipeline.log'}")
    outputs = {name: out / name for name in EXPECTED_OUTPUTS}
    missing = [str(p) for p in outputs.values() if not p.is_file()]
    if missing:
        raise RuntimeError(f"run_3daxis.jl finished without {', '.join(missing)}")
    return {name: str(path) for name, path in outputs.items()}


def _post_dec_map(slice_ident: OCTSliceId, outputs: dict[str, str]) -> None:
    if not slack_notifications_enabled():
        return
    label = f"{slice_ident.project_name}, slice {slice_ident.slice_id}"
    results = upload_multiple_files_to_slack(
        filepaths=[outputs["quicklook/dec_decG.png"]],
        titles=[f"{label} - 3D optic axis (DEC)"],
        initial_comment=f"{label}: 3D optic axis fitted (DEC colours x/z/y, brightness biref3d)",
    )
    if not all(results.values()):
        get_run_logger().warning("Slack upload of the DEC map failed for %s", slice_ident)


@oct_slice_processing_milestone(field_name="optic_axis_3d", success_event=SLICE_OPTIC_AXIS_3D,
                                on_success=_post_dec_map)
def fit_slice_optic_axis_3d(*, slice_ident: OCTSliceId, config: PSOCTScanConfigModel,
                            force_rerun: bool = False) -> dict[str, str]:
    """List the slice's tiles, run run_3daxis.jl; milestone optic_axis_3d, event SLICE_OPTIC_AXIS_3D."""
    rows, tiles_per_column = slice_tile_list(config, slice_ident.slice_id)
    job = write_job(config, slice_ident.slice_id, rows, tiles_per_column)
    return run_julia(config, slice_ident.slice_id, job, output_dir(config, slice_ident.slice_id))


@flow(
    name="fit-optic-axis-3d-slice",
    flow_run_name="optic-axis-3d-{slice_ident}",
    on_failure=[slack_notification_hook],
)
def fit_optic_axis_3d_slice(config: PSOCTScanConfigModel, slice_ident: OCTSliceId,
                            force_rerun: bool = False) -> dict[str, str] | None:
    """Two-view 3D optic axis of a slice; skipped unless optic_axis_3d.enabled.

    A slice already fitted is skipped unless ``force_rerun``. Each step of run_3daxis.jl
    whose outputs exist is skipped too: delete ``slice-NN/optic_axis_3d`` to redo it all.
    """
    if not config.optic_axis_3d.enabled:
        get_run_logger().info("optic_axis_3d.enabled is off for %s; nothing to do", slice_ident.project_name)
        return None
    return fit_slice_optic_axis_3d(slice_ident=slice_ident, config=config, force_rerun=force_rerun)


@flow
def fit_optic_axis_3d_event_flow(payload: dict[str, Any]):
    """Event-driven wrapper for ``fit_optic_axis_3d_slice``, triggered by SLICE_READY."""
    return fit_optic_axis_3d_slice(
        config=load_scan_config_for_payload(payload),
        slice_ident=slice_ident_from_payload(payload),
        force_rerun=force_rerun_from_payload(payload),
    )


def to_deployment(*, project_name=None, deployment_name="local", extra_tags=()):
    """Manual fit-optic-axis-3d-slice (reruns) and its SLICE_READY-triggered event flow."""
    tags = ["optic-axis-3d", "slice", *extra_tags]
    manual = fit_optic_axis_3d_slice.to_deployment(
        name=deployment_name, tags=tags, concurrency_limit=1)
    event = fit_optic_axis_3d_event_flow.to_deployment(
        name=deployment_name, tags=["event-driven", *tags],
        triggers=[get_event_trigger(SLICE_READY, project_name=project_name)],
        concurrency_limit=1)
    return [manual, event]
