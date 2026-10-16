"""Cross-check of the acquisition software's filenames.csv against continuous numbering.

The acquisition software writes one row per completed tile to ``filenames.csv`` in
its dataset folder (``rawname,descname,number,slice,acq,tile,datetime,json``). The
watcher places tiles by number alone (see AcquisitionSequence); this module only
reports rows whose slice/acquisition/tile disagree with that placement, which
happens when the two programs hold different tile counts or start slices.
"""
from __future__ import annotations

import csv
import logging
from dataclasses import dataclass
from pathlib import Path

from opticstream.utils.acquisition_sequence import AcquisitionSequence

logger = logging.getLogger(__name__)

CSV_NAME = "filenames.csv"


@dataclass(frozen=True)
class AcquisitionRow:
    rawname: str
    descname: str
    number: int
    slice_id: int
    acq: str
    tile: int


def read_acquisition_rows(path: Path) -> list[AcquisitionRow]:
    """Rows of ``filenames.csv`` that carry a number, slice, acquisition and tile.

    Rows from older CSV formats (without those columns) are skipped.
    """
    rows: list[AcquisitionRow] = []
    with path.open(newline="", encoding="utf-8-sig") as stream:
        for record in csv.DictReader(stream):
            try:
                rows.append(
                    AcquisitionRow(
                        rawname=(record.get("rawname") or "").strip(),
                        descname=(record.get("descname") or "").strip(),
                        number=int(record["number"]),
                        slice_id=int(record["slice"]),
                        acq=(record.get("acq") or "").strip(),
                        tile=int(record["tile"]),
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
    return rows


def find_mismatches(
    rows: list[AcquisitionRow],
    sequence: AcquisitionSequence,
    acquisition_mosaic_map: dict[str, int],
) -> list[str]:
    """One message per row whose placement differs from the watcher's."""
    messages: list[str] = []
    checked: set[int] = set()
    for row in rows:
        # A tile saved as spectral and processed has two rows with one number; check it once.
        if row.number < 1 or row.number in checked:
            continue
        checked.add(row.number)
        position = sequence.locate(row.number)
        if position is None:
            continue
        slot = acquisition_mosaic_map.get(row.acq)
        if slot is None:
            messages.append(
                f"{row.rawname}: acquisition label {row.acq!r} is not in "
                f"acquisition_mosaic_map {sorted(acquisition_mosaic_map)}"
            )
            continue
        expected = (position.slice_id, position.mosaic_slot, position.tile)
        if (row.slice_id, slot, row.tile) != expected:
            messages.append(
                f"{row.rawname}: acquisition says slice {row.slice_id} {row.acq} tile "
                f"{row.tile}; the watcher places it at slice {expected[0]} mosaic "
                f"{expected[1]} tile {expected[2]}. Check that Tiles in Tiling 1/2 match "
                "the grid sizes and that both sides start at the same slice."
            )
    return messages


class AcquisitionCsvChecker:
    """Warn once per mismatching row; rereads the CSV only when it changes."""

    def __init__(
        self,
        folder: Path,
        sequence: AcquisitionSequence,
        acquisition_mosaic_map: dict[str, int],
    ) -> None:
        self.path = folder / CSV_NAME
        self.sequence = sequence
        self.acquisition_mosaic_map = dict(acquisition_mosaic_map)
        self._stamp: tuple[float, int] | None = None
        self._warned: set[str] = set()

    def check(self) -> list[str]:
        """New mismatch messages since the last call (also logged as warnings)."""
        try:
            stat = self.path.stat()
        except OSError:
            return []
        stamp = (stat.st_mtime, stat.st_size)
        if stamp == self._stamp:
            return []
        try:
            rows = read_acquisition_rows(self.path)
        except (OSError, csv.Error, UnicodeDecodeError) as exc:
            logger.debug("Could not read %s: %s", self.path, exc)
            return []
        self._stamp = stamp
        new = [m for m in find_mismatches(rows, self.sequence, self.acquisition_mosaic_map)
               if m not in self._warned]
        for message in new:
            self._warned.add(message)
            logger.warning("filenames.csv mismatch: %s", message)
        return new
