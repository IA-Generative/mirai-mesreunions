// Rendu Markdown de l'interface : mise en forme gardée, contenu actif retiré.
// Lancé par tests/unit/test_markdown_rendu.py (node --test).

import test from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';

const racine = new URL('../../services/mesreunions-web/', import.meta.url);
const { JSDOM } = createRequire(new URL('package.json', racine))('jsdom');
const { window } = new JSDOM('');
globalThis.window = window;
globalThis.document = window.document;
const { markdownVersHtml } = await import(new URL('frontend/lib/markdown.js', racine).href);

function rendre(texte) {
  const boite = window.document.createElement('div');
  boite.innerHTML = markdownVersHtml(texte);
  return boite;
}

test('la mise en forme est conservée', () => {
  const b = rendre('## Titre\n\n- **un**\n- deux\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n[lien](https://exemple.fr)');
  assert.equal(b.querySelector('h2').textContent, 'Titre');
  assert.equal(b.querySelectorAll('li').length, 2);
  assert.equal(b.querySelector('strong').textContent, 'un');
  assert.equal(b.querySelectorAll('td').length, 2);
  assert.equal(b.querySelector('a').getAttribute('href'), 'https://exemple.fr');
});

test('les cases à cocher sont conservées', () => {
  assert.equal(rendre('- [x] fait\n- [ ] à faire').querySelectorAll('input').length, 2);
});

test('le contenu actif est retiré', () => {
  for (const texte of [
    '<img src=x onerror=alert(1)>',
    '<script>alert(1)</script>',
    '<svg><script>alert(1)</script></svg>',
    '<svg onload=alert(1)>',
    '<iframe src="https://exemple.fr"></iframe>',
    '<details open ontoggle=alert(1)>x</details>',
    '[clic](javascript:alert(1))',
    '<a href="java&#10;script:alert(1)">x</a>',
    '<form action="https://exemple.fr"><button>ok</button></form>',
    '<math><mtext><table><mglyph><style><img src=x onerror=alert(1)>',
  ]) {
    const b = rendre(texte);
    assert.equal(b.querySelectorAll('script,iframe,svg,math,img,form,button,style').length, 0, texte);
    for (const el of b.querySelectorAll('*')) {
      for (const a of el.attributes) {
        assert.ok(!a.name.startsWith('on'), `${texte} -> ${a.name}`);
        assert.ok(!/^\s*java\s*script:/i.test(a.value), `${texte} -> ${a.value}`);
      }
    }
  }
});

test('une image distante ne part pas', () => {
  assert.equal(rendre('![x](https://exemple.fr/?d=1)').querySelector('img'), null);
});

test("un contenu ne peut pas viser les clics de l'application", () => {
  const p = rendre('<p id="a" class="b" data-action="c" style="position:fixed">x</p>').querySelector('p');
  assert.equal(p.attributes.length, 0);
});

test('un texte vide ou absent ne casse rien', () => {
  assert.equal(markdownVersHtml(null), '');
});
