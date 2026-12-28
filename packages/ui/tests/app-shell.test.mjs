import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

const sidebarPath = fileURLToPath(
  new URL('../src/components/Sidebar.tsx', import.meta.url),
);

test('the app shell brand is not a heading, so pages keep one h1', () => {
  const source = readFileSync(sidebarPath, 'utf8');
  assert.match(source, /Agentic KG/);
  assert.doesNotMatch(
    source,
    /<h1\b/,
    'the sidebar brand must not be an h1; each page owns its single h1',
  );
});
