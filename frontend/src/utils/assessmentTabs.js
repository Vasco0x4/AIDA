/**
 * The tabs of an assessment page, and which one a link lands on. The tab is
 * in the URL (?tab=); older links point at an anchor (#card-12 from the agent
 * console and the search, #command-history) and open the tab that holds it.
 * Pure: unit-tested in src/utils/__tests__/assessmentTabs.test.js.
 */

export const ASSESSMENT_TABS = [
  { id: 'overview', label: 'Overview' },
  { id: 'findings', label: 'Findings' },
  { id: 'recon', label: 'Recon' },
  { id: 'agents', label: 'Agents' },
  { id: 'commands', label: 'Commands' },
];

const IDS = new Set(ASSESSMENT_TABS.map((t) => t.id));

const ANCHORS = [
  [/^card-/, 'findings'],
  [/^command-history$|^command-/, 'commands'],
  [/^recon/, 'recon'],
  [/^agent|^session-/, 'agents'],
];

/** The tab of `?tab=` when it is one, else the one an anchor (#...) lives in, else Overview. */
export function tabFromLocation(search = '', hash = '') {
  const params = new URLSearchParams(search || '');
  const asked = params.get('tab');
  if (asked && IDS.has(asked)) return asked;
  const anchor = decodeURIComponent(String(hash || '').replace(/^#/, ''));
  if (anchor) {
    for (const [pattern, tab] of ANCHORS) {
      if (pattern.test(anchor)) return tab;
    }
  }
  return 'overview';
}

/** The search string with `tab` set (Overview drops it), other parameters kept. */
export function searchWithTab(search = '', tab = 'overview') {
  const params = new URLSearchParams(search || '');
  if (!tab || tab === 'overview') params.delete('tab');
  else params.set('tab', tab);
  const out = params.toString();
  return out ? `?${out}` : '';
}
