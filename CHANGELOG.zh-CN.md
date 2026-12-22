# 更新日志

本文件记录该项目的重要变更。

英文版: [`CHANGELOG.md`](./CHANGELOG.md)

## [Unreleased]

## [3.1.0] - 2026-12-22

### 新增
- `arcgis_pro_raster_info` 可选统计单波段栅格的有效像元，并为投影坐标系报告有效像元的平面面积。

### 改进
- 按当前工具配置延迟加载模块，重复请求可复用已确认的窗口快照。
- 减少 ArcPy 游标和工作空间的重复读取。等待视图刷新时仍可取消任务或续租。

### 修复
- 统一 MCP 协议返回格式，数据源不支持偏移量时仍能正确分页。
- Network Analyst 许可保留至 MCP 宿主进程退出，避免在路径、最近设施、OD 成本矩阵或服务区求解后立即归还许可，导致 ArcGIS Pro 3.6 的 Python 进程在返回结果前意外退出。

### 安全
- 通用 GP 现在只授权不可变的内置审核清单，清单固定 Esri 系统工具及参数契约。审核名称只分发到 ArcPy 系统工具箱的规范模块；`ListTools` 动态条目、`GetParameterInfo` 元数据和顶层生成别名不能再引入工程、用户、脚本、模型、导入或第三方实现。能力响应通过 `generic_gp_approved_tools` 返回准确清单。

## [3.0.0] - 2026-11-30

### 多 ArcGIS Pro 窗口
- Python宿主按进程和会话独立发布私有记录，默认端口冲突时自动分配空闲回环端口；显式固定端口仍严格执行。
- 新增 `arcgis_pro_list_windows`、`arcgis_pro_select_window`。现有工程工具支持 `CURRENT:进程号`，逐次调用独立路由和确认，支持同一MCP连接并行请求不同窗口。
- 窗口状态、任务状态和取消、变化等待、断开工具支持指定进程。目标含糊、断开、重启或切换工程时拒绝请求，不自动改连其他窗口。
- 增加双窗口鉴权HTTP与并行隔离回归测试，保留协议v4的会话/工程检查、私有ACL验证及原有单窗口接口。

### GIS 可靠性
- 通用 GP 为原生加权叠加增加结构化 JSON WOTable，校验内嵌路径、权重、评价尺度和值映射。
- 通用 GP 将地统计模型参数的 XPath 正确作为 XML 选择器传递；输入、输出模型文件仍须满足路径根限制。
- 输出路径准备不再在地理数据库或数据库连接文件内部创建普通目录，避免遮蔽原生目录中的数据集。
- 拓扑规则删除保留原生错误，不再回退到固定的对象类编号；调用时需提供当前拓扑中的准确规则标识。
- 新增 `arcgis_pro_analysis_asset_info`、`arcgis_pro_gp_clip_raster_checked` 和 `arcgis_pro_analysis_result_status`：文件模式裁剪、固定输入版本、明确范围、完整像元覆盖检查和不可重复执行的运行 UUID。
- 重分类新增 `remap_mode=RANGE|VALUE` 和 `missing_values=DATA|NODATA|ERROR`。`ERROR` 在执行前扫描支持的 GeoTIFF，且要求 `reclass_field=Value`（不区分大小写）；不能用像元值验证栅格属性字段映射，因此拒绝这类字段。
- Clip 和 ExtractByMask 新增局部 `environment` 参数，支持 `UNSET`、`CLEAR`、`VALUE`；ZonalStatisticsAsTable 显式提供 `ignore_nodata=DATA|NODATA`。
- 存在性验证显式标记为 `EXISTENCE_ONLY` / `NOT_CHECKED`，不授予结果进入下游分析的资格。
- 校验规范 UUID、资产必填字段、有效值策略、矩形范围和已存报告结构；能力声明直接读取实现中的检查器版本与必需检查项。
- 为 checked 契约、版本失效、UUID 复用、重分类映射、裁剪范围和 NoData 策略增加普通 CI 测试，无需 ArcPy 或 GDAL；原生集成测试仍需显式开启。详见[实现与限制](docs/GIS_RELIABILITY.md)。

