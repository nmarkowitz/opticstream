from __future__ import annotations

import logging
import os
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from opticstream.cli.oct import oct_cli
from opticstream.config.psoct_scan_config import (
    PSOCTScanConfigModel,
    TileSavingType,
    get_psoct_scan_config,
)
from opticstream.events import BATCH_READY
from opticstream.events.psoct_event_emitters import emit_batch_psoct_event
from opticstream.flows.psoct.tile_batch_archive_flow import archive_tile_batch_flow
from opticstream.flows.psoct.tile_batch_process_flow import process_tile_batch
from opticstream.flows.psoct.utils import oct_batch_ident
from opticstream.flows.psoct.utils import (
    logical_mosaic_from_source_mosaic,
    mosaic_context_from_ids,
    mosaic_position_in_slice,
    slice_from_mosaic,
)
from opticstream.state.oct_project_state import OCT_STATE_SERVICE, OCTMosaicId
from opticstream.utils.filename_utils import (
    extract_processed_index_from_filename,
    extract_spectral_index_from_filename,
)
from opticstream.utils.acquisition_csv import AcquisitionCsvChecker
from opticstream.utils.acquisition_sequence import AcquisitionSequence, start_sequence
from opticstream.utils.oct_input_naming import compile_pattern, pattern_names_mosaic
from opticstream.utils.polling_watcher import PollingStableWatcher
from opticstream.utils.refresh_disk import RefreshHook, resolve_refresh_hook

logger = logging.getLogger(__name__)

_LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
_LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"


def _configure_logging(verbose: bool) -> None:
    """Force log level on the root logger and ensure a StreamHandler is present.

    basicConfig() is a no-op when any library has already attached a handler,
    so we set the level explicitly here instead of relying on it.
    """
    level = logging.DEBUG if verbose else logging.INFO
    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(_LOG_FORMAT, datefmt=_LOG_DATEFMT))
        root.addHandler(handler)
    root.setLevel(level)
    # Ensure the opticstream namespace is not filtered out by a library-set level.
    logging.getLogger("opticstream").setLevel(level)


_COMPLEX_RE = re.compile(
    r"^mosaic_(?P<mosaic>\d+)_image_(?P<image>\d+)_processed(?:_cropped)?\.nii$",
    re.IGNORECASE,
)
_SPECTRAL_NII_RE = re.compile(
    r"^mosaic_(?P<mosaic>\d+)_image_(?P<image>\d+)_spectral_(?P<k>\d+)\.nii$",
    re.IGNORECASE,
)
_SPECTRAL_RAW_RE = re.compile(
    r"^mosaic_(?P<mosaic>\d+)_image_(?P<image>\d+)_spectral_(?P<k>\d+)\.raw$",
    re.IGNORECASE,
)
_TILE_NII_RE = re.compile(
    r"^mosaic_(?P<mosaic>\d+)_image_(?P<image>\d+)_\w+\.nii$",
    re.IGNORECASE,
)


def _is_readable_dir(path: Path) -> bool:
    if not path.is_dir():
        return False
    if not os.access(path, os.R_OK | os.X_OK):
        return False
    try:
        next(path.iterdir(), None)
    except (OSError, PermissionError):
        return False
    return True


_MIN_FILE_SIZE_BYTES = 100 * 1024  # 100 KB


def _is_readable_file(path: Path) -> bool:
    if not path.is_file():
        return False
    if not os.access(path, os.R_OK):
        return False
    try:
        if path.stat().st_size < _MIN_FILE_SIZE_BYTES:
            return False
    except (OSError, PermissionError):
        return False
    return True


def _all_files_readable(files: tuple[Path, ...]) -> bool:
    return all(_is_readable_file(p) for p in files)


def _newest_mtime(files: tuple[Path, ...]) -> float | None:
    times = []
    for p in files:
        try:
            times.append(p.stat().st_mtime)
        except OSError:
            continue
    return max(times, default=None)


def _batch_fingerprint(
    files: tuple[Path, ...],
    root: Path,
) -> tuple[tuple[str, float, int], ...]:
    items: list[tuple[str, float, int]] = []
    for p in files:
        stat = p.stat()
        items.append((str(p.relative_to(root)), stat.st_mtime, stat.st_size))
    items.sort()
    return tuple(items)


def _parse_mosaic_ranges(mosaic_ranges_str: str) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for range_str in mosaic_ranges_str.split(","):
        parts = range_str.strip().split(":")
        if len(parts) != 2:
            raise ValueError(
                f"Invalid mosaic range format: {range_str!r}. Expected 'min:max'"
            )
        out.append((int(parts[0]), int(parts[1])))
    return out


