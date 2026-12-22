# Changelog

All notable changes to this project will be documented in this file.

Chinese version: [`CHANGELOG.zh-CN.md`](./CHANGELOG.zh-CN.md)

## [Unreleased]

## [3.1.0] - 2026-12-22

### Added
- `arcgis_pro_raster_info` optionally counts valid pixels in single-band rasters and reports their planar area for projected coordinate systems.

### Changed
- Load tool modules on demand for the active profile and reuse confirmed window snapshots for repeated requests.
- Reduce redundant ArcPy cursor and workspace reads. Long refresh waits allow cancellation and lease renewal to proceed.

### Fixed
- Normalize MCP responses at the protocol boundary and preserve pagination when a data source cannot apply an offset.
- Keep the Network Analyst license until the MCP host exits. Returning it after a route, closest facility, OD cost matrix, or service area solve could terminate the ArcGIS Pro 3.6 Python process before the client received a response.

### Security
- Generic GP now authorizes only an immutable reviewed manifest of exact Esri built-ins and fixed parameter contracts. Approved names dispatch through canonical ArcPy system-toolbox modules; live `ListTools` entries, `GetParameterInfo` metadata, and generated top-level aliases can no longer introduce project, user, script, model, imported, or third-party implementations. Capability responses expose the exact manifest through `generic_gp_approved_tools`.

## [3.0.0] - 2026-11-30

### Multiple ArcGIS Pro windows
- Python hosts now publish independent private process/session records and automatically allocate a free loopback port when the default port is occupied. Explicit port pins remain strict.
- Add `arcgis_pro_list_windows` and `arcgis_pro_select_window`. Existing project tools accept `CURRENT:<process_id>` with call-local routing and independent target confirmation, including concurrent requests from one MCP connection.
- Window status, job status/cancel, change polling and detach support explicit process targets. Ambiguous, disconnected, restarted or project-switched hosts fail closed without redirecting to another window.
- Add authenticated two-window HTTP and concurrency regression tests; retain protocol-v4 session/project checks, private ACL validation and the existing single-window interface.

### GIS reliability
- Native Weighted Overlay now accepts a root-checked JSON WOTable with validated weights, scales and value remaps through generic GP.
- Generic GP preserves the geostatistical model-parameter XPath as an XML selector while continuing to enforce roots on input/output model files.
- Output path preparation no longer creates filesystem directories inside geodatabases or database connection files, where they can shadow catalog datasets.
- Topology rule removal preserves native errors and never substitutes a fixed object-class ID. Supply the exact rule identifier for the current topology.
- Add `arcgis_pro_analysis_asset_info`, `arcgis_pro_gp_clip_raster_checked`, and `arcgis_pro_analysis_result_status` for file-mode clipping with versioned snapshots, explicit geometry, independent full-domain QA and immutable run IDs.
- Reclassify adds `remap_mode=RANGE|VALUE` and `missing_values=DATA|NODATA|ERROR`. `ERROR` scans supported GeoTIFF inputs before execution and requires `reclass_field=Value` (case-insensitive); raster attribute fields are rejected because pixel values cannot validate their mappings.
- Clip and ExtractByMask add scoped `environment` settings with `UNSET`, `CLEAR`, and `VALUE` states. ZonalStatisticsAsTable exposes `ignore_nodata=DATA|NODATA`.
- Existence verification is explicitly labeled `EXISTENCE_ONLY` / `NOT_CHECKED` and does not qualify outputs for downstream analysis.
- Validate canonical run UUIDs, required asset fields, validity policies, rectangle bounds and stored report structure before trusting them. Capability metadata reads the current checker version and required checks from the implementation.
- Add ordinary CI tests for checked-raster contracts, version invalidation, run reuse, remap validation, clipping geometry and NoData policies. These tests require neither ArcPy nor GDAL; native integration tests remain opt-in. See [scope and limitations](docs/GIS_RELIABILITY.md).

### Breaking changes
- `arcgis_pro_gp_raster_calculator` now requires explicit `input_rasters` bindings for raster expressions. Migrate an expression such as `Raster("C:/allowed/input.tif") * 2` or a quoted layer name to `expression="x * 2"` with `input_rasters={"x": "C:/allowed/input.tif"}` (use an absolute path under your configured roots).
- Expressions use the restricted calculator grammar; arbitrary Python, embedded filesystem reads and automatic path guessing are rejected. The wrapper calls `arcpy.ia.RasterCalculator(rasters, input_names, expression)` and saves its returned raster without retrying another signature.
- Explicitly supplied empty or malformed checked-clip `validity` policies are rejected. Omit `validity` to use the default raw value space, or provide `{"value_space": "RAW"}` / `{"value_space": "PHYSICAL"}` with any declared limits.

