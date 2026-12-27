"""
Unit tests for the Flask routes of the meeting-prep wizard, hosted in
``services/mesreunions-web/app/main.py`` :

  - POST /api/preparations                : génération d'un brief
  - GET  /api/preparations/test-drive     : diagnostic 3-étapes du bouton
                                            « Tester l'accès »

Le module ``main.py`` a deux particularités gênantes en test :

  * il appelle ``create_app()`` à l'import (init DB + bucket S3) — on stubbe
    ``init_tables`` / ``create_session_factory`` / ``require_strong_shared_secret``
    avant le ``exec_module``.
  * il vit dans un package au tiret (``mesreunions-web``), donc on le charge
    via ``importlib.util.spec_from_file_location`` à la manière de
    test_meeting_prep_persistence.py.

Pour les tests on patch les *symboles importés dans main.py* (et pas les
modules sources), c'est le pattern recommandé par les docs Python pour
``unittest.mock`` : on cible la **liaison locale**, pas la définition.
"""

import importlib.util
import os
import sys
import types
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("flask")


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


# Valeur factice explicite : satisfait is_strong_shared_secret (>=32 chars, aucun
# marqueur faible) sans committer une chaîne « token-like » que les scanners de
# secrets remontent en faux positif. Ce n'est PAS le INTERNAL_API_TOKEN de prod.
_INTERNAL_TOKEN = "not-a-real-credential-synthetic-fixture-value"


def _purge_libs_shared_stubs():
    """Drop stubs left by sibling tests so ``from libs.shared.app.config import …``
    sees the real module rather than a bare ModuleType placeholder."""
    for name in list(sys.modules):
        if name.startswith("libs.shared.app") or name in {"libs.shared", "libs"}:
            stub = sys.modules.get(name)
            if stub is not None and not getattr(stub, "__file__", None):
                sys.modules.pop(name, None)


