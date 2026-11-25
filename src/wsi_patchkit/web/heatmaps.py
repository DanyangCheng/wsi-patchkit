"""Continuous scalar heatmaps with upstream-owned geometry and display defaults."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from ..io.tiff import file_signature
from .overlays import (
    BinaryRasterSource,
    IndexedOverlay,
    OverlayClass,
    OverlayFragment,
    OverlayGeometry,
    _manifest_path,
    _pair,
    _single_channel_tiff,
    _validate_raster_overlay,
)
from .registry import manifest_slide_id


def _number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    try:
        result = float(value)
    except (OverflowError, ValueError) as error:
        raise ValueError(f"{name} must be a finite number") from error
    if not math.isfinite(result):
        raise ValueError(f"{name} must be a finite number")
    return result


@dataclass(frozen=True, slots=True)
class HeatmapStyle:
    """Equally spaced RGBA stops in linear or logarithmic normalized space."""

    vmin: float
    vmax: float
    colormap: Sequence[Sequence[int]]
    normalization: str = "linear"

    def __post_init__(self) -> None:
        low, high = _number(self.vmin, "vmin"), _number(self.vmax, "vmax")
        if low >= high or not math.isfinite(high - low):
            raise ValueError("heatmap requires finite vmin < vmax and finite span")
        if self.normalization not in ("linear", "log"):
            raise ValueError("normalization must be linear or log")
        if self.normalization == "log" and low <= 0:
            raise ValueError("log normalization requires vmin > 0")
        if (
            not isinstance(self.colormap, (list, tuple))
            or not 2 <= len(self.colormap) <= 256
        ):
            raise ValueError("colormap must contain 2 to 256 RGBA stops")
        colors = []
        for color in self.colormap:
            if not isinstance(color, (list, tuple)):
                raise ValueError("colormap stops must be RGBA arrays")
            colors.append(OverlayClass(0, "stop", tuple(color)).rgba)
        object.__setattr__(self, "vmin", low)
        object.__setattr__(self, "vmax", high)
        object.__setattr__(self, "colormap", tuple(colors))

    def public_metadata(self) -> dict[str, object]:
        return {
            "vmin": self.vmin,
            "vmax": self.vmax,
            "normalization": self.normalization,
            "colormap": [list(color) for color in self.colormap],
        }

    def colorize(self, values: np.ndarray) -> np.ndarray:
        safe = np.clip(values, self.vmin, self.vmax)
        if self.normalization == "log":
            if self.vmax - self.vmin < self.vmin:
                # Preserve narrow ranges whose endpoint logarithms round equally.
                normalized = np.log1p((safe - self.vmin) / self.vmin) / math.log1p(
                    (self.vmax - self.vmin) / self.vmin
                )
            else:
                normalized = (np.log(safe) - math.log(self.vmin)) / (
                    math.log(self.vmax) - math.log(self.vmin)
                )
        else:
            normalized = (safe - self.vmin) / (self.vmax - self.vmin)
        stops = np.linspace(0, 1, len(self.colormap))
        colors = np.asarray(self.colormap)
        return np.stack(
            [
                np.rint(np.interp(normalized, stops, colors[:, channel])).astype(
                    np.uint8
                )
                for channel in range(4)
            ],
            axis=-1,
        )

    @classmethod
    def from_payload(cls, payload: object) -> HeatmapStyle:
        if not isinstance(payload, dict):
            raise ValueError("heatmap display must be an object")
        return cls(
            payload.get("vmin"),
            payload.get("vmax"),
            payload.get("colormap"),
            payload.get("normalization", "linear"),
        )


@dataclass(frozen=True, slots=True)
class HeatmapRasterSource:
    path: str | Path
    dimensions: tuple[int, int] = field(init=False)
    dtype: str = field(init=False)

    def __post_init__(self) -> None:
        path = Path(self.path).resolve()
        dimensions, dtype = _single_channel_tiff(path)
        if dtype.kind != "f" or dtype.itemsize not in (4, 8):
            raise ValueError("heatmap TIFF must use float32 or float64")
        object.__setattr__(self, "path", path)
        object.__setattr__(self, "dimensions", dimensions)
        object.__setattr__(self, "dtype", str(dtype))


@dataclass(frozen=True, slots=True)
class HeatmapOverlay:
    slide_id: str
    overlay_id: str
    quantity: str
    unit: str
    style: HeatmapStyle
    fragments: Sequence[OverlayFragment]
    display_name: str | None = None
    default_opacity: float = 0.7
    initially_visible: bool = False
    _loaded_cache_token: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        for name in ("quantity", "unit"):
            if (
                not isinstance(getattr(self, name), str)
                or not getattr(self, name).strip()
            ):
                raise ValueError(f"heatmap {name} must be a non-empty string")
        if not isinstance(self.style, HeatmapStyle):
            raise ValueError("heatmap style must be a HeatmapStyle")
        _validate_raster_overlay(self, self.fragments)
        if any(not isinstance(f.source, HeatmapRasterSource) for f in self.fragments):
            raise ValueError("heatmap fragments require floating-point raster sources")

    # Shared spatial validation; heatmaps are deliberately not indexed masks.
    validate_slide = IndexedOverlay.validate_slide
    classes = ()

    @property
    def cache_token(self) -> str:
        return self._loaded_cache_token or self._current_cache_token()

    def _current_cache_token(self) -> str:
        fingerprint = [self.slide_id, self.overlay_id, self.style]
        for fragment in self.fragments:
            fingerprint.extend((fragment.geometry, fragment.revision))
            for source in (fragment.source, fragment.coverage):
                if source is not None:
                    fingerprint.extend((str(source.path), file_signature(source.path)))
        return hashlib.sha256(repr(fingerprint).encode()).hexdigest()[:16]

    def public_metadata(self) -> dict[str, object]:
        return {
            "id": self.overlay_id,
            "display_name": self.display_name,
            "encoding": "heatmap",
            "quantity": self.quantity,
            "unit": self.unit,
            "display": self.style.public_metadata(),
            "revision": self.cache_token,
            "default_opacity": self.default_opacity,
            "initially_visible": self.initially_visible,
        }


def load_heatmap_overlay_manifest(
    path: str | Path, *, slide_id_aliases: Mapping[str, str] | None = None
) -> HeatmapOverlay:
    path = Path(path).resolve()
    payload = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(payload, dict)
        or payload.get("schema") != "wsi-patchkit-heatmap/v1"
    ):
        raise ValueError("unsupported heatmap manifest schema")
    if payload.get("encoding") != "heatmap":
        raise ValueError("heatmap encoding must be heatmap")
    if not isinstance(payload.get("fragments"), list):
        raise ValueError("heatmap fragments must be a list")
    fragments = []
    for item in payload["fragments"]:
        if not isinstance(item, dict):
            raise ValueError("heatmap fragments must be objects")
        coverage = item.get("coverage")
        full = item.get("full_coverage")
        if not isinstance(full, bool) or full == (coverage is not None):
            raise ValueError(
                "provide coverage with full_coverage=false or full_coverage=true"
            )
        fragments.append(
            OverlayFragment(
                source=HeatmapRasterSource(
                    _manifest_path(
                        path.parent, item.get("prediction"), name="prediction"
                    )
                ),
                geometry=OverlayGeometry(
                    _pair(item.get("origin_um"), name="origin_um"),
                    _pair(item.get("mpp"), name="mpp"),
                    _pair(item.get("dimensions"), name="dimensions", integer=True),
                ),
                revision=item.get("revision"),
                coverage=None
                if coverage is None
                else BinaryRasterSource(
                    _manifest_path(path.parent, coverage, name="coverage")
                ),
            )
        )
    return HeatmapOverlay(
        slide_id=manifest_slide_id(payload.get("slide_id"), slide_id_aliases),
        overlay_id=payload.get("overlay_id"),
        quantity=payload.get("quantity"),
        unit=payload.get("unit"),
        style=HeatmapStyle.from_payload(payload.get("display")),
        fragments=fragments,
        display_name=payload.get("display_name"),
        default_opacity=payload.get("default_opacity", 0.7),
        initially_visible=payload.get("initially_visible", False),
    )