### Changed
- Native file-based GP now defaults to `arcgis_pro_gp_run_tool`. Generic GP is enabled when `ARCGIS_PRO_MCP_ENABLE_GENERIC_GP` is unset and no longer requires a deployment tool allowlist; `ARCGIS_PRO_MCP_GENERIC_GP_ALLOWLIST` is ignored. Remove a previous explicit `0` or change it to `1` to enable existing client configurations. Native `module.Tool` and `Tool_toolbox` names resolve through the live ArcPy GP catalog. Base write permission, output roots, new-output checks and prohibited operation checks still apply; CURRENT/SDK and checked quality workflows retain their dedicated contracts. Capability responses expose `generic_gp_allowlist_required=false` and `preferred_gp_execution=native_generic`; the legacy `generic_gp_allowlist` field remains an empty list for compatibility.
- Ordinary project, map, and data writes are now enabled when
  `ARCGIS_PRO_MCP_ALLOW_WRITE` is unset. Set it to `0`, `false`, `no`, or `off`
  for a read-only deployment. Destructive, CIM, enterprise, publishing, and SDK
  edit gates remain disabled by default.
- Added `ARCGIS_PRO_MCP_TOOL_PROFILE` to control startup tool registration: defaults to `full` (460 tools, ~492 KB `tools/list`), supports `core` (60 high-leverage tools, ~52 KB) and comma-separated domain combinations/aliases (such as `core,editing,raster`), and fails closed on invalid tokens. `arcgis_pro_environment_info` and `arcgis_pro_server_capabilities` now report `tool_profile`, `available_tool_profiles`, and `registered_tool_count`.
- Split `arcgis_pro_mcp/server.py` into 10 domain modules under `arcgis_pro_mcp/tools/` while keeping `server.py` as a backwards-compatible facade and registration orchestrator. Eliminated double Pydantic schema rebuilds at cold start, eliminated duplicate full-tree redaction and triple JSON serialization on MCP calls, extracted shared redacted helpers into `arcgis_pro_mcp/_gp_common.py`, and added thread-safe bounded LRU/TTL limits for `_PROJECT_CACHE`, `session_refs`, and SDK `_SESSIONS`.
- Added Python 3.13 to the CI matrix and enabled Ruff linting for `*.pyt` files (`extend-include = ["*.pyt"]`).
- Added `compact=True` (and `include_tool_list` / `include_tool_policy`) to `arcgis_pro_server_capabilities` for lightweight policy-and-count discovery, added `ARCGIS_PRO_MCP_HOST_STATE_DIR` for explicit private window-host state directories and `ARCGIS_PRO_MCP_ALLOW_UNROOTED_CURRENT` for opt-in `CURRENT` root-bypass when `ARCGIS_PRO_MCP_PROJECT_ROOTS` is set, and enabled controlled in-place `arcgis_pro_add_global_ids(confirm=True)` on local FileGDB datasets under `ARCGIS_PRO_MCP_GP_OUTPUT_ROOT`.

### Security
- Hardened `paths.py` to reject semicolons (`;`), ASCII control characters, NTFS alternate data streams, Windows device prefixes, unrooted UNC paths, and GP writes inside `.sde`/`.ags` containers; enforced `validate_output_name` and final target validation in `gp_convert.py`; expanded sensitive parameter keys and output container aliases in `gp_generic.py`.
- Hardened `publishing.py` to inspect `.sddraft` XML and `.sd` archives (rejecting XXE/oversized manifests) and pass explicit override/sharing flags to `UploadServiceDefinition`, preventing prebuilt artifacts from bypassing public-sharing or overwrite gates; extended inline URL credential detection to scan free text.
- Extended prefixed credential key redaction across `redaction.py` and C# `SecretRedactor.cs`; hardened Windows DACL ACE verification, `lstat`/`fstat` TOCTOU checks, randomized `.tmp` writes, and bounded `os.replace` retries in `private_state.py`, and enforced `private_state` ACL/reparse-point validation in `sdk_bridge.py`.
- Additional security hardening across window routing, filesystem boundaries, GP/editing, and redaction: kept disconnected default window selections pinned fail-closed without silent fallback; replaced default HTTP openers with no-3xx-redirect openers for loopback bridges; added private TOCTOU-safe staging and strict ZIP/manifest validation for `.sd` archives in `publishing.py`; enforced post-`realpath` `.sde`/`.ags` checks, Win32 trailing-dot/space rejection, and canonical path returns in `paths.py`; tightened `gp_generic.py` Input/Output direction and container validation; hardened `editing.py` with OID-set locking and self-expiring confirmation tokens; added eviction cleanup in `session_refs.py`; and extended `redaction.py` / `SecretRedactor.cs` for escaped quotes, URL-encoded keys, and `cookie` headers.

