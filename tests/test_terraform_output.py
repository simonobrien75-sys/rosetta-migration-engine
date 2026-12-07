"""Terraform output (--output terraform): metadata YAML + reusable module. Trial-tenant proof: docs/trial-terraform-results.md."""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from dtmigrate import yamlio
from dtmigrate.cli import main
from dtmigrate.load_terraform import _resolve, _text

ROOT = Path(__file__).resolve().parent.parent
TF = ROOT / "tools" / "terraform" / "terraform.exe"


@pytest.fixture(scope="module")
def tf_out(tmp_path_factory):
    out = tmp_path_factory.mktemp("tf") / "o"
    assert main(["run", "--source", str(ROOT / "fixtures"), "--out", str(out), "--sources", "grafana,appd,opsview",
                 "--output", "terraform"]) == 0
    return out / "terraform"


def test_layout(tf_out):
    for p in ("main.tf", "versions.tf", "modules/dynatrace-monitoring/main.tf"):
        assert (tf_out / p).is_file(), p
    assert len(list((tf_out / "metadata" / "alerts").glob("*.yaml"))) == 27
    assert len(list((tf_out / "metadata" / "teams").glob("*.yaml"))) == 3
    assert len(list((tf_out / "metadata" / "dashboards").glob("*.yaml"))) == 2


def test_same_items_ready_as_monaco(tf_out):
    # Monaco holds back 5 of 32 (skip: true); Terraform must hold back the same ones (deploy: false)
    docs = [yamlio.load(p.read_text(encoding="utf-8")) for p in (tf_out / "metadata").rglob("*.yaml")]
    assert sum(1 for d in docs if d["deploy"]) == 27 and sum(1 for d in docs if not d["deploy"]) == 5
    assert all(not d["enabled"] for d in docs if "enabled" in d and not d["deploy"])


def test_parameters_resolved_and_plain(tf_out):
    text = "".join(p.read_text(encoding="utf-8") for p in (tf_out / "metadata").rglob("*") if p.is_file())
    assert "{{ ." not in text and "@@" not in text          # no Monaco template syntax left
    assert "e+0" not in text                                   # thresholds are plain numbers
    for p in (tf_out / "metadata" / "dashboards").glob("*.json"):
        json.loads(p.read_text(encoding="utf-8"))              # dashboard content is valid JSON


def test_resolve_and_text():
    assert _resolve({"a": "@@threshold@@", "b": "Owner: {{ .owner }}"}, {"threshold": 75.0, "owner": "t1"}) == \
        {"a": 75.0, "b": "Owner: t1"}
    assert (_text(1500000.0), _text(0.25), _text(7)) == ("1500000", "0.25", "7")


@pytest.mark.skipif(not TF.exists(), reason="Terraform CLI not downloaded (tools/terraform)")
def test_terraform_validate(tf_out, tmp_path):
    cache = ROOT / "tools" / "terraform" / "plugin-cache"
    if not any(cache.rglob("terraform-provider-dynatrace*")):
        pytest.skip("Dynatrace provider not cached")
    work = tmp_path / "tf"
    shutil.copytree(tf_out, work)
    # offline: provider installed only from the local copy; no credentials needed for validate
    env = {k: v for k, v in os.environ.items() if k != "TF_PLUGIN_CACHE_DIR" and not k.startswith(("DYNATRACE_", "DT_"))}
    env |= {"CHECKPOINT_DISABLE": "1", "TF_IN_AUTOMATION": "1"}
    init = subprocess.run([str(TF), "init", "-input=false", "-no-color", f"-plugin-dir={cache}"], cwd=work, env=env, capture_output=True, text=True)
    assert init.returncode == 0, init.stdout + init.stderr
    val = subprocess.run([str(TF), "validate", "-no-color"], cwd=work, env=env, capture_output=True, text=True)
    assert val.returncode == 0 and "valid" in val.stdout, val.stdout + val.stderr


def test_classic_dashboards_and_backend(tmp_path):
    out = tmp_path / "o"
    assert main(["run", "--source", str(ROOT / "fixtures"), "--out", str(out), "--sources", "grafana",
                 "--dashboard-format", "both", "--output", "terraform"]) == 0
    tf = out / "terraform"
    classic = list((tf / "metadata" / "classic-dashboards").glob("*.yaml"))
    assert classic and all((tf / "metadata" / yamlio.load(p.read_text(encoding="utf-8"))["content_file"]).is_file()
                           for p in classic)
    assert list((tf / "metadata" / "dashboards").glob("*.yaml"))          # Gen3 alongside classic
    assert 'backend "azurerm"' in (tf / "backend.tf.example").read_text(encoding="utf-8")
    assert not (tf / "backend.tf").exists()                                  # local state unless chosen


