from typing import List, Optional

from cyclopts import App
from prefect import serve

from opticstream.cli.oct import oct_cli
from opticstream.utils.runtime_paths import chdir_to_opticstream_install_root
from opticstream.flows.psoct.acquisition_preview_flow import (
    to_deployment as acquisition_preview_deployments,
)
from opticstream.flows.psoct.optic_axis_3d_flow import (
    to_deployment as optic_axis_3d_deployments,
)
from opticstream.flows.psoct.spectral_cleanup_flow import (
    to_deployment as spectral_cleanup_deployments,
)
from opticstream.flows.psoct.tile_batch_archive_flow import (
    to_deployment as tile_batch_archive_deployments,
)
from opticstream.flows.psoct.tile_batch_upload_flow import (
    to_deployment as tile_batch_upload_deployments,
)

serve_cli = oct_cli.command(App(name="serve"))

COMMON_TAGS = ["linc", "psoct"]


def _normalize_project_name(project_name: str) -> Optional[str]:
    """
    Force project_name to be provided.
    If project_name == "all", return None so triggers apply to all projects.
    """
    if not project_name:
        raise ValueError("project_name is required. Use 'all' to target all projects.")
    return None if project_name == "all" else project_name


def build_deployments(
    *,
    project_name: str,
    deployment_name: str = "local",
    concurrency_limit: int = 1,
) -> List:
    """
    Build all standard deployments.

    - BATCH_READY -> archive the batch's raw tiles (emits BATCH_ARCHIVED)
    - BATCH_ARCHIVED -> DANDI upload (emits BATCH_DANDI_UPLOADED)
    - MOSAIC_READY -> en-face stitch + Slack QC (emits MOSAIC_ENFACE_STITCHED,
      then SLICE_READY once every mosaic of the slice is stitched)
    - SLICE_READY -> two-view 3D optic axis with PSOCTRec, when the project's
      optic_axis_3d.enabled is set (emits SLICE_OPTIC_AXIS_3D)
    - spectral cleanup (manual; scheduled sweep for a named project)

    project_name is required.
    Use project_name='all' to make it None internally.
    """
    normalized_project_name = _normalize_project_name(project_name)

    deployments: list = []

    # ============================================================================
    # Tile Batch Flow Deployments
    # ============================================================================
    deployments.extend(
        tile_batch_archive_deployments(
            project_name=normalized_project_name,
            deployment_name=deployment_name,
            extra_tags=COMMON_TAGS,
            concurrency_limit=concurrency_limit,
        )
    )
    deployments.extend(
        tile_batch_upload_deployments(
            project_name=normalized_project_name,
            deployment_name=deployment_name,
            extra_tags=COMMON_TAGS,
        )
    )

    # ============================================================================
    # Mosaic Flow Deployments
    # ============================================================================
    deployments.extend(
        acquisition_preview_deployments(
            project_name=normalized_project_name,
            deployment_name=deployment_name,
            extra_tags=COMMON_TAGS,
        )
    )

    # ============================================================================
    # Slice Flow Deployments
    # ============================================================================
    deployments.extend(
        optic_axis_3d_deployments(
            project_name=normalized_project_name,
            deployment_name=deployment_name,
            extra_tags=COMMON_TAGS,
        )
    )
    # The scheduled sweep needs one project; with 'all' only the manual flow is served.
    deployments.extend(spectral_cleanup_deployments(
        project_name=normalized_project_name,
        deployment_name=deployment_name,
        extra_tags=COMMON_TAGS,
    ))
    return deployments


@serve_cli.command
def all(
    project_name: str,
    deployment_name: str = "local",
    concurrency_limit: int = 1,
    exclude: Optional[list[str]] = None,
):
    chdir_to_opticstream_install_root()
    services = build_deployments(
        project_name=project_name,
        deployment_name=deployment_name,
        concurrency_limit=concurrency_limit,
    )

    if exclude:
        exclude_set = set(exclude)
        services = [
            deployment
            for deployment in services
            if getattr(deployment, "flow_name", None) not in exclude_set
        ]

    if not services:
        raise ValueError("No deployments to serve (all services excluded).")

    serve(*services)
