"""AppD metric-path map (rosetta/appd_metric_map.csv, copied from docs/appd-metric-map.csv).

Pattern grammar (docs/appd-workstream.md §7): `|`-separated segments. `{name}` matches exactly one
segment and is captured; `{path}`/`{leaf}` (the trailing catch-alls of the Custom Metrics / JMX /
Information Points rows) match one or more segments. A leading `*|` matches any prefix, or none; the
prefix is kept so `Application Infrastructure Performance|<tier>|Individual Nodes|<node>|...` dashboard
paths still bind tier and node.

Health rules use paths *relative* to the affected entity (`Average Response Time (ms)` on a BT rule).
`scope_root()` prepends the documented root for the rule's affects type before matching (fix for G1).
"""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

DEFAULT = Path(__file__).resolve().parent.parent.parent / "rosetta" / "appd_metric_map.csv"
MULTI = {"path", "leaf"}
_CONV = re.compile(r"^\s*x\s*(?:([*/])\s*([\d.]+))?\s*$")
_PREFIX = re.compile(r"^Application Infrastructure Performance\|([^|]+)(?:\|Individual Nodes\|([^|]+))?$")

# affects type -> root prepended to a relative health-rule path
ROOTS = {
    "BUSINESS_TRANSACTION_PERFORMANCE": "Business Transaction Performance|Business Transactions|{tier}|{bt}|",
    "TIER_NODE_TRANSACTION_PERFORMANCE": "Overall Application Performance|{tier}|",
    "SERVICE_ENDPOINTS": "Service Endpoints|{tier}|{service_endpoint}|",
    "BACKENDS": "Backends|Discovered backend call - {backend}|",
    "OVERALL_APPLICATION_PERFORMANCE": "Overall Application Performance|",
    "ERRORS": "Errors|{tier}|{error}|",
}


@dataclass
class Row:
    pattern: str
    classic: str
    grail: str
    dql: str
    unit_source: str
    unit_dt: str
    conversion: str
    level: str
    confidence: str
    notes: str
    regex: re.Pattern = None
    names: tuple = ()
    wildcards: int = 0
    literal_prefix: int = 0

    def convert(self, value: float) -> float:
        """Threshold in source units -> Dynatrace units (x, x*N, x/N only; the single conversion path)."""
        m = _CONV.match(self.conversion or "x")
        if not m:
            raise ValueError(f"unsupported conversion {self.conversion!r} for {self.pattern}")
        op, n = m.groups()
        if not op:
            return float(value)
        f = Fraction(n)
        return float(Fraction(str(value)) * f if op == "*" else Fraction(str(value)) / f)

    @property
    def leaf(self) -> str:
        return self.pattern.rsplit("|", 1)[-1]


def compile_pattern(p: str) -> tuple[re.Pattern, tuple[str, ...]]:
    names, parts, prefix = [], [], ""
    body = p
    if body.startswith("*|"):
        prefix, body = r"(?:(?P<_prefix>.+)\|)?", body[2:]
    for seg in body.split("|"):
        out, pos = "", 0
        for m in re.finditer(r"\{(\w+)\}", seg):
            out += re.escape(seg[pos:m.start()])
            name = m.group(1)
            names.append(name)
            out += f"(?P<{name}>.+)" if name in MULTI else f"(?P<{name}>[^|]+)"
            pos = m.end()
        parts.append(out + re.escape(seg[pos:]))
    return re.compile("^" + prefix + r"\|".join(parts) + "$"), tuple(names)


class MetricMap:
    def __init__(self, path: Path | str = DEFAULT):
        with open(path, newline="", encoding="utf-8") as f:
            raw = [{k: (v or "").strip() for k, v in r.items()} for r in csv.DictReader(f)]
        self.rows = []
        for r in raw:
            row = Row(r["source_path_pattern"], r["dt_classic_metric_key"], r["dt_grail_metric"], r["dql_template"],
                      r["unit_source"], r["unit_dt"], r["conversion"] or "x", r["entity_level"],
                      r["confidence"] or "none", r["notes"])
            row.regex, row.names = compile_pattern(row.pattern)
            row.wildcards = len(row.names) + row.pattern.startswith("*|")
            row.literal_prefix = len(re.split(r"\{|\*", row.pattern, maxsplit=1)[0])
            self.rows.append(row)
        # most specific first: fewest wildcards, then longest literal prefix
        self.ordered = sorted(self.rows, key=lambda r: (r.wildcards, -r.literal_prefix))

    def match(self, path: str) -> tuple[Row, dict[str, str]] | None:
        for row in self.ordered:
            m = row.regex.match(path or "")
            if m:
                b = {k: v for k, v in m.groupdict().items() if v is not None}
                pre = b.pop("_prefix", "")
                pm = _PREFIX.match(pre) if pre else None
                if pm:
                    b.setdefault("tier", pm.group(1))
                    if pm.group(2):
                        b.setdefault("node", pm.group(2))
                return row, b
        return None

    def resolve(self, path: str, affects: str = "") -> tuple[Row, dict[str, str], str] | None:
        """Match an absolute path, else the path rooted at the affected entity, else its leaf rooted.
        Returns (row, bindings, absolute path used)."""
        for cand in dict.fromkeys([path, scope_root(affects, path), scope_root(affects, path.rsplit("|", 1)[-1])]):
            if cand:
                hit = self.match(cand)
                if hit:   # bindings that are still the root's own {placeholder} come from the rule scope
                    return hit[0], {k: v for k, v in hit[1].items() if not re.fullmatch(r"\{\w+\}", v)}, cand
        return None


def scope_root(affects: str, relative_path: str) -> str:
    root = ROOTS.get(affects or "")
    return f"{root}{relative_path}" if root and relative_path else ""
