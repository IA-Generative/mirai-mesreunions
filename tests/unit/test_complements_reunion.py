"""Récit complet et résumé pour les absents : après le compte-rendu, sans jamais
le retarder, et repris seuls après une coupure.

MESREUNIONS_TEST_PG_DSN fait tourner ces tests sur une base Postgres jetable.
"""
import importlib.util
import os
import sys
import threading
import uuid
from concurrent.futures import Future
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("sqlalchemy")
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
os.environ.setdefault("INTERNAL_API_TOKEN", "x" * 48)

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.dialects.postgresql import UUID  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from libs.shared.app import models as M  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "complements_sous_test",
    os.path.join(ROOT, "services", "dmz-to-internal-bridge", "app", "complements.py"))
K = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(K)

DSN = os.getenv("MESREUNIONS_TEST_PG_DSN", "").strip()


@pytest.fixture
def fabrique(tmp_path, monkeypatch):
    # D'autres tests posent un faux ``models`` : reprendre le vrai.
    monkeypatch.setitem(sys.modules, "libs.shared.app.models", M)
    monkeypatch.setattr(M.ComplementReunion.__table__.c.audio_id, "type", UUID(as_uuid=True))
    engine = create_engine(DSN or f"sqlite:///{tmp_path}/t.db")
    M.InternalBase.metadata.drop_all(engine)
    for m in (M.UserAudioFile, M.ComplementReunion):
        m.__table__.create(engine)
    yield sessionmaker(bind=engine)
    engine.dispose()


def reunion(fabrique, *travaux, statut="kevent_completed", **kw):
    db = fabrique()
    a = M.UserAudioFile(id=uuid.uuid4(), user_sub="u", original_session_code="L-1",
                        original_filename="r.mp3", stored_filename="r", file_size_bytes=1,
                        transcription_status=statut, cleaned_text="texte nettoyé",
                        last_activity_at=datetime.now(timezone.utc), **kw)
    db.add(a)
    db.flush()
    K.programmer(db, a.id, travaux)
    db.commit()
    ident = a.id
    db.close()
    return ident


def lire(fabrique, ident):
    db = fabrique()
    try:
        a = db.query(M.UserAudioFile).filter(M.UserAudioFile.id == ident).one()
        return a, K.etats(db, ident)
    finally:
        db.close()


def reculer(fabrique, **champs):
    db = fabrique()
    db.query(M.ComplementReunion).update(champs)
    db.commit()
    db.close()


def il_y_a(**kw):
    return datetime.now(timezone.utc) - timedelta(**kw)


def test_le_resume_pour_les_absents_passe_avant_le_recit(fabrique):
    ident = reunion(fabrique, "recit", "absents")
    ordre = []

    def rediger(travail, texte):
        ordre.append((travail, texte))
        return f"<{travail}>"

    while K.traiter_un(fabrique, rediger):
        pass
    assert ordre == [("absents", "texte nettoyé"), ("recit", "texte nettoyé")]
    a, etats = lire(fabrique, ident)
    assert (a.absentee_summary, a.reformulated_text) == ("<absents>", "<recit>")
    assert etats == {} and a.transcription_status == "kevent_completed"


def test_le_recit_laisse_passer_une_reunion_en_traitement(fabrique):
    reunion(fabrique, "recit")
    reunion(fabrique, statut="kevent_processing")
    assert K.traiter_un(fabrique, lambda *a: "x") is False
    # … mais pas indéfiniment.
    reculer(fabrique, demande_le=il_y_a(hours=3))
    assert K.traiter_un(fabrique, lambda *a: "x") is True


def test_un_echec_est_reessaye_puis_signale_sans_toucher_a_la_reunion(fabrique):
    ident = reunion(fabrique, "recit")
    for essai in range(K.ESSAIS_MAX):
        assert K.traiter_un(fabrique, lambda *a: None) is True
        assert K.traiter_un(fabrique, lambda *a: "trop tôt") is False
        reculer(fabrique, pas_avant=il_y_a(seconds=1))
    a, etats = lire(fabrique, ident)
    assert etats == {"recit": "echec"}
    assert a.transcription_status == "kevent_completed" and a.last_error_kind is None
    # La relance repart à neuf.
    db = fabrique()
    K.programmer(db, ident, ["recit"])
    db.commit()
    db.close()
    assert K.traiter_un(fabrique, lambda *a: "récit") is True
    assert lire(fabrique, ident)[0].reformulated_text == "récit"


def test_un_pod_mort_est_remplace_et_un_vivant_ne_l_est_pas(fabrique):
    ident = reunion(fabrique, "recit")
    db = fabrique()
    assert K._prendre(db)["travail"] == "recit"
    assert K._prendre(db) is None
    db.close()
    reculer(fabrique, maj_le=il_y_a(minutes=6))
    assert K.traiter_un(fabrique, lambda *a: "repris") is True
    assert lire(fabrique, ident)[0].reformulated_text == "repris"


