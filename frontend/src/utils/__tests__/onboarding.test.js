import test from 'node:test';
import assert from 'node:assert/strict';
import { aiReady, pickAgentModel } from '../onboarding.js';

const m = (...ids) => ids.map((id) => ({ id, display_name: id }));

test('picks the most capable Claude the key reaches', () => {
  assert.equal(pickAgentModel(m('claude-haiku-5-5', 'claude-opus-5-5', 'claude-sonnet-5-5')), 'claude-opus-5-5');
  assert.equal(pickAgentModel(m('anthropic/claude-sonnet-5.5', 'anthropic/claude-opus-5.5')), 'anthropic/claude-opus-5.5');
  assert.equal(pickAgentModel(m('claude-haiku-5-5', 'claude-sonnet-5')), 'claude-sonnet-5');
});

test('without Claude: a strong open model, never an embedding or image model', () => {
  assert.equal(pickAgentModel(m('BAAI/bge-m3', 'black-forest-labs/FLUX-2', 'deepseek-ai/DeepSeek-V4.1-Flash', 'Qwen/Qwen3-235B')),
    'deepseek-ai/DeepSeek-V4.1-Flash');
  assert.equal(pickAgentModel(m('BAAI/bge-m3', 'zai-org/GLM-5', 'meta-llama/Llama-4')), 'zai-org/GLM-5');
});

test('falls back to the first chat model, or none', () => {
  assert.equal(pickAgentModel(m('BAAI/bge-m3', 'meta-llama/Llama-4', 'mistralai/Mistral-Large')), 'meta-llama/Llama-4');
  assert.equal(pickAgentModel(m('BAAI/bge-m3', 'openai/whisper-large')), null);
  assert.equal(pickAgentModel([]), null);
  assert.equal(pickAgentModel(undefined), null);
});

test('ready only with an active provider, its key and an agents model', () => {
  const p = (over) => ({ kind: 'anthropic', has_key: true, agent_model: 'claude-opus-5-5', ...over });
  assert.equal(aiReady({ active_provider: 'anthropic', providers: [p()] }), true);
  assert.equal(aiReady({ active_provider: null, providers: [p()] }), false);
  assert.equal(aiReady({ active_provider: 'anthropic', providers: [p({ has_key: false })] }), false);
  assert.equal(aiReady({ active_provider: 'anthropic', providers: [p({ agent_model: null })] }), false);
  assert.equal(aiReady(null), false);
});
