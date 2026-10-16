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
SampleFixation, …), except for four keys that are filled in for each tile:

| Key | Value |
|---|---|
| `PixelSize` | `acquisition.scan_resolution_3d[:2]` converted from mm to um, e.g. `[10, 10]` |
| `PixelSizeUnits` | `"um"` |
| `ChunkTransformationMatrix` | `[[1, 0, tx], [0, 1, ty], [0, 0, 1]]`, the tile's nominal position in its mosaic, in um |
| `ChunkTransformationMatrixAxis` | `["X", "Y"]` |

The translation comes from the tile's place in acquisition order. Tiles are
taken snake-by-columns, up-right, the same order the stitcher and the enface
previews assume:

```
tx = column × tile_size_x × (1 − tile_overlap/100) × PixelSize[0]
ty = row    × tile_size_y × (1 − tile_overlap/100) × PixelSize[1]
```

Here `column` is the batch (0-based) and `row` is the grid row counted from the
top (0-based), so tile 1 sits in the bottom row. Normal and tilted mosaics use
their own `grid_size_*` and `tile_size_x_*`. The values are nominal: they
assume perfect stage steps and are not the stitched positions.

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
