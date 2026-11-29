/**
 * Settings › AI: LLM provider, models, budgets and usage (admin only).
 *
 * The provider API key is write-only: it is sent in updateProvider() and
 * never comes back, not even in part (has_key only says one is saved).
 */
import apiClient from './api';

export async function getLlmSettings() {
  const res = await apiClient.get('/llm/settings');
  return res.data;
}

export async function updateLlmSettings(body) {
  const res = await apiClient.put('/llm/settings', body);
  return res.data;
}

export async function updateProvider(kind, body) {
  const res = await apiClient.put(`/llm/providers/${kind}`, body);
  return res.data;
}

export async function removeProviderKey(kind) {
  const res = await apiClient.delete(`/llm/providers/${kind}/key`);
  return res.data;
}

export async function listProviderModels(kind) {
  const res = await apiClient.get(`/llm/providers/${kind}/models`);
  return res.data.models;
}

export async function testProvider(kind, model) {
  // A streamed message, count_tokens and the model list: give it time.
  const res = await apiClient.post(`/llm/providers/${kind}/test`, model ? { model } : {}, {
    timeout: 180000,
  });
  return res.data;
}

/** Models and budget of one assessment: agent_model, allowed_models, budget_usd, spent_usd… */
export async function getAssessmentPolicy(assessmentId) {
  const res = await apiClient.get(`/llm/assessments/${assessmentId}/policy`);
  return res.data;
}

export async function getUsageSummary() {
  const res = await apiClient.get('/llm/usage/summary');
  return res.data.assessments;
}
