"""Process-local opaque references for temporary ArcPy layer and table views."""

from __future__ import annotations

import math
import secrets
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

_PREFIX = "arcgis-mcp-ref:"
_LOCK = threading.RLock()

DEFAULT_MAX_REFERENCES = 256
DEFAULT_TTL_SECONDS = 3600.0

_MAX_REFERENCES: int = DEFAULT_MAX_REFERENCES
_TTL_SECONDS: float = DEFAULT_TTL_SECONDS
_MEMORY_PREFIXES = ("memory\\", "memory/", "in_memory\\", "in_memory/")


@dataclass
class SessionReference:
    reference: str
    kind: str
    value: Any
    name: str
    source: str
    created_at: float
    created_monotonic: float = field(default_factory=time.monotonic, repr=False)
    last_accessed_at: float = field(default_factory=time.time, repr=False)

    def public(self) -> dict[str, Any]:
        return {
            "reference": self.reference,
            "kind": self.kind,
            "name": self.name,
            "source": self.source,
            "created_at": self.created_at,
        }


_REFERENCES: OrderedDict[str, SessionReference] = OrderedDict()


def _is_qualified_temporary_handle(item: SessionReference) -> bool:
    """Return True only when item.value is an in-process object handle or memory\\* path.

    Bare string names (such as 'roads') can resolve against arcpy.env.workspace
    and delete a real dataset, so they must never be passed to Delete().
    """
    value = item.value
    if value is None:
        return False
    if not isinstance(value, str):
        return True
    cleaned = value.strip()
    lower = cleaned.casefold()
    for prefix in _MEMORY_PREFIXES:
        if lower.startswith(prefix):
            leaf = cleaned[len(prefix) :].strip()
            return bool(leaf) and ".." not in leaf and "/" not in leaf and "\\" not in leaf
    return False


def _delete_callable(arcpy: Any | None = None) -> Any | None:
    module = arcpy if arcpy is not None else sys.modules.get("arcpy")
    if module is None:
        return None
    management = getattr(module, "management", None)
    delete_fn = getattr(management, "Delete", None) if management is not None else None
    return delete_fn if callable(delete_fn) else None


def _cleanup_evicted(
    evicted: list[SessionReference],
    *,
    arcpy: Any | None = None,
) -> int:
    """Best-effort ArcPy disposal of evicted handles; must run outside _LOCK."""
    if not evicted:
        return 0
    delete_fn = _delete_callable(arcpy)
    if delete_fn is None:
        return 0
    cleaned = 0
    for item in evicted:
        if not _is_qualified_temporary_handle(item):
            continue
        try:
            delete_fn(item.value)
            cleaned += 1
        except Exception:  # noqa: BLE001
            continue
    return cleaned


def _prune_expired_locked(now: float) -> list[SessionReference]:
    expired_keys = [
        key
        for key, item in _REFERENCES.items()
        if now - item.created_monotonic >= _TTL_SECONDS
    ]
    evicted: list[SessionReference] = []
    for key in expired_keys:
        item = _REFERENCES.pop(key, None)
        if item is not None:
            evicted.append(item)
    return evicted


def _evict_overflow_locked(target_size: int) -> list[SessionReference]:
    evicted: list[SessionReference] = []
    while len(_REFERENCES) > target_size:
        _key, item = _REFERENCES.popitem(last=False)
        evicted.append(item)
    return evicted


def configure(
    *,
    max_references: int | None = None,
    ttl_seconds: float | None = None,
    arcpy: Any | None = None,
) -> tuple[int, float]:
    """Configure bounded capacity and TTL for session references."""
    global _MAX_REFERENCES, _TTL_SECONDS
    if max_references is not None:
        if (
            isinstance(max_references, bool)
            or not isinstance(max_references, int)
            or max_references < 1
        ):
            raise ValueError("max_references must be a positive integer")
    if ttl_seconds is not None:
        if (
            isinstance(ttl_seconds, bool)
            or not isinstance(ttl_seconds, (int, float))
            or not math.isfinite(ttl_seconds)
            or ttl_seconds <= 0
        ):
            raise ValueError("ttl_seconds must be a positive finite number")
    evicted: list[SessionReference] = []
    with _LOCK:
        if max_references is not None:
            _MAX_REFERENCES = max_references
        if ttl_seconds is not None:
            _TTL_SECONDS = float(ttl_seconds)
        evicted.extend(_prune_expired_locked(time.monotonic()))
        evicted.extend(_evict_overflow_locked(_MAX_REFERENCES))
        configured = (_MAX_REFERENCES, _TTL_SECONDS)
    _cleanup_evicted(evicted, arcpy=arcpy)
    return configured


