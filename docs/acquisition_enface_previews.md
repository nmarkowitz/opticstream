# Acquisition en-face stitch and Slack QC

When every batch of a mosaic is ready, `ops oct watch` emits `MOSAIC_READY`. The
`preview-enface-mosaic` deployment (served by `ops oct serve all` / `ops oct run`) then:

1. stitches the mosaic's AIP, MIP, orientation (`ori`) and retardance (`ret`) tiles, plus
   surface-finding (`surf`) maps when the project maps them, into JPEGs with linc-convert
   `mosaic2d()`;
2. posts the JPEGs to Slack for QC;
3. sets the mosaic's `enface_stitched` milestone and emits `MOSAIC_ENFACE_STITCHED`.

Its completion hook emits `SLICE_READY` once every mosaic of the slice is stitched.

The maps are the ones the acquisition software writes. mosaic2d writes only the JPEGs (no
NIfTI). Orientation is coloured by angle, with a colour wheel. The JPEGs are not uploaded to
DANDI.

There is no separate preview watcher: the one watcher waits for each tile's spectral file
*and* its maps before it counts a batch as ready (see
[OCT events and state](developer/oct_events_and_state.md)), so `MOSAIC_READY` means the maps
are all there.

## Configure and run

The maps are found with the project's input naming (see oct_input_naming.md):

- `acquisition.filename_pattern` must contain `{modality}`.
- `acquisition.filename_modality_map` maps each filename label to a type:
  - the labels mapped to `aip`, `mip`, `ori` and `ret` are the en-face maps (all four
    required);
  - a label mapped to `surf` adds a surface-finding map, which then becomes required too.

`ops oct watch` refuses to start when the naming cannot find the maps.

For example, a folder holding

```
sub-test_tile-0011_acq-normal0deg_spectral.nii
sub-test_tile-0011_acq-normal0deg_processed_aip.nii
sub-test_tile-0011_acq-normal0deg_processed_mip.nii
sub-test_tile-0011_acq-normal0deg_processed_orientation.nii
sub-test_tile-0011_acq-normal0deg_processed_retardance.nii
sub-test_tile-0011_acq-normal0deg_processed_surface_finding.nii
```

uses

```json
{
  "filename_pattern": "sub-test_tile-{image}_acq-{acq}_{modality}",
  "filename_modality_map": {
    "spectral": "spectral",
    "processed_aip": "aip",
    "processed_mip": "mip",
    "processed_orientation": "ori",
    "processed_retardance": "ret",
    "processed_surface_finding": "surf"
  }
}
```

**Matching rules:**
- The pattern may leave out the extension; it then matches `.nii`, `.nii.gz`, `.mat` or
  `.raw` (see oct_input_naming.md).
- Labels missing from the map (e.g. `processed`, the intensity volume) are ignored.
- `{image}` matches any zero padding. Two files for the same modality and image (e.g.
  `..._0001_...` and `..._1_...`) are an error.

**Supported maps:**
- NIfTI (`.nii`/`.nii.gz`) and the other formats the QC loader reads are accepted.
- Only 2D maps, or maps with singleton trailing dimensions, are supported.
- Orientation maps are read in degrees. Set `acquisition.orientation_units` to `radians` if
  the acquisition writes radians (default `degrees`); mosaic2d then converts them to degrees
  before blending and colouring.

From Miniforge Prompt, with the project's venv activated and the Prefect API configured:

```cmd
opticstream oct run human-10um D:\data\acquisition
```

**Continuous numbering.** With continuously numbered files (a `filename_pattern` without
`{slice}` or `{acq}`), each mosaic's maps are the images in its range; for example, mosaic 2
of a 22 x 16 grid starts at image 353. The watcher passes that offset (`image_offset`) and the
mosaic's `acquisition_mosaic_map` label in the `MOSAIC_READY` payload.

**Rerunning.** To redo one mosaic, run the manual `preview-enface-mosaic` deployment with the
mosaic's ident, the acquisition folder, its label, its `image_offset` and `force_rerun`.

`ops oct preview` still stitches a quick M x N test mosaic outside the pipeline (no project
state, no events).

## Geometry

Tiles are numbered consecutively within the mosaic, starting at image 1 (with continuous
numbering, at the mosaic's first image). Batch 1 holds the first `grid_size_y` tiles, batch 2
the next set, and so on. The mosaic has `grid_size_x` * `grid_size_y` tiles.

Tilted mosaics use `grid_size_y_tilted` in place of `grid_size_y` when it is set. For example,
a scanner with 22 strips of 18 (normal) and 25 (tilted) tiles uses:
- `grid_size_x_normal=22`, `grid_size_x_tilted=22`;
- `grid_size_y=18`, `grid_size_y_tilted=25`.

The grid traversal is fixed (`GRID_TYPE`/`GRID_ORDER` in
`opticstream/flows/psoct/acquisition_preview_flow.py`): linc-convert `snake-by-rows` /
`left-down`. Individual images are not flipped.

Coordinates use the actual image dimensions and the mosaic's overlaps, in percent (X is
between batches, Y within a batch):
- normal mosaics: `acquisition.tile_overlap_x_normal` / `tile_overlap_y_normal`;
- tilted mosaics: `tile_overlap_x_tilted` / `tile_overlap_y_tilted`.

