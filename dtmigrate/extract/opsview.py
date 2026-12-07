"""Opsview extractor: service checks (Nagios plugin + args) and host templates."""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from .. import nagios
from ..model import Alert, MetricRef, Query, Threshold
from . import http
from .http import ApiClient, env, env_opt, settings

log = logging.getLogger("dtmigrate.extract")

MODE_FLAGS = {"-f": "free", "-u": "used"}          # check_mem style flags
LOAD_PERIODS = ["1m", "5m", "15m"]                 # check_load -w a,b,c triplets
BUILTIN_PREFIX = "OneAgent built-in covers this"   # alerts.transform skips these (do-not-migrate)
MANUAL_PREFIX = "Manual migration required"        # alerts.transform skips these (manual)
SIZE_UNITS_MB = {"b": 1 / 1048576, "kb": 1 / 1024, "k": 1 / 1024, "mb": 1.0, "m": 1.0, "gb": 1024.0, "g": 1024.0,
                 "tb": 1048576.0, "t": 1048576.0}
AVAILABILITY_PLUGINS = {"check_icmp", "check_ping", "check_host_alive", "check_fping"}
AGENT_HEARTBEATS = {"check_opsview_agent", "_nrpe_check", "version"}
PASSIVE_KINDS = (("trap", "snmp_trap"), ("passive", "passive"), ("polling", "snmp_polling"))


def load_files(folder: Path) -> tuple[list[dict], list[dict]]:
    def rows(name):
        p = Path(folder, "opsview", name)
        return json.loads(p.read_text(encoding="utf-8")).get("list", []) if p.exists() else []
    return rows("servicechecks.json"), rows("hosttemplates.json")


LOGIN = "/rest/login"
HINT_401 = ("set OPSVIEW_USERNAME plus OPSVIEW_PASSWORD (the tool logs in via POST /rest/login) "
            "or a current OPSVIEW_TOKEN; tokens expire after 1h idle")
HINT_403 = "the Opsview user needs a role with CONFIGUREVIEW (view configuration) access"
MAX_PAGES = 10_000


class OpsviewAuth(http.Auth):
    """X-Opsview-Username + X-Opsview-Token. With a password, logs in and re-logs in after a 401."""
    hint_401, hint_403 = HINT_401, HINT_403

    def __init__(self, username: str, password: str = "", token: str = ""):
        self.username, self.password, self.token = username, password, token

    def _login(self, api: ApiClient) -> None:
        body = json.dumps({"username": self.username, "password": self.password}).encode()
        try:
            resp = api.post_auth(LOGIN, body, "application/json") or {}
        except http.ApiError as e:
            if e.status in (401, 403):
                raise http.ApiError(f"Opsview: login rejected (HTTP {e.status}); check OPSVIEW_USERNAME / "
                                    "OPSVIEW_PASSWORD", e.status) from None
            raise
        if not resp.get("token"):
            raise http.ApiError("Opsview: /rest/login response had no token")
        self.token = resp["token"]

    def headers(self, api):
        if not self.token:
            self._login(api)
        return {"X-Opsview-Username": self.username, "X-Opsview-Token": self.token}

    def refresh(self, api):
        if not self.password:
            return False
        self._login(api)
        return True

    def secrets(self):
        return [s for s in (self.password, self.token) if s]


def _paged(api: ApiClient, path: str) -> list[dict]:
    """Opsview lists: rows (default 50, or 'all') + page (1-based); summary.totalpages says when to stop."""
    rows, out = settings().page_size, []
    for page in range(1, MAX_PAGES + 1):
        body = api.get(path, rows=rows, page=page) or {}
        batch = body.get("list", [])
        out += batch
        total = int((body.get("summary") or {}).get("totalpages") or 1)
        if page >= total or not batch:
            return out
    raise http.ApiError(f"Opsview: {path} paging did not terminate after {MAX_PAGES} pages")


