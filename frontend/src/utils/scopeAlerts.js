/**
 * Out-of-scope alerts: the agent's active tools (nmap, sqlmap, scan(),
 * http_request()...) targeted a host outside the assessment's scope.
 * Pure helpers for ScopeAlerts.jsx.
 */

/** "The agent ran nmap against 203.0.113.7, outside the scope." */
export const scopeAlertText = (alert) => {
  const host = alert?.host || 'a host';
  if (alert?.tool === 'http_request') {
    return `The agent sent a request to ${host}, outside the scope.`;
  }
  return `The agent ran ${alert?.tool || 'a tool'} against ${host}, outside the scope.`;
};

/** Add (or refresh) an alert, newest first, one per id. */
export const mergeScopeAlert = (alerts, alert) => {
  if (!alert || alert.id == null) return alerts;
  return [alert, ...alerts.filter((a) => a.id !== alert.id)];
};

/** Drop the alerts that were dismissed or whose host is now in scope. */
export const removeScopeAlerts = (alerts, ids) => {
  const gone = new Set(ids || []);
  return gone.size ? alerts.filter((a) => !gone.has(a.id)) : alerts;
};

/** A scope list (target domains, IP scopes) as editable text: one entry per line. */
export const scopeListText = (value) => (Array.isArray(value) ? value.join('\n') : (value || ''));

/** Edited text back to a scope list: entries on lines or separated by commas. */
export const parseScopeList = (text) => String(text || '')
  .split(/[\n,]+/)
  .map((entry) => entry.trim())
  .filter(Boolean);
