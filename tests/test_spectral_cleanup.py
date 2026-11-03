import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from opticstream.config.psoct_scan_config import PSOCTAcquisitionParams
from opticstream.flows.psoct import acquisition_preview_flow as preview
from opticstream.flows.psoct import spectral_cleanup_flow as cleanup
from opticstream.state.oct_project_state import (
    OCTBatchStateView,
    OCTMosaicId,
    OCTMosaicStateView,
    OCTSliceStateView,
)
from opticstream.state.project_state_core import ProcessingState

COMPLETED = ProcessingState.COMPLETED


def config(root, pattern="{modality}_{image}.nii", delete=True):
    # Slice = normal mosaic of 2x2 tiles (images 1-4), then tilted 3x2 (images 5-10).
    return SimpleNamespace(project_name="test", project_base_path=Path(root) / "out",
        mosaics_per_slice=2, delete_spectral_after_previews=delete, archive_path=None,
        matlab_processing_enabled=False, stitch_3d_volumes=False,
        processing=SimpleNamespace(save_complex_outputs=False, save_volume_outputs=True),
        acquisition=PSOCTAcquisitionParams(grid_size_y=2, grid_size_x_normal=2,
            grid_size_x_tilted=3, tile_overlap_x_normal=0, tile_overlap_y_normal=0,
            tile_overlap_x_tilted=0, tile_overlap_y_tilted=0, filename_pattern=pattern,
            filename_modality_map={m: m for m in ("spectral", "aip", "mip", "ori", "ret")}))


def fake_stitch(cfg, files, modality, output, batch_id, per_strip=None, overlap=None):
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(b"jpeg")


def batch(**fields):
    return OCTBatchStateView(slice_id=1, mosaic_id=1, batch_id=1, **fields)


def mosaic(mosaic_id, batches, **fields):
    return OCTMosaicStateView(slice_id=1, mosaic_id=mosaic_id, batches=batches, **fields)


class CleanupTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cfg = config(self.root)
        for image in range(1, 13):
            for modality in ("spectral", *preview.REQUIRED_MODALITIES):
                (self.root / f"{modality}_{image:04d}.nii").write_bytes(b"x")
        self.slice_view = None
        self.activity = []
        for patcher in (patch.object(preview, "stitch_preview_modality", side_effect=fake_stitch),
                        patch.object(preview, "slack_notifications_enabled", return_value=False),
                        patch.object(cleanup, "get_run_logger", return_value=Mock()),
                        patch.object(cleanup, "get_psoct_scan_config", side_effect=lambda _: self.cfg),
                        patch.object(cleanup.OCT_STATE_SERVICE, "peek_slice_by_parts",
                                     side_effect=lambda *a, **k: self.slice_view),
                        patch.object(cleanup, "slice_activity",
                                     side_effect=lambda *a, **k: list(self.activity))):
            patcher.start()
            self.addCleanup(patcher.stop)
        # Run the delete flow's function in-process instead of as a Prefect subflow.
        patcher = patch.object(cleanup, "delete_slice_spectral",
                               side_effect=cleanup.delete_slice_spectral.fn)
        self.delete_flow = patcher.start()
        self.addCleanup(patcher.stop)

    def spectral(self):
        return sorted(int(p.stem.split("_")[1]) for p in self.root.glob("spectral_*.nii"))

    def preview_mosaic(self, mosaic_id, offset):
        ident = OCTMosaicId(project_name="test", slice_id=1, mosaic_id=mosaic_id)
        preview.preview_enface_acquisition.fn(self.cfg, ident, self.root,
                                              "normal" if mosaic_id == 1 else "tilted",
                                              image_offset=offset)

    def preview_slice(self):
        self.preview_mosaic(1, 0)
        self.preview_mosaic(2, 4)

    def sweep(self):
        return cleanup.sweep_spectral_cleanup.fn("test")


