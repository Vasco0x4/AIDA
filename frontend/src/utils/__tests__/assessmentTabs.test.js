// Run with: npm test (node --test, no extra dependency).
import { test } from 'node:test';
import assert from 'node:assert/strict';

import { ASSESSMENT_TABS, searchWithTab, tabFromLocation } from '../assessmentTabs.js';

test('the tab of ?tab=, else the one an anchor lives in, else Overview', () => {
  assert.deepEqual(ASSESSMENT_TABS.map((t) => t.id), ['overview', 'findings', 'recon', 'agents', 'commands']);
  assert.equal(tabFromLocation('?tab=agents', ''), 'agents');
  assert.equal(tabFromLocation('?tab=nope', ''), 'overview');
  assert.equal(tabFromLocation('', '#card-12'), 'findings');
  assert.equal(tabFromLocation('', '#command-history'), 'commands');
  assert.equal(tabFromLocation('', '#recon-endpoint'), 'recon');
  assert.equal(tabFromLocation('', '#session-abc'), 'agents');
  assert.equal(tabFromLocation('', '#something-else'), 'overview');
  // An explicit tab wins over the anchor.
  assert.equal(tabFromLocation('?tab=recon', '#card-3'), 'recon');
  assert.equal(tabFromLocation(), 'overview');
});

test('searchWithTab keeps the other parameters, Overview drops the tab', () => {
  assert.equal(searchWithTab('', 'agents'), '?tab=agents');
  assert.equal(searchWithTab('?session=s1', 'agents'), '?session=s1&tab=agents');
  assert.equal(searchWithTab('?tab=agents&session=s1', 'overview'), '?session=s1');
  assert.equal(searchWithTab('?tab=agents', 'overview'), '');
});