def resolve_fixed_mosaic(
    scan_config: PSOCTScanConfigModel,
    *,
    slice_id: int | None = None,
    acquisition: str | None = None,
    mosaic: int | None = None,
) -> tuple[int | None, int | None]:
    """
    Resolve watch --slice/--acquisition/--mosaic into (slice_id, mosaic_slot).

    ``mosaic`` is the mosaic's position within its slice (1..mosaics_per_slice,
    e.g. 1 = normal, 2 = tilted); ``acquisition`` is the same position named by
    its ``acquisition.acquisition_mosaic_map`` label. Values given together must agree.
    """
    mosaics_per_slice = scan_config.mosaics_per_slice
    slot = None
    if acquisition is not None:
        mosaic_map = scan_config.acquisition.acquisition_mosaic_map
        if acquisition not in mosaic_map:
            raise ValueError(
                f"Unknown acquisition {acquisition!r}; expected one of {sorted(mosaic_map)} "
                "(acquisition.acquisition_mosaic_map)"
            )
        slot = mosaic_map[acquisition]
    if slice_id is not None and slice_id < 1:
        raise ValueError(f"--slice must be >= 1, got {slice_id}")
    if mosaic is not None:
        if not 1 <= mosaic <= mosaics_per_slice:
            raise ValueError(
                f"--mosaic is the mosaic's position within the slice (1..{mosaics_per_slice}), "
                f"got {mosaic}; use --slice for the slice"
            )
        if slot is not None and slot != mosaic:
            raise ValueError(f"--mosaic {mosaic} does not match --acquisition {acquisition} (mosaic {slot})")
        slot = mosaic
    return slice_id, slot


@dataclass(frozen=True)
class ParsedTileFile:
    path: Path
    source_mosaic_id: int
    image_index: int


@dataclass(frozen=True)
class ParsedProcessedFile:
    path: Path
    source_mosaic_id: int
    tile_number: int


@dataclass(frozen=True)
class OCTBatchCandidate:
    source_slice_id: int
    logical_slice_id: int
    source_mosaic_id: int | None
    logical_mosaic_id: int
    logical_batch: int
    files: tuple[Path, ...]


