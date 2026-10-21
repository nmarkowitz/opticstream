from __future__ import annotations

import logging

from niizarr import ZarrConfig
from prefect.blocks.system import Secret

from opticstream.config.constants import DANDI_API_TOKEN_BLOCK_NAME

logger = logging.getLogger(__name__)


def default_zarr_config() -> ZarrConfig:
    return ZarrConfig(
        shard=(1024,),
        zarr_version=3,
        ome_zarr_version="0.5",
        overwrite=True,
        driver="tensorstore",
    )


def load_dandi_api_key(name: str | None) -> Secret | None:
    """The project's ``dandi_api_key`` Secret block; ``None`` or ``""`` leaves it unset.

    The default ``dandi-api-key`` block may not exist yet: setup then warns and leaves
    the field unset. A block named explicitly must exist.
    """
    if not name:
        return None
    try:
        return Secret.load(name)
    except ValueError:
        if name != DANDI_API_TOKEN_BLOCK_NAME:
            raise
        logger.warning(
            "Secret block %r not found; dandi_api_key left unset. Create it in the "
            "Prefect UI, or pass --dandi with another Secret block name.",
            name,
        )
        return None
