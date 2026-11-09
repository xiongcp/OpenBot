import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const root = new URL('../', import.meta.url);
const status = JSON.parse(readFileSync(new URL('../../docs/project-status.json', root), 'utf8'));
const manifest = JSON.parse(readFileSync(new URL('public/releases.manifest.json', root), 'utf8'));

test('website release manifest identifies the same project as the public status', () => {
  assert.equal(manifest.project, status.project);
});

for (const [locale, language, other] of [['zh', 'zh-CN', 'en'], ['en', 'en', 'zh']]) {
  test(`${locale} landing page has working section links and a language switch`, () => {
    const html = readFileSync(new URL(`src/pages/${locale}/index.html`, root), 'utf8');
    assert.ok(html.includes(`<html lang="${language}">`));
    assert.match(html, /<h1>[^<]+<\/h1>/);
    assert.ok(html.includes(status.license));
    assert.ok(html.includes(status.release_status));
    assert.ok(html.includes(`macOS ${status.primary_platform.minimum_version}+`));
    assert.ok(html.includes(`href="/${other}/"`));
    const sections = new Set([...html.matchAll(/\bid="([^"]+)"/g)].map(m => m[1]));
    const anchors = [...html.matchAll(/href="#([^"]+)"/g)].map(m => m[1]);
    assert.ok(anchors.length > 0);
    for (const anchor of anchors) assert.ok(sections.has(anchor), `Missing #${anchor}`);
  });
}
