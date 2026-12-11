"""Network analysis tools: routing, service area, OD cost matrix."""
from __future__ import annotations

import re
import shlex
from typing import Any

from arcgis_pro_mcp import session_refs
from arcgis_pro_mcp.paths import is_probably_path, require_allow_write, validate_input_path_optional

_MAX_NA_LAYER_NAME = 255
_MAX_FIELD_MAPPINGS_LEN = 4000
_URL_SCHEME_RE = re.compile(r'^[A-Za-z][A-Za-z0-9+.-]*://')


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _looks_like_path_or_url(value: str) -> bool:
    s = value.strip().strip('"').strip("'")
    if not s:
        return False
    if _URL_SCHEME_RE.match(s):
        return True
    if '..' in s or '/' in s or '\\' in s or ':' in s:
        return True
    return is_probably_path(s)


def _validate_na_layer(layer: Any, label: str='in_network_analysis_layer') -> Any:
    if session_refs.is_reference(layer):
        return session_refs.resolve(layer)
    if not isinstance(layer, str):
        raise RuntimeError(f'{label} 必须为图层名、受控路径或临时对象引用')
    if _has_control_chars(layer):
        raise RuntimeError(f'{label} 不能包含控制字符')
    if ';' in layer:
        raise RuntimeError(f'{label} 不能包含分号（;）')
    cleaned = layer.strip()
    if not cleaned:
        raise RuntimeError(f'{label} 不能为空')
    if _looks_like_path_or_url(cleaned):
        return validate_input_path_optional(cleaned, label)
    if len(cleaned) > _MAX_NA_LAYER_NAME:
        raise RuntimeError(f'{label} 过长')
    return cleaned


def _validate_add_locations_field_mappings(field_mappings: Any) -> str:
    if field_mappings is None or field_mappings == '':
        return ''
    if not isinstance(field_mappings, str):
        raise RuntimeError('field_mappings 必须为字符串')
    if _has_control_chars(field_mappings):
        raise RuntimeError('field_mappings 不能包含控制字符')
    fm = field_mappings.strip()
    if fm in {'', '#'}:
        return fm
    if len(fm) > _MAX_FIELD_MAPPINGS_LEN:
        raise RuntimeError('field_mappings 过长')
    lexer = shlex.shlex(fm, posix=False, punctuation_chars=';')
    lexer.whitespace_split = True
    lexer.commenters = ''
    entries: list[list[str]] = [[]]
    try:
        for token in lexer:
            if token == ';':
                entries.append([])
            elif token.startswith(';'):
                raise RuntimeError('field_mappings 包含空映射项')
            else:
                entries[-1].append(token)
    except ValueError as exc:
        raise RuntimeError('field_mappings 引号不匹配或格式无效') from exc
    for tokens in entries:
        if len(tokens) < 2 or len(tokens) > 3:
            raise RuntimeError('field_mappings 映射项格式无效（须为 "Property FieldName [Default]"）')
        prop_name = tokens[0].strip().strip('"').strip("'")
        if not prop_name or prop_name == '#' or _looks_like_path_or_url(prop_name):
            raise RuntimeError(f'field_mappings 属性名无效：{tokens[0]!r}')
        field_name = tokens[1].strip().strip('"').strip("'")
        if _looks_like_path_or_url(field_name):
            raise RuntimeError(f'field_mappings 字段名不允许包含路径或 URL：{tokens[1]!r}')
    return fm


def run_make_route_analysis_layer(arcpy: Any, network_data_source: str, layer_name: str='Route', travel_mode: str='') -> str:
    require_allow_write()
    nds = validate_input_path_optional(network_data_source, 'network_data_source')
    ln = layer_name.strip() or 'Route'
    tm = (travel_mode or '').strip()
    result = arcpy.na.MakeRouteAnalysisLayer(nds, ln, tm) if tm else arcpy.na.MakeRouteAnalysisLayer(nds, ln)
    return str(result.getOutput(0))

def run_add_locations(arcpy: Any, in_network_analysis_layer: str, sub_layer: str, in_table: str, field_mappings: str='') -> None:
    require_allow_write()
    na_layer = _validate_na_layer(in_network_analysis_layer, 'in_network_analysis_layer')
    inf = validate_input_path_optional(in_table, 'in_table')
    sl = sub_layer.strip()
    if not sl:
        raise RuntimeError('sub_layer 不能为空（如 Stops、Facilities 等）')
    fm = _validate_add_locations_field_mappings(field_mappings)
    get_class_names = getattr(arcpy.na, 'GetNAClassNames', None)
    if callable(get_class_names):
        try:
            names = dict(get_class_names(na_layer) or {})
            sl = next((value for key, value in names.items() if str(key).lower() == sl.lower()), sl)
        except Exception:
            pass
    if fm:
        arcpy.na.AddLocations(na_layer, sl, inf, fm)
    else:
        arcpy.na.AddLocations(na_layer, sl, inf)

def run_solve(arcpy: Any, in_network_analysis_layer: str, ignore_invalids: bool=True) -> str:
    require_allow_write()
    na_layer = _validate_na_layer(in_network_analysis_layer, 'in_network_analysis_layer')
    ii = 'SKIP' if ignore_invalids else 'HALT'
    result = arcpy.na.Solve(na_layer, ii)
    try:
        return str(result.getOutput(0))
    except Exception:
        return str(result)

def run_make_service_area_analysis_layer(arcpy: Any, network_data_source: str, layer_name: str='ServiceArea', travel_mode: str='', cutoffs: list[float] | None=None) -> str:
    require_allow_write()
    nds = validate_input_path_optional(network_data_source, 'network_data_source')
    ln = layer_name.strip() or 'ServiceArea'
    tm = (travel_mode or '').strip()
    kwargs: dict[str, Any] = {}
    if tm:
        kwargs['travel_mode'] = tm
    if cutoffs:
        kwargs['cutoffs'] = cutoffs
    result = arcpy.na.MakeServiceAreaAnalysisLayer(nds, ln, **kwargs)
    return str(result.getOutput(0))

def run_make_od_cost_matrix_layer(arcpy: Any, network_data_source: str, layer_name: str='ODMatrix', travel_mode: str='', cutoff: float | None=None, number_of_destinations_to_find: int | None=None) -> str:
    require_allow_write()
    nds = validate_input_path_optional(network_data_source, 'network_data_source')
    ln = layer_name.strip() or 'ODMatrix'
    tm = (travel_mode or '').strip()
    kwargs: dict[str, Any] = {}
    if tm:
        kwargs['travel_mode'] = tm
    if cutoff is not None:
        kwargs['cutoff'] = float(cutoff)
    if number_of_destinations_to_find is not None:
        kwargs['number_of_destinations_to_find'] = int(number_of_destinations_to_find)
    result = arcpy.na.MakeODCostMatrixAnalysisLayer(nds, ln, **kwargs)
    return str(result.getOutput(0))
