# BIDS sidecar JSON for archived OCT tiles

When enabled, every archived raw tile, and every archived complex tile when
`processing.save_complex_outputs` is on, gets a BIDS sidecar next to it in
`archive_path`:

```
sub-x_slice-0001_acq-normal0deg_tile-0003_OCT.nii.gz
sub-x_slice-0001_acq-normal0deg_tile-0003_OCT.json
```

## Content: `bids_sidecar_template`

The `PSOCTScanConfig` block has an editable JSON field, `bids_sidecar_template`.
Its keys are copied into each sidecar as-is (Manufacturer, BodyPart,
SampleFixation, …), except for these keys, which are filled in for each tile:

| Key | Value |
|---|---|
| `PixelSize` | `acquisition.scan_resolution_3d[:2]` (x, y), in mm, e.g. `[0.01, 0.01]` |
| `PixelSizeUnits` | always `"mm"` |
| `SliceThickness` | `acquisition.slice_thickness_um` converted to mm, e.g. `0.5` |
| `ChunkTransformationMatrix` | `[[1, 0, tx], [0, 1, ty], [0, 0, 1]]`, the tile's nominal position in its mosaic, in mm |
| `ChunkTransformationMatrixAxis` | `["X", "Y"]` |

The translation comes from the tile's place in acquisition order. Tiles are
taken snake-by-columns, up-right, the same order the stitcher and the enface
previews assume:

```
xstep = tile_size_x × (1 − tile_overlap/100) × PixelSize[0]
ystep = tile_size_y × (1 − tile_overlap/100) × PixelSize[1]
tx = column × xstep
ty = row    × ystep
```

Here `column` is the batch (0-based) and `row` is the grid row counted from the
top (0-based), so tile 1 sits in the bottom row. Normal and tilted mosaics use
their own `grid_size_*` and `tile_size_x_*`. The values are nominal: they
assume perfect stage steps and are not the stitched positions.

### Placeholders

Any string in the template may contain `{xstep}` and `{ystep}`, the step above
in mm for the tile's mosaic (so normal and tilted tiles get their own values).
`{mechanical_tilt}` is `acquisition.mechanical_tilt_deg`, in degrees.

Tiles of each slice's second mosaic (the tilted acquisition) also get
`acquired at mechanical tilt of {mechanical_tilt} degrees` appended to
`ImageAcquisitionProtocol`. Set `acquisition.mechanical_tilt_deg` in the block
(default `0`).
Unknown placeholders are left as written. If `ImageAcquisitionProtocol` is a
list of strings, the lines are joined with spaces into one string, since BIDS
expects a single string:

```json
"ImageAcquisitionProtocol": [
  "data was acquired using a 1310nm swept-source OCT system with polarization sensitivity;",
  "acquisition was performed with a {xstep}mm step size in X direction and {ystep}mm step size in Y direction"
]
```

## Switches (Prefect Variables)

Both are read every time a batch is archived and must be JSON booleans
(`true`/`false` without quotes). Create or edit them in the Prefect UI under
Variables. They apply to every project on the server.

| Variable | Default when absent | Effect |
|---|---|---|
| `bids-sidecars-enabled` | `false` | Write sidecars next to archived raw and complex tiles. |
| `bids-sidecars-dandi-upload-enabled` | `true` | Include the written sidecars in the batch's DANDI upload. When `false`, sidecars are written but only the images are uploaded. |

Sidecars are written only after the batch's archives pass validation. Re-archiving
a batch (`force_rerun`) rewrites them.
