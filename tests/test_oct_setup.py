"""ops oct setup writes the requested values into the PSOCTScanConfig block."""
from unittest.mock import patch

from opticstream.cli.oct import setup as oct_setup
from opticstream.config.psoct_scan_config import JSONParams, PSOCTScanConfig


def run_setup(tmp_path, **kwargs):
    saved = []
    with patch.object(oct_setup, "register_block_type"), \
            patch.object(oct_setup, "ensure_lock"), \
            patch.object(oct_setup, "load_dandi_api_key", return_value=None), \
            patch.object(PSOCTScanConfig, "save",
                         autospec=True, side_effect=lambda self, *a, **k: saved.append(self)):
        oct_setup.setup("sub-T", project_base_path=tmp_path / "base", **kwargs)
    return saved[0]


def test_body_part_details_goes_into_json_params(tmp_path):
    config = run_setup(tmp_path, body_part_details="hippocampus")
    assert config.json_params.BodyPartDetails == "hippocampus"
    assert config.json_params.SampleEmbedding == JSONParams().SampleEmbedding


def test_body_part_details_defaults_to_json_params_default(tmp_path):
    config = run_setup(tmp_path)
    assert config.json_params.BodyPartDetails == JSONParams().BodyPartDetails
