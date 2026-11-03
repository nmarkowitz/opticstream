"""Quick enface preview of a small M x N test mosaic, outside the project pipeline."""
import logging
from pathlib import Path
import webbrowser

from opticstream.cli.oct.cli import oct_cli
from opticstream.cli.oct.watch import _configure_logging
from opticstream.config.psoct_scan_config import get_psoct_scan_config
from opticstream.flows.psoct.acquisition_preview_flow import (
    enface_files, list_names, naming_error, preview_modalities, stitch_preview_modality,
)
from opticstream.tasks.slack_notification import enface_order_line, upload_multiple_files_to_slack
from opticstream.utils.polling_watcher import PollingStableWatcher, request_shutdown

logger = logging.getLogger(__name__)


def quick_overlap(config, tilted):
    """(X, Y) overlap in percent for a normal or tilted quick preview."""
    acq = config.acquisition
    if tilted:
        return acq.tile_overlap_x_tilted, acq.tile_overlap_y_tilted
    return acq.tile_overlap_x_normal, acq.tile_overlap_y_normal


def quick_label(config, tilted):
    """Acquisition label for {acq} patterns: slot 1 for normal, the first other slot for tilted."""
    slots = sorted(config.acquisition.acquisition_mosaic_map.items(), key=lambda item: item[1])
    for label, slot in slots:
        if (slot != 1) == tilted:
            return label
    raise ValueError(f"acquisition_mosaic_map has no {'tilted' if tilted else 'normal'} label")


def quick_tiles(config, folder, rows, columns, modalities, *, acquisition=None,
                slice_id=None, start_image=1, names=None):
    """Present, nonempty tiles per modality: {modality: {index: path}}.

    Tile index i (0-based) is image ``start_image + i``; images outside the
    rows x columns grid are ignored.
    """
    root = Path(folder).resolve()
    if names is None:
        names = list_names(root)
    found = enface_files(config, names, acquisition=acquisition, slice_id=slice_id)
    tiles = {}
    for modality in modalities:
        paths = {}
        for index in range(rows * columns):
            name = found.get((modality, start_image + index))
            if name is None:
                continue
            path = root / name
            try:
                if path.stat().st_size > 0:
                    paths[index] = path
            except FileNotFoundError:
                continue
        tiles[modality] = paths
    return tiles


def tiles_fingerprint(tiles):
    records = []
    for modality, paths in tiles.items():
        for index, path in paths.items():
            stat = path.stat()
            records.append((modality, index, stat.st_size, stat.st_mtime_ns))
    return tuple(sorted(records))


def stitch_quick_preview(config, tiles, out_dir, rows, overlap):
    """Stitch each modality's tiles to ``out_dir/{modality}.jpg``; returns the JPEG paths."""
    outputs = {}
    for modality, files in tiles.items():
        if not files:
            continue
        output = Path(out_dir) / f"{modality}.jpg"
        logger.info("Stitching %s: %s tiles", modality, len(files))
        # .fn: run the stitch directly, without a Prefect task run.
        stitch_preview_modality.fn(config, files, modality, output, per_strip=rows,
                                   overlap=overlap)
        outputs[modality] = output
    return outputs


def publish(outputs, *, label, slack, open_files):
    for path in outputs.values():
        logger.info("Wrote %s", path)
    if slack:
        modalities = list(outputs)
        paths = [str(outputs[m]) for m in modalities]
        results = upload_multiple_files_to_slack(filepaths=paths,
            titles=[f"{label} - {m.upper()}" for m in modalities],
            initial_comment=f"{label}\n{enface_order_line(modalities)}")
        failed = [path for path in paths if not results.get(path)]
        if failed:
            logger.error("Slack upload failed for %s", ", ".join(failed))
    if open_files:
        for path in outputs.values():
            webbrowser.open(Path(path).resolve().as_uri())


