"""Generic GP execution engine and toolbox listing."""

from __future__ import annotations

import math
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from arcgis_pro_mcp import session_refs, weighted_overlay
from arcgis_pro_mcp.paths import (
    inline_db_password_allowed,
    is_probably_path,
    require_allow_write,
    require_gp_output_root_mandatory,
    validate_gp_output_path,
    validate_input_path_optional,
)
from arcgis_pro_mcp.redaction import redact_text

_TOOL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]+$")
_GENERIC_GP_ENABLE_ENV = "ARCGIS_PRO_MCP_ENABLE_GENERIC_GP"


@dataclass(frozen=True)
class _TrustedParameter:
    """Security-relevant ArcPy parameter metadata fixed by repository review."""

    name: str
    parameterType: str
    direction: str
    datatype: str | tuple[str, ...] = ""


@dataclass(frozen=True)
class _TrustedTool:
    """Exact built-in callable and parameter contract approved for generic GP."""

    registered_name: str
    callable_path: tuple[str, str]
    parameters: tuple[_TrustedParameter, ...]
    result_output: str | None = None


def _parameter(
    name: str,
    parameter_type: str,
    direction: str,
    datatype: str | tuple[str, ...] = "",
) -> _TrustedParameter:
    return _TrustedParameter(name, parameter_type, direction, datatype)


# This immutable manifest is the trust boundary for the public generic runner.
# Each parameter tuple is a reviewable structural contract fingerprint containing
# every caller-supplied parameter and field consumed by path/output validation.
# Additions require source review; live ArcPy catalog names and metadata are
# deliberately not authority for execution.
_TRUSTED_TOOL_MANIFEST = MappingProxyType(
    {
        spec.registered_name.casefold(): spec
        for spec in (
            _TrustedTool(
                "CopyFeatures_management",
                ("management", "CopyFeatures"),
                (
                    _parameter("in_features", "Required", "Input", "Feature Layer"),
                    _parameter("out_feature_class", "Required", "Output", "Feature Class"),
                    _parameter("config_keyword", "Optional", "Input", "String"),
                    _parameter("spatial_grid_1", "Optional", "Input", "Double"),
                    _parameter("spatial_grid_2", "Optional", "Input", "Double"),
                    _parameter("spatial_grid_3", "Optional", "Input", "Double"),
                ),
            ),
            _TrustedTool(
                "Buffer_analysis",
                ("analysis", "Buffer"),
                (
                    _parameter("in_features", "Required", "Input", "Feature Layer"),
                    _parameter("out_feature_class", "Required", "Output", "Feature Class"),
                    _parameter("buffer_distance_or_field", "Required", "Input", "Linear Unit"),
                    _parameter("line_side", "Optional", "Input", "String"),
                    _parameter("line_end_type", "Optional", "Input", "String"),
                    _parameter("dissolve_option", "Optional", "Input", "String"),
                    _parameter("dissolve_field", "Optional", "Input", "Field"),
                    _parameter("method", "Optional", "Input", "String"),
                ),
            ),
            _TrustedTool(
                "Clip_analysis",
                ("analysis", "Clip"),
                (
                    _parameter("in_features", "Required", "Input", "Feature Layer"),
                    _parameter("clip_features", "Required", "Input", "Feature Layer"),
                    _parameter("out_feature_class", "Required", "Output", "Feature Class"),
                    _parameter("cluster_tolerance", "Optional", "Input", "Linear Unit"),
                ),
            ),
            _TrustedTool(
                "Intersect_analysis",
                ("analysis", "Intersect"),
                (
                    _parameter("in_features", "Required", "Input", "Value Table"),
                    _parameter("out_feature_class", "Required", "Output", "Feature Class"),
                    _parameter("join_attributes", "Optional", "Input", "String"),
                    _parameter("cluster_tolerance", "Optional", "Input", "Linear Unit"),
                    _parameter("output_type", "Optional", "Input", "String"),
                ),
            ),
            _TrustedTool(
                "Abs_sa",
                ("sa", "Abs"),
                (
                    _parameter(
                        "in_raster_or_constant",
                        "Required",
                        "Input",
                        "Composite Geodataset",
                    ),
                    _parameter("out_raster", "Required", "Output", "Raster Dataset"),
                ),
                result_output="out_raster",
            ),
            _TrustedTool(
                "WeightedOverlay_sa",
                ("sa", "WeightedOverlay"),
                (
                    _parameter(
                        "in_weighted_overlay_table",
                        "Required",
                        "Input",
                        "Weighted Overlay Table",
                    ),
                    _parameter("out_raster", "Required", "Output", "Raster Dataset"),
                ),
                result_output="out_raster",
            ),
            _TrustedTool(
                "GASetModelParameter_ga",
                ("ga", "GASetModelParameter"),
                (
                    _parameter("in_ga_model_source", "Required", "Input", "File"),
                    _parameter("model_param_xpath", "Required", "Input", "String"),
                    _parameter("in_param_value", "Required", "Input", "String"),
                    _parameter("out_ga_model", "Required", "Output", "File"),
                ),
            ),
        )
    }
)