@pytest.mark.parametrize("mode,monaco,terraform", [("monaco", True, False), ("terraform", False, True), ("both", True, True)])
def test_output_modes(tmp_path, mode, monaco, terraform):
    out = tmp_path / mode
    assert main(["run", "--source", str(ROOT / "fixtures"), "--out", str(out), "--sources", "grafana", "--output", mode]) == 0
    assert (out / "manifest.yaml").exists() is monaco
    assert (out / "terraform" / "main.tf").exists() is terraform
    assert (out / "migration-report.md").exists()              # the report is written in every mode


def test_keys_survive_a_rename(tmp_path):
    """Renaming a dashboard or alert in the source must not change its Terraform key (no destroy/recreate)."""
    import json as _j, shutil as _s
    def keys(src):
        out = tmp_path / ("o-" + src.name)
        assert main(["run", "--source", str(src), "--out", str(out), "--sources", "grafana", "--output", "terraform"]) == 0
        return sorted(p.stem for p in (out / "terraform" / "metadata").rglob("*.yaml"))
    a = tmp_path / "a"; _s.copytree(ROOT / "fixtures" / "grafana", a / "grafana")
    b = tmp_path / "b"; _s.copytree(ROOT / "fixtures" / "grafana", b / "grafana")
    for f in (b / "grafana").glob("*.json"):
        d = _j.loads(f.read_text(encoding="utf-8"))
        if "panels" in d:
            d["title"] = d["title"] + " (renamed)"
        for g in d.get("groups", []):
            for r in g.get("rules", []):
                r["title"] = r["title"] + " renamed"
        f.write_text(_j.dumps(d), encoding="utf-8")
    assert keys(a) == keys(b)


def test_json_metadata_matches_yaml(tmp_path):
    outs = {}
    for fmt in ("yaml", "json"):
        out = tmp_path / fmt
        assert main(["run", "--source", str(ROOT / "fixtures"), "--out", str(out), "--sources", "grafana,appd,opsview",
                     "--output", "terraform", "--metadata-format", fmt]) == 0
        outs[fmt] = out / "terraform" / "metadata"
    y = {p.relative_to(outs["yaml"]).with_suffix(""): yamlio.load(p.read_text(encoding="utf-8"))
         for p in outs["yaml"].rglob("*.yaml")}
    j = {p.relative_to(outs["json"]).with_suffix(""): json.loads(p.read_text(encoding="utf-8"))
         for p in outs["json"].rglob("*.json") if not p.name.endswith(".dashboard.json")}
    assert y.keys() == j.keys() and len(j) == 32
    for k in y:
        jj = dict(j[k]); jj.pop("_note")
        assert jj == y[k], k                                   # same content, different syntax
    assert not list(outs["json"].rglob("*.yaml"))            # JSON mode writes no YAML metadata


def test_cli_default_is_terraform_and_validates(tmp_path, capsys):
    out = tmp_path / "o"
    assert main(["run", "--source", str(ROOT / "fixtures"), "--out", str(out), "--sources", "grafana,appd,opsview"]) == 0
    assert (out / "terraform" / "main.tf").is_file() and not (out / "manifest.yaml").exists()
    assert main(["validate", str(out)]) == 0
    assert "files valid" in capsys.readouterr().out


def test_validate_catches_bad_terraform_metadata(tmp_path):
    from dtmigrate.validate import validate
    out = tmp_path / "o"
    assert main(["run", "--source", str(ROOT / "fixtures"), "--out", str(out), "--sources", "grafana,appd",
                 "--metadata-format", "json"]) == 0
    alert = next((out / "terraform" / "metadata" / "alerts").glob("*.json"))
    doc = json.loads(alert.read_text(encoding="utf-8"))
    doc["analyzer"]["input"]["alertCondition"] = "SIDEWAYS"
    alert.write_text(json.dumps(doc), encoding="utf-8")
    dash = next((out / "terraform" / "metadata" / "dashboards").glob("*.dashboard.json"))
    dash.unlink()
    failed = {k: v for k, v in validate(out).items() if v}
    assert any("alertCondition" in e for e in failed[f"terraform/metadata/alerts/{alert.name}"])
    assert any("content_file not found" in e for errs in failed.values() for e in errs)


def test_validate_empty_folder_fails(tmp_path):
    assert main(["validate", str(tmp_path)]) == 1