class QuickPreviewWatcher:
    """Re-stitches as tiles arrive; stops once the full grid has been stitched."""

    def __init__(self, list_tiles, stitch, on_complete, expected):
        self.list_tiles = list_tiles
        self.stitch = stitch
        self.on_complete = on_complete
        self.expected = expected
        self.stitched = None

    def discover(self):
        tiles = self.list_tiles()
        if any(tiles.values()) and tiles_fingerprint(tiles) != self.stitched:
            yield "preview"

    def fingerprint(self, _candidate):
        return tiles_fingerprint(self.list_tiles())

    def process(self, _candidate):
        tiles = self.list_tiles()
        outputs = self.stitch(tiles)
        self.stitched = tiles_fingerprint(tiles)
        present = min(len(paths) for paths in tiles.values())
        logger.info("Preview stitched with %s of %s tiles", present, self.expected)
        if present == self.expected:
            self.on_complete(outputs)
            request_shutdown()
        return 1


@oct_cli.command
def preview(watch_folder: Path, *, rows: int, columns: int, project: str, out_dir: Path,
            tilted: bool = False, start_image: int = 1, modalities: str | None = None,
            acquisition: str | None = None, slice: int | None = None, watch: bool = False,
            slack: bool = False, open: bool = False, stability_seconds: int = 15,
            poll_interval: int = 5, verbose: bool = False):
    """Quickly stitch the enface maps of a small M x N test mosaic into JPEGs.

    Uses the project block's filename pattern, modality map, overlaps, pixel size
    and orientation units, but not its grid size, state, Slack previews or
    project folders: the JPEGs (aip.jpg, ret.jpg, ...) are written to --out-dir.

    --rows is tiles per strip (as grid_size_y) and --columns the number of strips
    (as grid_size_x), in the preview traversal order. Tile 1 is image
    --start-image. --tilted uses the tilted overlaps (and, for patterns with
    {acq}, the first tilted acquisition label unless --acquisition is given).
    --slice selects the slice for patterns with {slice}.
    --modalities aip,ret stitches only those maps.

    Without --watch the grid must be complete and is stitched once. With --watch
    the preview is re-stitched whenever new tiles are stable, with gaps for
    missing tiles, and the command exits once the full grid is stitched.
    --slack uploads and --open opens the final JPEGs.
    """
    _configure_logging(verbose)
    if rows < 1 or columns < 1:
        raise ValueError("--rows and --columns must be positive")
    if start_image < 1:
        raise ValueError("--start-image must be positive")
    if not watch_folder.is_dir():
        raise ValueError(f"Input directory does not exist: {watch_folder}")
    config = get_psoct_scan_config(project)
    error = naming_error(config)
    if error:
        raise ValueError(f"Enface previews need the input naming to cover them: {error}")
    available = preview_modalities(config)
    selected = available
    if modalities:
        selected = tuple(m.strip() for m in modalities.split(",") if m.strip())
        unknown = [m for m in selected if m not in available]
        if unknown or not selected:
            raise ValueError(f"--modalities must be from {', '.join(available)}: {modalities}")
    if acquisition is None:
        acquisition = quick_label(config, tilted)
    overlap = quick_overlap(config, tilted)
    out_dir.mkdir(parents=True, exist_ok=True)
    expected = rows * columns
    label = (f"{project} quick preview, {rows}x{columns} "
             f"{'tilted' if tilted else 'normal'} ({acquisition}), images "
             f"{start_image}-{start_image + expected - 1}")
    logger.info("%s; overlap x=%s%% y=%s%%", label, *overlap)

    def list_tiles():
        return quick_tiles(config, watch_folder, rows, columns, selected,
                           acquisition=acquisition, slice_id=slice, start_image=start_image)

    def stitch(tiles):
        return stitch_quick_preview(config, tiles, out_dir, rows, overlap)

    def on_complete(outputs):
        publish(outputs, label=label, slack=slack, open_files=open)

    if not watch:
        tiles = list_tiles()
        missing = {m: expected - len(paths) for m, paths in tiles.items() if len(paths) < expected}
        if missing:
            counts = ", ".join(f"{m}: {n}" for m, n in missing.items())
            raise ValueError(f"Missing tiles of the {rows}x{columns} grid ({counts}); "
                             "use --watch to stitch as they arrive")
        on_complete(stitch(tiles))
        return
    worker = QuickPreviewWatcher(list_tiles, stitch, on_complete, expected)
    PollingStableWatcher(discover_candidates=worker.discover,
        candidate_key=lambda candidate: candidate, fingerprint=worker.fingerprint,
        process=worker.process, stability_seconds=stability_seconds,
        poll_interval=poll_interval, running_message="Watching quick preview tiles").run()
