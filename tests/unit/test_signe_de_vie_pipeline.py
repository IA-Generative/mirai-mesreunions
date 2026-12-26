"""Un traitement vivant ne doit jamais passer pour orphelin.

Incident du 2026-12-26 : sur une réunion de 2 h 26, la chaîne LLM dépassait
5 min sans rien écrire en base. Le watchdog relançait tout depuis le début,
cinq fois de suite, et la transcription n'aboutissait jamais.
"""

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


@pytest.fixture
def battements(_puller, monkeypatch):
    recus = []
    monkeypatch.setattr(_puller, "_touch_last_activity", recus.append)
    monkeypatch.setattr(_puller, "_SIGNE_DE_VIE_INTERVALLE_S", 0.02)
    return recus


def _attendre(condition, delai=3.0):
    fin = time.monotonic() + delai
    while not condition() and time.monotonic() < fin:
        time.sleep(0.01)
    assert condition()


def test_une_etape_muette_continue_de_donner_signe_de_vie(_puller, battements):
    with _puller._signe_de_vie("audio-1"):
        _attendre(lambda: len(battements) >= 4)
    assert set(battements) == {"audio-1"}


def test_le_signe_de_vie_cesse_avec_le_traitement(_puller, battements):
    with pytest.raises(RuntimeError):
        with _puller._signe_de_vie("audio-1"):
            raise RuntimeError("panne")
    time.sleep(0.1)
    apres = len(battements)
    time.sleep(0.2)
    assert len(battements) == apres


def test_un_traitement_accroche_finit_par_se_taire(_puller, battements, monkeypatch):
    monkeypatch.setattr(_puller, "_SIGNE_DE_VIE_MAX_S", 0.1)
    with _puller._signe_de_vie("audio-1"):
        time.sleep(0.3)
        apres = len(battements)
        time.sleep(0.2)
        assert len(battements) == apres


def test_le_pipeline_kevent_est_couvert_de_bout_en_bout(_puller, battements, monkeypatch):
    """Le silence peut survenir n'importe où : ici dès la première instruction."""
    def _client_lent():
        _attendre(lambda: len(battements) >= 4)
        return None

    monkeypatch.setattr(_puller, "_build_kevent_client", _client_lent)
    monkeypatch.setattr(_puller, "_set_user_audio_status", lambda *a, **k: None)
    _puller._transcribe_via_kevent("audio-2", "f.mp4", None, {})
    assert set(battements) == {"audio-2"}


def test_l_intervalle_reste_loin_du_seuil_du_watchdog(_puller):
    assert _puller._SIGNE_DE_VIE_INTERVALLE_S * 3 <= 300
