# BIDS sidecar JSON for archived OCT tiles

When enabled, every archived raw tile, and every archived complex tile when
`processing.save_complex_outputs` is on, gets a BIDS sidecar next to it in
`archive_path`:

```
sub-x_slice-0001_acq-normal0deg_tile-0003_OCT.nii.gz
sub-x_slice-0001_acq-normal0deg_tile-0003_OCT.json
```

## Content: `json_params`

The `PSOCTScanConfig` block has a `json_params` section with the only fields you
enter yourself. They are copied into every sidecar:

| Field | Default |
|---|---|
| `Manufacturer` | `Custom` |
| `ManufacturersModelName` | `Custom` |
| `StationName` | `Human Swept-Source PSOCT System` |
| `BodyPartDetails` | `corpus callosum` |
| `SampleEmbedding` | `agarose` |
| `SampleFixation` | `mineral oil` |
| `TissueDeformationScaling` | `100` |
| `SampleEmbeddingRefractiveIndex` | `1.42` (written inside `AcquisitionParameters`) |
| `ImageAcquisitionProtocol` | `data was acquired using a 1310nm swept-source OCT system with polarization sensitivity` |

Every other key is fixed or computed for each tile:

| Key | Value |
|---|---|
| `InstitutionName`, `BodyPart`, `SampleEnvironment` | fixed: `Martinos Biomedical Imaging Center`, `BRAIN`, `ex vivo` |
| `PixelSize` | `acquisition.scan_resolution_3d[:2]` (x, y), in mm, e.g. `[0.01, 0.01]` |
| `PixelSizeUnits` | always `"mm"` |
| `SliceThickness` | `acquisition.slice_thickness_um` converted to mm, e.g. `0.5` |
| `ChunkTransformationMatrix` | `[[1, 0, tx], [0, 1, ty], [0, 0, 1]]`, the tile's nominal position in its mosaic, in mm |
| `ChunkTransformationMatrixAxis` | `["X", "Y"]` |
| `ImageAcquisitionProtocol` | your text, then the scan pattern, the X/Y step sizes and, for each slice's second mosaic, `acquired at mechanical tilt of N degrees`, joined with `; ` |
| `AcquisitionParameters` | `CentralWavelength` (`acquisition.wavelength_um`), `XStepSize`/`YStepSize` (the steps below), `ZStepSize` (`n/a`), `XPixelNumber`/`YPixelNumber` (the mosaic's tile size), `ZPixelNumber` (`acquisition.tile_size_z`), `MechanicalTilt` (`acquisition.mechanical_tilt_deg` for each slice's second mosaic, else 0), `GridOrder`/`GridType` (`up-right`, `snake-by-columns`), `GridNumRows`/`GridNumCols` (the mosaic's grid), `ChunkNumber` (the tile's 1-based number in the mosaic), `ColNumber`/`RowNumber` (its 1-based grid column and row, the same cell as `ChunkTransformationMatrix`), `Acquisition` (the slot's `acquisition_mosaic_map` label, e.g. `normal0deg`), `SliceNumber` and `SampleEmbeddingRefractiveIndex` |
| `OtherAcquisitionParameters` | the array layout of the file: raw spectral `[spectral sample, 2 x A-lines (channel 1 then channel 2), B-scan]`, or complex `[4 x A-lines, B-scan, depth]` |

The translation comes from the tile's place in acquisition order. Tiles are
taken snake-by-columns, up-right, the same order the stitcher and the enface
previews assume:

```
xstep = tile_size_x × (1 − tile_overlap_x/100) × PixelSize[0]
ystep = tile_size_y × (1 − tile_overlap_y/100) × PixelSize[1]
tx = column × xstep
ty = row    × ystep
```

Here `column` is the batch (0-based) and `row` is the grid row counted from the
top (0-based), so tile 1 sits in the bottom row. Normal and tilted mosaics use
their own `grid_size_*`, `tile_size_x_*` and `tile_overlap_{x,y}_*`. The values are nominal: they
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
