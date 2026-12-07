"""Discover and reload file-backed overlays without blocking the viewer."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from tifffile import TiffFileError

from ..io.tiff import file_signature
from .analyses import ANALYSIS_SCHEMA
from .detections import DetectionOverlay
from .heatmaps import HeatmapOverlay
from .overlays import IndexedOverlay, _manifest_path, load_overlay_manifest
from .registry import SlideSource, manifest_slide_id, valid_public_id

_LOGGER = logging.getLogger(__name__)
Overlay = IndexedOverlay | HeatmapOverlay | DetectionOverlay


@dataclass
class _Manifest:
    signature: tuple[int, ...]
    slide_id: str
    overlay_id: str
    assets: tuple[Path, ...]


def _read_manifest(
    path: Path, signature: tuple[int, ...], aliases: Mapping[str, str]
) -> _Manifest | None:
    path = path.resolve()
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("overlay manifest must be a JSON object")
    if payload.get("schema") == ANALYSIS_SCHEMA:
        return None
    slide_id = manifest_slide_id(payload.get("slide_id"), aliases)
    overlay_id = valid_public_id(payload.get("overlay_id"), name="overlay ID")
    if payload.get("schema") == "wsi-patchkit-detection/v1":
        objects = payload.get("objects")
        coverage = payload.get("coverage")
        values = [objects.get("path")] if isinstance(objects, dict) else []
        if isinstance(coverage, dict) and coverage.get("type") == "raster":
            values.append(coverage.get("path"))
    else:
        fragments = payload.get("fragments")
        values = (
            [
                item[key]
                for item in fragments
                if isinstance(item, dict)
                for key in ("prediction", "coverage")
                if item.get(key) is not None
            ]
            if isinstance(fragments, list)
            else []
        )
    assets = []
    for value in values:
        _manifest_path(path.parent, value, name="overlay asset")
        assets.append(path.parent / value)
    return _Manifest(signature, slide_id, overlay_id, tuple(assets))


class OverlayDirectoryScanner:
    """Reuse unchanged overlays and keep the last valid revision on write errors."""

    def __init__(
        self, paths: Sequence[str | Path], roots: Sequence[str | Path]
    ) -> None:
        self.paths = tuple(Path(path).expanduser().absolute() for path in paths)
        self.roots = tuple(Path(path).expanduser().absolute() for path in roots)
        self._manifests: dict[Path, tuple[tuple[int, ...], _Manifest | None]] = {}
        self._loaded: dict[Path, tuple[tuple, Overlay]] = {}
        self._errors: dict[Path, str] = {}
        self._aliases: dict[str, str] = {}

    def scan(
        self,
        slides: Mapping[str, SlideSource],
        *,
        aliases: Mapping[str, str],
        reserved: set[tuple[str, str]],
        validate: Callable[[SlideSource, Overlay], None] | None = None,
        initial: bool = False,
    ) -> dict[str, dict[str, Overlay]]:
        stems = Counter(Path(source.path).stem for source in slides.values())
        current_aliases = {
            Path(source.path).stem: slide_id
            for slide_id, source in slides.items()
            if stems[Path(source.path).stem] == 1
        }
        current_aliases.update(aliases)
        for slide_id in slides:
            current_aliases.pop(slide_id, None)
        if current_aliases != self._aliases:
            self._manifests.clear()
            self._aliases = current_aliases

        paths = [path for path in self.paths if initial or path.exists()]
        for root in self.roots:
            if initial and not root.is_dir():
                raise NotADirectoryError(root)
            paths.extend(sorted(root.rglob("prediction.json")))
        path_set = set(paths)
        loaded = {
            path: entry
            for path, entry in self._loaded.items()
            if path in path_set and entry[1].slide_id in slides
        }
        # Keep an existing registration if a second file claims its ID.
        owners = {
            (item.slide_id, item.overlay_id): path for path, (_, item) in loaded.items()
        }
        for path in dict.fromkeys(paths):
            previous = loaded.get(path)
            try:
                signature = file_signature(path)
                cached = self._manifests.get(path)
                if cached is None or cached[0] != signature:
                    manifest = _read_manifest(path, signature, self._aliases)
                    self._manifests[path] = (signature, manifest)
                else:
                    manifest = cached[1]
                if manifest is None:
                    if previous is not None:
                        old = previous[1]
                        owners.pop((old.slide_id, old.overlay_id), None)
                        del loaded[path]
                    self._errors.pop(path, None)
                    continue
                key = (manifest.slide_id, manifest.overlay_id)
                if manifest.slide_id not in slides:
                    if initial and path in self.paths:
                        raise ValueError(
                            f"overlay references unknown slide {manifest.slide_id!r}"
                        )
                    if previous is not None:
                        old = previous[1]
                        owners.pop((old.slide_id, old.overlay_id))
                        del loaded[path]
                    continue
                if key in reserved or owners.get(key, path) != path:
                    raise ValueError(
                        f"duplicate overlay {key[1]!r} for slide {key[0]!r}"
                    )
                assets = tuple(file_signature(asset) for asset in manifest.assets)
                version = (key, signature, assets, slides[manifest.slide_id])
                if previous is not None and previous[0] == version:
                    self._errors.pop(path, None)
                    continue
                overlay = load_overlay_manifest(path, slide_id_aliases=self._aliases)
                if isinstance(overlay, (IndexedOverlay, HeatmapOverlay)):
                    overlay = replace(overlay, _loaded_cache_token=overlay.cache_token)
                if validate is not None:
                    validate(slides[manifest.slide_id], overlay)
                if (
                    file_signature(path) != signature
                    or tuple(file_signature(asset) for asset in manifest.assets)
                    != assets
                ):
                    raise ValueError("files changed during overlay load")
                loaded[path] = (version, overlay)
                owners[key] = path
                if previous is not None:
                    old = previous[1]
                    old_key = (old.slide_id, old.overlay_id)
                    if old_key != key:
                        owners.pop(old_key)
                self._errors.pop(path, None)
            except (
                ImportError,
                OSError,
                RuntimeError,
                ValueError,
                TypeError,
                OverflowError,
                TiffFileError,
                sqlite3.Error,
            ) as error:
                if initial:
                    raise
                message = str(error)
                if self._errors.get(path) != message:
                    _LOGGER.warning("Unable to reload overlay %s: %s", path, message)
                    self._errors[path] = message

        self._manifests = {
            path: entry for path, entry in self._manifests.items() if path in path_set
        }
        self._errors = {
            path: error for path, error in self._errors.items() if path in path_set
        }
        self._loaded = loaded
        overlays: dict[str, dict[str, Overlay]] = {}
        for _, overlay in loaded.values():
            overlays.setdefault(overlay.slide_id, {})[overlay.overlay_id] = overlay
        return overlays
