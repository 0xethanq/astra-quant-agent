/**
 * Mobile admin layout & Agent Console drawer contract tests.
 *
 * Guards against regressions where:
 * 1. Mobile admin topbar became `position: static` when `#page-actions` was populated
 *    and scrolled out of view.
 * 2. Agent strategy summary / session panels stacked above/below a 100%-height stage
 *    with `scrollIntoView`, double scrollbars, and no close affordance.
 *
 * Run: `node --test tests/mobileAdminLayoutAndAgent.test.mjs`
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';

const SRC = path.resolve(import.meta.dirname, '..', 'src');
const read = (rel) => readFileSync(path.join(SRC, rel), 'utf8');

test('AdminLayout pins topbar outside the scroll container and never resets topbar to position: static', () => {
  const layout = read('layouts/AdminLayout.vue');

  assert.doesNotMatch(
    layout,
    /\.wb-topbar[^{]*\{[^}]*position:\s*static/,
    'AdminLayout must never demote .wb-topbar to position: static on mobile',
  );
  assert.match(layout, /class="wb-body"/, 'AdminLayout must isolate page scrolling inside .wb-body');
  assert.match(layout, /height:\s*100dvh/, '.wb should track dynamic mobile viewport height (100dvh)');
  assert.match(layout, /position:\s*fixed;\s*\n\s*inset:\s*0;/, '.wb must lock viewport to avoid outer document scroll shifting the topbar');

  const topbarIdx = layout.indexOf('<header class="wb-topbar');
  const bodyIdx = layout.indexOf('class="wb-body"');
  assert.ok(topbarIdx > 0 && bodyIdx > topbarIdx, '.wb-topbar must stay outside and above .wb-body');
});

test('PageHeader renders actions inline on mobile while preserving desktop Teleport to #page-actions', () => {
  const header = read('components/admin/PageHeader.vue');

  assert.match(header, /useMediaQuery\(['"]\(max-width:\s*767px\)['"]\)/, 'PageHeader must detect mobile viewport');
  assert.match(header, /isMobile\s*&&/, 'PageHeader must fall back to inline header on mobile');
  assert.match(header, /<Teleport[^>]*\bdefer\b[^>]*to="#page-actions"/, 'Desktop Teleport to #page-actions must remain intact');
});

test('AgentConsolePage renders compact strategy summary and session panels as overlay drawers with modal focus', () => {
  const page = read('views/admin/AgentConsolePage.vue');

  assert.match(page, /useMediaQuery\(['"]\(max-width:\s*1120px\)['"]\)/, 'AgentConsolePage must share 1120px compact breakpoint');
  assert.match(page, /useModalFocus\(\s*sessionsPanelRef/, 'Compact sessions drawer must trap focus and close on Escape');
  assert.match(page, /useModalFocus\(\s*summaryPanelRef/, 'Compact summary drawer must trap focus and close on Escape');
  assert.match(page, /class="ag-drawer-scrim"/, 'Overlay drawers must render backdrop scrim for tap-to-close');
  assert.match(page, /:closable="isCompactAgent"/, 'AgentStrategySidebar must expose close button in compact overlay mode');
  assert.doesNotMatch(
    page,
    /getElementById\(id\)\?\.scrollIntoView/,
    'Compact panel toggle must not yank viewport with scrollIntoView',
  );
  assert.doesNotMatch(
    page,
    /@media\s*\(max-width:\s*1120px\)\s*\{[\s\S]*?\.ag-workspace\s*\{[^}]*overflow:\s*auto/,
    'Compact .ag-workspace must not create an outer scroll container around the chat stage',
  );
});

test('AgentStrategySidebar provides explicit close button and single-layer scroll in drawer mode', () => {
  const sidebar = read('views/admin/agent/AgentStrategySidebar.vue');

  assert.match(sidebar, /closable\?:\s*boolean/, 'AgentStrategySidebar must accept closable prop');
  assert.match(sidebar, /\(e:\s*'close'\):\s*void/, 'AgentStrategySidebar must emit close');
  assert.match(sidebar, /closeSummaryDrawer/, 'Close button must use localized aria-label/title');
  assert.match(sidebar, /overscroll-behavior:\s*contain/, 'Summary scroll area should prevent scroll chaining');
});
