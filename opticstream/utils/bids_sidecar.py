"""BIDS sidecar JSON files for archived OCT tiles.

Each archived tile (raw or complex) can get a ``<name>.json`` sidecar built from the
scan config's ``bids_sidecar_template``. PixelSize (mm), SliceThickness (mm) and the
``{xstep}``/``{ystep}`` template placeholders come from the scan config, and
ChunkTransformationMatrix places the tile at its nominal position in the mosaic, from
its acquisition order. Two Prefect Variables switch writing and DANDI
upload on and off server-wide.
"""

from __future__ import annotations

import copy
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Mapping

from prefect.variables import Variable

from opticstream.config.constants import (
    BIDS_SIDECARS_DANDI_UPLOAD_VARIABLE_NAME,
    BIDS_SIDECARS_ENABLED_VARIABLE_NAME,
)
from opticstream.data_processing.stitch.grid import Grid
from opticstream.flows.psoct.utils import mosaic_position_in_slice

# Acquisition traversal of every mosaic; matches acquisition_preview_flow.GRID_TYPE/ORDER.
GRID_TYPE = "snake-by-columns"
GRID_ORDER = "up-right"
PIXEL_SIZE_UNITS = "mm"
# Added to ImageAcquisitionProtocol for tiles of each slice's second (tilted) mosaic.
MECHANICAL_TILT_LINE = "acquired at mechanical tilt of {mechanical_tilt} degrees"


def _variable_flag(name: str, default: bool) -> bool:
    """Read a server-wide boolean switch each time; absent means ``default``."""
    value = Variable.get(name, default=default)
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a JSON boolean (true or false).")
    return value


def bids_sidecars_enabled() -> bool:
    """Whether archive flows write BIDS sidecars (default: off)."""
    return _variable_flag(BIDS_SIDECARS_ENABLED_VARIABLE_NAME, default=False)


def bids_sidecars_upload_enabled() -> bool:
    """Whether written sidecars are added to the DANDI upload (default: on)."""
    return _variable_flag(BIDS_SIDECARS_DANDI_UPLOAD_VARIABLE_NAME, default=True)


def pixel_size_mm(config) -> list[float]:
    """In-plane [x, y] pixel size in millimetres from scan_resolution_3d."""
    return [round(value, 9) for value in config.acquisition.scan_resolution_3d[:2]]


def tile_step_mm(config, mosaic_context) -> tuple[float, float]:
    """Nominal [x, y] distance between neighbouring tiles of this mosaic, in millimetres.

    One step is tile size x (1 - overlap) x pixel size; tilted mosaics use their own
    tile width via ``mosaic_context``.
    """
    pixel_size = pixel_size_mm(config)
    step = 1.0 - config.acquisition.tile_overlap / 100.0
    return (
        round(mosaic_context.tile_size_x(config) * step * pixel_size[0], 6),
        round(mosaic_context.tile_size_y(config) * step * pixel_size[1], 6),
    )


_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def _fill_placeholders(value: Any, values: Mapping[str, float]) -> Any:
    """Replace ``{name}`` in template strings (also inside lists/dicts); unknown names stay."""
    if isinstance(value, str):

        def replace(match: re.Match[str]) -> str:
            name = match.group(1)
            return f"{values[name]:g}" if name in values else match.group(0)

        return _PLACEHOLDER.sub(replace, value)
    if isinstance(value, list):
        return [_fill_placeholders(item, values) for item in value]
    if isinstance(value, dict):
        return {key: _fill_placeholders(item, values) for key, item in value.items()}
    return value


def tile_sidecar(config, mosaic_context, tile_number: int) -> dict[str, Any]:
    """Sidecar content for one tile: the template plus computed geometry keys.

    Template strings may use ``{xstep}``/``{ystep}`` (tile step in mm) and
    ``{mechanical_tilt}`` (degrees). Tiles of each slice's second mosaic get
    ``MECHANICAL_TILT_LINE`` appended to ``ImageAcquisitionProtocol``, and a list
    protocol is joined into one string, as BIDS expects. The
    translation is the tile's nominal offset from the mosaic's first grid cell,
    column/row x step, in PixelSizeUnits (mm).
    """
    xstep, ystep = tile_step_mm(config, mosaic_context)
    values = {
        "xstep": xstep,
        "ystep": ystep,
        "mechanical_tilt": float(config.acquisition.mechanical_tilt_deg),
    }
    sidecar = _fill_placeholders(copy.deepcopy(dict(config.bids_sidecar_template)), values)
    protocol = sidecar.get("ImageAcquisitionProtocol")
    lines = list(protocol) if isinstance(protocol, list) else [protocol] if protocol else []
    if mosaic_position_in_slice(mosaic_context.mosaic_id, config.mosaics_per_slice) == 2:
        lines.append(_fill_placeholders(MECHANICAL_TILT_LINE, values))
    if lines:
        sidecar["ImageAcquisitionProtocol"] = " ".join(str(line).strip() for line in lines)
    grid = Grid(
        GRID_TYPE,
        rows=mosaic_context.grid_size_y(config),
        columns=mosaic_context.grid_size_x(config),
        direction=GRID_ORDER,
    )
    tile = grid[tile_number]
    sidecar.update(
        PixelSize=pixel_size_mm(config),
        PixelSizeUnits=PIXEL_SIZE_UNITS,
        SliceThickness=round(config.acquisition.slice_thickness_um / 1000.0, 9),
        ChunkTransformationMatrix=[
            [1, 0, round(tile.col * xstep, 6)],
            [0, 1, round(tile.row * ystep, 6)],
            [0, 0, 1],
        ],
        ChunkTransformationMatrixAxis=["X", "Y"],
    )
    return sidecar


def batch_sidecars(config, mosaic_context, tile_numbers) -> dict[int, dict[str, Any]]:
    """Sidecar content for each tile number of a batch."""
    return {number: tile_sidecar(config, mosaic_context, number) for number in tile_numbers}


def sidecar_path(image_path: str | Path) -> Path:
    """``x_OCT.nii.gz`` / ``x_OCT.nii`` -> ``x_OCT.json`` in the same folder."""
    path = Path(image_path)
    name = path.name
    for suffix in (".nii.gz", ".nii"):
        if name.lower().endswith(suffix):
            name = name[: -len(suffix)]
            break
    else:
        name = path.stem
    return path.with_name(name + ".json")


def write_sidecars(
    sidecars: Mapping[int, dict[str, Any]], image_paths: Mapping[int, str | Path]
) -> list[Path]:
    """Atomically write each tile's sidecar next to its archived image; returns the paths."""
    written = []
    for tile_number, content in sidecars.items():
        target = sidecar_path(image_paths[tile_number])
        handle, temporary = tempfile.mkstemp(
            prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
        )
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(content, stream, indent=2)
                stream.write("\n")
            os.replace(temporary, target)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
        written.append(target)
    return written
