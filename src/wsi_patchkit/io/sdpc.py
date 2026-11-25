"""SDPC reader backed by OpenSDPC."""

from __future__ import annotations

import math
from itertools import pairwise
from pathlib import Path
from typing import Any

from PIL import Image

from .openslide import OpenSlideReader


class SdpcReader(OpenSlideReader):
    """Read SDPC regions using level-zero coordinates and a worker-local cache."""

    _backend_module = "opensdpc"
    _missing_backend_message = "SdpcReader requires the 'opensdpc' package"

    def __init__(self, cache_size: int = 4) -> None:
        try:
            super().__init__(cache_size=cache_size)
        except (OSError, RuntimeError) as error:
            raise OSError(
                "unable to load OpenSDPC native libraries. On Linux, include the "
                "package's LINUX, LINUX/ffmpeg, and LINUX/jpeg directories in "
                "LD_LIBRARY_PATH before starting Python"
            ) from error

    @property
    def _backend_errors(self) -> tuple[type[Exception], ...]:
        return (RuntimeError,)

    def _open_slide(self, path: str) -> Any:
        if Path(path).suffix.lower() != ".sdpc":
            raise ValueError("SdpcReader requires a .sdpc file")
        try:
            slide = self._openslide.OpenSdpc(path)
        except ValueError as error:
            raise OSError(f"unable to open SDPC slide {path}: {error}") from error
        try:
            downsamples = tuple(map(float, slide.level_downsamples))
            if (
                not downsamples
                or len(downsamples) != len(slide.level_dimensions)
                or downsamples[0] != 1.0
                or any(not math.isfinite(value) for value in downsamples)
                or any(a >= b for a, b in pairwise(downsamples))
                or any(min(size) < 1 for size in slide.level_dimensions)
            ):
                raise ValueError("invalid SDPC pyramid")
        except Exception:
            slide.close()
            raise
        return slide

    def _properties(self, slide: Any) -> dict[str, str]:
        # OpenSDPC exposes the base pixel spacing through the open header.
        header = slide.sdpc.contents.picHead.contents
        properties = {"openslide.vendor": "sqray"}
        if math.isfinite(header.ruler) and header.ruler > 0:
            properties["openslide.mpp-x"] = properties["openslide.mpp-y"] = str(
                header.ruler
            )
        if header.rate > 0:
            properties["openslide.objective-power"] = str(header.rate)
        return properties

    def _level_downsample(
        self,
        slide: Any,
        level: int,
        _base_dimensions: tuple[int, int],
        _dimensions: tuple[int, int],
    ) -> tuple[float, float]:
        downsample = float(slide.level_downsamples[level])
        return downsample, downsample

    def _read_slide_region(
        self,
        slide: Any,
        location: tuple[int, int],
        level: int,
        size: tuple[int, int],
    ) -> Image.Image:
        if not 0 <= level < len(slide.level_dimensions):
            raise ValueError(f"invalid SDPC level {level}")
        x, y = location
        width, height = size
        level_width, level_height = slide.level_dimensions[level]
        downsample = slide.level_downsamples[level]
        if (
            x < 0
            or y < 0
            or int(x / downsample) + width > level_width
            or int(y / downsample) + height > level_height
        ):
            raise ValueError("SDPC region is outside the requested level")
        try:
            image = super()._read_slide_region(slide, location, level, size)
        except ValueError as error:
            raise OSError(f"unable to decode SDPC region: {error}") from error
        if image.size != size:
            raise OSError("SDPC decoder returned an unexpected region size")
        return image
