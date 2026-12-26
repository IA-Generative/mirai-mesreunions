"""Adresses des services internes : un identifiant reste un identifiant."""

import importlib.util
import pathlib
import re
import sys
import types

import flask
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from libs.shared.app.internal_url import (  # noqa: E402
    InvalidInternalPath, internal_url, path_segment, reject_unsafe_route_ids,
)

WEB = ROOT / "services" / "mesreunions-web" / "app"
UUID = "3f2b8c1e-0d5a-4c7e-9b1f-2a6d4e8c0b17"
UNSAFE = ["a?b=c", "a#b", "a%3Fb", "a&b", "../x", "..", ".", "a/b", "a\\b", "a b", "a\n", ""]


@pytest.mark.parametrize("value", [UUID, "42", "AB12CD", "x_y-z.1"])
def test_simple_ids_are_kept(value):
    assert path_segment(value) == value


@pytest.mark.parametrize("value", UNSAFE)
def test_unsafe_ids_are_refused(value):
    with pytest.raises(InvalidInternalPath):
        path_segment(value)


@pytest.mark.parametrize("path", [
    "/api/v1/meetings/a?b=c", "/api/v1/audio/../x", "/api/v1/audio/a#b",
    "/api/v1/audio/a%2e", "@autre/x", "api/v1/x",
])
def test_unsafe_paths_are_refused(path):
    with pytest.raises(InvalidInternalPath):
        internal_url("http://interne:1", path)


def test_url_is_assembled():
    assert internal_url("http://interne:1/", f"/api/v1/audio/{UUID}/reprocess") == (
        f"http://interne:1/api/v1/audio/{UUID}/reprocess")


def test_route_ids_are_checked_before_the_view():
    app = flask.Flask(__name__)
    reject_unsafe_route_ids(app)
    seen = []

    @app.get("/api/objet/<object_id>")
    def view(object_id):
        seen.append(object_id)
        return "ok"

    client = app.test_client()
    assert client.get("/api/objet/a%3Fb=c").status_code == 404
    assert client.get("/api/objet/a%23b").status_code == 404
    assert seen == []
    assert client.get(f"/api/objet/{UUID}?t=1").status_code == 200
    assert seen == [UUID]


def _load(monkeypatch, name, path, stubs):
    for mod_name, mod in stubs.items():
        monkeypatch.setitem(sys.modules, mod_name, mod)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_shared_helper_refuses_before_any_call(monkeypatch):
    shared = _load(monkeypatch, "web_shared_under_test", WEB / "shared.py", {})
    calls = []
    monkeypatch.setattr(shared.req, "request", lambda *a, **k: calls.append(a))
    with pytest.raises(InvalidInternalPath):
        shared.request_internal_device_api("GET", "/api/v1/meetings/a?b=c")
    assert calls == []


def test_bulk_regenerate_skips_invalid_ids(monkeypatch):
    def pkg(name):
        mod = types.ModuleType(name)
        mod.__path__ = []
        return mod

    shared = types.ModuleType("app.shared")
    shared.get_current_user = lambda: {"sub": "moi"}
    shared.require_auth = lambda f: f
    runtime = types.ModuleType("app.runtime")
    runtime.session_scope = lambda: None
    sessions = pkg("app.modules.sessions")
    service = types.ModuleType("app.modules.sessions.service")
    sessions.service = service
    mod = _load(monkeypatch, "feedback_bulk_under_test", WEB / "modules/feedback/routes.py", {
        "app": pkg("app"), "app.shared": shared, "app.runtime": runtime,
        "app.modules": pkg("app.modules"), "app.modules.sessions": sessions,
        "app.modules.sessions.service": service,
    })
    urls = []

    def fake_request(method, url, **_kwargs):
        urls.append(url)
        return types.SimpleNamespace(status_code=202)

    monkeypatch.setattr(mod.req, "request", fake_request)
    monkeypatch.setattr(mod, "_resolve_internal_audio_id", lambda *_a: None)
    app = flask.Flask(__name__)
    app.register_blueprint(mod.bp)
    rule = next(r.rule for r in app.url_map.iter_rules()
                if r.endpoint == "feedback.bulk_regenerate_files")
    resp = app.test_client().post(rule, json={"file_ids": ["../x?y=", UUID]})
    assert [u.rsplit("/api/v1", 1)[1] for u in urls] == [f"/audio/{UUID}/reprocess"]
    items = {i["file_id"]: i for i in resp.get_json()["items"]}
    assert items["../x?y="]["error"] == "invalid_file_id"
    assert items[UUID]["status"] == "queued"


def test_internal_calls_go_through_internal_url():
    """Une adresse interne recollée à la main échappe au contrôle."""
    # Hors contrôle : une base suivie de {path}, ou d'un chemin d'API à variable.
    pattern = re.compile(r"""f["']\{[^"]*\}(?:\{path\}|/(?:api/v1|video)/[^"]*\{)""")
    found = [f"{p.relative_to(WEB)}:{n}" for p in sorted(WEB.rglob("*.py"))
             for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
             if pattern.search(line)]
    assert found == []