### 破坏性变更
- `arcgis_pro_gp_raster_calculator` 的栅格表达式现在必须提供 `input_rasters` 变量绑定。将 `Raster("C:/allowed/input.tif") * 2` 或带引号的图层名表达式迁移为 `expression="x * 2"`、`input_rasters={"x": "C:/allowed/input.tif"}`，路径应替换为已配置允许根内的绝对路径。
- 表达式采用受限语法，拒绝任意 Python、内嵌文件读取和自动猜测路径。包装器调用 `arcpy.ia.RasterCalculator(rasters, input_names, expression)` 并显式保存返回的栅格，不再重试另一套签名。
- checked 裁剪不再把显式传入的空或格式错误的 `validity` 当成默认值。省略该参数可使用原始值空间；也可明确提供 `{"value_space": "RAW"}` 或 `{"value_space": "PHYSICAL"}` 及所需阈值。

### 变更
- 文件模式 GP 默认优先通过 `arcgis_pro_gp_run_tool` 执行原生工具。未设置 `ARCGIS_PRO_MCP_ENABLE_GENERIC_GP` 时默认开启，不再要求部署工具白名单，旧 `ARCGIS_PRO_MCP_GENERIC_GP_ALLOWLIST` 配置不再生效。已有客户端显式设为 `0` 时，需要删除该配置或改成 `1`。原生 `module.Tool` 和 `Tool_toolbox` 名称均从 ArcPy 注册目录解析；写入权限、输出根、新输出检查和禁止操作检查仍生效，CURRENT/SDK 与质量检查工作流保留各自契约。能力响应新增 `generic_gp_allowlist_required=false`、`preferred_gp_execution=native_generic`，兼容字段 `generic_gp_allowlist` 固定返回空列表。
- 未设置 `ARCGIS_PRO_MCP_ALLOW_WRITE` 时，普通工程、地图和数据写入现在默认启用；
  设为 `0`、`false`、`no` 或 `off` 可切换为只读。破坏性、CIM、企业维护、发布和
  SDK 编辑门禁仍默认关闭。
- 新增 `ARCGIS_PRO_MCP_TOOL_PROFILE` 控制启动时注册的工具子集：默认 `full`（460 个工具，`tools/list` 约 492 KB），支持 `core`（60 个高频核心工具，约 52 KB）及按域逗号组合/别名（如 `core,editing,raster`），非法值失败关闭；`arcgis_pro_environment_info` 与 `arcgis_pro_server_capabilities` 现返回 `tool_profile`、`available_tool_profiles` 和 `registered_tool_count`。
- 将 `arcgis_pro_mcp/server.py` 拆分为 `arcgis_pro_mcp/tools/` 下 10 个领域模块，保留 `server.py` 作为向后兼容的门面与注册编排器；消除冷启动二次 Pydantic schema 构建与 MCP 调用重复脱敏/三次 JSON 编解码，提取共享脱敏助手 `arcgis_pro_mcp/_gp_common.py`，并为 `_PROJECT_CACHE`、`session_refs` 和 SDK `_SESSIONS` 增加线程安全的有界 LRU/TTL 淘汰机制。
- CI 测试矩阵新增 Python 3.13，并启用 Ruff 对 `*.pyt` 文件的检查（`extend-include = ["*.pyt"]`）。
- 为 `arcgis_pro_server_capabilities` 新增 `compact=True`（以及 `include_tool_list` / `include_tool_policy`）轻量化策略与计数探测；新增 `ARCGIS_PRO_MCP_HOST_STATE_DIR` 私有状态目录显式覆盖与 `ARCGIS_PRO_MCP_ALLOW_UNROOTED_CURRENT`（配置 `ARCGIS_PRO_MCP_PROJECT_ROOTS` 时显式放行未在根内的 `CURRENT` 工程）；并为 `ARCGIS_PRO_MCP_GP_OUTPUT_ROOT` 下的本地 FileGDB 开放受控就地 `arcgis_pro_add_global_ids(confirm=True)`。