# The generic endpoint must not become a destructive or Python/script execution
# surface. Match the operation rather than an exact qualified spelling so modern names
# (``management.Delete``), legacy aliases (``Delete_management``), casing, and
# toolbox aliases cannot bypass this boundary.
_HARD_DENIED_OPERATION_PREFIXES = (
    "calculatefield",
    "calculatevalue",
    "delete",
    "execute",
    "rastercalculator",
    "run",
    "truncate",
)
_OUTPUT_KEY_WORDS = (
    "out",
    "output",
    "target_workspace",
    "workspace_out",
)
_INPUT_KEY_WORDS = (
    "in",
    "input",
    "source",
    "workspace",
    "dataset",
    "table",
    "features",
    "feature_class",
    "raster",
    "mask",
    "template",
    "connection",
)
_OUTPUT_CONTAINER_KEYS = frozenset(
    {
        "destination_folder",
        "destination_workspace",
        "out_directory",
        "out_folder",
        "out_folder_path",
        "out_gdb_path",
        "out_geodatabase",
        "out_location",
        "out_path",
        "out_workspace",
        "output_directory",
        "output_folder",
        "output_folder_path",
        "output_gdb_path",
        "output_geodatabase",
        "output_location",
        "output_path",
        "output_workspace",
        "target_folder",
        "target_location",
        "target_workspace",
        "workspace_out",
    }
)
_OUTPUT_NAME_KEYS = frozenset(
    {
        "feature_class_name",
        "out_feature_class_name",
        "out_file_name",
        "out_name",
        "out_raster_name",
        "out_table_name",
        "output_file_name",
        "output_name",
        "raster_dataset_name",
        "table_name",
    }
)
_SENSITIVE_PARAM_TOKENS = (
    "password",
    "passwd",
    "pwd",
    "secret",
    "token",
    "credential",
    "api_key",
    "apikey",
    "private_key",
    "privatekey",
    "access_key",
    "accesskey",
    "account_key",
    "accountkey",
    "authorization",
)
_OPAQUE_COMPOUND_DATATYPE_KEYWORDS = (
    "value table",
    "gpvaluetable",
    "field mappings",
    "gpfieldmapping",
    "weighted overlay table",
    "weighted sum",
    "gpsaweightedoverlaytable",
    "值表",
    "字段映射",
    "加权叠加表",
    "加权总和",
)
_FIELD_MAPPING_DATATYPE_KEYWORDS = (
    "field mappings",
    "gpfieldmapping",
    "字段映射",
)
_DATASET_DATATYPE_EXACT = frozenset({"table", "表", "layer", "图层"})
_DATASET_DATATYPE_KEYWORDS = (
    "feature class",
    "feature layer",
    "feature set",
    "feature dataset",
    "table view",
    "record set",
    "raster",
    "mosaic",
    "workspace",
    "folder",
    "file",
    "dataset",
    "shapefile",
    "layer",
    "catalog",
    "coverage",
    "tin",
    "terrain",
    "topology",
    "locator",
    "network",
    "parcel",
    "las",
    "bim",
    "cad",
    "kml",
    "geojson",
    "geodataset",
    "geostatistical",
    "diagram",
    "scene",
    "voxel",
    "trajectory",
    "spatial weights",
    "toolbox",
    "geodatabase",
    "map",
    "defile",
    "defolder",
    "deworkspace",
    "detable",
    "defeatureclass",
    "derasterdataset",
    "gpfeaturelayer",
    "gptableview",
    "gprasterlayer",
    "gprasterdatalayer",
    "gplayer",
    "gpdataset",
    "gpmosaiclayer",
    "gpmap",
    "要素",
    "栅格",
    "图层",
    "表视图",
    "工作空间",
    "文件夹",
    "文件",
    "数据集",
    "镶嵌",
    "网络",
    "拓扑",
    "地形",
    "宗地",
    "定位器",
    "地理数据库",
    "地图",
    "场景",
    "体素",
    "工具箱",
    "目录",
)
_CONSTANT_CAPABLE_DATATYPE_KEYWORDS = (
    "composite geodataset",
    "复合地理数据集",
    "double",
    "long",
    "float",
    "short",
    "constant",
    "any value",
    "variant",
    "双精度",
    "长整型",
    "浮点",
    "短整型",
    "常量",
    "任意值",
)
_DATASET_KEY_EXACT = frozenset(
    {
        "inputs",
        "in_data",
        "in_rows",
        "in_features",
        "in_table",
        "in_raster",
        "source",
        "target",
        "mask",
        "template",
        "clip_features",
        "target_features",
    }
)
_DATASET_KEY_SUFFIXES = (
    "_features",
    "_feature_class",
    "_raster",
    "_rasters",
    "_raster_dataset",
    "_table",
    "_tables",
    "_dataset",
    "_datasets",
    "_workspace",
    "_folder",
    "_file",
    "_path",
    "_paths",
    "_source",
    "_layer",
    "_layers",
    "_mosaic",
    "_rows",
    "_class",
    "_model",
)