class SpectralCleanupTests(CleanupTestCase):
    def test_deletes_only_after_last_mosaic_of_slice(self):
        self.preview_mosaic(1, 0)
        self.assertEqual(self.sweep(), {})
        self.assertEqual(self.spectral(), list(range(1, 13)))
        self.preview_mosaic(2, 4)
        # Previews never delete; the sweep does.
        self.assertEqual(self.spectral(), list(range(1, 13)))
        self.assertEqual(self.sweep(), {1: 10})
        # Both mosaics' spectral tiles are gone; the next slice's and all enface maps stay.
        self.assertEqual(self.spectral(), [11, 12])
        self.assertEqual(len(list(self.root.glob("aip_*.nii"))), 12)
        # The marker keeps later sweeps away from the slice.
        self.assertEqual(cleanup.candidate_slices(self.cfg), [])
        self.assertEqual(cleanup.delete_slice_spectral(config=self.cfg, slice_id=1), [])

    def test_switch_off_keeps_spectral(self):
        self.cfg.delete_spectral_after_previews = False
        self.preview_slice()
        self.assertEqual(self.sweep(), {})
        self.delete_flow.assert_not_called()
        self.assertEqual(self.spectral(), list(range(1, 13)))

    def test_batch_previews_do_not_count(self):
        ident = OCTMosaicId(project_name="test", slice_id=1, mosaic_id=1)
        for batch_id in (1, 2):
            preview.preview_enface_batch.fn(self.cfg, ident, self.root, "normal", batch_id)
        self.preview_mosaic(2, 4)
        self.assertIsNone(cleanup.finished_mosaics(self.cfg, 1))
        self.sweep()
        self.assertEqual(self.spectral(), list(range(1, 13)))

    def test_changed_tiles_reset_finished_mosaic(self):
        self.preview_mosaic(1, 0)
        # Changed input files invalidate the checkpoint; the mosaic is unfinished again.
        ident = OCTMosaicId(project_name="test", slice_id=1, mosaic_id=1)
        progress = preview.progress_path(self.cfg, ident)
        preview.save_progress(progress, preview.read_progress(progress, "other"))
        self.preview_mosaic(2, 4)
        self.sweep()
        self.assertEqual(self.spectral(), list(range(1, 13)))

    def test_active_flow_run_for_slice_keeps_spectral(self):
        self.preview_slice()
        self.activity = ["flow run upload-mosaic-enface (RUNNING)"]
        self.assertEqual(self.sweep(), {})
        self.assertEqual(self.spectral(), list(range(1, 13)))
        self.activity = []
        self.assertEqual(self.sweep(), {1: 10})

    def test_delete_flow_rechecks_everything(self):
        self.preview_slice()
        self.activity = ["flow run stitch-volume (SCHEDULED)"]
        self.assertEqual(cleanup.delete_slice_spectral(config=self.cfg, slice_id=1), [])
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


class ArchiveGateTests(CleanupTestCase):
    """With archive_path set, deletion also waits for every tile's archive and upload."""

    def setUp(self):
        super().setUp()
        self.cfg.archive_path = self.root / "archive"
        self.cfg.archive_tile_name_format = "slice{slice_id}_{acq}_{tile_id}.nii"
        self.set_batches(archived=True, uploaded=True)

    def set_batches(self, **fields):
        self.slice_view = OCTSliceStateView(slice_id=1, mosaics={
            m: mosaic(m, {b: batch(**fields) for b in range(1, n + 1)})
            for m, n in ((1, 2), (2, 3))})

    def archive(self, mosaic_id, tiles):
        for tile in tiles:
            path = cleanup.archived_tile(self.cfg, 1, mosaic_id, tile)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"gz")
            path.with_suffix(".sha256").write_text("hash")

    def archive_all(self):
        self.archive(1, range(1, 5))
        self.archive(2, range(1, 7))

    def test_waits_for_last_archive(self):
        self.preview_slice()
        self.archive(1, range(1, 5))
        self.archive(2, range(1, 5))
        # Tilted tiles 5-6 have no archive.
        self.sweep()
        self.assertEqual(self.spectral(), list(range(1, 13)))
        self.archive(2, (5, 6))
        self.sweep()
        self.assertEqual(self.spectral(), [11, 12])

    def test_waits_for_dandi_upload(self):
        self.preview_slice()
        self.archive_all()
        self.set_batches(archived=True, uploaded=False)
        self.sweep()
        self.assertEqual(self.spectral(), list(range(1, 13)))
        self.set_batches(archived=True, uploaded=True)
        self.sweep()
        self.assertEqual(self.spectral(), [11, 12])

    def test_archive_without_hash_or_rearchiving_keeps_spectral(self):
        self.archive_all()
        self.preview_slice()
        # A tile without its hash and a batch being re-archived both keep the files.
        cleanup.archived_tile(self.cfg, 1, 2, 6).with_suffix(".sha256").unlink()
        self.slice_view.mosaics[1].batches[2] = batch(archived=False, uploaded=False)
        _, reasons = cleanup.cleanup_blockers(self.cfg, 1)
        self.assertEqual(len(reasons), 2)
        self.sweep()
        self.assertEqual(self.spectral(), list(range(1, 13)))


