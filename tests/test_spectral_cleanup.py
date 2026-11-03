import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from opticstream.config.psoct_scan_config import PSOCTAcquisitionParams
from opticstream.flows.psoct import acquisition_preview_flow as preview
from opticstream.flows.psoct import spectral_cleanup_flow as cleanup
from opticstream.flows.psoct import tile_batch_archive_flow as archive_flow
from opticstream.state.oct_project_state import OCTBatchId, OCTMosaicId


def config(root, pattern="{modality}_{image}.nii", delete=True):
    # Slice = normal mosaic of 2x2 tiles (images 1-4), then tilted 3x2 (images 5-10).
    return SimpleNamespace(project_name="test", project_base_path=Path(root) / "out",
        mosaics_per_slice=2, delete_spectral_after_previews=delete, archive_path=None,
        acquisition=PSOCTAcquisitionParams(grid_size_y=2, grid_size_x_normal=2,
            grid_size_x_tilted=3, tile_overlap_x_normal=0, tile_overlap_y_normal=0,
            tile_overlap_x_tilted=0, tile_overlap_y_tilted=0, filename_pattern=pattern,
            filename_modality_map={m: m for m in ("spectral", "aip", "mip", "ori", "ret")}))


def fake_stitch(cfg, files, modality, output, batch_id, per_strip=None, overlap=None):
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(b"jpeg")


class SpectralCleanupTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cfg = config(self.root)
        for image in range(1, 13):
            for modality in ("spectral", *preview.REQUIRED_MODALITIES):
                (self.root / f"{modality}_{image:04d}.nii").write_bytes(b"x")
        for patcher in (patch.object(preview, "stitch_preview_modality", side_effect=fake_stitch),
                        patch.object(preview, "slack_notifications_enabled", return_value=False),
                        patch.object(preview, "get_run_logger", return_value=Mock()),
                        patch.object(cleanup, "get_run_logger", return_value=Mock())):
            patcher.start()
            self.addCleanup(patcher.stop)
        # Run the cleanup flow's function in-process instead of as a Prefect subflow.
        real = cleanup.delete_slice_spectral.fn
        patcher = patch.object(cleanup, "delete_slice_spectral", side_effect=real)
        self.cleanup_flow = patcher.start()
        self.addCleanup(patcher.stop)

    def spectral(self):
        return sorted(int(p.stem.split("_")[1]) for p in self.root.glob("spectral_*.nii"))

    def preview_mosaic(self, mosaic_id, offset):
        ident = OCTMosaicId(project_name="test", slice_id=1, mosaic_id=mosaic_id)
        preview.preview_enface_acquisition.fn(self.cfg, ident, self.root,
                                              "normal" if mosaic_id == 1 else "tilted",
                                              image_offset=offset)

    def test_deletes_only_after_last_mosaic_of_slice(self):
        self.preview_mosaic(1, 0)
        self.assertEqual(self.spectral(), list(range(1, 13)))
        self.preview_mosaic(2, 4)
        # Both mosaics' spectral tiles are gone; the next slice's and all enface maps stay.
        self.assertEqual(self.spectral(), [11, 12])
        self.assertEqual(len(list(self.root.glob("aip_*.nii"))), 12)
        # Running again finds nothing left to delete.
        self.assertEqual(cleanup.delete_slice_spectral(config=self.cfg, slice_id=1), [])

    def test_switch_off_keeps_spectral(self):
        self.cfg.delete_spectral_after_previews = False
        self.preview_mosaic(1, 0)
        self.preview_mosaic(2, 4)
        self.cleanup_flow.assert_not_called()
        self.assertEqual(self.spectral(), list(range(1, 13)))

    def test_batch_previews_do_not_count(self):
        ident = OCTMosaicId(project_name="test", slice_id=1, mosaic_id=1)
        for batch in (1, 2):
            preview.preview_enface_batch.fn(self.cfg, ident, self.root, "normal", batch)
        self.preview_mosaic(2, 4)
        self.assertIsNone(cleanup.finished_mosaics(self.cfg, 1))
        self.assertEqual(self.spectral(), list(range(1, 13)))

    def test_changed_tiles_reset_finished_mosaic(self):
        self.preview_mosaic(1, 0)
        # Changed input files invalidate the checkpoint; the mosaic is unfinished again.
        ident = OCTMosaicId(project_name="test", slice_id=1, mosaic_id=1)
        progress = preview.progress_path(self.cfg, ident)
        preview.save_progress(progress, preview.read_progress(progress, "other"))
        self.preview_mosaic(2, 4)
        self.assertEqual(self.spectral(), list(range(1, 13)))

    def test_acquisition_and_slice_filters(self):
        self.cfg = config(self.root, "s{slice}_{acq}_{modality}_{image}.nii")
        for name in ("s1_normal_spectral_1.nii", "s1_tilted_spectral_1.nii",
                     "s2_normal_spectral_1.nii", "s1_normal_aip_1.nii", "s1_normal_spectral_5.nii"):
            (self.root / name).write_bytes(b"x")
        source = dict(input_dir=str(self.root), acquisition="normal", image_offset=0, tiles=4)
        self.assertEqual([p.name for p in cleanup.spectral_files(self.cfg, source, 1)],
                         ["s1_normal_spectral_1.nii"])

    def test_pattern_without_modality_uses_default_label(self):
        self.cfg.acquisition.filename_pattern = "spectral_{image}.nii"
        source = dict(input_dir=str(self.root), acquisition="normal", image_offset=4, tiles=6)
        self.assertEqual([p.name for p in cleanup.spectral_files(self.cfg, source, 1)],
                         [f"spectral_{i:04d}.nii" for i in range(5, 11)])


