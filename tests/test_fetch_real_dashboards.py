"""The dashboard fetch script, tested offline with a fake download."""
import hashlib
import importlib.util
import io
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("fetch_real", ROOT / "scripts" / "fetch_real_dashboards.py")
fetch_real = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fetch_real)


def _setup(tmp_path, monkeypatch, body):
    entry = {"file": "fixtures/real/grafana/x.json", "gnetId": 1860, "title": "X",
             "sha256": hashlib.sha256(body).hexdigest()}
    (tmp_path / "fixtures" / "real").mkdir(parents=True)
    (tmp_path / "fixtures" / "real" / "MANIFEST.json").write_text(json.dumps([entry]), encoding="utf-8")
    monkeypatch.setattr(fetch_real, "ROOT", tmp_path)
    monkeypatch.setattr(fetch_real, "MANIFEST", tmp_path / "fixtures" / "real" / "MANIFEST.json")
    return entry


def test_manifest_lists_all_eighteen_with_ids():
    entries = json.loads((ROOT / "fixtures" / "real" / "MANIFEST.json").read_text(encoding="utf-8"))
    assert len(entries) == 18
    assert all(isinstance(e["gnetId"], int) and len(e["sha256"]) == 64 for e in entries)


def test_downloads_and_reports_a_match(tmp_path, monkeypatch, capsys):
    body = b'{"title": "X", "panels": []}'
    _setup(tmp_path, monkeypatch, body)
    urls = []

    def opener(req, timeout):
        urls.append(req.full_url)
        return io.BytesIO(body)

    assert fetch_real.main([], opener) == 0
    assert urls == ["https://grafana.com/api/dashboards/1860/revisions/latest/download"]
    saved = json.loads((tmp_path / "fixtures/real/grafana/x.json").read_text(encoding="utf-8"))
    source = saved.pop("_dtmigrate_fixture_source")       # provenance stamp added by the script
    assert saved == json.loads(body)
    assert source["id"] == 1860 and source["downloaded"] == fetch_real.MEASURED_ON
    assert "1/1 dashboards match" in capsys.readouterr().out


def test_reports_a_changed_revision(tmp_path, monkeypatch, capsys):
    _setup(tmp_path, monkeypatch, b'{"title": "old"}')
    assert fetch_real.main([], lambda req, timeout: io.BytesIO(b'{"title": "new"}')) == 0
    assert "CHANGED" in capsys.readouterr().out


def test_an_error_page_is_not_saved(tmp_path, monkeypatch, capsys):
    _setup(tmp_path, monkeypatch, b"{}")
    assert fetch_real.main([], lambda req, timeout: io.BytesIO(b"<html>rate limited</html>")) == 1
    assert not (tmp_path / "fixtures/real/grafana/x.json").exists()
    assert "FAILED" in capsys.readouterr().out
