"""
Unit tests for the meeting-intelligence orchestration. Each step is
best-effort: the tests confirm that LLM failures map to graceful
fallbacks (None / {} / no exception) rather than aborting the pipeline.
"""

import importlib.util
import os
import sys
import types
from unittest.mock import MagicMock

import pytest


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


# Need to install a stubbed app.llm_client before loading the orchestration.
_REQ = types.ModuleType("requests")
class _RE(Exception): pass
_REQ.RequestException = _RE
_REQ.post = MagicMock()
sys.modules["requests"] = _REQ

# Load llm_client first (gives us the LLMError class hierarchy).
LLM_CLIENT_PATH = os.path.join(ROOT, "services", "dmz-to-internal-bridge", "app", "llm_client.py")
_llm_spec = importlib.util.spec_from_file_location("app.llm_client", LLM_CLIENT_PATH)
LLM_MOD = importlib.util.module_from_spec(_llm_spec)
sys.modules.setdefault("app", types.ModuleType("app"))
sys.modules["app.llm_client"] = LLM_MOD
_llm_spec.loader.exec_module(LLM_MOD)

# Now load meeting_intelligence — its `from app.llm_client import LLMClient, LLMError`
# resolves against the stub above.
MI_PATH = os.path.join(ROOT, "services", "dmz-to-internal-bridge", "app", "meeting_intelligence.py")
SPEC = importlib.util.spec_from_file_location("meeting_intelligence_under_test", MI_PATH)
MI = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MI)


def _llm_returning(content: str = "ok"):
    """Build a mock LLMClient whose chat() returns the given string."""
    fake = MagicMock(spec=LLM_MOD.LLMClient)
    fake.chat.return_value = content
    fake.chat_json.return_value = {}
    return fake


def _llm_raising(exc):
    fake = MagicMock(spec=LLM_MOD.LLMClient)
    fake.chat.side_effect = exc
    fake.chat_json.side_effect = exc
    return fake


# --- prompts loading ------------------------------------------------------

def test_prompts_directory_contains_required_files():
    """The pipeline depends on these prompts being shipped with the image."""
    prompts_dir = os.path.join(ROOT, "services", "dmz-to-internal-bridge", "app", "prompts")
    expected = {
        "speaker_names.txt",
        "oob_cleaning.txt",
        "reformulation.txt",
        "meeting_analysis.txt",
        "absentee_summary.txt",
    }
    actual = set(os.listdir(prompts_dir))
    missing = expected - actual
    assert not missing, f"Missing prompts: {missing}"


def test_prompts_contain_transcript_placeholder():
    """All prompts must use the {TRANSCRIPT} placeholder so the orchestrator can substitute."""
    prompts_dir = os.path.join(ROOT, "services", "dmz-to-internal-bridge", "app", "prompts")
    for name in (
        "speaker_names.txt",
        "oob_cleaning.txt",
        "reformulation.txt",
        "meeting_analysis.txt",
        "absentee_summary.txt",
    ):
        with open(os.path.join(prompts_dir, name), encoding="utf-8") as f:
            content = f.read()
        assert "{TRANSCRIPT}" in content, f"{name} missing the {{TRANSCRIPT}} placeholder"


# --- extract_speaker_names -----------------------------------------------

def test_extract_speaker_names_returns_mapping_on_success():
    fake = MagicMock(spec=LLM_MOD.LLMClient)
    fake.chat_json.return_value = {"SPEAKER_00": "Jean", "SPEAKER_01": "Marie"}
    out = MI.extract_speaker_names("**SPEAKER_00** ...", fake, "model-x")
    assert out == {"SPEAKER_00": "Jean", "SPEAKER_01": "Marie"}


def test_extract_speaker_names_filters_non_speaker_keys():
    fake = MagicMock(spec=LLM_MOD.LLMClient)
    fake.chat_json.return_value = {
        "SPEAKER_00": "Jean",
        "RANDOM_KEY": "noise",
        "SPEAKER_01": "",
    }
    out = MI.extract_speaker_names("xx", fake, "m")
    assert out == {"SPEAKER_00": "Jean"}


