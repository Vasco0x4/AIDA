import test from 'node:test';
import assert from 'node:assert/strict';
import {
  mergeScopeAlert, parseScopeList, removeScopeAlerts, scopeAlertText, scopeListText,
} from '../scopeAlerts.js';

test('the notice names the tool and the host', () => {
  assert.equal(
    scopeAlertText({ tool: 'nmap', host: '203.0.113.7' }),
    'The agent ran nmap against 203.0.113.7, outside the scope.',
  );
  assert.equal(
    scopeAlertText({ tool: 'http_request', host: 'example.org' }),
    'The agent sent a request to example.org, outside the scope.',
  );
  assert.equal(scopeAlertText({}), 'The agent ran a tool against a host, outside the scope.');
});

test('new alerts go first, once per id', () => {
  const a = { id: 1, host: 'example.org' };
  const b = { id: 2, host: '198.51.100.7' };
  assert.deepEqual(mergeScopeAlert([a], b), [b, a]);
  assert.deepEqual(mergeScopeAlert([b, a], { ...a, tool: 'nuclei' }), [{ ...a, tool: 'nuclei' }, b]);
  assert.deepEqual(mergeScopeAlert([a], null), [a]);
});

test('resolved alerts are removed', () => {
  const list = [{ id: 1 }, { id: 2 }, { id: 3 }];
  assert.deepEqual(removeScopeAlerts(list, [1, 3]), [{ id: 2 }]);
  assert.equal(removeScopeAlerts(list, []), list);
  assert.equal(removeScopeAlerts(list, undefined), list);
});

test('scope lists are edited as text, one entry per line', () => {
  assert.equal(scopeListText(['app.example.com', 'shop.example.org']), 'app.example.com\nshop.example.org');
  assert.equal(scopeListText(null), '');
  assert.deepEqual(
    parseScopeList('app.example.com\n shop.example.org, 203.0.113.0/24\n\n'),
    ['app.example.com', 'shop.example.org', '203.0.113.0/24'],
  );
  assert.deepEqual(parseScopeList(''), []);
});
