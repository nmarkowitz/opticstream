"""
Prefect Blocks for project configuration.

This module defines custom Prefect Blocks for managing project-level configuration.
Blocks provide typed configuration schemas with validation and UI management.

See: https://docs.prefect.io/v3/concepts/blocks
"""

from typing import Any, Dict, List, Literal, Optional
from enum import Enum
from pathlib import Path

from prefect.blocks.core import Block
from prefect.blocks.system import Secret
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from niizarr import ZarrConfig
from opticstream.config.utils import with_positions
from opticstream.utils.naming_convention import normalize_project_name
    

class TileSavingType(str, Enum):
    """Enumeration of tile saving types."""

    COMPLEX = "complex"
    SPECTRAL = "spectral"
    SPECTRAL_12bit = "spectral_12bit"
    COMPLEX_WITH_SPECTRAL = "complex_with_spectral"
    PROCESSED_WITH_SPECTRAL = "processed_with_spectral"


class EnfaceModality(str, Enum):
    """Enumeration of enface modalities."""

    AIP = "aip"
    MIP = "mip"
    RET = "ret"
    ORI = "ori"
    BIREF = "biref"
    SURF = "surf"
    MUS = "mus"


@with_positions
class PSOCTAcquisitionParams(BaseModel):
    """Physical / hardware facts about the acquisition."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)
    filename_pattern: Optional[str] = Field(
        default="spectral_{image}_{modality}.nii",
        description=(
            "Full input filename template; the default spectral_{image}_{modality}.nii numbers tiles "
            "continuously across mosaics and slices; null selects legacy mosaic_<M>_image_<N> naming. "
            "Example: sub-{subject}_sample-slice{slice}_chunk-{image}_acq-{acq}_{modality}{extension}. "
            "slice037/chunk-0041/acq-normal0deg means slice 37, image 41, and the mosaic slot mapped from normal0deg. "
            "Required placeholder: {image}; optional: {slice}, {acq} (acquisition label), {subject}, {modality}, {extension}. "
            "Without {slice}/{acq} (e.g. spectral_{image}_{modality}.nii), pass them to `ops oct watch` "
            "via --slice and --acquisition (or --mosaic). "
            "Numbers accept zero padding; do not use :04d format specifiers. Literals and labels are case-sensitive. "
            "Suffixes/extensions may be literals or placeholders; matching an extension does not add support for its file format."
        ),
    )
    acquisition_mosaic_map: Dict[str, int] = Field(
        default_factory=lambda: {"normal0deg": 1, "tilted15deg": 2},
        description="Exact acquisition labels mapped to 1-based mosaic slots within each slice. Edit angles freely, e.g. normal5deg: 1. Slot 1 is normal; remaining slots follow the project's existing mosaic ordering. Source mosaic = (slice - 1) * mosaics_per_slice + slot.",
    )
    filename_default_modality: str = Field(
        default="spectral", description="Modality label when filename_pattern omits {modality}, including patterns with a literal suffix.",
    )
    filename_modality_map: Dict[str, Literal["spectral", "complex", "processed", "aip", "mip", "ori", "ret", "surf", "biref", "dbi"]] = Field(
        default_factory=lambda: {
            "spectral": "spectral",
            "processed_aip": "aip",
            "processed_mip": "mip",
            "processed_orientation": "ori",
            "processed_retardance": "ret",
            "processed_surface_finding": "surf",
            "processed_biref": "biref",
        },
        description="Map filename modality labels to processing types; e.g. rawscan: spectral, processed_aip: aip. The default matches OCTAcquisition's spectral and processed_* enface outputs; add complex/processed labels for complex input. Unknown labels are ignored. No fixed _spectral.nii suffix is required. Acquisition enface previews read the files mapped to aip, mip, ori and ret (filename_pattern needs {modality}); the 3D optic-axis fit also reads biref.",
    )
    orientation_units: Literal["degrees", "radians"] = Field(
        default="degrees",
        description="Units of acquisition-written orientation maps. Enface previews colour orientation in degrees; radians are converted by mosaic2d.",
    )

    @model_validator(mode="before")
    @classmethod
    def split_tile_overlap(cls, value: Any) -> Any:
        """Blocks saved with the single tile_overlap: it becomes the normal X/Y overlap."""
        if not isinstance(value, dict) or "tile_overlap" not in value:
            return value
        value = dict(value)
        overlap = value.pop("tile_overlap")
        if overlap is not None:
            value.setdefault("tile_overlap_x_normal", overlap)
            value.setdefault("tile_overlap_y_normal", overlap)
        return value

    @field_validator("filename_pattern", mode="before")
    @classmethod
    def rename_acquisition_placeholder(cls, value):
        """Saved patterns from before the {acquisition} -> {acq} rename."""
        if isinstance(value, str):
            return value.replace("{acquisition}", "{acq}")
        return value

    @field_validator("filename_pattern")
    @classmethod
    def validate_filename_pattern(cls, value):
        if value is not None:
            from opticstream.utils.oct_input_naming import compile_pattern
            compile_pattern(value)
        return value

    @field_validator("acquisition_mosaic_map")
    @classmethod
    def validate_acquisition_mosaic_map(cls, value):
        if any(not label or slot < 1 for label, slot in value.items()):
            raise ValueError("Acquisition labels must be nonempty and mosaic slots positive.")
        return value
    grid_size_x_normal: int = Field(
        ...,
        ge=1,
        description=(
            "Number of batches (columns) per mosaic for normal illumination (required)"
        ),
    )
    grid_size_x_tilted: int = Field(
        ...,
        ge=1,
        description=(
            "Number of batches (columns) per mosaic for tilted illumination (required)"
        ),
    )
    grid_size_y: int = Field(
        ...,
        ge=1,
        description=(
            "Number of tiles per batch (rows) - determines batch size (required). "
            "Used for normal illumination, and for tilted unless grid_size_y_tilted is set"
        ),
    )
    grid_size_y_tilted: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Number of tiles per batch (rows) for tilted illumination; "
            "unset uses grid_size_y"
        ),
    )

    tile_size_x_normal: int = Field(
        default=350,
        ge=1,
        description=(
            "Number of pixels in the x-direction for normal illumination tiles"
        ),
    )
    tile_size_x_tilted: int = Field(
        default=200,
        ge=1,
        description=(
            "Number of pixels in the x-direction for tilted illumination tiles"
        ),
    )
    tile_size_y: int = Field(
        default=350,
        ge=1,
        description="Number of pixels in the y-direction for tiles",
    )
    tile_size_z: int = Field(
        default=1152,
        ge=1,
        description="Number of pixels in the z-direction for tiles",
    )
    tile_overlap_x_normal: float = Field(
        default=20.0,
        ge=0.0,
        lt=100.0,
        description="Overlap between normal-illumination tiles along X (between batches), in percent",
    )
    tile_overlap_y_normal: float = Field(
        default=20.0,
        ge=0.0,
        lt=100.0,
        description="Overlap between normal-illumination tiles along Y (within a batch), in percent",
    )
    tile_overlap_x_tilted: float = Field(
        default=42.0,
        ge=0.0,
        lt=100.0,
        description="Overlap between tilted-illumination tiles along X (between batches), in percent",
    )
    tile_overlap_y_tilted: float = Field(
        default=20.0,
        ge=0.0,
        lt=100.0,
        description="Overlap between tilted-illumination tiles along Y (within a batch), in percent",
    )
    mechanical_tilt_deg: float = Field(
        default=0.0,
        description=(
            "Mechanical tilt of the sample, in degrees, for the second mosaic of each slice. "
            "Logged in the BIDS sidecar's ImageAcquisitionProtocol for mosaic 2 tiles"
        ),
    )
    scan_resolution_3d: List[float] = Field(
        (
            0.01,
            0.01,
            0.0025,
        ),  # Intentional default value, default factory does not work with prefect blocks UI
        description=(
            "Scan resolution for 3D volumes [x, y, z] in millimeters "
            "(default: [0.01, 0.01, 0.0025])"
        ),
    )
    tile_saving_type: TileSavingType = Field(
        default=TileSavingType.SPECTRAL,
        description="Type of tile saving format",
    )
    wavelength_um: float = Field(
        default=1.31,
        gt=0.0,
        description="Center wavelength in microns",
    )
    slice_thickness_um: float = Field(
        default=500.0,
        gt=0.0,
        description="Physical slice thickness in microns",
    )

    @field_validator("scan_resolution_3d")
    @classmethod
    def validate_scan_resolution_3d(cls, value: List[float]) -> List[float]:
        if len(value) != 3:
            raise ValueError(
                "scan_resolution_3d must contain exactly 3 values [x, y, z]"
            )
        if any(v <= 0 for v in value):
            raise ValueError("scan_resolution_3d values must be > 0")
        return value


class JSONParams(BaseModel):
    """User-entered fields of the BIDS sidecar JSON written next to each archived tile.

    Everything else in the sidecar is fixed or computed from the scan config
    (opticstream/utils/bids_sidecar.py).
    """
    Manufacturer: str = Field(default="Custom", description="Scanner manufacturer")
    ManufacturersModelName: str = Field(
        default="Custom", description="Manufacturer's model name of the scanner"
    )
    StationName: str = Field(
        default="Human Swept-Source PSOCT System",
        description="Name of the imaging system",
    )
    BodyPartDetails: str = Field(
        default="corpus callosum", description="Region of the brain that was imaged"
    )
    SampleEmbedding: str = Field(
        default="agarose", description="Medium the sample is embedded in"
    )
    SampleFixation: str = Field(
        default="mineral oil",
        description="Medium the sample is placed in bath",
    )
    TissueDeformationScaling: float = Field(
        default=100,
        description="Tissue deformation relative to the fresh sample, in percent",
    )
    SampleEmbeddingRefractiveIndex: float = Field(
        default=1.42,
        gt=0.0,
        description="Refractive index of the embedding medium (in AcquisitionParameters)",
    )
    ImageAcquisitionProtocol: str = Field(
        default=(
            "data was acquired using a 1310nm swept-source OCT system with "
            "polarization sensitivity"
        ),
        description=(
            "Description of the system and acquisition. The scan pattern, tile step "
            "sizes and, for each slice's second mosaic, the mechanical tilt are appended"
        ),
    )


@with_positions
class OpticAxis3DParams(BaseModel):
    """Two-view 3D optic-axis fit of each slice (fit-optic-axis-3d-slice, on SLICE_READY).

    Runs PSOCTRec (Julia) on the acquisition's en-face tiles of the slice's normal and
    tilted mosaics: stitch, register tilted to normal, fit the 3D axis, DEC map. Needs
    mosaics_per_slice = 2, acquisition.mechanical_tilt_deg and labels for aip, mip, ori,
    ret and biref in acquisition.filename_modality_map. Outputs go to
    {project_base_path}/slice-NN/optic_axis_3d/.
    """

    model_config = ConfigDict(extra="forbid", validate_assignment=True)
    enabled: bool = Field(
        default=False,
        description="Fit the 3D optic axis of each slice once all its mosaics are in (SLICE_READY)",
    )
    julia_path: Path = Field(
        default=Path("/usr/pubsw/packages/julia/1.12.6/bin/julia"),
        description="Julia executable",
    )
    psoctrec_project: Path | None = Field(
        default=None,
        description="PSOCTRec Julia project folder (PSOCTRec-linc-human-system), passed as --project",
    )
    julia_depot: Path | None = Field(
        default=None,
        description="JULIA_DEPOT_PATH with PSOCTRec's packages installed; unset uses Julia's default",
    )
    threads: int = Field(default=8, ge=1, description="Julia threads (-t)")
    tissue_refractive_index: float = Field(
        default=1.46,
        gt=1.0,
        description="Tissue refractive index; the tilted view's angle in tissue is asin(sin(mechanical_tilt_deg) / n)",
    )
    tilt_direction_deg: float = Field(
        default=-90.0,
        description="In-plane direction the tilted beam leans toward (PSOCTRec registration; -90 = toward -dim1)",
    )


# Fields of blocks saved before MATLAB processing was removed; dropped on load.
REMOVED_FIELDS = frozenset({
    "matlab_processing_enabled",
    "matlab_root",
    "processing",
    "complex_tile_name_format",
    "volume_modalities",
    "stitch_3d_volumes",
    "mosaic_volume_format",
    "mosaic_mask_format",
    "slice_registered_format",
    "mask_threshold_normal",
    "mask_threshold_tilted",
    "crop_focus_plane_depth",
    "crop_focus_plane_offset",
    "stitched_enface_slack_upload",
})


@with_positions
class PSOCTScanConfigModel(BaseModel):
    """
    Project-level configuration block.

    Stores all project-specific parameters needed for processing workflows.
    Block instances should be saved with name: "{project_name}-config"

    Please repect the validation rules and constraints defined in the models, some validation rules are not enforced by the Prefect blocks UI but will be enforced by
    """

    model_config = ConfigDict(
        validate_assignment=True, revalidate_instances="always"
    )

    @model_validator(mode="before")
    @classmethod
    def drop_removed_fields(cls, value: Any) -> Any:
        """Let blocks saved by older versions load.

        - enface_preview: preview file names now come from acquisition.filename_pattern
          and filename_modality_map, and the grid is fixed; only its
          orientation_units is kept (moved to acquisition).
        - MATLAB processing was removed: its options and the fields that only
          described MATLAB outputs (REMOVED_FIELDS) are dropped.
        """
        if not isinstance(value, dict):
            return value
        if "enface_preview" not in value and not REMOVED_FIELDS.intersection(value):
            return value
        value = {k: v for k, v in value.items() if k not in REMOVED_FIELDS}
        if "enface_preview" in value:
            legacy = value.pop("enface_preview") or {}
            units = legacy.get("orientation_units") if isinstance(legacy, dict) else None
            acquisition = value.get("acquisition")
            if units and isinstance(acquisition, dict):
                value["acquisition"] = {"orientation_units": units, **acquisition}
        return value

    project_name: str = Field(
        ...,
        min_length=1,
        description="Unique project identifier, follow BIDS naming convention if possible with all common fields (e.g. sub-\<subject_id\>_ses-\<session_id\>)",
    )
    project_base_path: Path = Field(
        ...,
        description="Base filesystem path for project data. All intermediate and output files should be stored under this path.",
    )

    mosaics_per_slice: Literal[2, 3] = Field(
        default=2,
        ge=1,
        description="Number of mosaics, use 2 for human systems with normal and tilted illuminations, use 3 for macaque systems",
    )

    acquisition: PSOCTAcquisitionParams = Field(
        ...,
        description="Physical and hardware facts about the acquisition",
    )

    json_params: JSONParams = Field(
        default_factory=JSONParams,
        description=(
            "User-entered fields of the BIDS sidecar JSON written next to each archived "
            "raw tile when the bids-sidecars-enabled Prefect Variable is true"
        ),
    )

    delete_spectral_after_previews: bool = Field(
        default=False,
        description=(
            "Delete a slice's raw spectral tiles as the slice's last operation: once every "
            "mosaic's en-face maps are stitched (MOSAIC_ENFACE_STITCHED), every archive "
            "and DANDI upload this block enables is done for the slice, and no flow run "
            "for the slice is still active. Checked every 5 minutes by "
            "sweep-spectral-cleanup (served by `ops oct serve all <project>`). Enface "
            "maps are kept."
        ),
    )

    dandiset_path: Path | None = Field(
        default=None,
        description=(
            "Root path of the target DANDI dataset for upload, if not set, output will not be uploaded to DANDI."
            "Path must include a dandiset.yaml file, e.g. /path/to/dandiset/dandiset.yaml. "
            "Can be the same path as the archive_path"
        )
    )
    dandi_api_key: Secret | None = Field(
        default=None,
        description=(
            "Prefect Secret block containing the DANDI/LINC API key. Project setup "
            "selects the 'dandi-api-key' block by default. If not set, the uploader "
            "uses its instance-specific default Secret block."
        ),
    )
    archive_path: Path | None = Field(
        default=None,
        description=("Archive root path where raw tiles will be archived to, if not set, raw tiles will not be archived"
                     "For BIDS compatibility, this should be structured as <archive_path>/rawdata/sub-<subject_id>/micr"),
    )
    archive_tile_name_format: str = Field(
        default=(
            "{project_name}_sample-slice{slice_id:04d}_acq-{acq}_chunk-{tile_id:04d}_OCT.nii.gz"
        ),
        description=(
            "Filename template for archived tile outputs "
            "(supports placeholders: project_name, slice_id, tile_id, acq)"
            "BIDS compliant naming: sub-<subject_id>_sample-slice<slice_id>_acq-<acq>_chunk-<tile_id>_OCT.nii.gz"
            "If 'project_name' is not 'sub-<subject_id>', then replace 'project_name' with 'sub-<subject_id>' in the template for BIDS compliance"
        ),
    )
    mosaic_enface_format: str = Field(
        default=(
            "{project_name}_sample-slice{slice_id:04d}_acq-{acq}_proc-{modality}_OCT.nii.gz"
        ),
        description=(
            "Filename template for stitched enface outputs "
            "(supports placeholders: project_name, slice_id, acq, modality)"
        ),
    )
    enface_modalities: List[EnfaceModality] = Field(
        default=[
            EnfaceModality.RET,
            EnfaceModality.ORI,
            EnfaceModality.BIREF,
            EnfaceModality.MIP,
            EnfaceModality.SURF,
            EnfaceModality.AIP,
        ],
        description=(
            "Enface modalities of the project's outputs. Not read by the current "
            "pipeline: the en-face stitch uses the maps named in "
            "acquisition.filename_modality_map"
        ),
    )
    zarr_config: ZarrConfig = Field(
        ...,
        description="OME-Zarr writer configuration for stitched outputs",
    )
    optic_axis_3d: OpticAxis3DParams = Field(
        default_factory=OpticAxis3DParams,
        description="Two-view 3D optic-axis fit of each slice with PSOCTRec (off by default)",
    )


class PSOCTScanConfig(PSOCTScanConfigModel, Block):
    """
    Project-level configuration block.

    Stores all project-specific parameters needed for processing workflows.
    Block instances should be saved with name: "{project_name}-config"
    """

def get_psoct_scan_config_block_name(project_name: str) -> str:
    return f"{normalize_project_name(project_name)}-psoct-config"

def get_psoct_scan_config(
    project_name: str, override_config_name: Optional[str] = None
) -> PSOCTScanConfig:
    """
    Get the scan configuration for a project.
    """
    return PSOCTScanConfig.load(
        override_config_name or f"{normalize_project_name(project_name)}-psoct-config"
    )
