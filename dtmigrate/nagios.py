"""Parse Nagios-plugin style arguments (as used by Opsview service checks).

Nagios range semantics (https://nagios-plugins.org/doc/guidelines.html#THRESHOLDFORMAT):
  "10"    alert if value > 10 (or < 0)      -> "" (plugin default direction,
                                               resolved from the Rosetta 'direction' column)
  "10:"   alert if value < 10               -> BELOW 10
  "~:10"  alert if value > 10               -> ABOVE 10
  "10:20" alert if value < 10 or > 20       -> two-sided: upper bound used, flagged
  "@a:b"  alert if inside the range         -> flagged; mapped to one bound only when the other
                                               bound is the natural limit (0 or 100)

Nothing here may crash on odd input: unparseable values raise Unparseable (a ValueError) and
per-host macros (%DISK_WARNING%, $_HOSTX$) raise MacroThreshold, so callers can route the check to
manual review instead of silently dropping it.
"""
from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field

FLAG_ALIASES = {"--warning": "-w", "--critical": "-c", "--path": "-p",
                "--partition": "-p", "--hostname": "-H", "--url": "-u"}

MACRO = re.compile(r"%[A-Za-z_][A-Za-z0-9_]*%|\$[A-Za-z_][A-Za-z0-9_]*\$")
_NUMBER = re.compile(r"^([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s*([A-Za-z%]*)$")
_SIZE_MB = {"b": 1 / 1048576, "k": 1 / 1024, "kb": 1 / 1024, "m": 1.0, "mb": 1.0, "g": 1024.0, "gb": 1024.0,
            "t": 1048576.0, "tb": 1048576.0}
_TIME_S = {"us": 1e-6, "ms": 1e-3, "s": 1.0}


class Unparseable(ValueError):
    """A threshold or argument that cannot be turned into a number."""


class MacroThreshold(Unparseable):
    """A threshold supplied by a per-host macro: the value is not in the service check."""


def _tokens(args: str) -> list[str]:
    try:
        return shlex.split(args or "", posix=True)
    except ValueError:                      # unbalanced quotes etc.: degrade, never crash
        return (args or "").split()


def parse_args_multi(args: str) -> dict[str, list[str]]:
    """Like parse_args but keeps repeated flags: '-p / -p /var' -> {'-p': ['/', '/var']}."""
    out: dict[str, list[str]] = {}
    tokens = _tokens(args)
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if "=" in tok and tok.startswith("--"):
            k, v = tok.split("=", 1)
            out.setdefault(FLAG_ALIASES.get(k, k), []).append(v)
        elif tok.startswith("-") and len(tok) > 1:
            k = FLAG_ALIASES.get(tok, tok)
            nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
            if nxt and not (nxt.startswith("-") and not _is_number(nxt)):
                out.setdefault(k, []).append(nxt)
                i += 1
            else:
                out.setdefault(k, []).append("")
        i += 1
    return out


def parse_args(args: str) -> dict[str, str]:
    """'-w 20% -c 10% -p /' -> {'-w': '20%', '-c': '10%', '-p': '/'} (last occurrence wins)."""
    return {k: v[-1] for k, v in parse_args_multi(args).items()}


def parse_number(text: str) -> tuple[float, str]:
    """'20%' -> (20, '%'); '5G' -> (5120, 'size', in MB); '1500ms' -> (1.5, 'time', in seconds);
    '2.5' -> (2.5, ''). Raises MacroThreshold / Unparseable."""
    s = (text or "").strip()
    macro = MACRO.search(s)
    if macro:
        raise MacroThreshold(f"threshold '{s}' uses the macro {macro.group(0)}")
    m = _NUMBER.match(s)
    if not m:
        raise Unparseable(f"cannot parse threshold '{s}'")
    value, unit = float(m.group(1)), m.group(2)
    if value != value or value in (float("inf"), float("-inf")):
        raise Unparseable(f"non-finite threshold '{s}'")
    if unit == "":
        return value, ""
    if unit == "%":
        return value, "%"
    u = unit.lower()
    if u in _TIME_S:
        return value * _TIME_S[u], "time"
    if u in _SIZE_MB:
        return value * _SIZE_MB[u], "size"
    raise Unparseable(f"unknown unit '{unit}' in threshold '{s}'")


@dataclass
class Range:
    value: float
    condition: str                       # "" (plugin default) | ABOVE | BELOW
    kind: str = ""                       # "" | "%" | "size" (MB) | "time" (s)
    notes: list[str] = field(default_factory=list)


def parse_range_ex(spec: str) -> Range:
    """Parse one Nagios threshold value into a Range. Raises Unparseable / MacroThreshold."""
    notes: list[str] = []
    s = (spec or "").strip()
    if not s:
        raise Unparseable("empty threshold")
    if "," in s:
        notes.append(f"multi-value threshold '{s}': using first value (1-minute)")
        s = s.split(",")[0].strip()
    if s.startswith("@"):
        body = s[1:]
        lo, hi = body.split(":", 1) if ":" in body else (body, body)
        if hi in ("", "~", "100") and lo not in ("", "~"):
            v, k = parse_number(lo)
            notes.append(f"inside-range threshold '{spec}' treated as above {lo} (upper bound is the natural maximum)")
            return Range(v, "ABOVE", k, notes)
        if lo in ("", "~", "0") and hi not in ("", "~"):
            v, k = parse_number(hi)
            notes.append(f"inside-range threshold '{spec}' treated as below {hi} (lower bound is the natural minimum)")
            return Range(v, "BELOW", k, notes)
        v, k = parse_number(hi if hi not in ("", "~") else lo)
        notes.append(f"inside-range threshold '{spec}' cannot map to one static threshold")
        return Range(v, "ABOVE", k, notes)
    if ":" in s:
        lo, hi = s.split(":", 1)
        if hi == "":
            if lo in ("", "~"):
                raise Unparseable(f"threshold '{spec}' has no bound")
            v, k = parse_number(lo)
            return Range(v, "BELOW", k, notes)
        if lo in ("~", "", "0"):
            v, k = parse_number(hi)
            return Range(v, "ABOVE", k, notes)
        parse_number(lo)                  # validate the lower bound too
        v, k = parse_number(hi)
        notes.append(f"two-sided range '{spec}': using upper bound only")
        return Range(v, "ABOVE", k, notes)
    v, k = parse_number(s)
    return Range(v, "", k, notes)


def parse_range(spec: str) -> tuple[float, str, list[str]]:
    """Return (value, condition, notes) for one Nagios threshold value.

    Comma lists (check_load '5,4,3') take the first element and add a note.
    """
    r = parse_range_ex(spec)
    return r.value, r.condition, r.notes


def _is_number(s: str) -> bool:
    try:
        float(s.rstrip("%"))
        return True
    except ValueError:
        return False
