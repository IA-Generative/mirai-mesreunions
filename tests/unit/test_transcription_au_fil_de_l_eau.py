"""La transcription se lit dès qu'elle existe, sans attendre le compte-rendu.

Avant, tout était enregistré d'un seul coup à la fin : sur une réunion de
2 h 26, le texte prêt en 7 min restait invisible plus d'une heure.
"""

import io
import os
import sys
import time

import pytest

pytest.importorskip("flask")
pytest.importorskip("sqlalchemy")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(scope="module")
def _puller():
    from test_puller_perform_pull import _install_stubs, _load_puller

    _install_stubs()
    return _load_puller()


class _Kevent:
    def transcribe(self, **kw):
        return {"text": "bonjour", "language": "fr",
                "segments": [{"start": 0, "end": 1, "text": "bonjour",
                              "words": [{"word": "bonjour", "start": 0, "end": 1}]}]}

    transcribe_async = transcribe

    def diarize(self, **kw):
        return {"num_speakers": 1, "segments": [{"start": 0, "end": 1, "speaker": "SPEAKER_00"}]}

    diarize_async = diarize


@pytest.fixture
def lancer(_puller, monkeypatch):
    ecrits = []
    panne = {"publication": False}

    def _ecrire(_id, statut, **champs):
        if panne["publication"] and statut == "kevent_processing":
            raise RuntimeError("base indisponible")
        ecrits.append((statut, champs))

    monkeypatch.setattr(_puller, "SessionLocal", None)
    for nom, valeur in {"KEVENT_DIARIZATION_ENABLED": True, "KEVENT_SPEAKER_NAMING_ENABLED": False,
                        "KEVENT_ASYNC_MODE": False, "KEVENT_ASYNC_TIMEOUT_SECONDS": 60,
                        "_GLOSSARY_TERMS": []}.items():
        monkeypatch.setattr(_puller, nom, valeur)
    monkeypatch.setattr(_puller, "_build_kevent_client", lambda: _Kevent())
    monkeypatch.setattr(_puller, "_build_llm_client", lambda: None)
    monkeypatch.setattr(_puller, "_to_diarization_format", lambda b, f, *a, **k: (b, f, "audio/mp4"))
    monkeypatch.setattr(_puller, "merge_to_markdown", lambda *a, **k: "**A** _(0:00 → 0:01)_\n> bonjour")
    monkeypatch.setattr(_puller, "_set_user_audio_status", _ecrire)
    monkeypatch.setattr(_puller, "notify_external_status", lambda *a, **k: None)
    monkeypatch.setattr(_puller, "_maybe_trigger_cr_email_for_audio", lambda *a, **k: None)
    vus = []

    def _chaine(*a, **k):
        vus.append(list(ecrits))
        return {"cleaned_text": "propre"}, "kevent_completed"

    monkeypatch.setattr(_puller, "_run_llm_chain_for_audio", _chaine)

    def _lancer(publication_en_panne=False):
        panne["publication"] = publication_en_panne
        _puller._transcribe_via_kevent("audio-1", "f.mp4", io.BytesIO(b"x"), {})
        return ecrits, vus[0]

    return _lancer


def test_le_texte_est_enregistre_avant_la_chaine_llm(lancer):
    _, avant_llm = lancer()
    publies = [c for statut, c in avant_llm if statut == "kevent_processing"]
    assert publies[0]["transcription_text"] == "bonjour"
    assert "speaker_tagged_text" not in publies[0]
    assert "bonjour" in publies[1]["speaker_tagged_text"]


def test_transcription_et_diarisation_tournent_en_meme_temps(_puller, lancer, monkeypatch):
    """Chacune attend que l'autre ait commencé : l'une après l'autre, ça échoue."""
    import threading

    rendez_vous = threading.Barrier(2, timeout=5)

    class _EnParallele(_Kevent):
        def transcribe(self, **kw):
            rendez_vous.wait()
            return super().transcribe(**kw)

        def diarize(self, **kw):
            rendez_vous.wait()
            return super().diarize(**kw)

    monkeypatch.setattr(_puller, "_build_kevent_client", lambda: _EnParallele())
    ecrits, _ = lancer()
    assert ecrits[-1][0] == "kevent_completed"


def test_diarisation_en_echec_le_texte_reste(_puller, lancer, monkeypatch):
    class _Refus(Exception):
        pass

    class _SansIntervenants(_Kevent):
        def diarize(self, **kw):
            raise _Refus("refusé")

    monkeypatch.setattr(_puller, "KeventApplicativeError", _Refus)
    monkeypatch.setattr(_puller, "KeventAuthError", _Refus)
    monkeypatch.setattr(_puller, "KeventTransientError", TimeoutError)
    monkeypatch.setattr(_puller, "_build_kevent_client", lambda: _SansIntervenants())
    ecrits, _ = lancer()
    assert ecrits[0][1]["transcription_text"] == "bonjour"
    assert ecrits[-1][0] == "kevent_partially_completed"


def test_l_ecriture_finale_n_ecrase_pas_une_correction(lancer):
    ecrits, _ = lancer()
    statut, champs = ecrits[-1]
    assert statut == "kevent_completed"
    assert champs["cleaned_text"] == "propre"
    assert not {"transcription_text", "speaker_tagged_text"} & set(champs)


