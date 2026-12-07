"""Scored AppD -> Dynatrace entity matcher (docs/appd-workstream.md §4.3). Clean-room implementation.

Input: AppD inventory {app: {tiers, nodes, bts, backends}} and a Dynatrace entity export (hosts,
process_groups, process_group_instances, services, endpoints). Output: EntityMap rows with a score,
a confidence band and the signals that matched. Nothing is approved unless --auto-approve-high.

Order: node -> host (strongest signal), tier -> process group, node -> PGI, tier -> service,
BT -> endpoint, backend -> database/opaque service.

Calibration choices beyond the design text (so the fixture's _expected_matches hold):
- Tier -> service: the PG term is shared between the services that run on that PG
  (0.4 * pgScore / n). Host/PG evidence cannot tell two services on one PG apart, so a PG hosting
  two services (Payment: PaymentService + its internal method service) caps the winner below `high`.
- BT -> endpoint: an exact path match on the BT *display name* scores 0.95; a match only on the
  `internalName` (display name differs) scores 0.8, i.e. a suggestion a human should confirm.
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher

from .entities import EntityMap


def q(s) -> str:
    """DQL string literal (escapes backslash and quote)."""
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'

STOP = {"service", "svc", "app", "api", "prod", "prd", "uat", "tier", "node", "server", "tomcat", "jboss",
        "iis", "apache", "pool"}
METHOD = re.compile(r"^(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\s+", re.I)
TECH = {"APP_AGENT": "JAVA", "DOT_NET_APP_AGENT": "DOTNET", "PHP_APP_AGENT": "PHP", "NODEJS_APP_AGENT": "NODE_JS"}
TYPE_PREF = {"WEB_REQUEST_SERVICE": 1.0, "WEB_SERVICE": 1.0, "JAVA_METHOD": 0.0, "METHOD": 0.0}
DEFAULT_TX = "_APPDYNAMICS_DEFAULT_TX_"
AMBIGUITY, PENALTY = 0.05, 0.15


def tokens(name: str, tier: bool = False) -> list[str]:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name or "")
    out = [t for t in re.split(r"[^A-Za-z0-9]+", s.lower()) if t and t not in STOP]
    if tier:
        out = [re.sub(r"\d+$", "", t) for t in out]
        out = [t for t in out if t]
    return out


def short(host: str) -> str:
    return (host or "").split(".")[0].lower()


def name_sim(a: str, b: str, tier: bool = False) -> float:
    ta, tb = tokens(a, tier), tokens(b)
    if not ta or not tb:
        return 0.0
    jac = len(set(ta) & set(tb)) / len(set(ta) | set(tb))
    return max(jac, SequenceMatcher(None, " ".join(ta), " ".join(tb)).ratio())


def band(score: float) -> str:
    return "high" if score >= 0.85 else "medium" if score >= 0.6 else "low" if score >= 0.4 else "none"


def _pick(cands: list[tuple[float, str, object]]):
    """Best candidate with the ambiguity penalty: (score, note, item) or None."""
    cands = sorted(cands, key=lambda c: -c[0])
    if not cands or cands[0][0] <= 0:
        return None
    s, note, item = cands[0]
    if len(cands) > 1 and cands[0][0] - cands[1][0] <= AMBIGUITY:
        s -= PENALTY
        note += f"; ambiguous with {cands[1][2]['id'] if isinstance(cands[1][2], dict) else cands[1][2]}"
    return round(max(0.0, s), 2), note, item


class Matcher:
    def __init__(self, dt: dict, auto_approve_high: bool = False):
        self.hosts = dt.get("hosts", [])
        self.pgs = {p["id"]: p for p in dt.get("process_groups", [])}
        self.pgis = dt.get("process_group_instances", [])
        self.services = dt.get("services", [])
        self.endpoints = dt.get("endpoints", [])
        self.auto = auto_approve_high

    # ---- helpers
    def _row(self, app, kind, tier, name, score, method, dt_type="", ent=None, endpoint="", notes="", owner=""):
        conf = band(score)
        ent = ent or {}
        if conf == "none":
            status, dt_type, ent, endpoint = "unmapped", "", {}, ""
        else:
            status = "approved" if conf == "high" and self.auto else "suggested"
        dql = ""
        if ent:
            dim = "dt.entity.service" if dt_type == "endpoint" else dt_type
            dql = f'{dim} == {q(ent["id"])}' + (f" and endpoint.name == {q(endpoint)}" if endpoint else "")
        return {"appd_application": app, "appd_kind": kind, "appd_tier": tier, "appd_name": name,
                "dt_entity_type": dt_type, "dt_entity_id": ent.get("id", ""), "dt_entity_name": ent.get("entity.name", ""),
                "dt_endpoint": endpoint, "dql_filter": dql, "confidence": conf, "score": f"{score:.2f}",
                "method": method, "status": status, "owner": owner, "notes": notes}

    def host_for(self, node: dict):
        ips = set((node.get("ipAddresses") or {}).get("ipAddress") or [])
        cands = []
        for h in self.hosts:
            s, why = 0.0, []
            if short(node.get("machineName")) == short(h.get("entity.name")):
                s, why = 0.6, ["host"]
            if ips & set(h.get("ipAddress") or []):
                s, why = s + 0.35, why + ["ip"]
            if s and node.get("machineOSType") and h.get("osType") and \
                    node["machineOSType"].lower() in h["osType"].lower():
                s, why = s + 0.05, why + ["os"]
            if s:
                cands.append((s, "+".join(why), h))
        return _pick(cands)

    def pgs_on(self, host_id: str) -> set[str]:
        return {i["instance_of"] for i in self.pgis if i.get("belongs_to_host") == host_id}

    # ---- main
    def match_app(self, app: str, inv: dict) -> list[dict]:
        rows = []
        nodes = inv.get("nodes", [])
        node_host = {n["name"]: self.host_for(n) for n in nodes}
        tier_pg, tier_svc = {}, {}
        for t in inv.get("tiers", []):
            tname, tech = t["name"], TECH.get(t.get("agentType", ""), "")
            tnodes = [n for n in nodes if n.get("tierName") == tname]
            hosts = [node_host[n["name"]][2]["id"] for n in tnodes if node_host.get(n["name"]) and node_host[n["name"]][0] >= 0.6]
            cands = []
            for pg in self.pgs.values():
                vote = sum(pg["id"] in self.pgs_on(h) for h in hosts) / len(tnodes) if tnodes else 0.0
                ns = name_sim(tname, pg.get("entity.name", ""), tier=True)
                tm = 1.0 if tech and tech in (pg.get("softwareTechnologies") or []) else 0.0
                s = 0.5 * vote + 0.3 * ns + 0.2 * tm
                if vote or ns >= 0.5:
                    cands.append((s, f"hostVote={vote:.2f} name={ns:.2f} tech={tm:.0f}", pg))
            pick = _pick(cands)
            if pick:
                tier_pg[tname] = pick
                rows.append(self._row(app, "tier", tname, tname, pick[0], "host+pg+tech", "dt.entity.process_group",
                                      pick[2], notes=pick[1]))
            else:
                rows.append(self._row(app, "tier", tname, tname, 0.0, "", notes="no process group on the tier's hosts"))
            svc = self._tier_service(tname, pick)
            tier_svc[tname] = svc
            if svc:
                rows.append(self._row(app, "tier", tname, tname, svc[0], "pg+name+type", "dt.entity.service", svc[2],
                                      notes=svc[1]))
            elif pick:
                rows.append(self._row(app, "tier", tname, tname, 0.0, "", notes="no service runs on the matched PG"))
        for n in nodes:
            rows += self._node_rows(app, n, node_host.get(n["name"]), tier_pg.get(n.get("tierName")))
        for bt in inv.get("bts", []):
            rows.append(self._bt_row(app, bt, tier_pg.get(bt.get("tierName"))))
        for be in inv.get("backends", []):
            rows.append(self._backend_row(app, be))
        return rows

    def _tier_service(self, tname: str, pg_pick):
        if not pg_pick or pg_pick[0] < 0.4:
            return None
        pg_score, pg = pg_pick[0], pg_pick[2]
        on_pg = [s for s in self.services if pg["id"] in (s.get("runs_on_pg") or [])]
        cands = []
        for s in on_pg:
            ns = name_sim(tname, s.get("entity.name", ""), tier=True)
            tp = TYPE_PREF.get(s.get("serviceType", ""), 0.5)
            score = 0.4 * pg_score / len(on_pg) + 0.4 * ns + 0.2 * tp
            note = f"pg={pg_score:.2f}/{len(on_pg)} services name={ns:.2f} type={tp:.1f}"
            if len(on_pg) > 1:
                note += "; other services on the PG: " + ", ".join(o["id"] for o in on_pg if o is not s)
            cands.append((score, note, s))
        return _pick(cands)

    def _node_rows(self, app, n, host_pick, tier_pick) -> list[dict]:
        tier = n.get("tierName", "")
        if not host_pick or host_pick[0] < 0.4:
            return [self._row(app, "node", tier, n["name"], 0.0, "", notes="host not found in Dynatrace (OneAgent missing?)")]
        hs, hwhy, host = host_pick
        rows = [self._row(app, "node", tier, n["name"], hs, hwhy, "dt.entity.host", host)]
        tech = TECH.get(n.get("agentType", ""), "")
        on_host = [i for i in self.pgis if i.get("belongs_to_host") == host["id"]]
        same_tech = [i for i in on_host if tech in (self.pgs.get(i["instance_of"], {}).get("softwareTechnologies") or [])]
        pgi, s, why = None, 0.0, ""
        if len(same_tech) == 1:
            pgi, s, why = same_tech[0], hs, hwhy + "+only-pgi-of-tech"
        elif tier_pick:
            pgi = next((i for i in on_host if i["instance_of"] == tier_pick[2]["id"]), None)
            if pgi:
                s = hs if tier_pick[0] >= 0.6 else min(hs, tier_pick[0])
                why = hwhy + "+tier-pg"
        if pgi:
            rows.append(self._row(app, "node", tier, n["name"], s, why, "dt.entity.process_group_instance", pgi))
        else:
            rows.append(self._row(app, "node", tier, n["name"], 0.0, "", notes="no PGI of the tier's PG on the host"))
        return rows

    def _bt_row(self, app, bt, tier_pick) -> dict:
        tier, name = bt.get("tierName", ""), bt.get("name", "")
        if name == DEFAULT_TX or bt.get("internalName") == DEFAULT_TX:
            r = self._row(app, "bt", tier, name, 0.0, "rule", notes="AppD catch-all BT; never mapped")
            r.update(confidence="skip", status="skip")
            return r
        if not tier_pick or tier_pick[0] < 0.4:
            return self._row(app, "bt", tier, name, 0.0, "", notes="tier not mapped, so no candidate services")
        services = {s["id"]: s for s in self.services if tier_pick[2]["id"] in (s.get("runs_on_pg") or [])}
        internal = bt.get("internalName", "") or ""
        last = re.split(r"[./#:]", internal)[-1].lower() if internal else ""
        cands = []
        for e in self.endpoints:
            svc = services.get(e.get("dt.entity.service"))
            if not svc:
                continue
            ep = e["endpoint.name"]
            path = METHOD.sub("", ep)
            if path == name:
                s, why = 0.95, "path-exact"
            elif internal and path == internal:
                s, why = 0.8, "internalName-path"
            elif last and path.lower() == last:   # endpoint named after the method (web services)
                s, why = 0.8, "internalName-method"
            else:
                tp = set(tokens(path))
                jac = max((len(set(tokens(x)) & tp) / len(set(tokens(x)) | tp) if tokens(x) and tp else 0.0)
                          for x in (name, internal))
                s, why = jac * 0.7, "token-overlap"
            if bt.get("background") or bt.get("entryPointType") == "POJO":
                s, why = min(s, 0.5), why + "+background-cap"
            if s > 0:
                cands.append((s, why, (svc, ep)))
        pick = _pick([(s, w, {"id": f"{svc['id']}|{ep}", "svc": svc, "ep": ep}) for s, w, (svc, ep) in cands])
        if not pick:
            return self._row(app, "bt", tier, name, 0.0, "", notes="no endpoint on the tier's services")
        s, why, item = pick
        return self._row(app, "bt", tier, name, s, why.split(";")[0], "endpoint", item["svc"], item["ep"],
                         notes=why if ";" in why else "")

    def _backend_row(self, app, be) -> dict:
        props = {p["name"]: p["value"] for p in be.get("properties", [])}
        cands = []
        for s in self.services:
            sc, why = 0.0, []
            if s.get("serviceType") == "DATABASE_SERVICE" and props.get("DATABASE", "").lower() == s["entity.name"].lower():
                sc, why = 0.6, ["db-name"]
                if props.get("HOST", "").lower() in [h.lower() for h in s.get("databaseHostNames") or []]:
                    sc, why = sc + 0.35, why + ["db-host"]
            elif s.get("serviceType") == "OPAQUE_SERVICE" and s["entity.name"].lower() in (
                    be["name"].lower(), f"{props.get('HOST', '')}:{props.get('PORT', '')}".lower()):
                sc, why = 0.9, ["host:port"]
            if sc:
                cands.append((sc, "+".join(why), s))
        pick = _pick(cands)
        if not pick:
            return self._row(app, "backend", "", be["name"], 0.0, "",
                             notes=f"{be.get('exitPointType', '')} backend has no Dynatrace service candidate")
        return self._row(app, "backend", "", be["name"], pick[0], pick[1], "dt.entity.service", pick[2])


def match(inventory: dict[str, dict], dt_entities: dict, auto_approve_high: bool = False) -> EntityMap:
    m = Matcher(dt_entities, auto_approve_high)
    rows = []
    for app, inv in sorted(inventory.items()):
        if any(inv.get(k) for k in ("tiers", "nodes", "bts", "backends")):
            rows += m.match_app(app, inv)
    return EntityMap(rows, "auto-matched")
