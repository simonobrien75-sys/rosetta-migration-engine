"""AppD policies/actions -> phase-1 routing plan + disabled Workflow skeletons; schedules -> notes."""
import json

from conftest import ROOT
from dtmigrate.extract import appd
from dtmigrate.transform import Ownership, appd_routing as R
from dtmigrate.validate import check_workflow, render

EXT = ROOT / "fixtures" / "appd-extended"
EX = appd.load_extras_files(EXT)
OWN = Ownership(ROOT / "config" / "ownership.json")


def _plan():
    return R.plan(EX, OWN)


def _entry(entries, pid):
    return next(e for e in entries if e["id"] == pid)


def test_policy_31_two_tasks_trigger_includes_closed():
    entries, _ = _plan()
    e = _entry(entries, 31)
    assert [t["route"] for t in e["tasks"]] == ["http", "email"]
    assert e["trigger"]["states"] == ["active", "closed"] and e["trigger"]["entity_filters"] == ["appd.tier:Payment"]
    assert e["health_rules"] == ["Checkout and payment BTs slow", "Payment tier load drop vs weekly pattern"]
    assert any("APP_SERVER_RESTART" in b for b in e["builtin_events"])


def test_policy_33_diagnostic_actions_dropped():
    e = _entry(_plan()[0], 33)
    assert e["tasks"] == [] and e["workflows"] == []
    dropped = [d for d in e["dropped"] if "dropped (diagnostic)" in d]
    assert {d.split(":")[0] for d in dropped} == {"Diagnose checkout BT", "Thread dump checkout nodes"}
    assert any(d.startswith("SLOW") for d in e["dropped"])


def test_disabled_policy_gets_no_workflow():
    e = _entry(_plan()[0], 34)
    assert not e["enabled"] and e["workflows"] == [] and any("disabled" in n for n in e["notes"])


def test_one_workflow_per_destination_and_team_all_disabled():
    _, wfs = _plan()
    assert [w.config_id for w in wfs] == ["appd-route-email-team-ecommerce", "appd-route-http-team-ecommerce"]
    for w in wfs:
        assert w.skip and w.monaco_type == {"automation": {"resource": "workflow"}}
        doc = json.loads(render(w.template_text(), w.name, w.parameters))
        assert check_workflow(doc) == [] and doc["trigger"]["eventTrigger"]["isActive"] is False
    email = json.loads(render(wfs[0].template_text(), wfs[0].name, wfs[0].parameters))
    assert email["trigger"]["eventTrigger"]["triggerConfiguration"]["value"]["onProblemClose"] is True  # from 31
    assert "All warnings to ops mailbox" in email["description"] and "Payments critical" in email["description"]


def test_no_email_addresses_or_urls_in_templates():
    _, wfs = _plan()
    for w in wfs:
        text = w.template_text() + json.dumps(w.parameters)
        assert "@" not in text and "example.com" not in text, w.config_id


def test_schedules_become_text():
    s = R.schedules(EX)
    assert s[("ecommerce", "Business Hours")] == "Mon,Tue,Wed,Thu,Fri 08:00-18:00, Europe/London"
    assert "cron 0 23 * * 1-5" in s[("ecommerce", "Weeknights: 11pm-6am, Mon-Fri")]


def test_rule_policy_index():
    idx = R.rule_policies(EX, {"ecommerce": ["Checkout and payment BTs slow", "Web servers disk almost full"]})
    assert idx[("ecommerce", "Checkout and payment BTs slow")] == [
        "Payments critical to on-call", "All warnings to ops mailbox", "Capture diagnostics on slow checkout"]
    assert idx[("ecommerce", "Web servers disk almost full")] == ["All warnings to ops mailbox"]


def test_workflow_validator_rejects_active_trigger_and_addresses():
    doc = {"title": "t", "tasks": {"a": {"name": "a", "action": "x"}},
           "trigger": {"eventTrigger": {"isActive": True}}, "description": "ops@example.com"}
    errs = check_workflow(doc)
    assert any("inactive" in e for e in errs) and any("@" in e for e in errs)
