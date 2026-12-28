"""Multi-turn message history reconstruction with verified evidence references."""

from __future__ import annotations

import re
from typing import Any

from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, UserPromptPart

_TOKEN_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def build_history(messages: list[dict[str, Any]]) -> list[ModelMessage]:
    """Convert recent completed Studio messages into clean PydanticAI message history."""
    result: list[ModelMessage] = []
    for item in messages[-12:]:
        if item.get("status") != "done":
            continue
        if item.get("role") == "user":
            result.append(ModelRequest(parts=[UserPromptPart(item["template"])]))
            continue

        lookup = {
            c["token"]: c["display_value"]
            for c in item.get("citations", [])
            if c.get("source") != "llm" and "token" in c and "display_value" in c
        }
        rendered = _TOKEN_RE.sub(lambda m: lookup.get(m.group(1), "[未验证数值]"), item["template"])
        refs = [
            f"{c['frame_id']}[{c['row']}, {c['column']}]"
            for c in item.get("citations", [])
            if "frame_id" in c and "row" in c and "column" in c
        ]
        tables = [
            f"{t['frame_id']}({', '.join(t['columns'])})"
            for t in item.get("tables", [])
            if "frame_id" in t
        ]
        parts = [rendered]
        if refs:
            parts.append("已引用单元格：" + ", ".join(dict.fromkeys(refs)))
        if tables:
            parts.append("已展示表格：" + ", ".join(dict.fromkeys(tables)))
        result.append(ModelResponse(parts=[TextPart("\n".join(parts))]))
    return result
