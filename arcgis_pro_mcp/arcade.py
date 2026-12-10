"""Validation for the deliberately small Arcade expression subset exposed by MCP."""
from __future__ import annotations

import re

_SAFE_FUNCTIONS = frozenset('abs capitalize ceil concatenate date dateonly decode defaultvalue floor iif isempty left lower max mid min number proper replace right round text timeonly trim upper when'.split())
_SAFE_WORDS = frozenset({'and', 'or', 'not', 'true', 'false', 'null', 'nan'})
_NUMBER_RE = re.compile('\\b\\d+(?:\\.\\d+)?(?:[eE][+-]?\\d+)?\\b')
_IDENTIFIER_RE = re.compile('\\$?[A-Za-z_][A-Za-z0-9_]*')
_FEATURE_MEMBER_RE = re.compile('(?i)\\$feature\\s*\\.\\s*[A-Za-z_][A-Za-z0-9_]*')
_FEATURE_INDEX_RE = re.compile('(?i)\\$feature\\s*\\[\\s*(?:\\"\\"|\'\')\\s*\\]')
_FEATURE_CALL_RE = re.compile('(?i)\\$feature\\s*(?:\\.\\s*[A-Za-z_][A-Za-z0-9_]*|\\[\\s*(?:\\"\\"|\'\')\\s*\\])\\s*\\(')
_ASSIGNMENT_RE = re.compile('(?<![=!<>])=(?!=)|[+\\-*/%]=')

def _scan_and_mask_strings(value: str) -> str:
    out: list[str] = []
    i = 0
    length = len(value)
    prev_was_string = False
    while i < length:
        ch = value[i]
        if ch in ('"', "'"):
            if prev_was_string:
                raise RuntimeError('Arcade expression 包含无效的相邻字符串字面量')
            quote = ch
            i += 1
            closed = False
            while i < length:
                cur = value[i]
                if cur in ('\r', '\n', '\u2028', '\u2029'):
                    raise RuntimeError('Arcade expression 包含未闭合字符串')
                if cur == '\\':
                    if i + 1 >= length or value[i + 1] in ('\r', '\n', '\u2028', '\u2029'):
                        raise RuntimeError('Arcade expression 包含未闭合字符串')
                    i += 2
                    continue
                if cur == quote:
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise RuntimeError('Arcade expression 包含未闭合字符串')
            out.append(quote + quote)
            prev_was_string = True
            continue
        if ch == '`':
            raise RuntimeError('仅允许单一 Arcade 表达式；禁止模板字符串')
        if ch in (';', '{', '}', '\u2028', '\u2029'):
            raise RuntimeError('仅允许单一 Arcade 表达式；禁止注释、语句和代码块')
        if i + 1 < length and value[i:i + 2] in ('//', '/*', '*/'):
            raise RuntimeError('仅允许单一 Arcade 表达式；禁止注释、语句和代码块')
        out.append(ch)
        if not ch.isspace():
            prev_was_string = False
        i += 1
    return ''.join(out)

def validate_safe_arcade_expression(expression: str, *, maximum: int=8000) -> str:
    value = str(expression or '').strip()
    if not value or len(value) > maximum or '\x00' in value:
        raise RuntimeError(f'expression 必须为 1–{maximum} 字符')
    masked = _scan_and_mask_strings(value)
    if _ASSIGNMENT_RE.search(masked):
        raise RuntimeError('仅允许单一 Arcade 表达式；禁止赋值语句')
    if _FEATURE_CALL_RE.search(masked):
        raise RuntimeError("仅允许通过 $feature.FIELD 或 $feature['FIELD'] 引用字段，禁止方法调用")
    lexical = _FEATURE_INDEX_RE.sub(' ', _FEATURE_MEMBER_RE.sub(' ', masked))
    if '$' in lexical:
        raise RuntimeError("仅允许通过 $feature.FIELD 或 $feature['FIELD'] 引用字段")
    lexical = _NUMBER_RE.sub(' ', lexical)
    for match in _IDENTIFIER_RE.finditer(lexical):
        token = match.group(0)
        lowered = token.casefold()
        if lowered in _SAFE_WORDS:
            continue
        if lowered in _SAFE_FUNCTIONS and lexical[match.end():].lstrip().startswith('('):
            continue
        raise RuntimeError(f'Arcade expression 包含未允许的标识符或函数：{token!r}')
    return value


_RETURN_PREFIX_RE = re.compile('^return\\b', re.IGNORECASE)


def validate_safe_attribute_rule_expression(expression: str, *, maximum: int=65535) -> str:
    value = str(expression or '').strip()
    if not value or len(value) > maximum or '\x00' in value:
        raise RuntimeError(f'script_expression 必须为 1–{maximum} 字符')
    body = value
    if _RETURN_PREFIX_RE.match(body):
        body = body[6:].strip()
        if body.endswith(';'):
            body = body[:-1].strip()
    elif body.endswith(';'):
        body = body[:-1].strip()
    if not body:
        raise RuntimeError('script_expression 不能为空')
    validate_safe_arcade_expression(body, maximum=maximum)
    return value

