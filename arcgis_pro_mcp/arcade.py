"""Validation for the deliberately small Arcade expression subset exposed by MCP."""

from __future__ import annotations

import re

_SAFE_FUNCTIONS = frozenset(
    {
        "abs",
        "capitalize",
        "ceil",
        "concatenate",
        "date",
        "dateonly",
        "decode",
        "defaultvalue",
        "floor",
        "iif",
        "isempty",
        "left",
        "lower",
        "max",
        "mid",
        "min",
        "number",
        "proper",
        "replace",
        "right",
        "round",
        "text",
        "timeonly",
        "trim",
        "upper",
        "when",
    }
)
_SAFE_WORDS = frozenset({"and", "or", "not", "true", "false", "null", "nan"})
_IDENTIFIER_RE = re.compile(r"\$?[A-Za-z_][A-Za-z0-9_]*")
_FEATURE_MEMBER_RE = re.compile(r"(?i)\$feature\s*\.\s*[A-Za-z_][A-Za-z0-9_]*")
_FEATURE_INDEX_RE = re.compile(r"(?i)\$feature\s*\[\s*(?:\"\"|'')\s*\]")


def _scan_and_mask_strings(value: str) -> str:
    """Scan Arcade single/double-quoted strings and reject forbidden non-string syntax."""
    out: list[str] = []
    i = 0
    length = len(value)
    prev_was_string = False

    while i < length:
        ch = value[i]
        if ch in ('"', "'"):
            if prev_was_string:
                raise RuntimeError("Arcade expression 包含无效的相邻字符串字面量")
            quote = ch
            i += 1
            closed = False
            while i < length:
                cur = value[i]
                if cur in ("\r", "\n"):
                    raise RuntimeError("Arcade expression 包含未闭合字符串")
                if cur == "\\":
                    if i + 1 >= length or value[i + 1] in ("\r", "\n"):
                        raise RuntimeError("Arcade expression 包含未闭合字符串")
                    i += 2
                    continue
                if cur == quote:
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise RuntimeError("Arcade expression 包含未闭合字符串")
            out.append(quote + quote)
            prev_was_string = True
            continue

        if ch == "`":
            raise RuntimeError("仅允许单一 Arcade 表达式；禁止模板字符串")

        if ch in (";", "{", "}"):
            raise RuntimeError("仅允许单一 Arcade 表达式；禁止注释、语句和代码块")

        if i + 1 < length:
            pair = value[i : i + 2]
            if pair in ("//", "/*", "*/"):
                raise RuntimeError("仅允许单一 Arcade 表达式；禁止注释、语句和代码块")

        out.append(ch)
        if not ch.isspace():
            prev_was_string = False
        i += 1

    return "".join(out)


def validate_safe_arcade_expression(expression: str, *, maximum: int = 8000) -> str:
    """Accept only expression-form Arcade without dynamic or remote data access.

    This is intentionally narrower than the full language.  It permits field
    references, literals, operators, and a small pure-function allowlist.  It
    lexically scans string literals before checking for comments/statements so
    string constants such as URLs are accepted while comments, statements,
    blocks, and unallowlisted identifiers outside strings are rejected.
    """

    value = str(expression or "").strip()
    if not value or len(value) > maximum or "\x00" in value:
        raise RuntimeError(f"expression 必须为 1–{maximum} 字符")

    masked = _scan_and_mask_strings(value)

    # Mask complete member/index references before validating remaining names.
    lexical = _FEATURE_MEMBER_RE.sub(" ", masked)
    lexical = _FEATURE_INDEX_RE.sub(" ", lexical)
    if re.search(r"\$", lexical):
        raise RuntimeError("仅允许通过 $feature.FIELD 或 $feature['FIELD'] 引用字段")

    for match in _IDENTIFIER_RE.finditer(lexical):
        token = match.group(0)
        lowered = token.casefold()
        if lowered in _SAFE_WORDS:
            continue
        tail = lexical[match.end() :].lstrip()
        if lowered in _SAFE_FUNCTIONS and tail.startswith("("):
            continue
        raise RuntimeError(f"Arcade expression 包含未允许的标识符或函数：{token!r}")
    return value