def test_extract_speaker_names_filters_self_referential_values():
    """If LLM couldn't determine a name, it's instructed to keep SPEAKER_NN — drop those."""
    fake = MagicMock(spec=LLM_MOD.LLMClient)
    fake.chat_json.return_value = {"SPEAKER_00": "SPEAKER_00", "SPEAKER_01": "Marie"}
    out = MI.extract_speaker_names("xx", fake, "m")
    assert out == {"SPEAKER_01": "Marie"}


def test_extract_speaker_names_returns_empty_on_llm_error():
    fake = _llm_raising(LLM_MOD.LLMTransientError("network"))
    out = MI.extract_speaker_names("xx", fake, "m")
    assert out == {}


def test_extract_speaker_names_returns_empty_on_non_dict_response():
    fake = MagicMock(spec=LLM_MOD.LLMClient)
    fake.chat_json.return_value = ["not a dict"]  # buggy LLM
    out = MI.extract_speaker_names("xx", fake, "m")
    assert out == {}


def test_extract_speaker_names_empty_transcript_skips_llm():
    fake = MagicMock(spec=LLM_MOD.LLMClient)
    out = MI.extract_speaker_names("", fake, "m")
    assert out == {}
    fake.chat_json.assert_not_called()


# --- clean_oob ------------------------------------------------------------

def test_clean_oob_returns_llm_output():
    fake = _llm_returning("texte nettoyé")
    assert MI.clean_oob("xx", fake, "m") == "texte nettoyé"


def test_clean_oob_returns_none_on_llm_error():
    fake = _llm_raising(LLM_MOD.LLMApplicativeError("context too long"))
    assert MI.clean_oob("xx", fake, "m") is None


def test_clean_oob_empty_transcript_returns_none():
    fake = MagicMock(spec=LLM_MOD.LLMClient)
    assert MI.clean_oob("", fake, "m") is None
    fake.chat.assert_not_called()


# --- reformulate ----------------------------------------------------------

def test_reformulate_returns_llm_output():
    fake = _llm_returning("Jean a dit que…")
    assert MI.reformulate("xx", fake, "m") == "Jean a dit que…"


def test_reformulate_returns_none_on_llm_error():
    fake = _llm_raising(LLM_MOD.LLMTransientError("timeout"))
    assert MI.reformulate("xx", fake, "m") is None


# --- analyse_meeting ------------------------------------------------------

def test_analyse_meeting_returns_dict_on_success():
    fake = MagicMock(spec=LLM_MOD.LLMClient)
    fake.chat_json.return_value = {
        "actors": [{"name": "Jean", "role": None}],
        "themes": [],
        "decisions": [],
        "gaps": [],
        "recommendations": [],
    }
    out = MI.analyse_meeting("xx", fake, "m")
    assert out is not None
    assert "actors" in out


def test_analyse_meeting_returns_none_on_invalid_json():
    fake = _llm_raising(LLM_MOD.LLMApplicativeError("invalid json"))
    assert MI.analyse_meeting("xx", fake, "m") is None


def test_analyse_meeting_empty_transcript_returns_none():
    fake = MagicMock(spec=LLM_MOD.LLMClient)
    assert MI.analyse_meeting("", fake, "m") is None
    fake.chat_json.assert_not_called()


# --- serialize_analysis --------------------------------------------------

def test_serialize_analysis_returns_json_string():
    out = MI.serialize_analysis({"actors": [{"name": "Jean"}]})
    import json
    parsed = json.loads(out)
    assert parsed["actors"][0]["name"] == "Jean"


def test_serialize_analysis_none_passthrough():
    assert MI.serialize_analysis(None) is None


# --- summarise_for_absentee ----------------------------------------------

def test_summarise_for_absentee_returns_llm_output():
    fake = _llm_returning("Voici un débrief pour les absents...")
    assert MI.summarise_for_absentee("xx", fake, "m") == "Voici un débrief pour les absents..."


def test_summarise_for_absentee_returns_none_on_llm_error():
    fake = _llm_raising(LLM_MOD.LLMTransientError("timeout"))
    assert MI.summarise_for_absentee("xx", fake, "m") is None


def test_summarise_for_absentee_empty_transcript_returns_none():
    fake = MagicMock(spec=LLM_MOD.LLMClient)
    assert MI.summarise_for_absentee("", fake, "m") is None
    fake.chat.assert_not_called()