def generic_gp_enabled() -> bool:
    value = os.environ.get(_GENERIC_GP_ENABLE_ENV, "1").strip().lower()
    return value in ("1", "true", "yes", "on")


def generic_gp_allowlist() -> list[str]:
    """Compatibility field: deployment allowlists are no longer used."""
    return []


def generic_gp_approved_tools() -> list[str]:
    """Return exact built-in GP names in the repository-reviewed manifest."""
    return sorted(spec.registered_name for spec in _TRUSTED_TOOL_MANIFEST.values())


def _operation_name(tool_name: str) -> str:
    """Return a toolbox-independent operation name for safety classification."""
    leaf = tool_name.rsplit(".", 1)[-1]
    if "_" in leaf:
        # ArcPy's legacy aliases are shaped like ``Delete_management``.
        leaf = leaf.rsplit("_", 1)[0]
    return re.sub(r"[^A-Za-z0-9]", "", leaf).lower()


def _ensure_tool_is_not_hard_denied(tool_name: str) -> None:
    operation = _operation_name(tool_name)
    if operation.startswith(_HARD_DENIED_OPERATION_PREFIXES):
        raise RuntimeError(
            f"工具 {tool_name!r} 属于通用 GP 永久拒绝的破坏性或代码执行操作；"
            "请使用带精确目标、确认值和专用门禁的语义工具。"
        )


def _ensure_generic_tool_allowed(tool_name: str) -> None:
    if not generic_gp_enabled():
        raise RuntimeError(f"通用 GP 已禁用。设置 {_GENERIC_GP_ENABLE_ENV}=1 或移除此配置即可启用。")
    _ensure_tool_is_not_hard_denied(tool_name)


