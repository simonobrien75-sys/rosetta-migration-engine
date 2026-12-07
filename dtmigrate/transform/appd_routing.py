"""AppD policies + actions -> phase-1 routing plan and disabled Workflow skeletons (docs/appd-workstream.md §5.3).

Phase 1 is human-applied: a wrong notification route causes an incident. So:
  - the report gets a routing plan, one entry per AppD policy (trigger, health rules, tasks, dropped items);
  - one Workflow skeleton per (destination x team), written with Monaco `skip: true` and the trigger
    inactive. No alerting profiles, no maintenance windows (schedules only become notes, §3.4).
Personal data stays out of the Monaco project: email recipients and webhook URLs are placeholders; the
real values appear only in the local migration report.
"""
from __future__ import annotations

from ..extract.appd import Extras
from . import Output, Ownership, slug


def _q(s) -> str:
    """DQL string literal (escapes backslash and quote)."""
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'

WORKFLOW = {"automation": {"resource": "workflow"}}
ROUTE = {
    "EMAIL": ("email", "Workflow email task (dynatrace.email:send-email); recipients are a placeholder"),
    "CUSTOM_EMAIL": ("email", "Workflow email task; the custom template must be rewritten"),
    "HTTP_REQUEST": ("http", "Workflow HTTP task; URL and auth from the Dynatrace credential vault, never inline"),
    "CREATE_UPDATE_JIRA": ("jira", "Jira connector task (manual setup of the connection)"),
    "SMS": ("manual", "SMS via the existing paging integration (PagerDuty etc.): manual"),
    "CUSTOM": ("manual", "custom action runs on the Controller: manual review"),
    "RUN_SCRIPT_ON_NODES": ("manual", "script on nodes: manual review (Dynatrace has no remote script runner)"),
    "THREAD_DUMP": ("dropped", "dropped (diagnostic): Dynatrace captures traces and thread data continuously"),
    "DIAGNOSTIC_BUSINESS_TRANSACTIONS": ("dropped", "dropped (diagnostic): Dynatrace captures every trace (PurePath)"),
}
DETAIL_TYPE = {"EmailAction": "EMAIL", "CustomEmailAction": "CUSTOM_EMAIL", "HttpRequestAction": "HTTP_REQUEST",
               "ThreadDumpAction": "THREAD_DUMP", "DiagnosticSessionAction": "DIAGNOSTIC_BUSINESS_TRANSACTIONS",
               "JiraAction": "CREATE_UPDATE_JIRA", "SmsAction": "SMS", "CustomAction": "CUSTOM",
               "RunScriptOnNodesAction": "RUN_SCRIPT_ON_NODES"}
PER_REQUEST = {"SLOW", "VERY_SLOW", "STALL", "ERROR"}
ACTION_NAMES = {"email": "dynatrace.email:send-email", "http": "dynatrace.automations:http-function",
                "jira": "dynatrace.jira:jira-create-issue"}


def rule_policies(extras: Extras, rule_names: dict[str, list[str]]) -> dict[tuple[str, str], list[str]]:
    """(app, health rule name) -> enabled policy names that notify on it."""
    out: dict[tuple[str, str], list[str]] = {}
    for app, policies in extras.policies.items():
        for p in policies:
            if p.get("enabled") is False:
                continue
            hre = (p.get("events") or {}).get("healthRuleEvents") or {}
            if not hre:
                continue
            scope = hre.get("healthRuleScope") or {}
            names = scope.get("healthRules") or [] if scope.get("healthRuleScopeType") == "SPECIFIC_HEALTH_RULES" \
                else rule_names.get(app, [])
            for n in names:
                out.setdefault((app, n), []).append(p.get("name", ""))
    return out