### 安全
- 加固 `paths.py`，统一拦截分号（`;`）、ASCII 控制字符、NTFS 备用数据流（ADS）、Windows 设备路径前缀、无根目录约束的 UNC 路径及写入 `.sde`/`.ags` 容器内部；在 `gp_convert.py` 中强制执行 `validate_output_name` 与最终目标路径校验；在 `gp_generic.py` 中扩展敏感参数键与输出容器别名覆盖。
- 加固 `publishing.py`，打包/发布前校验 `.sddraft` XML 与 `.sd` 压缩包清单（拦截 XXE 与超大文件）并向 `UploadServiceDefinition` 显式传递覆盖与共享参数，防止预制工件绕过公开共享或覆盖门禁；扩展文本内任意位置的 URL 内嵌凭据检测。
- 在 `redaction.py` 与 C# `SecretRedactor.cs` 中扩展前缀凭据键脱敏；在 `private_state.py` 中加固 Windows DACL 逐条 ACE 校验、关闭 `lstat`/`fstat` TOCTOU 窗口、为 `.tmp` 增加随机后缀及 Windows `os.replace` 有界重试，并在 `sdk_bridge.py` 中复用 `private_state` ACL/重解析点校验。
- 深化窗口路由、路径边界、通用 GP/编辑与脱敏安全加固：已选默认窗口断开时保持失败关闭钉住而不静默回退；回环桥接客户端使用禁止 3xx 重定向的 HTTP opener；为 `publishing.py` `.sd` 归档增加私有暂存与严格 ZIP/清单防 TOCTOU 校验；在 `paths.py` 中强化 `realpath` 后的 `.sde`/`.ags` 校验、拦截 Win32 尾随点/空格并返回规范路径；收紧 `gp_generic.py` 的 Input/Output 方向与容器校验；在 `editing.py` 中加入 OID 集合锁与确认令牌自过期清理；在 `session_refs.py` 中补齐淘汰清理；在 `redaction.py` 与 `SecretRedactor.cs` 中扩展转义引号、URL 编码键名与 `cookie` 头脱敏。

### 修复
- 栅格、布局、编辑与发现链路可靠性修复：在 `raster_checked.py` / `raster_runtime.py` 中兼容整型 GeoTIFF `.tif.vat.dbf` 属性表并修正 checked-clip 边界平局 QA；为 `create_layout` 增加页面单位范围校验并在图层变更前检查图层能力；为 `raster_info` 增加快速元数据路径并为 `sdk_bridge_status` 增加快速只读发现；在 `_open_project` 导入 `arcpy` 前预校验工程路径；将 Arcade 校验器升级为词法扫描器；并在 `da_read.py` / `live_analysis.py` 中补充几何预检与截断元数据。
- 多窗口可靠性与目录同步：宿主重启或断开时精准清理 `_SELECTED_WINDOW` 避免 `host_status` 死锁；全链路强制执行 `ARCGIS_PRO_MCP_HOST_PORT` 精确端口钉住；回环窗口请求绕过系统与环境变量 HTTP 代理；并发探测并安全清理已退出 PID 的残留状态文件；将 `pro_host.py` `/events` 100ms 轮询升级为 `threading.Condition`；对齐 `arcgis_pro_server_capabilities`（`tools_require_allow_write` / `tools_require_window`）与 `tool_protocol.py`；在 `gp_allowlist.list_registered_gp_tools()` 补齐遗漏的 16 个已注册 GP 工具。
- 运行期正确性与热路径修复：`da_write.delete_selected` 前通过上下文管理器关闭 `SearchCursor`；为 `editing.py` 增加一次性 nonce 防重放及 `startOperation()` 异常安全清理；删除关系类前校验 `dataType == "RelationshipClass"`；修复 `live_analysis.py` 4 处错误 ArcPy 模块名并对超大单元格/几何做安全截断；消除 `da_read.py` 重复 `ListFields` 调用；在 `gp_raster.py` 像素扫描前快速校验栅格缩放/偏移；在 `raster_checked.py` 显式配置 GDAL/OSR 异常模式。
- 独立 MCP 服务现在使用专用 UTF-8 协议管道，并将原生标准输出诊断转到标准错误流，避免 ArcPy 本地编码消息、Win32 输出或脚本关闭 Python 标准输入破坏 JSON-RPC 通信。
- 原生 GP 分发在缺少 ArcPy 顶层别名时，改用 `arcpy.gp` 调用已注册的 Spatial/Image Analyst 工具，按原生参数顺序传递并保留可选参数空位；执行前拒绝未知参数名。
- 通用 GP 按原生参数方向元数据校验路径并识别输出，支持 `clip_features`、`erase_features`、`target_features`、`near_features` 等输入名称，仍执行已配置的路径根限制。
- 原生 RasterCalculator 的原始代码表达式不通过通用入口开放；继续使用带显式栅格绑定和表达式校验的专用计算器。
- ArcGIS Pro 工具箱启动器现在会自动发现仓库本地 `.arcgis-pro-mcp-deps` 中的
  FastMCP，并在依赖缺失时给出有效的 `python.exe -m pip --target` 修复命令，
  不再错误建议使用 `ArcGISPro.exe -m pip`。
