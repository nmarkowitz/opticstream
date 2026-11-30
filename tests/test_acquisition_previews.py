import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import nibabel as nib
import numpy as np

from niizarr import ZarrConfig

from opticstream.config.psoct_scan_config import PSOCTAcquisitionParams, PSOCTScanConfigModel
from opticstream.flows.psoct import acquisition_preview_flow as preview
from opticstream.state.oct_project_state import OCTMosaicId


# Short labels (aip_0001.nii) keep these fixtures readable; the default map uses processed_*.
SHORT_LABELS = {m: m for m in ("spectral", "aip", "mip", "ori", "ret", "surf")}


def config(root, pattern="{modality}_{image}.nii"):
    return SimpleNamespace(project_base_path=Path(root) / "out", mosaics_per_slice=2,
        acquisition=PSOCTAcquisitionParams(grid_size_y=2, grid_size_x_normal=2,
            grid_size_x_tilted=3, tile_overlap_x_normal=0, tile_overlap_y_normal=0,
            tile_overlap_x_tilted=0, tile_overlap_y_tilted=0, filename_pattern=pattern,
            filename_modality_map=dict(SHORT_LABELS)))


def test_default_modality_map_matches_acquisition_outputs():
    params = PSOCTAcquisitionParams(grid_size_x_normal=1, grid_size_x_tilted=1, grid_size_y=1)
    assert params.filename_modality_map == {
        "spectral": "spectral", "processed_aip": "aip", "processed_mip": "mip",
        "processed_orientation": "ori", "processed_retardance": "ret",
        "processed_surface_finding": "surf", "processed_biref": "biref"}


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cfg = config(self.root)
        self.ident = OCTMosaicId(project_name="test", slice_id=1, mosaic_id=1)

    def create_tiles(self, count=4):
        for m in preview.MODALITIES:
            for i in range(1, count + 1):
                data = np.full((8, 6, 1), i, dtype=np.float32)
                nib.save(nib.Nifti1Image(data, np.eye(4)), self.root / f"{m}_{i:04d}.nii")

    def test_naming_must_cover_enface_maps(self):
        self.assertIsNone(preview.naming_error(self.cfg))
        for pattern in (None, "spectral_{image}.nii"):
            cfg = config(self.root, pattern)
            self.assertIsNotNone(preview.naming_error(cfg))
            with self.assertRaises(ValueError):
                preview.expected_tiles(cfg, self.ident, self.root, "normal")
        cfg = config(self.root)
        cfg.acquisition.filename_modality_map = {"spectral": "spectral", "aip": "aip"}
        self.assertIn("mip, ori, ret", preview.naming_error(cfg))

    def test_expected_tiles_with_image_offset(self):
        self.create_tiles(8)
        files = preview.expected_tiles(self.cfg, self.ident, self.root, "normal")
        self.assertEqual(list(files["aip"]), [0, 1, 2, 3])
        self.assertEqual(files["aip"][2].name, "aip_0003.nii")
        # Continuous numbering: tile 1 of this mosaic is image 1 + image_offset.
        files = preview.expected_tiles(self.cfg, self.ident, self.root, "normal", image_offset=4)
        self.assertEqual(files["aip"][0].name, "aip_0005.nii")
        self.assertEqual(files["ori"][3].name, "ori_0008.nii")

    def test_modality_labels_and_any_padding(self):
        self.cfg = config(self.root, "spectral_{image}_{modality}.nii")
        self.cfg.acquisition.filename_modality_map = {
            "spectral": "spectral", "processed_aip": "aip", "processed_mip": "mip",
            "processed_orientation": "ori", "processed_retardance": "ret"}
        for name in ("spectral_0003_processed_aip.nii", "spectral_4_processed_aip.nii",
                     "spectral_0003_processed_orientation.nii", "spectral_0003_spectral.nii",
                     "spectral_0003_processed_surface_finding.nii",
                     "spectral_0003_processed_aip.nii.bak"):
            (self.root / name).write_bytes(b"x")
        files = preview.expected_tiles(self.cfg, self.ident, self.root, "normal")
        self.assertEqual(files["aip"][2].name, "spectral_0003_processed_aip.nii")
        self.assertEqual(files["aip"][3].name, "spectral_4_processed_aip.nii")
        self.assertEqual(files["ori"][2].name, "spectral_0003_processed_orientation.nii")
        # Missing tiles get a path that does not exist.
        self.assertFalse(files["mip"][2].exists())
        self.assertFalse(files["aip"][0].exists())

    def test_slice_and_acquisition_filter_and_ambiguity(self):
        self.cfg = config(self.root, "s{slice}_{acq}_{modality}_{image}.nii")
        for name in ("s1_normal_aip_01.nii", "s2_normal_aip_02.nii", "s1_tilted_aip_02.nii"):
            (self.root / name).write_bytes(b"x")
        files = preview.expected_tiles(self.cfg, self.ident, self.root, "normal")
        self.assertEqual(files["aip"][0].name, "s1_normal_aip_01.nii")
        self.assertFalse(files["aip"][1].exists())
        (self.root / "s1_normal_aip_1.nii").write_bytes(b"x")
        with self.assertRaises(ValueError):
            preview.expected_tiles(self.cfg, self.ident, self.root, "normal")

    def test_block_migration_drops_enface_preview(self):
        legacy = dict(
            project_name="p", project_base_path=str(self.root), zarr_config=ZarrConfig(),
            acquisition=dict(grid_size_y=2, grid_size_x_normal=2, grid_size_x_tilted=2),
            enface_preview=dict(aip_pattern="aip_{image}.nii", batch_enabled=True,
                                grid_config={"grid_type": "row-by-row", "order": "right-down"},
                                orientation_units="radians"))
        migrated = PSOCTScanConfigModel.model_validate(legacy)
        self.assertNotIn("enface_preview", migrated.model_dump())
        self.assertEqual(migrated.acquisition.orientation_units, "radians")
        legacy["enface_preview"] = {}
        self.assertEqual(
            PSOCTScanConfigModel.model_validate(legacy).acquisition.orientation_units, "degrees")

    def test_block_migration_drops_matlab_fields(self):
        """Blocks saved while MATLAB processing existed still load."""
        legacy = dict(
            project_name="p", project_base_path=str(self.root), zarr_config=ZarrConfig(),
            acquisition=dict(grid_size_y=2, grid_size_x_normal=2, grid_size_x_tilted=2),
            matlab_processing_enabled=True, matlab_root="/opt/psoct-toolbox/matlab",
            processing=dict(interpolation_method="wavelength", save_volume_outputs=True,
                            matlab_num_workers=4, flip_z=True),
            complex_tile_name_format="{tile_id}.nii.gz", volume_modalities=["dBI"],
            stitch_3d_volumes=True, mosaic_volume_format="v", mosaic_mask_format="m",
            slice_registered_format="r", mask_threshold_normal=60.0,
            mask_threshold_tilted=55.0, crop_focus_plane_depth=500,
            crop_focus_plane_offset=30, stitched_enface_slack_upload=True)
        migrated = PSOCTScanConfigModel.model_validate(legacy)
        dumped = migrated.model_dump()
        for name in legacy:
            if name not in ("project_name", "project_base_path", "zarr_config", "acquisition"):
                self.assertNotIn(name, dumped)
        self.assertEqual(migrated.acquisition.grid_size_y, 2)

    def test_single_tile_overlap_becomes_normal_overlap(self):
        legacy = dict(grid_size_y=2, grid_size_x_normal=2, grid_size_x_tilted=2, tile_overlap=15)
        acq = PSOCTAcquisitionParams.model_validate(legacy)
        self.assertEqual((acq.tile_overlap_x_normal, acq.tile_overlap_y_normal), (15, 15))
        self.assertEqual((acq.tile_overlap_x_tilted, acq.tile_overlap_y_tilted), (42, 20))

    def test_stitch_passes_xy_overlap_fractions(self):
        from linc_convert.modalities.psoct import mosaic as linc_mosaic
        self.create_tiles()
        files = preview.expected_tiles(self.cfg, self.ident, self.root, "normal")
        output = self.root / "stitched" / "aip.jpg"
        with patch.object(linc_mosaic, "mosaic2d", wraps=linc_mosaic.mosaic2d) as mosaic2d:
            preview.stitch_preview_modality.fn(self.cfg, files["aip"], "aip", output,
                                               overlap=(42, 0))
        self.assertEqual(mosaic2d.call_args.kwargs["tile_overlap"], (0.42, 0))

    def layout(self, files):
        with TemporaryDirectory() as scratch:
            out = preview.tile_config(self.cfg, files, (10, 20), .2, Path(scratch) / "tiles.yaml")
            import yaml
            return {t["tile_number"] - 1: (t["x"], t["y"], t["filepath"])
                    for t in yaml.safe_load(out.read_text())["tiles"]}

    def test_tilted_mosaic_uses_grid_size_y_tilted(self):
        self.cfg.acquisition.grid_size_y_tilted = 3
        tilted = OCTMosaicId(project_name="test", slice_id=1, mosaic_id=2)
        self.assertEqual(len(preview.expected_tiles(self.cfg, tilted, self.root, "t")["aip"]), 9)
        # Normal mosaics keep grid_size_y.
        self.assertEqual(len(preview.expected_tiles(self.cfg, self.ident, self.root, "n")["aip"]), 4)
        self.create_tiles(9)
        def stitch(cfg, files, modality, output, per_strip=None, overlap=None):
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(b"jpeg")
        with patch.object(preview, "stitch_preview_modality", side_effect=stitch) as stitched, \
             patch.object(preview, "slack_notifications_enabled", return_value=False):
            self.cfg.acquisition.tile_overlap_x_tilted = 42
            preview.run_preview(self.cfg, tilted, self.root, "t")
        self.assertEqual({c.kwargs["per_strip"] for c in stitched.call_args_list}, {3})
        # Tilted mosaics stitch with their own (x, y) overlap.
        self.assertEqual({c.kwargs["overlap"] for c in stitched.call_args_list}, {(42, 0)})
        # 3 strips of 3 tiles, snake by rows from the top: tiles 1-3 share a row and
        # tile 4 starts the second one.
        files = {i: Path(f"/data/image_{i + 1}.nii") for i in range(9)}
        with TemporaryDirectory() as scratch:
            import yaml
            out = preview.tile_config(self.cfg, files, (10, 20), 0, Path(scratch) / "t.yaml", 3)
            ys = {t["tile_number"]: t["y"] for t in yaml.safe_load(out.read_text())["tiles"]}
        self.assertEqual(len(set(ys.values())), 3)
        self.assertEqual(ys[1], ys[3])
        self.assertNotEqual(ys[3], ys[4])

    def test_tile_config_uses_linc_convert_grid(self):
        from linc_convert.modalities.psoct import generate_tile_config as grids
        # Fixed traversal; non-square acquisition: 3 strips of 2 tiles.
        self.assertEqual((preview.GRID_TYPE, preview.GRID_ORDER), ("snake-by-rows", "left-down"))
        expected = grids._generate_snake_by_rows(3, 2, 10, 20, .2, .2, "left-down",
                                                 "tile_{tile_number:04d}.nii")
        expected = [(round(t["x"]), round(t["y"])) for t in expected]
        files = {i: Path(f"/data/image_{i + 7}.nii") for i in range(6)}
        actual = self.layout(files)
        x0, y0 = min(x for x, _ in expected), min(y for _, y in expected)
        self.assertEqual([actual[i][:2] for i in range(6)],
                         [(x - x0, y - y0) for x, y in expected])
        self.assertEqual(actual[4][2], str(Path("/data/image_11.nii")))

    def test_tilted_grid(self):
        ident = OCTMosaicId(project_name="test", slice_id=1, mosaic_id=2)
        files = preview.expected_tiles(self.cfg, ident, self.root, "tilted")
        self.assertEqual(len(files["aip"]), 6)

    @patch.object(preview, "slack_notifications_enabled", return_value=False)
    def test_checkpoint_resume_then_slack(self, slack):
        self.create_tiles()
        def stitch(cfg, files, modality, output, per_strip=None, overlap=None):
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(b"jpeg")
        with patch.object(preview, "stitch_preview_modality", side_effect=stitch) as stitch_mock, \
             patch.object(preview, "upload_multiple_files_to_slack") as upload:
            preview.run_preview(self.cfg, self.ident, self.root, "normal")
            self.assertEqual(stitch_mock.call_count, len(preview.MODALITIES))
            upload.assert_not_called()
            preview.run_preview(self.cfg, self.ident, self.root, "normal")
            self.assertEqual(stitch_mock.call_count, len(preview.MODALITIES))
            slack.return_value = True
            upload.side_effect = lambda **kw: {p: True for p in kw["filepaths"]}
            preview.run_preview(self.cfg, self.ident, self.root, "normal")
            preview.run_preview(self.cfg, self.ident, self.root, "normal")
            upload.assert_called_once()
            self.assertEqual(stitch_mock.call_count, len(preview.MODALITIES))

    @patch.object(preview, "slack_notifications_enabled", return_value=True)
    def test_failed_upload_retries_only_missing_modalities(self, slack):
        self.create_tiles()
        def stitch(cfg, files, modality, output, per_strip=None, overlap=None):
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(b"jpeg")
        with patch.object(preview, "stitch_preview_modality", side_effect=stitch) as stitched, \
             patch.object(preview, "upload_multiple_files_to_slack") as upload:
            upload.side_effect = lambda **kw: {p: not Path(p).stem.endswith("_ret") for p in kw["filepaths"]}
            with self.assertRaises(RuntimeError):
                preview.run_preview(self.cfg, self.ident, self.root, "normal")
            self.assertTrue(upload.call_args.kwargs["initial_comment"].endswith(
                "\nOrder: aip, mip, orientation, retardance, surface finding"))
            upload.side_effect = lambda **kw: {p: True for p in kw["filepaths"]}
            preview.run_preview(self.cfg, self.ident, self.root, "normal")
            self.assertEqual(len(upload.call_args.kwargs["filepaths"]), 1)
            self.assertTrue(upload.call_args.kwargs["initial_comment"].endswith("\nOrder: retardance"))
            self.assertEqual(stitched.call_count, len(preview.MODALITIES))

    @patch.object(preview, "slack_notifications_enabled", return_value=False)
    def test_outputs_in_slice_folder_named_by_mosaic(self, slack):
        self.create_tiles()
        def stitch(cfg, files, modality, output, per_strip=None, overlap=None):
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(b"jpeg")
        folder = self.root / "out" / "slice-01" / "acquisition_previews"
        with patch.object(preview, "stitch_preview_modality", side_effect=stitch):
            result = preview.run_preview(self.cfg, self.ident, self.root, "normal")
            mosaic2 = OCTMosaicId(project_name="test", slice_id=1, mosaic_id=2)
            self.cfg.acquisition.grid_size_x_tilted = 2
            preview.run_preview(self.cfg, mosaic2, self.root, "tilted")
        self.assertEqual(result["aip"], str(folder / "mosaic_001_aip.jpg"))
        names = {p.name for p in folder.iterdir()}
        for prefix in ("mosaic_001", "mosaic_002"):
            for m in preview.MODALITIES:
                self.assertIn(f"{prefix}_{m}.jpg", names)
            self.assertIn(f"{prefix}_progress.json", names)
        self.assertEqual(len(names), 2 * (len(preview.MODALITIES) + 1))  # JPEGs only, no NIfTI

    def test_changed_input_invalidates_progress(self):
        self.create_tiles()
        files = preview.expected_tiles(self.cfg, self.ident, self.root, "normal")
        before = preview.fingerprint(self.cfg, files)
        progress_file = preview.progress_path(self.cfg, self.ident)
        preview.save_progress(progress_file, {"signature": before, "stitched": list(preview.MODALITIES), "uploaded": []})
        with (self.root / "aip_0001.nii").open("ab") as stream:
            stream.write(b"changed")
        after = preview.fingerprint(self.cfg, files)
        self.assertNotEqual(before, after)
        self.assertEqual(preview.read_progress(progress_file, after)["stitched"], [])

    def test_real_mosaic2d_singleton_nifti(self):
        from linc_convert.modalities.psoct import mosaic as linc_mosaic
        self.create_tiles()
        files = preview.expected_tiles(self.cfg, self.ident, self.root, "normal")
        stitched = {}
        real_mosaic2d = linc_mosaic.mosaic2d
        check = self.root / "check.nii"

        def capture(*args, **kwargs):
            # The flow asks for the JPEG only; also write a NIfTI here to check the layout.
            stitched["kwargs"] = kwargs
            real_mosaic2d(*args, nifti_output=str(check), **kwargs)
            stitched["data"] = nib.load(check, mmap=False).get_fdata().squeeze()

        for modality in ("aip", "ori"):
            output = self.root / "stitched" / f"{modality}.jpg"
            with patch.object(linc_mosaic, "mosaic2d", side_effect=capture):
                jpeg = preview.stitch_preview_modality.fn(self.cfg, files[modality], modality, output)
            self.assertEqual(jpeg, output)
            self.assertTrue(jpeg.is_file())
            kwargs = stitched["kwargs"]
            self.assertNotIn("nifti_output", kwargs)
            self.assertEqual(kwargs["jpeg_output"], str(output))
            self.assertEqual(kwargs["angle_to_rgb"], modality == "ori")
            self.assertEqual(kwargs["angle_units"], "deg")
            # Only the JPEG is written next to the previews.
            self.assertEqual(sorted(p.name for p in output.parent.iterdir()),
                             sorted({"aip.jpg", modality + ".jpg"}))
            result = stitched["data"]
            self.assertEqual(result.shape, (16, 12))
            # snake-by-rows / left-down: the first row (y = 0) runs right to left
            # (tile 1 right of tile 2), the second comes back left to right.
            self.assertAlmostEqual(result[11, 3], 1, places=4)
            self.assertAlmostEqual(result[3, 3], 2, places=4)
            self.assertAlmostEqual(result[3, 9], 3, places=4)
            self.assertAlmostEqual(result[11, 9], 4, places=4)

    def test_radian_orientation_read_as_radians(self):
        from linc_convert.modalities.psoct import mosaic as linc_mosaic
        self.cfg.acquisition.orientation_units = "radians"
        self.create_tiles()
        files = preview.expected_tiles(self.cfg, self.ident, self.root, "normal")
        output = self.root / "stitched" / "ori.jpg"
        with patch.object(linc_mosaic, "mosaic2d", wraps=linc_mosaic.mosaic2d) as mosaic2d:
            preview.stitch_preview_modality.fn(self.cfg, files["ori"], "ori", output)
        self.assertEqual(mosaic2d.call_args.kwargs["angle_units"], "rad")
        self.assertTrue(output.is_file())

    def test_surf_previewed_only_when_mapped(self):
        self.assertIn("surf", preview.preview_modalities(self.cfg))
        self.cfg.acquisition.filename_modality_map = {m: m for m in preview.REQUIRED_MODALITIES}
        self.assertEqual(preview.preview_modalities(self.cfg), preview.REQUIRED_MODALITIES)
        self.assertIsNone(preview.naming_error(self.cfg))
        self.create_tiles()
        self.assertNotIn("surf", preview.expected_tiles(self.cfg, self.ident, self.root, "normal"))


if __name__ == "__main__":
    unittest.main()