def schedules(extras: Extras) -> dict[tuple[str, str], str]:
    out = {}
    for app, items in extras.schedules.items():
        for s in items:
            cfg = s.get("scheduleConfiguration") or {}
            freq = cfg.get("scheduleFrequency", "")
            if freq == "CUSTOM":
                when = f"cron {cfg.get('startCron', '?')} to {cfg.get('endCron', '?')}"
            elif freq == "WEEKLY":
                when = f"{','.join(d[:3].title() for d in cfg.get('days', []))} {cfg.get('startTime', '')}-{cfg.get('endTime', '')}"
            elif freq == "MONTHLY_SPECIFIC_DAY":
                when = f"{cfg.get('occurrence', '').lower()} {cfg.get('day', '').title()} of the month " \
                       f"{cfg.get('startTime', '')}-{cfg.get('endTime', '')}"
            else:
                when = f"{freq.lower()} {cfg.get('startTime', '')}-{cfg.get('endTime', '')}".strip()
            out[(app, s.get("name", ""))] = f"{when}, {s.get('timezone', 'UTC')}"
    return out


def plan(extras: Extras, own: Ownership) -> tuple[list[dict], list[Output]]:
    entries, groups = [], {}
    for app, policies in sorted(extras.policies.items()):
        details = {a.get("name"): a for a in extras.actions.get(app, [])}
        team = own.owner("appd", app)
        for p in policies:
            ev = p.get("events") or {}
            hre = ev.get("healthRuleEvents") or {}
            types = hre.get("healthRuleEventTypes") or []
            states = ["active"] if any("OPEN" in t or t == "HEALTH_RULE_UPGRADED" for t in types) or not types else []
            if any("CLOSE" in t for t in types):
                states.append("closed")
            notes = [f"{t}: no Dynatrace equivalent (problems do not re-notify on continue/downgrade/cancel)"
                     for t in types if t.startswith(("HEALTH_RULE_CONTINUES", "HEALTH_RULE_DOWNGRADED",
                                                     "HEALTH_RULE_CANCELED"))]
            scope = hre.get("healthRuleScope") or {}
            rules = scope.get("healthRules") or [] if scope.get("healthRuleScopeType") == "SPECIFIC_HEALTH_RULES" \
                else (["(all health rules)"] if hre else [])
            other = ev.get("otherEvents") or []
            dropped = [f"{e}: dropped (per-request event; Davis problems instead)" for e in other if e in PER_REQUEST]
            builtin = [f"{e}: built-in Dynatrace event; route by event category" for e in other if e not in PER_REQUEST]
            builtin += [f"{e}: built-in Davis problem; route by category" for e in ev.get("anomalyEvents") or []]
            sel = p.get("selectedEntities") or {}
            filters = []
            for e in sel.get("entities") or [] if sel.get("selectedEntityType") == "SPECIFIC_ENTITIES" else []:
                tiers = ((e.get("affectedTiers") or {}).get("tiers") or [])
                bts = ((e.get("selectedBusinessTransactions") or {}).get("businessTransactions") or [])
                filters += [f"appd.tier:{t}" for t in tiers] + [f"appd.bt:{b}" for b in bts]
            tasks = []
            for a in p.get("actions") or []:
                kind = a.get("actionType") or DETAIL_TYPE.get((details.get(a.get("actionName")) or {}).get("actionType"), "")
                route, why = ROUTE.get(kind, ("manual", f"unknown action type {kind}: manual review"))
                d = details.get(a.get("actionName")) or {}
                task = {"action": a.get("actionName", ""), "type": kind, "route": route, "note": why}
                if route == "email" and d.get("toAddress"):
                    task["recipients_local_only"] = d["toAddress"]
                if route == "http" and d.get("httpRequestTemplateName"):
                    task["http_template"] = d["httpRequestTemplateName"]
                if route == "dropped":
                    dropped.append(f"{a.get('actionName')}: {why}")
                tasks.append(task)
            enabled = p.get("enabled", True) is not False
            routable = [t for t in tasks if t["route"] in ACTION_NAMES]
            wf_ids = []
            for t in routable if enabled else []:
                key = (t["route"], team)
                g = groups.setdefault(key, {"policies": [], "states": set(), "apps": set(), "rules": set(),
                                            "all_rules_apps": set(), "filters": set()})
                g["policies"].append(p.get("name", ""))
                g["states"].update(states or ["active"])
                g["apps"].add(app)
                g["filters"].update(filters)
                (g["all_rules_apps"].add(app) if rules == ["(all health rules)"] else g["rules"].update(rules))
                wf_ids.append(f"appd-route-{t['route']}-{slug(team)}")
            entries.append({"application": app, "policy": p.get("name", ""), "id": p.get("id"), "enabled": enabled,
                            "team": team, "trigger": {"states": states, "entity_filters": filters},
                            "health_rules": rules, "tasks": [t for t in tasks if t["route"] != "dropped"],
                            "dropped": dropped, "builtin_events": builtin,
                            "notes": notes + ([] if enabled else ["disabled in AppDynamics: skipped"]),
                            "workflows": sorted(set(wf_ids))})
    return entries, [_workflow(k, g) for k, g in sorted(groups.items())]