- `arcgis_pro_close_views` 现在拒绝关闭当前活动视图所属类别；在前台 `CURRENT`
  宿主中关闭最后一个活动地图/布局视图可能终止宿主或导致 ArcGIS Pro 3.6 崩溃。
- 修复 ArcGIS Pro 3.6 工程与数据兼容性：正确处理 `insertLayer` 返回单个图层、
  空选择集返回 `None`、表选择计数核验、字段别名写入前释放方案锁、容器级方案锁
  假阴性、拓扑规则移除令牌以及拓扑参与者名称。
- 修复 ArcGIS Pro 3.6 分析兼容性：支持本地化 Network Analyst 子图层名、定位器
  属性与字段映射、整数栅格重分类、TopoToRaster 类型化高程输入，以及
  `GenerateTessellation` 生成式包装器的空间参考签名。
- Spatial Analyst 许可在 MCP 宿主生命周期内保持签出，避免已保存栅格结果后立即
  `CheckInExtension` 导致 ArcGIS Pro 3.6 进程崩溃；其他扩展许可仍在每次调用后归还。
- 属性规则清单核验现在会规范化 Pro 3.6 的“不适用”严重性哨兵值，并忽略由 ArcGIS
  管理的求值顺序重排，同时继续严格比较其余规则属性。
- 标注字体更新现在会解包 Pro 3.6 的 `CIMSymbolReference` 文本符号；命名 Utility
  Network Trace 改用受支持的 `USE_TRACE_CONFIGURATION` 值。
- SDK 上下文状态不再因二维相机返回非有限 Z 值而在 JSON 序列化时失败；ArcGIS
  SDK 访问器异常现在也会返回有界、精确到捕获步骤的错误。

## [2.0.0] - 2026-09-03

### 新增
- 新增第三种可选原生控制面 `sdk/ArcGISProMcp.AddIn`：仅 loopback 发现、
  每次加载随机凭据、独占短工程租约、活动上下文 generations、仅元数据事件、
  相机/时间/表窗格命令、可确认 DrawComplete 的刷新、原生 `EditOperation`
  要素写入、Undo/Redo/保存/丢弃，以及可取消的 typed GP 作业。Python MCP
  封装不会向模型暴露 bearer 或 lease secret。
- 受控 MCP 工具面扩展到 400+，并改为运行时动态编目。新增聚焦模块覆盖工程
  导入/导出与连接修复、制图与图表、数据集/方案维护、属性完整性、符号系统、
  栅格/地图代数/水文/镶嵌、LAS、高级空间与时空建模、本地地理编码、本地网络
  分析、企业版本化、Utility Network 工作流和受门禁保护的发布。
- 新增 `arcgis_pro_tool_info` 和机器可读的逐工具策略目录，无需依赖静态工具数，
  即可查询读写分类、路径根、窗口要求、确认参数和附加门禁。