class OCTWatcherService:
    def __init__(
        self,
        *,
        project_name: str,
        folder_path: Path,
        project_base_path: str,
        mosaic_ranges: list[tuple[int, int]],
        slice_offset: int,
        batch_size: int,
        scan_config: PSOCTScanConfigModel,
        direct: bool,
        force_resend: bool,
        refresh_hook: RefreshHook | None = None,
        min_complex_file_size_bytes: int = 1,
        prefer_spectral_for_complex_with_spectral: bool = True,
        fixed_slice_id: int | None = None,
        fixed_mosaic_slot: int | None = None,
        sequence: AcquisitionSequence | None = None,
    ) -> None:
        self.project_name = project_name
        self.fixed_slice_id = fixed_slice_id
        self.fixed_mosaic_slot = fixed_mosaic_slot
        # Continuous numbering: image numbers alone place tiles (see AcquisitionSequence).
        self.sequence = sequence
        # filenames.csv only cross-checks continuous numbering; it never places tiles.
        self.csv_checker = (
            AcquisitionCsvChecker(
                folder_path, sequence, scan_config.acquisition.acquisition_mosaic_map
            )
            if sequence is not None
            else None
        )
        self._warned_unplaced: set[str] = set()
        self._reported_reuse: set[tuple[Any, float]] = set()
        self._warned_extra_batches: set[tuple[int, int]] = set()
        self.folder_path = folder_path
        self.project_base_path = project_base_path
        self.mosaic_ranges = mosaic_ranges
        self.slice_offset = slice_offset
        self.batch_size = batch_size
        self.scan_config = scan_config
        self.direct = direct
        self.force_resend = force_resend
        self.refresh_hook = refresh_hook
        self.min_complex_file_size_bytes = min_complex_file_size_bytes
        self.prefer_spectral_for_complex_with_spectral = (
            prefer_spectral_for_complex_with_spectral
        )

    def _selected_tile_saving_type(self) -> TileSavingType:
        saving_type = self.scan_config.acquisition.tile_saving_type
        if saving_type is TileSavingType.COMPLEX_WITH_SPECTRAL:
            return (
                TileSavingType.SPECTRAL
                if self.prefer_spectral_for_complex_with_spectral
                else TileSavingType.COMPLEX
            )
        return saving_type

    def _batch_input_modalities(self) -> set[str] | None:
        """filename_modality_map values that form processing batches (None: all).

        With {modality} in filename_pattern one folder may also hold acquisition
        enface maps (aip/mip/ori/ret, used for previews); only the processing
        input type goes into batches, unless processed maps are that input.
        """
        saving_type = self.scan_config.acquisition.tile_saving_type
        if saving_type in (TileSavingType.SPECTRAL, TileSavingType.SPECTRAL_12bit):
            return {"spectral"}
        if saving_type is TileSavingType.COMPLEX:
            return {"complex", "processed"}
        if saving_type is TileSavingType.COMPLEX_WITH_SPECTRAL:
            # Processing reads the complex tiles; archiving reads the spectral ones.
            return {"spectral", "complex", "processed"}
        return None

    def discover_candidates(self) -> list[OCTBatchCandidate]:
        if not _is_readable_dir(self.folder_path):
            logger.warning(
                "OCT watch directory is not readable right now: %s", self.folder_path
            )
            return []

        logger.debug("Scanning folder: %s", self.folder_path)
        if self.csv_checker is not None:
            self.csv_checker.check()

        if self.scan_config.mosaics_per_slice == 3 and not getattr(self.scan_config.acquisition, "filename_pattern", None):
            candidates = self._discover_three_mosaic_candidates()
        else:
            candidates = self._discover_two_mosaic_candidates()

        logger.debug("discover_candidates: found %s candidate(s)", len(candidates))
        return candidates

    def _discover_two_mosaic_candidates(self) -> list[OCTBatchCandidate]:
        parsed_files = self._discover_two_mosaic_files()

        files_by_mosaic_and_image: dict[tuple[int, int], list[Path]] = defaultdict(list)
        for parsed in parsed_files:
            files_by_mosaic_and_image[
                (parsed.source_mosaic_id, parsed.image_index)
            ].append(parsed.path)

        tiles_by_source_mosaic: dict[int, set[int]] = defaultdict(set)
        for source_mosaic_id, image_index in files_by_mosaic_and_image:
            tiles_by_source_mosaic[source_mosaic_id].add(image_index)

        out: list[OCTBatchCandidate] = []

        for min_source_mosaic_id, max_source_mosaic_id in self.mosaic_ranges:
            for source_mosaic_id in range(
                min_source_mosaic_id, max_source_mosaic_id + 1
            ):
                tile_indices = tiles_by_source_mosaic.get(source_mosaic_id)
                if not tile_indices:
                    continue

                batch_size = self._batch_size(source_mosaic_id)
                batches: dict[int, list[int]] = defaultdict(list)
                for image_index in sorted(tile_indices):
                    logical_batch = (image_index - 1) // batch_size + 1
                    batches[logical_batch].append(image_index)

                max_batches = self._batches_in_mosaic(source_mosaic_id)
                for logical_batch, batch_tile_indices in sorted(batches.items()):
                    if logical_batch > max_batches:
                        if (source_mosaic_id, logical_batch) not in self._warned_extra_batches:
                            self._warned_extra_batches.add((source_mosaic_id, logical_batch))
                            logger.warning(
                                "Ignoring source_mosaic=%s batch %s: the grid has only %s batches",
                                source_mosaic_id,
                                logical_batch,
                                max_batches,
                            )
                        continue
                    if len(batch_tile_indices) < batch_size:
                        logger.warning(
                            "Incomplete batch source_mosaic=%s logical_batch=%s (%s tiles, need %s)",
                            source_mosaic_id,
                            logical_batch,
                            len(batch_tile_indices),
                            batch_size,
                        )
                        continue

                    batch_files: list[Path] = []
                    for image_index in batch_tile_indices:
                        batch_files.extend(
                            files_by_mosaic_and_image[(source_mosaic_id, image_index)]
                        )

                    candidate_files = tuple(sorted(batch_files))
                    if not _all_files_readable(candidate_files):
                        logger.debug(
                            "Batch files transiently unreadable; will retry "
                            "source_mosaic=%s logical_batch=%s",
                            source_mosaic_id,
                            logical_batch,
                        )
                        continue

                    source_slice_id = slice_from_mosaic(
                        source_mosaic_id,
                        self.scan_config.mosaics_per_slice,
                    )
                    logical_slice_id, logical_mosaic_id = (
                        logical_mosaic_from_source_mosaic(
                            source_mosaic_id,
                            mosaics_per_slice=self.scan_config.mosaics_per_slice,
                            slice_offset=self.slice_offset,
                        )
                    )

                    out.append(
                        OCTBatchCandidate(
                            source_slice_id=source_slice_id,
                            logical_slice_id=logical_slice_id,
                            source_mosaic_id=source_mosaic_id,
                            logical_mosaic_id=logical_mosaic_id,
                            logical_batch=logical_batch,
                            files=candidate_files,
                        )
                    )

        return out

    def _mosaic_context(self, source_mosaic_id: int):
        return mosaic_context_from_ids(
            slice_id=slice_from_mosaic(source_mosaic_id, self.scan_config.mosaics_per_slice),
            mosaic_id=source_mosaic_id,
            mosaics_per_slice=self.scan_config.mosaics_per_slice,
        )

    def _batches_in_mosaic(self, source_mosaic_id: int) -> int:
        return self._mosaic_context(source_mosaic_id).grid_size_x(self.scan_config)

    def _batch_size(self, source_mosaic_id: int) -> int:
        """Tiles per batch: batch_size, or grid_size_y_tilted for tilted mosaics."""
        tilted = getattr(self.scan_config.acquisition, "grid_size_y_tilted", None)
        if tilted is None or self._mosaic_context(source_mosaic_id).is_normal_config:
            return self.batch_size
        return tilted

    def _matches_fixed_mosaic(self, source_mosaic_id: int) -> bool:
        """Apply --slice/--acquisition/--mosaic as a filter to legacy filenames."""
        mosaics_per_slice = self.scan_config.mosaics_per_slice
        if self.fixed_slice_id is not None and (
            slice_from_mosaic(source_mosaic_id, mosaics_per_slice) != self.fixed_slice_id
        ):
            return False
        if self.fixed_mosaic_slot is not None and (
            mosaic_position_in_slice(source_mosaic_id, mosaics_per_slice) != self.fixed_mosaic_slot
        ):
            return False
        return True

    def _discover_two_mosaic_files(self) -> list[ParsedTileFile]:
        logger.debug("_discover_two_mosaic_files: scanning all tile files")
        out: list[ParsedTileFile] = []
        batch_modalities = self._batch_input_modalities()

        for path in self.folder_path.iterdir():
            if not path.is_file():
                continue
            if not _is_readable_file(path):
                logger.debug("Skipping unreadable file: %s", path.name)
                continue

            parsed: ParsedTileFile | None = None
            if getattr(self.scan_config.acquisition, "filename_pattern", None):
                from opticstream.utils.oct_input_naming import parse_input_name
                custom = parse_input_name(
                    path.name,
                    self.scan_config.acquisition,
                    self.scan_config.mosaics_per_slice,
                    slice_id=self.fixed_slice_id,
                    mosaic_slot=self.fixed_mosaic_slot,
                    sequence=self.sequence,
                )
                if custom is None:
                    continue
                if batch_modalities is not None and custom.modality not in batch_modalities:
                    continue
                if custom.source_mosaic_id is None:
                    if path.name not in self._warned_unplaced:
                        self._warned_unplaced.add(path.name)
                        logger.warning(
                            "Cannot place %s: filename has no slice/acquisition; "
                            "pass --slice with --acquisition, or --mosaic",
                            path.name,
                        )
                    continue
                out.append(ParsedTileFile(path=path, source_mosaic_id=custom.source_mosaic_id, image_index=custom.image_index))
                continue
            for parser in (
                self._parse_complex_file,
                self._parse_spectral_nii_file,
                self._parse_spectral_raw_file,
                self._parse_tile_nii_file,
            ):
                parsed = parser(path)
                if parsed is not None:
                    break

            if parsed is not None:
                if self._matches_fixed_mosaic(parsed.source_mosaic_id):
                    out.append(parsed)
            else:
                logger.debug("File did not match any tile pattern: %s", path.name)

        logger.debug("_discover_two_mosaic_files: matched %s tile file(s)", len(out))
        return out

    def _discover_three_mosaic_candidates(self) -> list[OCTBatchCandidate]:
        parsed_by_mosaic: dict[int, list[ParsedProcessedFile]] = defaultdict(list)
        for path in self._iter_three_mosaic_files():
            parsed = self._parse_three_mosaic_file(path)
            if parsed is None:
                continue
            parsed_by_mosaic[parsed.source_mosaic_id].append(parsed)

        out: list[OCTBatchCandidate] = []
        for source_mosaic_id, parsed_files in sorted(parsed_by_mosaic.items()):
            files_by_tile: dict[int, list[Path]] = defaultdict(list)
            for pf in parsed_files:
                files_by_tile[pf.tile_number].append(pf.path)

            batch_size = self._batch_size(source_mosaic_id)
            batches: dict[int, list[int]] = defaultdict(list)
            for tile_number in sorted(files_by_tile.keys()):
                logical_batch = (tile_number - 1) // batch_size + 1
                batches[logical_batch].append(tile_number)

            for logical_batch, batch_tile_numbers in sorted(batches.items()):
                if len(batch_tile_numbers) < batch_size:
                    logger.warning(
                        "Incomplete batch source_mosaic=%s logical_batch=%s (%s tiles, need %s)",
                        source_mosaic_id,
                        logical_batch,
                        len(batch_tile_numbers),
                        batch_size,
                    )
                    continue

                batch_files: list[Path] = []
                for tile_number in batch_tile_numbers:
                    batch_files.extend(files_by_tile[tile_number])

                candidate_files = tuple(sorted(batch_files))
                if not _all_files_readable(candidate_files):
                    logger.debug(
                        "Batch files transiently unreadable; will retry "
                        "source_mosaic=%s logical_batch=%s",
                        source_mosaic_id,
                        logical_batch,
                    )
                    continue

                source_slice_id = slice_from_mosaic(
                    source_mosaic_id,
                    self.scan_config.mosaics_per_slice,
                )
                logical_slice_id, logical_mosaic_id = logical_mosaic_from_source_mosaic(
                    source_mosaic_id,
                    mosaics_per_slice=self.scan_config.mosaics_per_slice,
                    slice_offset=self.slice_offset,
                )
                out.append(
                    OCTBatchCandidate(
                        source_slice_id=source_slice_id,
                        logical_slice_id=logical_slice_id,
                        source_mosaic_id=source_mosaic_id,
                        logical_mosaic_id=logical_mosaic_id,
                        logical_batch=logical_batch,
                        files=candidate_files,
                    )
                )

        return out

    def _iter_three_mosaic_files(self) -> list[Path]:
        search_dirs = [self.folder_path, self.folder_path / "spectral"]
        out: list[Path] = []
        for directory in search_dirs:
            if not _is_readable_dir(directory):
                continue
            for path in directory.iterdir():
                if not path.is_file():
                    continue
                if not _is_readable_file(path):
                    continue
                out.append(path)
        return out

    def _parse_three_mosaic_file(self, path: Path) -> ParsedProcessedFile | None:
        if path.suffix.lower() != ".nii":
            return None

        i = None
        try:
            i = extract_spectral_index_from_filename(path.name)
        except ValueError:
            pass
        if i is None:
            try:
                i = extract_processed_index_from_filename(path.name)
            except ValueError:
                pass
        if i is None:
            return None

        j = self.scan_config.acquisition.grid_size_x_normal
        if j < 1:
            raise ValueError(f"grid_size_x_normal must be >= 1, got {j}")

        slice_number = (i - 1) // j + 1
        tile_number = (i - 1) % j + 1
        mosaics_per_slice = self.scan_config.mosaics_per_slice
        source_mosaic_id = (slice_number - 1) * mosaics_per_slice + 1
        return ParsedProcessedFile(path=path, source_mosaic_id=source_mosaic_id, tile_number=tile_number)

    def _parse_complex_file(self, path: Path) -> ParsedTileFile | None:
        match = _COMPLEX_RE.match(path.name)
        if match is None:
            return None

        try:
            if path.stat().st_size < self.min_complex_file_size_bytes:
                return None
        except (OSError, PermissionError):
            return None

        return ParsedTileFile(
            path=path,
            source_mosaic_id=int(match.group("mosaic")),
            image_index=int(match.group("image")),
        )

    def _parse_spectral_nii_file(self, path: Path) -> ParsedTileFile | None:
        match = _SPECTRAL_NII_RE.match(path.name)
        if match is None:
            return None
        return ParsedTileFile(
            path=path,
            source_mosaic_id=int(match.group("mosaic")),
            image_index=int(match.group("image")),
        )

    def _parse_spectral_raw_file(self, path: Path) -> ParsedTileFile | None:
        match = _SPECTRAL_RAW_RE.match(path.name)
        if match is None:
            return None
        return ParsedTileFile(
            path=path,
            source_mosaic_id=int(match.group("mosaic")),
            image_index=int(match.group("image")),
        )

    def _parse_tile_nii_file(self, path: Path) -> ParsedTileFile | None:
        match = _TILE_NII_RE.match(path.name)
        if match is None:
            return None
        return ParsedTileFile(
            path=path,
            source_mosaic_id=int(match.group("mosaic")),
            image_index=int(match.group("image")),
        )

    def _image_index_from_file(self, path: Path) -> int:
        if getattr(self.scan_config.acquisition, "filename_pattern", None):
            from opticstream.utils.oct_input_naming import parse_input_name
            custom = parse_input_name(
                path.name,
                self.scan_config.acquisition,
                self.scan_config.mosaics_per_slice,
                slice_id=self.fixed_slice_id,
                mosaic_slot=self.fixed_mosaic_slot,
            )
            if custom is None:
                raise ValueError(f"Filename does not match configured input naming: {path.name}")
            return custom.image_index
        for parser in (
            self._parse_complex_file,
            self._parse_spectral_nii_file,
            self._parse_spectral_raw_file,
        ):
            parsed = parser(path)
            if parsed is not None:
                return parsed.image_index
        raise ValueError(f"Could not parse image index from {path.name!r}")

    def candidate_key(self, candidate: OCTBatchCandidate) -> tuple[int, int]:
        return (candidate.logical_mosaic_id, candidate.logical_batch)

    def fingerprint(self, candidate: OCTBatchCandidate) -> object:
        if not _all_files_readable(candidate.files):
            raise OSError("Candidate files are temporarily unreadable")
        return _batch_fingerprint(candidate.files, self.folder_path)

    def process(self, candidate: OCTBatchCandidate) -> int:
        if not _all_files_readable(candidate.files):
            logger.info(
                "Candidate not ready yet; files unreadable logical_mosaic=%s logical_batch=%s",
                candidate.logical_mosaic_id,
                candidate.logical_batch,
            )
            return 0

        batch_ident = oct_batch_ident(
            self.project_name,
            candidate.logical_mosaic_id,
            candidate.logical_batch,
        )

        existing = OCT_STATE_SERVICE.peek_batch(batch_ident=batch_ident)
        if existing is not None and not self.force_resend:
            newest = _newest_mtime(candidate.files)
            if newest is not None and newest > existing.created_at.timestamp():
                self._report_reused_numbers(candidate, batch_ident, newest)
                return 0
            logger.debug("[SKIP] batch state exists for %s: state=%r", batch_ident, existing)
            logger.info("[SKIP] batch state exists for %s", batch_ident)
            return 0

        if self.direct:
            return self._process_direct(candidate, batch_ident)

        return self._process_event(candidate, batch_ident)

    def _report_reused_numbers(
        self, candidate: OCTBatchCandidate, batch_ident: Any, newest: float
    ) -> None:
        """Files written after their batch was recorded: the scanner reused numbers."""
        key = (batch_ident, newest)
        if key in self._reported_reuse:
            return
        self._reported_reuse.add(key)
        names = ", ".join(p.name for p in candidate.files[:3])
        if len(candidate.files) > 3:
            names += f", ... ({len(candidate.files)} files)"
        message = (
            f"OCT project {self.project_name}: {names} were written after slice "
            f"{candidate.logical_slice_id} mosaic {candidate.logical_mosaic_id} batch "
            f"{candidate.logical_batch} was already recorded, so the scanner reused "
            "their numbers. They were NOT processed. Check that the acquisition software "
            "continues numbering after deleted spectral files; rerun with --force-resend "
            "only if these files really are a redo of that batch."
        )
        logger.error("%s", message)
        try:
            from opticstream.tasks.slack_notification import send_slack_message_webhook

            send_slack_message_webhook(message, subject="OCT watcher: reused file numbers")
        except Exception:
            logger.debug("Slack notification for reused numbers failed", exc_info=True)

    def _process_direct(self, candidate: OCTBatchCandidate, batch_ident: Any) -> int:
        logger.info(
            "Direct-processing OCT source_slice=%s logical_slice=%s source_mosaic=%s "
            "logical_mosaic=%s logical_batch=%s files=%s",
            candidate.source_slice_id,
            candidate.logical_slice_id,
            candidate.source_mosaic_id,
            candidate.logical_mosaic_id,
            candidate.logical_batch,
            len(candidate.files),
        )

        # Archive (and its upload event) must not depend on MATLAB processing, and
        # an archive failure must not block processing.
        try:
            archive_tile_batch_flow(
                batch_id=batch_ident,
                config=self.scan_config,
                file_list=list(candidate.files),
                force_rerun=self.force_resend,
            )
        except Exception:
            logger.exception("Archive failed for %s; continuing with processing", batch_ident)

        process_tile_batch(
            batch_id=batch_ident,
            config=self.scan_config,
            file_list=list(candidate.files),
            force_rerun=self.force_resend,
        )

        if self.refresh_hook is not None:
            self.refresh_hook()

        return 1

    def _process_event(self, candidate: OCTBatchCandidate, batch_ident: Any) -> int:
        logger.info(
            "Emitting BATCH_READY source_slice=%s logical_slice=%s source_mosaic=%s "
            "logical_mosaic=%s logical_batch=%s files=%s",
            candidate.source_slice_id,
            candidate.logical_slice_id,
            candidate.source_mosaic_id,
            candidate.logical_mosaic_id,
            candidate.logical_batch,
            len(candidate.files),
        )

        extra: dict[str, Any] = {
            "file_list": [str(p) for p in candidate.files],
            "project_base_path": self.project_base_path,
        }
        if self.force_resend:
            extra["force_rerun"] = True

        emit_batch_psoct_event(BATCH_READY, batch_ident, extra_payload=extra)
        with OCT_STATE_SERVICE.open_batch(batch_ident=batch_ident):
            pass
        return 1


