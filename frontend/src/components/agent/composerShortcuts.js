/**
 * Shortcuts under the agent console's message box. A click puts the text in
 * the box; nothing is sent until you press Send.
 *
 * "Focus on /api" and "Write up findings" are examples: edit, add or remove
 * entries freely ({label, text}).
 */
export const COMPOSER_SHORTCUTS = [
  {
    label: 'Summarize progress',
    text: 'Summarize your progress so far: what you tested, what you found, and what is left to test.',
  },
  {
    label: 'Focus on /api',
    text: 'Focus on the /api endpoints from now on.',
  },
  {
    label: 'Write up findings',
    text: 'Write up each confirmed finding as an AIDA card, with its proof and a remediation.',
  },
];
