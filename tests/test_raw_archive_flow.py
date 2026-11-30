"""Raw-tile archiving (BATCH_READY -> archive -> BATCH_ARCHIVED)."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from niizarr import ZarrConfig

from opticstream.config.psoct_scan_config import PSOCTAcquisitionParams, PSOCTScanConfigModel
from opticstream.flows.psoct import tile_batch_archive_flow as archive_flow
from opticstream.flows.psoct.tile_file_reference import build_tile_file_reference_list
from opticstream.flows.psoct.utils import mosaic_context_from_ids
from opticstream.state.oct_project_state import OCTBatchId


def scan_config(root="/tmp", archive=True):
    return PSOCTScanConfigModel(
        project_name="sub-T",
        project_base_path=Path(root) / "base",
        archive_path=Path(root) / "archive" if archive else None,
        acquisition=PSOCTAcquisitionParams(grid_size_x_normal=2, grid_size_x_tilted=2,
                                           grid_size_y=2),
        zarr_config=ZarrConfig(),
    )


class RawArchiveFlowTests(unittest.TestCase):
    def run_flow(self, cfg):
        batch = OCTBatchId(project_name="sub-T", slice_id=1, mosaic_id=1, batch_id=2)
        refs = {1: SimpleNamespace(tile_number=1)}
        with patch.object(archive_flow, "get_run_logger", return_value=Mock()), \
             patch.object(archive_flow, "build_tile_file_reference_list",
                          return_value=refs) as build, \
             patch.object(archive_flow, "bids_sidecars_enabled", return_value=False), \
             patch.object(archive_flow, "archive_tile_batch") as archive:
            archive_flow.archive_tile_batch_flow.fn(
                batch_id=batch, config=cfg, file_list=[Path("a.nii")], force_rerun=True)
        return batch, build, archive

    def test_archives_batch(self):
        with TemporaryDirectory() as root:
            cfg = scan_config(root)
            batch, _, archive = self.run_flow(cfg)
            archive.assert_called_once()
            kwargs = archive.call_args.kwargs
            self.assertEqual(kwargs["batch_id"], batch)
            self.assertEqual(kwargs["archive_path"], cfg.archive_path)
            # Archive names use the block's acquisition_mosaic_map label for slot 1.
            label = next(k for k, v in cfg.acquisition.acquisition_mosaic_map.items() if v == 1)
            self.assertEqual(kwargs["acquisition_label"], label)
            self.assertTrue(kwargs["force_rerun"])

    def test_no_archive_path_is_a_no_op(self):
        with TemporaryDirectory() as root:
            _, build, archive = self.run_flow(scan_config(root, archive=False))
            build.assert_not_called()
            archive.assert_not_called()

    def test_batch_with_enface_maps_archives_only_spectral(self):
        """BATCH_READY's file_list holds each tile's spectral file and its en-face maps."""
        cfg = scan_config()
        names = [f"spectral_{image:04d}{suffix}.nii" for image in (3, 4)
                 for suffix in ("", "_processed_aip", "_processed_mip",
                                "_processed_orientation", "_processed_retardance")]
        context = mosaic_context_from_ids(slice_id=1, mosaic_id=1, mosaics_per_slice=2)
        refs = build_tile_file_reference_list([Path(n) for n in names], config=cfg,
                                              mosaic_context=context, batch_id=2)
        self.assertEqual(sorted(refs), [3, 4])
        self.assertEqual(refs[3].spectral_file_path, Path("spectral_0003.nii"))
        self.assertEqual(refs[3].aip_file_path, Path("spectral_0003_processed_aip.nii"))


if __name__ == "__main__":
    unittest.main()