### Fixed
- Raster, layout, editing, and discovery reliability fixes: handle integer GeoTIFF `.tif.vat.dbf` attribute tables and checked-clip boundary-tie QA in `raster_checked.py` / `raster_runtime.py`; validate `create_layout` page-unit bounds and layer capability checks before mutation; add a fast metadata path for `raster_info` and fast read-only discovery for `sdk_bridge_status`; pre-validate project paths before importing `arcpy` in `_open_project`; upgrade the Arcade validator to a full lexical scanner; and add geometry preflight and truncation metadata in `da_read.py` / `live_analysis.py`.
- Multi-window reliability and catalog sync: clear `_SELECTED_WINDOW` on host restart or detach so `host_status` recovers cleanly without deadlocking, enforce `ARCGIS_PRO_MCP_HOST_PORT` exact pinning across discovery/selection, bypass system/env HTTP proxies for loopback window traffic, prune dead-PID stale state files with concurrent probing, replace 100ms `/events` polling in `pro_host.py` with `threading.Condition`, align `arcgis_pro_server_capabilities` (`tools_require_allow_write` / `tools_require_window`) with `tool_protocol.py`, and add the 16 missing registered GP tools to `gp_allowlist.list_registered_gp_tools()`.
- Runtime correctness and hot-path fixes: close `SearchCursor` via context manager before `da_write.delete_selected`, add single-use nonce replay protection and lock-safe `startOperation()` cleanup in `editing.py`, verify `RelationshipClass` `dataType` before deletion, fix 4 wrong ArcPy module names and truncate oversized cells/geometries in `live_analysis.py`, avoid duplicate `ListFields` queries in `da_read.py`, validate raster scale/offset before pixel scans in `gp_raster.py`, and explicitly configure GDAL/OSR exception mode in `raster_checked.py`.
- The standalone MCP server now reserves separate UTF-8 protocol pipes and routes native stdout diagnostics to stderr. ArcPy's local-code-page messages, Win32 stdout writes, and scripts closing Python stdin no longer corrupt the JSON-RPC stream.
- Native GP dispatch now resolves registered Spatial/Image Analyst tools through `arcpy.gp` when a top-level ArcPy alias is absent, using native parameter order and preserving optional gaps. Unknown keyword parameters are rejected before execution.
- Generic GP now uses native parameter direction metadata for path validation and output discovery, allowing inputs such as `clip_features`, `erase_features`, `target_features`, and `near_features` without weakening configured roots.
- Raw native RasterCalculator remains outside generic GP's code-execution boundary; use the dedicated calculator with explicit raster bindings and validated expressions.
- The ArcGIS Pro toolbox bootstrap now discovers a checkout-local
  `.arcgis-pro-mcp-deps` FastMCP installation and reports a valid
  `python.exe -m pip --target` recovery command instead of the invalid
  `ArcGISPro.exe -m pip` command.
- `arcgis_pro_close_views` now rejects closing the active view category. Closing
  the last active map/layout view from the foreground `CURRENT` host could
  terminate the host or crash ArcGIS Pro 3.6.
- Fixed ArcGIS Pro 3.6 project and data interoperability: single-layer
  `insertLayer` returns, empty selections reported as `None`, table selection
  verification, field-alias schema-lock release, container-level schema-lock
  false negatives, topology rule removal tokens, and topology participant
  names are now handled using their observed ArcPy contracts.
- Fixed ArcGIS Pro 3.6 analysis compatibility for localized Network Analyst
  sublayer names, locator property/field mappings, integer raster remaps, typed
  TopoToRaster elevation inputs, and the generated `GenerateTessellation`
  spatial-reference signature.