class MilestoneRuleTests(unittest.TestCase):
    def cfg(self, **kwargs):
        cfg = config(".")
        for key, value in kwargs.items():
            setattr(cfg, key, value)
        return cfg

    def test_every_state_milestone_has_a_rule(self):
        for level in cleanup.STATE_VIEWS:
            self.assertEqual(set(cleanup.milestone_fields(level)),
                             set(cleanup.MILESTONE_RULES[level]), level)

    def test_milestone_without_rule_blocks(self):
        rules = {level: dict(rules) for level, rules in cleanup.MILESTONE_RULES.items()}
        del rules["mosaic"]["volume_uploaded"]
        with patch.object(cleanup, "MILESTONE_RULES", rules):
            reasons = cleanup.pending_milestones(self.cfg(), 1, None)
        self.assertEqual(reasons, ["no cleanup rule for mosaic.volume_uploaded; "
                                   "add it to MILESTONE_RULES"])

    def test_nothing_enabled_needs_no_state(self):
        self.assertEqual(cleanup.pending_milestones(self.cfg(), 1, None), [])

    def done_slice(self, batch_fields=None, mosaic_fields=None, **slice_fields):
        batch_fields = {"enface_processed": True, "processing_state": COMPLETED,
                        **(batch_fields or {})}
        mosaic_fields = {"enface_stitched": True, "enface_uploaded": True,
                         "processing_state": COMPLETED, **(mosaic_fields or {})}
        slice_fields = {"registered": True, "processing_state": COMPLETED, **slice_fields}
        return OCTSliceStateView(slice_id=1, mosaics={
            m: mosaic(m, {b: batch(**batch_fields) for b in (1, 2)}, **mosaic_fields)
            for m in (1, 2)}, **slice_fields)

    def test_matlab_processing_stitching_registration_and_uploads(self):
        cfg = self.cfg(matlab_processing_enabled=True)
        self.assertEqual(cleanup.pending_milestones(cfg, 1, self.done_slice()), [])
        self.assertEqual(cleanup.pending_milestones(cfg, 1, None),
                         ["slice 1 has no state", "mosaic 1 has no state",
                          "mosaic 1 has no batch state", "mosaic 2 has no state",
                          "mosaic 2 has no batch state"])
        unregistered = self.done_slice(registered=False, processing_state=ProcessingState.PENDING)
        self.assertEqual(cleanup.pending_milestones(cfg, 1, unregistered),
                         ["slice 1 not registered", "slice 1 is pending"])
        not_uploaded = self.done_slice(mosaic_fields=dict(enface_uploaded=False))
        self.assertIn("mosaic 2 not enface_uploaded",
                      cleanup.pending_milestones(cfg, 1, not_uploaded))
        failed = self.done_slice(batch_fields=dict(processing_state=ProcessingState.FAILED))
        self.assertIn("mosaic 1 batch 2 is failed", cleanup.pending_milestones(cfg, 1, failed))

    def test_volumes_and_complex_uploads_when_enabled(self):
        cfg = self.cfg(matlab_processing_enabled=True, stitch_3d_volumes=True,
                       archive_path=Path("archive"),
                       processing=SimpleNamespace(save_complex_outputs=True,
                                                  save_volume_outputs=True))
        reasons = cleanup.pending_milestones(cfg, 1, self.done_slice(
            batch_fields=dict(archived=True, uploaded=True)))
        self.assertIn("mosaic 1 not volume_stitched, volume_uploaded", reasons)
        self.assertIn("mosaic 1 batch 1 not complex_uploaded", reasons)

    def test_running_state_blocks_even_without_rules(self):
        view = OCTSliceStateView(slice_id=1, mosaics={1: mosaic(1, {
            1: batch(processing_state=ProcessingState.RUNNING)})})
        self.assertEqual(cleanup.pending_milestones(self.cfg(), 1, view),
                         ["mosaic 1 batch 1 is running"])


class SliceReferenceTests(unittest.TestCase):
    def test_idents_payloads_and_config_parameters(self):
        refers = cleanup.refers_to_slice
        ident = {"project_name": "p", "slice_id": 3, "mosaic_id": 5, "batch_id": 2}
        self.assertTrue(refers({"batch_id": ident}, "p", 3))
        self.assertTrue(refers({"payload": {"batch_ident": ident, "file_list": []}}, "p", 3))
        self.assertTrue(refers({"config": {"project_name": "p"}, "slice_id": 3}, "p", 3))
        self.assertFalse(refers({"payload": {"batch_ident": ident}}, "p", 4))
        self.assertFalse(refers({"payload": {"batch_ident": ident}}, "q", 3))
        self.assertFalse(refers({"config": {"project_name": "q"}, "slice_id": 3}, "p", 3))
        self.assertFalse(refers({"project_name": "p"}, "p", 3))
        self.assertFalse(refers(None, "p", 3))


if __name__ == "__main__":
    unittest.main()