def test_summarise_for_absentee_uses_chat_not_chat_json():
    """The absentee debrief is plain prose, not structured JSON — must call chat()."""
    fake = _llm_returning("texte libre")
    MI.summarise_for_absentee("transcript content", fake, "model-medium")
    fake.chat.assert_called_once()
    fake.chat_json.assert_not_called()


def test_summarise_for_absentee_passes_transcript_into_prompt():
    """The prompt template must receive the transcript via {TRANSCRIPT} substitution."""
    fake = _llm_returning("ok")
    MI.summarise_for_absentee("CONTENU UNIQUE 123", fake, "m")
    sent_messages = fake.chat.call_args.args[1] if fake.chat.call_args.args else fake.chat.call_args.kwargs["messages"]
    assert "CONTENU UNIQUE 123" in sent_messages[0]["content"]


# ── Réécriture par morceaux, en parallèle ─────────────────────────────

def _par_barre(texte):
    """Un morceau par « | », chacun finissant par un saut de paragraphe."""
    return [m + "\n\n" for m in texte.split("|")]


class _LLMEnMajuscules:
    """Rend le morceau en majuscules ; les premiers morceaux répondent en dernier."""

    def __init__(self, en_panne=()):
        import threading
        self.verrou = threading.Lock()
        self.en_cours = self.maximum = self.appels = 0
        self.en_panne = en_panne

    def chat(self, model, messages, **kw):
        import re
        import time
        texte = messages[0]["content"]
        n = int(re.search(r"M(\d+)", texte).group(1))
        with self.verrou:
            self.appels += 1
            self.en_cours += 1
            self.maximum = max(self.maximum, self.en_cours)
        try:
            time.sleep(0.05 * (5 - n))
            if n in self.en_panne:
                raise LLM_MOD.LLMTransientError("délai dépassé")
            return texte.replace("mot", "MOT")
        finally:
            with self.verrou:
                self.en_cours -= 1


def _reecrire(monkeypatch, llm, parallele=6, **options):
    monkeypatch.setattr(MI, "_CHUNK_THRESHOLD", 10)
    monkeypatch.setattr(MI, "_PARALLEL", parallele)
    monkeypatch.setattr(MI, "_chunk_text", _par_barre)
    return MI._run_llm_rewrite("M1 mot|M2 mot|M3 mot|M4 mot", llm, "m",
                               "{TRANSCRIPT}", step_name="essai", **options)


def test_reecriture_parallele_garde_l_ordre_du_texte(monkeypatch):
    llm = _LLMEnMajuscules()
    assert _reecrire(monkeypatch, llm) == "M1 MOT\n\nM2 MOT\n\nM3 MOT\n\nM4 MOT"
    assert llm.maximum > 1


def test_un_morceau_en_echec_garde_son_texte_d_origine(monkeypatch):
    out = _reecrire(monkeypatch, _LLMEnMajuscules(en_panne=(3,)))
    assert out == "M1 MOT\n\nM2 MOT\n\nM3 mot\n\nM4 MOT"


def test_tous_les_morceaux_en_echec_rendent_none(monkeypatch):
    assert _reecrire(monkeypatch, _LLMEnMajuscules(en_panne=(1, 2, 3, 4))) is None


def test_le_nombre_de_demandes_simultanees_est_borne(monkeypatch):
    llm = _LLMEnMajuscules()
    _reecrire(monkeypatch, llm, parallele=2)
    assert llm.appels == 4 and llm.maximum <= 2


class _LLMCapricieux:
    """Rate les ``ratages[n]`` premières demandes du morceau n."""

    def __init__(self, ratages, vide=False):
        import threading
        self.verrou, self.vus, self.options = threading.Lock(), {}, []
        self.ratages, self.vide = ratages, vide

    def chat(self, model, messages, **kw):
        import re
        texte = messages[0]["content"]
        n = int(re.search(r"M(\d+)", texte).group(1))
        with self.verrou:
            self.vus[n] = self.vus.get(n, 0) + 1
            self.options.append(kw)
            rate = self.vus[n] <= self.ratages.get(n, 0)
        if rate and self.vide:
            return "  "
        if rate:
            raise LLM_MOD.LLMTransientError("délai dépassé")
        return texte.replace("mot", "MOT")


