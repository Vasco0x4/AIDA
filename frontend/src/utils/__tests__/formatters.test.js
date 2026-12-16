import test from 'node:test';
import assert from 'node:assert/strict';
import { parseServerDate, timeOf } from '../formatters.js';

test('server timestamps without a zone are UTC', () => {
  assert.equal(parseServerDate('2026-12-14 20:52:00').toISOString(), '2026-12-14T20:52:00.000Z');
  assert.equal(parseServerDate('2026-12-14T20:52:00+01:00').toISOString(), '2026-12-14T19:52:00.000Z');
  assert.equal(parseServerDate('2026-12-14').toISOString(), '2026-12-14T00:00:00.000Z');
});

test('missing or broken values give null', () => {
  assert.equal(parseServerDate(null), null);
  assert.equal(parseServerDate(''), null);
  assert.equal(parseServerDate('not a date'), null);
  assert.equal(timeOf(undefined), null);
  assert.equal(timeOf('2026-12-14T00:00:00Z'), Date.UTC(2026, 11, 14));
});