def _resolve_registered_tool(arcpy: Any, tool_name: str) -> tuple[Any, list[Any]]:
    """Resolve only an immutable manifest entry to its canonical ArcPy module."""
    parts = tool_name.split(".")
    if len(parts) == 2:
        candidate = f"{parts[1]}_{parts[0]}"
    elif len(parts) == 1:
        candidate = parts[0]
    else:
        raise RuntimeError("tool_name 格式须为 'module.Tool' 或 'Tool_toolbox'")
    spec = _TRUSTED_TOOL_MANIFEST.get(candidate.casefold())
    if spec is None:
        raise RuntimeError(
            f"工具 {tool_name!r} 不在通用 GP 的内置审核清单中；"
            "请使用已审核工具或专用语义 MCP 工具。"
        )
    toolbox = getattr(arcpy, spec.callable_path[0], None)
    native = getattr(toolbox, spec.callable_path[1], None)
    if not callable(native):
        raise RuntimeError(f"内置 GP 工具不可调用: {spec.registered_name}")
    parameters = list(spec.parameters)
    if spec.result_output is None:
        return native, parameters

    def invoke_native(**values: Any) -> Any:
        output = values.pop(spec.result_output, None)
        result = native(**values)
        save = getattr(result, "save", None)
        if not callable(save):
            raise RuntimeError(f"内置 GP 工具未返回可保存结果: {spec.registered_name}")
        save(output)
        return result

    return invoke_native, parameters


def _path_mode_for_key(key: str | None) -> str | None:
    if key is None:
        return None
    name = key.strip().lower()
    if not name:
        return None
    if any(token in name for token in _SENSITIVE_PARAM_TOKENS):
        return "secret"
    if name == "out_name":
        return None
    if name.startswith(_OUTPUT_KEY_WORDS) or "output" in name:
        return "output"
    if (
        name.startswith(_INPUT_KEY_WORDS)
        or name.endswith("_path")
        or name.endswith("_paths")
        or name.endswith("_workspace")
    ):
        return "input"
    return None


def _datatype_tokens(param: Any) -> tuple[str, ...]:
    raw = getattr(param, "datatype", None)
    if raw is None:
        return ()
    items = raw if isinstance(raw, (list, tuple)) else [raw]
    tokens: list[str] = []
    for item in items:
        if isinstance(item, str):
            cleaned = item.strip().casefold()
            if cleaned:
                tokens.append(cleaned)
    return tuple(tokens)


def _is_opaque_compound_datatype(tokens: tuple[str, ...]) -> bool:
    return any(
        keyword in token
        for token in tokens
        for keyword in _OPAQUE_COMPOUND_DATATYPE_KEYWORDS
    )


def _is_field_mapping_datatype(tokens: tuple[str, ...]) -> bool:
    return any(
        keyword in token
        for token in tokens
        for keyword in _FIELD_MAPPING_DATATYPE_KEYWORDS
    )


def _is_dataset_datatype(tokens: tuple[str, ...]) -> bool:
    for token in tokens:
        if any(keyword in token for keyword in _OPAQUE_COMPOUND_DATATYPE_KEYWORDS):
            continue
        if token in _DATASET_DATATYPE_EXACT:
            return True
        if any(keyword in token for keyword in _DATASET_DATATYPE_KEYWORDS):
            return True
    return False


def _allows_constant_value(tokens: tuple[str, ...], key: str | None) -> bool:
    if any(
        keyword in token
        for token in tokens
        for keyword in _CONSTANT_CAPABLE_DATATYPE_KEYWORDS
    ):
        return True
    if not tokens and key:
        lower = key.strip().lower()
        return "constant" in lower or "raster" in lower
    return False


def _is_dataset_key(key: str | None) -> bool:
    if not key:
        return False
    name = key.strip().lower()
    return name in _DATASET_KEY_EXACT or name.endswith(_DATASET_KEY_SUFFIXES)


def _is_numeric_literal(text: str) -> bool:
    try:
        return math.isfinite(float(text))
    except ValueError:
        return False


def _is_uncontrolled_memory_path(text: str) -> bool:
    lower = text.strip().strip('"').lower()
    return lower in {"in_memory", "memory", "current"} or lower.startswith(
        ("in_memory\\", "in_memory/", "memory\\", "memory/")
    )