def test_publication_en_panne_rien_n_est_perdu(lancer):
    ecrits, _ = lancer(publication_en_panne=True)
    assert len(ecrits) == 1
    champs = ecrits[-1][1]
    assert champs["transcription_text"] == "bonjour"
    assert "bonjour" in champs["speaker_tagged_text"]


@pytest.mark.parametrize("statut,age_min,attendu", [
    ("kevent_processing", 1, 409),      # en cours : pas de seconde chaîne
    ("kevent_reprocessing", 1, 409),
    ("kevent_processing", 10, 200),     # muet depuis 10 min : tenu pour mort
    ("kevent_completed", 1, 200),
])
def test_regenerer_est_refuse_pendant_le_traitement(_puller, monkeypatch, statut, age_min, attendu):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import MagicMock

    # Sans ``force`` et déjà traité : 200 « idempotent », sans lancer de chaîne.
    uaf = MagicMock(transcription_status=statut, transcription_text="t",
                    reprocessed_with_meeting_id=None,
                    last_activity_at=datetime.now(timezone.utc) - timedelta(minutes=age_min))
    session = MagicMock()
    session.query.return_value.filter.return_value.first.return_value = uaf
    monkeypatch.setattr(_puller, "SessionLocal", lambda: session)
    monkeypatch.setattr(_puller, "verify_token", lambda: True)
    r = _puller.app.test_client().post("/api/v1/audio/a1/reprocess", json={"user_sub": "u"})
    assert r.status_code == attendu


# ── Le compte-rendu n'attend ni le récit, ni un résumé en retard ─────────

@pytest.fixture
def chaine(_puller, monkeypatch):
    import types
    from unittest.mock import MagicMock

    monkeypatch.setattr(_puller, "complements", types.SimpleNamespace(ABSENTS="absents", RECIT="recit"))
    for nom in ("GLOSSARY_CORRECTION", "FILENAME_SUGGESTION", "OOB_CLEANING"):
        monkeypatch.setattr(_puller, f"KEVENT_{nom}_ENABLED", False)
    for nom in ("REFORMULATION", "MEETING_ANALYSIS", "ABSENTEE_SUMMARY"):
        monkeypatch.setattr(_puller, f"KEVENT_{nom}_ENABLED", True)
    mi = MagicMock()
    mi.analyse_meeting.return_value = {"themes": []}
    mi.serialize_analysis.return_value = "{}"
    mi.summarise_for_absentee.return_value = "résumé"
    monkeypatch.setattr(_puller, "mi", mi)
    return mi, lambda: _puller._run_llm_chain_for_audio("texte", None, llm=object(), glossary_terms=[])


def test_le_recit_est_remis_apres_le_compte_rendu(chaine):
    import threading

    mi, lancer_chaine = chaine
    # Le compte-rendu finit après le résumé.
    resume_fini = threading.Event()
    mi.summarise_for_absentee.side_effect = lambda *a: resume_fini.set() or "résumé"
    mi.analyse_meeting.side_effect = (
        lambda *a, **k: resume_fini.wait(5) and time.sleep(0.2) or {"themes": []})
    updates, statut = lancer_chaine()
    mi.reformulate.assert_not_called()
    assert statut == "kevent_completed" and updates["meeting_analysis_json"] == "{}"
    assert updates["absentee_summary"] == "résumé"
    assert updates["complements"] == ["recit"] and updates["reformulated_text"] is None
    assert "complements_lances" not in updates


def test_un_resume_en_retard_ne_retient_pas_la_reunion(chaine):
    import threading

    mi, lancer_chaine = chaine
    bloque = threading.Event()
    mi.summarise_for_absentee.side_effect = lambda *a: bloque.wait(5) and "résumé"
    try:
        updates, statut = lancer_chaine()
    finally:
        bloque.set()
    assert statut == "kevent_completed"
    assert updates["complements"] == ["absents", "recit"]
    # La rédaction commencée n'est pas perdue : c'est elle qui est suivie.
    assert updates["complements_lances"]["absents"].result(timeout=5) == "résumé"
    mi.summarise_for_absentee.assert_called_once()


def test_un_resume_en_echec_est_a_refaire(chaine):
    import threading

    mi, lancer_chaine = chaine
    tente = threading.Event()

    def _echoue(*a):
        tente.set()
        raise RuntimeError("modèle injoignable")

    mi.summarise_for_absentee.side_effect = _echoue
    mi.analyse_meeting.side_effect = (
        lambda *a, **k: tente.wait(5) and time.sleep(0.2) or {"themes": []})
    updates, statut = lancer_chaine()
    assert statut == "kevent_completed" and updates["absentee_summary"] is None
    assert updates["complements"] == ["absents", "recit"]
    assert "complements_lances" not in updates


def test_la_redaction_lancee_est_confiee_apres_l_enregistrement(_puller, monkeypatch):
    from unittest.mock import MagicMock

    ordre, futur = [], object()
    session = MagicMock()
    session.commit.side_effect = lambda: ordre.append("enregistré")
    suivi = MagicMock()
    suivi.programmer.return_value = {"absents": "réservation"}
    suivi.suivre.side_effect = lambda *a: ordre.append(a[1:])
    monkeypatch.setattr(_puller, "SessionLocal", lambda: session)
    monkeypatch.setattr(_puller, "complements", suivi)
    _puller._set_user_audio_status("a1", "kevent_completed", complements=["absents", "recit"],
                                   complements_lances={"absents": futur})
    assert ordre == ["enregistré", ("réservation", futur)]
