"""Read-only workspace listing helpers for common workspace enumeration tasks."""
from __future__ import annotations

import fnmatch
import re
from contextlib import contextmanager
from typing import Any

_WILD_RE = re.compile('^[\\w\\*\\?.\\\\/-]+$')
_FEATURE_TYPES = frozenset({'', 'All', 'Point', 'Polyline', 'Polygon', 'Multipoint', 'Annotation', 'Dimension'})

@contextmanager
def _workspace_ctx(arcpy: Any, workspace: str):
    old = arcpy.env.workspace
    arcpy.env.workspace = workspace
    try:
        yield
    finally:
        arcpy.env.workspace = old

def _sanitize_wildcard(w: str, max_len: int=120) -> str:
    s = w.strip()
    if len(s) > max_len:
        raise RuntimeError('wild_card 过长')
    if s and (not _WILD_RE.match(s)):
        raise RuntimeError('wild_card 仅允许字母数字、* ? . _ - / \\')
    return s or '*'

def list_feature_classes(arcpy: Any, workspace_path: str, feature_dataset: str='', feature_type: str='', wild_card: str='*', max_items: int=200) -> list[str]:
    ft = (feature_type or '').strip()
    if ft not in _FEATURE_TYPES:
        raise RuntimeError(f'不支持的 feature_type，可选：{sorted(_FEATURE_TYPES)}')
    cap = max(1, min(int(max_items), 2000))
    wc = _sanitize_wildcard(wild_card)
    fd = feature_dataset.strip()
    ft_arg = None if ft in ('', 'All') else ft
    with _workspace_ctx(arcpy, workspace_path):
        names = arcpy.ListFeatureClasses(wc, ft_arg, fd or None) or []
    return [str(n) for n in names[:cap]]

def list_rasters(arcpy: Any, workspace_path: str, wild_card: str='*', max_items: int=200) -> list[str]:
    cap = max(1, min(int(max_items), 2000))
    wc = _sanitize_wildcard(wild_card)
    with _workspace_ctx(arcpy, workspace_path):
        names = arcpy.ListRasters(wc) or []
    return [str(n) for n in names[:cap]]

def list_tables(arcpy: Any, workspace_path: str, wild_card: str='*', max_items: int=200) -> list[str]:
    cap = max(1, min(int(max_items), 2000))
    wc = _sanitize_wildcard(wild_card)
    with _workspace_ctx(arcpy, workspace_path):
        names = arcpy.ListTables(wc) or []
    return [str(n) for n in names[:cap]]

def list_datasets(arcpy: Any, workspace_path: str, wild_card: str='*', max_items: int=200) -> list[str]:
    cap = max(1, min(int(max_items), 2000))
    wc = _sanitize_wildcard(wild_card)
    with _workspace_ctx(arcpy, workspace_path):
        names = arcpy.ListDatasets(wc) or []
    return [str(n) for n in names[:cap]]

def list_feature_datasets(arcpy: Any, workspace_path: str, wild_card: str='*', max_items: int=200) -> list[str]:
    cap = max(1, min(int(max_items), 2000))
    wc = _sanitize_wildcard(wild_card)
    with _workspace_ctx(arcpy, workspace_path):
        names = arcpy.ListDatasets(wc, 'Feature') or []
    return [str(n) for n in names[:cap]]

def list_sde_catalog(arcpy: Any, workspace_path: str, wild_card: str='*', max_items: int=200) -> tuple[list[str], list[str]]:
    cap = max(1, min(int(max_items), 2000))
    wc = _sanitize_wildcard(wild_card)
    fcs: list[str] = []
    seen_fcs: set[str] = set()
    with _workspace_ctx(arcpy, workspace_path):
        for raw_name in arcpy.ListFeatureClasses(wc, None, None) or []:
            name = str(raw_name)
            if name not in seen_fcs:
                seen_fcs.add(name)
                fcs.append(name)
                if len(fcs) >= cap:
                    break
        if len(fcs) < cap:
            fds = [str(n) for n in (arcpy.ListDatasets(wc, 'Feature') or [])[:cap]]
            for fd in fds:
                if len(fcs) >= cap:
                    break
                nested = arcpy.ListFeatureClasses(wc, None, fd or None) or []
                for raw_name in nested:
                    name = str(raw_name)
                    qualified = name if '/' in name or '\\' in name else f'{fd}/{name}'
                    if qualified not in seen_fcs:
                        seen_fcs.add(qualified)
                        fcs.append(qualified)
                        if len(fcs) >= cap:
                            break
        tables = [str(n) for n in (arcpy.ListTables(wc) or [])[:cap]]
    return (fcs, tables)

def list_domains(arcpy: Any, workspace_path: str, wild_card: str='*', max_items: int=200) -> list[dict[str, Any]]:
    cap = max(1, min(int(max_items), 2000))
    wc = _sanitize_wildcard(wild_card)
    rows: list[dict[str, Any]] = []
    with _workspace_ctx(arcpy, workspace_path):
        domains = arcpy.da.ListDomains(workspace_path) or []
    for dom in domains:
        name = str(getattr(dom, 'name', ''))
        if wc != '*' and (not fnmatch.fnmatchcase(name, wc)):
            continue
        row: dict[str, Any] = {'name': name}
        for attr in ('domainType', 'fieldType', 'splitPolicy', 'mergePolicy', 'description'):
            try:
                value = getattr(dom, attr, None)
                if value is not None:
                    row[attr] = value
            except Exception:
                pass
        try:
            coded_values = getattr(dom, 'codedValues', None)
            if coded_values is not None:
                row['coded_value_count'] = len(coded_values)
        except Exception:
            pass
        rows.append(row)
        if len(rows) >= cap:
            break
    return rows