- 新增 Python 实时窗口 job 提交/状态/取消与有界变化等待，同时保持精确
  `CURRENT` 目标绑定。
- 窗口接入：运行 `接入当前窗口.pyt` 或在 ArcGIS Pro Python 窗口运行
  `接入当前窗口.py` 后，显式使用 `aprx_path=CURRENT` 的调用在当前工程执行。
  新增活动视图状态、打开/关闭地图与布局视图、实时范围/图层缩放和图层刷新工具。
- 窗口协议加入每会话令牌、协议/包版本、目标工程与 session 校验、原子状态文件、
  readiness/忙碌/队列诊断、有界任务队列、排队超时取消、停止/接收竞态保护，
  为显式配置的宿主端口隔离状态文件，并用窗口状态确认锁存 session/project，
  防止宿主重启或同端口换窗口后静默改写目标。
- 新增面向科研的空间统计模块（`arcgis_pro_mcp/gp_stats.py`），注册 14 个新 MCP
  工具：Getis-Ord Gi* 热点分析、优化热点分析、Anselin Local Moran's I 聚类与异常、
  Ripley's K 多距离空间聚类、全局 Moran's I 空间自相关、平均最近邻、OLS 普通最小二乘、
  GWR 地理加权回归、基于森林的分类与回归（训练）、中心要素、平均中心、方向分布
  （标准差椭圆）、创建随机点、生成镶嵌格网（蜂窝/网格）。诊断类工具返回地理处理
  消息以便记录统计指标；所有产出型工具沿用现有写入开关与 GP 输出根目录策略。
- 新增仓库内 Codex skill：`skills/arcgis-pro-mcp/SKILL.md`，并配套
  ArcGIS Pro 运行要求、写入/路径安全开关、MCP 工具分组与开发说明参考文档。
- 新增 `AGENTS.md` 与 `CLAUDE.md`，用于项目级 Agent 协作说明。
- 新增 `LICENSE`（MIT），并补齐 `pyproject.toml` 的包元信息（license、项目
  URL、classifiers、keywords、`dev` extras）。
- 新增 `py.typed` 标记文件，使下游类型检查器能使用包中的类型注解。
- 新增 `SECURITY.md`、`CONTRIBUTING.md`、Pull Request 模板、Bug/功能请求 Issue
  模板，以及针对 pip 与 GitHub Actions 的 `dependabot.yml`（每周更新）。
- 在 `arcgis_pro_mcp.__main__` 中新增顶层异常兜底，启动失败时输出可读提示，
  而不是裸异常堆栈。

### 修复
- Windows ACL 初始化现在会同时显式设置受保护 DACL 与当前用户 owner；在管理员
  或托管 runner 默认把新对象 owner 设为 Administrators 时，仍保持私有发现状态
  的严格失败关闭校验。
- 收紧独立通用 GP 与 CURRENT 地图分析：每次调用必须在已配置的 GP 输出根下
  创建至少一个完整目标路径；两者拒绝已有目标并强制 `overwriteOutput=False`。
  即使工具已在 allowlist 中，输出容器/名称分离、原地或无输出、破坏性和代码
  执行类操作仍会被拒绝。
- Calculate Field 仅接受经校验的纯 Arcade 表达式子集，标注表达式仅允许
  Arcade，不再暴露 Python/VB/code block 执行路径。Repair Geometry 固定使用
  `KEEP_NULL`，不会把删除空几何记录当作修复副作用。
- 地图、布局、报表、图表、工程副本以及本地发布草稿/服务定义导出现在会拒绝
  已存在路径，不再继承 ArcPy 的覆盖状态。
- Python CURRENT 发现状态迁移到当前用户私有的
  `%LOCALAPPDATA%\ArcGISProMcp\window-host`，使用原子发布、受保护 ACL/所有者
  校验、有界读取，并拒绝链接/reparse point。
- 创建数据库连接现在只允许精确白名单实例并只读取固定专用凭据变量，禁止由调用方
  指定任意环境变量或把凭据发送到任意目标；新连接文件拒绝覆盖，且默认不保存凭据。