@pytest.mark.parametrize("vide", [False, True])
def test_seul_le_morceau_rate_est_redemande(monkeypatch, vide):
    llm = _LLMCapricieux({3: 1}, vide=vide)
    assert _reecrire(monkeypatch, llm) == "M1 MOT\n\nM2 MOT\n\nM3 MOT\n\nM4 MOT"
    assert llm.vus == {1: 1, 2: 1, 3: 2, 4: 1}


def test_les_reecritures_se_font_sans_reflexion_et_avec_un_delai_court(monkeypatch):
    llm = _LLMCapricieux({})
    _reecrire(monkeypatch, llm)
    assert all(o == {"sans_reflexion": True, "timeout": 180.0, "nouvel_essai": False}
               for o in llm.options)


def test_un_morceau_redemande_contourne_la_memoire_du_hub(monkeypatch):
    llm = _LLMCapricieux({3: 1})
    _reecrire(monkeypatch, llm)
    assert sorted(o["nouvel_essai"] for o in llm.options) == [False] * 4 + [True]


def test_une_reponse_vide_ne_passe_pas_pour_une_reussite(monkeypatch):
    llm = _LLMCapricieux({n: 9 for n in (1, 2, 3, 4)}, vide=True)
    assert _reecrire(monkeypatch, llm) is None


def test_un_recit_incomplet_est_rejete(monkeypatch):
    monkeypatch.setattr(MI, "_CHUNK_THRESHOLD", 10)
    monkeypatch.setattr(MI, "_chunk_text", _par_barre)
    monkeypatch.setattr(MI, "_load_prompt", lambda nom: "{TRANSCRIPT}")
    assert MI.reformulate("M1 mot|M2 mot", _LLMCapricieux({2: 9}), "m") is None
    assert MI.reformulate("M1 mot|M2 mot", _LLMCapricieux({2: 1}), "m") == "M1 MOT\n\nM2 MOT"
    # Le nettoyage, lui, garde le texte d'origine du morceau manquant.
    assert MI.clean_oob("M1 mot|M2 mot", _LLMCapricieux({2: 9}), "m") == "M1 MOT\n\nM2 mot"


def test_une_cle_refusee_n_est_pas_redemandee(monkeypatch):
    fake = _llm_raising(LLM_MOD.LLMAuthError("401"))
    assert MI.clean_oob("bonjour", fake, "m") is None
    assert fake.chat.call_count == 1


# ── Découpage ─────────────────────────────────────────────────────────

def _reunion(n, mots=30):
    return "\n\n".join(
        f"**Intervenant_{i % 5:02d}** _({i}:00 → {i}:59)_\n> " + " ".join(f"m{i}x{j}" for j in range(mots)) + "."
        for i in range(n)) + "\n"


@pytest.mark.parametrize("texte", [
    _reunion(80), "mot " * 5000, "x" * 9000, "Une phrase. " * 900, "", "court"])
def test_les_morceaux_redonnent_le_texte_sans_repetition(texte):
    morceaux = MI._chunk_text(texte, 1000)
    assert "".join(morceaux) == texte
    assert all(len(m) <= 1000 for m in morceaux)


def test_on_coupe_entre_deux_interventions():
    morceaux = MI._chunk_text(_reunion(80), 1000)
    assert len(morceaux) > 5 and all(m.startswith("**Intervenant_") for m in morceaux)


def test_une_reecriture_a_l_identique_rend_le_texte_d_origine(monkeypatch):
    """Un long monologue coupé en plein bloc doit rester un seul bloc."""
    texte = _reunion(3, mots=6000) + "\n" + _reunion(40)
    fake = MagicMock(spec=LLM_MOD.LLMClient)
    fake.chat.side_effect = lambda m, msgs, **kw: "\n" + msgs[0]["content"].strip() + "\n"
    monkeypatch.setattr(MI, "_load_prompt", lambda nom: "{TRANSCRIPT}")
    assert MI.clean_oob(texte, fake, "m") == texte.strip()
    assert fake.chat.call_count > 5
