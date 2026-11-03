from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from opticstream.cli.oct import preview as quick
from opticstream.config.psoct_scan_config import PSOCTAcquisitionParams

MODALITIES = ("aip", "mip", "ori", "ret")


def config(pattern="{modality}_{image}.nii"):
    return SimpleNamespace(acquisition=PSOCTAcquisitionParams(
        grid_size_y=9, grid_size_x_normal=9, grid_size_x_tilted=9,
        tile_overlap_x_normal=20, tile_overlap_y_normal=20,
        tile_overlap_x_tilted=42, tile_overlap_y_tilted=20, filename_pattern=pattern,
        acquisition_mosaic_map={"normal0deg": 1, "tilted23deg": 2},
        filename_modality_map={m: m for m in MODALITIES}))


def write_tiles(root, images, modalities=MODALITIES):
    for modality in modalities:
        for image in images:
            (root / f"{modality}_{image:04d}.nii").write_bytes(b"x")


def fake_stitch(config, files, modality, output, *, per_strip, overlap):
    output.write_bytes(b"jpeg")
    return output


def run(root, **kwargs):
    args = dict(rows=2, columns=3, project="test", out_dir=root / "out")
    args.update(kwargs)
    with patch.object(quick, "get_psoct_scan_config", return_value=config()), \
         patch.object(quick.stitch_preview_modality, "fn", side_effect=fake_stitch) as stitch:
        quick.preview(root, **args)
    return stitch


def test_overlap_and_label_follow_illumination():
    cfg = config()
    assert quick.quick_overlap(cfg, False) == (20, 20)
    assert quick.quick_overlap(cfg, True) == (42, 20)
    assert quick.quick_label(cfg, False) == "normal0deg"
    assert quick.quick_label(cfg, True) == "tilted23deg"


def test_tiles_start_at_start_image_and_skip_empty(tmp_path):
    write_tiles(tmp_path, range(1, 10))
    (tmp_path / "aip_0005.nii").write_bytes(b"")
    tiles = quick.quick_tiles(config(), tmp_path, 2, 2, ("aip",), start_image=3)
    assert {i: p.name for i, p in tiles["aip"].items()} == {
        0: "aip_0003.nii", 1: "aip_0004.nii", 3: "aip_0006.nii"}


def test_complete_grid_stitches_every_modality(tmp_path):
    write_tiles(tmp_path, range(1, 7))
    stitch = run(tmp_path)
    assert {c.args[2] for c in stitch.call_args_list} == set(MODALITIES)
    for call in stitch.call_args_list:
        assert sorted(call.args[1]) == list(range(6))
        assert call.kwargs == {"per_strip": 2, "overlap": (20, 20)}
    assert (tmp_path / "out" / "aip.jpg").is_file()


def test_tilted_selected_modalities(tmp_path):
    write_tiles(tmp_path, range(11, 17))
    stitch = run(tmp_path, tilted=True, start_image=11, modalities="aip, ret")
    assert [c.args[2] for c in stitch.call_args_list] == ["aip", "ret"]
    assert stitch.call_args_list[0].kwargs["overlap"] == (42, 20)


def test_missing_tiles_fail_without_watch(tmp_path):
    write_tiles(tmp_path, range(1, 6))
    with pytest.raises(ValueError, match="--watch"):
        run(tmp_path)


def test_unknown_modality_rejected(tmp_path):
    write_tiles(tmp_path, range(1, 7))
    with pytest.raises(ValueError, match="--modalities"):
        run(tmp_path, modalities="aip,dbi")


def test_slack_and_open_get_final_jpegs(tmp_path):
    write_tiles(tmp_path, range(1, 7))
    with patch.object(quick, "upload_multiple_files_to_slack",
                      side_effect=lambda **kw: {p: True for p in kw["filepaths"]}) as upload, \
         patch.object(quick.webbrowser, "open") as opened:
        run(tmp_path, slack=True, open=True, modalities="aip")
    assert upload.call_args.kwargs["filepaths"] == [str(tmp_path / "out" / "aip.jpg")]
    opened.assert_called_once_with((tmp_path / "out" / "aip.jpg").resolve().as_uri())


def test_watcher_restitches_new_tiles_and_stops_when_complete(tmp_path):
    cfg = config()
    write_tiles(tmp_path, range(1, 3), ("aip",))
    stitched, completed = [], []

    def list_tiles():
        return quick.quick_tiles(cfg, tmp_path, 2, 2, ("aip",))

    def stitch(tiles):
        stitched.append(sorted(tiles["aip"]))
        return {"aip": Path("aip.jpg")}

    worker = quick.QuickPreviewWatcher(list_tiles, stitch, completed.append, 4)
    with patch.object(quick, "request_shutdown") as shutdown:
        worker.process(next(worker.discover()))
        assert list(worker.discover()) == []
        write_tiles(tmp_path, range(3, 5), ("aip",))
        worker.process(next(worker.discover()))
    assert stitched == [[0, 1], [0, 1, 2, 3]]
    assert completed == [{"aip": Path("aip.jpg")}]
    shutdown.assert_called_once()