def build_watch_previews(
    scan_config: PSOCTScanConfigModel,
    *,
    project_name: str,
    folder_path: Path,
    fixed_slice_id: int | None,
    fixed_mosaic_slot: int | None,
    acquisition: str | None,
    slice_offset: int,
    stability_seconds: int,
    poll_interval: int,
    sequence: AcquisitionSequence | None = None,
    acquisition_previews: bool = True,
    batch_previews: bool = False,
) -> PollingStableWatcher | None:
    """Enface preview watcher for the folder's slice/mosaic, or None when not applicable."""
    from opticstream.flows.psoct.acquisition_preview_flow import naming_error

    if not (acquisition_previews or batch_previews):
        logger.info("Enface previews off (--no-previews)")
        return None
    error = naming_error(scan_config)
    if error:
        logger.info(
            "Enface previews off: %s. Name the maps with {modality} and map their "
            "labels to aip/mip/ori/ret in acquisition.filename_modality_map",
            error,
        )
        return None
    previews = dict(acquisition_previews=acquisition_previews, batch_previews=batch_previews)
    if sequence is not None:
        # Imported here: watch_enface imports this module.
        from opticstream.cli.oct.watch_enface import build_sequence_preview_watcher

        logger.info("Enface previews on; following the continuous numbering")
        return build_sequence_preview_watcher(
            scan_config,
            sequence,
            folder_path,
            project_name,
            slice_offset=slice_offset,
            stability_seconds=stability_seconds,
            poll_interval=poll_interval,
            **previews,
        )
    if fixed_slice_id is None or fixed_mosaic_slot is None:
        logger.info(
            "Enface previews need the folder's slice and mosaic; pass --slice with "
            "--mosaic (or --acquisition) to enable them"
        )
        return None
    if acquisition is None:
        labels = [
            label
            for label, slot in scan_config.acquisition.acquisition_mosaic_map.items()
            if slot == fixed_mosaic_slot
        ]
        if not labels:
            logger.warning(
                "No acquisition_mosaic_map label for mosaic slot %s; enface previews off",
                fixed_mosaic_slot,
            )
            return None
        acquisition = labels[0]
    source_mosaic_id = (fixed_slice_id - 1) * scan_config.mosaics_per_slice + fixed_mosaic_slot
    logical_slice_id, logical_mosaic_id = logical_mosaic_from_source_mosaic(
        source_mosaic_id,
        mosaics_per_slice=scan_config.mosaics_per_slice,
        slice_offset=slice_offset,
    )
    ident = OCTMosaicId(
        project_name=project_name, slice_id=logical_slice_id, mosaic_id=logical_mosaic_id
    )
    # Imported here: watch_enface imports this module.
    from opticstream.cli.oct.watch_enface import build_preview_watcher

    logger.info(
        "Enface previews on for slice=%s mosaic=%s acquisition=%s",
        logical_slice_id,
        logical_mosaic_id,
        acquisition,
    )
    return build_preview_watcher(
        scan_config,
        ident,
        folder_path,
        acquisition,
        stability_seconds=stability_seconds,
        poll_interval=poll_interval,
        **previews,
    )