- Spatial Analyst licenses are retained for the MCP host lifetime to avoid an
  ArcGIS Pro 3.6 process crash when checking a license in immediately after a
  saved raster result. Other extension licenses continue to be returned after
  each call.
- Attribute-rule inventory verification now normalizes the Pro 3.6
  not-applicable severity sentinel and ignores ArcGIS-managed evaluation-order
  renumbering without weakening the remaining rule comparison.
- Label font updates now unwrap Pro 3.6 `CIMSymbolReference` text symbols, and
  named Utility Network traces use the accepted
  `USE_TRACE_CONFIGURATION` value.
- SDK context status no longer fails JSON serialization when a 2D camera
  reports a non-finite Z value. Context capture also reports a bounded,
  step-specific error when an ArcGIS SDK accessor fails.

## [2.0.0] - 2026-09-03

### Added
- Added a third, optional native control surface under
  `sdk/ArcGISProMcp.AddIn`: loopback-only discovery, per-load credentials,
  exclusive short project leases, active context generations, metadata-only
  events, camera/time/table commands, DrawComplete-aware refresh, native
  `EditOperation` feature writes, Undo/Redo/save/discard, and cancellable typed
  GP jobs. Python MCP wrappers keep bearer and lease secrets opaque.
- Expanded the curated MCP surface to more than 400 dynamically catalogued
  tools. New focused modules cover project import/export and connection repair,
  cartography and charts, dataset/schema maintenance, attribute integrity,
  symbology, raster/map algebra/hydrology/mosaics, LAS, advanced spatial and
  space-time modelling, local geocoding, local network analysis, enterprise
  versioning, Utility Network workflows, and guarded publishing.
- Added `arcgis_pro_tool_info` and a machine-readable per-tool policy catalogue
  to report read/write classification, path roots, window requirements,
  confirmations, and additional gates without relying on a static tool count.
- Added Python live-window job submission/status/cancellation and bounded change
  waiting, while preserving exact `CURRENT` target binding.
- Window attach host: run `接入当前窗口.pyt` or `接入当前窗口.py` inside ArcGIS Pro.
  Calls that explicitly use `aprx_path=CURRENT` execute against the open project.
  New tools inspect/focus active views, control the live map camera, and request
  layer redraws.
- The window protocol now has a per-session token, protocol/package/target checks,
  atomic state discovery, readiness/busy/queue diagnostics, a bounded job queue,
  cancellation for requests that expire before execution, stop/admission race
  protection, isolated state files for explicitly configured host ports, and an
  explicit status-confirmed session/project latch that prevents silent retargeting.
- Added a research-focused spatial statistics module (`arcgis_pro_mcp/gp_stats.py`)
  registering 14 new MCP tools: Getis-Ord Gi* hot spots, optimized hot spots,
  Anselin Local Moran's I cluster/outlier, Ripley's K multi-distance clustering,
  Global Moran's I spatial autocorrelation, average nearest neighbor, OLS, GWR,
  forest-based classification/regression, central feature, mean center,
  directional distribution (standard deviational ellipse), create random points,
  and generate tessellation. Diagnostic tools return geoprocessing messages so
  statistical indices can be captured for reporting; all output-producing tools
  honor the existing write gate and GP output-root policy.
- Added a repo-local Codex skill at `skills/arcgis-pro-mcp/SKILL.md`, with
  references for ArcGIS Pro runtime requirements, write/path safety gates,
  grouped MCP tools, and development notes.
- Added `AGENTS.md` and `CLAUDE.md` for repository-specific agent guidance.
- Added `LICENSE` (MIT) and filled in project metadata in `pyproject.toml`
  (license, authors-friendly URLs, classifiers, keywords, dev extras).
- Added a `py.typed` marker so downstream type checkers can see the package's
  annotations.
- Added `SECURITY.md`, `CONTRIBUTING.md`, a pull-request template, bug report
  and feature request issue templates, and a `dependabot.yml` for weekly pip
  and GitHub Actions updates.
- Added top-level exception handling in `arcgis_pro_mcp.__main__` so startup
  failures print a readable message instead of a bare traceback.

### Fixed
- Windows ACL setup now assigns both the protected DACL and the current-user
  owner explicitly. This preserves fail-closed private discovery on elevated or
  hosted-runner accounts whose new objects otherwise inherit Administrators as owner.
