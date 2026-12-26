"""Le hook local refuse les titres que la CI refuserait."""
import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "verifie_titre_commit.py"
_spec = importlib.util.spec_from_file_location("verifie_titre_commit", SCRIPT)
module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(module)


@pytest.mark.parametrize("titre", [
    "fix(web): corriger le rendu",
    "feat!: changer le contrat",
    "Merge pull request #12 from x/y",
    "fix(web): " + "é" * 90,
])
def test_titre_accepte(titre):
    assert module.defauts(titre) == []


@pytest.mark.parametrize("titre", [
    "R1 : un titre libre",
    "fix(web):sans espace",
    "fix(web): " + "é" * 91,
    "fix(web): un point final.",
])
def test_titre_refuse(titre):
    assert module.defauts(titre)