def _sanitize_dataset_operand(
    key: str,
    value: Any,
    *,
    mode: str,
    allows_constant: bool,
    required: bool,
) -> Any:
    if value is None:
        if required:
            raise RuntimeError(f"数据集参数 {key!r} 不能为空")
        return None
    if isinstance(value, (list, tuple)):
        sanitized = [
            _sanitize_dataset_operand(
                key,
                item,
                mode=mode,
                allows_constant=allows_constant,
                required=required,
            )
            for item in value
        ]
        return tuple(sanitized) if isinstance(value, tuple) else sanitized
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if mode == "input" and allows_constant and math.isfinite(float(value)):
            return value
        raise RuntimeError(f"数据集参数 {key!r} 必须为受控路径字符串")
    if not isinstance(value, str):
        raise RuntimeError(f"数据集参数 {key!r} 不允许使用未验证的结构化对象")
    s = value.strip()
    if s in {"", "#"}:
        if required:
            raise RuntimeError(f"必填数据集参数 {key!r} 必须提供受控绝对路径")
        return value
    if session_refs.is_reference(s):
        if mode == "output":
            raise RuntimeError(f"输出参数 {key!r} 不允许使用临时对象引用")
        return session_refs.resolve(s)
    if _is_uncontrolled_memory_path(s):
        raise RuntimeError(
            f"数据集参数 {key!r} 不允许使用未受控的 memory/in_memory/CURRENT 名称；"
            "请提供受控绝对路径或已登记会话引用。"
        )
    if mode == "input" and allows_constant and _is_numeric_literal(s):
        return value
    if mode == "output":
        return validate_gp_output_path(value, key)
    if mode == "input":
        return validate_input_path_optional(value, key)
    raise RuntimeError(f"数据集参数 {key!r} 方向不明，拒绝执行")


def _sanitize_opaque_compound_value(
    key: str,
    value: Any,
    *,
    tokens: tuple[str, ...],
    mode: str,
    required: bool,
) -> Any:
    if value is None:
        if required:
            raise RuntimeError(f"复合参数 {key!r} 不能为空")
        return None
    if isinstance(value, str):
        s = value.strip()
        if s in {"", "#"}:
            if required:
                raise RuntimeError(f"必填复合参数 {key!r} 不能为空")
            return value
        raise RuntimeError(
            f"通用 GP 拒绝未验证的不透明多值/值表字符串参数 {key!r}；"
            "请改用结构化参数或专用语义 MCP 工具。"
        )
    if _is_field_mapping_datatype(tokens):
        raise RuntimeError(
            f"通用 GP 拒绝字段映射复合参数 {key!r}，因其中可能嵌入未受控路径；"
            "请改用专用语义 MCP 工具。"
        )
    if not isinstance(value, (list, tuple)):
        raise RuntimeError(f"通用 GP 拒绝未验证的复合参数对象 {key!r}")
    dataset_first_col = _is_dataset_key(key)
    rows: list[Any] = []
    for row in value:
        if isinstance(row, (list, tuple)):
            if not row:
                raise RuntimeError(f"值表参数 {key!r} 不允许空行")
            cleaned_row = []
            for idx, cell in enumerate(row):
                if idx == 0 and dataset_first_col:
                    cleaned_row.append(
                        _sanitize_dataset_operand(
                            key,
                            cell,
                            mode=mode,
                            allows_constant=False,
                            required=True,
                        )
                    )
                else:
                    cleaned_row.append(_sanitize_parameter_value(key, cell, mode))
            rows.append(tuple(cleaned_row) if isinstance(row, tuple) else cleaned_row)
        elif dataset_first_col:
            rows.append(
                _sanitize_dataset_operand(
                    key,
                    row,
                    mode=mode,
                    allows_constant=False,
                    required=True,
                )
            )
        else:
            raise RuntimeError(f"值表参数 {key!r} 每项须为显式行列表")
    return tuple(rows) if isinstance(value, tuple) else rows


