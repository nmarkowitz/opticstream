"""filenames.csv cross-check, reused-number guard, `ops oct progress` and `ops oct run`."""
import os
import sys
import time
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
from opticstream.utils.acquisition_csv import (
    AcquisitionCsvChecker,
    find_mismatches,
    read_acquisition_rows,
)
from opticstream.utils.acquisition_sequence import AcquisitionSequence

HEADER = "rawname,descname,number,slice,acq,tile,datetime,json\n"
MAP = {"normal0deg": 1, "tilted15deg": 2}


def config(normal=2, tilted=1, rows=2, save_volume=False):
    # N1 = 2 x 2 = 4 normal tiles, N2 = 1 x 2 = 2 tilted tiles per slice.
    return SimpleNamespace(
        mosaics_per_slice=2,
        acquisition=PSOCTAcquisitionParams(
            grid_size_x_normal=normal, grid_size_x_tilted=tilted, grid_size_y=rows,
            tile_overlap=0, acquisition_mosaic_map=MAP),
        processing=SimpleNamespace(save_volume_outputs=save_volume),
    )


def csv_rows(rows):
    """CSV text for (number, slice, acq, tile) tuples."""
    lines = [HEADER]
    for number, slice_id, acq, tile in rows:
        raw = f"spectral_{number:04d}.nii"
        lines.append(f"{raw},desc_{number},{number},{slice_id},{acq},{tile},"
                     "2026-10-14T15:00:00Z,scan.json\n")
    return "".join(lines)


def matching_rows(slices=2):
    out, number = [], 1
    for slice_id in range(1, slices + 1):
        for acq, count in (("normal0deg", 4), ("tilted15deg", 2)):
            for tile in range(1, count + 1):
                out.append((number, slice_id, acq, tile))
                number += 1
    return out


class AcquisitionCsvTests(unittest.TestCase):
    def test_matching_csv_has_no_mismatches(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "filenames.csv"
            path.write_text(csv_rows(matching_rows()), encoding="utf-8")
            rows = read_acquisition_rows(path)
            self.assertEqual(len(rows), 12)
            self.assertEqual(find_mismatches(rows, AcquisitionSequence(config()), MAP), [])

    def test_tilted_count_off_by_one_is_reported(self):
        # Acquisition thinks N2 = 3, so tile 7 (slice 2 normal 1 here) is tilted tile 3 there.
        rows = matching_rows(1)[:6] + [(7, 1, "tilted15deg", 3)]
        with TemporaryDirectory() as folder:
            path = Path(folder) / "filenames.csv"
            path.write_text(csv_rows(rows), encoding="utf-8")
            messages = find_mismatches(read_acquisition_rows(path),
                                       AcquisitionSequence(config()), MAP)
        self.assertEqual(len(messages), 1)
        self.assertIn("spectral_0007.nii", messages[0])
        self.assertIn("slice 2 mosaic 1 tile 1", messages[0])

    def test_processed_row_with_same_number_is_checked_once(self):
        text = csv_rows([(1, 1, "tilted15deg", 1)])
        text += "spectral_0001_processed.nii,d,1,1,tilted15deg,1,x,y\n"
        with TemporaryDirectory() as folder:
            path = Path(folder) / "filenames.csv"
            path.write_text(text, encoding="utf-8")
            messages = find_mismatches(read_acquisition_rows(path),
                                       AcquisitionSequence(config()), MAP)
        self.assertEqual(len(messages), 1)

    def test_unknown_label_and_legacy_rows(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "filenames.csv"
            path.write_text(csv_rows([(1, 1, "normal5deg", 1)]), encoding="utf-8")
            messages = find_mismatches(read_acquisition_rows(path),
                                       AcquisitionSequence(config()), MAP)
            self.assertIn("normal5deg", messages[0])
            path.write_text("filename,datetime,json\nspectral_0001.nii,x,y\n", encoding="utf-8")
            self.assertEqual(read_acquisition_rows(path), [])

    def test_checker_warns_once_and_tolerates_missing_csv(self):
        with TemporaryDirectory() as folder:
            checker = AcquisitionCsvChecker(Path(folder), AcquisitionSequence(config()), MAP)
            self.assertEqual(checker.check(), [])
            (Path(folder) / "filenames.csv").write_text(
                csv_rows([(1, 1, "tilted15deg", 1)]), encoding="utf-8")
            self.assertEqual(len(checker.check()), 1)
            os.utime(Path(folder) / "filenames.csv", (time.time() + 5, time.time() + 5))
            self.assertEqual(checker.check(), [])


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
