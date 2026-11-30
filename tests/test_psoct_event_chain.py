"""PS-OCT event chain after the watcher: en-face stitch, SLICE_READY, DANDI upload milestone.

    MOSAIC_READY -> preview-enface-mosaic -> enface_stitched + MOSAIC_ENFACE_STITCHED
    (completion hook) -> SLICE_READY once every mosaic of the slice is stitched
    BATCH_ARCHIVED -> upload-to-dandi -> dandi_uploaded + BATCH_DANDI_UPLOADED
"""
import importlib
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import nibabel as nib
import numpy as np

from opticstream.config.psoct_scan_config import PSOCTAcquisitionParams
from opticstream.events.psoct_events import (
    BATCH_DANDI_UPLOADED,
    MOSAIC_ENFACE_STITCHED,
    MOSAIC_READY,
    SLICE_READY,
)
from opticstream.flows.psoct import acquisition_preview_flow as preview
from opticstream.flows.psoct import tile_batch_upload_flow as upload_flow
from opticstream.state.oct_project_state import (
    OCTBatchId,
    OCTMosaicId,
    OCTProjectState,
    OCTSliceStateView,
    OCTMosaicStateView,
)
from opticstream.state.project_state_core import ProcessingState

# opticstream.hooks re-exports the hook function under the module's name.
slice_hook = importlib.import_module("opticstream.hooks.check_slice_ready_hook")


class FakeStateService:
    """In-memory OCT_STATE_SERVICE: open_* yield mutable state, peek_* return views."""

    def __init__(self):
        self.project = OCTProjectState()

    @contextmanager
    def open_mosaic(self, mosaic_ident):
        yield self.project.get_or_create_mosaic(mosaic_ident.slice_id, mosaic_ident.mosaic_id)

    @contextmanager
    def open_batch(self, batch_ident):
        yield self.project.get_or_create_batch(
            batch_ident.slice_id, batch_ident.mosaic_id, batch_ident.batch_id)

    def peek_mosaic(self, mosaic_ident):
        mosaic = self.project.get_mosaic(mosaic_ident.slice_id, mosaic_ident.mosaic_id)
        return None if mosaic is None else mosaic.to_view()

    def peek_batch(self, batch_ident):
        batch = self.project.get_batch(
            batch_ident.slice_id, batch_ident.mosaic_id, batch_ident.batch_id)
        return None if batch is None else batch.to_view()


def use_fake_state(test):
    """Patch the state service and run loggers used by flows, milestones and guards."""
    service = FakeStateService()
    targets = [
        ("opticstream.flows.psoct.acquisition_preview_flow.OCT_STATE_SERVICE", service),
        ("opticstream.state.milestone_wrappers_psoct.OCT_STATE_SERVICE", service),
        ("opticstream.state.state_guards.OCT_STATE_SERVICE", service),
        ("opticstream.flows.psoct.acquisition_preview_flow.get_run_logger", Mock()),
        ("opticstream.state.milestone_runtime.get_run_logger", Mock()),
        ("opticstream.state.milestone_wrappers_psoct.get_run_logger", Mock()),
        ("opticstream.state.state_guards.get_run_logger", Mock()),
    ]
    for target, value in targets:
        patcher = patch(target, value if not isinstance(value, Mock) else Mock(return_value=Mock()))
        patcher.start()
        test.addCleanup(patcher.stop)
    return service


def config(root):
    return SimpleNamespace(project_base_path=Path(root) / "out", mosaics_per_slice=2,
        acquisition=PSOCTAcquisitionParams(grid_size_y=2, grid_size_x_normal=2,
            grid_size_x_tilted=2, tile_overlap_x_normal=0, tile_overlap_y_normal=0,
            tile_overlap_x_tilted=0, tile_overlap_y_tilted=0,
            filename_pattern="{modality}_{image}.nii",
            filename_modality_map={m: m for m in ("spectral", "aip", "mip", "ori", "ret")}))


def fake_stitch(cfg, files, modality, output, per_strip=None, overlap=None):
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(b"jpeg")


class MosaicEnfaceStitchTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cfg = config(self.root)
        self.ident = OCTMosaicId(project_name="p", slice_id=1, mosaic_id=1)
        for modality in preview.REQUIRED_MODALITIES:
            for image in range(1, 5):
                nib.save(nib.Nifti1Image(np.zeros((4, 3, 1), np.float32), np.eye(4)),
                         self.root / f"{modality}_{image:04d}.nii")
        self.state = use_fake_state(self)
        self.emitted = []
        self.slack_enabled = False
        for target, kwargs in (
            ("stitch_preview_modality", dict(side_effect=fake_stitch)),
            ("slack_notifications_enabled", dict(side_effect=lambda: self.slack_enabled)),
            ("emit_mosaic_psoct_event", dict(side_effect=lambda event, ident, extra_payload:
                                              self.emitted.append((event, ident, extra_payload)))),
        ):
            patcher = patch.object(preview, target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_flow(self, **kwargs):
        return preview.preview_enface_mosaic.fn(self.cfg, self.ident, self.root, "normal0deg",
                                                **kwargs)

    def mosaic(self):
        return self.state.peek_mosaic(self.ident)

    def test_stitch_sets_milestone_and_emits(self):
        outputs = self.run_flow()
        self.assertEqual(sorted(outputs), sorted(preview.REQUIRED_MODALITIES))
        self.assertTrue(self.mosaic().enface_stitched)
        self.assertEqual(self.mosaic().processing_state, ProcessingState.COMPLETED)
        self.assertEqual(self.emitted, [(MOSAIC_ENFACE_STITCHED, self.ident,
                                         {"enface_outputs": outputs})])
        # Completed mosaics are skipped (no second event) unless forced.
        self.assertIsNone(self.run_flow())
        self.assertEqual(len(self.emitted), 1)
        self.run_flow(force_rerun=True)
        self.assertEqual(len(self.emitted), 2)

    def test_posts_to_slack_before_emitting(self):
        self.slack_enabled = True
        with patch.object(preview, "upload_multiple_files_to_slack",
                          side_effect=lambda **kw: {p: True for p in kw["filepaths"]}) as upload:
            self.run_flow()
        upload.assert_called_once()
        self.assertEqual(len(upload.call_args.kwargs["filepaths"]), len(preview.REQUIRED_MODALITIES))
        self.assertEqual([e for e, _, _ in self.emitted], [MOSAIC_ENFACE_STITCHED])

    def test_failed_slack_upload_emits_nothing(self):
        self.slack_enabled = True
        with patch.object(preview, "upload_multiple_files_to_slack",
                          side_effect=lambda **kw: {p: False for p in kw["filepaths"]}):
            with self.assertRaises(RuntimeError):
                self.run_flow()
        self.assertEqual(self.emitted, [])
        self.assertFalse(self.mosaic().enface_stitched)
        self.assertEqual(self.mosaic().processing_state, ProcessingState.FAILED)

    def test_missing_tile_emits_nothing(self):
        (self.root / "ret_0004.nii").unlink()
        with self.assertRaises(FileNotFoundError):
            self.run_flow()
        self.assertEqual(self.emitted, [])

    def test_event_flow_reads_mosaic_ready_payload(self):
        payload = {"mosaic_ident": self.ident.model_dump(), "input_dir": str(self.root),
                   "acquisition": "tilted15deg", "image_offset": 4, "force_rerun": True}
        with patch.object(preview, "load_scan_config_for_payload", return_value=self.cfg), \
             patch.object(preview, "preview_enface_mosaic") as flow:
            preview.preview_enface_mosaic_event_flow.fn(payload)
        flow.assert_called_once_with(config=self.cfg, mosaic_ident=self.ident,
                                     input_dir=self.root, acquisition="tilted15deg",
                                     image_offset=4, force_rerun=True)

    def test_deployments_trigger_on_mosaic_ready(self):
        manual, event = preview.to_deployment(project_name="p")
        self.assertEqual(manual.triggers, [])
        self.assertEqual(event.triggers[0].expect, {MOSAIC_READY})
        self.assertEqual(event.triggers[0].match.root, {"linc.opticstream.project": "p"})


class SliceReadyHookTests(unittest.TestCase):
    def run_hook(self, stitched, mosaics_per_slice=2):
        mosaics = {m: OCTMosaicStateView(slice_id=1, mosaic_id=m, enface_stitched=done)
                   for m, done in stitched.items()}
        view = OCTSliceStateView(slice_id=1, mosaics=mosaics)
        flow_run = SimpleNamespace(name="preview-enface-project_name='p' slice_id=1 mosaic_id=2")
        with patch.object(slice_hook, "get_psoct_scan_config",
                          return_value=SimpleNamespace(mosaics_per_slice=mosaics_per_slice)), \
             patch.object(slice_hook.OCT_STATE_SERVICE, "peek_slice", return_value=view), \
             patch.object(slice_hook, "flow_run_logger", return_value=Mock()), \
             patch.object(slice_hook, "emit_slice_psoct_event") as emit:
            slice_hook.check_slice_ready_hook(None, flow_run, None)
        return emit

    def test_emits_once_every_mosaic_is_stitched(self):
        emit = self.run_hook({1: True, 2: True})
        emit.assert_called_once()
        self.assertEqual(emit.call_args.args[0], SLICE_READY)
        self.assertEqual(emit.call_args.args[1].slice_id, 1)

    def test_waits_for_the_other_mosaics(self):
        self.run_hook({1: True}).assert_not_called()
        self.run_hook({1: True, 2: False}).assert_not_called()
        self.run_hook({1: True, 2: True}, mosaics_per_slice=3).assert_not_called()


class DandiUploadMilestoneTests(unittest.TestCase):
    def setUp(self):
        self.state = use_fake_state(self)
        self.batch = OCTBatchId(project_name="p", slice_id=1, mosaic_id=1, batch_id=2)

    def run_upload(self, uploads_enabled=True):
        with patch("opticstream.utils.upload_settings.uploads_enabled",
                   return_value=uploads_enabled), \
             patch.object(upload_flow, "get_run_logger", return_value=Mock()), \
             patch.object(upload_flow, "upload_to_dandi_batch") as upload, \
             patch("opticstream.state.milestone_wrappers_psoct.emit_batch_psoct_event") as emit:
            upload_flow.upload_to_dandi_tile_batch.fn(self.batch, [Path("a.nii.gz")])
        return upload, emit

    def test_upload_sets_dandi_uploaded_and_emits(self):
        upload, emit = self.run_upload()
        upload.assert_called_once()
        emit.assert_called_once_with(BATCH_DANDI_UPLOADED, self.batch)
        self.assertTrue(self.state.peek_batch(self.batch).dandi_uploaded)

    def test_uploads_switched_off_set_nothing(self):
        upload, emit = self.run_upload(uploads_enabled=False)
        upload.assert_not_called()
        emit.assert_not_called()
        self.assertIsNone(self.state.peek_batch(self.batch))

    def test_upload_deployment_triggers_on_batch_archived(self):
        from opticstream.events.psoct_events import BATCH_ARCHIVED
        manual, event = upload_flow.to_deployment(project_name="p")
        self.assertEqual(event.triggers[0].expect, {BATCH_ARCHIVED})


if __name__ == "__main__":
    unittest.main()