def _workflow(key: tuple[str, str], g: dict) -> Output:
    route, team = key
    cid = f"appd-route-{route}-{slug(team)}"
    conds = [f"contains(migration.policy, {_q(p)})" for p in sorted(set(g["policies"]))]
    custom = " or ".join(conds)
    task_input = {
        "email": {"to": ["{{ .recipients }}"], "cc": [], "bcc": [],
                  "subject": "[Dynatrace] problem (migrated AppD routing)",
                  "content": "Migrated AppD routing for " + ", ".join(sorted(set(g["policies"])))
                             + ". Add the problem details with workflow expressions when enabling."},
        "http": {"method": "POST", "url": "{{ .webhookUrl }}", "payload": "{\"summary\": \"problem\"}",
                 "failOnResponseCodes": "400-599"},
        "jira": {"connectionId": "{{ .jiraConnection }}", "project": "{{ .jiraProject }}", "issueType": "Incident",
                 "summary": "Dynatrace problem", "description": "Migrated AppD routing"},
    }[route]
    template = {
        "title": "{{ .name }}",
        "description": ("dtmigrate phase-1 skeleton (DISABLED). Replaces AppD policies: "
                        + "; ".join(sorted(set(g["policies"]))) + ". Review the trigger filter and the task "
                        "parameters, then set skip: false and activate the trigger. Trigger filtering on detector "
                        "event properties (migration.policy) is UNVERIFIED."),
        "isPrivate": False,
        "tasks": {f"notify_{route}": {"name": f"notify_{route}", "action": ACTION_NAMES[route],
                                      "description": f"{route} notification (from AppD policy actions)",
                                      "input": task_input, "position": {"x": 0, "y": 1}, "predecessors": []}},
        "trigger": {"eventTrigger": {"isActive": False, "triggerConfiguration": {
            "type": "davis-problem",
            "value": {"onProblemClose": "closed" in g["states"],
                      "categories": {"error": True, "slowdown": True, "resource": True, "availability": True,
                                     "custom": True, "monitoringUnavailable": False, "info": False},
                      "entityTags": {}, "entityTagsMatch": "all", "customFilter": custom}}}},
    }
    params = {"owner": team}
    if route == "email":
        params["recipients"] = "REPLACE_WITH_RECIPIENTS"
    elif route == "http":
        params["webhookUrl"] = "REPLACE_WITH_CREDENTIAL_VAULT_REFERENCE"
    else:
        params.update(jiraConnection="REPLACE_WITH_CONNECTION_ID", jiraProject="REPLACE_WITH_PROJECT")
    return Output("appd", "workflow", cid, f"[Migrated][disabled] AppD routing: {route} -> {team}", template,
                  WORKFLOW, params, skip=True)
