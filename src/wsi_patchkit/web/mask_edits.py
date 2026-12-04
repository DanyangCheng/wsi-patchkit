"""Validate and rasterize revision-bound, level-0 mask edit histories."""

from __future__ import annotations

import hashlib
import json
import re
from itertools import pairwise

import numpy as np
from fastapi import HTTPException, Request

from .overlays import IndexedOverlay, pixel_centres

_BODY_LIMIT = 4 * 1024 * 1024
_EDIT_ID = re.compile(r"[0-9a-f]{32}")
_VERSION = re.compile(r"[0-9a-f]{64}")


def mask_edit_key(slide_id: str, overlay_id: str, revision: str) -> str:
    return json.dumps([slide_id, overlay_id, revision])


async def read_mask_edit(request: Request) -> dict:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _BODY_LIMIT:
            raise HTTPException(413, "mask edit is too large")
        body.extend(chunk)
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError) as error:
        raise HTTPException(400, "invalid mask edit JSON") from error
    if not isinstance(payload, dict):
        raise HTTPException(400, "mask edit must be an object")
    return payload


def validate_mask_edit(
    payload: dict, overlay: IndexedOverlay, dimensions: tuple[int, int]
) -> tuple[str | None, dict]:
    if payload.keys() != {"version", "schema_version", "cursor", "operations"}:
        raise ValueError("expected version, schema_version, cursor and operations")
    version = payload["version"]
    if version is not None and (
        not isinstance(version, str) or not _VERSION.fullmatch(version)
    ):
        raise ValueError("invalid mask edit version")
    schema = payload["schema_version"]
    if type(schema) is not int or schema != 1:
        raise ValueError("unsupported mask edit schema")
    operations, cursor = payload["operations"], payload["cursor"]
    if not isinstance(operations, list) or len(operations) > 10_000:
        raise ValueError("mask edit must contain at most 10000 operations")
    if type(cursor) is not int or not 0 <= cursor <= len(operations):
        raise ValueError("invalid mask edit cursor")

    class_ids = {item.id for item in overlay.classes}
    seen_ids: set[str] = set()
    polygons: set[str] = set()
    width, height = dimensions
    for operation in operations:
        if not isinstance(operation, dict):
            raise ValueError("invalid mask edit operation")
        edit_id, kind = operation.get("id"), operation.get("type")
        if not isinstance(edit_id, str) or not _EDIT_ID.fullmatch(edit_id):
            raise ValueError("invalid mask operation ID")
        if edit_id in seen_ids and not (kind == "polygon" and edit_id in polygons):
            raise ValueError("duplicate mask operation ID")
        seen_ids.add(edit_id)
        if kind == "delete_polygon":
            target = operation.get("polygon_id")
            if (
                operation.keys() != {"id", "type", "polygon_id"}
                or not isinstance(target, str)
                or target not in polygons
            ):
                raise ValueError("mask edit deletes an unknown polygon")
            polygons.remove(target)
            continue

        fields = {"id", "type", "class_id", "points"}
        if kind == "polygon":
            minimum_points = 3
            polygons.add(edit_id)
        elif kind == "brush_stroke":
            fields.update(("mode", "radius_px"))
            minimum_points = 1
            if operation.get("mode") not in ("paint", "erase", "restore_prediction"):
                raise ValueError("invalid mask brush mode")
            radius = operation.get("radius_px")
            if type(radius) is not int or not 1 <= radius <= 512:
                raise ValueError("invalid mask brush radius")
        else:
            raise ValueError("unknown mask operation")
        if operation.keys() != fields:
            raise ValueError("invalid mask operation fields")
        class_id, points = operation["class_id"], operation["points"]
        if type(class_id) is not int or class_id not in class_ids:
            raise ValueError("unknown mask class ID")
        if not isinstance(points, list) or len(points) < minimum_points:
            raise ValueError("invalid mask operation points")
        for point in points:
            if (
                not isinstance(point, list)
                or len(point) != 2
                or any(type(value) not in (int, float) for value in point)
                or not (0 <= point[0] <= width and 0 <= point[1] <= height)
            ):
                raise ValueError("mask operation point is outside the slide")

    edit = {"schema_version": schema, "cursor": cursor, "operations": operations}
    canonical = json.dumps(edit, sort_keys=True, separators=(",", ":"))
    edit["version"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return version, edit


def _paint_polygon(indices, coverage, x, y, operation):
    points = np.asarray(operation["points"], dtype=np.float64)
    if points[:, 0].min() > x[-1] or points[:, 0].max() <= x[0]:
        return
    ends = np.roll(points, -1, axis=0)
    nonhorizontal = points[:, 1] != ends[:, 1]
    ax, ay = points[nonhorizontal].T
    bx, by = ends[nonhorizontal].T
    dx, dy = bx - ax, by - ay
    first, last = y.searchsorted([points[:, 1].min(), points[:, 1].max()])
    # Crossing pairs implement the same even-odd fill as the editor's polygons.
    for row in range(first, last):
        height = y[row]
        crosses = (ay > height) != (by > height)
        fractions = (height - ay[crosses]) / dy[crosses]
        intersections = ax[crosses] + fractions * dx[crosses]
        columns = x.searchsorted(np.sort(intersections))
        for left, right in zip(columns[::2], columns[1::2], strict=True):
            indices[row, left:right] = operation["class_id"]
            coverage[row, left:right] = True


def _brush_pixels(x, y, points, radius):
    # The union of round-ended segments also produces the round joins between them.
    segments = pairwise(points) if len(points) > 1 else [(points[0], points[0])]
    for (ax, ay), (bx, by) in segments:
        left = x.searchsorted(min(ax, bx) - radius)
        right = x.searchsorted(max(ax, bx) + radius, side="right")
        top = y.searchsorted(min(ay, by) - radius)
        bottom = y.searchsorted(max(ay, by) + radius, side="right")
        if left == right or top == bottom:
            continue
        dx, dy = bx - ax, by - ay
        length_squared = dx * dx + dy * dy
        x_offset = x[None, left:right] - ax
        # Bound temporary distance arrays even for long segments across a large crop.
        batch_rows = max(1, 262_144 // (right - left))
        for first in range(top, bottom, batch_rows):
            last = min(first + batch_rows, bottom)
            y_offset = y[first:last, None] - ay
            if length_squared:
                fraction = np.clip(
                    (x_offset * dx + y_offset * dy) / length_squared, 0, 1
                )
                distance = (x_offset - fraction * dx) ** 2 + (
                    y_offset - fraction * dy
                ) ** 2
            else:
                distance = x_offset**2 + y_offset**2
            yield (slice(first, last), slice(left, right)), distance <= radius**2


def apply_mask_edit(indices, coverage, region, edit):
    """Replay the saved cursor on the crop's level-0 output pixel centres."""
    operations = {}
    for operation in edit["operations"][: edit["cursor"]]:
        if operation["type"] == "delete_polygon":
            del operations[operation["polygon_id"]]
        else:
            # Replacing a polygon retains its original position in draw order.
            operations[operation["id"]] = operation
    if not operations:
        return indices, coverage

    height, width = indices.shape
    x = pixel_centres(region[0], region[2], width)
    y = pixel_centres(region[1], region[3], height)
    prediction, prediction_coverage = indices, coverage
    if any(op.get("mode") == "restore_prediction" for op in operations.values()):
        indices, coverage = indices.copy(), coverage.copy()
    for operation in operations.values():
        if operation["type"] == "polygon":
            _paint_polygon(indices, coverage, x, y, operation)
            continue
        class_id, mode = operation["class_id"], operation["mode"]
        for region_slice, painted in _brush_pixels(
            x, y, operation["points"], operation["radius_px"]
        ):
            values = indices[region_slice]
            valid = coverage[region_slice]
            if mode == "restore_prediction":
                values[painted] = prediction[region_slice][painted]
                valid[painted] = prediction_coverage[region_slice][painted]
            elif mode == "erase":
                erased = painted & valid & (values == class_id)
                values[erased] = 0
                valid[erased] = False
            else:
                values[painted] = class_id
                valid[painted] = True
    return indices, coverage