- 镶嵌数据集 `OVERWRITE_DUPLICATES`，以及可能丢弃未保存缓存状态的文件模式工程
  release/reload，现在都要求破坏性门禁和相应精确确认。
- 选择写操作现在会将 ArcPy 派生计数与图层真实 `getSelectionSet()` 交叉核验后再
  报告成功，在实时窗口中主动请求重绘，并返回准确的选择数量/FID。图层属性改为
  检查 `Symbology.renderer` 或 `Symbology.colorizer`，不再访问不存在的
  `Symbology.type`。这修复了 Issue #6 中的假成功、窗口未同步、计数错误和符号系统报错。
- 窗口入口不再只刷新 `pro_host`、却继续沿用 ArcGIS Pro 进程内的旧模块缓存。
  现在由包外 bootstrap 在旧宿主停止后整代替换 `arcgis_pro_mcp.*`，避免新版宿主
  混用旧版 `pro_attach`、辅助模块或 FastMCP 工具注册，并修复旧代模块导致的
  `FORWARDED_ENV_KEYS` 导入失败。
- 窗口宿主不再强制开启写入或硬编码本机驱动器路径；它按调用沿用 stdio MCP 的
  allowlist 安全策略。绝对 `.aprx` 不再被静默改写为 `CURRENT`，CURRENT 失联或
  工程切换时会失败关闭。每个窗口请求只使用一个绑定的 CURRENT 工程引用。
- `arcgis_pro_list_projects` 在未配置工程/输入根目录时改为返回空清单与说明，不再抛错。
- `remove_map` / `remove_layout` 改为调用 `ArcGISProject.deleteItem`。
- 地图导出改为使用 `Map.defaultView`；热力图改为 CIM 渲染器，不再调用无效的 `HeatMapRenderer`。
- 标注表达式引擎与字体改走 CIM；`zoom_to_selection` 按选择集几何计算范围。
- DA 插入仅允许 `SHAPE@WKT` / `SHAPE@JSON` 字符串；更新禁止改 OID。
- 创建数据库连接时确保输出文件夹存在；SDE 列表包含要素数据集内的要素类。
- Dissolve 改为 `management.Dissolve`；方案锁改为 `arcpy.TestSchemaLock`；
  ExportFeatures/ExportTable 在 Pro 3.6 上回退到 Conversion 工具箱。
- Kriging 补上普通克里金模型；Ripley's K 默认 envelope 与工具域一致；
  地图框范围改走 `camera.setExtent`；图层数据源改走 `updateConnectionProperties`。
- `arcgis_pro_gp_import_csv_to_table` 不再与 `arcgis_pro_gp_table_to_table`
  完全重复。改为调用专用的 `run_import_csv_to_table`，校验输入为分隔文本文件
  （`.csv`/`.txt`/`.tab`），并使用语义更清晰的 `in_csv` 参数名。
- 修复 `arcgis_pro_gp_eliminate` 参数与底层 `EliminatePolygonPart` 不匹配的问题。原参数 `selection_type=LENGTH/AREA` 在运行时会直接报错。
- 修复 `arcgis_pro_zoom_to_selection` 不再忽略 `layer_name`，现在会按指定图层（含选择集）的范围设置地图框，而不是缩放到所有图层。
- 将服务端所有残留的 `Invalid arguments` 占位错误（selection / placement / overlap / join 枚举校验，以及 map frame / layout element / legend / text element 查找）全部替换为包含具体取值与合法集合或候选清单的可读消息。

### 变更
- 统一并澄清门禁元数据：enterprise-write 仅保护版本管理、维护和 Utility
  Network 管理；普通要素/行编辑使用 WRITE，并在适用时叠加 destructive 与
  SDK feature gate。
- 围绕三个显式执行面重写或更新 README、实时窗口架构、贡献指南、安全文档和
  共享 Agent skill：文件模式、Python `CURRENT` 协议 v4、SDK Add-In。
- skill 现同时面向 Cursor、Grok、Codex、Claude，并新增 Pro 3.6 运行时说明
  `skills/arcgis-pro-mcp/references/runtime-notes.md`。
