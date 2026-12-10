"""Versioned, file-mode clipping with independent full-domain raster QA.

First complete adapter: local north-up, single-band GeoTIFF + polygon files.
Unsupported formats, selected GUI layers, reprojection and rotated grids fail
closed. Legacy tools remain explicitly unqualified; this is not a global claim
that every GIS model or every MCP tool has a scientific validation adapter.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import stat
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from arcgis_pro_mcp import analysis_quality as qa
from arcgis_pro_mcp import private_state
from arcgis_pro_mcp.paths import (
    path_under_root,
    require_allow_write,
    require_gp_output_root_mandatory,
    validate_gp_output_path,
    validate_input_path_optional,
)
from arcgis_pro_mcp.redaction import redact_sensitive, safe_error

_LOCK = threading.RLock()
_ORIGINAL_COPY2 = shutil.copy2
_REQUIRED = {'grid', 'coverage', 'outside_aoi', 'values_preserved', 'input_versions', 'environment_restored'}
_ASSET_KEYS = {'asset_id', 'path', 'role', 'identity_basis', 'vector_layer', 'fingerprint', 'files', 'metadata'}
_ASSET_REQUIRED = {'asset_id', 'path', 'role', 'identity_basis', 'fingerprint'}
_TIFF_APPENDED_SIDECARS = ('.aux.xml', '.ovr', '.msk', '.xml', '.vat.dbf', '.vat.cpg')
_TIFF_REPLACED_SIDECARS = ('.tfw', '.tfwx', '.wld', '.prj')
_INTEGER_PIXEL_TYPES = frozenset({'Byte', 'Int8', 'UInt16', 'Int16', 'UInt32', 'Int32'})

def _is_reparse_point(path: Path) -> bool:
    if path.is_symlink():
        return True
    isjunction = getattr(os.path, 'isjunction', None)
    if callable(isjunction) and isjunction(path):
        return True
    try:
        attrs = getattr(path.lstat(), 'st_file_attributes', 0)
    except OSError:
        return False
    return bool(attrs & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0))

def _tiff_allowed_family(path: Path) -> set[str]:
    parent_real = path.parent.resolve()
    family = {os.path.normcase(str(path.resolve()))}
    for suffix in _TIFF_APPENDED_SIDECARS:
        family.add(os.path.normcase(str((parent_real / (path.name + suffix)).resolve())))
    for suffix in _TIFF_REPLACED_SIDECARS:
        family.add(os.path.normcase(str((parent_real / (path.stem + suffix)).resolve())))
    return family

def _backend():
    try:
        import numpy as np
        from osgeo import gdal, ogr, osr
    except ImportError as exc:
        raise RuntimeError('Checked raster adapter requires NumPy and GDAL in the executing ArcPy environment') from exc
    for module in (gdal, ogr, osr):
        dont_use = getattr(module, 'DontUseExceptions', None)
        if callable(dont_use):
            dont_use()
    return (np, gdal, ogr, osr)

def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()

def _hash(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()

def _copy_and_hash(src: Path, dst: Path) -> str:
    h = hashlib.sha256()
    with src.open('rb') as reader, dst.open('wb') as writer:
        for block in iter(lambda: reader.read(1024 * 1024), b''):
            h.update(block)
            writer.write(block)
    shutil.copystat(src, dst)
    return h.hexdigest()

class _RunHashCache:
    """Stat-validated SHA-256 cache scoped strictly to a single invocation."""

    def __init__(self) -> None:
        self._digests: dict[tuple[str, int, int, int, int], str] = {}

    @staticmethod
    def _key(resolved_path: Path, st: os.stat_result) -> tuple[str, int, int, int, int]:
        return (
            os.path.normcase(str(resolved_path)),
            st.st_dev,
            st.st_ino,
            st.st_size,
            st.st_mtime_ns,
        )

    def get(self, resolved_path: Path, st: os.stat_result) -> str | None:
        return self._digests.get(self._key(resolved_path, st))

    def put(self, resolved_path: Path, st: os.stat_result, digest: str) -> None:
        self._digests[self._key(resolved_path, st)] = digest

def _hash_file_with_stat(path: Path, hash_cache: _RunHashCache | None=None) -> tuple[str, dict[str, int]]:
    resolved = path.resolve()
    before = path.stat()
    digest = hash_cache.get(resolved, before) if hash_cache is not None else None
    if digest is None:
        digest = _hash(path)
    after = path.stat()
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
        raise RuntimeError('ASSET_CHANGED_DURING_HASH')
    if hash_cache is not None:
        hash_cache.put(resolved, after, digest)
    return (digest, {'st_size': after.st_size, 'st_mtime_ns': after.st_mtime_ns})

def _norm_resolved_path(path: Path) -> str:
    try:
        return os.path.normcase(str(path.resolve()))
    except OSError:
        return os.path.normcase(str(path))

def _parse_stat_meta(raw: Any) -> tuple[int, int] | None:
    if isinstance(raw, dict):
        size = raw.get('st_size')
        mtime_ns = raw.get('st_mtime_ns')
        if isinstance(size, int) and not isinstance(size, bool) and isinstance(mtime_ns, int) and not isinstance(mtime_ns, bool):
            return (size, mtime_ns)
    return None

class _IndexedFileRecord:
    __slots__ = ('raw_path', 'norm_path', 'sha256', 'stat_meta')

    def __init__(self, raw_path: str, norm_path: str, sha256: str | None, stat_meta: tuple[int, int] | None) -> None:
        self.raw_path = raw_path
        self.norm_path = norm_path
        self.sha256 = sha256
        self.stat_meta = stat_meta

class _ReportIndexEntry:
    __slots__ = ('report_stat', 'run_id', 'report_digests', 'digests', 'paths', 'file_records')

    def __init__(self, report_stat: tuple[int, int, int, int], run_id: str) -> None:
        self.report_stat = report_stat
        self.run_id = run_id
        self.report_digests: set[str] = set()
        self.digests: set[str] = set()
        self.paths: set[str] = set()
        self.file_records: dict[str, _IndexedFileRecord] = {}

class _RootReportIndex:
    """In-memory index of historical run reports under one _analysis_runs root."""

    def __init__(self) -> None:
        self.entries: dict[str, _ReportIndexEntry] = {}
        self.by_digest: dict[str, set[str]] = {}
        self.by_path: dict[str, set[str]] = {}

    def _add_digest(self, digest: str, run_id: str) -> None:
        bucket = self.by_digest.get(digest)
        if bucket is None:
            self.by_digest[digest] = {run_id}
        else:
            bucket.add(run_id)

    def _remove_digest(self, digest: str, run_id: str) -> None:
        bucket = self.by_digest.get(digest)
        if bucket is not None:
            bucket.discard(run_id)
            if not bucket:
                del self.by_digest[digest]

    def _add_path(self, norm_path: str, run_id: str) -> None:
        bucket = self.by_path.get(norm_path)
        if bucket is None:
            self.by_path[norm_path] = {run_id}
        else:
            bucket.add(run_id)

    def _remove_path(self, norm_path: str, run_id: str) -> None:
        bucket = self.by_path.get(norm_path)
        if bucket is not None:
            bucket.discard(run_id)
            if not bucket:
                del self.by_path[norm_path]

    def _remove_entry(self, report_key: str) -> None:
        entry = self.entries.pop(report_key, None)
        if entry is None:
            return
        for digest in entry.digests:
            self._remove_digest(digest, entry.run_id)
        for norm_path in entry.paths:
            self._remove_path(norm_path, entry.run_id)

    def _insert_entry(self, report_key: str, entry: _ReportIndexEntry) -> None:
        self.entries[report_key] = entry
        for digest in entry.digests:
            self._add_digest(digest, entry.run_id)
        for norm_path in entry.paths:
            self._add_path(norm_path, entry.run_id)

    def _refresh_file_record(self, entry: _ReportIndexEntry, record: _IndexedFileRecord) -> None:
        file_path = Path(record.raw_path)
        try:
            if not file_path.is_file():
                return
            st = file_path.stat()
        except OSError:
            return
        current_meta = (st.st_size, st.st_mtime_ns)
        if record.sha256 is not None and record.stat_meta == current_meta:
            return
        try:
            digest = _hash(file_path)
            after = file_path.stat()
            after_meta = (after.st_size, after.st_mtime_ns)
        except OSError:
            return
        old_digest = record.sha256
        record.sha256 = digest
        record.stat_meta = after_meta
        if old_digest and old_digest != digest and old_digest not in entry.report_digests:
            if not any(r.sha256 == old_digest for r in entry.file_records.values()):
                entry.digests.discard(old_digest)
                self._remove_digest(old_digest, entry.run_id)
        if digest not in entry.digests:
            entry.digests.add(digest)
            self._add_digest(digest, entry.run_id)

    def sync(self, root: Path) -> None:
        if not root.is_dir():
            self.entries.clear()
            self.by_digest.clear()
            self.by_path.clear()
            return
        seen_keys: set[str] = set()
        for report_path in root.glob('*/report.json'):
            report_key = os.path.normcase(str(report_path))
            try:
                st = report_path.lstat()
            except OSError:
                continue
            stat_id = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
            seen_keys.add(report_key)
            prev = self.entries.get(report_key)
            if prev is None or prev.report_stat != stat_id:
                self._remove_entry(report_key)
                report = private_state.read_private_json(report_path, max_bytes=1048576)
                if not report or not isinstance(report.get('run_id'), str):
                    continue
                entry = _ReportIndexEntry(stat_id, report['run_id'])
                specs = (
                    ('output_raster', report.get('output_main_sha256'), _parse_stat_meta(report.get('output_raster_stat'))),
                    ('diagnostic_raster', report.get('diagnostic_main_sha256'), _parse_stat_meta(report.get('diagnostic_raster_stat'))),
                )
                for key, raw_digest, stat_meta in specs:
                    digest_str = str(raw_digest) if raw_digest else None
                    if digest_str:
                        entry.report_digests.add(digest_str)
                        entry.digests.add(digest_str)
                    raw_path = report.get(key)
                    if isinstance(raw_path, str) and raw_path:
                        norm_p = _norm_resolved_path(Path(raw_path))
                        entry.paths.add(norm_p)
                        entry.file_records[key] = _IndexedFileRecord(raw_path, norm_p, digest_str, stat_meta)
                self._insert_entry(report_key, entry)
                prev = entry
            for record in prev.file_records.values():
                self._refresh_file_record(prev, record)
        for stale_key in [k for k in self.entries if k not in seen_keys]:
            self._remove_entry(stale_key)

    def matching_run_ids(self, main_hash: str, norm_input_path: str) -> list[str]:
        matched: set[str] = set()
        by_digest = self.by_digest.get(main_hash)
        if by_digest:
            matched.update(by_digest)
        by_path = self.by_path.get(norm_input_path)
        if by_path:
            matched.update(by_path)
        return sorted(matched)

_REPORT_INDEX: dict[str, _RootReportIndex] = {}

def _file_version(path: Path, *, hash_cache: _RunHashCache | None=None) -> tuple[str, list[dict[str, Any]]]:
    if _is_reparse_point(path) or not path.is_file():
        raise RuntimeError('ASSET_NOT_LOCAL_FILE')
    ext = path.suffix.lower()
    if ext not in {'.tif', '.tiff', '.shp', '.gpkg', '.geojson'}:
        raise RuntimeError('UNSUPPORTED_ASSET_FORMAT: use a controlled file snapshot')
    if ext == '.gpkg' and any(os.path.lexists(str(path) + x) for x in ('-wal', '-journal')):
        raise RuntimeError('ACTIVE_GEOPACKAGE: create a supported consistent snapshot first')
    files = {'main': path}
    if ext == '.shp':
        for suffix in ('.shx', '.dbf', '.prj', '.cpg', '.sbn', '.sbx', '.qix', '.shp.xml'):
            p = path.with_suffix(suffix)
            if os.path.lexists(p):
                files[suffix] = p
        if not {'.shx', '.dbf'}.issubset(files):
            raise RuntimeError('INCOMPLETE_SHAPEFILE')
    elif ext in {'.tif', '.tiff'}:
        for suffix in _TIFF_APPENDED_SIDECARS:
            p = Path(str(path) + suffix)
            if os.path.lexists(p):
                files[suffix] = p
        for suffix in _TIFF_REPLACED_SIDECARS:
            p = path.with_suffix(suffix)
            if os.path.lexists(p):
                files[suffix] = p
    parent_real = os.path.normcase(str(path.parent.resolve()))
    records = []
    for key, p in sorted(files.items()):
        if _is_reparse_point(p) or not p.is_file() or (not path_under_root(str(p), str(path.parent))):
            raise RuntimeError('UNSAFE_ASSET_SIDECAR')
        resolved_p = p.resolve()
        if os.path.normcase(str(resolved_p.parent)) != parent_real:
            raise RuntimeError('UNSAFE_ASSET_SIDECAR')
        before = p.stat()
        digest = hash_cache.get(resolved_p, before) if hash_cache is not None else None
        if digest is None:
            digest = _hash(p)
        after = p.stat()
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            raise RuntimeError('ASSET_CHANGED_DURING_HASH')
        if hash_cache is not None:
            hash_cache.put(resolved_p, after, digest)
        records.append({'component': key, 'name': p.name, 'size': after.st_size, 'sha256': digest})
    identity = [{k: row[k] for k in ('component', 'size', 'sha256')} for row in records]
    return (_digest(identity), records)

def _srs(text: str):
    _np, _gdal, _ogr, osr = _backend()
    if not text or not text.strip():
        raise RuntimeError('UNKNOWN_CRS')
    s = osr.SpatialReference()
    if s.ImportFromWkt(text) != 0 or not (s.IsProjected() or s.IsGeographic()):
        raise RuntimeError('INVALID_OR_UNSUPPORTED_CRS')
    s.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return s

def _same_crs(a: str, b: str) -> None:
    if not _srs(a).IsSame(_srs(b)):
        raise RuntimeError('CRS_MISMATCH: an explicit projection step is required')

def _raster(path: str):
    _np, gdal, _ogr, _osr = _backend()
    ds = gdal.OpenEx(path, gdal.OF_RASTER | gdal.OF_READONLY)
    if ds is None:
        raise RuntimeError('RASTER_UNREADABLE')
    if ds.GetDriver().ShortName != 'GTiff' or ds.RasterCount != 1:
        raise RuntimeError('UNSUPPORTED_RASTER: checked clipping currently supports single-band GeoTIFF')
    if gdal.GetDataTypeName(ds.GetRasterBand(1).DataType) not in {'Byte', 'Int8', 'UInt16', 'Int16', 'UInt32', 'Int32', 'Float32', 'Float64'}:
        raise RuntimeError('UNSUPPORTED_PIXEL_TYPE: complex and 64-bit integer samples require a dedicated adapter')
    gt = ds.GetGeoTransform(can_return_null=True)
    if gt is None or any(not math.isfinite(v) for v in gt):
        raise RuntimeError('UNKNOWN_GRID')
    if gt[1] <= 0 or gt[5] >= 0 or gt[2] != 0 or (gt[4] != 0):
        raise RuntimeError('UNSUPPORTED_ROTATED_OR_NON_NORTH_UP_GRID')
    wkt = ds.GetProjectionRef()
    s = _srs(wkt)
    resolved_parent = os.path.normcase(str(Path(path).parent.resolve()))
    family = _tiff_allowed_family(Path(path))
    for comp in ds.GetFileList() or []:
        comp_path = Path(comp)
        if _is_reparse_point(comp_path) or not comp_path.is_file():
            raise RuntimeError('UNSAFE_ASSET_SIDECAR')
        resolved_comp = comp_path.resolve()
        if os.path.normcase(str(resolved_comp)) not in family or os.path.normcase(str(resolved_comp.parent)) != resolved_parent:
            raise RuntimeError('UNTRACKED_RASTER_COMPONENT: materialize a self-contained GeoTIFF first')
    band = ds.GetRasterBand(1)
    for label, v in (('scale', band.GetScale()), ('offset', band.GetOffset())):
        if v is not None:
            qa.finite_number(v, label)
    nodata = band.GetNoDataValue()
    grid = {'x0': gt[0], 'y0': gt[3], 'dx': gt[1], 'dy': -gt[5], 'cols': ds.RasterXSize, 'rows': ds.RasterYSize, 'crs_wkt': wkt}
    metadata = {'grid': grid, 'band_count': 1, 'pixel_type': gdal.GetDataTypeName(band.DataType), 'scale': band.GetScale() if band.GetScale() is not None else 1, 'offset': band.GetOffset() if band.GetOffset() is not None else 0, 'nodata': str(nodata) if nodata is not None and (not math.isfinite(nodata)) else nodata, 'unit': band.GetUnitType() or 'UNKNOWN', 'crs_name': s.GetName(), 'validity': 'GDAL mask AND finite values; real zero remains valid'}
    return (ds, metadata)

def _vector(path: str, name: str):
    _np, gdal, ogr, _osr = _backend()
    ds = gdal.OpenEx(path, gdal.OF_VECTOR | gdal.OF_READONLY)
    if ds is None:
        raise RuntimeError('BOUNDARY_UNREADABLE')
    if not name and ds.GetLayerCount() != 1:
        raise RuntimeError('VECTOR_LAYER_REQUIRED')
    layer = ds.GetLayerByName(name) if name else ds.GetLayer(0)
    if layer is None:
        raise RuntimeError('VECTOR_LAYER_NOT_FOUND')
    sr = layer.GetSpatialRef()
    if sr is None:
        raise RuntimeError('UNKNOWN_CRS')
    _srs(sr.ExportToWkt())
    count, parts, rings = (0, 0, 0)
    ids = hashlib.sha256()
    layer.ResetReading()
    for feat in layer:
        geom = feat.GetGeometryRef()
        if geom is None or geom.IsEmpty() or (not geom.IsValid()):
            raise RuntimeError('INVALID_OR_EMPTY_BOUNDARY_GEOMETRY')
        kind = ogr.GT_Flatten(geom.GetGeometryType())
        if kind not in (ogr.wkbPolygon, ogr.wkbMultiPolygon):
            raise RuntimeError('POLYGON_BOUNDARY_REQUIRED')
        polys = [geom] if kind == ogr.wkbPolygon else [geom.GetGeometryRef(i) for i in range(geom.GetGeometryCount())]
        parts += len(polys)
        rings += sum(max(0, p.GetGeometryCount() - 1) for p in polys)
        count += 1
        ids.update(str(feat.GetFID()).encode() + b'\x00')
    if not count:
        raise RuntimeError('EMPTY_BOUNDARY')
    layer.ResetReading()
    ex = layer.GetExtent()
    return (ds, layer, {'crs_wkt': sr.ExportToWkt(), 'feature_count': count, 'parts': parts, 'holes': rings, 'selection_mode': 'ALL_RECORDS', 'definition_query': None, 'fid_digest': ids.hexdigest(), 'bounds': [ex[0], ex[2], ex[1], ex[3]], 'layer_name': layer.GetName()})

def _asset_info_with_cache(dataset_path: str, role: str, identity_basis: str, vector_layer: str='', *, hash_cache: _RunHashCache | None=None) -> dict[str, Any]:
    if role not in {'CONTINUOUS', 'CATEGORICAL', 'GRID_REFERENCE', 'REPORTING_AOI'}:
        raise RuntimeError('UNKNOWN_ASSET_ROLE')
    if not isinstance(identity_basis, str) or not identity_basis.strip() or len(identity_basis) > 1000:
        raise RuntimeError('IDENTITY_BASIS_REQUIRED: declare intended dataset or business boundary identity')
    path = validate_input_path_optional(dataset_path, 'dataset_path')
    if not isinstance(path, str):
        raise RuntimeError('PHYSICAL_SNAPSHOT_REQUIRED: GUI selection references are unsupported here')
    cache = hash_cache if hash_cache is not None else _RunHashCache()
    version, files = _file_version(Path(path), hash_cache=cache)
    if role == 'REPORTING_AOI':
        _ds, _layer, metadata = _vector(path, vector_layer)
    else:
        _ds, metadata = _raster(path)
    _ds = None
    after, _files = _file_version(Path(path), hash_cache=cache)
    if after != version:
        raise RuntimeError('INPUT_CHANGED_DURING_INSPECTION')
    return {'asset_id': 'sha256:' + version, 'path': path, 'role': role, 'identity_basis': identity_basis, 'vector_layer': vector_layer, 'fingerprint': version, 'files': files, 'metadata': metadata}

def asset_info(dataset_path: str, role: str, identity_basis: str, vector_layer: str='') -> dict[str, Any]:
    return _asset_info_with_cache(dataset_path, role, identity_basis, vector_layer, hash_cache=_RunHashCache())

def _verify_asset(asset: dict[str, Any], roles: set[str], *, hash_cache: _RunHashCache | None=None) -> dict[str, Any]:
    if not isinstance(asset, dict) or set(asset) - _ASSET_KEYS:
        raise RuntimeError('INVALID_ASSET_CONTRACT')
    missing = _ASSET_REQUIRED - set(asset)
    if missing:
        raise RuntimeError(f"INVALID_ASSET_CONTRACT: missing required fields: {', '.join(sorted(missing))}")
    if any(not isinstance(asset[key], str) or not asset[key].strip() for key in _ASSET_REQUIRED):
        raise RuntimeError('INVALID_ASSET_CONTRACT: required fields must be nonempty strings')
    if not isinstance(asset.get('vector_layer', ''), str):
        raise RuntimeError('INVALID_ASSET_CONTRACT: vector_layer must be a string')
    if asset.get('role') not in roles:
        raise RuntimeError('ASSET_ROLE_MISMATCH')
    if hash_cache is None:
        fresh = asset_info(asset['path'], asset['role'], asset['identity_basis'], asset.get('vector_layer', ''))
    else:
        fresh = _asset_info_with_cache(asset['path'], asset['role'], asset['identity_basis'], asset.get('vector_layer', ''), hash_cache=hash_cache)
    if fresh['asset_id'] != asset.get('asset_id') or fresh['fingerprint'] != asset.get('fingerprint'):
        raise RuntimeError('ASSET_VERSION_MISMATCH')
    _require_known_output_eligible(fresh)
    return fresh

def _require_known_output_eligible(asset: dict[str, Any]) -> None:
    root = Path(require_gp_output_root_mandatory()) / '_analysis_runs'
    main_hash = next(item['sha256'] for item in asset['files'] if item['component'] == 'main')
    norm_input_path = _norm_resolved_path(Path(asset['path']))
    with _LOCK:
        root_key = _norm_resolved_path(root)
        index = _REPORT_INDEX.get(root_key)
        if index is None:
            index = _RootReportIndex()
            _REPORT_INDEX[root_key] = index
        index.sync(root)
        matched_run_ids = index.matching_run_ids(main_hash, norm_input_path)
    for run_id in matched_run_ids:
        if not result_status(run_id)['eligible_for_downstream']:
            raise RuntimeError('INELIGIBLE_UPSTREAM_ASSET: known diagnostic output requires a new qualified run')

def _validate_run_id(run_id: str) -> None:
    if not isinstance(run_id, str):
        raise RuntimeError('INVALID_RUN_ID: run_id must be a canonical lower-case UUID')
    try:
        parsed = str(uuid.UUID(run_id))
    except ValueError as exc:
        raise RuntimeError('INVALID_RUN_ID: run_id must be a canonical lower-case UUID') from exc
    if parsed != run_id:
        raise RuntimeError('INVALID_RUN_ID: run_id must be a canonical lower-case UUID')

def _run_dir(run_id: str) -> Path:
    _validate_run_id(run_id)
    root = Path(require_gp_output_root_mandatory())
    return Path(validate_gp_output_path(str(root / '_analysis_runs' / run_id / 'report.json'), 'run_report', create_parent=False)).parent

def _store(path: Path, report: dict[str, Any]) -> None:
    private_state.write_private_json(path, report, temp_tag=uuid.uuid4().hex, max_bytes=1048576)

def _result_status_with_cache(run_id: str, hash_cache: _RunHashCache | None) -> dict[str, Any]:
    _validate_run_id(run_id)
    root = Path(require_gp_output_root_mandatory())
    path = root / '_analysis_runs' / run_id / 'report.json'
    if not path_under_root(str(path), str(root)):
        raise RuntimeError('INVALID_RUN_PATH')
    report = private_state.read_private_json(path, max_bytes=1048576)
    if not report:
        raise RuntimeError('RUN_NOT_FOUND_OR_UNTRUSTED')
    if not isinstance(report, dict) or report.get('run_id') != run_id:
        raise RuntimeError('INVALID_RUN_REPORT: run_id does not match the requested run')
    checks = report.get('checks', [])
    if not isinstance(checks, list) or any(not isinstance(item, dict) or not isinstance(item.get('name'), str) or (not isinstance(item.get('status'), str)) for item in checks):
        raise RuntimeError('INVALID_RUN_REPORT: checks must contain named status records')
    evidence = list(checks)
    status = report.get('execution_status', 'UNKNOWN')
    if status == 'RUNNING':
        status = 'UNKNOWN'
    if report.get('output_fingerprint'):
        try:
            actual, _files = _file_version(Path(report['output_raster']), hash_cache=hash_cache)
            unchanged = actual == report['output_fingerprint']
            for asset in report.get('assets', {}).values():
                if _file_version(Path(asset['path']), hash_cache=hash_cache)[0] != asset['fingerprint']:
                    unchanged = False
        except (OSError, RuntimeError, KeyError, TypeError, AttributeError):
            unchanged = False
        evidence.append(qa.check('current_asset_versions', unchanged))
    elif status == 'SUCCEEDED':
        evidence.append(qa.check('current_asset_versions', False, reason='missing output fingerprint'))
    result = {k: report.get(k) for k in ('run_id', 'output_raster', 'diagnostic_raster', 'error', 'coverage', 'plan_digest')}
    result.update(qa.assess(status, evidence, _REQUIRED))
    result['checks'] = evidence
    return redact_sensitive(result)

def result_status(run_id: str) -> dict[str, Any]:
    return _result_status_with_cache(run_id, None)

def _snapshot(asset: dict[str, Any], folder: Path, *, hash_cache: _RunHashCache | None=None) -> str:
    folder.mkdir()
    src_main = Path(asset['path'])
    src_parent = src_main.parent
    src_parent_real = os.path.normcase(str(src_parent.resolve()))
    expected_names: set[str] = set()
    snap_cache = hash_cache if hash_cache is not None else _RunHashCache()
    copy2_patched = shutil.copy2 is not _ORIGINAL_COPY2
    for item in asset['files']:
        name = item['name']
        if Path(name).name != name:
            raise RuntimeError('UNSAFE_ASSET_SIDECAR')
        src_file = src_parent / name
        if _is_reparse_point(src_file) or not src_file.is_file() or (not path_under_root(str(src_file), str(src_parent))) or (os.path.normcase(str(src_file.resolve().parent)) != src_parent_real):
            raise RuntimeError('UNSAFE_ASSET_SIDECAR')
        dst_file = folder / name
        if copy2_patched:
            shutil.copy2(src_file, dst_file)
        else:
            digest = _copy_and_hash(src_file, dst_file)
            snap_cache.put(dst_file.resolve(), dst_file.stat(), digest)
        expected_names.add(name)
    path = folder / src_main.name
    snap_fp, _snap_files = _file_version(path, hash_cache=snap_cache)
    if snap_fp != asset['fingerprint']:
        raise RuntimeError('SNAPSHOT_VERSION_MISMATCH')
    if {p.name for p in folder.iterdir()} != expected_names:
        raise RuntimeError('SNAPSHOT_VERSION_MISMATCH')
    if _file_version(src_main, hash_cache=hash_cache)[0] != asset['fingerprint']:
        raise RuntimeError('INPUT_CHANGED_BEFORE_EXECUTION')
    return str(path)

def _window(reference: dict[str, Any], bounds: list[float]) -> dict[str, Any]:
    x0, y0, x1, y1 = qa.rectangle_values(bounds)
    col0 = math.floor((x0 - reference['x0']) / reference['dx'] + 1e-08)
    col1 = math.ceil((x1 - reference['x0']) / reference['dx'] - 1e-08)
    row0 = math.floor((reference['y0'] - y1) / reference['dy'] + 1e-08)
    row1 = math.ceil((reference['y0'] - y0) / reference['dy'] - 1e-08)
    return dict(reference, x0=reference['x0'] + col0 * reference['dx'], y0=reference['y0'] - row0 * reference['dy'], cols=col1 - col0, rows=row1 - row0)

def _read_on_grid(ds: Any, grid: dict[str, Any], col: int, row: int, width: int, height: int, validity: dict[str, Any]):
    np, gdal, _ogr, _osr = _backend()
    gt = ds.GetGeoTransform()
    dc = round((gt[0] - grid['x0']) / grid['dx'])
    dr = round((grid['y0'] - gt[3]) / grid['dy'])
    left, top = (max(col, dc), max(row, dr))
    right, bottom = (min(col + width, dc + ds.RasterXSize), min(row + height, dr + ds.RasterYSize))
    band = ds.GetRasterBand(1)
    is_int = gdal.GetDataTypeName(band.DataType) in _INTEGER_PIXEL_TYPES
    raw_values = np.zeros((height, width), dtype='int64' if is_int else 'float64')
    values = np.zeros((height, width), dtype='float64')
    raw_present = np.zeros((height, width), dtype=bool)
    valid = np.zeros((height, width), dtype=bool)
    if right <= left or bottom <= top:
        return (raw_values, values, raw_present, valid)
    data = band.ReadAsArray(left - dc, top - dr, right - left, bottom - top)
    flags = band.GetMaskBand().ReadAsArray(left - dc, top - dr, right - left, bottom - top)
    if data is None or flags is None:
        raise RuntimeError('RASTER_BLOCK_READ_FAILED')
    present = flags != 0
    physical = data.astype('float64') * (band.GetScale() if band.GetScale() is not None else 1)
    physical += band.GetOffset() if band.GetOffset() is not None else 0
    tested = physical if validity.get('value_space') == 'PHYSICAL' else data
    ok = present & np.isfinite(data) & np.isfinite(tested)
    for value in validity.get('invalid_values', []):
        ok &= tested != value
    if 'minimum' in validity:
        ok &= tested >= validity['minimum']
    if 'maximum' in validity:
        ok &= tested <= validity['maximum']
    sl = (slice(top - row, bottom - row), slice(left - col, right - col))
    raw_values[sl] = data.astype('int64' if is_int else 'float64')
    values[sl] = physical
    raw_present[sl] = present
    valid[sl] = ok
    return (raw_values, values, raw_present, valid)

def _validate_output(source: str, output: str, grid: dict[str, Any], layer: Any, bounds: list[float], validity: dict[str, Any], minimum: float, diagnostic: str):
    np, gdal, _ogr, _osr = _backend()
    src = None
    out = None
    diag = None
    try:
        src, sm = _raster(source)
        out, om = _raster(output)
        _same_crs(grid['crs_wkt'], om['grid']['crs_wkt'])
        col_offset, row_offset = qa.grid_offset(grid, om['grid'])
        if col_offset < 0 or row_offset < 0 or col_offset + om['grid']['cols'] > grid['cols'] or (row_offset + om['grid']['rows'] > grid['rows']):
            raise RuntimeError('OUTPUT_EXTENDS_BEYOND_DECLARED_WINDOW')
        checks = [qa.check('grid', True, expected=grid, actual=om['grid'])]
        gt = (grid['x0'], grid['dx'], 0, grid['y0'], 0, -grid['dy'])
        diag = gdal.GetDriverByName('GTiff').Create(diagnostic, grid['cols'], grid['rows'], 1, gdal.GDT_Byte, options=['COMPRESS=LZW', 'TILED=YES'])
        if diag is None:
            raise RuntimeError('DIAGNOSTIC_CREATE_FAILED')
        diag.SetGeoTransform(gt)
        diag.SetProjection(grid['crs_wkt'])
        diag.GetRasterBand(1).SetNoDataValue(255)
        exact_int_compare = sm['pixel_type'] in _INTEGER_PIXEL_TYPES and om['pixel_type'] in _INTEGER_PIXEL_TYPES and (sm['scale'] == om['scale']) and (sm['offset'] == om['offset'])
        expected = covered = outside = boundary_ties = different = blocks = 0
        for row in range(0, grid['rows'], 512):
            for col in range(0, grid['cols'], 512):
                w, h = (min(512, grid['cols'] - col), min(512, grid['rows'] - row))
                x, y = (gt[0] + col * gt[1], gt[3] + row * gt[5])
                if layer is not None:
                    eps_x = 1e-06 * grid['dx']
                    eps_y = 1e-06 * grid['dy']
                    layer.SetSpatialFilterRect(x - eps_x, y - h * grid['dy'] - eps_y, x + w * grid['dx'] + eps_x, y + eps_y)
                    mem = gdal.GetDriverByName('MEM').Create('', w, h, 1, gdal.GDT_Byte)
                    mem.SetGeoTransform((x, gt[1], 0, y, 0, gt[5]))
                    mem.SetProjection(grid['crs_wkt'])
                    if gdal.RasterizeLayer(mem, [1], layer, burn_values=[1], options=['ALL_TOUCHED=FALSE']) != 0:
                        raise RuntimeError('EXPECTED_MASK_RASTERIZATION_FAILED')
                    e = mem.ReadAsArray() == 1
                    mem = None
                    mem_touched = gdal.GetDriverByName('MEM').Create('', w, h, 1, gdal.GDT_Byte)
                    mem_touched.SetGeoTransform((x, gt[1], 0, y, 0, gt[5]))
                    mem_touched.SetProjection(grid['crs_wkt'])
                    if gdal.RasterizeLayer(mem_touched, [1], layer, burn_values=[1], options=['ALL_TOUCHED=TRUE']) != 0:
                        raise RuntimeError('EXPECTED_MASK_RASTERIZATION_FAILED')
                    e_touched = (mem_touched.ReadAsArray() == 1) | e
                    mem_touched = None
                else:
                    cell_x0 = x + np.arange(w) * grid['dx']
                    cell_x1 = cell_x0 + grid['dx']
                    cell_y1 = y - np.arange(h) * grid['dy']
                    cell_y0 = cell_y1 - grid['dy']
                    xx = cell_x0 + 0.5 * grid['dx']
                    yy = cell_y1 - 0.5 * grid['dy']
                    eps_x = 1e-08 * grid['dx']
                    eps_y = 1e-08 * grid['dy']
                    e = ((xx >= bounds[0]) & (xx < bounds[2]))[None, :] & ((yy > bounds[1]) & (yy <= bounds[3]))[:, None]
                    e_intersect = ((cell_x1 > bounds[0] + eps_x) & (cell_x0 < bounds[2] - eps_x))[None, :] & ((cell_y1 > bounds[1] + eps_y) & (cell_y0 < bounds[3] - eps_y))[:, None]
                    e_touched = e_intersect | e
                boundary_tie_zone = e_touched & ~e
                a_raw, a_phys, a_present, a_valid = _read_on_grid(out, grid, col, row, w, h, validity)
                b_raw, b_phys, b_present, _b_valid = _read_on_grid(src, grid, col, row, w, h, validity)
                expected += int(e.sum())
                covered += int((e & a_valid).sum())
                outside_leak = ~e_touched & a_present
                outside += int(outside_leak.sum())
                boundary_ties += int((boundary_tie_zone & a_present).sum())
                vals_equal = a_raw == b_raw if exact_int_compare else (a_phys == b_phys) | np.isnan(a_phys) & np.isnan(b_phys)
                different += int((e_touched & a_present & (~b_present | ~vals_equal)).sum())
                diagnostic_block = np.where(e, np.where(a_valid, 0, 1), np.where(outside_leak, 2, 255)).astype('uint8')
                diag.GetRasterBand(1).WriteArray(diagnostic_block, col, row)
                blocks += 1
        diag.FlushCache()
    finally:
        diag = None
        out = None
        src = None
        if layer is not None:
            layer.SetSpatialFilter(None)
    fraction = qa.coverage_counts(expected, covered)
    checks += [qa.check('coverage', covered > 0 and fraction >= minimum, expected_cells=expected, valid_cells=covered, missing_cells=expected - covered, coverage=fraction, minimum=minimum, complete_blocks_read=blocks, failed_blocks=0), qa.check('outside_aoi', outside == 0, valid_outside_cells=outside, boundary_tie_cells=boundary_ties), qa.check('values_preserved', different == 0 and sm['scale'] == om['scale'] and (sm['offset'] == om['offset']), changed_cells=different, checked_boundary_tie_cells=boundary_ties, source_scale=sm['scale'], output_scale=om['scale'])]
    return (checks, fraction)

def run_clip_checked(arcpy: Any, run_id: str, source_asset: dict[str, Any], grid_asset: dict[str, Any], clip_mode: str, minimum_coverage: float, boundary_asset: dict[str, Any] | None=None, rectangle: list[float] | None=None, rectangle_crs: str='', missing_data_reason: str='', validity: dict[str, Any] | None=None, maximum_output_cells: int=100000000) -> dict[str, Any]:
    require_allow_write()
    mode = clip_mode.upper()
    if mode not in {'POLYGON_MASK', 'RECTANGLE'}:
        raise RuntimeError('EXPLICIT_CLIP_MODE_REQUIRED')
    minimum = qa.finite_number(minimum_coverage, 'minimum_coverage')
    if not 0 <= minimum <= 1 or (minimum < 1 and (not missing_data_reason.strip())):
        raise RuntimeError('COVERAGE_POLICY_REQUIRED: [0,1], with a reason when missing data are allowed')
    if not isinstance(maximum_output_cells, int) or isinstance(maximum_output_cells, bool) or maximum_output_cells <= 0:
        raise RuntimeError('INVALID_RESOURCE_BUDGET')
    validity = {'value_space': 'RAW'} if validity is None else validity
    if not isinstance(validity, dict) or set(validity) - {'value_space', 'invalid_values', 'minimum', 'maximum'}:
        raise RuntimeError('INVALID_VALIDITY_POLICY')
    if validity.get('value_space') not in {'RAW', 'PHYSICAL'}:
        raise RuntimeError('VALIDITY_VALUE_SPACE_REQUIRED')
    if not isinstance(validity.get('invalid_values', []), list):
        raise RuntimeError('INVALID_VALIDITY_VALUES')
    for v in validity.get('invalid_values', []) + [validity[k] for k in ('minimum', 'maximum') if k in validity]:
        qa.finite_number(v, 'validity')
    if validity.get('minimum', -math.inf) > validity.get('maximum', math.inf):
        raise RuntimeError('INVALID_VALIDITY_RANGE')
    if mode == 'POLYGON_MASK' and (not boundary_asset or rectangle is not None or rectangle_crs):
        raise RuntimeError('CONFLICTING_CLIP_GEOMETRY')
    if mode == 'RECTANGLE' and (boundary_asset is not None or rectangle is None or (not rectangle_crs)):
        raise RuntimeError('RECTANGLE_AND_CRS_REQUIRED_WITHOUT_POLYGON')
    if mode == 'RECTANGLE':
        qa.rectangle_values(rectangle)
    plan = {'source_asset': source_asset, 'grid_asset': grid_asset, 'boundary_asset': boundary_asset, 'clip_mode': mode, 'rectangle': rectangle, 'rectangle_crs': rectangle_crs, 'minimum_coverage': minimum, 'missing_data_reason': missing_data_reason, 'validity': validity, 'maximum_output_cells': maximum_output_cells}
    plan_digest = _digest(plan)
    with _LOCK:
        folder = _run_dir(run_id)
        report_path = folder / 'report.json'
        if report_path.exists():
            old = private_state.read_private_json(report_path, max_bytes=1048576)
            if old.get('plan_digest') != plan_digest:
                raise RuntimeError('RUN_ID_PLAN_CONFLICT')
            return result_status(run_id)
        folder.mkdir(parents=True, exist_ok=False)
        report: dict[str, Any] = {'run_id': run_id, 'plan_digest': plan_digest, 'plan': plan, 'execution_status': 'NOT_STARTED', 'checks': [], 'started_at': time.time()}
        _store(report_path, report)
        hash_cache = _RunHashCache()
        try:
            source = _verify_asset(source_asset, {'CONTINUOUS', 'CATEGORICAL'}, hash_cache=hash_cache)
            reference = _verify_asset(grid_asset, {'GRID_REFERENCE'}, hash_cache=hash_cache)
            assets = {'source': source, 'grid': reference}
            _same_crs(source['metadata']['grid']['crs_wkt'], reference['metadata']['grid']['crs_wkt'])
            qa.grid_offset(reference['metadata']['grid'], source['metadata']['grid'])
            if mode == 'POLYGON_MASK':
                boundary = _verify_asset(boundary_asset, {'REPORTING_AOI'}, hash_cache=hash_cache)
                assets['boundary'] = boundary
                bounds = boundary['metadata']['bounds']
                _same_crs(reference['metadata']['grid']['crs_wkt'], boundary['metadata']['crs_wkt'])
            else:
                bounds = list(qa.rectangle_values(rectangle))
                _same_crs(reference['metadata']['grid']['crs_wkt'], rectangle_crs)
            grid = _window(reference['metadata']['grid'], bounds)
            cells = grid['cols'] * grid['rows']
            if cells <= 0 or cells > maximum_output_cells:
                raise RuntimeError('RESOURCE_OR_EMPTY_WINDOW: change the execution budget, not the analysis resolution')
            needed = sum(f['size'] for a in assets.values() for f in a['files']) + cells * 24
            if shutil.disk_usage(folder).free < needed:
                raise RuntimeError('INSUFFICIENT_SCRATCH_SPACE')
            report.update(assets=assets, expected_grid=grid, estimated_disk_bytes=needed)
            snapshots = {k: _snapshot(a, folder / k, hash_cache=hash_cache) for k, a in assets.items()}
            for a in assets.values():
                if _file_version(Path(a['path']), hash_cache=hash_cache)[0] != a['fingerprint']:
                    raise RuntimeError('INPUT_CHANGED_BEFORE_EXECUTION')
            _source_ds = None
            layer = None
            template_path = '#'
            if 'boundary' in snapshots:
                _source_ds, layer, vm = _vector(snapshots['boundary'], boundary.get('vector_layer', ''))
                template_path = snapshots['boundary']
                if Path(template_path).suffix.lower() == '.gpkg':
                    template_path = os.path.join(template_path, 'main.' + vm['layer_name'])
                if not arcpy.Exists(template_path):
                    raise RuntimeError('ARCPY_BOUNDARY_ADAPTER_UNSUPPORTED')
            output = str(folder / 'result.tif')
            if arcpy.Exists(output) or Path(output).exists():
                raise RuntimeError('OUTPUT_ALREADY_EXISTS')
            sr = arcpy.SpatialReference()
            sr.loadFromString(grid['crs_wkt'])
            env = {'mask': None, 'extent': None, 'snapRaster': snapshots['grid'], 'outputCoordinateSystem': sr, 'geographicTransformations': '', 'parallelProcessingFactor': '0', 'overwriteOutput': False, 'pyramid': 'NONE', 'rasterStatistics': 'NONE', 'resamplingMethod': 'NEAREST'}
            before = {k: str(getattr(arcpy.env, k)) for k in env}
            report.update(execution_status='RUNNING', output_raster=output, environment_before=before, planned_environment={k: str(v) for k, v in env.items()})
            _store(report_path, report)
            try:
                with arcpy.EnvManager(**env):
                    report['effective_environment'] = {k: str(getattr(arcpy.env, k)) for k in env}
                    rect = '#' if mode == 'POLYGON_MASK' else ' '.join(map(str, bounds))
                    result = arcpy.management.Clip(snapshots['source'], rect, output, template_path, '#', 'ClippingGeometry' if mode == 'POLYGON_MASK' else 'NONE', 'NO_MAINTAIN_EXTENT')
                    report['gp_messages'] = safe_error(result.getMessages(), 4000)
            finally:
                after = {k: str(getattr(arcpy.env, k)) for k in env}
                report['environment_after'] = after
                report['checks'].append(qa.check('environment_restored', before == after))
            report['execution_status'] = 'SUCCEEDED'
            report['diagnostic_raster'] = str(folder / 'missing_cells.tif')
            pre_qa_fp, _pre_files = _file_version(Path(output), hash_cache=hash_cache)
            checks, coverage = _validate_output(snapshots['source'], output, grid, layer, bounds, validity, minimum, report['diagnostic_raster'])
            report['checks'].extend(checks)
            unchanged = all(_file_version(Path(a['path']), hash_cache=hash_cache)[0] == a['fingerprint'] for a in assets.values())
            report['checks'].append(qa.check('input_versions', unchanged))
            report['coverage'] = coverage
            output_fp, output_files = _file_version(Path(output), hash_cache=hash_cache)
            if output_fp != pre_qa_fp:
                raise RuntimeError('OUTPUT_CHANGED_DURING_VALIDATION')
            report['output_fingerprint'] = output_fp
            report['output_files'] = output_files
            report.update(qa.assess('SUCCEEDED', report['checks'], _REQUIRED))
            if report['eligible_for_downstream']:
                _store(folder / 'qualified_asset.json', {'run_id': run_id, 'plan_digest': plan_digest, 'fingerprint': report['output_fingerprint'], 'checker_version': qa.CHECKER_VERSION})
            _source_ds = None
        except Exception as exc:
            if report['execution_status'] == 'RUNNING':
                report['execution_status'] = 'FAILED'
            report['error'] = safe_error(exc)
            report['checks'].append(qa.check('adapter_completed', False, error=safe_error(exc)))
            report.update(qa.assess(report['execution_status'], report['checks'], _REQUIRED))
        report['finished_at'] = time.time()
        if report.get('output_raster') and Path(report['output_raster']).is_file():
            output_path = Path(report['output_raster'])
            output_main = next((item['sha256'] for item in report.get('output_files', []) if item.get('component') == 'main'), None)
            if output_main is not None:
                st = output_path.stat()
                if hash_cache.get(output_path.resolve(), st) == output_main:
                    report['output_main_sha256'] = output_main
                    report['output_raster_stat'] = {'st_size': st.st_size, 'st_mtime_ns': st.st_mtime_ns}
                else:
                    digest, stat_meta = _hash_file_with_stat(output_path, hash_cache)
                    report['output_main_sha256'] = digest
                    report['output_raster_stat'] = stat_meta
            else:
                digest, stat_meta = _hash_file_with_stat(output_path, hash_cache)
                report['output_main_sha256'] = digest
                report['output_raster_stat'] = stat_meta
        if report.get('diagnostic_raster') and Path(report['diagnostic_raster']).is_file():
            diag_digest, diag_stat = _hash_file_with_stat(Path(report['diagnostic_raster']), hash_cache)
            report['diagnostic_main_sha256'] = diag_digest
            report['diagnostic_raster_stat'] = diag_stat
        report['arcgis_version'] = arcpy.GetInstallInfo().get('Version', 'UNKNOWN')
        _store(report_path, report)
        return _result_status_with_cache(run_id, hash_cache)