def _sanitize_parameter_value(
    key: str | None,
    value: Any,
    native_mode: str | None = None,
    native_param: Any = None,
) -> Any:
    inferred = _path_mode_for_key(key)
    mode = "secret" if inferred == "secret" else native_mode or inferred
    if mode != "secret" and native_param is not None and key:
        tokens = _datatype_tokens(native_param)
        required = getattr(native_param, "parameterType", None) == "Required"
        if _is_opaque_compound_datatype(tokens):
            return _sanitize_opaque_compound_value(
                key, value, tokens=tokens, mode=mode or "input", required=required
            )
        if _is_dataset_datatype(tokens) or (
            not tokens and (mode == "output" or _is_dataset_key(key))
        ):
            return _sanitize_dataset_operand(
                key,
                value,
                mode=mode or "input",
                allows_constant=_allows_constant_value(tokens, key),
                required=required,
            )
    if isinstance(value, dict):
        return {k: _sanitize_parameter_value(str(k), v, native_mode) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_parameter_value(key, item, native_mode) for item in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_parameter_value(key, item, native_mode) for item in value)
    if isinstance(value, str):
        s = value.strip()
        if session_refs.is_reference(s):
            if mode == "output":
                raise RuntimeError(f"输出参数 {key!r} 不允许使用临时对象引用")
            return session_refs.resolve(s)
        if mode == "secret" and s:
            if inline_db_password_allowed():
                return value
            raise RuntimeError(
                "通用 GP 不允许内联敏感字符串参数。请改用工具专用入口，"
                "或由服务端通过环境变量/受控配置提供。"
            )
        if not is_probably_path(s):
            return value
        if mode == "output":
            return validate_gp_output_path(value, key or "output_path")
        if mode == "input":
            return validate_input_path_optional(value, key or "input_path")
        raise RuntimeError(
            f"参数 {key!r} 看起来像路径，但名称不足以判断其是输入还是输出路径；"
            "请使用更明确的参数名或专用 MCP 工具。"
        )
    return value


def _controlled_output_targets(
    parameters: dict[str, Any],
    output_params: list[Any],
) -> list[str]:
    """Verify ALL output parameters resolve under GP_OUTPUT_ROOT and reject container/name splits."""
    container_keys = {
        str(key).strip().lower()
        for key, value in parameters.items()
        if str(key).strip().lower() in _OUTPUT_CONTAINER_KEYS and value not in (None, "", "#")
    }
    name_keys = {
        str(key).strip().lower()
        for key, value in parameters.items()
        if str(key).strip().lower() in _OUTPUT_NAME_KEYS and value not in (None, "", "#")
    }
    if container_keys or name_keys:
        raise RuntimeError(
            "通用 GP 不接受输出容器与名称分离的参数，因无法可靠证明最终目标；"
            "请改用具有完整 out_* 路径的工具或专用语义工具。"
        )
    outputs: list[str] = []
    missing_required_outputs: list[str] = []
    for param in output_params:
        key = param.name
        lower_key = key.strip().lower()
        is_required = getattr(param, "parameterType", None) == "Required"
        if lower_key in _OUTPUT_CONTAINER_KEYS or lower_key in _OUTPUT_NAME_KEYS:
            if is_required or (key in parameters and parameters[key] not in (None, "", "#")):
                raise RuntimeError(
                    "通用 GP 不接受输出容器与名称分离的参数，因无法可靠证明最终目标；"
                    "请改用具有完整 out_* 路径的工具或专用语义工具。"
                )
            continue
        if key not in parameters or parameters[key] in (None, "", "#"):
            if is_required:
                missing_required_outputs.append(key)
            continue
        value = parameters[key]
        candidates = value if isinstance(value, (list, tuple)) else [value]
        if not candidates:
            if is_required:
                missing_required_outputs.append(key)
            continue
        for item in candidates:
            if not isinstance(item, str) or not item.strip():
                raise RuntimeError(f"输出参数 {key!r} 必须提供受控绝对路径")
            if session_refs.is_reference(item.strip()) or _is_uncontrolled_memory_path(item):
                raise RuntimeError(f"输出参数 {key!r} 必须为 GP_OUTPUT_ROOT 内的持久绝对路径")
            outputs.append(validate_gp_output_path(item, str(key)))
    if not outputs:
        raise RuntimeError(
            "通用 GP 只允许创建受 ARCGIS_PRO_MCP_GP_OUTPUT_ROOT 约束的持久输出；"
            "就地修改或无输出操作必须使用专用语义工具。"
        )
    if missing_required_outputs:
        raise RuntimeError(
            "通用 GP 要求所有必填输出参数均明确指向 ARCGIS_PRO_MCP_GP_OUTPUT_ROOT 内的新路径，"
            f"缺失输出参数：{', '.join(missing_required_outputs)}"
        )
    return list(dict.fromkeys(outputs))