def test_un_travail_qui_tue_son_executant_finit_par_s_arreter(fabrique):
    ident = reunion(fabrique, "recit")
    for _ in range(K.ESSAIS_MAX):
        db = fabrique()
        assert K._prendre(db)
        db.close()
        reculer(fabrique, maj_le=il_y_a(minutes=6))
    assert K.traiter_un(fabrique, lambda *a: "x") is False
    assert lire(fabrique, ident)[1] == {"recit": "echec"}


def test_un_recit_perime_par_une_regeneration_est_jete(fabrique):
    ident = reunion(fabrique, "recit")

    def rediger(*a):
        db = fabrique()
        K.programmer(db, ident, ["recit"])   # la réunion vient d'être régénérée
        db.commit()
        db.close()
        return "ancien"

    K.traiter_un(fabrique, rediger)
    a, etats = lire(fabrique, ident)
    assert a.reformulated_text is None and etats == {"recit": "attente"}


def test_une_exception_du_modele_ne_perd_pas_le_travail(fabrique):
    ident = reunion(fabrique, "recit")

    def rediger(*a):
        raise RuntimeError("modèle injoignable")

    assert K.traiter_un(fabrique, rediger) is True
    assert lire(fabrique, ident)[1] == {"recit": "attente"}


def deja_lance(fabrique):
    """Une réunion prête dont le résumé est encore en rédaction."""
    ident, futur = reunion(fabrique), Future()
    db = fabrique()
    reserves = K.programmer(db, ident, ["absents", "recit"], deja_lances={"absents": futur})
    db.commit()
    db.close()
    assert list(reserves) == ["absents"]
    return ident, futur, reserves["absents"]


def test_une_redaction_deja_lancee_est_suivie_et_pas_recommencee(fabrique):
    ident, futur, pris = deja_lance(fabrique)
    demandes = []
    while K.traiter_un(fabrique, lambda travail, texte: demandes.append(travail) or "récit"):
        pass
    assert demandes == ["recit"]
    assert lire(fabrique, ident)[1] == {"absents": "en_cours"}

    fil = K.suivre(fabrique, pris, futur)
    futur.set_result("résumé")
    fil.join(5)
    a, etats = lire(fabrique, ident)
    assert a.absentee_summary == "résumé" and etats == {}


def test_une_redaction_deja_lancee_qui_echoue_est_reprise(fabrique):
    ident, futur, pris = deja_lance(fabrique)
    futur.set_exception(RuntimeError("modèle injoignable"))
    K.suivre(fabrique, pris, futur).join(5)
    assert lire(fabrique, ident)[1]["absents"] == "attente"
    reculer(fabrique, pas_avant=il_y_a(seconds=1))
    while K.traiter_un(fabrique, lambda travail, texte: f"<{travail}>"):
        pass
    assert lire(fabrique, ident)[0].absentee_summary == "<absents>"


def test_une_redaction_lancee_par_un_pod_mort_est_reprise(fabrique):
    ident, _, _ = deja_lance(fabrique)
    reculer(fabrique, maj_le=il_y_a(minutes=6))
    while K.traiter_un(fabrique, lambda travail, texte: f"<{travail}>"):
        pass
    assert lire(fabrique, ident)[0].absentee_summary == "<absents>"


def test_un_resume_lance_avant_une_regeneration_est_jete(fabrique):
    ident, futur, pris = deja_lance(fabrique)
    db = fabrique()
    K.programmer(db, ident, ["absents"])
    db.commit()
    db.close()
    futur.set_result("ancien")
    K.suivre(fabrique, pris, futur).join(5)
    a, etats = lire(fabrique, ident)
    assert a.absentee_summary is None and etats["absents"] == "attente"


@pytest.mark.skipif(not DSN, reason="course réelle : Postgres seulement")
def test_deux_pods_ne_redigent_pas_le_meme_recit(fabrique):
    reunion(fabrique, "recit")
    appels, depart = [], threading.Barrier(4)

    def pod():
        depart.wait()
        K.traiter_un(fabrique, lambda *a: appels.append(1) or "x")

    fils = [threading.Thread(target=pod) for _ in range(4)]
    [f.start() for f in fils]
    [f.join() for f in fils]
    assert len(appels) == 1


@pytest.mark.skipif(not DSN, reason="ON DELETE CASCADE : Postgres seulement")
def test_supprimer_la_reunion_supprime_ses_complements(fabrique):
    ident = reunion(fabrique, "recit")
    db = fabrique()
    db.delete(db.query(M.UserAudioFile).filter(M.UserAudioFile.id == ident).one())
    db.commit()
    assert db.query(M.ComplementReunion).count() == 0
    db.close()