class ArchiveGateTests(unittest.TestCase):
    """With archive_path set, deletion also waits for every tile of the slice to be archived."""

    def setUp(self):
        SpectralCleanupTests.setUp(self)
        self.cfg.archive_path = self.root / "archive"
        self.cfg.archive_tile_name_format = "slice{slice_id}_{acq}_{tile_id}.nii"
        self.busy = set()
        state = patch.object(cleanup.OCT_STATE_SERVICE, "peek_mosaic_by_parts",
                             side_effect=self.peek_mosaic)
        state.start()
        self.addCleanup(state.stop)

    spectral = SpectralCleanupTests.spectral
    preview_mosaic = SpectralCleanupTests.preview_mosaic

    def peek_mosaic(self, project_name, slice_id, mosaic_id):
        return SimpleNamespace(batches={b: SimpleNamespace(archived=(mosaic_id, b) not in self.busy)
                                        for b in (1, 2, 3)})

    def archive(self, mosaic_id, batch_id):
        """Run the archive flow for one 2-tile batch; it writes the archives and hashes."""
        def archived(**kwargs):
            for tile in (2 * batch_id - 1, 2 * batch_id):
                path = cleanup.archived_tile(self.cfg, 1, mosaic_id, tile)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"gz")
                path.with_suffix(".sha256").write_text("hash")
        ident = OCTBatchId(project_name="test", slice_id=1, mosaic_id=mosaic_id,
                           batch_id=batch_id)
        with patch.object(archive_flow, "archive_tile_batch", side_effect=archived),              patch.object(archive_flow, "build_tile_file_reference_list", return_value={}),              patch.object(archive_flow, "bids_sidecars_enabled", return_value=False):
            archive_flow.archive_tile_batch_flow.fn(ident, self.cfg, [])

    def archive_all(self):
        for mosaic_id, batches in ((1, (1, 2)), (2, (1, 2, 3))):
            for batch in batches:
                self.archive(mosaic_id, batch)

    def test_waits_for_last_archive(self):
        for batch in (1, 2):
            self.archive(1, batch)
        self.preview_mosaic(1, 0)
        self.preview_mosaic(2, 4)
        self.archive(2, 1)
        self.archive(2, 2)
        # Previews are done but tilted tiles 5-6 (batch 3) have no archive.
        self.assertEqual(self.spectral(), list(range(1, 13)))
        # The last archive deletes the slice's spectral files.
        self.archive(2, 3)
        self.assertEqual(self.spectral(), [11, 12])

    def test_archived_first_then_previews(self):
        self.archive_all()
        self.assertEqual(self.spectral(), list(range(1, 13)))
        self.preview_mosaic(1, 0)
        self.preview_mosaic(2, 4)
        self.assertEqual(self.spectral(), [11, 12])

    def test_archive_without_hash_or_rearchiving_keeps_spectral(self):
        self.archive_all()
        self.preview_mosaic(1, 0)
        # A tile without its hash and a batch being re-archived both keep the files.
        cleanup.archived_tile(self.cfg, 1, 2, 6).with_suffix(".sha256").unlink()
        self.busy.add((1, 2))
        sources = {1: dict(tiles=4), 2: dict(tiles=6)}
        self.assertEqual(len(cleanup.unarchived(self.cfg, 1, sources)), 2)
        self.preview_mosaic(2, 4)
        self.assertEqual(self.spectral(), list(range(1, 13)))

    def test_switch_off_archive_does_not_delete(self):
        self.cfg.delete_spectral_after_previews = False
        self.preview_mosaic(1, 0)
        self.preview_mosaic(2, 4)
        self.archive_all()
        self.cleanup_flow.assert_not_called()
        self.assertEqual(self.spectral(), list(range(1, 13)))


if __name__ == "__main__":
    unittest.main()