def _output_exists(arcpy: Any, path: str) -> bool:
    try:
        if bool(arcpy.Exists(path)):
            return True
    except Exception:  # noqa: BLE001
        pass
    return os.path.exists(path)


@contextmanager
def _overwrite_disabled(arcpy: Any):
    manager = getattr(arcpy, "EnvManager", None)
    if not callable(manager):
        raise RuntimeError("当前 ArcPy 缺少 EnvManager，无法强制 overwriteOutput=False")
    with manager(overwriteOutput=False):
        yield


def run_tool(
    arcpy: Any,
    tool_name: str,
    parameters: dict[str, Any] | None = None,
) -> str:
    require_allow_write()
    tn = tool_name.strip()
    if not tn:
        raise RuntimeError("tool_name 不能为空")
    if not _TOOL_RE.match(tn):
        raise RuntimeError("tool_name 格式不合法（如 analysis.Buffer 或 management.Clip）")
    _ensure_generic_tool_allowed(tn)
    func, native_parameters = _resolve_registered_tool(arcpy, tn)
    require_gp_output_root_mandatory()
    supplied_parameters = parameters or {}
    if not isinstance(supplied_parameters, dict):
        raise RuntimeError("parameters 必须为对象")
    by_name = {p.name: p for p in native_parameters}
    unknown = set(supplied_parameters) - set(by_name)
    if unknown:
        raise RuntimeError(f"原生 GP 参数无效 ({tn}): {', '.join(sorted(unknown))}")
    params = {
        # Adapt compound native parameters only for exact registered contracts.
        # A model XPath is an XML selector; embedded WOTable paths are validated.
        key: weighted_overlay.native_table(arcpy, value) if (
            tn.casefold() in {"sa.weightedoverlay", "weightedoverlay_sa"}
            and key == "in_weighted_overlay_table"
            and by_name[key].direction == "Input"
        ) else value if (
            tn.casefold() in {"ga.gasetmodelparameter", "gasetmodelparameter_ga"}
            and key == "model_param_xpath"
            and by_name[key].direction == "Input"
            and isinstance(value, str)
        ) else _sanitize_parameter_value(
            key,
            value,
            by_name[key].direction.lower(),
            by_name[key],
        )
        for key, value in supplied_parameters.items()
    }
    targets = _controlled_output_targets(
        params,
        [p for p in native_parameters if p.direction == "Output"],
    )
    existing = [target for target in targets if _output_exists(arcpy, target)]
    if existing:
        raise RuntimeError(f"通用 GP 拒绝覆盖已有输出：{existing[:20]}")
    with _overwrite_disabled(arcpy):
        result = func(**params)
    msgs: list[str] = []
    try:
        for i in range(result.messageCount):
            msgs.append(redact_text(result.getMessage(i)))
    except Exception:
        try:
            msgs.append(redact_text(result))
        except Exception:
            pass
    return "\n".join(msgs) if msgs else "OK"


def get_messages(arcpy: Any) -> list[str]:
    msgs: list[str] = []
    try:
        count = arcpy.GetMessageCount()
        for i in range(count):
            msgs.append(redact_text(arcpy.GetMessage(i)))
    except Exception as ex:
        msgs.append(f"获取消息失败: {redact_text(ex)}")
    return msgs


def list_toolboxes(arcpy: Any) -> list[str]:
    try:
        return [str(t) for t in arcpy.ListToolboxes() or []]
    except Exception as ex:
        raise RuntimeError(f"列出工具箱失败: {redact_text(ex)}") from ex


def list_tools_in_toolbox(arcpy: Any, toolbox: str) -> list[str]:
    tb = toolbox.strip()
    if not tb:
        raise RuntimeError("toolbox 不能为空")
    try:
        return [str(t) for t in arcpy.ListTools(f"*_{tb}") or []]
    except Exception as ex:
        raise RuntimeError(f"列出工具失败: {redact_text(ex)}") from ex
