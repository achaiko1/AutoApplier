"""Just enough JSON-schema checking for the schemas this app sends (object/array/string/integer/number/boolean,
enum, required, additionalProperties: false, minimum/maximum). Local models don't always honour a schema,
so every structured local answer is checked before it is used."""
from __future__ import annotations

import json
import re
from typing import Any, Optional


def errors(value: Any, schema: dict, path: str = "$") -> list[str]:
    out: list[str] = []
    t = schema.get("type")
    if "enum" in schema and value not in schema["enum"]:
        return [f"{path}: {str(value)[:60]!r} not one of the allowed values"]
    if t == "object":
        if not isinstance(value, dict):
            return [f"{path}: expected object"]
        for k in schema.get("required", []):
            if k not in value:
                out.append(f"{path}.{k}: missing")
        props = schema.get("properties", {})
        for k, v in value.items():
            if k in props:
                out += errors(v, props[k], f"{path}.{k}")
            elif schema.get("additionalProperties") is False:
                out.append(f"{path}.{k}: not allowed")
    elif t == "array":
        if not isinstance(value, list):
            return [f"{path}: expected array"]
        for i, v in enumerate(value):
            out += errors(v, schema.get("items", {}), f"{path}[{i}]")
    elif t == "string":
        if not isinstance(value, str):
            out.append(f"{path}: expected string")
    elif t == "boolean":
        if not isinstance(value, bool):
            out.append(f"{path}: expected boolean")
    elif t in ("integer", "number"):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or (t == "integer" and not float(value).is_integer()):
            out.append(f"{path}: expected {t}")
        else:
            if "minimum" in schema and value < schema["minimum"]:
                out.append(f"{path}: below minimum")
            if "maximum" in schema and value > schema["maximum"]:
                out.append(f"{path}: above maximum")
    return out


def parse(text: Optional[str]) -> Any:
    """The JSON object in a reply, tolerating a code fence or stray text around it. None if there is none."""
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
