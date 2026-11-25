import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import tifffile
from PIL import Image

from wsi_patchkit import AutoSlideReader, SdpcReader
from wsi_patchkit.convert import main as convert_main
from wsi_patchkit.io import openslide as reader_module


def test_sdpc_route_preserves_native_geometry_and_rejects_out_of_bounds(
    tmp_path, monkeypatch
):
    source = tmp_path / "sample.SDPC"
    source.touch()
    header = SimpleNamespace(ruler=0.207, rate=40)
    calls = []

    def read_region(location, level, size):
        calls.append((location, level, size))
        return Image.new("RGB", size, (10, 20, 30))

    slide = SimpleNamespace(
        sdpc=SimpleNamespace(
            contents=SimpleNamespace(picHead=SimpleNamespace(contents=header))
        ),
        level_dimensions=((11, 9), (6, 5)),
        level_downsamples=(1.0, 2.0),
        read_region=read_region,
        close=lambda: calls.append("close"),
    )

    def import_backend(name):
        assert name == "opensdpc"
        return SimpleNamespace(OpenSdpc=lambda path: slide)

    monkeypatch.setattr(reader_module, "import_module", import_backend)
    with AutoSlideReader() as reader:
        metadata = reader.metadata(source)
        assert isinstance(reader._sdpc, SdpcReader)
        assert metadata.mpp == (0.207, 0.207)
        assert metadata.levels[1].downsample == (2.0, 2.0)
        assert reader.metadata(source, source_mpp=(0.2, 0.3)).levels[1].mpp == (
            0.4,
            0.6,
        )
        pixels = reader.read_region(source, (8, 8), 1, (2, 1))
        assert pixels.shape == (1, 2, 3)
        assert pixels.dtype == np.uint8
        assert pixels[0, 0].tolist() == [10, 20, 30]
        with pytest.raises(ValueError, match="outside"):
            reader.read_region(source, (8, 8), 1, (3, 1))
    assert calls == [((8, 8), 1, (2, 1)), "close"]


@pytest.mark.parametrize("compression", ["deflate", "jpeg"])
def test_convert_sdpc_pyramid_from_directory(tmp_path, monkeypatch, compression):
    if compression == "jpeg":
        pytest.importorskip("imagecodecs")
    source = tmp_path / "input" / "nested" / "slide.SDPC"
    source.parent.mkdir(parents=True)
    source.touch()
    output = tmp_path / "output"
    rng = np.random.default_rng(17)
    levels = [
        rng.integers(0, 256, (83, 139, 3), dtype=np.uint8),
        rng.integers(0, 256, (33, 55, 3), dtype=np.uint8),
    ]
    downsamples = (1.0, 2.3)
    closed = []
    opened = []

    def open_slide(path):
        assert Path(path) == source
        handle = len(opened)
        opened.append(handle)

        def read_region(location, level, size):
            x, y = (int(value / downsamples[level]) for value in location)
            width, height = size
            return Image.fromarray(levels[level][y : y + height, x : x + width])

        header = SimpleNamespace(ruler=0.2, rate=40)
        return SimpleNamespace(
            sdpc=SimpleNamespace(
                contents=SimpleNamespace(picHead=SimpleNamespace(contents=header))
            ),
            level_dimensions=tuple((data.shape[1], data.shape[0]) for data in levels),
            level_downsamples=downsamples,
            read_region=read_region,
            close=lambda: closed.append(handle),
        )

    monkeypatch.setattr(
        reader_module,
        "import_module",
        lambda _: SimpleNamespace(OpenSdpc=open_slide),
    )
    assert (
        convert_main(
            [
                str(tmp_path / "input"),
                str(output),
                "--recursive",
                "--workers",
                "3",
                "--tile-size",
                "48",
                "--compression",
                compression,
            ]
        )
        == 0
    )
    assert len(opened) >= 2
    assert sorted(opened) == sorted(closed)
    assert not (output / "nested" / ".kfb-index").exists()
    with tifffile.TiffFile(output / "nested" / "slide.tiff") as tif:
        base = tif.pages[0]
        assert tif.is_bigtiff
        assert json.loads(base.description)["source_format"] == "sdpc"
        for page, expected, downsample in zip(
            [base, *base.pages], levels, downsamples, strict=True
        ):
            assert page.is_tiled
            pixels = page.asarray()
            assert pixels.shape == expected.shape
            if compression == "deflate":
                np.testing.assert_array_equal(pixels, expected)
            numerator, denominator = page.tags["XResolution"].value
            assert numerator / denominator == pytest.approx(10_000 / (0.2 * downsample))


def test_mixed_format_destination_collision_is_detected_before_writing(
    tmp_path, capsys
):
    source, output = tmp_path / "input", tmp_path / "output"
    source.mkdir()
    (source / "slide.kfb").touch()
    (source / "slide.sdpc").touch()

    with pytest.raises(SystemExit) as error:
        convert_main([str(source), str(output), "--overwrite"])
    assert error.value.code == 2
    assert "same TIFF output" in capsys.readouterr().err
    assert not output.exists()