def load_api() -> tuple[list[dict], list[dict]]:
    password, token = env_opt("OPSVIEW_PASSWORD"), env_opt("OPSVIEW_TOKEN")
    if not (password or token):
        raise http.ApiError(f"Opsview API mode needs credentials: {HINT_401}")
    api = ApiClient("Opsview", env("OPSVIEW_URL"), OpsviewAuth(env("OPSVIEW_USERNAME"), password, token))
    checks, templates = _paged(api, "/rest/config/servicecheck"), _paged(api, "/rest/config/hosttemplate")
    log.info("Opsview: %d service checks, %d host templates", len(checks), len(templates))
    http.save_raw("opsview", {"servicechecks.json": {"list": checks}, "hosttemplates.json": {"list": templates}})
    return checks, templates


def _plugin_name(check: dict) -> str:
    name = (check.get("plugin") or {}).get("name")
    if name:
        return name
    ctype = ((check.get("checktype") or {}).get("name") or "").lower()
    return next((v for k, v in PASSIVE_KINDS if k in ctype), "unknown")


def builtin_reason(plugin: str, args: dict[str, str]) -> str:
    """Why OneAgent/Davis already covers this check (empty if it does not), judged from plugin shape."""
    w, c = args.get("-w", ""), args.get("-c", "")
    if plugin == "check_uptime":
        return "host restart and availability events"
    if plugin in AVAILABILITY_PLUGINS and not (w or c):
        return "host availability (default reachability check)"
    if plugin == "check_procs" and ("-C" in args or "-a" in args) and "-s" not in args and not w \
            and re.fullmatch(r"1:?", c.strip() or "x"):
        return "process availability"
    if plugin == "check_nrpe" and (not args.get("-c") or args["-c"].lower() in AGENT_HEARTBEATS):
        return "agent reachability"
    if plugin == "check_nt" and args.get("-v", "").upper() in ("UPTIME", "SERVICESTATE", "PROCSTATE", "CLIENTVERSION"):
        return "host restart, service and process availability"
    return ""


def _specs(plugin: str, check: dict, args: dict[str, str], notes: list[str]) -> list[tuple[str, str]]:
    """[(level, raw threshold)] using the plugin's own threshold grammar."""
    if plugin == "snmp_polling":
        return [(lvl, str(check[lvl + "_value"])) for lvl in ("warning", "critical")
                if str(check.get(lvl + "_value") or "").strip()]
    if plugin == "check_nrpe":                  # -c is the remote command name, not a threshold
        return []
    if plugin == "check_nt":
        var = args.get("-v", "").upper()
        if var == "CPULOAD":
            parts = args.get("-l", "").split(",")
            if len(parts) == 3:
                notes.append(f"check_nt CPULOAD thresholds are a {parts[0]}-minute average, not an instantaneous value")
                return [("warning", parts[1]), ("critical", parts[2])]
            return []
        if var not in ("MEMUSE", "USEDDISKSPACE"):
            return []
    return [(lvl, args[f]) for lvl, f in (("warning", "-w"), ("critical", "-c")) if f in args]


