"""API mode == file mode, --save-raw replay, and no secrets in outputs or logs."""
import json
import logging
from pathlib import Path

from mock_servers import FIXTURES, AppDMock, GrafanaMock, OpsviewMock, env_for, fast_http, set_env  # noqa: F401
from dtmigrate.cli import main, run
from dtmigrate.extract import http

SOURCES = ["grafana", "appd", "opsview"]
EMAP = FIXTURES / "appd" / "appd_entity_map.csv"   # file mode finds it beside the export; API mode is told


def _tree(out: Path) -> dict[str, str]:
    files = {}
    for p in sorted(out.rglob("*")):
        if p.is_file():
            rel = p.relative_to(out).as_posix()
            text = p.read_text(encoding="utf-8")
            if rel == "migration-report.json":       # identical except the recorded mode and timestamp
                data = json.loads(text)
                data.pop("generated", None)
                for section in ("options", "meta"):
                    if isinstance(data.get(section), dict):
                        data[section].pop("mode", None)
                text = json.dumps(data, sort_keys=True)
            elif rel == "migration-report.md":
                text = "\n".join(line for line in text.splitlines()
                                 if "mode" not in line.lower() and "generated" not in line.lower())
            files[rel] = text
    return files


def test_api_mode_output_identical_to_file_mode(fast_http, monkeypatch, tmp_path):
    file_out, api_out, raw = tmp_path / "file", tmp_path / "api", tmp_path / "raw"
    run(FIXTURES, file_out, SOURCES, "both", appd_entity_map=EMAP)
    with GrafanaMock("apis") as g, AppDMock() as a, OpsviewMock() as o, http.configured(save_raw=raw, page_size=2):
        set_env(monkeypatch, env_for(g, a, o))
        rep = run(tmp_path / "unused", api_out, SOURCES, "both", mode="api", appd_entity_map=EMAP)
    assert rep["summary"]["dashboards"] == 2 and rep["summary"]["alerts"] == 19
    expected = _tree(file_out)
    assert _tree(api_out) == expected

    # --save-raw wrote a file-mode tree; replaying it offline gives the same Monaco project again
    assert {p.parent.name for p in raw.rglob("*.json")} == set(SOURCES)
    replay = tmp_path / "replay"
    run(raw, replay, SOURCES, "both", appd_entity_map=EMAP)
    assert _tree(replay) == expected


def test_legacy_grafana_generation_also_identical(fast_http, monkeypatch, tmp_path):
    run(FIXTURES, tmp_path / "file", ["grafana"])
    with GrafanaMock("api") as g:
        set_env(monkeypatch, env_for(grafana=g))
        run(tmp_path, tmp_path / "api", ["grafana"], mode="api")
    assert _tree(tmp_path / "api") == _tree(tmp_path / "file")


def test_no_secrets_in_outputs_raw_or_logs(fast_http, monkeypatch, tmp_path, caplog, capsys):
    out, raw = tmp_path / "out", tmp_path / "raw"
    with GrafanaMock() as g, AppDMock(token_ttl_requests=4) as a, OpsviewMock() as o:
        set_env(monkeypatch, env_for(g, a, o))
        with caplog.at_level(logging.DEBUG):
            assert main(["run", "--output", "monaco", "--mode", "api", "--out", str(out), "--save-raw", str(raw), "-v",
                         "--sources", ",".join(SOURCES)]) == 0
        issued = set(a.tokens) | set(o.tokens)               # tokens handed out during the run
        secrets = {g.token, a.client_secret, o.password, *issued}
    http.configure(save_raw=None)
    blobs = [p.read_text(encoding="utf-8") for d in (out, raw) for p in d.rglob("*") if p.is_file()]
    captured = capsys.readouterr()
    blobs += [caplog.text, captured.out, captured.err]
    assert caplog.text.count("GET ") > 10                     # verbose logging really ran
    for s in secrets:
        assert len(s) >= 16
        assert not any(s in b for b in blobs), "secret leaked"
    assert "Authorization" not in caplog.text and "X-Opsview-Token" not in caplog.text


def test_failed_auth_does_not_leak_secret(fast_http, monkeypatch, tmp_path, caplog, capsys):
    with GrafanaMock() as g:
        bad = "glsa_definitely_wrong_" + "z" * 20
        set_env(monkeypatch, {**env_for(grafana=g), "GRAFANA_TOKEN": bad})
        with caplog.at_level(logging.DEBUG):
            try:
                main(["run", "--output", "monaco", "--mode", "api", "--out", str(tmp_path), "--sources", "grafana", "-v"])
            except SystemExit as e:
                msg = str(e)
            else:
                raise AssertionError("expected failure")
    assert "401" in msg and bad not in msg and bad not in caplog.text
    assert bad not in "".join(capsys.readouterr())
