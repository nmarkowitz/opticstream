"""filenames.csv is never read, reused-number guard, `ops oct progress` and `ops oct run`."""
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from opticstream.cli.oct.run import serve_command
from opticstream.cli.oct.state import format_progress
from opticstream.cli.oct.watch import OCTBatchCandidate, OCTWatcherService
from opticstream.config.psoct_scan_config import PSOCTAcquisitionParams
from opticstream.state.oct_project_state import (
    OCTBatchStateView,
    OCTMosaicStateView,
    OCTProjectStateView,
    OCTSliceStateView,
    ProcessingState,
)
from opticstream.utils.acquisition_sequence import AcquisitionSequence

MAP = {"normal0deg": 1, "tilted15deg": 2}


def config(normal=2, tilted=1, rows=2, save_volume=False):
    # N1 = 2 x 2 = 4 normal tiles, N2 = 1 x 2 = 2 tilted tiles per slice.
    return SimpleNamespace(
        mosaics_per_slice=2,
        acquisition=PSOCTAcquisitionParams(
            grid_size_x_normal=normal, grid_size_x_tilted=tilted, grid_size_y=rows,
            tile_overlap_x_normal=0, tile_overlap_y_normal=0,
            tile_overlap_x_tilted=0, tile_overlap_y_tilted=0, acquisition_mosaic_map=MAP),
        processing=SimpleNamespace(save_volume_outputs=save_volume),
    )


class FilenamesCsvTests(unittest.TestCase):
    def test_watcher_never_opens_filenames_csv(self):
        with TemporaryDirectory() as folder:
            (Path(folder) / "filenames.csv").write_text(
                "rawname,descname,number,slice,acq,tile,datetime,json\n", encoding="utf-8")
            for number in (1, 2):
                (Path(folder) / f"spectral_{number:04d}.nii").write_bytes(b"\0" * 1024)
            service = ReusedNumberGuardTests.service(None, folder)
            real_open, real_path_open = open, Path.open
            opened = []

            def record_open(file, *args, **kwargs):
                opened.append(Path(file).name)
                return real_open(file, *args, **kwargs)

            def record_path_open(path, *args, **kwargs):
                opened.append(path.name)
                return real_path_open(path, *args, **kwargs)

            with patch("builtins.open", record_open), \
                    patch.object(Path, "open", record_path_open):
                service.discover_candidates()
        self.assertNotIn("filenames.csv", opened)


class ReusedNumberGuardTests(unittest.TestCase):
    def service(self, folder):
        return OCTWatcherService(
            project_name="test", folder_path=Path(folder), project_base_path=folder,
            mosaic_ranges=[(1, 100)], slice_offset=0, batch_size=2,
            scan_config=config(), direct=True, force_resend=False,
            sequence=AcquisitionSequence(config()))

    def candidate(self, folder):
        files = []
        for number in (1, 2):
            path = Path(folder) / f"spectral_{number:04d}.nii"
            path.write_bytes(b"\0" * (100 * 1024))
            files.append(path)
        return OCTBatchCandidate(source_slice_id=1, logical_slice_id=1, source_mosaic_id=1,
                                 logical_mosaic_id=1, logical_batch=1, files=tuple(files))

    def run_process(self, folder, created_at):
        existing = OCTBatchStateView(slice_id=1, mosaic_id=1, batch_id=1, created_at=created_at)
        service = self.service(folder)
        with patch("opticstream.cli.oct.watch.oct_batch_ident", return_value="batch-1"), \
                patch("opticstream.cli.oct.watch.OCT_STATE_SERVICE") as state, \
                patch("opticstream.tasks.slack_notification.send_slack_message_webhook") as slack, \
                patch.object(service, "_process_direct") as direct, \
                self.assertLogs("opticstream.cli.oct.watch", level="INFO") as logs:
            state.peek_batch.return_value = existing
            result = service.process(self.candidate(folder))
        return result, direct, slack, "\n".join(logs.output)

    def test_files_newer_than_batch_are_reported_not_processed(self):
        with TemporaryDirectory() as folder:
            result, direct, slack, logs = self.run_process(
                folder, datetime.now() - timedelta(hours=1))
        self.assertEqual(result, 0)
        direct.assert_not_called()
        slack.assert_called_once()
        self.assertIn("reused their numbers", logs)

    def test_files_older_than_batch_are_skipped_quietly(self):
        with TemporaryDirectory() as folder:
            result, direct, slack, logs = self.run_process(
                folder, datetime.now() + timedelta(hours=1))
        self.assertEqual(result, 0)
        direct.assert_not_called()
        slack.assert_not_called()
        self.assertIn("[SKIP]", logs)


def finished_batch(mosaic_id, batch_id, archived=True, uploaded=True):
    return OCTBatchStateView(slice_id=1, mosaic_id=mosaic_id, batch_id=batch_id,
                             processing_state=ProcessingState.COMPLETED,
                             processing_finished_at=datetime.now(),
                             archived=archived, uploaded=uploaded)


class ProgressTests(unittest.TestCase):
    def test_table(self):
        # Slice 1: normal stitched, tilted all batches done. Slice 2: normal 1 of 2 batches.
        slice1 = OCTSliceStateView(slice_id=1, mosaics={
            1: OCTMosaicStateView(slice_id=1, mosaic_id=1, enface_stitched=True,
                                  batches={1: finished_batch(1, 1), 2: finished_batch(1, 2)}),
            2: OCTMosaicStateView(slice_id=1, mosaic_id=2,
                                  batches={1: finished_batch(2, 1, uploaded=False)}),
        })
        slice2 = OCTSliceStateView(slice_id=2, mosaics={
            3: OCTMosaicStateView(slice_id=2, mosaic_id=3,
                                  batches={1: finished_batch(3, 1),
                                           2: OCTBatchStateView(slice_id=2, mosaic_id=3,
                                                                batch_id=2, archived=True)}),
        })
        view = OCTProjectStateView(slices={1: slice1, 2: slice2})
        self.assertEqual(format_progress(view, config()).splitlines(), [
            "slice  normal0deg_archive  normal0deg_upload  normal0deg_process"
            "  tilted15deg_archive  tilted15deg_upload  tilted15deg_process",
            "1      done                done               done"
            "                done                 0/1                 stitching",
            "2      done                1/2                1/2 batches"
            "         -                    -                   -",
        ])

    def test_volume_required_when_saved(self):
        mosaic = OCTMosaicStateView(slice_id=1, mosaic_id=1, enface_stitched=True,
                                    batches={1: finished_batch(1, 1), 2: finished_batch(1, 2)})
        view = OCTProjectStateView(slices={1: OCTSliceStateView(slice_id=1, mosaics={1: mosaic})})
        self.assertIn("stitching", format_progress(view, config(save_volume=True)))

    def test_empty_project(self):
        self.assertEqual(format_progress(OCTProjectStateView(), config()),
                         "No slices recorded yet.")


class RunCommandTests(unittest.TestCase):
    def test_serve_command(self):
        command = serve_command("proj", "local", 2, ["a", "b"])
        self.assertEqual(command[0], sys.executable)
        self.assertEqual(command[3:], ["oct", "serve", "all", "proj", "--deployment-name",
                                       "local", "--concurrency-limit", "2",
                                       "--exclude", "a", "--exclude", "b"])


if __name__ == "__main__":
    unittest.main()
