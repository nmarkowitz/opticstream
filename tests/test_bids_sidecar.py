"""BIDS sidecar JSON for archived raw and complex OCT tiles."""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import nibabel as nib
import numpy as np
from niizarr import ZarrConfig

from opticstream.config.psoct_scan_config import (
    JSONParams,
    PSOCTAcquisitionParams,
    PSOCTScanConfigModel,
)
from opticstream.flows.psoct import tile_batch_archive_flow as archive_flow
from opticstream.flows.psoct.utils import mosaic_context_from_ids
from opticstream.state.oct_project_state import OCTBatchId
from opticstream.utils import bids_sidecar


def scan_config(root="/tmp"):
    return PSOCTScanConfigModel(
        project_name="sub-T",
        project_base_path=Path(root) / "base",
        archive_path=Path(root) / "archive",
        acquisition=PSOCTAcquisitionParams(
            grid_size_x_normal=3, grid_size_x_tilted=2, grid_size_y=2, grid_size_y_tilted=3,
            tile_size_x_normal=350, tile_size_x_tilted=200, tile_size_y=350),
        zarr_config=ZarrConfig(),
    )


def write_nifti(path, shape, dtype):
    nib.save(nib.Nifti1Image(np.zeros(shape, dtype=dtype), np.eye(4)), str(path))


def context(mosaic_id):
    return mosaic_context_from_ids(slice_id=1, mosaic_id=mosaic_id, mosaics_per_slice=2)


def variables(**values):
    """Patch Prefect Variables read by the sidecar switches."""
    return patch.object(bids_sidecar.Variable, "get",
                        side_effect=lambda name, default=None: values.get(name, default))