These are nominal-grid QC mosaics, not image-registered ones. Inspect alignment against a
known acquisition before relying on the geometry.

**Blending.** Orientation uses circular blending; AIP, MIP and retardance use ordinary
blending. Acquisition originals are never changed. Only non-NIfTI tiles are copied, to a
temporary NIfTI, before stitching.

**Stability.** Readiness is a heuristic, not a producer completion handshake: the watcher
waits until a batch's files have kept their sizes and modification times for
`--stability-seconds` (15 by default). Increase it if acquisition pauses during writes. A
missing, corrupt or inconsistent tile fails the stitch rather than producing a partial mosaic.

## Outputs, Slack and retries

All JPEGs for a slice go in one folder, `project_base_path/slice-NN/acquisition_previews/`,
with the mosaic in the file name: `mosaic_001_aip.jpg`, ..., `mosaic_001_surf.jpg` and the
checkpoint `mosaic_001_progress.json`. Per-batch files from earlier versions
(`mosaic_001_batch_0003_*`) are left in place and can be deleted.

**The checkpoint.**
- `progress.json` records which modalities are stitched and posted, so a rerun skips
  completed work.
- It also records where the mosaic's tiles are; spectral cleanup reads that.
- Changes to the inputs' paths, sizes or mtimes, or to the `acquisition` settings, invalidate
  it, so the mosaic may be restitched and posted again after editing them.
- Changing only file content, without changing size or mtime, is not detected.

**Slack.**
- The existing Slack bot credentials and channel, and the `slack-notifications-enabled`
  variable, are reused.
- When Slack is disabled, stitching still runs and the mosaic is marked stitched.
- Successful uploads are checkpointed per modality. If any upload fails, the flow fails
  without emitting `MOSAIC_ENFACE_STITCHED`, and a rerun posts only the missing ones.
- Slack delivery is not exactly-once: a crash after Slack accepts an upload but before the
  checkpoint is saved can duplicate it.

## Deleting raw spectral files (always last)

With the block's `delete_spectral_after_previews` set to true (default false), a slice's
spectral files are deleted as the slice's **last** operation. `sweep-spectral-cleanup` checks
every 5 minutes. `ops oct serve all <project>` (and `ops oct run`) serve it; with `all`
instead of a project, only the manual flow is served. It deletes a slice's files only when all
of these hold:

1. **En-face stitch.** The stitch has finished for every mosaic of the slice (its
   `progress.json` is complete).
2. **Archive.** When `archive_path` is set, every tile of the slice has:
   - its archive copy, named by `archive_tile_name_format`;
   - the archive's `.sha256`, which is written once the gzip is complete.

   Tiles are counted rather than batches, so slices batched under an earlier grid setting
   still qualify.
3. **State milestones.** Every milestone of the slice, its mosaics and its batches that the
   block enables is done, every batch and mosaic is completed, and nothing in the slice's
   state is running or failed:

   | Enabled by | Milestones |
   |---|---|
   | always | mosaic `enface_stitched` |
   | `archive_path` | batch `archived`, raw-tile DANDI upload (`dandi_uploaded`) |

4. **No activity.** No Prefect flow run whose parameters refer to the slice is scheduled,
   pending, running, paused or cancelling, or ended in the last 2 minutes:
   - parameters refer to the slice when they hold an ident or payload with its `project_name`
     and `slice_id`;
   - the 2 minutes give events emitted at the end of a run time to create the runs they
     trigger.

Two rules keep deletion last as the pipeline grows:

- **New state milestones block until given a rule.** Every boolean milestone field of the
  batch, mosaic and slice state needs an entry in `MILESTONE_RULES`
  (`flows/psoct/spectral_cleanup_flow.py`) saying which settings produce it. A field without
  one blocks deletion, and `test_every_state_milestone_has_a_rule` fails.
- **New flows are covered by the activity check.** Any flow taking the slice's identifiers
  holds deletion off until it finishes, with or without a milestone.

A DANDI upload switched off with the `dandi-uploads-enabled` Prefect Variable never sets its
milestone, so the slice's spectral files are kept until uploads are turned back on and finish.

**What is deleted.** Only the files `filename_modality_map` maps to `spectral`, in the image
ranges recorded in `mosaic_NNN_progress.json`. En-face maps and every other file are kept.

**Afterwards.** `slice-NN/acquisition_previews/spectral_deleted.json` records the deletion, and
the sweep skips that slice from then on. Each sweep logs why it is keeping each slice's files.

**By hand.** To delete one slice, run `delete-slice-spectral` with the project's config and
the slice id. It makes the same checks, ignores the switch, and is safe to run again.

Restart the watcher after editing block fields. A project-state reset does not erase the
stitch checkpoints. To deliberately resend, delete or move the mosaic's `*_progress.json`.
Deleting only its `.jpg` files restitches without resending.
