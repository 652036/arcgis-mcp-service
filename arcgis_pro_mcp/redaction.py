"""Small, dependency-free redaction helpers for public MCP responses."""
from __future__ import annotations

import math
import re
from typing import Any
from urllib.parse import unquote

_SENSITIVE_KEY_PARTS = ('password', 'passwd', 'pwd', 'secret', 'token', 'cookie', 'credential', 'authorization', 'private_key', 'privatekey', 'api_key', 'apikey', 'access_key', 'accesskey', 'account_key', 'accountkey', 'subscription_key', 'subscriptionkey', 'signature')
_LONG_KEY_TOKEN = 'password(?:[_-]?utf8)?|passwd|secret|token|cookie|api[_-]?key|access[_-]?key|account[_-]?key|credential|authorization|private[_-]?key|subscription[_-]?key|signature'
_SHORT_KEY_TOKEN = 'pwd|sig'
_KEY_NAME = f'(?:[A-Za-z0-9_-]*?(?:{_LONG_KEY_TOKEN})|(?:[A-Za-z0-9_-]+[_-])?(?:{_SHORT_KEY_TOKEN}))'
_URL_USERINFO_RE = re.compile('(?i)(?P<scheme>\\b[a-z][a-z0-9+.-]*://)(?:[^/?#\\s]+@)')
_BEARER_RE = re.compile('(?i)\\b(Bearer|Basic)\\s+[A-Za-z0-9._~+/=-]+')
_SENSITIVE_KEY_EXACT_RE = re.compile(f'(?i)^(?:{_KEY_NAME})$')
_QUERY_PARAM_RE = re.compile('([?&])([^=&#\\s]+)=([^&#\\s]*)')
_ASSIGNMENT_SECRET_RE = re.compile(f"""(?i)((?:\\"{_KEY_NAME}\\"|'{_KEY_NAME}'|(?<![A-Za-z0-9_-]){_KEY_NAME}\\b)\\s*[:=]\\s*)(?:\\[REDACTED\\]|\\"(?:\\\\.|\\"\\"|[^\\"\\\\])*\\"|'(?:\\\\.|''|[^'\\\\])*'|[^;,\\s&}}\\]]+)""")
_QUICK_ASSIGN_HINTS = ('pass', 'pwd', 'secr', 'toke', 'cook', 'cred', 'auth', 'key', 'sig')

def _decode_query_key(raw_key: str) -> str:
    decoded = raw_key
    for _ in range(8):
        if '%' not in decoded:
            break
        nxt = unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    return decoded

def _redact_query_param(match: re.Match[str]) -> str:
    delim, raw_name = (match.group(1), match.group(2))
    decoded = _decode_query_key(raw_name)
    if _SENSITIVE_KEY_EXACT_RE.fullmatch(raw_name) or _SENSITIVE_KEY_EXACT_RE.fullmatch(decoded):
        return f'{delim}{raw_name}=[REDACTED]'
    return match.group(0)

def redact_text(value: Any) -> str:
    text = value if type(value) is str else str(value)
    if not text:
        return text
    colon_idx = text.find(':')
    has_colon = colon_idx != -1 and (colon_idx != 1 or text.find(':', 2) != -1 or (not text[0].isalpha()))
    has_eq = '=' in text
    if not has_colon and (not has_eq):
        if (' ' in text or '\t' in text) and ('b' in text or 'B' in text):
            return _BEARER_RE.sub(lambda m: f'{m.group(1)} [REDACTED]', text)
        return text
    if has_colon and '://' in text and ('@' in text):
        text = _URL_USERINFO_RE.sub('\\g<scheme>[REDACTED]@', text)
    if (' ' in text or '\t' in text) and ('b' in text or 'B' in text):
        text = _BEARER_RE.sub(lambda m: f'{m.group(1)} [REDACTED]', text)
    if has_eq and ('?' in text or '&' in text):
        text = _QUERY_PARAM_RE.sub(_redact_query_param, text)
    lowered = text.lower()
    if any(h in lowered for h in _QUICK_ASSIGN_HINTS):
        text = _ASSIGNMENT_SECRET_RE.sub('\\1[REDACTED]', text)
    return text

def _is_sensitive_key(key: str) -> bool:
    lowered = key.casefold()
    if any(part in lowered for part in _SENSITIVE_KEY_PARTS):
        return True
    return bool(_SENSITIVE_KEY_EXACT_RE.fullmatch(key))

def redact_sensitive(value: Any) -> Any:
    t = type(value)
    if t is str:
        return redact_text(value)
    if t is dict or isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            rendered_key = key if type(key) is str else str(key)
            result[rendered_key] = '[REDACTED]' if _is_sensitive_key(rendered_key) else redact_sensitive(item)
        return result
    if t is list or isinstance(value, (list, tuple, set)):
        return [redact_sensitive(item) for item in value]
    return value

def redact_text_values(value: Any, json_compatible: bool=False) -> Any:
    t = type(value)
    if t is str:
        return redact_text(value)
    if value is None or t is int or t is bool:
        return value
    if t is float:
        if json_compatible and not math.isfinite(value):
            return None
        return value
    if t is dict or isinstance(value, dict):
        return {
            key if type(key) is str else str(key): redact_text_values(item, json_compatible)
            for key, item in value.items()
        }
    if t is list or isinstance(value, (list, tuple, set)):
        return [redact_text_values(item, json_compatible) for item in value]
    if isinstance(value, str):
        return redact_text(str.__str__(value))
    if json_compatible:
        if isinstance(value, frozenset):
            return [redact_text_values(item, json_compatible) for item in value]
        if isinstance(value, bool):
            return bool(value)
        if isinstance(value, int):
            return int(value)
        if isinstance(value, float):
            fval = float(value)
            return None if not math.isfinite(fval) else fval
        return redact_text(value)
    return value

def safe_error(value: Any, limit: int=1000) -> str:
    return redact_text(value)[:max(0, int(limit))]