class TileSidecarTests(unittest.TestCase):
    def test_user_fields_and_geometry(self):
        cfg = scan_config()
        cfg.json_params = JSONParams(BodyPartDetails="hippocampus", SampleEmbedding="gelatin",
                                     TissueDeformationScaling=95.5)
        sidecar = bids_sidecar.tile_sidecar(cfg, context(1), 1)
        self.assertEqual(sidecar["BodyPartDetails"], "hippocampus")
        self.assertEqual(sidecar["SampleEmbedding"], "gelatin")
        self.assertEqual(sidecar["TissueDeformationScaling"], 95.5)
        self.assertEqual(sidecar["Manufacturer"], "Custom")
        self.assertEqual(sidecar["SampleFixation"], JSONParams().SampleFixation)
        # Fixed fields.
        self.assertEqual(sidecar["BodyPart"], "BRAIN")
        self.assertEqual(sidecar["SampleEnvironment"], "ex vivo")
        self.assertEqual(sidecar["InstitutionName"], "Martinos Biomedical Imaging Center")
        # scan_resolution_3d is 0.01 mm; slice_thickness_um is 500.
        self.assertEqual(sidecar["PixelSize"], [0.01, 0.01])
        self.assertEqual(sidecar["PixelSizeUnits"], "mm")
        self.assertEqual(sidecar["SliceThickness"], 0.5)
        self.assertEqual(sidecar["ChunkTransformationMatrixAxis"], ["X", "Y"])

    def test_refractive_index_must_be_positive(self):
        with self.assertRaises(ValueError):
            JSONParams(SampleEmbeddingRefractiveIndex=0)

    def test_protocol_user_text_then_steps(self):
        cfg = scan_config()
        cfg.json_params = JSONParams(ImageAcquisitionProtocol="custom system;")
        normal = bids_sidecar.tile_sidecar(cfg, context(1), 1)["ImageAcquisitionProtocol"]
        tilted = bids_sidecar.tile_sidecar(cfg, context(2), 1)["ImageAcquisitionProtocol"]
        self.assertEqual(
            normal,
            "custom system; acquisition was performed in a snake-by-columns pattern ordered "
            "up-right; acquisition was performed with a 2.8mm step size in X direction and "
            "2.8mm step size in Y direction")
        # Tilted tiles are 200 px wide with 42% X overlap: 200 x 0.58 x 0.01 mm.
        self.assertIn("1.16mm step size in X direction and 2.8mm step size in Y", tilted)

    def test_mechanical_tilt_line_only_for_second_mosaic(self):
        cfg = scan_config()
        cfg.acquisition.mechanical_tilt_deg = 12.5
        line = "; acquired at mechanical tilt of 12.5 degrees"
        # Mosaics 1/2 are slice 1's first/second; mosaic 4 is slice 2's second.
        for mosaic_id, expected in ((1, False), (2, True), (3, False), (4, True)):
            ctx = mosaic_context_from_ids(slice_id=(mosaic_id + 1) // 2, mosaic_id=mosaic_id,
                                          mosaics_per_slice=2)
            protocol = bids_sidecar.tile_sidecar(cfg, ctx, 1)["ImageAcquisitionProtocol"]
            self.assertEqual(protocol.endswith(line), expected, mosaic_id)

    def test_array_order_for_raw_and_complex_tiles(self):
        cfg = scan_config()
        raw = bids_sidecar.tile_sidecar(cfg, context(1), 1)["OtherAcquisitionParameters"]
        cplx = bids_sidecar.tile_sidecar(cfg, context(1), 1, complex_tile=True)
        self.assertIn("[spectral sample (1152, k-space), A-line (2 x 350", raw)
        self.assertIn("B-scan (350; slow axis, Y)", raw)
        self.assertIn("4 x 350 A-lines", cplx["OtherAcquisitionParameters"])

    def test_matrix_follows_snake_up_right_order(self):
        cfg, ctx = scan_config(), context(1)
        matrix = {n: bids_sidecar.tile_sidecar(cfg, ctx, n)["ChunkTransformationMatrix"]
                  for n in range(1, 7)}
        # 2 rows per column; one step is 350 px x 0.8 x 0.01 mm = 2.8 mm.
        # Column 0 runs up (bottom row first), column 1 runs down, column 2 up again.
        self.assertEqual(matrix[1], [[1, 0, 0.0], [0, 1, 2.8], [0, 0, 1]])
        self.assertEqual(matrix[2], [[1, 0, 0.0], [0, 1, 0.0], [0, 0, 1]])
        self.assertEqual(matrix[3], [[1, 0, 2.8], [0, 1, 0.0], [0, 0, 1]])
        self.assertEqual(matrix[4], [[1, 0, 2.8], [0, 1, 2.8], [0, 0, 1]])
        self.assertEqual(matrix[5][0][2], 5.6)

    def test_tilted_mosaic_uses_tilted_geometry(self):
        cfg = scan_config()
        # Tilted: 3 rows per column, 200 px wide tiles, 42% X overlap -> x step 1.16 mm, y step 2.8 mm.
        matrix = bids_sidecar.tile_sidecar(cfg, context(2), 4)["ChunkTransformationMatrix"]
        self.assertEqual(matrix, [[1, 0, 1.16], [0, 1, 0.0], [0, 0, 1]])
        first = bids_sidecar.tile_sidecar(cfg, context(2), 1)["ChunkTransformationMatrix"]
        self.assertEqual(first[1][2], 5.6)

    def test_acquisition_parameters_filled_per_mosaic(self):
        cfg = scan_config()
        cfg.acquisition.mechanical_tilt_deg = 12.5
        normal = bids_sidecar.tile_sidecar(cfg, context(1), 1)["AcquisitionParameters"]
        tilted = bids_sidecar.tile_sidecar(cfg, context(2), 1)["AcquisitionParameters"]
        self.assertEqual(normal["CentralWavelength"], "1310 nm")
        self.assertEqual(normal["XStepSize"], "2.8 mm")
        self.assertEqual((normal["XPixelNumber"], normal["YPixelNumber"]), (350, 350))
        self.assertEqual((normal["GridNumRows"], normal["GridNumCols"]), (2, 3))
        self.assertEqual(normal["MechanicalTilt"], "0 degrees")
        self.assertEqual(tilted["XStepSize"], "1.16 mm")
        self.assertEqual(tilted["XPixelNumber"], 200)
        self.assertEqual((tilted["GridNumRows"], tilted["GridNumCols"]), (3, 2))
        self.assertEqual(tilted["MechanicalTilt"], "12.5 degrees")
        self.assertEqual(normal["ZPixelNumber"], 1152)
        self.assertEqual(normal["SampleEmbeddingRefractiveIndex"],
                         JSONParams().SampleEmbeddingRefractiveIndex)

    def test_tile_location_in_acquisition_parameters(self):
        cfg = scan_config()
        ctx = mosaic_context_from_ids(slice_id=4, mosaic_id=8, mosaics_per_slice=2,
                                      acquisition_mosaic_map={"normal0deg": 1, "tilted15deg": 2})
        sidecar = bids_sidecar.tile_sidecar(cfg, ctx, 5)
        params = sidecar["AcquisitionParameters"]
        matrix = sidecar["ChunkTransformationMatrix"]
        xstep, ystep = bids_sidecar.tile_step_mm(cfg, ctx)
        self.assertEqual(params["ChunkNumber"], 5)
        self.assertEqual(params["Acquisition"], "tilted15deg")
        self.assertEqual(params["SliceNumber"], 4)
        # Column/row are 1-based and match the matrix translation.
        self.assertAlmostEqual(matrix[0][2], (params["ColNumber"] - 1) * xstep)
        self.assertAlmostEqual(matrix[1][2], (params["RowNumber"] - 1) * ystep)
        self.assertEqual((params["ColNumber"], params["RowNumber"]), (2, 2))

    def test_sidecar_path(self):
        self.assertEqual(bids_sidecar.sidecar_path("/a/x_tile-0003_OCT.nii.gz"),
                         Path("/a/x_tile-0003_OCT.json"))
        self.assertEqual(bids_sidecar.sidecar_path("/a/x_OCT.nii"), Path("/a/x_OCT.json"))