- 将 `mcp` 依赖收紧为 `>=1.20,<2`，避免未来主版本变更导致悄悄断裂。
- CI 扩展为 Ubuntu + Windows 的 Python 3.10 / 3.11 / 3.12 矩阵，并新增独立
  的 ruff lint 任务。

### 破坏性变更
- `arcgis_pro_gp_eliminate` 参数变更：移除 `selection_type`，改为 `condition`（`AREA`/`PERCENT`/`AREA_OR_PERCENT`）、`part_area`、`part_area_percent`、`part_option`。
- `arcgis_pro_da_update_features` 移除从未生效的 `field_name` 参数，现有调用需删除该实参。
- `da_write.insert_features` 移除从未生效的 `include_geometry_wkt` 参数；几何插入一直依赖在 `fields` 中加入 `SHAPE@WKT`。

### 删除
- 删除服务端遗留的死代码 `_query_rows` / `_sanitize_order_by` / `_MAX_QUERY_WHERE` / `_MAX_QUERY_CELL`，这些在 1.0.1 已由共享的 `da_read.query_rows` 替代。

## [1.0.1] - 2026-03-25

### 新增
- 新增 `arcgis_pro_list_projects`，用于在已配置的工程根目录下发现 `.aprx` 项目。
- 新增 `arcgis_pro_remove_layout`，补齐基础 layout 生命周期操作。
- 新增 `ARCGIS_PRO_MCP_PROJECT_ROOTS`，用于将 ArcGIS Pro 工程路径与普通数据输入路径分开约束。
- 新增 `ARCGIS_PRO_MCP_ENABLE_GENERIC_GP` 和 `ARCGIS_PRO_MCP_GENERIC_GP_ALLOWLIST`，用于显式控制通用 GP 运行器。
- 为 `arcgis_pro_create_db_connection` 新增 `username_env_var` 和 `password_env_var` 参数。
- 新增单元测试，覆盖工程路径校验、通用 GP 开关与 allowlist、共享查询委托、数据库连接凭据以及项目发现行为。

### 变更
- 通用 GP 执行现在默认禁用，必须显式开启并加入 allowlist 后才能运行。
- 通用 GP 参数处理现在会对疑似输入/输出路径执行现有 MCP 根目录策略校验。
- `.aprx` 加载现在必须使用绝对路径，并根据工程根目录或输入根目录进行校验。
- `arcgis_pro_da_query_rows` 现在复用共享的 `da_read.query_rows` 实现，不再使用重复的 server 侧版本。
- `arcgis_pro_environment_info` 和 `arcgis_pro_server_capabilities` 现在会返回工程根目录和通用 GP 配置状态。
- CI 现在改为对整个包执行 `compileall`，并运行新的单元测试集。
- README 已同步更新，补充工程根目录策略、通用 GP 开关、数据库凭据建议和新增工具说明。

### 修复
- 修复 `arcgis_pro_remove_join`，现在会正确使用 `_open_project` 返回的 `arcpy` 对象。
- 修复 `arcgis_pro_mapframe_zoom_to_bookmark`，避免书签查找失败时被 `NameError` 掩盖原始异常。
- 修复查询和 server 辅助逻辑中的多处中文乱码校验提示。
- 修复 `da_read.query_rows` 的排序逻辑，`order_by` 现在会生成正确的 `ORDER BY` SQL 片段，并拒绝换行和分号注入。
- 修复 `arcgis_pro_describe` 和 `arcgis_pro_list_fields`，使其和其他数据集只读工具一样遵守输入根目录策略。
- 改进 map、layout、layer、map frame、bookmark、table、field 等对象不存在时的报错，返回候选值而不是笼统的 `Invalid arguments`。

### 安全
- 收紧通用 GP 运行器，避免其继续作为绕过受控 MCP 工具面的非受限入口。
- 默认禁止内联数据库密码；直接传 `password` 现在需要显式设置 `ARCGIS_PRO_MCP_ALLOW_INLINE_DB_PASSWORD=1`。
