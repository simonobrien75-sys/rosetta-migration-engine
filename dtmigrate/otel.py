"""OpenTelemetry ingest mode: where Prometheus metrics land in Grail when they travel via an OTel Collector.

Everything here rests on docs/otel-assumptions.md (register O1-O24, open questions Q1-Q12). Nothing has been
tested against a tenant. The functions are pure; the translator (transform/translate.py) calls them.

Modes (`--ingest-mode`): oneagent = the existing OneAgent mapping (unchanged); otel = every Prometheus metric
targets its ingested name; hybrid = the OneAgent mapping where Rosetta has one, otherwise otel.
Naming (`--otel-naming`): default = names unchanged (O5); trim-suffixes = Collector `trim_metric_suffixes: true`
(O6); lowercase = Dynatrace lowercases metric keys (O7, Q1).
"""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field
from pathlib import Path

MODES = ("oneagent", "otel", "hybrid")
NAMINGS = ("default", "trim-suffixes", "lowercase")
OVERRIDES_FILE = "otel_type_overrides.csv"
_UNITS = r"_(seconds|bytes|ratio|percent)$"


class OtelUnsupported(Exception):
    """The metric cannot be queried in Grail after OTLP ingest (the message is the report reason)."""


@dataclass
class OtelConfig:
    mode: str = "otel"
    naming: str = "default"
    overrides: list[tuple[str, str]] = field(default_factory=list)      # (regex, type)

    @property
    def trim(self) -> bool:
        return self.naming == "trim-suffixes"

    @property
    def lower(self) -> bool:
        return self.naming == "lowercase"


def load_overrides(directory: Path | str) -> list[tuple[str, str]]:
    path = Path(directory) / OVERRIDES_FILE
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return [(r["metric_pattern"].strip(), r["type"].strip()) for r in csv.DictReader(f)
                if (r.get("metric_pattern") or "").strip()]


def prom_name_to_grail(name: str, mtype: str, trim_suffixes: bool = False, lowercase: bool = False,
                       histogram_suffix: str = "") -> str:
    """Grail metric key for a Prometheus metric name (O5, O7, O16). mtype: counter | gauge | histogram |
    summary | untyped. Raises ValueError for summaries (O17)."""
    if mtype == "summary":
        raise ValueError("summaries are not supported by Dynatrace OTLP ingest")
    base = name
    if mtype == "histogram":
        base = re.sub(r"_(bucket|sum|count)$", "", base)           # the receiver merges them (O16)
    if trim_suffixes:
        base = re.sub(r"_total$", "", base)
        base = re.sub(_UNITS, "", base)
    base = re.sub(r"[^A-Za-z0-9_.\-]", "_", base)
    if not base[:1].isalpha():
        base = "m" + base                                          # keys must start with a letter (inferred)
    if lowercase:
        base = base.lower()
    return base + (histogram_suffix if mtype == "histogram" else "")


def dimension(label: str) -> str:
    """Grail dimension for a Prometheus label: job/instance are resource attributes (O19, O20); others are
    lowercased and sanitised (O7)."""
    if label == "job":
        return "service.name"
    if label == "instance":
        return "service.instance.id"
    return re.sub(r"[^a-z0-9._\-]", "_", label.lower())


RESOURCE_LABELS = {"job": "O19/O20: `job` → `service.name` (verified on a trial tenant 2026-11-03)",
                   "instance": "O19/O20: `instance` → `service.instance.id` (verified on a trial tenant 2026-11-03)"}
VERIFIED = ("O19/O20",)   # recorded for traceability, but no longer lowers confidence


@dataclass
class Resolved:
    key: str
    mtype: str                  # counter | gauge | histogram
    note: str
    assumptions: list[str] = field(default_factory=list)       # unverified assumptions this mapping rests on


def detect_type(name: str, fn: str | None, labels: dict, overrides: list[tuple[str, str]] = ()) -> str:
    """counter | gauge | histogram | summary | bucket | created | histsum. Prometheus naming conventions plus
    usage: a metric inside rate()/increase() is a counter; `_sum`/`_count` only count as histogram parts there."""
    if "quantile" in labels:
        return "summary"
    for pattern, kind in overrides:
        if re.fullmatch(pattern, name):
            return kind
    if name.endswith("_created"):
        return "created"
    if name.endswith("_bucket"):
        return "bucket"
    if name.endswith(("_sum", "_count")) and fn in ("rate", "increase"):
        return "histsum"
    if name.endswith("_total") or fn in ("rate", "increase"):
        return "counter"
    return "gauge"


def _name_assumptions(name: str, key: str, mtype: str, cfg: OtelConfig) -> list[str]:
    out = []
    # O7 mixed-case keys: VERIFIED on a trial tenant 2026-11-03 (docs/trial-results-day2.md): kept as-is with
    # a default Collector. Checked once per estate via its Collector config (Q11), not per tile.
    if ":" in name:
        out.append("O7: ':' (recording rule) replaced by '_' is inferred (Q1)")
    if cfg.trim and re.sub(r"[^A-Za-z0-9_.\-]", "_", name) != key:
        out.append("O5/O6: suffix trimming list is unverified; confirm the Collector setting (Q11)")
    return out


def resolve(name: str, fn: str | None, labels: dict, cfg: OtelConfig) -> Resolved:
    """Grail key and type for a Prometheus selector, or OtelUnsupported."""
    kind = detect_type(name, fn, labels, cfg.overrides)
    if kind == "summary":
        raise OtelUnsupported(f"`{name}` is a summary (quantile); Dynatrace does not ingest summaries (O17)")
    if kind == "created":
        raise OtelUnsupported(f"`{name}` is a start-time series; the receiver does not ingest it as a metric (O16)")
    if kind == "bucket":
        raise OtelUnsupported(f"`{name}` is folded into one histogram by the receiver (O16); only "
                              "histogram_quantile() over rate(_bucket) is translated")
    if kind == "histsum":
        raise OtelUnsupported(f"`{name}` is a histogram/summary sum or count folded by the receiver (O16); "
                              "the DQL accessors are unverified (Q4)")
    if kind == "histogram":
        raise OtelUnsupported(f"histogram family `{name}` used outside histogram_quantile or sum/count")
    key = prom_name_to_grail(name, kind, cfg.trim, cfg.lower)
    note = {"counter": "counter ingested as delta via cumulativetodelta (O8, O9)",
            "gauge": "gauge ingested as-is (O9)"}[kind]
    if kind == "counter" and not name.endswith("_total"):
        note += "; counter type inferred from rate()/increase() usage"
    return Resolved(key, kind, note, _name_assumptions(name, key, kind, cfg))


def resolve_family(family: str, cfg: OtelConfig) -> Resolved:
    """Grail key for a histogram family (name without `_bucket`)."""
    key = prom_name_to_grail(family, "histogram", cfg.trim, cfg.lower)
    return Resolved(key, "histogram", "histogram merged from _bucket/_sum/_count by the receiver (O16)",
                    ["O14/O16: histogram key (a `.histogram` suffix?) and the 12-bucket limit are unverified (Q3)"]
                    + _name_assumptions(family, key, "histogram", cfg))