class SwitchTests(unittest.TestCase):
    def test_defaults_write_off_upload_on(self):
        with variables():
            self.assertFalse(bids_sidecar.bids_sidecars_enabled())
            self.assertTrue(bids_sidecar.bids_sidecars_upload_enabled())

    def test_non_boolean_is_rejected(self):
        with variables(**{"bids-sidecars-enabled": "true"}):
            with self.assertRaises(ValueError):
                bids_sidecar.bids_sidecars_enabled()


class ArchiveIntegrationTests(unittest.TestCase):
    def archive_complex(self, root, upload):
        complex_dir = root / "complex"
        complex_dir.mkdir()
        refs = [SimpleNamespace(tile_number=n) for n in (1, 2)]
        for n in (1, 2):
            # Complex tiles are [4 x A-lines, B-lines, depth].
            write_nifti(complex_dir / f"mosaic_001_image_{n:04d}_complex.nii", (8, 2, 5),
                        np.float32)
        batch = OCTBatchId(project_name="sub-T", slice_id=1, mosaic_id=1, batch_id=1)
        sidecars = bids_sidecar.batch_sidecars(scan_config(), context(1), [1, 2])

        def submit(local, out):
            return SimpleNamespace(result=lambda: archive_flow.archive_file.fn(local, out))

        with patch.object(archive_flow, "get_run_logger", return_value=Mock()), \
             patch.object(archive_flow, "OCT_STATE_SERVICE"), \
             patch("opticstream.tasks.archive_file.get_run_logger", return_value=Mock()), \
             patch.object(archive_flow.archive_file, "submit", side_effect=submit), \
             patch.object(archive_flow, "check_archive_result", return_value=[]), \
             variables(**{"bids-sidecars-dandi-upload-enabled": upload}):
            return archive_flow.archive_complex_tiles.fn(
                batch, refs, acquisition_label="normal0deg", archive_path=root / "archive",
                complex_tile_name_format="t-{tile_id:04d}_desc-complex_OCT.nii.gz",
                complex_dir=complex_dir, sidecars=sidecars)

    def test_complex_sidecars_written_and_uploaded(self):
        with TemporaryDirectory() as root:
            archived = self.archive_complex(Path(root), upload=True)
            names = [Path(p).name for p in archived]
            self.assertEqual(names, ["t-0001_desc-complex_OCT.nii.gz",
                                     "t-0002_desc-complex_OCT.nii.gz",
                                     "t-0001_desc-complex_OCT.json",
                                     "t-0002_desc-complex_OCT.json"])
            content = json.loads(Path(archived[2]).read_text(encoding="utf-8"))
            self.assertEqual(content["ChunkTransformationMatrix"][1][2], 2.8)

    def test_sidecars_written_but_not_uploaded_when_upload_off(self):
        with TemporaryDirectory() as root:
            archived = self.archive_complex(Path(root), upload=False)
            self.assertEqual(len(archived), 2)
            self.assertTrue((Path(root) / "archive" / "t-0001_desc-complex_OCT.json").is_file())

    def test_raw_archive_flow_passes_sidecars_only_when_enabled(self):
        batch = OCTBatchId(project_name="sub-T", slice_id=1, mosaic_id=1, batch_id=1)
        refs = {1: SimpleNamespace(tile_number=1), 2: SimpleNamespace(tile_number=2)}
        for enabled in (False, True):
            with patch.object(archive_flow, "get_run_logger", return_value=Mock()), \
                 patch.object(archive_flow, "build_tile_file_reference_list", return_value=refs), \
                 patch.object(archive_flow, "archive_tile_batch") as archive, \
                 variables(**{"bids-sidecars-enabled": enabled}):
                archive_flow.archive_tile_batch_flow.fn(
                    batch_id=batch, config=scan_config(), file_list=[Path("a.nii")])
            sidecars = archive.call_args.kwargs["sidecars"]
            if enabled:
                self.assertEqual(sorted(sidecars), [1, 2])
            else:
                self.assertIsNone(sidecars)

    def test_raw_batch_upload_list_includes_sidecars(self):
        with TemporaryDirectory() as root:
            image = Path(root) / "t-0001_OCT.nii.gz"
            # Spectral tiles: 100 samples -> 100 // 2 - 24 = 26 depth pixels.
            write_nifti(image, (100, 4, 2), np.int16)
            batch = OCTBatchId(project_name="sub-T", slice_id=1, mosaic_id=1, batch_id=1)
            sidecars = bids_sidecar.batch_sidecars(scan_config(), context(1), [1])
            with patch.object(archive_flow, "get_run_logger", return_value=Mock()), \
                 variables():
                upload = archive_flow._write_batch_sidecars(sidecars, {1: image}, batch)
                none = archive_flow._write_batch_sidecars(None, {1: image}, batch)
            self.assertEqual(upload, [str(Path(root) / "t-0001_OCT.json")])
            self.assertEqual(none, [])


if __name__ == "__main__":
    unittest.main()
