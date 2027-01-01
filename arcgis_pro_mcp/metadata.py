"""Metadata read/write and data quality tools."""
from __future__ import annotations

from contextlib import suppress
from typing import Any

from arcgis_pro_mcp.paths import require_allow_write, validate_input_path_optional

_MIN_METADATA_TEXT_CHARS = 100
_MAX_METADATA_TEXT_CHARS = 65536


def _clamp_text_chars(max_text_chars: int) -> int:
    return max(_MIN_METADATA_TEXT_CHARS, min(int(max_text_chars), _MAX_METADATA_TEXT_CHARS))


def get_metadata(
    arcpy: Any,
    dataset_path: str,
    include_thumbnail: bool=False,
    max_text_chars: int=4000,
) -> dict[str, Any]:
    p = validate_input_path_optional(dataset_path, 'dataset_path')
    text_limit = _clamp_text_chars(max_text_chars)
    md = arcpy.metadata.Metadata(p)
    out: dict[str, Any] = {}
    truncated_fields: list[str] = []
    for attr in ('title', 'tags', 'summary', 'description', 'credits', 'accessConstraints', 'isReadOnly'):
        try:
            v = getattr(md, attr, None)
            if v is not None:
                if isinstance(v, str) and len(v) > text_limit:
                    out[attr] = v[:text_limit]
                    truncated_fields.append(attr)
                else:
                    out[attr] = v
        except Exception:
            pass
    thumbnail_uri: str | None = None
    with suppress(Exception):
        raw_thumb = md.thumbnailUri
        if raw_thumb is not None:
            thumbnail_uri = str(raw_thumb)
    out['has_thumbnail'] = bool(thumbnail_uri)
    out['thumbnail_length'] = len(thumbnail_uri) if thumbnail_uri else 0
    if include_thumbnail and thumbnail_uri is not None:
        out['thumbnailUri'] = thumbnail_uri
    out['truncated_fields'] = truncated_fields
    out['truncated'] = bool(truncated_fields)
    return out

def set_metadata(arcpy: Any, dataset_path: str, title: str='', tags: str='', summary: str='', description: str='', credits: str='', access_constraints: str='') -> None:
    require_allow_write()
    p = validate_input_path_optional(dataset_path, 'dataset_path')
    md = arcpy.metadata.Metadata(p)
    if md.isReadOnly:
        raise RuntimeError('元数据为只读，无法修改')
    if title:
        md.title = title
    if tags:
        md.tags = tags
    if summary:
        md.summary = summary
    if description:
        md.description = description
    if credits:
        md.credits = credits
    if access_constraints:
        md.accessConstraints = access_constraints
    md.save()

def validate_topology(arcpy: Any, in_topology: str) -> None:
    require_allow_write()
    p = validate_input_path_optional(in_topology, 'in_topology')
    arcpy.management.ValidateTopology(p)
