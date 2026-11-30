"""fit-optic-axis-3d-slice: tile list from the acquisition previews, job files, Julia call."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from opticstream.config.psoct_scan_config import OpticAxis3DParams, PSOCTAcquisitionParams
from opticstream.flows.psoct import acquisition_preview_flow as preview
from opticstream.flows.psoct import optic_axis_3d_flow as fit
from opticstream.state.oct_project_state import OCTMosaicId, OCTSliceId

MAPS = ("spectral", "aip", "mip", "ori", "ret", "surf", "biref")


def config(root, **acquisition):
    # Slice = normal mosaic of 2x2 tiles (images 1-4), then tilted 3x3 (images 5-13).
    params = dict(grid_size_y=2, grid_size_y_tilted=3, grid_size_x_normal=2, grid_size_x_tilted=3,
                  tile_overlap_x_normal=0, tile_overlap_y_normal=0, tile_overlap_x_tilted=0,
                  tile_overlap_y_tilted=0, filename_pattern="spectral_{image}_{modality}.nii",
                  filename_modality_map={m: m for m in MAPS}, mechanical_tilt_deg=23.0)
    params.update(acquisition)
    return SimpleNamespace(
        project_name="test", project_base_path=Path(root) / "out", mosaics_per_slice=2,
        acquisition=PSOCTAcquisitionParams(**params),
        optic_axis_3d=OpticAxis3DParams(enabled=True, psoctrec_project=Path("/psoctrec"),
                                        julia_depot=Path("/depot"), threads=4))


def fake_stitch(cfg, files, modality, output, per_strip=None, overlap=None):
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(b"jpeg")


class OpticAxisTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cfg = config(self.root)
        for image in range(1, 14):
            for modality in MAPS:
                (self.root / f"spectral_{image:04d}_{modality}.nii").write_bytes(b"x")
        for patcher in (patch.object(preview, "stitch_preview_modality", side_effect=fake_stitch),
                        patch.object(preview, "slack_notifications_enabled", return_value=False)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def preview_slice(self):
        for mosaic_id, acquisition, offset in ((1, "normal", 0), (2, "tilted", 4)):
            ident = OCTMosaicId(project_name="test", slice_id=1, mosaic_id=mosaic_id)
            preview.run_preview(self.cfg, ident, self.root, acquisition, image_offset=offset)


class TileListTests(OpticAxisTestCase):
    def test_tiles_found_as_the_previews_found_them(self):
        self.preview_slice()
        rows, per_column = fit.slice_tile_list(self.cfg, 1)
        self.assertEqual(per_column, {"normal": 2, "tilted": 3})
        by_key = {(view, chunk, name): Path(path).name for view, chunk, name, path in rows}
        self.assertEqual(len(rows), (4 + 9) * 6)
        self.assertEqual(by_key[("normal", 1, "aip")], "spectral_0001_aip.nii")
        self.assertEqual(by_key[("normal", 4, "dn")], "spectral_0004_biref.nii")
        # Continuous numbering: tilted tile 1 is image 5.
        self.assertEqual(by_key[("tilted", 1, "ori")], "spectral_0005_ori.nii")
        self.assertEqual(by_key[("tilted", 9, "surf")], "spectral_0013_surf.nii")

    def test_surf_is_optional(self):
        self.preview_slice()
        self.cfg.acquisition.filename_modality_map = {m: m for m in MAPS if m != "surf"}
        rows, _ = fit.slice_tile_list(self.cfg, 1)
        self.assertNotIn("surf", {name for _, _, name, _ in rows})

    def test_waits_for_every_mosaic_preview(self):
        ident = OCTMosaicId(project_name="test", slice_id=1, mosaic_id=1)
        preview.run_preview(self.cfg, ident, self.root, "normal")
        with self.assertRaisesRegex(RuntimeError, "finished acquisition preview"):
            fit.slice_tile_list(self.cfg, 1)

    def test_missing_tile(self):
        self.preview_slice()
        (self.root / "spectral_0007_biref.nii").unlink()
        with self.assertRaisesRegex(FileNotFoundError, "Mosaic 2: 1 en-face tiles missing.*biref_image_0007"):
            fit.slice_tile_list(self.cfg, 1)

    def test_settings_errors(self):
        self.preview_slice()
        self.cfg.acquisition.filename_modality_map = {m: m for m in MAPS if m != "biref"}
        with self.assertRaisesRegex(ValueError, "biref"):
            fit.slice_tile_list(self.cfg, 1)
        self.cfg.acquisition.filename_modality_map = {m: m for m in MAPS}
        self.cfg.acquisition.mechanical_tilt_deg = 0.0
        with self.assertRaisesRegex(ValueError, "mechanical_tilt_deg"):
            fit.slice_tile_list(self.cfg, 1)
        self.cfg.acquisition.mechanical_tilt_deg = 23.0
        self.cfg.mosaics_per_slice = 3
        with self.assertRaisesRegex(ValueError, "mosaics_per_slice = 2"):
            fit.slice_tile_list(self.cfg, 1)


class JobAndJuliaTests(OpticAxisTestCase):
    def test_write_job(self):
        rows = [("normal", 1, "aip", "/a/1.nii"), ("tilted", 2, "dn", "/a/2.nii")]
        job = fit.write_job(self.cfg, 3, rows, {"normal": 19, "tilted": 27})
        self.assertEqual(job, self.root / "out" / "slice-03" / "optic_axis_3d" / "job")
        self.assertEqual((job / "tiles.tsv").read_text().splitlines(),
                         ["view\tchunk\tmap\tpath", "normal\t1\taip\t/a/1.nii", "tilted\t2\tdn\t/a/2.nii"])
        settings = dict(line.split("\t") for line in (job / "settings.tsv").read_text().splitlines()[1:])
        self.assertEqual(settings, {"slice": "0003", "tilt_deg_air": "23.0", "tissue_index": "1.46",
                                    "tilt_direction_deg": "-90.0", "orientation_units": "degrees",
                                    "tiles_per_column_normal": "19", "tiles_per_column_tilted": "27"})

    def test_command_and_environment(self):
        command = fit.julia_command(self.cfg, Path("/s/run_3daxis.jl"), Path("/job"), Path("/out"))
        self.assertEqual(command, ["/usr/pubsw/packages/julia/1.12.6/bin/julia", "--project=/psoctrec",
                                   "-t", "4", "/s/run_3daxis.jl", "/job", "/out"])
        env = fit.julia_env(self.cfg)
        self.assertEqual((env["JULIA_DEPOT_PATH"], env["GKSwstype"]), ("/depot", "100"))

    def test_script_is_packaged(self):
        from importlib import resources
        script = resources.files("opticstream.data_processing.optic_axis_3d") / fit.SCRIPT_NAME
        self.assertTrue(script.is_file())

    def run_julia(self, code, outputs=fit.EXPECTED_OUTPUTS):
        out = Path(self.temp.name) / f"fit-{code}-{len(outputs)}"
        for name in outputs:
            (out / name).parent.mkdir(parents=True, exist_ok=True)
            (out / name).write_bytes(b"x")
        process = Mock(stdout=iter(["step 2 normal\n"]))
        process.wait.return_value = code
        with patch.object(fit.subprocess, "Popen", return_value=process) as popen, \
                patch.object(fit, "get_run_logger", return_value=Mock()):
            result = fit.run_julia.fn(self.cfg, 1, self.root / "job", out)
        return popen, result

    def test_run_julia(self):
        popen, result = self.run_julia(0)
        self.assertEqual(popen.call_args.args[0][1], "--project=/psoctrec")
        self.assertEqual(set(result), set(fit.EXPECTED_OUTPUTS))
        with self.assertRaisesRegex(RuntimeError, "exit code 1"):
            self.run_julia(1)
        with self.assertRaisesRegex(RuntimeError, "dec_decG.png"):
            self.run_julia(0, outputs=fit.EXPECTED_OUTPUTS[:3])


class FlowTests(OpticAxisTestCase):
    def test_disabled_project_does_nothing(self):
        self.cfg.optic_axis_3d.enabled = False
        ident = OCTSliceId(project_name="test", slice_id=1)
        with patch.object(fit, "fit_slice_optic_axis_3d") as run, \
                patch.object(fit, "get_run_logger", return_value=Mock()):
            self.assertIsNone(fit.fit_optic_axis_3d_slice.fn(config=self.cfg, slice_ident=ident))
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
