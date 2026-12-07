"""Build fixtures/stress/: deliberately hard donor content for the Rosetta stress test.

Grafana: dashboards with advanced PromQL (histograms, subqueries, vector matching, offsets,
  label_replace, predict_linear, bool/set operators, variables, >10 metric keys), unusual panel
  types (legacy graph/singlestat, heatmap, table, nested collapsed rows, repeats), and unified
  alerts with math/classic conditions, ranges and multi-query logic.
AppDynamics: hard variants of the holdout rules (CUSTOM boolean logic, mixed baseline/specific/
  expression conditions, regex scopes, warning-only, disabled, no-data triggers, edge thresholds,
  unicode and quote characters in names).
Opsview: awkward Nagios plugin arguments (ranges with @ and ~, macros, SNMP OIDs, NRPE/SSH
  wrappers, Windows checks, custom scripts).

Seeded and deterministic. Synthetic data only.
    python scripts/make_stress_corpus.py
"""
from __future__ import annotations

import copy
import json
import random
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "fixtures" / "stress"
rnd = random.Random(20261103)

H = "http_server_request_duration_seconds"
PROMQL = [
    # (title, expr)
    ("CPU busy by mode", 'sum by (mode) (rate(node_cpu_seconds_total{mode!="idle"}[5m]))'),
    ("CPU busy %", '100 * (1 - avg by (instance) (rate(node_cpu_seconds_total{mode="idle"}[5m])))'),
    ("CPU irate", 'sum(irate(node_cpu_seconds_total{mode=~"user|system"}[1m]))'),
    ("CPU without cpu label", 'sum without (cpu) (rate(node_cpu_seconds_total[$__rate_interval]))'),
    ("CPU share of total", 'sum by (mode) (rate(node_cpu_seconds_total[5m])) / on() group_left sum(rate(node_cpu_seconds_total[5m]))'),
    ("CPU count", 'count(count by (cpu) (node_cpu_seconds_total))'),
    ("Load per core", 'node_load1 / scalar(count(count by (cpu) (node_cpu_seconds_total)))'),
    ("Load bool", 'node_load1 > bool 4'),
    ("Load unless", 'node_load1 unless node_load5 > 10'),
    ("Load 10m avg", 'avg_over_time(node_load1[10m])'),
    ("Load p90 30m", 'quantile_over_time(0.9, node_load1[30m])'),
    ("Load 1h ago", 'node_load1 offset 1h'),
    ("Load change vs 1h", 'node_load1 - node_load1 offset 1h'),
    ("Max CPU rate 30m (subquery)", 'max_over_time(rate(node_cpu_seconds_total[1m])[30m:1m])'),
    ("Memory used %", '(node_memory_MemTotal_bytes - node_memory_MemAvailable_bytes) / node_memory_MemTotal_bytes * 100'),
    ("Memory trend", 'deriv(node_memory_MemAvailable_bytes[15m])'),
    ("Memory clamp", 'clamp_min(node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes, 0.1)'),
    ("Disk free ratio", 'node_filesystem_avail_bytes{fstype!~"tmpfs|overlay"} / node_filesystem_size_bytes{fstype!~"tmpfs|overlay"}'),
    ("Disk full in 4h", 'predict_linear(node_filesystem_avail_bytes{mountpoint="/"}[6h], 4 * 3600) < 0'),
    ("Disk sizes sorted", 'sort_desc(sum by (mountpoint) (node_filesystem_size_bytes))'),
    ("Top network rx", 'topk(5, sum by (device) (rate(node_network_receive_bytes_total[5m])))'),
    ("Net bits", 'rate(node_network_receive_bytes_total{device!~"lo|veth.*"}[5m]) * 8'),
    ("Net tx 1h", 'increase(node_network_transmit_bytes_total[1h])'),
    ("Net rx+tx", 'sum(rate(node_network_receive_bytes_total[5m])) + sum(rate(node_network_transmit_bytes_total[5m]))'),
    ("Disk IO util", 'rate(node_disk_io_time_seconds_total[5m]) * 100'),
    ("Disk read MB/s", 'sum by (device) (rate(node_disk_read_bytes_total[5m])) / 1024 / 1024'),
    ("Uptime", 'time() - node_boot_time_seconds'),
    ("Reboots", 'changes(node_boot_time_seconds[1d])'),
    ("Host label", 'label_replace(node_load1, "host", "$1", "instance", "(.*):.*")'),
    ("Absent exporter", 'absent(up{job="node-exporter"})'),
    ("Scrape up", 'up{job=~"$job"}'),
    ("Variables", 'rate(node_cpu_seconds_total{instance=~"$instance", job="$job", mode="user"}[$__interval])'),
    ("p95 latency by route", f'histogram_quantile(0.95, sum by (le, route) (rate({H}_bucket[5m])))'),
    ("p99 latency GET/POST", f'histogram_quantile(0.99, sum by (le) (rate({H}_bucket{{method=~"GET|POST"}}[1m])))'),
    ("p50 latency", f'histogram_quantile(0.5, rate({H}_bucket[5m]))'),
    ("Error ratio 5xx", f'sum(rate({H}_count{{status=~"5.."}}[5m])) / sum(rate({H}_count[5m]))'),
    ("Mean latency", f'sum(rate({H}_sum[5m])) / sum(rate({H}_count[5m]))'),
    ("Requests by status", f'sum by (status) (rate({H}_count[5m]))'),
    ("Apdex-ish", f'(sum(rate({H}_bucket{{le="0.25"}}[5m])) + sum(rate({H}_bucket{{le="1"}}[5m]))) / 2 / sum(rate({H}_count[5m]))'),
    ("Summary p99 (unsupported)", 'rpc_duration_seconds{quantile="0.99"}'),
    ("Container CPU by pod", 'sum by (pod) (rate(container_cpu_usage_seconds_total{container!="", namespace="$namespace"}[5m]))'),
    ("Many metrics (>10 keys)", ' + '.join(f"sum({m})" for m in [
        "node_load1", "node_load5", "node_load15", "node_boot_time_seconds", "node_memory_MemTotal_bytes",
        "node_memory_MemAvailable_bytes", "node_filesystem_size_bytes", "node_filesystem_avail_bytes",
        "rate(node_cpu_seconds_total[5m])", "rate(node_network_receive_bytes_total[5m])",
        "rate(node_network_transmit_bytes_total[5m])", "rate(node_disk_read_bytes_total[5m])"])),
    ("Nested aggregation", 'max(avg by (instance) (rate(node_cpu_seconds_total{mode="user"}[5m])))'),
    ("Comparison filter", 'node_filesystem_avail_bytes / node_filesystem_size_bytes < 0.2'),
    ("Or fallback", 'node_load15 or node_load5'),
]


