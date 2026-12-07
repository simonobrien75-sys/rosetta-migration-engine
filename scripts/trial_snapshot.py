import sys, json, urllib.parse
sys.path.insert(0, "scripts"); import chaos_tenant as c
det = c.objects("builtin:davis.anomaly-detectors"); teams = c.objects("builtin:ownership.teams")
q = urllib.parse.urlencode({"filter": "type == 'dashboard' and name contains '[Migrated]'", "page-size": 100})
docs = c.call("GET", f"{c.DOC}?{q}")[1].get("documents", [])
print(json.dumps({"detectors": len(det), "teams": len(teams), "migrated_dashboards": len(docs)}))
