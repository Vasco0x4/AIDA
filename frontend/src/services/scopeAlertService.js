/**
 * Out-of-scope alerts of an assessment (warn only: nothing was blocked).
 */
import apiClient from './api';

const base = (assessmentId) => `/assessments/${assessmentId}/scope-alerts`;

/** Open alerts, newest first. */
export const listScopeAlerts = async (assessmentId) => {
  const response = await apiClient.get(base(assessmentId));
  return response.data;
};

/** Add the alert's host to the assessment's scope (target domains or IP scopes). */
export const addScopeAlertToScope = async (assessmentId, alertId) => {
  const response = await apiClient.post(`${base(assessmentId)}/${alertId}/add-to-scope`);
  return response.data;
};

export const dismissScopeAlert = async (assessmentId, alertId) => {
  const response = await apiClient.post(`${base(assessmentId)}/${alertId}/dismiss`);
  return response.data;
};

export default { listScopeAlerts, addScopeAlertToScope, dismissScopeAlert };
