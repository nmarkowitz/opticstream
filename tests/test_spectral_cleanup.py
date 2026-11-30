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
        acquisition=PSOCTAcquisitionParams(grid_size_y=2, grid_size_x_normal=2,
            grid_size_x_tilted=3, tile_overlap_x_normal=0, tile_overlap_y_normal=0,
            tile_overlap_x_tilted=0, tile_overlap_y_tilted=0, filename_pattern=pattern,
            filename_modality_map={m: m for m in ("spectral", "aip", "mip", "ori", "ret")}))


def fake_stitch(cfg, files, modality, output, per_strip=None, overlap=None):
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(b"jpeg")


def batch(**fields):
    return OCTBatchStateView(slice_id=1, mosaic_id=1, batch_id=1, **fields)


def mosaic(mosaic_id, batches, **fields):
    return OCTMosaicStateView(slice_id=1, mosaic_id=mosaic_id, batches=batches, **fields)


def done_slice(batch_fields=None, mosaic_fields=None, batches=((1, 2), (2, 3)), **slice_fields):
    """Slice 1 with every batch recorded (completed) and both mosaics en-face stitched."""
    batch_fields = {"processing_state": COMPLETED, **(batch_fields or {})}
    mosaic_fields = {"enface_stitched": True, "processing_state": COMPLETED,
                     **(mosaic_fields or {})}
    return OCTSliceStateView(slice_id=1, mosaics={
        m: mosaic(m, {b: batch(**batch_fields) for b in range(1, n + 1)}, **mosaic_fields)
        for m, n in batches}, **slice_fields)


class CleanupTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cfg = config(self.root)
        for image in range(1, 13):
            for modality in ("spectral", *preview.REQUIRED_MODALITIES):
                (self.root / f"{modality}_{image:04d}.nii").write_bytes(b"x")
        self.slice_view = done_slice()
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
        preview.run_preview(self.cfg, ident, self.root, "normal" if mosaic_id == 1 else "tilted",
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

    def test_changed_tiles_reset_finished_mosaic(self):
        self.preview_mosaic(1, 0)
        # Changed input files invalidate the checkpoint; the mosaic is unfinished again.
        ident = OCTMosaicId(project_name="test", slice_id=1, mosaic_id=1)
        progress = preview.progress_path(self.cfg, ident)
        preview.save_progress(progress, preview.read_progress(progress, "other"))
        self.preview_mosaic(2, 4)
        self.sweep()
        self.assertEqual(self.spectral(), list(range(1, 13)))

    def test_unstitched_mosaic_keeps_spectral(self):
        self.preview_slice()
        self.slice_view = done_slice(mosaic_fields=dict(enface_stitched=False))
        self.assertEqual(self.sweep(), {})
        self.assertEqual(self.spectral(), list(range(1, 13)))

    def test_active_flow_run_for_slice_keeps_spectral(self):
        self.preview_slice()
        self.activity = ["flow run preview-enface-mosaic (RUNNING)"]
        self.assertEqual(self.sweep(), {})
        self.assertEqual(self.spectral(), list(range(1, 13)))
        self.activity = []
        self.assertEqual(self.sweep(), {1: 10})

    def test_delete_flow_rechecks_everything(self):
        self.preview_slice()
        self.activity = ["flow run upload-to-dandi-batch (SCHEDULED)"]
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
        self.set_batches(archived=True, dandi_uploaded=True)

    def set_batches(self, **fields):
        self.slice_view = done_slice(batch_fields=fields)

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
        self.set_batches(archived=True, dandi_uploaded=False)
        self.sweep()
        self.assertEqual(self.spectral(), list(range(1, 13)))
        self.set_batches(archived=True, dandi_uploaded=True)
        self.sweep()
        self.assertEqual(self.spectral(), [11, 12])



    def test_archive_without_hash_or_rearchiving_keeps_spectral(self):
        self.archive_all()
        self.preview_slice()
        # A tile without its hash and a batch being re-archived both keep the files.
        cleanup.archived_tile(self.cfg, 1, 2, 6).with_suffix(".sha256").unlink()
        self.slice_view.mosaics[1].batches[2] = batch(
            archived=False, dandi_uploaded=False, processing_state=COMPLETED)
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

    def pending(self, cfg, view):
        return cleanup.pending_milestones(cfg, 1, view)

    def test_every_state_milestone_has_a_rule(self):
        for level in cleanup.STATE_VIEWS:
            self.assertEqual(set(cleanup.milestone_fields(level)),
                             set(cleanup.MILESTONE_RULES[level]), level)

    def test_milestone_without_rule_blocks(self):
        rules = {level: dict(rules) for level, rules in cleanup.MILESTONE_RULES.items()}
        del rules["mosaic"]["enface_stitched"]
        with patch.object(cleanup, "MILESTONE_RULES", rules):
            reasons = self.pending(self.cfg(), done_slice())
        self.assertEqual(reasons, ["no cleanup rule for mosaic.enface_stitched; "
                                   "add it to MILESTONE_RULES"])

    def test_missing_state_blocks(self):
        self.assertEqual(self.pending(self.cfg(), None),
                         ["mosaic 1 has no state", "mosaic 1 has no batch state",
                          "mosaic 2 has no state", "mosaic 2 has no batch state"])

    def test_enface_stitch_and_completion(self):
        cfg = self.cfg()
        self.assertEqual(self.pending(cfg, done_slice()), [])
        unstitched = done_slice(mosaic_fields=dict(enface_stitched=False))
        self.assertIn("mosaic 2 not enface_stitched", self.pending(cfg, unstitched))
        pending = done_slice(mosaic_fields=dict(processing_state=ProcessingState.PENDING))
        self.assertIn("mosaic 1 is pending", self.pending(cfg, pending))
        failed = done_slice(batch_fields=dict(processing_state=ProcessingState.FAILED))
        self.assertIn("mosaic 1 batch 2 is failed", self.pending(cfg, failed))

    def test_archive_and_dandi_upload_when_enabled(self):
        cfg = self.cfg(archive_path=Path("archive"))
        reasons = self.pending(cfg, done_slice(batch_fields=dict(archived=True)))
        self.assertIn("mosaic 1 batch 1 not dandi_uploaded", reasons)
        self.assertEqual(self.pending(cfg, done_slice(
            batch_fields=dict(archived=True, dandi_uploaded=True))), [])
        self.assertIn("mosaic 1 batch 1 not archived, dandi_uploaded",
                      self.pending(cfg, done_slice()))

    def test_running_state_blocks(self):
        view = done_slice(batch_fields=dict(processing_state=ProcessingState.RUNNING))
        self.assertIn("mosaic 1 batch 1 is running", self.pending(self.cfg(), view))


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