- Hardened standalone generic GP and CURRENT map analysis so every call must
  create at least one complete path under the configured GP output root. Both
  reject existing targets and force `overwriteOutput=False`; ambiguous
  container/name outputs, in-place/no-output work, destructive operations, and
  code-execution tools are denied even when a name is allowlisted.
- Restricted Calculate Field to a validated pure-Arcade expression subset and
  label expressions to Arcade, removing Python/VB/code-block execution paths.
  Repair Geometry now always uses `KEEP_NULL` so null-geometry rows are not
  deleted as a side effect.
- Changed map/layout/report/chart/project-copy and local publishing-artifact
  exports to reject existing paths instead of inheriting ArcPy overwrite state.
- Moved Python CURRENT discovery state into the current user's private
  `%LOCALAPPDATA%\ArcGISProMcp\window-host` directory with atomic publication,
  protected ACL/owner checks, bounded reads, and link/reparse-point rejection.
- Restricted database-connection creation to exact allowlisted instances and
  fixed dedicated credential variables, preventing caller-selected environment
  reads or credential forwarding to arbitrary targets. New connection files
  reject existing outputs and do not save credentials unless explicitly confirmed.
- Added a destructive gate for mosaic `OVERWRITE_DUPLICATES`, and for releasing
  or reloading cached file-mode projects that may contain unsaved state.
- Selection writes now verify ArcPy's derived count against the layer's actual
  `getSelectionSet()` before reporting success, request a live-window redraw,
  and expose exact selected counts/FIDs. Layer properties now inspect
  `Symbology.renderer` or `Symbology.colorizer` instead of the nonexistent
  `Symbology.type` attribute. This resolves issue #6's false-success, stale-view,
  incorrect-count, and symbology diagnostics.
- Window launchers no longer reload only `pro_host` while retaining stale ArcGIS Pro
  process caches. A package-external bootstrap now replaces the complete
  `arcgis_pro_mcp.*` module generation after the old host stops, preventing new
  host code from importing old `pro_attach`, helper, or FastMCP registrations,
  including the stale-generation `FORWARDED_ENV_KEYS` import failure.
- The Pro host no longer force-enables writes or hardcodes a local drive path; it applies
  the stdio MCP client's allowlisted policy per call. Absolute `.aprx` paths are no
  longer rewritten to CURRENT, and CURRENT fails closed on disconnect or project
  switch. Each host request reuses one bound CURRENT project reference.
- `arcgis_pro_list_projects` now returns an empty inventory plus a setup note
  when no project/input roots are configured, instead of raising.
- `remove_map` / `remove_layout` now call `ArcGISProject.deleteItem`.
- Map image export uses `Map.defaultView`; heatmap rendering uses CIM instead
  of the invalid `HeatMapRenderer` name.
- Label expression engine and font updates go through CIM; zoom-to-selection
  uses the selected-feature envelope.
- DA inserts accept only `SHAPE@WKT` / `SHAPE@JSON` strings; feature updates
  reject OID fields.
- Creating a database connection now ensures the output folder exists; SDE
  listing includes feature classes inside feature datasets.
- Dissolve uses `management.Dissolve`; schema-lock uses `arcpy.TestSchemaLock`;
  ExportFeatures/ExportTable fall back to the Conversion toolbox on Pro 3.6.
- Kriging now supplies `KrigingModelOrdinary`; Ripley's K default envelope token
  matches the tool domain; MapFrame extent uses `camera.setExtent`; layer
  sources use `updateConnectionProperties`.
- `arcgis_pro_gp_import_csv_to_table` no longer silently duplicates
  `arcgis_pro_gp_table_to_table`. It now routes through a dedicated
  `run_import_csv_to_table` that validates the input is a delimited text file
  (`.csv`/`.txt`/`.tab`) and uses the clearer `in_csv` parameter name.
- Fixed `arcgis_pro_gp_eliminate` so its parameters now correctly reflect the underlying `EliminatePolygonPart` GP. The previous `selection_type=LENGTH/AREA` was incompatible with the tool and would fail at runtime.
- Fixed `arcgis_pro_zoom_to_selection` to actually honor `layer_name`. It now sets the map frame extent to the specified layer's (selection) extent instead of zooming to all layers.
- Replaced every remaining `Invalid arguments` placeholder in server-side validation sites (selection / placement / overlap / join enums and map frame / layout element / legend / text element lookups) with messages that include the offending value and a list of valid choices or available candidates.

