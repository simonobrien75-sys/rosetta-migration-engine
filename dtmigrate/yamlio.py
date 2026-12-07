"""YAML output. Uses PyYAML when installed, otherwise a tiny emitter that is
enough for Monaco manifests/configs (dicts, lists, scalars)."""
from __future__ import annotations

import json

try:
    import yaml  # type: ignore
except ImportError:  # pragma: no cover - exercised only without PyYAML
    yaml = None


if yaml is not None:
    class _NoAliasDumper(yaml.SafeDumper):
        def ignore_aliases(self, data):  # Monaco configs read better without &id001 anchors
            return True


def dump(data) -> str:
    if yaml is not None:
        return yaml.dump(data, Dumper=_NoAliasDumper, sort_keys=False, allow_unicode=True, default_flow_style=False)
    return mini_dump(data)


def load(text: str):
    if yaml is None:
        raise RuntimeError("PyYAML not installed; YAML reading unavailable")
    return yaml.safe_load(text)


def mini_dump(data, indent: int = 0) -> str:
    pad = "  " * indent
    lines: list[str] = []
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, (dict, list)) and v:
                lines.append(f"{pad}{k}:")
                lines.append(mini_dump(v, indent + 1).rstrip("\n"))
            else:
                lines.append(f"{pad}{k}: {_scalar(v)}")
    elif isinstance(data, list):
        for item in data:
            if isinstance(item, (dict, list)) and item:
                body = mini_dump(item, indent + 1).rstrip("\n").split("\n")
                lines.append(f"{pad}- {body[0].lstrip()}")
                lines.extend(body[1:])
            else:
                lines.append(f"{pad}- {_scalar(item)}")
    else:
        lines.append(pad + _scalar(data))
    return "\n".join(lines) + "\n"


def _scalar(v) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if v == {} or v == []:
        return "{}" if isinstance(v, dict) else "[]"
    return json.dumps(str(v), ensure_ascii=False)  # JSON strings are valid YAML double-quoted scalars
