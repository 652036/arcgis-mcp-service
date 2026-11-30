"""Constrained geoprocessing against layers in the attached CURRENT map."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any

from arcgis_pro_mcp.paths import (
    is_probably_path,
    normalize_path,
    require_allow_write,
    require_gp_output_root_mandatory,
    validate_gp_output_path,
    validate_input_path_optional,
)
from arcgis_pro_mcp.redaction import redact_text

_MAX_CELL = 2000


@dataclass(frozen=True)
class _InputSpec:
    allowed_refs: frozenset[str] = frozenset({"layer"})
    multi: bool = False
    ranked_pairs: bool = False


@dataclass(frozen=True)
class _ToolContract:
    inputs: dict[str, _InputSpec]
    outputs: frozenset[str]
    optional_outputs: frozenset[str] = frozenset()
    scalars: frozenset[str] = frozenset()
    path_optional_scalars: frozenset[str] = frozenset()
    all_keys: frozenset[str] = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "all_keys",
            frozenset(self.inputs)
            | self.outputs
            | self.optional_outputs
            | self.scalars
            | self.path_optional_scalars,
        )


_LAYER_SINGLE = _InputSpec(frozenset({"layer"}), multi=False)
_LAYER_MULTI = _InputSpec(frozenset({"layer"}), multi=True)
_LAYER_RANKED = _InputSpec(frozenset({"layer"}), multi=True, ranked_pairs=True)
_TABLE_OR_LAYER_SINGLE = _InputSpec(frozenset({"layer", "table"}), multi=False)
_TABLE_OR_LAYER_MULTI = _InputSpec(frozenset({"layer", "table"}), multi=True)
_PATH_ONLY_SINGLE = _InputSpec(frozenset(), multi=False)


# Explicit per-tool operand and destination contracts for every allowlisted tool.
TOOL_PARAMETER_CONTRACTS: dict[str, _ToolContract] = {
    "analysis.Buffer": _ToolContract(
        inputs={"in_features": _LAYER_SINGLE},
        outputs=frozenset({"out_feature_class"}),
        scalars=frozenset(
            {
                "buffer_distance_or_field",
                "line_side",
                "line_end_type",
                "dissolve_option",
                "dissolve_field",
                "method",
            }
        ),
    ),
    "analysis.Clip": _ToolContract(
        inputs={"in_features": _LAYER_SINGLE, "clip_features": _LAYER_SINGLE},
        outputs=frozenset({"out_feature_class"}),
        scalars=frozenset({"cluster_tolerance"}),
    ),
    "analysis.Erase": _ToolContract(
        inputs={"in_features": _LAYER_SINGLE, "erase_features": _LAYER_SINGLE},
        outputs=frozenset({"out_feature_class"}),
        scalars=frozenset({"cluster_tolerance"}),
    ),
    "analysis.GenerateNearTable": _ToolContract(
        inputs={"in_features": _LAYER_SINGLE, "near_features": _LAYER_MULTI},
        outputs=frozenset({"out_table"}),
        scalars=frozenset(
            {
                "search_radius",
                "location",
                "angle",
                "closest",
                "closest_count",
                "method",
                "distance_unit",
            }
        ),
    ),
    "analysis.Identity": _ToolContract(
        inputs={"in_features": _LAYER_SINGLE, "identity_features": _LAYER_SINGLE},
        outputs=frozenset({"out_feature_class"}),
        scalars=frozenset({"join_attributes", "cluster_tolerance", "relationship"}),
    ),
    "analysis.Intersect": _ToolContract(
        inputs={"in_features": _LAYER_RANKED},
        outputs=frozenset({"out_feature_class"}),
        scalars=frozenset({"join_attributes", "cluster_tolerance", "output_type"}),
    ),
    "analysis.MultipleRingBuffer": _ToolContract(
        inputs={"input_features": _LAYER_SINGLE},
        outputs=frozenset({"output_feature_class"}),
        scalars=frozenset(
            {
                "distances",
                "buffer_unit",
                "distance_unit",
                "field_name",
                "dissolve_option",
                "outside_polygons_only",
                "method",
            }
        ),
    ),
    "analysis.Select": _ToolContract(
        inputs={"in_features": _LAYER_SINGLE},
        outputs=frozenset({"out_feature_class"}),
        scalars=frozenset({"where_clause"}),
    ),
    "analysis.SpatialJoin": _ToolContract(
        inputs={"target_features": _LAYER_SINGLE, "join_features": _LAYER_SINGLE},
        outputs=frozenset({"out_feature_class"}),
        scalars=frozenset(
            {
                "join_operation",
                "join_type",
                "field_mapping",
                "match_option",
                "search_radius",
                "distance_field_name",
                "match_fields",
            }
        ),
    ),
    "analysis.Statistics": _ToolContract(
        inputs={"in_table": _TABLE_OR_LAYER_SINGLE},
        outputs=frozenset({"out_table"}),
        scalars=frozenset({"statistics_fields", "case_field", "concatenation_separator"}),
    ),
    "analysis.SymDiff": _ToolContract(
        inputs={"in_features": _LAYER_SINGLE, "update_features": _LAYER_SINGLE},
        outputs=frozenset({"out_feature_class"}),
        scalars=frozenset({"join_attributes", "cluster_tolerance"}),
    ),
    "analysis.Union": _ToolContract(
        inputs={"in_features": _LAYER_RANKED},
        outputs=frozenset({"out_feature_class"}),
        scalars=frozenset({"join_attributes", "cluster_tolerance", "gaps"}),
    ),
    "cartography.AggregatePolygons": _ToolContract(
        inputs={"in_features": _LAYER_SINGLE, "barrier_features": _LAYER_MULTI},
        outputs=frozenset({"out_feature_class"}),
        optional_outputs=frozenset({"out_table"}),
        scalars=frozenset(
            {
                "aggregation_distance",
                "minimum_area",
                "minimum_hole_size",
                "orthogonality_option",
                "aggregate_field",
            }
        ),
    ),
    "conversion.ExportFeatures": _ToolContract(
        inputs={"in_features": _LAYER_SINGLE},
        outputs=frozenset({"out_features"}),
        scalars=frozenset(
            {
                "where_clause",
                "use_field_alias_as_name",
                "field_mapping",
                "sort_field",
            }
        ),
    ),
    "conversion.ExportTable": _ToolContract(
        inputs={"in_table": _TABLE_OR_LAYER_SINGLE},
        outputs=frozenset({"out_table"}),
        scalars=frozenset(
            {
                "where_clause",
                "use_field_alias_as_name",
                "field_mapping",
                "sort_field",
            }
        ),
    ),
    "conversion.FeatureToRaster": _ToolContract(
        inputs={"in_features": _LAYER_SINGLE},
        outputs=frozenset({"out_raster"}),
        scalars=frozenset({"field"}),
        path_optional_scalars=frozenset({"cell_size"}),
    ),
    "conversion.JSONToFeatures": _ToolContract(
        inputs={"in_json_file": _PATH_ONLY_SINGLE},
        outputs=frozenset({"out_features"}),
        scalars=frozenset({"geometry_type"}),
    ),
    "conversion.PolygonToRaster": _ToolContract(
        inputs={"in_features": _LAYER_SINGLE},
        outputs=frozenset({"out_rasterdataset"}),
        scalars=frozenset(
            {
                "value_field",
                "cell_assignment",
                "priority_field",
                "build_rat",
            }
        ),
        path_optional_scalars=frozenset({"cellsize"}),
    ),
    "conversion.RasterToPolygon": _ToolContract(
        inputs={"in_raster": _LAYER_SINGLE},
        outputs=frozenset({"out_polygon_features"}),
        scalars=frozenset(
            {
                "simplify",
                "raster_field",
                "create_multipart_features",
                "max_vertices_per_feature",
            }
        ),
    ),
    "management.CheckGeometry": _ToolContract(
        inputs={"in_features": _LAYER_MULTI},
        outputs=frozenset({"out_table"}),
        scalars=frozenset({"validation_method"}),
    ),
    "management.CopyFeatures": _ToolContract(
        inputs={"in_features": _LAYER_SINGLE},
        outputs=frozenset({"out_feature_class"}),
        scalars=frozenset(
            {
                "config_keyword",
                "spatial_grid_1",
                "spatial_grid_2",
                "spatial_grid_3",
            }
        ),
    ),
    "management.Dissolve": _ToolContract(
        inputs={"in_features": _LAYER_SINGLE},
        outputs=frozenset({"out_feature_class"}),
        scalars=frozenset(
            {
                "dissolve_field",
                "statistics_fields",
                "multi_part",
                "unsplit_lines",
                "concatenation_separator",
            }
        ),
    ),
    "management.FeatureToLine": _ToolContract(
        inputs={"in_features": _LAYER_MULTI},
        outputs=frozenset({"out_feature_class"}),
        scalars=frozenset({"cluster_tolerance", "attributes"}),
    ),
    "management.FeatureToPoint": _ToolContract(
        inputs={"in_features": _LAYER_SINGLE},
        outputs=frozenset({"out_feature_class"}),
        scalars=frozenset({"point_location"}),
    ),
    "management.Merge": _ToolContract(
        inputs={"inputs": _TABLE_OR_LAYER_MULTI},
        outputs=frozenset({"output"}),
        scalars=frozenset({"field_mappings", "add_source"}),
    ),
    "management.MinimumBoundingGeometry": _ToolContract(
        inputs={"in_features": _LAYER_SINGLE},
        outputs=frozenset({"out_feature_class"}),
        scalars=frozenset(
            {
                "geometry_type",
                "group_option",
                "group_field",
                "mbg_fields_option",
            }
        ),
    ),
    "management.MultipartToSinglepart": _ToolContract(
        inputs={"in_features": _LAYER_SINGLE},
        outputs=frozenset({"out_feature_class"}),
    ),
    "management.PointsToLine": _ToolContract(
        inputs={"input_features": _LAYER_SINGLE},
        outputs=frozenset({"output_feature_class"}),
        scalars=frozenset(
            {
                "line_field",
                "sort_field",
                "close_line",
                "line_construction_method",
                "attribute_source",
                "transfer_fields",
            }
        ),
    ),
    "management.PolygonToLine": _ToolContract(
        inputs={"in_features": _LAYER_SINGLE},
        outputs=frozenset({"out_feature_class"}),
        scalars=frozenset({"neighbor_option"}),
    ),
    "management.Project": _ToolContract(
        inputs={"in_dataset": _LAYER_SINGLE},
        outputs=frozenset({"out_dataset"}),
        scalars=frozenset(
            {
                "transform_method",
                "preserve_shape",
                "max_deviation",
                "vertical",
            }
        ),
        path_optional_scalars=frozenset({"out_coor_system", "in_coor_system"}),
    ),
    "management.Resample": _ToolContract(
        inputs={"in_raster": _LAYER_SINGLE},
        outputs=frozenset({"out_raster"}),
        scalars=frozenset({"resampling_type"}),
        path_optional_scalars=frozenset({"cell_size"}),
    ),
}

# Exact ArcPy tools already represented by semantic wrappers in this project.  The
# live command accepts their ArcPy names so current Layer objects and their selection
# sets can be used without weakening the generic-GP gate.
CURRENT_NAMED_GP_TOOLS = frozenset(TOOL_PARAMETER_CONTRACTS)

# Field Calculator can execute Python/code blocks inside the ArcGIS Pro process.
# Keep this explicit deny in addition to omitting it above so a future allowlist
# edit cannot silently restore that execution path.
_CURRENT_HARD_DENIED_GP_TOOLS = frozenset(
    {
        "management.CalculateField",
        "management.CalculateGeometryAttributes",
        "management.RepairGeometry",
    }
)

_OUTPUT_CONTAINER_KEYS = frozenset(
    {
        "out_folder",
        "out_folder_path",
        "out_path",
        "out_workspace",
        "target_workspace",
        "workspace_out",
    }
)
_ENVIRONMENT_KEYS = frozenset(
    {
        "cellSize",
        "extent",
        "geographicTransformations",
        "mask",
        "outputCoordinateSystem",
        "parallelProcessingFactor",
        "scratchWorkspace",
        "snapRaster",
        "workspace",
    }
)


def _find_layer(map_obj: Any, selector: str) -> Any:
    values = list(map_obj.listLayers())
    exact = [
        layer
        for layer in values
        if selector
        in {
            str(getattr(layer, "name", "")),
            str(getattr(layer, "longName", "")),
            str(getattr(layer, "URI", "")),
        }
    ]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise RuntimeError(f"图层标识不唯一：{selector!r}；请使用 URI 或 longName")
    raise RuntimeError(f"当前地图中未找到图层：{selector!r}")


def _find_table(map_obj: Any, selector: str) -> Any:
    values = list(map_obj.listTables())
    exact = [
        table
        for table in values
        if selector in {str(getattr(table, "name", "")), str(getattr(table, "URI", ""))}
    ]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise RuntimeError(f"表标识不唯一：{selector!r}；请使用 URI")
    raise RuntimeError(f"当前地图中未找到表：{selector!r}")


def _contains_reference_dict(value: Any) -> bool:
    if isinstance(value, dict):
        return True
    if isinstance(value, (list, tuple)):
        return any(_contains_reference_dict(item) for item in value)
    return False


def _contains_path_like(value: Any) -> bool:
    if isinstance(value, str):
        s = value.strip()
        return bool(s) and (is_probably_path(s) or ":" in s or "\\" in s or "/" in s)
    if isinstance(value, dict):
        return any(_contains_path_like(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_path_like(item) for item in value)
    return False


def _resolve_input_item(
    key: str,
    value: Any,
    spec: _InputSpec,
    map_obj: Any,
) -> Any:
    if isinstance(value, dict):
        if set(value) == {"layer"}:
            if "layer" not in spec.allowed_refs:
                raise RuntimeError(f"输入参数 {key!r} 不允许使用 layer 引用")
            selector = value["layer"]
            if not isinstance(selector, str) or not selector.strip():
                raise RuntimeError(f"参数 {key!r} 的 layer 引用标识不能为空")
            return _find_layer(map_obj, selector)
        if set(value) == {"table"}:
            if "table" not in spec.allowed_refs:
                raise RuntimeError(f"输入参数 {key!r} 不允许使用 table 引用")
            selector = value["table"]
            if not isinstance(selector, str) or not selector.strip():
                raise RuntimeError(f"参数 {key!r} 的 table 引用标识不能为空")
            return _find_table(map_obj, selector)
        raise RuntimeError("对象参数只允许 {'layer': selector} 或 {'table': selector} 引用")
    if isinstance(value, str):
        return validate_input_path_optional(value, key)
    raise RuntimeError(f"输入参数 {key!r} 必须为受控路径字符串或允许的图层/表引用")


def _sanitize_input_parameter(
    key: str,
    value: Any,
    spec: _InputSpec,
    map_obj: Any,
) -> Any:
    if isinstance(value, list):
        if not spec.multi:
            raise RuntimeError(f"输入参数 {key!r} 不接受列表，请提供单一输入")
        if not value:
            raise RuntimeError(f"输入参数 {key!r} 列表不能为空")
        resolved_items: list[Any] = []
        for idx, item in enumerate(value):
            if spec.ranked_pairs and isinstance(item, list):
                if len(item) != 2:
                    raise RuntimeError(f"输入参数 {key}[{idx}] 权重项须为 [input, rank]")
                target = _resolve_input_item(f"{key}[{idx}][0]", item[0], spec, map_obj)
                rank = item[1]
                if isinstance(rank, bool) or not isinstance(rank, (int, float, str)):
                    raise RuntimeError(f"输入参数 {key}[{idx}][1] 权重须为数值或字符串")
                if isinstance(rank, str) and is_probably_path(rank):
                    raise RuntimeError(f"输入参数 {key}[{idx}][1] 权重不允许为路径")
                resolved_items.append([target, rank])
            else:
                resolved_items.append(
                    _resolve_input_item(f"{key}[{idx}]", item, spec, map_obj)
                )
        return resolved_items
    return _resolve_input_item(key, value, spec, map_obj)


def _sanitize_output_parameter(key: str, value: Any) -> str:
    if isinstance(value, dict):
        raise RuntimeError(f"输出参数 {key!r} 禁止传入图层/表引用，必须为受控输出路径字符串")
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError(f"输出参数 {key!r} 必须为完整、受控的输出路径字符串")
    return validate_gp_output_path(value, key)


def _sanitize_scalar_parameter(
    key: str,
    value: Any,
    *,
    allow_optional_input_path: bool,
) -> Any:
    if _contains_reference_dict(value):
        raise RuntimeError(f"标量参数 {key!r} 不允许包含对象或图层/表引用")
    if isinstance(value, str):
        if allow_optional_input_path and is_probably_path(value):
            return validate_input_path_optional(value, key)
        return value
    if isinstance(value, list):
        return [
            _sanitize_scalar_parameter(
                f"{key}[{index}]",
                item,
                allow_optional_input_path=allow_optional_input_path,
            )
            for index, item in enumerate(value)
        ]
    return value


def _sanitize_parameters(
    tool_name: str,
    parameters: dict[str, Any],
    map_obj: Any,
) -> tuple[dict[str, Any], list[str]]:
    contract = TOOL_PARAMETER_CONTRACTS[tool_name]
    sanitized: dict[str, Any] = {}
    expected_outputs: list[str] = []
    seen_lower: set[str] = set()
    provided_primary_output = False

    for raw_key, value in parameters.items():
        key = str(raw_key).strip()
        if not key:
            raise RuntimeError("参数名不能为空")
        key_lower = key.lower()
        if key_lower in seen_lower:
            raise RuntimeError(f"参数名重复（忽略大小写）：{key!r}")
        seen_lower.add(key_lower)

        if any(marker in key_lower for marker in ("password", "secret", "token")):
            if value:
                raise RuntimeError(f"参数 {key!r} 不允许包含凭据")
            raise RuntimeError(f"工具 {tool_name} 不允许凭据类参数：{key!r}")

        if key_lower in _OUTPUT_CONTAINER_KEYS:
            raise RuntimeError(
                "当前窗口分析不接受输出容器与名称分离的参数；请提供完整 out_* 目标路径"
            )

        if key_lower in contract.outputs or key_lower in contract.optional_outputs:
            validated_output = _sanitize_output_parameter(key, value)
            sanitized[key] = validated_output
            expected_outputs.append(validated_output)
            if key_lower in contract.outputs:
                provided_primary_output = True
            continue

        if key_lower in contract.inputs:
            sanitized[key] = _sanitize_input_parameter(
                key, value, contract.inputs[key_lower], map_obj
            )
            continue

        if key_lower in contract.scalars or key_lower in contract.path_optional_scalars:
            sanitized[key] = _sanitize_scalar_parameter(
                key,
                value,
                allow_optional_input_path=key_lower in contract.path_optional_scalars,
            )
            continue

        if _contains_reference_dict(value):
            raise RuntimeError(f"工具 {tool_name} 拒绝未知参数 {key!r} 携带对象/图层引用")
        if _contains_path_like(value):
            raise RuntimeError(f"工具 {tool_name} 拒绝未知参数 {key!r} 携带路径值")
        raise RuntimeError(
            f"工具 {tool_name} 不允许未知参数 {key!r}；允许参数：{sorted(contract.all_keys)}"
        )

    if not provided_primary_output or not expected_outputs:
        raise RuntimeError(
            f"当前窗口分析工具 {tool_name} 必须提供完整、受控的输出路径参数："
            f"{sorted(contract.outputs)}"
        )
    return sanitized, list(dict.fromkeys(expected_outputs))


def _tool_callable(arcpy: Any, name: str) -> Any:
    if name in _CURRENT_HARD_DENIED_GP_TOOLS:
        raise RuntimeError(
            f"当前窗口分析永久拒绝工具 {name!r}：字段表达式可能执行代码；"
            "请使用不接受 Python/code_block 的专用语义工具。"
        )
    if name not in CURRENT_NAMED_GP_TOOLS:
        raise RuntimeError(
            f"当前窗口分析不允许工具 {name!r}；可选：{sorted(CURRENT_NAMED_GP_TOOLS)}"
        )
    module_name, function_name = name.split(".", 1)
    module = getattr(arcpy, module_name, None)
    function = getattr(module, function_name, None) if module is not None else None
    if function is None:
        raise RuntimeError(f"当前 ArcPy 安装没有工具：{name}")
    return function


def _messages(result: Any) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    count = int(getattr(result, "messageCount", 0) or 0)
    for index in range(count):
        try:
            severity = int(result.getSeverity(index))
        except Exception:  # noqa: BLE001
            severity = None
        try:
            text = redact_text(result.getMessage(index))
        except Exception:  # noqa: BLE001
            continue
        messages.append({"severity": severity, "text": text})
    return messages


def _verified_controlled_output_path(
    candidate: str,
    expected_outputs: list[str],
) -> str | None:
    if not isinstance(candidate, str) or not candidate.strip():
        return None
    try:
        validated = validate_gp_output_path(
            candidate,
            "derived_output",
            create_parent=False,
        )
    except Exception:  # noqa: BLE001
        return None
    expected_keys: set[str] = set()
    for expected in expected_outputs:
        expected_keys.add(os.path.normcase(normalize_path(expected)))
        expected_keys.add(os.path.normcase(os.path.realpath(expected)))
    candidate_keys = {
        os.path.normcase(normalize_path(validated)),
        os.path.normcase(os.path.realpath(validated)),
    }
    if candidate_keys & expected_keys:
        return validated
    return None


def _derived_outputs(
    arcpy: Any,
    result: Any,
    expected_outputs: list[str],
) -> list[dict[str, Any]]:
    outputs: list[dict[str, Any]] = []
    count = int(getattr(result, "outputCount", 0) or 0)
    for index in range(count):
        try:
            value = result.getOutput(index)
        except Exception:  # noqa: BLE001
            continue
        text = str(value)
        exists = False
        try:
            exists = bool(arcpy.Exists(value))
        except Exception:  # noqa: BLE001
            pass
        controlled_path = _verified_controlled_output_path(text, expected_outputs)
        item: dict[str, Any] = {
            "index": index,
            "value": controlled_path or text,
            "exists": exists,
            "controlled": controlled_path is not None,
        }
        if exists:
            try:
                item["count"] = int(arcpy.management.GetCount(value).getOutput(0))
            except Exception:  # noqa: BLE001
                pass
        outputs.append(item)
    return outputs


def _validated_environment(environment: dict[str, Any] | None) -> dict[str, Any]:
    values = dict(environment or {})
    unknown = sorted(set(values) - _ENVIRONMENT_KEYS)
    if unknown:
        raise RuntimeError(f"不允许的 GP environment：{unknown}")
    for key, value in list(values.items()):
        if value is None or value == "":
            continue
        if key in {"workspace", "scratchWorkspace"}:
            if not isinstance(value, str):
                raise RuntimeError(f"GP environment {key} 必须为路径字符串")
            values[key] = validate_gp_output_path(value, key)
        elif key in {"snapRaster", "mask"}:
            if not isinstance(value, str):
                raise RuntimeError(f"GP environment {key} 必须为路径字符串")
            values[key] = validate_input_path_optional(value, key)
        elif key in {"extent", "cellSize", "outputCoordinateSystem"}:
            if isinstance(value, str) and is_probably_path(value):
                values[key] = validate_input_path_optional(value, key)
    return values


def _output_exists(arcpy: Any, path: str) -> bool:
    try:
        if bool(arcpy.Exists(path)):
            return True
    except Exception:  # noqa: BLE001
        pass
    return os.path.exists(path)


def run_current_analysis(
    arcpy: Any,
    map_obj: Any,
    tool_name: str,
    parameters: dict[str, Any],
    *,
    environment: dict[str, Any] | None = None,
    add_outputs_to_map: bool = True,
) -> dict[str, Any]:
    """Run one allowlisted GP tool with current Layer/Table object references."""
    require_allow_write()
    normalized_tool = tool_name.strip()
    function = _tool_callable(arcpy, normalized_tool)
    require_gp_output_root_mandatory()
    if not isinstance(parameters, dict) or not parameters:
        raise RuntimeError("parameters 必须为非空对象")
    sanitized, expected_outputs = _sanitize_parameters(normalized_tool, parameters, map_obj)
    environments = _validated_environment(environment)
    existing = [output for output in expected_outputs if _output_exists(arcpy, output)]
    if existing:
        raise RuntimeError(f"当前窗口分析拒绝覆盖已有输出：{existing[:20]}")
    manager = getattr(arcpy, "EnvManager", None)
    if not callable(manager):
        raise RuntimeError("当前 ArcPy 不支持 EnvManager，无法强制 overwriteOutput=False")

    with manager(overwriteOutput=False, **environments):
        result = function(**sanitized)

    outputs = _derived_outputs(arcpy, result, expected_outputs)
    missing = [output for output in expected_outputs if not bool(arcpy.Exists(output))]
    if missing:
        raise RuntimeError(f"GP 返回后预期输出不存在：{missing[:20]}")
    known_values = {
        os.path.normcase(normalize_path(item["value"]))
        for item in outputs
        if isinstance(item.get("value"), str) and item["value"]
    }
    for output in expected_outputs:
        if os.path.normcase(normalize_path(output)) in known_values:
            continue
        item: dict[str, Any] = {
            "index": None,
            "value": output,
            "exists": True,
            "controlled": True,
        }
        try:
            item["count"] = int(arcpy.management.GetCount(output).getOutput(0))
        except Exception:  # noqa: BLE001
            pass
        outputs.append(item)
    added: list[str] = []
    added_seen: set[str] = set()
    if add_outputs_to_map:
        for output in outputs:
            value = output["value"]
            if not output["exists"] or not output.get("controlled"):
                continue
            verified = _verified_controlled_output_path(value, expected_outputs)
            if verified is None:
                continue
            norm_key = os.path.normcase(normalize_path(verified))
            if norm_key in added_seen:
                continue
            try:
                map_obj.addDataFromPath(verified)
                added.append(verified)
                added_seen.add(norm_key)
            except Exception:  # noqa: BLE001
                continue
    return {
        "ok": True,
        "tool_name": normalized_tool,
        "map_name": str(getattr(map_obj, "name", "")),
        "messages": _messages(result),
        "outputs": outputs,
        "added_to_map": added,
        "selection_semantics": "Layer 引用会使用当前选择集；绝对数据路径不会读取 UI 选择集",
    }


def _bounded_cell(value: Any) -> tuple[Any, bool]:
    if value is None or isinstance(value, (bool, int, float)):
        return value, False
    if isinstance(value, str):
        if len(value) <= _MAX_CELL:
            return value, False
        return value[:_MAX_CELL] + "…", True
    if isinstance(value, (bytes, bytearray, memoryview)):
        if len(value) > _MAX_CELL:
            text = bytes(value[:_MAX_CELL]).hex()
            return text[:_MAX_CELL] + "…", True
        text = bytes(value).hex()
        if len(text) <= _MAX_CELL:
            return text, False
        return text[:_MAX_CELL] + "…", True
    if isinstance(value, (list, tuple, dict)):
        serialized = json.dumps(value, ensure_ascii=False, default=str)
        if len(serialized) <= _MAX_CELL:
            return value, False
        return serialized[:_MAX_CELL] + "…", True
    text = str(value)
    if len(text) <= _MAX_CELL:
        return text, False
    return text[:_MAX_CELL] + "…", True


def query_current_layer(
    arcpy: Any,
    map_obj: Any,
    layer_selector: str,
    fields: list[str],
    *,
    where_clause: str = "",
    selected_only: bool = True,
    max_rows: int = 200,
) -> dict[str, Any]:
    """Read rows from a live layer while optionally honoring its UI selection."""
    layer = _find_layer(map_obj, layer_selector)
    available = {field.name for field in arcpy.ListFields(layer)}
    requested = [str(field).strip() for field in fields if str(field).strip()]
    if not requested:
        raise RuntimeError("fields 不能为空")
    for field_name in requested:
        if field_name.upper().startswith(("SHAPE@", "OID@")):
            continue
        if field_name not in available:
            raise RuntimeError(f"未知字段：{field_name!r}")
    where = (where_clause or "").strip()
    if len(where) > 8000:
        raise RuntimeError("where_clause 过长")
    cap = max(1, min(int(max_rows), 2000))
    selection_count = None
    try:
        selection_count = len(layer.getSelectionSet() or ())
    except Exception as ex:  # noqa: BLE001
        if selected_only:
            raise RuntimeError("selected_only=true，但无法读取图层选择集") from ex
    if selected_only and selection_count == 0:
        return {
            "ok": True,
            "map_name": str(getattr(map_obj, "name", "")),
            "layer_name": str(getattr(layer, "name", "")),
            "layer_uri": str(getattr(layer, "URI", "") or ""),
            "selected_only": True,
            "selection_count": 0,
            "fields": requested,
            "rows": [],
            "row_count": 0,
            "truncated": False,
            "cell_truncated": False,
            "has_truncated_cells": False,
            "wkt_truncated": False,
            "geometry_truncated": False,
        }
    source = layer if selected_only else getattr(layer, "dataSource", layer)
    rows: list[dict[str, Any]] = []
    truncated = False
    cell_truncated = False
    all_truncated_fields: set[str] = set()
    requested_set = set(requested)
    with arcpy.da.SearchCursor(source, requested, where or None) as cursor:
        for row in cursor:
            if len(rows) >= cap:
                truncated = True
                break
            item: dict[str, Any] = {}
            row_truncated: list[str] = []
            for index, value in enumerate(row):
                col_name = requested[index]
                bounded, was_truncated = _bounded_cell(value)
                cell_truncated = cell_truncated or was_truncated
                if was_truncated:
                    row_truncated.append(col_name)
                    all_truncated_fields.add(col_name)
                item[col_name] = bounded
            if row_truncated:
                meta_key = "_truncated_fields" if "truncated_fields" in requested_set else "truncated_fields"
                item[meta_key] = row_truncated
            rows.append(item)
    wkt_truncated = "SHAPE@WKT" in all_truncated_fields
    geometry_truncated = any(f.upper().startswith("SHAPE@") for f in all_truncated_fields)
    return {
        "ok": True,
        "map_name": str(getattr(map_obj, "name", "")),
        "layer_name": str(getattr(layer, "name", "")),
        "layer_uri": str(getattr(layer, "URI", "") or ""),
        "selected_only": bool(selected_only),
        "selection_count": selection_count,
        "fields": requested,
        "rows": rows,
        "row_count": len(rows),
        "truncated": truncated,
        "cell_truncated": cell_truncated,
        "has_truncated_cells": cell_truncated,
        "wkt_truncated": wkt_truncated,
        "geometry_truncated": geometry_truncated,
    }