def target(ref: str, expr: str, hide: bool = False) -> dict:
    return {"refId": ref, "expr": expr, "datasource": {"type": "prometheus", "uid": "prom"}, "hide": hide,
            "legendFormat": "{{instance}}"}


def panel(pid: int, title: str, ptype: str, targets: list[dict], y: int) -> dict:
    p = {"id": pid, "type": ptype, "title": title, "gridPos": {"h": 8, "w": 12, "x": (pid % 2) * 12, "y": y},
         "targets": targets, "datasource": {"type": "prometheus", "uid": "prom"}}
    if ptype in ("timeseries", "stat", "gauge"):
        p["fieldConfig"] = {"defaults": {"unit": rnd.choice(["percent", "bytes", "s", "short", "Bps"]),
                                         "thresholds": {"steps": [{"value": None, "color": "green"}, {"value": 80, "color": "red"}]}}}
    return p


def grafana() -> None:
    d = OUT / "grafana"
    d.mkdir(parents=True)
    types = ["timeseries", "stat", "gauge", "table", "bargauge", "graph", "singlestat", "heatmap"]
    templating = {"list": [
        {"name": "job", "type": "query", "query": "label_values(up, job)", "current": {"value": "node-exporter"}},
        {"name": "instance", "type": "query", "query": 'label_values(node_load1{job="$job"}, instance)', "multi": True, "includeAll": True},
        {"name": "namespace", "type": "custom", "query": "default,prod"},
        {"name": "interval", "type": "interval", "query": "1m,5m,10m"}]}
    # dashboard 1: one panel per query, cycling panel types
    panels, pid = [], 1
    for i, (title, expr) in enumerate(PROMQL):
        panels.append(panel(pid, title, types[i % len(types)], [target("A", expr)], (i // 2) * 8))
        pid += 1
    _write(d / "stress-promql-zoo.json", {"uid": "stress-zoo", "title": "Stress: PromQL zoo", "schemaVersion": 39,
                                          "templating": templating, "panels": panels})
    # dashboard 2: multi-target panels, hidden targets, collapsed rows with nested panels, repeats, text
    rows, pid, y = [], 100, 0
    for r in range(4):
        nested = []
        for k in range(4):
            picks = rnd.sample(PROMQL, 3)
            nested.append(panel(pid, f"Multi {r}.{k}", "timeseries",
                                [target(c, e, hide=(c == "C" and k % 2 == 0)) for c, (_, e) in zip("ABC", picks)], y))
            pid += 1
        row = {"id": pid, "type": "row", "title": f"Collapsed row {r}", "collapsed": True, "gridPos": {"h": 1, "w": 24, "x": 0, "y": y}, "panels": nested}
        pid += 1
        rows.append(row)
        y += 1
    rep = panel(pid, "Per-instance load ($instance)", "timeseries", [target("A", 'node_load1{instance=~"$instance"}')], y)
    rep["repeat"] = "instance"
    rows += [rep, {"id": pid + 1, "type": "text", "title": "Notes", "options": {"content": "**markdown** only"}, "gridPos": {"h": 3, "w": 24, "x": 0, "y": y + 8}}]
    _write(d / "stress-layout.json", {"uid": "stress-layout", "title": "Stress: layouts & multi-query", "schemaVersion": 27,
                                      "templating": templating, "panels": rows})
    # dashboard 3: legacy schema (rows[] at top level, old graph/singlestat)
    legacy_rows = [{"title": f"Legacy row {r}", "panels": [
        {"id": 300 + r * 10 + k, "type": rnd.choice(["graph", "singlestat"]), "title": f"Legacy {r}.{k}",
         "targets": [{"refId": "A", "expr": PROMQL[(r * 3 + k) % len(PROMQL)][1]}], "span": 6} for k in range(3)]}
        for r in range(3)]
    _write(d / "stress-legacy.json", {"uid": "stress-legacy", "title": "Stress: legacy schema", "schemaVersion": 14,
                                      "rows": legacy_rows, "templating": templating})
    # alerts
    def rule(uid, title, exprs, cond_model, for_="5m", nodata="NoData", labels=None):
        data = [{"refId": r, "relativeTimeRange": {"from": 600, "to": 0}, "datasourceUid": "prom",
                 "model": {"expr": e, "refId": r, "instant": False}} for r, e in exprs]
        data += cond_model
        return {"uid": uid, "title": title, "condition": cond_model[-1]["refId"], "for": for_, "noDataState": nodata,
                "execErrState": "Error", "labels": labels or {"severity": "critical", "team": "platform"},
                "annotations": {"summary": f"{title} — with ‘quotes’, \"double\" and D'Arcy's apostrophe"}, "data": data}

    def reduce_(ref, src, how="last"):
        return {"refId": ref, "datasourceUid": "__expr__", "model": {"type": "reduce", "expression": src, "reducer": how, "refId": ref}}

    def thr(ref, src, kind, params):
        return {"refId": ref, "datasourceUid": "__expr__", "model": {"type": "threshold", "expression": src, "refId": ref,
                                                                    "conditions": [{"evaluator": {"type": kind, "params": params}}]}}

    def math(ref, expression):
        return {"refId": ref, "datasourceUid": "__expr__", "model": {"type": "math", "expression": expression, "refId": ref}}

    def classic(ref, conds):
        return {"refId": ref, "datasourceUid": "__expr__", "model": {"type": "classic_conditions", "refId": ref, "conditions": conds}}

    rules = [
        rule("s1", "p95 latency high", [("A", PROMQL[32][1])], [reduce_("B", "A", "mean"), thr("C", "B", "gt", [0.8])]),
        rule("s2", "5xx ratio above 5%", [("A", PROMQL[35][1])], [reduce_("B", "A"), thr("C", "B", "gt", [0.05])], "2m"),
        rule("s3", "Error ratio via math", [("A", f'sum(rate({H}_count{{status=~"5.."}}[5m]))'), ("B", f'sum(rate({H}_count[5m]))')],
             [reduce_("C", "A"), reduce_("D", "B"), math("E", "$C / $D * 100"), thr("F", "E", "gt", [5])]),
        rule("s4", "Load outside normal band", [("A", "node_load1")], [reduce_("B", "A", "max"), thr("C", "B", "outside_range", [0.1, 8])]),
        rule("s5", "Memory inside danger band", [("A", PROMQL[14][1])], [reduce_("B", "A"), thr("C", "B", "within_range", [90, 100])], "0s"),
        rule("s6", "Disk will fill", [("A", PROMQL[18][1])], [reduce_("B", "A", "count"), thr("C", "B", "gt", [0])], "15m", "OK"),
        rule("s7", "Classic multi-condition OR", [("A", "node_load1"), ("B", "node_load5")],
             [classic("C", [{"evaluator": {"type": "gt", "params": [8]}, "operator": {"type": "and"}, "query": {"params": ["A"]}, "reducer": {"type": "avg"}},
                            {"evaluator": {"type": "gt", "params": [6]}, "operator": {"type": "or"}, "query": {"params": ["B"]}, "reducer": {"type": "max"}}])]),
        rule("s8", "Exporter absent", [("A", 'absent(up{job="node-exporter"})')], [reduce_("B", "A"), thr("C", "B", "gt", [0])], "1m", "Alerting"),
        rule("s9", "Summary quantile (unsupported)", [("A", 'rpc_duration_seconds{quantile="0.99"}')], [reduce_("B", "A"), thr("C", "B", "gt", [2])]),
        rule("s10", "Low memory lt", [("A", "node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes * 100")], [reduce_("B", "A", "min"), thr("C", "B", "lt", [10])]),
        rule("s11", "Network spike vs 1h ago", [("A", "sum(rate(node_network_receive_bytes_total[5m])) / sum(rate(node_network_receive_bytes_total[5m] offset 1h))")],
             [reduce_("B", "A"), thr("C", "B", "gt", [3])]),
        rule("s12", "Ünïcödé 名前 rule 🚨", [("A", "node_load15")], [reduce_("B", "A"), thr("C", "B", "gt", [12])]),
    ]
    _write(d / "stress-alert-rules.json", {"apiVersion": 1, "groups": [{"orgId": 1, "name": "stress", "folder": "Stress", "interval": "1m", "rules": rules}]})


def appd() -> None:
    src = ROOT / "fixtures" / "appd-holdout"
    d = OUT / "appd"
    d.mkdir(parents=True)
    for f in ("appd_entity_map.complete.csv",):
        shutil.copy(src / f, d / "appd_entity_map.csv")
    base = json.loads((src / "health-rules.json").read_text(encoding="utf-8"))
    rules = base["healthRules"]
    out, nid = [], 9000
    def conds(rule):
        return (rule["evalCriterias"].get("criticalCriteria") or rule["evalCriterias"].get("warningCriteria") or {}).get("conditions", [])
    pool = [c for r in rules for c in conds(r)]
    for i, r in enumerate(rules):
        for variant in range(int(rnd.random() < 0.35) + 1):
            x = copy.deepcopy(r)
            nid += 1
            x["id"] = nid
            kind = (i + variant) % 7
            crit = x["evalCriterias"].get("criticalCriteria")
            if kind == 0 and crit:   # CUSTOM boolean logic over 3 mixed conditions
                extra = [copy.deepcopy(c) for c in rnd.sample(pool, 2)]
                cs = crit["conditions"][:1] + extra
                for c, s in zip(cs, "ABC"):
                    c["shortName"] = s
                crit.update({"conditionAggregationType": "CUSTOM", "conditions": cs, "conditionExpression": "(A AND B) OR C"})
                x["name"] += " — custom (A AND B) OR C"
            elif kind == 1 and crit:  # ANY across 4 conditions
                cs = [copy.deepcopy(c) for c in rnd.sample(pool, 4)]
                for c, s in zip(cs, "ABCD"):
                    c["shortName"] = s
                crit.update({"conditionAggregationType": "ANY", "conditions": cs})
                x["name"] += " — any of 4"
            elif kind == 2:          # warning only, triggers, no-data
                x["evalCriterias"].pop("criticalCriteria", None)
                w = x["evalCriterias"].get("warningCriteria") or {"conditionAggregationType": "ALL", "conditions": copy.deepcopy(conds(r))}
                for c in w["conditions"]:
                    c.update({"evaluateToTrueOnNoData": True, "triggerEnabled": True, "minimumTriggers": 3})
                x["evalCriterias"]["warningCriteria"] = w
                x["name"] += " (warning only, no-data fires)"
            elif kind == 3:          # edge thresholds
                for c in conds(x):
                    m = c["evalDetail"].get("metricEvalDetail", {})
                    if "compareValue" in m:
                        m["compareValue"] = rnd.choice([0, -5, 0.0001, 1e9, 99.999])
                        m["compareCondition"] = rnd.choice(["LESS_THAN_SPECIFIC_VALUE", "GREATER_THAN_SPECIFIC_VALUE"])
                x["name"] += " [edge thresholds]"
            elif kind == 4:          # disabled + schedule + long awkward name
                x["enabled"] = False
                x["scheduleName"] = "Weekdays 09:00-17:00 (Europe/London)"
                x["name"] = (x["name"] + " — D'Arcy's \"quoted\" / back\\slash & ünïcödé ") * 3
            elif kind == 5 and x["affects"].get("affectedEntityType") == "BUSINESS_TRANSACTION_PERFORMANCE":
                x["affects"]["affectedBusinessTransactions"] = {"businessTransactionScope": "BUSINESS_TRANSACTIONS_MATCHING_PATTERN",
                                                               "patternMatcher": {"matchTo": "REGEX", "matchValue": "^(Place|Cancel) Order.*$", "shouldNot": False}}
                x["name"] += " [regex BT scope]"
            elif kind == 6:          # nested metric expression
                for c in conds(x):
                    ed = c["evalDetail"]
                    if ed["evalDetailType"] == "METRIC_EXPRESSION":
                        ed["metricExpression"] = "(({errors} + 1) / ({calls} - 0)) * 100 / 2"
                x["name"] += " [nested expression]"
            out.append(x)
    data = dict(base, healthRules=out, _fixture_note="stress variants generated by scripts/make_stress_corpus.py")
    _write(d / "health-rules.json", data)
    print(f"appd: {len(out)} rules")


def opsview() -> None:
    d = OUT / "opsview"
    d.mkdir(parents=True)
    checks = [
        ("check_load", "-w 5,4,3 -c 10,8,6 -r"), ("check_load", "--warning=@1:5 --critical=~:10"),
        ("check_disk", "-w 20% -c 10% -p / -p /var -X tmpfs -X overlay"), ("check_disk", "-w 2048 -c 1024 -u MB -A -i '.*docker.*'"),
        ("check_disk", "-w %DISKWARN% -c %DISKCRIT% -p %MOUNTPOINT%"),
        ("check_swap", "-w 50% -c 20%"), ("check_procs", "-w 250 -c 400 -s Z"), ("check_procs", "-C java -a 'tomcat' -c 1:1"),
        ("check_users", "-w 5 -c 10"), ("check_memory", "-w 80 -c 90 -f"),
        ("check_http", "-H $HOSTADDRESS$ -S --sni -u /health -e 200,204 -r '\"status\":\\s*\"UP\"' -w 2 -c 5"),
        ("check_http", "-H shop.example.com -S -C 30,14"), ("check_http", "-I 10.0.0.5 -p 8443 -S -k 'X-Env: prod' -t 20"),
        ("check_tcp", "-H $HOSTADDRESS$ -p 5432 -w 0.5 -c 1"), ("check_dns", "-H example.com -s 8.8.8.8 -a 93.184.216.34"),
        ("check_smtp", "-H mail.example.com -S -p 587"), ("check_ssh", "-p 2222 $HOSTADDRESS$"), ("check_ping", "-H $HOSTADDRESS$ -w 100.0,20% -c 500.0,60% -p 5"),
        ("check_ntp_time", "-H pool.ntp.org -w 0.5 -c 1"), ("check_ssl_cert", "-H example.com -w 30 -c 7 --rootcert-file /etc/ssl/ca.pem"),
        ("check_snmp", "-H $HOSTADDRESS$ -C %SNMP_COMMUNITY% -o .1.3.6.1.4.1.2021.10.1.3.1 -w 5 -c 10"),
        ("check_snmp", "-H $HOSTADDRESS$ -P 3 -L authPriv -U opsview -a SHA -x AES -o ifInOctets.2,ifOutOctets.2 -w 80000000 -c 95000000 --rate"),
        ("check_snmp_interface", "-H $HOSTADDRESS$ -n eth0 -w 80 -c 90"),
        ("check_nrpe", "-H $HOSTADDRESS$ -c check_disk -a '-w 15% -c 5% -p /data'"),
        ("check_nrpe", "-H $HOSTADDRESS$ -c check_custom_queue -a 500 1000 orders"),
        ("check_by_ssh", "-H $HOSTADDRESS$ -C '/usr/lib/nagios/plugins/check_load -w 4,3,2 -c 8,6,4'"),
        ("check_nt", "-H $HOSTADDRESS$ -v CPULOAD -l 5,80,90"), ("check_nt", "-H $HOSTADDRESS$ -v USEDDISKSPACE -l C -w 85 -c 95"),
        ("check_nt", "-H $HOSTADDRESS$ -v SERVICESTATE -l W3SVC,MSSQLSERVER"),
        ("check_wmi_plus", "-H $HOSTADDRESS$ -m checkcpu -w 80 -c 90"),
        ("check_mysql", "-H db1 -u monitor -p %DBPASS% -S -w 30 -c 60"), ("check_pgsql", "-H db2 -d orders -w 2 -c 5"),
        ("check_oracle", "--tablespace USERS 90 95"), ("check_mssql_health", "--mode connection-time -w 1 -c 5"),
        ("check_jmx", "-U service:jmx:rmi:///jndi/rmi://app1:9010/jmxrmi -O java.lang:type=Memory -A HeapMemoryUsage -K used -w 3000000000 -c 3500000000"),
        ("check_redis", "-H cache1 -w 80 -c 90 --memory_utilization"), ("check_rabbitmq_queue", "-H mq1 --queue orders -w 1000 -c 5000"),
        ("check_kafka_lag", "--group billing -w 10000 -c 50000"),
        ("check_file_age", "-w 3600 -c 7200 -f /var/backups/nightly.tar.gz"), ("check_log", "-F /var/log/app.log -O /tmp/app.old -q 'FATAL|OutOfMemory'"),
        ("check_dummy", "0 'passive placeholder'"), ("custom_check_orders.sh", "--region eu-west-2 --threshold 42"),
        ("check_load", ""), ("check_disk", "-w 10% -c 5% -W 10% -K 5% -p /"), ("check_cpu_stats.sh", "-w 70 -c 90"),
        ("check_http", "-H $_HOSTFQDN$ -u '/api/v1/ping?full=true&x=%20y' --onredirect=follow"),
        ("check_iostat", "-d sda -w 100,1000,1000 -c 200,2000,2000"), ("check_netint", "-n 'eth*' -w 80% -c 95%"),
        ("check_cluster", "--service -l 'web pool' -d $SERVICESTATEID:web1:HTTP$,$SERVICESTATEID:web2:HTTP$ -w 1 -c 2"),
    ]
    lst, templates = [], {}
    for i, (plugin, args) in enumerate(checks, 1):
        tmpl = ["OS - Linux Stress", "Web - Stress", "DB - Stress", "Windows - Stress", "Network - Stress"][i % 5]
        lst.append({"id": 5000 + i, "name": f"Stress {i:02d}: {plugin} {args[:28]}".strip(), "plugin": {"name": plugin}, "args": args,
                    "check_attempts": rnd.choice([1, 3, 5]), "check_interval": rnd.choice([60, 300]),
                    "servicegroup": {"name": tmpl.split(' - ')[0]}, "hosttemplates": [{"name": tmpl}],
                    "check_period": {"name": rnd.choice(["24x7", "workhours", "nonworkhours"])},
                    "flap_detection_enabled": rnd.choice([0, 1]), "event_handler": rnd.choice(["", "restart_service"])})
        templates.setdefault(tmpl, []).append({"name": lst[-1]["name"]})
    _write(d / "servicechecks.json", {"list": lst, "summary": {"rows": len(lst), "allrows": len(lst)}})
    _write(d / "hosttemplates.json", {"list": [{"name": k, "servicechecks": v} for k, v in templates.items()],
                                      "summary": {"rows": len(templates), "allrows": len(templates)}})
    print(f"opsview: {len(lst)} checks")


def _write(path: Path, data) -> None:
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    if OUT.exists():
        shutil.rmtree(OUT)
    grafana()
    appd()
    opsview()
    print(f"grafana: {len(PROMQL)} distinct PromQL expressions, 12 alert rules")
