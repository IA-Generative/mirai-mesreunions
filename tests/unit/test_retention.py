"""Conservation : audio 3 mois, transcription 3 ans, suppression utilisateur complète."""
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

pytest.importorskip("sqlalchemy")
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
for path in (ROOT, os.path.join(ROOT, "services", "mesreunions-web")):
    if path not in sys.path:
        sys.path.insert(0, path)
os.environ.setdefault("INTERNAL_API_TOKEN", "x" * 48)

import requests  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.dialects.postgresql import UUID  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from libs.shared.app import retention  # noqa: E402
from libs.shared.app.models import (  # noqa: E402
    ExternalBase, InternalBase, Meeting, SessionStatus, TranscriptionEvent, UploadedFile, UploadSession, UserAudioFile,
)
import app.modules.sessions.service as svc  # noqa: E402

NOW = datetime.now(timezone.utc)
USER = "user-a"


def ago(days):
    return NOW - timedelta(days=days)


# Une base Postgres jetable peut remplacer SQLite (cf. test_meeting_search.py).
DSN = os.getenv("MESREUNIONS_TEST_PG_DSN", "").strip() or "sqlite:///:memory:"


@pytest.fixture
def db(monkeypatch):
    # Sous SQLite ces deux liens sont du texte, qu'on ne peut pas comparer à
    # une clé UUID ; en production ce sont des UUID.
    for column in (Meeting.__table__.c.user_audio_file_id, UserAudioFile.__table__.c.meeting_id):
        monkeypatch.setattr(column, "type", UUID(as_uuid=True))
    engine = create_engine(DSN)
    InternalBase.metadata.drop_all(engine)
    ExternalBase.metadata.drop_all(engine)
    for model in (UserAudioFile, Meeting, TranscriptionEvent, UploadSession, UploadedFile):
        model.__table__.create(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()
    engine.dispose()


def uaf(db, name, days, **kw):
    row = UserAudioFile(
        id=uuid.uuid4(), user_sub=kw.pop("user_sub", USER), original_session_code="L-1",
        original_filename=name, stored_filename=kw.pop("stored_filename", f"{USER}/L-1/{name}"),
        file_size_bytes=1, transcription_text="texte", created_at=ago(days), **kw)
    db.add(row)
    db.commit()
    return row


def upload(db, name, days=1, trashed=None, user=USER, session_trashed=None):
    sess = UploadSession(
        id=uuid.uuid4(), user_sub=user, simple_code=uuid.uuid4().hex[:8], qr_token=uuid.uuid4().hex,
        status=SessionStatus.ACTIVE, expires_at=NOW, created_at=ago(days),
        trashed_at=ago(session_trashed) if session_trashed else None)
    row = UploadedFile(
        id=uuid.uuid4(), session_id=sess.id, original_filename=name, stored_filename=f"src-{name}",
        transcoded_filename=f"{name}.mp4", file_size_bytes=1, created_at=ago(days),
        trashed_at=ago(trashed) if trashed else None)
    db.add_all([sess, row])
    db.commit()
    return row


def names(db, model):
    db.expire_all()
    return {row.original_filename for row in db.query(model)}


def test_durees_decidees():
    assert (retention.AUDIO_RETENTION_DAYS, retention.TRANSCRIPTION_RETENTION_DAYS) == (90, 1095)


def test_interne_l_audio_part_a_90_jours_la_transcription_a_3_ans(db):
    for name, days in (("neuf", 89), ("ancien", 91), ("limite", 1094), ("perime", 1096)):
        uaf(db, name, days)
    deleted = []
    stats = retention.purge_internal_audio_files(db, deleted.append)
    db.commit()
    assert {key.rsplit("/", 1)[1] for key in deleted} == {"ancien", "limite", "perime"}
    assert names(db, UserAudioFile) == {"neuf", "ancien", "limite"}
    assert {r.transcription_text for r in db.query(UserAudioFile)} == {"texte"}
    assert stats == {"audio": 3, "rows": 1, "s3_failed": 0}


def test_interne_un_transcript_sans_audio_est_garde(db):
    uaf(db, "youtube", 200, stored_filename=None, source_type="youtube_subtitle")
    delete = MagicMock()
    retention.purge_internal_audio_files(db, delete)
    delete.assert_not_called()
    assert names(db, UserAudioFile) == {"youtube"}


def test_interne_un_echec_s3_est_compte_et_ne_bloque_rien(db):
    uaf(db, "ancien", 100)
    uaf(db, "perime", 1100)
    stats = retention.purge_internal_audio_files(db, MagicMock(side_effect=OSError("refus")))
    db.commit()
    assert stats["s3_failed"] == 2
    assert names(db, UserAudioFile) == {"ancien"}


def test_externe_la_ligne_survit_a_la_copie_de_transit(db):
    for name, days in (("neuf", 29), ("ancien", 31), ("perime", 1096)):
        upload(db, name, days)
    source, processed = [], []
    retention.purge_external_uploads(db, source.append, processed.append)
    db.commit()
    assert set(source) == {"src-ancien", "src-perime"}
    assert set(processed) == {"ancien.mp4", "perime.mp4"}
    assert names(db, UploadedFile) == {"neuf", "ancien"}


# ── Suppression demandée par l'utilisateur ──────────────────────────────

def meeting(db, **kw):
    row = Meeting(id=uuid.uuid4(), user_sub=USER, title="r", **kw)
    db.add(row)
    db.commit()
    return row


def test_import_supprime_avec_sa_transcription(db):
    row = uaf(db, "mcr", 5, origin="mcr_import", stored_filename="MCRIMP_1.m4a")
    m = meeting(db, user_audio_file_id=row.id)
    assert retention.delete_import_transcriptions(db, m) == ["MCRIMP_1.m4a"]
    db.commit()
    assert names(db, UserAudioFile) == set() and db.query(Meeting).count() == 0


def test_import_encore_utilise_par_une_autre_reunion_est_garde(db):
    row = uaf(db, "yt", 5, source_type="youtube_subtitle", stored_filename=None)
    ancienne = meeting(db, user_audio_file_id=row.id)
    meeting(db, user_audio_file_id=row.id)
    assert retention.delete_import_transcriptions(db, ancienne) == []
    db.commit()
    assert names(db, UserAudioFile) == {"yt"} and db.query(Meeting).count() == 1


def test_reunion_d_un_upload_ne_supprime_pas_la_transcription(db):
    row = uaf(db, "upload", 5)
    m = meeting(db, user_audio_file_id=row.id)
    assert retention.delete_import_transcriptions(db, m) == []
    db.commit()
    assert names(db, UserAudioFile) == {"upload"}


def test_import_d_un_autre_utilisateur_n_est_jamais_touche(db):
    row = uaf(db, "autre", 5, origin="mcr_import", user_sub="user-b")
    m = meeting(db, user_audio_file_id=row.id)
    retention.delete_import_transcriptions(db, m)
    db.commit()
    assert names(db, UserAudioFile) == {"autre"}


@pytest.fixture
def web(monkeypatch):
    calls = []

    def internal(method, path, *, json_body=None, **_):
        calls.append((method, path, json_body))
        if path.endswith("by-session") and web_state["status"]:
            raise requests.HTTPError(response=MagicMock(status_code=web_state["status"]))
        return {}

    web_state = {"status": None}
    monkeypatch.setattr(svc, "request_internal_device_api", internal)
    monkeypatch.setattr(svc, "delete_object", MagicMock())
    for name in ("get_s3_upload_cfg", "get_s3_processed_cfg", "get_s3_internal_cfg"):
        monkeypatch.setattr(svc, name, lambda name=name: name)
    return web_state, calls


def deletions(calls):
    return [body for method, path, body in calls if path.endswith("by-session")]


def test_corbeille_echue_supprime_la_transcription_du_bon_fichier(db, web):
    upload(db, "vieux", trashed=31)
    upload(db, "recent", trashed=29)
    svc.purge_expired_trash(db, USER)
    assert [d["transcoded_filename"] for d in deletions(web[1])] == ["vieux.mp4"]
    assert names(db, UploadedFile) == {"recent"}


def test_corbeille_l_echec_interne_garde_la_ligne_pour_un_nouvel_essai(db, web):
    upload(db, "vieux", trashed=31)
    upload(db, "session", session_trashed=31)
    web[0]["status"] = 503
    svc.purge_expired_trash(db, USER)
    assert names(db, UploadedFile) == {"vieux", "session"}
    web[0]["status"] = 404  # déjà partie en interne : rien à retenir
    svc.purge_expired_trash(db, USER)
    assert names(db, UploadedFile) == set()
    assert db.query(UploadSession).count() == 1


def test_corbeille_un_audio_non_efface_ne_retient_pas_la_transcription(db, web, monkeypatch):
    monkeypatch.setattr(svc, "delete_object", MagicMock(side_effect=OSError("refus")))
    upload(db, "vieux", trashed=31)
    svc.purge_expired_trash(db, USER)
    assert names(db, UploadedFile) == set() and len(deletions(web[1])) == 1


def test_corbeille_couvre_les_utilisateurs_qui_ne_reviennent_pas(db, web):
    upload(db, "a", trashed=31, user="absent")
    upload(db, "b", session_trashed=31, user="absent")
    upload(db, "c", trashed=2, user="present")
    assert svc.expired_trash_owners(db) == ["absent"]


def test_liste_une_vieille_reunion_reste_visible_sans_son_audio(db, web, monkeypatch):
    """Passe par la vraie route : 1 jour, 40 jours (transit parti), 100 jours (audio parti)."""
    import app.modules.sessions.routes as routes
    from flask import Flask
    from libs.shared.app.models import UploadStatus

    for name, days in (("j1", 1), ("j40", 40), ("j100", 100)):
        upload(db, name, days).status = UploadStatus.TRANSFERRED
    db.commit()
    probed = []
    monkeypatch.setattr(routes, "object_exists", lambda cfg, key: probed.append(key) or True)
    monkeypatch.setattr(routes, "session_scope", lambda: db)
    monkeypatch.setattr(routes, "get_current_user", lambda: {"sub": USER})
    monkeypatch.setattr(routes, "_PURGE_TRASH_PROBABILITY", 0)
    monkeypatch.setattr(routes, "_request_internal_ingester_api", lambda *a, **k: {"items": []})
    # Un téléphone associé : la route a sa propre variable « retention ».
    monkeypatch.setattr(routes, "request_internal_device_api", lambda *a, **k: [
        {"qr_token": "q", "status": "active", "retention_expires_at": NOW.isoformat()}])
    with Flask(__name__).test_request_context():
        listed = {
            u["original_filename"]: (u["source_available"], u["transcoded_available"], u["transferred_available"])
            for s in routes.api_my_sessions.__wrapped__().get_json() for u in s["uploads"]
        }
    assert listed == {
        "j1": (True, True, True), "j40": (False, False, True), "j100": (False, False, False),
    }
    assert len(probed) == 2
