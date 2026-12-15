// Helpers of the getting-started guide (components/onboarding/GettingStarted.jsx).

// The agent model picked for a new user: the most capable Claude the key reaches.
const PREFERRED = [/claude-opus-5[-.]5$/, /claude-opus-5[-.]5/, /claude-opus/, /claude-sonnet/, /claude/];

export function pickAgentModel(models) {
  const ids = (models || []).map((m) => m && m.id).filter(Boolean);
  for (const re of PREFERRED) {
    const hit = ids.find((id) => re.test(id));
    if (hit) return hit;
  }
  return ids[0] || null;
}

// Ready for `aida run`: an active provider with a key and an agents model.
export function aiReady(settings) {
  const p = settings?.providers?.find((x) => x.kind === settings.active_provider);
  return !!(p && p.has_key && p.agent_model);
}
