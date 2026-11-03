"""BIDS sidecar JSON files for archived OCT tiles.

Each archived tile (raw or complex) can get a ``<name>.json`` sidecar. The user-entered
fields come from the scan config's ``json_params`` (``JSONParams``); everything else is
fixed (``FIXED_FIELDS``) or computed from the scan config: PixelSize (mm), SliceThickness
(mm), AcquisitionParameters, and ChunkTransformationMatrix, which places the tile at its
nominal position in the mosaic, from its acquisition order. Two Prefect Variables switch
writing and DANDI upload on and off server-wide.
"""

from __future__ import annotations

import json
import os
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
GRID_TYPE = "snake-by-rows"
GRID_ORDER = "left-down"
PIXEL_SIZE_UNITS = "mm"
# Sidecar fields that are the same for every project.
FIXED_FIELDS = {
    "InstitutionName": "Martinos Biomedical Imaging Center",
    "BodyPart": "BRAIN",
    "SampleEnvironment": "ex vivo",
}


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
    tile width and overlaps via ``mosaic_context``.
    """
    pixel_size = pixel_size_mm(config)
    overlap_x, overlap_y = mosaic_context.tile_overlap(config)
    return (
        round(mosaic_context.tile_size_x(config) * (1.0 - overlap_x / 100.0) * pixel_size[0], 6),
        round(mosaic_context.tile_size_y(config) * (1.0 - overlap_y / 100.0) * pixel_size[1], 6),
    )


def _number(value: float) -> int | float:
    """Whole numbers as int so JSON shows ``350`` rather than ``350.0``."""
    return int(value) if float(value).is_integer() else value


def _acquisition_protocol(params, xstep: float, ystep: float, tilt: float | None) -> str:
    """The user's protocol text followed by the scan pattern, steps and tilt, as one string."""
    parts = [params.ImageAcquisitionProtocol.strip().rstrip(";")]
    parts.append(f"acquisition was performed in a {GRID_TYPE} pattern ordered {GRID_ORDER}")
    parts.append(
        f"acquisition was performed with a {xstep:g}mm step size in X direction "
        f"and {ystep:g}mm step size in Y direction"
    )
    if tilt is not None:
        parts.append(f"acquired at mechanical tilt of {tilt:g} degrees")
    parts.append(
        f"tissue imaged was still on the tissue block and not sliced until after acquisition"
    )
    return "; ".join(part for part in parts if part)


def _array_order(x_pixels: int, y_pixels: int, z_pixels: int, complex_tile: bool) -> str:
    """How the tile's NIfTI array is laid out."""
    if complex_tile:
        return (
            f"Complex Jones volume (float32). Array order is [4 x {x_pixels} A-lines: "
            "real(J1), imag(J1), real(J2), imag(J2), fast axis, X; "
            f"B-scan ({y_pixels}; slow axis, Y); depth]"
        )
    return (
        f"Array order is [spectral sample ({z_pixels}, k-space), A-line (2 x {x_pixels}: "
        "channel 1 co-polarization, then channel 2 cross-polarization; fast axis, X), "
        f"B-scan ({y_pixels}; slow axis, Y)]"
    )


def tile_sidecar(
    config, mosaic_context, tile_number: int, complex_tile: bool = False
) -> dict[str, Any]:
    """Sidecar content for one tile.

    ``config.json_params`` supplies the user-entered fields; the rest is fixed or
    computed. Tiles of each slice's second mosaic note the mechanical tilt in
    ImageAcquisitionProtocol. The translation is the tile's nominal offset from the
    mosaic's first grid cell, column/row x step, in PixelSizeUnits (mm).
    ``complex_tile`` selects the complex-volume array description.
    """
    params = config.json_params
    xstep, ystep = tile_step_mm(config, mosaic_context)
    tilted = mosaic_position_in_slice(mosaic_context.mosaic_id, config.mosaics_per_slice) == 2
    tilt = float(config.acquisition.mechanical_tilt_deg) if tilted else 0.0
    grid = Grid(
        GRID_TYPE,
        rows=mosaic_context.grid_size_y(config),
        columns=mosaic_context.grid_size_x(config),
        direction=GRID_ORDER,
    )
    x_pixels = mosaic_context.tile_size_x(config)
    y_pixels = mosaic_context.tile_size_y(config)
    z_pixels = config.acquisition.tile_size_z
    tile = grid[tile_number]
    return {
        "Manufacturer": params.Manufacturer,
        "ManufacturersModelName": params.ManufacturersModelName,
        "StationName": params.StationName,
        "InstitutionName": FIXED_FIELDS["InstitutionName"],
        "SliceThickness": round(config.acquisition.slice_thickness_um / 1000.0, 9),
        "PixelSize": pixel_size_mm(config),
        "PixelSizeUnits": PIXEL_SIZE_UNITS,
        "BodyPart": FIXED_FIELDS["BodyPart"],
        "BodyPartDetails": params.BodyPartDetails,
        "SampleEnvironment": FIXED_FIELDS["SampleEnvironment"],
        "SampleEmbedding": params.SampleEmbedding,
        "SampleFixation": params.SampleFixation,
        "TissueDeformationScaling": _number(params.TissueDeformationScaling),
        "ChunkTransformationMatrix": [
            [1, 0, round(tile.col * xstep, 6)],
            [0, 1, round(tile.row * ystep, 6)],
            [0, 0, 1],
        ],
        "ChunkTransformationMatrixAxis": ["X", "Y"],
        "ImageAcquisitionProtocol": _acquisition_protocol(
            params, xstep, ystep, tilt if tilted else None
        ),
        "AcquisitionParameters": {
            "CentralWavelength": f"{config.acquisition.wavelength_um * 1000.0:g} nm",
            "XStepSize": f"{xstep:g} mm",
            "YStepSize": f"{ystep:g} mm",
            "ZStepSize": "n/a",
            "XPixelNumber": x_pixels,
            "YPixelNumber": y_pixels,
            "ZPixelNumber": z_pixels,
            "MechanicalTilt": f"{tilt:g} degrees",
            "GridOrder": GRID_ORDER,
            "GridType": GRID_TYPE,
            "GridNumRows": grid.rows,
            "GridNumCols": grid.columns,
            # 1-based; the same grid cell as ChunkTransformationMatrix.
            "ChunkNumber": tile_number,
            "ColNumber": tile.col + 1,
            "RowNumber": tile.row + 1,
            "Acquisition": mosaic_context.acq_for_filenames,
            "SliceNumber": mosaic_context.slice_id,
            "SampleEmbeddingRefractiveIndex": _number(params.SampleEmbeddingRefractiveIndex),
        },
        "OtherAcquisitionParameters": _array_order(x_pixels, y_pixels, z_pixels, complex_tile),
    }


def batch_sidecars(
    config, mosaic_context, tile_numbers, complex_tile: bool = False
) -> dict[int, dict[str, Any]]:
    """Sidecar content for each tile number of a batch."""
    return {
        number: tile_sidecar(config, mosaic_context, number, complex_tile)
        for number in tile_numbers
    }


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