def _sequence_images(folder: Path, pattern: str) -> set[int]:
    """Image numbers of the files in ``folder`` that match ``pattern``."""
    regex = compile_pattern(pattern)
    images: set[int] = set()
    for path in folder.iterdir():
        match = regex.fullmatch(path.name)
        if match is not None and path.is_file():
            images.add(int(match.group("image")))
    return images


def load_sequence(
    project_name: str,
    scan_config: PSOCTScanConfigModel,
    folder: Path,
    *,
    slice_id: int | None,
    mosaic_slot: int | None,
    start_image: int | None,
    slice_offset: int,
) -> AcquisitionSequence:
    """Resolve and save the continuous-numbering start in project state (see start_sequence)."""
    folder_key = os.path.normcase(str(folder.resolve()))
    images = _sequence_images(folder, scan_config.acquisition.filename_pattern)
    with OCT_STATE_SERVICE.open_project_by_parts(project_name=project_name) as project:
        sequence, notes = start_sequence(
            project,
            scan_config,
            folder_key,
            images,
            slice_id=slice_id,
            mosaic_slot=mosaic_slot,
            start_image=start_image,
            slice_offset=slice_offset,
        )
    for note in notes:
        logger.info("%s", note)
    return sequence


def watch_oct(
    *,
    project_name: str,
    folder_path: Path,
    project_base_path: str,
    mosaic_ranges: list[tuple[int, int]],
    slice_offset: int,
    batch_size: int,
    scan_config: PSOCTScanConfigModel,
    stability_seconds: int = 15,
    poll_interval: int = 5,
    direct: bool = True,
    force_resend: bool = False,
    refresh_hook: RefreshHook | None = None,
    min_complex_file_size_bytes: int = 1,
    fixed_slice_id: int | None = None,
    fixed_mosaic_slot: int | None = None,
    sequence: AcquisitionSequence | None = None,
    companions: tuple[PollingStableWatcher, ...] = (),
) -> None:
    service = OCTWatcherService(
        project_name=project_name,
        folder_path=folder_path,
        project_base_path=project_base_path,
        mosaic_ranges=mosaic_ranges,
        slice_offset=slice_offset,
        batch_size=batch_size,
        scan_config=scan_config,
        direct=direct,
        force_resend=force_resend,
        refresh_hook=refresh_hook,
        min_complex_file_size_bytes=min_complex_file_size_bytes,
        fixed_slice_id=fixed_slice_id,
        fixed_mosaic_slot=fixed_mosaic_slot,
        sequence=sequence,
    )

    watcher = PollingStableWatcher[OCTBatchCandidate, tuple[int, int]](
        discover_candidates=service.discover_candidates,
        candidate_key=service.candidate_key,
        fingerprint=service.fingerprint,
        process=service.process,
        poll_interval=poll_interval,
        stability_seconds=stability_seconds,
        running_message=f"OCT polling watcher running ({'direct' if direct else 'event'} mode)",
    )
    watcher.run(*companions)