### Changed
- Clarified and aligned gate metadata so enterprise-write permission protects
  version management, maintenance, and Utility Network administration, while
  ordinary feature/row edits use WRITE plus destructive and SDK-feature gates
  where applicable.
- Reworked the README, live-window architecture guide, contributor guidance,
  security documentation, and shared agent skill around the three explicit
  execution surfaces: file mode, Python `CURRENT` protocol v4, and the SDK
  Add-In.
- Expanded the repo skill for Cursor, Grok, Codex, and Claude, and added
  Pro 3.6 live-runtime notes under `skills/arcgis-pro-mcp/references/runtime-notes.md`.
- Pinned the `mcp` dependency to `>=1.20,<2` to avoid silent breakage on a
  future major release.
- Expanded CI to a Python 3.10 / 3.11 / 3.12 matrix on Ubuntu and Windows,
  plus a dedicated ruff lint job.

### Changed (breaking)
- `arcgis_pro_gp_eliminate` parameters renamed: `selection_type` removed; new parameters are `condition` (`AREA`/`PERCENT`/`AREA_OR_PERCENT`), `part_area`, `part_area_percent`, `part_option`.
- `arcgis_pro_da_update_features` no longer accepts the unused `field_name` argument; clients should drop it from existing calls.
- `da_write.insert_features` no longer accepts the unused `include_geometry_wkt` argument; geometry insertion has always been driven by including `SHAPE@WKT` in `fields`.

### Removed
- Removed the dead server-side `_query_rows`, `_sanitize_order_by`, `_MAX_QUERY_WHERE`, and `_MAX_QUERY_CELL` helpers superseded in 1.0.1 by the shared `da_read.query_rows` implementation.

## [1.0.1] - 2026-03-25

### Added
- Added `arcgis_pro_list_projects` to discover `.aprx` projects under configured project roots.
- Added `arcgis_pro_remove_layout` to complete the basic layout lifecycle operations.
- Added `ARCGIS_PRO_MCP_PROJECT_ROOTS` to constrain ArcGIS Pro project paths separately from general data inputs.
- Added `ARCGIS_PRO_MCP_ENABLE_GENERIC_GP` and `ARCGIS_PRO_MCP_GENERIC_GP_ALLOWLIST` to explicitly gate the generic GP runner.
- Added `username_env_var` and `password_env_var` options to `arcgis_pro_create_db_connection`.
- Added unit tests for project path validation, generic GP gating, shared query delegation, DB connection credentials, and new project discovery behavior.

### Changed
- Changed generic GP execution to be disabled by default and require an explicit allowlist before any tool can run.
- Changed generic GP parameter handling to validate likely input and output paths against the existing MCP root policies.
- Changed `.aprx` loading to require absolute paths and validate them against configured project or input roots.
- Changed `arcgis_pro_da_query_rows` to reuse the shared `da_read.query_rows` implementation instead of a duplicated server-side variant.
- Changed `arcgis_pro_environment_info` and `arcgis_pro_server_capabilities` to report project-root and generic-GP configuration state.
- Changed CI to run `compileall` for the package and execute the new unit test suite.
- Updated README to document the new project-root policy, generic GP gating, DB credential guidance, and new tools.

### Fixed
- Fixed `arcgis_pro_remove_join` so it uses the `arcpy` object returned from `_open_project`.
- Fixed `arcgis_pro_mapframe_zoom_to_bookmark` so bookmark lookup errors no longer mask the original exception with a `NameError`.
- Fixed multiple malformed Chinese validation messages in query and server-side helpers.
- Fixed `da_read.query_rows` ordering so `order_by` generates a proper `ORDER BY` SQL clause and rejects newline or semicolon injection.
- Fixed `arcgis_pro_describe` and `arcgis_pro_list_fields` to honor input-root validation like other dataset readers.
- Improved not-found errors for maps, layouts, layers, map frames, bookmarks, tables, and fields by returning available candidates instead of a generic `Invalid arguments`.

### Security
- Restricted the generic GP runner so it no longer acts as an unrestricted bypass around the curated MCP tool surface.
- Prevented inline database passwords by default; direct password parameters now require `ARCGIS_PRO_MCP_ALLOW_INLINE_DB_PASSWORD=1`.
