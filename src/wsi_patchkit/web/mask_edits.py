"""Validation for revision-bound, level-0 mask edit histories."""

from __future__ import annotations

import hashlib
import json
import re

from fastapi import HTTPException, Request

from .overlays import IndexedOverlay

_BODY_LIMIT = 4 * 1024 * 1024
_EDIT_ID = re.compile(r"[0-9a-f]{32}")
_VERSION = re.compile(r"[0-9a-f]{64}")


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