@oct_cli.command
def watch(
    project_name: str,
    folder_path: str,
    mosaic_ranges: str = "1:999999",
    *,
    slice_offset: int = 0,
    stability_seconds: int = 15,
    poll_interval: int = 5,
    direct: bool = True,
    refresh: str | None = None,
    force_resend: bool = False,
    min_complex_file_size_bytes: int = 1,
    slice: int | None = None,
    acquisition: str | None = None,
    mosaic: int | None = None,
    start_image: int | None = None,
    previews: bool = True,
    batch_previews: bool = False,
    verbose: bool = False,
) -> None:
    """
    Poll for complete OCT batches and dispatch each stable candidate either by:
    - running process_tile_batch directly, or
    - emitting BATCH_READY.

    For mosaics_per_slice == 2:
      - grouping is mosaic/image-based
      - mosaic_ranges applies to source mosaic ids parsed from filenames

    For mosaics_per_slice == 3:
      - discovery is from processed-index files (e.g. spectral/processed_<i>.nii)
      - source mosaic id is derived from processed index and grid_size_x
      - slice_offset controls logical slice numbering via derived source mosaic ids

    --slice and --mosaic (the mosaic's position within the slice: 1 = normal,
    2 = tilted) say where the folder starts. --acquisition may name the mosaic by
    its acquisition.acquisition_mosaic_map label instead of --mosaic.

    When acquisition.filename_pattern has no {slice} or {acq} (e.g.
    "spectral_{image}.nii"), image numbers are one continuous sequence: after a
    mosaic's grid_size_x * grid_size_y tiles it continues into the next mosaic and
    then the next slice, each sized by its own grid. Where it starts is saved in
    project state:
      - without --slice/--mosaic the watcher resumes the saved start for this
        folder; a new project starts at slice 1 mosaic 1, and a new folder continues
        with the mosaic after the last one in project state.
      - --slice/--mosaic restart there: that mosaic and every later one are cleared
        from project state and redone, e.g. --slice 5 --mosaic 2 redoes slice 5
        mosaic 2 and the next mosaic is slice 6 mosaic 1. The new files start after
        the highest image already in a folder in use, or at the lowest image of a new
        folder; --start-image N says otherwise. Rerunning the same --slice/--mosaic on
        the same folder resumes rather than clearing again.

    When filenames contain {slice}/{acq}, the names place each tile and
    --slice/--mosaic only filter which tiles this watcher handles.

    With {modality} in filename_pattern, only the processing input type (e.g.
    spectral) forms batches; other mapped labels are left for previews.

    With the slice and mosaic known, a background loop also stitches enface previews
    from the acquisition's own AIP/MIP/orientation/retardance maps (found through
    filename_pattern's {modality} and filename_modality_map) and posts them to
    Slack. --no-previews turns off the full-acquisition preview; --batch-previews
    also previews each complete batch.
    """
    _configure_logging(verbose)

    project_config = get_psoct_scan_config(project_name)

    scan_config = PSOCTScanConfigModel.model_validate(project_config.model_dump())
    project_base_path = str(project_config.project_base_path)
    batch_size = project_config.acquisition.grid_size_y
    watch_path = Path(folder_path)

    if not watch_path.exists():
        raise ValueError(f"Watch directory {watch_path} does not exist")
    if not _is_readable_dir(watch_path):
        raise ValueError(f"Watch directory {watch_path} is not readable")

    refresh_hook = resolve_refresh_hook(refresh)

    fixed_slice_id, fixed_mosaic_slot = resolve_fixed_mosaic(
        scan_config, slice_id=slice, acquisition=acquisition, mosaic=mosaic
    )
    sequence = None
    filename_pattern = scan_config.acquisition.filename_pattern
    if filename_pattern and not pattern_names_mosaic(filename_pattern):
        sequence = load_sequence(
            project_name,
            scan_config,
            watch_path,
            slice_id=fixed_slice_id,
            mosaic_slot=fixed_mosaic_slot,
            start_image=start_image,
            slice_offset=slice_offset,
        )
        logger.info("Continuous numbering; mosaic sizes %s tiles", sequence.sizes)
        fixed_slice_id = fixed_mosaic_slot = None
    elif start_image is not None:
        raise ValueError(
            "--start-image only applies to continuously numbered files "
            "(filename_pattern without {slice} or {acq})."
        )
    elif (fixed_slice_id, fixed_mosaic_slot) != (None, None):
        if scan_config.mosaics_per_slice == 3 and not filename_pattern:
            raise ValueError(
                "--slice/--acquisition/--mosaic need acquisition.filename_pattern "
                "when mosaics_per_slice == 3"
            )
        logger.info("Using slice=%s mosaic_slot=%s from command line", fixed_slice_id, fixed_mosaic_slot)

    logger.info(
        "Using batch_size=%s (tilted: %s)",
        batch_size,
        scan_config.acquisition.grid_size_y_tilted or batch_size,
    )
    logger.info("Using mosaics_per_slice=%s", scan_config.mosaics_per_slice)
    logger.info("Using tile_saving_type=%s", scan_config.acquisition.tile_saving_type)

    companions = ()
    if previews or batch_previews:
        preview_watcher = build_watch_previews(
            scan_config,
            project_name=project_name,
            folder_path=watch_path,
            fixed_slice_id=fixed_slice_id,
            fixed_mosaic_slot=fixed_mosaic_slot,
            acquisition=acquisition,
            slice_offset=slice_offset,
            stability_seconds=stability_seconds,
            poll_interval=poll_interval,
            sequence=sequence,
            acquisition_previews=previews,
            batch_previews=batch_previews,
        )
        if preview_watcher is not None:
            companions = (preview_watcher,)

    watch_oct(
        project_name=project_name,
        folder_path=watch_path,
        project_base_path=project_base_path,
        mosaic_ranges=_parse_mosaic_ranges(mosaic_ranges),
        slice_offset=slice_offset,
        batch_size=batch_size,
        scan_config=scan_config,
        stability_seconds=stability_seconds,
        poll_interval=poll_interval,
        direct=direct,
        force_resend=force_resend,
        refresh_hook=refresh_hook,
        min_complex_file_size_bytes=min_complex_file_size_bytes,
        fixed_slice_id=fixed_slice_id,
        fixed_mosaic_slot=fixed_mosaic_slot,
        sequence=sequence,
        companions=companions,
    )