def prune_expired(*, arcpy: Any | None = None) -> int:
    """Remove all expired references and return the number evicted."""
    with _LOCK:
        evicted = _prune_expired_locked(time.monotonic())
    _cleanup_evicted(evicted, arcpy=arcpy)
    return len(evicted)


def is_reference(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(_PREFIX)


def register(
    value: Any,
    *,
    kind: str,
    name: str,
    source: str,
    arcpy: Any | None = None,
) -> str:
    reference = _PREFIX + secrets.token_urlsafe(18)
    now_wall = time.time()
    now_mono = time.monotonic()
    item = SessionReference(
        reference,
        kind,
        value,
        name,
        source,
        now_wall,
        created_monotonic=now_mono,
        last_accessed_at=now_wall,
    )
    evicted: list[SessionReference] = []
    with _LOCK:
        evicted.extend(_prune_expired_locked(now_mono))
        evicted.extend(_evict_overflow_locked(max(0, _MAX_REFERENCES - 1)))
        _REFERENCES[reference] = item
    _cleanup_evicted(evicted, arcpy=arcpy)
    return reference


def resolve(
    reference: str,
    *,
    expected_kinds: set[str] | None = None,
    arcpy: Any | None = None,
) -> Any:
    now_mono = time.monotonic()
    evicted: list[SessionReference] = []
    error: RuntimeError | None = None
    resolved_value: Any = None
    with _LOCK:
        evicted = _prune_expired_locked(now_mono)
        item = _REFERENCES.get(reference)
        if item is None:
            error = RuntimeError("临时对象引用不存在或所属 MCP/窗口宿主进程已重启")
        elif expected_kinds and item.kind not in expected_kinds:
            error = RuntimeError(f"临时对象类型为 {item.kind!r}，期望 {sorted(expected_kinds)}")
        else:
            _REFERENCES.move_to_end(reference)
            item.last_accessed_at = time.time()
            resolved_value = item.value
    _cleanup_evicted(evicted, arcpy=arcpy)
    if error is not None:
        raise error
    return resolved_value


def list_public(*, arcpy: Any | None = None) -> list[dict[str, Any]]:
    with _LOCK:
        evicted = _prune_expired_locked(time.monotonic())
        public_items = [item.public() for item in _REFERENCES.values()]
    _cleanup_evicted(evicted, arcpy=arcpy)
    return public_items


def release(arcpy: Any, reference: str) -> dict[str, Any]:
    with _LOCK:
        evicted = _prune_expired_locked(time.monotonic())
        item = _REFERENCES.get(reference)
    _cleanup_evicted(evicted, arcpy=arcpy)
    if item is None:
        raise RuntimeError("临时对象引用不存在或已释放")

    deleted = False
    if _is_qualified_temporary_handle(item):
        delete_fn = _delete_callable(arcpy)
        if delete_fn is not None:
            try:
                delete_fn(item.value)
                deleted = True
            except Exception as exc:  # noqa: BLE001
                exists_fn = getattr(arcpy, "Exists", None)
                still_present = True
                if callable(exists_fn):
                    try:
                        still_present = bool(exists_fn(item.value))
                    except Exception:  # noqa: BLE001
                        still_present = True
                if still_present:
                    raise RuntimeError(
                        f"释放临时对象失败，引用已保留以便重试：{exc}"
                    ) from exc

    with _LOCK:
        if _REFERENCES.get(reference) is item:
            _REFERENCES.pop(reference, None)

    result = item.public()
    result.update({"ok": True, "released": True, "arcpy_deleted": deleted})
    return result


def clear_for_tests() -> None:
    with _LOCK:
        _REFERENCES.clear()
