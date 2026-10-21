"""Project setup selects the dandi-api-key Secret block by default."""
from unittest.mock import patch

import pytest
from prefect.blocks.system import Secret

from opticstream.cli import setup_common
from opticstream.cli.setup_common import load_dandi_api_key
from opticstream.config.constants import DANDI_API_TOKEN_BLOCK_NAME


def missing(name):
    raise ValueError(f"Unable to find block document named {name}")


def test_default_block_is_loaded() -> None:
    secret = Secret(value="token")
    with patch.object(setup_common.Secret, "load", return_value=secret) as load:
        assert load_dandi_api_key(DANDI_API_TOKEN_BLOCK_NAME) is secret
    load.assert_called_once_with("dandi-api-key")


def test_missing_default_block_leaves_field_unset() -> None:
    with patch.object(setup_common.Secret, "load", side_effect=missing):
        assert load_dandi_api_key(DANDI_API_TOKEN_BLOCK_NAME) is None


def test_missing_named_block_raises() -> None:
    with patch.object(setup_common.Secret, "load", side_effect=missing):
        with pytest.raises(ValueError):
            load_dandi_api_key("someone-else-key")


@pytest.mark.parametrize("name", [None, ""])
def test_empty_name_leaves_field_unset(name) -> None:
    with patch.object(setup_common.Secret, "load") as load:
        assert load_dandi_api_key(name) is None
    load.assert_not_called()