def _load_mesreunions_web():
    """Load services/mesreunions-web/app/main.py with DB/S3 init stubbed.

    Returns the loaded module. The caller can ``monkeypatch.setattr`` on the
    module-level constants (DRIVE_BASE_URL, OIDC_TOKEN_ENDPOINT, …) before
    exercising routes.
    """
    os.environ["INTERNAL_API_TOKEN"] = _INTERNAL_TOKEN
    os.environ.setdefault("SECRET_KEY", "test-secret-key-32-bytes-long-xxxxx")
    # OIDCConfig pulls these from env at construction time (dataclass field
    # defaults). Provide harmless values so authlib.register doesn't choke.
    os.environ.setdefault("OIDC_ISSUER", "https://kc.test/realms/test")
    os.environ.setdefault("OIDC_CLIENT_ID", "test-client")
    os.environ.setdefault("OIDC_CLIENT_SECRET", "test-secret")
    os.environ.setdefault("OIDC_REDIRECT_URI", "http://test/auth/callback")

    _purge_libs_shared_stubs()

    # Plusieurs tests soeurs (test_drive_client, test_llm_client,
    # test_oidc_refresh_store, test_suggest_metadata_step, …) remplacent
    # ``requests`` par un MagicMock léger. authlib + nos handlers ont besoin
    # du vrai module ; on purge le stub s'il en est un (pas de __file__).
    for _name in ("requests", "authlib", "authlib.integrations",
                  "authlib.integrations.flask_client",
                  "authlib.integrations.requests_client"):
        _stub = sys.modules.get(_name)
        if _stub is not None and not getattr(_stub, "__file__", None):
            sys.modules.pop(_name, None)

    # ``main.py`` fait ``from app import meeting_prep`` (le package ``app``
    # est ``services/mesreunions-web/app/``). On rend ce package importable.
    # Plusieurs services exposent un paquet nommé ``app``. Si un test voisin a
    # déjà importé celui de device-token-authority, il reste dans sys.modules
    # et ``from app import runtime`` résout vers le mauvais service. On purge
    # donc tout l'arbre ``app`` et on force ce service en tête du chemin.
    cg_dir = os.path.join(ROOT, "services", "mesreunions-web")
    while cg_dir in sys.path:
        sys.path.remove(cg_dir)
    sys.path.insert(0, cg_dir)
    for name in [n for n in sys.modules if n == "app" or n.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.modules.pop("app.meeting_prep", None)

    # pika non plus n'est pas dans l'env minimal — libs.shared.app.queue_helper
    # l'importe inconditionnellement via le __init__.py du package.
    if "pika" not in sys.modules:
        pika_stub = types.ModuleType("pika")
        pika_stub.BlockingConnection = MagicMock()
        pika_stub.ConnectionParameters = MagicMock()
        pika_stub.PlainCredentials = MagicMock()
        pika_stub.exceptions = types.SimpleNamespace(
            AMQPConnectionError=Exception, ChannelClosedByBroker=Exception,
        )
        sys.modules["pika"] = pika_stub

    # qrcode n'est pas nécessairement installé dans l'env de test : on stubbe
    # une API minimale (QRCode + constants.ERROR_CORRECT_M) — les routes
    # qu'on teste n'exercent jamais make_qr_image.
    if "qrcode" not in sys.modules:
        qr_stub = types.ModuleType("qrcode")
        qr_stub.QRCode = MagicMock()
        consts = types.SimpleNamespace(ERROR_CORRECT_M=0)
        qr_stub.constants = consts
        sys.modules["qrcode"] = qr_stub
        sys.modules["qrcode.constants"] = consts

    # Stub heavy import-time side effects of create_app(): init_tables opens a
    # Postgres connection, create_session_factory the same. require_strong_shared_secret
    # validates INTERNAL_API_TOKEN format — we set a strong one above, but we
    # also want to make sure no extra env validation fails the load.
    db_stub = types.ModuleType("libs.shared.app.database")
    db_stub.create_session_factory = lambda *_a, **_kw: MagicMock()
    db_stub.init_tables = MagicMock()
    # with_db_retry est utilisé par sessions/routes.py depuis le commit
    # perf(my-sessions) 1ddf7fb. Stub minimal : exécute la fn sans retry.
    db_stub.with_db_retry = lambda fn, **_kw: fn()
    db_stub.__file__ = "<stub>"  # Survives the _purge_libs_shared_stubs() above.
    sys.modules["libs.shared.app.database"] = db_stub

    # Drop any cached version so each call returns a fresh module.
    sys.modules.pop("mesreunions_web_under_route_test", None)
    spec = importlib.util.spec_from_file_location(
        "mesreunions_web_under_route_test",
        os.path.join(ROOT, "services", "mesreunions-web", "app", "main.py"),
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def cg(monkeypatch):
    """Test client for mesreunions-web, with module-level config knobs set to
    sane defaults so the meeting-prep routes consider themselves configured.

    Each test can further override these via ``monkeypatch.setattr(mod, …)``.
    """
    mod = _load_mesreunions_web()
    # PR3 : les handlers vivent dans app.modules.preparations.routes et
    # importent leurs constantes paresseusement depuis libs.shared.app.config —
    # on patche donc la source pour que les imports lazy voient les valeurs.
    import libs.shared.app.config as _cfg
    for key, value in {
        "DRIVE_BASE_URL": "https://drive.test",
        "OIDC_TOKEN_ENDPOINT": "https://kc.test/token",
        "OIDC_OFFLINE_ACCESS": True,
        "LITELLM_BASE_URL": "https://litellm.test",
        "LITELLM_API_KEY": "sk-test",
        "LLM_MODEL_MEDIUM": "claude-medium",
        "LLM_HTTP_TIMEOUT_SECONDS": 30,
    }.items():
        monkeypatch.setattr(mod, key, value, raising=False)
        monkeypatch.setattr(_cfg, key, value, raising=False)
    # Le versement dans le Drive part dans un fil d'arrière-plan : il déborderait
    # sur le test suivant et y consommerait ses doublures.
    import app.drive_brief_sync as _sync
    monkeypatch.setattr(_sync, "_drive_brief_sync_worker", lambda *a, **kw: None)
    mod.app.config["TESTING"] = True
    client = mod.app.test_client()
    return client, mod


def _login(client, sub="test-user"):
    """Inject a logged-in user into the Flask session so @require_auth passes."""
    with client.session_transaction() as sess:
        sess["user"] = {"sub": sub, "email": "user@test", "preferred_username": "user"}


# ─── POST /api/preparations ────────────────────────────────────────


def test_post_meeting_prep_without_drive_folder_returns_brief(cg):
    """Sans drive_folder : aucun appel DriveClient ; on reçoit un brief dans le JSON."""
    client, mod = cg
    _login(client)

    fake_llm_instance = MagicMock()
    fake_llm_instance.chat_json.return_value = {
        "executive_summary": "Tour de table budget Q3",
        "risks": ["délai"],
    }
    fake_llm_cls = MagicMock(return_value=fake_llm_instance)
    fake_drive_cls = MagicMock()

    # PR3 : le handler vit dans app.modules.preparations.routes. Les
    # symboles externes (DriveClient/LLMClient, fetch_ciphertext, l'API
    # device-token-authority) sont importés depuis leurs modules sources —
    # on patche donc directement les sources.
    with patch.object(mod._meeting_prep, "LLMClient", fake_llm_cls), \
         patch.object(mod._meeting_prep, "DriveClient", fake_drive_cls), \
         patch("libs.shared.app.oidc_refresh_store.fetch_ciphertext") as fc_mock, \
         patch("app.modules.preparations.service.request_internal_preparation_api",
               return_value={"preparation": {"id": "b-1"}}), \
         patch("app.modules.preparations.routes.request_internal_device_api",
               return_value={"audio_files": []}):
        r = client.post("/api/preparations?sync=1", json={
            "subject": "Décider du budget Q3",
            "role": "anime la réunion",
            "expectation": "obtenir un GO",
            "duration_minutes": 60,
            "focus": ["risques"],
            "meeting_type": "general",
        })

    assert r.status_code == 200, r.get_data(as_text=True)
    body = r.get_json()
    assert "brief" in body
    assert body["brief"]["executive_summary"] == "Tour de table budget Q3"
    assert body["meeting_type"] == "general"
    # Aucun appel DriveClient — la branche Drive ne doit pas être exécutée.
    fake_drive_cls.assert_not_called()
    # fetch_ciphertext non plus, puisqu'il n'y a pas de folder.
    fc_mock.assert_not_called()


def test_post_meeting_prep_with_drive_folder_but_no_refresh_token_returns_401(cg):
    """drive_folder fourni mais aucun token chiffré stocké → 401 no_refresh_token."""
    client, mod = cg
    _login(client)

    with patch.object(mod._meeting_prep, "LLMClient", MagicMock()), \
         patch.object(mod._meeting_prep, "DriveClient", MagicMock()) as drive_cls, \
         patch("libs.shared.app.oidc_refresh_store.fetch_ciphertext",
               return_value=None) as fc_mock, \
         patch("app.modules.preparations.service.request_internal_preparation_api",
               return_value={"preparation": {"id": "b-1"}}):
        r = client.post("/api/preparations?sync=1", json={
            "subject": "Sujet",
            "role": "anime",
            "expectation": "GO",
            "duration_minutes": 30,
            "focus": [],
            "meeting_type": "general",
            "drive_folder": "https://drive.test/items/abc-123",
        })

    assert r.status_code == 401, r.get_data(as_text=True)
    body = r.get_json()
    assert body.get("code") == "no_refresh_token"
    fc_mock.assert_called_once()
    # DriveClient ne doit pas avoir été instancié — on est sorti avant.
    drive_cls.assert_not_called()


def test_post_meeting_prep_one_on_one_loads_correct_prompt(cg):
    """meeting_type=one_on_one → load_prompt_template appelé sur le fichier one_on_one.txt."""
    client, mod = cg
    _login(client)

    seen_paths = []

    def _spy_prompt_path_for_type(meeting_type):
        # On laisse l'implémentation réelle déterminer le path, puis on capture.
        path = mod._meeting_prep.PROMPT_FILES_BY_TYPE.get(meeting_type, "general.txt")
        full = os.path.join(mod._meeting_prep.PROMPTS_DIR, path)
        seen_paths.append((meeting_type, full))
        return full

    fake_llm = MagicMock()
    fake_llm.chat_json.return_value = {"summary": "ok"}

    with patch.object(mod._meeting_prep, "prompt_path_for_type", side_effect=_spy_prompt_path_for_type), \
         patch.object(mod._meeting_prep, "load_prompt_template", return_value="{OBJECTIVE} {DURATION_MINUTES} {ROLE_VIEWPOINT} {EXPECTATION} {FOCUS_AREAS} {PREP_DOCS} {PRIOR_MEETINGS}") as load_tpl, \
         patch.object(mod._meeting_prep, "LLMClient", MagicMock(return_value=fake_llm)), \
         patch.object(mod._meeting_prep, "DriveClient", MagicMock()), \
         patch("libs.shared.app.oidc_refresh_store.fetch_ciphertext", return_value=None), \
         patch("app.modules.preparations.service.request_internal_preparation_api",
               return_value={"preparation": {"id": "b-1"}}):
        r = client.post("/api/preparations?sync=1", json={
            "subject": "Point hebdo Alice",
            "role": "manager",
            "expectation": "feedback",
            "duration_minutes": 30,
            "focus": [],
            "meeting_type": "one_on_one",
            "drive_folder": "",   # vide → on n'entre pas dans la branche Drive
        })

    assert r.status_code == 200, r.get_data(as_text=True)
    assert seen_paths and seen_paths[0][0] == "one_on_one"
    # load_prompt_template doit recevoir le chemin one_on_one.txt
    arg_path = load_tpl.call_args.args[0]
    assert arg_path.endswith("one_on_one.txt"), f"Mauvais prompt chargé : {arg_path}"


def test_post_meeting_prep_unknown_meeting_type_falls_back_to_general(cg):
    """meeting_type inconnu (« blah ») : fallback silencieux sur ``general``."""
    client, mod = cg
    _login(client)

    fake_llm = MagicMock()
    fake_llm.chat_json.return_value = {"x": 1}

    with patch.object(mod._meeting_prep, "LLMClient", MagicMock(return_value=fake_llm)), \
         patch.object(mod._meeting_prep, "DriveClient", MagicMock()), \
         patch("libs.shared.app.oidc_refresh_store.fetch_ciphertext", return_value=None), \
         patch("app.modules.preparations.service.request_internal_preparation_api",
               return_value={"preparation": {"id": "b-1"}}):
        r = client.post("/api/preparations?sync=1", json={
            "subject": "Sujet",
            "role": "anime",
            "expectation": "GO",
            "duration_minutes": 30,
            "focus": [],
            "meeting_type": "blah",
            "drive_folder": "",
        })

    assert r.status_code == 200, r.get_data(as_text=True)
    body = r.get_json()
    assert body["meeting_type"] == "general"


def test_post_meeting_prep_persist_failure_returns_502(cg):
    """Échec de persistance DTA : plus d'avalement silencieux → 502 persist_failed.

    Régression 2026-08 : l'exception était catchée sans re-raise, le job
    passait ``done`` sans preparation_id, le front affichait « Brief
    généré. » et supprimait le brouillon → brief + réponses perdus.
    """
    client, mod = cg
    _login(client)

    fake_llm = MagicMock()
    fake_llm.chat_json.return_value = {"summary": "ok"}

    with patch.object(mod._meeting_prep, "LLMClient", MagicMock(return_value=fake_llm)), \
         patch.object(mod._meeting_prep, "DriveClient", MagicMock()), \
         patch("libs.shared.app.oidc_refresh_store.fetch_ciphertext", return_value=None), \
         patch("app.modules.preparations.service.request_internal_preparation_api",
               side_effect=RuntimeError("DTA down")):
        r = client.post("/api/preparations?sync=1", json={
            "subject": "Sujet",
            "role": "anime",
            "expectation": "GO",
            "duration_minutes": 30,
            "focus": [],
            "meeting_type": "general",
            "drive_folder": "",
        })

    assert r.status_code == 502, r.get_data(as_text=True)
    body = r.get_json()
    assert body.get("code") == "persist_failed"
    assert "brouillon" in (body.get("error") or "")


def test_post_meeting_prep_persist_without_id_returns_502(cg):
    """Réponse DTA sans id de préparation : contrat cassé → 502 persist_failed."""
    client, mod = cg
    _login(client)

    fake_llm = MagicMock()
    fake_llm.chat_json.return_value = {"summary": "ok"}

    with patch.object(mod._meeting_prep, "LLMClient", MagicMock(return_value=fake_llm)), \
         patch.object(mod._meeting_prep, "DriveClient", MagicMock()), \
         patch("libs.shared.app.oidc_refresh_store.fetch_ciphertext", return_value=None), \
         patch("app.modules.preparations.service.request_internal_preparation_api",
               return_value={"preparation": {"no_id": True}}):
        r = client.post("/api/preparations?sync=1", json={
            "subject": "Sujet",
            "role": "anime",
            "expectation": "GO",
            "duration_minutes": 30,
            "focus": [],
            "meeting_type": "general",
            "drive_folder": "",
        })

    assert r.status_code == 502, r.get_data(as_text=True)
    assert r.get_json().get("code") == "persist_failed"


def test_post_meeting_prep_success_criteria_reaches_prompt_and_meta(cg):
    """Coaching : chips d'intention + texte libre → prompt LLM et _meta du brief."""
    client, mod = cg
    _login(client)

    fake_llm = MagicMock()
    fake_llm.chat_json.return_value = {"summary": "ok"}

    with patch.object(mod._meeting_prep, "LLMClient", MagicMock(return_value=fake_llm)), \
         patch.object(mod._meeting_prep, "DriveClient", MagicMock()), \
         patch("libs.shared.app.oidc_refresh_store.fetch_ciphertext", return_value=None), \
         patch("app.modules.preparations.service.request_internal_preparation_api",
               return_value={"preparation": {"id": "b-1"}}):
        r = client.post("/api/preparations?sync=1", json={
            "subject": "Arbitrage budget T4",
            "role": "anime",
            "expectation": "GO",
            "duration_minutes": 30,
            "focus": [],
            "meeting_type": "general",
            "drive_folder": "",
            "expected_outcomes": ["decision", "bogus_slug", "decision"],
            "success_criteria": "le budget T4 est arbitré",
        })

    assert r.status_code == 200, r.get_data(as_text=True)
    prompt_sent = fake_llm.chat_json.call_args.kwargs["messages"][0]["content"]
    assert "une décision est prise" in prompt_sent
    assert "le budget T4 est arbitré" in prompt_sent
    body = r.get_json()
    meta = (body["brief"] or {}).get("_meta") or {}
    assert meta.get("success_criteria") == "le budget T4 est arbitré"
    # Slug inconnu filtré, doublon dédupliqué.
    assert meta.get("expected_outcomes") == ["decision"]


def test_post_meeting_prep_inline_source_reaches_prompt_without_drive(cg):
    """Un brief nourri d'un texte collé n'exige aucun jeton Drive.

    Avant, les pré-conditions OIDC/Drive étaient conditionnées à la seule
    présence de `drive_folder` ; une préparation sans Drive qui aurait déclaré
    des sources aurait été refusée en 503 chez un utilisateur sans jeton.
    """
    client, mod = cg
    _login(client)

    fake_llm = MagicMock()
    fake_llm.chat_json.return_value = {"summary": "ok"}
    fake_drive_cls = MagicMock()

    with patch.object(mod._meeting_prep, "LLMClient", MagicMock(return_value=fake_llm)), \
         patch.object(mod._meeting_prep, "DriveClient", fake_drive_cls), \
         patch("libs.shared.app.oidc_refresh_store.fetch_ciphertext") as fc_mock, \
         patch("app.modules.preparations.service.request_internal_preparation_api",
               return_value={"preparation": {"id": "b-1"}}):
        r = client.post("/api/preparations?sync=1", json={
            "subject": "Arbitrage budget",
            "role": "anime",
            "expectation": "GO",
            "duration_minutes": 30,
            "focus": [],
            "meeting_type": "general",
            "sources": [
                {"type": "inline", "title": "Re: budget", "text": "Le plafond est fixé à 12 k€."},
            ],
        })

    assert r.status_code == 200, r.get_data(as_text=True)
    prompt_sent = fake_llm.chat_json.call_args.kwargs["messages"][0]["content"]
    assert "Le plafond est fixé à 12 k€." in prompt_sent
    # Aucun accès Drive n'a été tenté.
    fake_drive_cls.assert_not_called()
    fc_mock.assert_not_called()
    # La sélection est tracée, sans le contenu du message.
    meta = (r.get_json()["brief"] or {}).get("_meta") or {}
    assert meta["sources"][0]["title"] == "Re: budget"
    assert "plafond" not in repr(meta["sources"])


def test_prior_meeting_source_never_bumps_last_viewed(cg):
    """Piocher une réunion comme source ne doit pas la marquer « consultée ».

    `last_viewed_at` alimente le scoring d'auto-link entre audios et
    préparations : le bumper depuis une génération fausserait ce signal.
    """
    client, mod = cg
    _login(client)

    fake_llm = MagicMock()
    fake_llm.chat_json.return_value = {"summary": "ok"}
    calls = []

    def _fake_internal(method, path, **kwargs):
        calls.append((path, kwargs.get("params") or {}))
        if path.endswith("/audio-files"):
            return {"audio_files": [{"key_points_summary": "Budget non tranché."}]}
        return {"preparation": {"content": {"objective_reformulated": "Arbitrer le budget"}}}

    with patch.object(mod._meeting_prep, "LLMClient", MagicMock(return_value=fake_llm)), \
         patch.object(mod._meeting_prep, "DriveClient", MagicMock()), \
         patch("libs.shared.app.oidc_refresh_store.fetch_ciphertext", return_value=None), \
         patch("app.modules.preparations.routes.request_internal_preparation_api",
               side_effect=_fake_internal), \
         patch("app.modules.preparations.service.request_internal_preparation_api",
               return_value={"preparation": {"id": "b-1"}}):
        r = client.post("/api/preparations?sync=1", json={
            "subject": "Suite du comité",
            "role": "anime",
            "expectation": "GO",
            "duration_minutes": 30,
            "focus": [],
            "sources": [{"type": "preparation", "id": "p-1", "label": "Comité de mars",
                         "include": ["brief", "key_points"]}],
        })

    assert r.status_code == 200, r.get_data(as_text=True)
    detail_calls = [(p, params) for p, params in calls if not p.endswith("/audio-files")]
    assert detail_calls, "le brief de la réunion source doit être lu"
    assert all(params.get("track_view") == "false" for _p, params in detail_calls)

    # Et le contenu atterrit dans {PRIOR_MEETINGS}, jusqu'ici jamais alimenté.
    prompt_sent = fake_llm.chat_json.call_args.kwargs["messages"][0]["content"]
    assert "Budget non tranché." in prompt_sent
    assert "Arbitrer le budget" in prompt_sent


def test_folder_chosen_by_browsing_is_persisted_as_drive_folder(cg):
    """Un dossier choisi dans le navigateur vaut un dossier collé.

    La fiche n'affiche son bloc « Sources Drive » que si `drive_folder_id`
    est renseigné, et le versement Drive s'en sert comme dossier cible.
    """
    client, mod = cg
    _login(client)

    fake_llm = MagicMock()
    fake_llm.chat_json.return_value = {"summary": "ok"}
    fake_drive = MagicMock()
    fake_drive.exchange_refresh.return_value = "AT"
    fake_drive.list_children.return_value = []
    persisted = {}

    def _capture(_method, _path, **kwargs):
        persisted.update(kwargs.get("json_body") or {})
        return {"preparation": {"id": "b-1"}}

    with patch.object(mod._meeting_prep, "LLMClient", MagicMock(return_value=fake_llm)), \
         patch.object(mod._meeting_prep, "DriveClient", MagicMock(return_value=fake_drive)), \
         patch("libs.shared.app.oidc_refresh_store.fetch_ciphertext", return_value=b"x"), \
         patch("libs.shared.app.secrets_crypto.decrypt", return_value="RT"), \
         patch("app.modules.preparations.service.request_internal_preparation_api",
               side_effect=_capture):
        r = client.post("/api/preparations?sync=1", json={
            "subject": "Sujet",
            "role": "anime",
            "expectation": "GO",
            "duration_minutes": 30,
            "focus": [],
            "sources": [{"type": "drive_folder", "id": "folder-xyz"}],
        })

    assert r.status_code == 200, r.get_data(as_text=True)
    assert persisted.get("drive_folder_id") == "folder-xyz"


def test_each_drive_source_is_listed_against_its_own_instance(cg):
    """Un dossier choisi sur une instance donnée doit être lu sur celle-ci.

    Sans ce routage par source, un dossier du Drive DINUM serait listé
    contre le Drive par défaut et remonterait « introuvable » sans que la
    cause soit visible.
    """
    client, mod = cg
    _login(client)

    import libs.shared.app.config as _cfg
    routes_map = {"beta.test": "https://beta.test", "dinum.test": "https://dinum.test"}
    with patch.object(_cfg, "DRIVE_HOST_ROUTES", routes_map):
        fake_llm = MagicMock()
        fake_llm.chat_json.return_value = {"summary": "ok"}
        built = []

        def _make_client(**kwargs):
            built.append(kwargs["base_url"])
            inst = MagicMock()
            inst.exchange_refresh.return_value = "AT"
            inst.list_children.return_value = []
            return inst

        with patch.object(mod._meeting_prep, "LLMClient", MagicMock(return_value=fake_llm)), \
             patch.object(mod._meeting_prep, "DriveClient", side_effect=_make_client), \
             patch("libs.shared.app.oidc_refresh_store.fetch_ciphertext", return_value=b"x"), \
             patch("libs.shared.app.secrets_crypto.decrypt", return_value="RT"), \
             patch("app.modules.preparations.service.request_internal_preparation_api",
                   return_value={"preparation": {"id": "b-1"}}):
            r = client.post("/api/preparations?sync=1", json={
                "subject": "Sujet", "role": "anime", "expectation": "GO",
                "duration_minutes": 30, "focus": [],
                "sources": [
                    {"type": "drive_folder", "id": "f-beta", "host": "beta.test"},
                    {"type": "drive_folder", "id": "f-dinum", "host": "dinum.test"},
                ],
            })

    assert r.status_code == 200, r.get_data(as_text=True)
    assert "https://beta.test" in built
    assert "https://dinum.test" in built


def test_post_meeting_prep_rejects_oversized_payload(cg):
    """Garde de taille : la route n'hérite plus des 100 Mo prévus pour l'audio."""
    client, mod = cg
    _login(client)

    huge = "x" * (3 * 1024 * 1024)
    r = client.post(
        "/api/preparations?sync=1",
        data=huge,
        content_type="application/json",
    )
    assert r.status_code == 413


def test_post_meeting_prep_invalid_source_returns_400(cg):
    client, mod = cg
    _login(client)

    r = client.post("/api/preparations?sync=1", json={
        "subject": "Sujet",
        "role": "anime",
        "expectation": "GO",
        "duration_minutes": 30,
        "focus": [],
        "sources": [{"type": "ftp", "id": "x"}],
    })
    assert r.status_code == 400
    assert "Type de source inconnu" in (r.get_json() or {}).get("error", "")


# ─── GET /api/preparations/test-drive ──────────────────────────────


def test_test_drive_without_refresh_token_returns_diagnostic(cg):
    """Sans token stocké : 200 + token_stored=false + error rempli."""
    client, mod = cg
    _login(client)

    with patch("libs.shared.app.oidc_refresh_store.fetch_ciphertext", return_value=None):
        r = client.get("/api/preparations/test-drive")

    assert r.status_code == 200
    body = r.get_json()
    assert body["token_stored"] is False
    assert body["exchange_ok"] is False
    assert body["drive_reachable"] is False
    assert body["error"]  # message non vide


def test_test_drive_full_success_path(cg):
    """Token stocké + exchange OK + Drive 200 : tous les flags True, error None."""
    client, mod = cg
    _login(client)

    fake_drive = MagicMock()
    fake_drive.exchange_refresh.return_value = "access-token-xyz"

    # Le handler fait `import requests as _req` localement puis _req.get(...).
    # On patch le binding sur le module requests dans sys.modules, vu sous
    # le nom utilisé localement.
    # Le handler fait 2 GET : /items/ pour le ping et /users/me/ pour le
    # diagnostic identité. Les 2 doivent renvoyer du JSON sérialisable.
    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.json.return_value = {"id": "stub-user", "email": "stub@local"}

    with patch("libs.shared.app.oidc_refresh_store.fetch_ciphertext", return_value=b"ciphertext"), \
         patch("libs.shared.app.secrets_crypto.decrypt", return_value="refresh-xyz"), \
         patch.object(mod._meeting_prep, "DriveClient", MagicMock(return_value=fake_drive)), \
         patch("requests.get", return_value=fake_resp):
        r = client.get("/api/preparations/test-drive")

    assert r.status_code == 200
    body = r.get_json()
    assert body["token_stored"] is True
    assert body["exchange_ok"] is True
    assert body["drive_reachable"] is True
    assert body["error"] is None


def test_test_drive_exchange_rejected_returns_error(cg):
    """Token présent mais Keycloak refuse → exchange_ok=false + error non-nul."""
    client, mod = cg
    _login(client)

    fake_drive = MagicMock()
    fake_drive.exchange_refresh.side_effect = mod._meeting_prep.DriveAuthError("refresh rejected")

    with patch("libs.shared.app.oidc_refresh_store.fetch_ciphertext", return_value=b"ciphertext"), \
         patch("libs.shared.app.secrets_crypto.decrypt", return_value="refresh-xyz"), \
         patch.object(mod._meeting_prep, "DriveClient", MagicMock(return_value=fake_drive)):
        r = client.get("/api/preparations/test-drive")

    assert r.status_code == 200
    body = r.get_json()
    assert body["token_stored"] is True
    assert body["exchange_ok"] is False
    assert body["drive_reachable"] is False
    assert body["error"]
    assert "refresh" in body["error"].lower() or "refus" in body["error"].lower()
