// Helpers of the getting-started guide (components/onboarding/GettingStarted.jsx).

// The agent model picked for a new user: the most capable Claude the key
// reaches, else a strong open model that drives agents well.
const PREFERRED = [
  /claude-opus-5[-.]5$/, /claude-opus-5[-.]5/, /claude-opus/, /claude-sonnet/, /claude/,
  /deepseek-v\d/i, /kimi-k\d/i, /glm-\d/i, /qwen3.*coder/i, /qwen3/i,
];
// Never an agent's model: embeddings, speech, images, rerankers.
const NOT_CHAT = /embed|bge-|e5-|whisper|tts|speech|flux|diffusion|sdxl|image|rerank|guard|moderation/i;

export function pickAgentModel(models) {
  const ids = (models || []).map((m) => m && m.id).filter((id) => id && !NOT_CHAT.test(id));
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
