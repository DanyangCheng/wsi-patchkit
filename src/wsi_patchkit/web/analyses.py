"""Semantic-agnostic quantitative analysis descriptions delivered by upstream."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import NoReturn

from ..io.tiff import file_signature
from .overlays import _manifest_path
from .registry import SlideSource, manifest_slide_id, valid_public_id

_LOGGER = logging.getLogger(__name__)

ANALYSIS_SCHEMA = "wsi-patchkit-analysis/v1"
MAX_MANIFEST_BYTES = 256 * 1024
MAX_TEXT_FILE_BYTES = 128 * 1024
MAX_TEXT_CHARS = 65_536
MAX_SUMMARY_CHARS = 200
MAX_TITLE_CHARS = 200
MAX_BLOCKS = 50
MAX_LIST_ITEMS = 200
MAX_TABLE_ROWS = 200
MAX_TABLE_COLUMNS = 12
MAX_PROVENANCE_ITEMS = 32
MAX_PROVENANCE_CHARS = 4096

_TEXT_TONES = frozenset({"default", "muted", "warning"})
_BLOCK_TYPES = frozenset({"text", "kv", "table", "list"})


def _reject_non_finite(constant: str) -> NoReturn:
    raise ValueError(f"non-finite JSON constant is unsupported: {constant}")


def _finite_float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("JSON numbers must be finite")
    return result


def _parse_json(raw: str) -> object:
    return json.loads(
        raw, parse_float=_finite_float, parse_constant=_reject_non_finite
    )


def _validate_string(
    value: object,
    *,
    name: str,
    allow_empty: bool = False,
    allow_newlines: bool = True,
    max_length: int,
) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    if allow_newlines:
        normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    else:
        if "\n" in value or "\r" in value:
            raise ValueError(f"{name} must be a single-line string")
        normalized = value
    if any(
        (ord(ch) < 32 and ch not in ("\n", "\t")) or ord(ch) == 127
        for ch in normalized
    ):
        raise ValueError(f"{name} contains unsupported control characters")
    if not allow_empty and not normalized.strip():
        raise ValueError(f"{name} must be non-empty")
    if len(normalized) > max_length:
        raise ValueError(f"{name} exceeds maximum length of {max_length}")
    return normalized


def _optional_title(payload: Mapping[str, object], *, name: str) -> str | None:
    raw = payload.get("title")
    if raw is None:
        return None
    return _validate_string(
        raw, name=name, allow_newlines=False, max_length=MAX_TITLE_CHARS
    )


def _validate_block(raw: object, index: int) -> dict[str, object]:
    if not isinstance(raw, Mapping):
        raise ValueError(f"analysis block {index} must be an object")
    block_type = raw.get("type")
    if not isinstance(block_type, str) or block_type not in _BLOCK_TYPES:
        raise ValueError(f"unsupported analysis block type at index {index}")

    title = _optional_title(raw, name=f"blocks[{index}].title")
    if block_type == "text":
        unknown = set(raw) - {"type", "title", "tone", "text"}
        if unknown:
            raise ValueError(
                f"unexpected fields in text block {index}: {sorted(unknown)}"
            )
        tone = raw.get("tone", "default")
        if not isinstance(tone, str) or tone not in _TEXT_TONES:
            raise ValueError(f"blocks[{index}].tone must be default, muted, or warning")
        text = _validate_string(
            raw.get("text"),
            name=f"blocks[{index}].text",
            max_length=MAX_TEXT_CHARS,
        )
        block: dict[str, object] = {"type": "text", "tone": tone, "text": text}
        if title is not None:
            block["title"] = title
        return block

    if block_type == "kv":
        unknown = set(raw) - {"type", "title", "items"}
        if unknown:
            raise ValueError(
                f"unexpected fields in kv block {index}: {sorted(unknown)}"
            )
        raw_items = raw.get("items")
        if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= MAX_LIST_ITEMS:
            raise ValueError(
                f"blocks[{index}].items must contain 1 to {MAX_LIST_ITEMS} entries"
            )
        items: list[dict[str, str]] = []
        for item_index, entry in enumerate(raw_items):
            if not isinstance(entry, Mapping):
                raise ValueError(
                    f"blocks[{index}].items[{item_index}] must be an object"
                )
            unknown_entry = set(entry) - {"label", "value", "note"}
            if unknown_entry:
                raise ValueError(
                    f"unexpected fields in kv item {index}.{item_index}: "
                    f"{sorted(unknown_entry)}"
                )
            label = _validate_string(
                entry.get("label"),
                name=f"blocks[{index}].items[{item_index}].label",
                allow_newlines=False,
                max_length=200,
            )
            value = _validate_string(
                entry.get("value"),
                name=f"blocks[{index}].items[{item_index}].value",
                max_length=500,
            )
            normalized_item: dict[str, str] = {"label": label, "value": value}
            if entry.get("note") is not None:
                normalized_item["note"] = _validate_string(
                    entry.get("note"),
                    name=f"blocks[{index}].items[{item_index}].note",
                    max_length=500,
                )
            items.append(normalized_item)
        block = {"type": "kv", "items": items}
        if title is not None:
            block["title"] = title
        return block

    if block_type == "table":
        unknown = set(raw) - {"type", "title", "columns", "rows"}
        if unknown:
            raise ValueError(
                f"unexpected fields in table block {index}: {sorted(unknown)}"
            )
        raw_columns = raw.get("columns")
        if (
            not isinstance(raw_columns, list)
            or not 1 <= len(raw_columns) <= MAX_TABLE_COLUMNS
        ):
            raise ValueError(
                f"blocks[{index}].columns must contain 1 to {MAX_TABLE_COLUMNS} headers"
            )
        columns = [
            _validate_string(
                col,
                name=f"blocks[{index}].columns[{col_index}]",
                allow_newlines=False,
                max_length=120,
            )
            for col_index, col in enumerate(raw_columns)
        ]
        raw_rows = raw.get("rows")
        if not isinstance(raw_rows, list) or len(raw_rows) > MAX_TABLE_ROWS:
            raise ValueError(
                f"blocks[{index}].rows must contain at most {MAX_TABLE_ROWS} rows"
            )
        rows: list[list[str]] = []
        for row_index, raw_row in enumerate(raw_rows):
            if not isinstance(raw_row, list) or len(raw_row) != len(columns):
                raise ValueError(
                    f"blocks[{index}].rows[{row_index}] must match column count"
                )
            rows.append(
                [
                    _validate_string(
                        cell,
                        name=f"blocks[{index}].rows[{row_index}][{col_index}]",
                        allow_empty=True,
                        max_length=500,
                    )
                    for col_index, cell in enumerate(raw_row)
                ]
            )
        block = {"type": "table", "columns": columns, "rows": rows}
        if title is not None:
            block["title"] = title
        return block

    # block_type == "list"
    unknown = set(raw) - {"type", "title", "items"}
    if unknown:
        raise ValueError(f"unexpected fields in list block {index}: {sorted(unknown)}")
    raw_items = raw.get("items")
    if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= MAX_LIST_ITEMS:
        raise ValueError(
            f"blocks[{index}].items must contain 1 to {MAX_LIST_ITEMS} entries"
        )
    list_items = [
        _validate_string(
            entry,
            name=f"blocks[{index}].items[{item_index}]",
            max_length=1000,
        )
        for item_index, entry in enumerate(raw_items)
    ]
    block = {"type": "list", "items": list_items}
    if title is not None:
        block["title"] = title
    return block


def _block_char_count(block: Mapping[str, object]) -> int:
    total = len(str(block.get("title", "")))
    block_type = block["type"]
    if block_type == "text":
        return total + len(str(block["text"]))
    if block_type == "kv":
        for item in block["items"]:  # type: ignore[attr-defined]
            total += len(item["label"]) + len(item["value"]) + len(item.get("note", ""))
        return total
    if block_type == "table":
        for col in block["columns"]:  # type: ignore[attr-defined]
            total += len(col)
        for row in block["rows"]:  # type: ignore[attr-defined]
            total += sum(len(cell) for cell in row)
        return total
    for item in block["items"]:  # type: ignore[attr-defined]
        total += len(item)
    return total


def _copy_block(block: Mapping[str, object]) -> dict[str, object]:
    block_type = block["type"]
    copied: dict[str, object] = {"type": block_type}
    if "title" in block:
        copied["title"] = block["title"]
    if block_type == "text":
        copied["tone"] = block["tone"]
        copied["text"] = block["text"]
    elif block_type == "kv":
        copied["items"] = [dict(item) for item in block["items"]]  # type: ignore[attr-defined]
    elif block_type == "table":
        copied["columns"] = list(block["columns"])  # type: ignore[arg-type]
        copied["rows"] = [list(row) for row in block["rows"]]  # type: ignore[attr-defined]
    else:
        copied["items"] = list(block["items"])  # type: ignore[arg-type]
    return copied


def _validate_provenance(raw: object) -> dict[str, str] | str | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        return _validate_string(
            raw, name="provenance", allow_newlines=True, max_length=1000
        )
    if not isinstance(raw, Mapping):
        raise ValueError("provenance must be an object or string")
    if not 1 <= len(raw) <= MAX_PROVENANCE_ITEMS:
        raise ValueError(
            f"provenance must contain 1 to {MAX_PROVENANCE_ITEMS} entries"
        )
    formatted: dict[str, str] = {}
    total_chars = 0
    for key, value in raw.items():
        clean_key = _validate_string(
            key, name="provenance key", allow_newlines=False, max_length=100
        )
        if isinstance(value, str):
            clean_value = _validate_string(
                value,
                name=f"provenance[{clean_key!r}]",
                allow_empty=True,
                allow_newlines=True,
                max_length=1000,
            )
        elif isinstance(value, bool):
            clean_value = "true" if value else "false"
        elif isinstance(value, (int, float)):
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError(f"provenance[{clean_key!r}] must be finite")
            clean_value = str(value)
        elif value is None:
            clean_value = "null"
        elif isinstance(value, (list, Mapping)):
            clean_value = _validate_string(
                json.dumps(
                    value,
                    ensure_ascii=False,
                    allow_nan=False,
                    separators=(", ", ": "),
                ),
                name=f"provenance[{clean_key!r}]",
                allow_empty=True,
                allow_newlines=True,
                max_length=MAX_PROVENANCE_CHARS,
            )
        else:
            raise ValueError(
                f"provenance[{clean_key!r}] has unsupported type"
            )
        formatted[clean_key] = clean_value
        total_chars += len(clean_key) + len(clean_value)
        if total_chars > MAX_PROVENANCE_CHARS:
            raise ValueError(
                f"provenance exceeds maximum length of {MAX_PROVENANCE_CHARS}"
            )
    return formatted


@dataclass(frozen=True, slots=True)
class SlideAnalysis:
    """Validated, semantic-agnostic quantitative analysis attached to one slide."""

    slide_id: str
    analysis_id: str
    revision: str
    blocks: Sequence[Mapping[str, object]]
    display_name: str | None = None
    summary: str | None = None
    overlay_id: str | None = None
    order: int = 0
    initially_expanded: bool = True
    provenance: Mapping[str, str] | str | None = None
    cache_token: str = field(init=False)

    def __post_init__(self) -> None:
        valid_public_id(self.slide_id, name="slide ID")
        valid_public_id(self.analysis_id, name="analysis ID")
        revision = _validate_string(
            self.revision, name="revision", allow_newlines=False, max_length=200
        )
        display_name = (
            self.analysis_id if self.display_name is None else self.display_name
        )
        display_name = _validate_string(
            display_name,
            name="display_name",
            allow_newlines=False,
            max_length=MAX_TITLE_CHARS,
        )
        summary = (
            None
            if self.summary is None
            else _validate_string(
                self.summary,
                name="summary",
                allow_newlines=False,
                max_length=MAX_SUMMARY_CHARS,
            )
        )
        overlay_id = (
            None
            if self.overlay_id is None
            else valid_public_id(self.overlay_id, name="overlay ID")
        )
        if isinstance(self.order, bool) or not isinstance(self.order, int):
            raise ValueError("order must be an integer")
        if not isinstance(self.initially_expanded, bool):
            raise ValueError("initially_expanded must be a boolean")
        if not isinstance(self.blocks, Sequence) or isinstance(
            self.blocks, (str, bytes)
        ):
            raise ValueError("blocks must be a sequence")
        blocks = tuple(
            _validate_block(block, idx) for idx, block in enumerate(self.blocks)
        )
        if not 1 <= len(blocks) <= MAX_BLOCKS:
            raise ValueError(f"analysis must contain 1 to {MAX_BLOCKS} blocks")
        if sum(_block_char_count(block) for block in blocks) > MAX_TEXT_CHARS:
            raise ValueError(
                f"analysis text exceeds maximum total length of {MAX_TEXT_CHARS}"
            )
        provenance = _validate_provenance(self.provenance)
        if isinstance(provenance, dict):
            provenance_value: Mapping[str, str] | str | None = MappingProxyType(
                provenance
            )
        else:
            provenance_value = provenance

        object.__setattr__(self, "revision", revision)
        object.__setattr__(self, "display_name", display_name)
        object.__setattr__(self, "summary", summary)
        object.__setattr__(self, "overlay_id", overlay_id)
        object.__setattr__(self, "blocks", blocks)
        object.__setattr__(self, "provenance", provenance_value)

        canonical = json.dumps(
            self._canonical_payload(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        token = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
        object.__setattr__(self, "cache_token", token)

    def _canonical_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "slide_id": self.slide_id,
            "id": self.analysis_id,
            "display_name": self.display_name,
            "revision": self.revision,
            "order": self.order,
            "initially_expanded": self.initially_expanded,
            "blocks": [_copy_block(block) for block in self.blocks],
        }
        if self.summary is not None:
            payload["summary"] = self.summary
        if self.overlay_id is not None:
            payload["overlay_id"] = self.overlay_id
        if self.provenance is not None:
            payload["provenance"] = (
                dict(self.provenance)
                if isinstance(self.provenance, Mapping)
                else self.provenance
            )
        return payload

    def public_metadata(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "id": self.analysis_id,
            "display_name": self.display_name,
            "revision": self.revision,
            "cache_token": self.cache_token,
            "order": self.order,
            "initially_expanded": self.initially_expanded,
            "blocks": [_copy_block(block) for block in self.blocks],
        }
        if self.summary is not None:
            payload["summary"] = self.summary
        if self.overlay_id is not None:
            payload["overlay_id"] = self.overlay_id
        if self.provenance is not None:
            payload["provenance"] = (
                dict(self.provenance)
                if isinstance(self.provenance, Mapping)
                else self.provenance
            )
        return payload


def load_analysis_manifest(
    path: str | Path, *, slide_id_aliases: Mapping[str, str] | None = None
) -> SlideAnalysis:
    """Load and validate a ``wsi-patchkit-analysis/v1`` JSON manifest."""
    manifest_path = Path(path).resolve()
    if not manifest_path.is_file():
        raise FileNotFoundError(manifest_path)
    if manifest_path.stat().st_size > MAX_MANIFEST_BYTES:
        raise ValueError(
            f"analysis manifest exceeds {MAX_MANIFEST_BYTES} bytes: {manifest_path}"
        )
    try:
        payload = _parse_json(manifest_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise ValueError(f"invalid analysis manifest JSON: {manifest_path}") from error
    if not isinstance(payload, dict):
        raise ValueError("analysis manifest must be a JSON object")
    if payload.get("schema") != ANALYSIS_SCHEMA:
        raise ValueError("unsupported analysis manifest schema")

    slide_id = manifest_slide_id(payload.get("slide_id"), slide_id_aliases)
    analysis_id = valid_public_id(payload.get("analysis_id"), name="analysis ID")

    has_text = "text" in payload and payload.get("text") is not None
    has_text_file = "text_file" in payload and payload.get("text_file") is not None
    if has_text and has_text_file:
        raise ValueError("provide text or text_file, not both")

    blocks: list[object] = []
    if has_text:
        blocks.append({"type": "text", "tone": "default", "text": payload.get("text")})
    elif has_text_file:
        text_path = _manifest_path(
            manifest_path.parent, payload.get("text_file"), name="analysis text_file"
        )
        if not text_path.is_file():
            raise FileNotFoundError(text_path)
        if text_path.stat().st_size > MAX_TEXT_FILE_BYTES:
            raise ValueError(
                f"analysis text_file exceeds {MAX_TEXT_FILE_BYTES} bytes: {text_path}"
            )
        try:
            content = text_path.read_text(encoding="utf-8")
        except UnicodeDecodeError as error:
            raise ValueError(
                f"analysis text_file must be valid UTF-8: {text_path}"
            ) from error
        blocks.append({"type": "text", "tone": "default", "text": content})

    raw_blocks = payload.get("blocks")
    if raw_blocks is not None:
        if not isinstance(raw_blocks, list):
            raise ValueError("analysis manifest blocks must be a list")
        blocks.extend(raw_blocks)

    if not blocks:
        raise ValueError(
            "analysis manifest must provide text, text_file, or at least one block"
        )

    return SlideAnalysis(
        slide_id=slide_id,
        analysis_id=analysis_id,
        revision=payload.get("revision"),  # type: ignore[arg-type]
        blocks=blocks,  # type: ignore[arg-type]
        display_name=payload.get("display_name"),  # type: ignore[arg-type]
        summary=payload.get("summary"),  # type: ignore[arg-type]
        overlay_id=payload.get("overlay_id"),  # type: ignore[arg-type]
        order=payload.get("order", 0),  # type: ignore[arg-type]
        initially_expanded=payload.get("initially_expanded", True),  # type: ignore[arg-type]
        provenance=payload.get("provenance"),  # type: ignore[arg-type]
    )


class AnalysisRegistry:
    """Registered quantitative analyses grouped by slide and analysis ID."""

    def __init__(
        self,
        analyses: Mapping[str, Mapping[str, SlideAnalysis | str | Path]] | None,
        *,
        slide_ids: Sequence[str],
        manifest_slide_id_aliases: Mapping[str, str] | None = None,
    ) -> None:
        registered_slides = set(slide_ids)
        aliases = dict(manifest_slide_id_aliases or {})
        sources: dict[str, dict[str, SlideAnalysis]] = {}
        for slide_id, slide_analyses in (analyses or {}).items():
            if slide_id not in registered_slides:
                raise ValueError(f"analysis references unknown slide {slide_id!r}")
            current: dict[str, SlideAnalysis] = {}
            for analysis_id, value in slide_analyses.items():
                analysis = (
                    load_analysis_manifest(value, slide_id_aliases=aliases)
                    if isinstance(value, (str, Path))
                    else value
                )
                resolved_slide_id = aliases.get(analysis.slide_id, analysis.slide_id)
                if resolved_slide_id != slide_id or analysis.analysis_id != analysis_id:
                    raise ValueError("analysis registry keys must match manifest IDs")
                current[analysis_id] = analysis
            sources[slide_id] = self._ordered(current)
        self._static_sources = sources
        self._sources = sources

    @staticmethod
    def _ordered(items: Mapping[str, SlideAnalysis]) -> dict[str, SlideAnalysis]:
        return dict(
            sorted(
                items.items(),
                key=lambda pair: (
                    pair[1].order,
                    (pair[1].display_name or pair[0]).casefold(),
                    pair[0],
                ),
            )
        )

    def replace_discovered(
        self, analyses: Mapping[str, Mapping[str, SlideAnalysis]]
    ) -> bool:
        sources = {key: dict(value) for key, value in self._static_sources.items()}
        for slide_id, records in analyses.items():
            merged = dict(sources.get(slide_id, {}))
            merged.update(records)
            sources[slide_id] = self._ordered(merged)
        if sources == self._sources:
            return False
        self._sources = sources
        return True

    def for_slide(self, slide_id: str) -> Mapping[str, SlideAnalysis]:
        return MappingProxyType(self._sources.get(slide_id, {}))

    def get(self, slide_id: str, analysis_id: str) -> SlideAnalysis:
        return self._sources[slide_id][analysis_id]

    def __iter__(self) -> Iterator[tuple[str, SlideAnalysis]]:
        for slide_id, analyses in self._sources.items():
            for analysis in analyses.values():
                yield slide_id, analysis


@dataclass
class _AnalysisManifest:
    signature: tuple[int, ...]
    slide_id: str
    analysis_id: str
    assets: tuple[Path, ...]


def _read_analysis_manifest(
    path: Path,
    signature: tuple[int, ...],
    aliases: Mapping[str, str],
    *,
    allow_other_schema: bool,
) -> _AnalysisManifest | None:
    path = path.resolve()
    if path.stat().st_size > MAX_MANIFEST_BYTES:
        raise ValueError(f"analysis manifest exceeds {MAX_MANIFEST_BYTES} bytes")
    payload = _parse_json(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("analysis manifest must be a JSON object")
    if payload.get("schema") != ANALYSIS_SCHEMA:
        if allow_other_schema:
            return None
        raise ValueError("unsupported analysis manifest schema")
    slide_id = manifest_slide_id(payload.get("slide_id"), aliases)
    analysis_id = valid_public_id(payload.get("analysis_id"), name="analysis ID")
    assets: list[Path] = []
    text_file = payload.get("text_file")
    if text_file is not None:
        assets.append(
            _manifest_path(path.parent, text_file, name="analysis text_file")
        )
    return _AnalysisManifest(signature, slide_id, analysis_id, tuple(assets))


class AnalysisDirectoryScanner:
    """Reuse unchanged analyses and keep the last valid revision on write errors."""

    def __init__(
        self, paths: Sequence[str | Path], roots: Sequence[str | Path]
    ) -> None:
        self.paths = tuple(Path(path).expanduser().absolute() for path in paths)
        self.roots = tuple(Path(path).expanduser().absolute() for path in roots)
        self._manifests: dict[
            Path, tuple[tuple[int, ...], _AnalysisManifest | None]
        ] = {}
        self._loaded: dict[Path, tuple[tuple, SlideAnalysis]] = {}
        self._errors: dict[Path, str] = {}
        self._aliases: dict[str, str] = {}

    def scan(
        self,
        slides: Mapping[str, SlideSource],
        *,
        aliases: Mapping[str, str],
        reserved: set[tuple[str, str]],
        validate: Callable[[SlideSource, SlideAnalysis], None] | None = None,
        initial: bool = False,
    ) -> dict[str, dict[str, SlideAnalysis]]:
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

        explicit_set = set(self.paths)
        paths = [path for path in self.paths if initial or path.exists()]
        for root in self.roots:
            if initial and not root.is_dir():
                raise NotADirectoryError(root)
            paths.extend(sorted(root.rglob("analysis.json")))
        path_set = set(paths)
        loaded = {
            path: entry
            for path, entry in self._loaded.items()
            if path in path_set and entry[1].slide_id in slides
        }
        owners = {
            (item.slide_id, item.analysis_id): path
            for path, (_, item) in loaded.items()
        }

        for path in dict.fromkeys(paths):
            previous = loaded.get(path)
            is_explicit = path in explicit_set
            try:
                signature = file_signature(path)
                cached = self._manifests.get(path)
                if cached is None or cached[0] != signature:
                    manifest = _read_analysis_manifest(
                        path,
                        signature,
                        self._aliases,
                        allow_other_schema=is_explicit,
                    )
                    self._manifests[path] = (signature, manifest)
                else:
                    manifest = cached[1]
                if manifest is None:
                    if previous is not None:
                        old = previous[1]
                        owners.pop((old.slide_id, old.analysis_id), None)
                        del loaded[path]
                    self._errors.pop(path, None)
                    continue
                key = (manifest.slide_id, manifest.analysis_id)
                if manifest.slide_id not in slides:
                    if initial and is_explicit:
                        raise ValueError(
                            f"analysis references unknown slide {manifest.slide_id!r}"
                        )
                    if previous is not None:
                        old = previous[1]
                        owners.pop((old.slide_id, old.analysis_id), None)
                        del loaded[path]
                    continue
                if key in reserved or owners.get(key, path) != path:
                    raise ValueError(
                        f"duplicate analysis {key[1]!r} for slide {key[0]!r}"
                    )
                assets = tuple(file_signature(asset) for asset in manifest.assets)
                version = (key, signature, assets, slides[manifest.slide_id])
                if previous is not None and previous[0] == version:
                    self._errors.pop(path, None)
                    continue
                analysis = load_analysis_manifest(path, slide_id_aliases=self._aliases)
                if validate is not None:
                    validate(slides[manifest.slide_id], analysis)
                if (
                    file_signature(path) != signature
                    or tuple(file_signature(asset) for asset in manifest.assets)
                    != assets
                ):
                    raise ValueError("files changed during analysis load")
                loaded[path] = (version, analysis)
                owners[key] = path
                if previous is not None:
                    old = previous[1]
                    old_key = (old.slide_id, old.analysis_id)
                    if old_key != key:
                        owners.pop(old_key, None)
                self._errors.pop(path, None)
            except (
                OSError,
                RuntimeError,
                ValueError,
                TypeError,
                OverflowError,
                sqlite3.Error,
            ) as error:
                if initial:
                    raise
                message = str(error)
                if self._errors.get(path) != message:
                    _LOGGER.warning("Unable to reload analysis %s: %s", path, message)
                    self._errors[path] = message

        self._manifests = {
            path: entry for path, entry in self._manifests.items() if path in path_set
        }
        self._errors = {
            path: error for path, error in self._errors.items() if path in path_set
        }
        self._loaded = loaded
        analyses: dict[str, dict[str, SlideAnalysis]] = {}
        for _, analysis in loaded.values():
            analyses.setdefault(analysis.slide_id, {})[analysis.analysis_id] = analysis
        return analyses