def normalise_check(check: dict, templates: dict[str, str]) -> list[Alert]:
    """At least one alert per check, never silently dropped. check_load triplets become one alert per
    load period and repeated check_disk -p flags one alert per mount point. A check without a usable
    threshold (none given, a per-host macro, unparseable) becomes an alert with no thresholds, which
    the transform emits as skipped for manual migration with the reason in its notes."""
    plugin = _plugin_name(check)
    margs = nagios.parse_args_multi(check.get("args", ""))
    args = {k: v[-1] for k, v in margs.items()}
    notes: list[str] = []
    labels = {"host": ("=", args["-H"])} if args.get("-H") else {}
    mounts: list[str | None] = [None]
    if plugin == "check_disk":
        mounts = [m for m in margs.get("-p", []) if m] or [None]
        if mounts == [None]:
            notes.append("no -p mount point: threshold applies to all filesystems")
        if "-w" not in args and "-c" not in args and ("-W" in args or "-K" in args):
            notes.append(f"{MANUAL_PREFIX}: inode thresholds (-W/-K) have no mapped metric")
    elif plugin == "check_nt" and args.get("-v", "").upper() == "USEDDISKSPACE" and args.get("-l"):
        mounts = [args["-l"]]
    if plugin == "check_mem":
        labels.update({"mode": ("=", mode) for flag, mode in MODE_FLAGS.items() if flag in args})
    if plugin == "check_load" and "-r" in args:
        notes.append("check_load -r: thresholds are per CPU core, not host load")
    metric = f"check_nt:{args['-v'].upper()}" if plugin == "check_nt" and args.get("-v") else plugin

    handler = check.get("event_handler")
    handler = handler.get("name", "") if isinstance(handler, dict) else (handler or "")
    if handler:
        notes.append(f"{MANUAL_PREFIX}: event handler '{handler}' (remediation) is not migrated; build a Dynatrace Workflow")
    elif plugin in ("passive", "snmp_trap"):
        notes.append(f"{MANUAL_PREFIX}: {plugin.replace('_', ' ')} results are pushed to Opsview; ingest them as Dynatrace events")
    elif plugin == "snmp_polling":
        notes.append(f"{MANUAL_PREFIX}: SNMP polling of {check.get('oid', 'an OID')} needs a Dynatrace SNMP extension")
    reason = "" if handler else builtin_reason(plugin, args)
    if reason:
        notes.append(f"{BUILTIN_PREFIX}: {reason}")

    specs = _specs(plugin, check, args, notes)
    ranges: dict[tuple[str, int], nagios.Range] = {}
    n_values = 1
    for level, spec in specs:
        pieces = spec.split(",") if plugin == "check_load" else [spec]
        n_values = max(n_values, len(pieces))
        for i, piece in enumerate(pieces):
            try:
                ranges[(level, i)] = nagios.parse_range_ex(piece if plugin == "check_load" else spec)
            except nagios.Unparseable as e:
                notes.append(f"{MANUAL_PREFIX}: {level} threshold: {e}")
                ranges.clear()
                specs = []
                break
        if not specs:
            break
    periods = [None]
    if plugin == "check_load":
        periods = LOAD_PERIODS[:n_values] if specs else [None]
        if specs and n_values == 1:
            notes.append("single load value given: applied to the 1-minute load only (check_load expects a triplet)")
    tmpl = ", ".join(t["name"] for t in check.get("hosttemplates", [])) or templates.get(check.get("name", ""), "")
    pct = any(args.get(f, "").endswith("%") for f in ("-w", "-c"))
    alerts = []
    for mi, mount in enumerate(mounts):
        for pi, period in enumerate(periods):
            ref_labels = dict(labels)
            if mount:
                ref_labels["mountpoint"] = ("=", mount)
            if pct:
                ref_labels["threshold_unit"] = ("=", "%")
            if period:
                ref_labels["period"] = ("=", period)
            suffix = ("-" + period if period else "") + (f"-{mi}" if len(mounts) > 1 else "")
            name = check.get("name", plugin) + (f" ({period})" if period else "") + (f" [{mount}]" if len(mounts) > 1 else "")
            alert = Alert("opsview", f"{check.get('id', check.get('name'))}{suffix}", name,
                          Query("opsview", f"{plugin} {check.get('args', '')}".strip(), metrics=[MetricRef(metric, ref_labels)]),
                          window_minutes=int(check.get("check_attempts", 3) or 3), alert_on_no_data=True,
                          description=check.get("description", ""), folder=tmpl,
                          labels={"servicegroup": (check.get("servicegroup") or {}).get("name", "")})
            alert.notes += notes
            for level, _ in specs:
                r = ranges.get((level, pi if plugin == "check_load" else 0))
                if r is None:
                    continue
                value = r.value
                if plugin == "check_disk" and r.kind == "":       # bare numbers are in -u units (default MB)
                    value *= SIZE_UNITS_MB.get(args.get("-u", "MB").lower(), 1.0)
                alert.thresholds.append(Threshold(level, value, r.condition, "%" if r.kind == "%" else ""))
                alert.notes += [n for n in r.notes if n not in alert.notes]
            alerts.append(alert)
    return alerts


def extract(source_dir: Path, mode: str = "file"):
    checks, templates = load_api() if mode == "api" else load_files(source_dir)
    by_check = {sc["name"]: t["name"] for t in templates for sc in t.get("servicechecks", [])}
    return [], [a for c in checks for a in normalise_check(c, by_check)]
