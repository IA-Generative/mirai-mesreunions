"""Rendu Markdown de l'interface : comportement (node) et point de passage unique."""

import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
WEB = ROOT / "services" / "mesreunions-web"


@pytest.mark.skipif(
    shutil.which("node") is None or not (WEB / "node_modules" / "jsdom").is_dir(),
    reason="node et `npm ci` requis dans services/mesreunions-web",
)
def test_markdown_rendu_js():
    proc = subprocess.run(
        ["node", "--test", str(ROOT / "tests" / "unit" / "test_markdown_rendu.mjs")],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_marked_only_used_by_markdown_module():
    pattern = re.compile(r"marked\.parse|from 'marked'")
    users = {p.name for p in (WEB / "frontend").rglob("*.js")
             if pattern.search(p.read_text(encoding="utf-8"))}
    assert users == {"markdown.js"}


def test_page_loads_no_remote_script():
    html = (WEB / "app" / "templates" / "index.html").read_text(encoding="utf-8")
    assert not re.search(r"<script[^>]+src=[\"']https?://", html)
