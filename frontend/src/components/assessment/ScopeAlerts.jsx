import { useCallback, useEffect, useState } from 'react';
import PropTypes from 'prop-types';
import { AlertTriangle } from '../icons';
import { addScopeAlertToScope, dismissScopeAlert, listScopeAlerts } from '../../services/scopeAlertService';
import { mergeScopeAlert, removeScopeAlerts, scopeAlertText } from '../../utils/scopeAlerts';

const SHOWN = 3;

/**
 * Out-of-scope notices of one assessment: the agent's active tools targeted a
 * host outside the scope. Warn only (nothing was blocked): Add to scope or
 * Dismiss. One notice per host; nothing shows when there is none.
 */
const ScopeAlerts = ({ assessmentId, subscribe }) => {
  const [alerts, setAlerts] = useState([]);
  const [busy, setBusy] = useState(null);
  const [error, setError] = useState(null);
  const [expanded, setExpanded] = useState(false);

  useEffect(() => {
    let cancelled = false;
    setAlerts([]);
    listScopeAlerts(assessmentId)
      .then((data) => { if (!cancelled) setAlerts(Array.isArray(data) ? data : []); })
      .catch(() => { /* no alerts shown: the page works without them */ });
    return () => { cancelled = true; };
  }, [assessmentId]);

  useEffect(() => {
    if (!subscribe) return undefined;
    const offNew = subscribe('scope_alert', (data) => {
      if (String(data?.alert?.assessment_id) === String(assessmentId)) {
        setAlerts((prev) => mergeScopeAlert(prev, data.alert));
      }
    });
    const offResolved = subscribe('scope_alert_resolved', (data) => {
      setAlerts((prev) => removeScopeAlerts(prev, data?.alert_ids));
    });
    return () => { offNew(); offResolved(); };
  }, [assessmentId, subscribe]);

  const resolve = useCallback(async (alert, action) => {
    setBusy(alert.id);
    setError(null);
    try {
      const result = action === 'add'
        ? await addScopeAlertToScope(assessmentId, alert.id)
        : await dismissScopeAlert(assessmentId, alert.id);
      setAlerts((prev) => removeScopeAlerts(prev, result?.resolved || [alert.id]));
    } catch (err) {
      setError(err?.response?.data?.detail || 'Could not update the alert. Try again.');
    } finally {
      setBusy(null);
    }
  }, [assessmentId]);

  if (alerts.length === 0) return null;
  const shown = expanded ? alerts : alerts.slice(0, SHOWN);
  const hidden = alerts.length - shown.length;

  return (
    <div className="rounded-md border border-amber-200 dark:border-amber-800/60 bg-amber-50 dark:bg-amber-900/20 divide-y divide-amber-200/70 dark:divide-amber-800/40">
      {shown.map((alert) => (
        <div key={alert.id} className="flex flex-wrap items-center gap-2 px-3 py-2 text-sm">
          <AlertTriangle className="w-4 h-4 shrink-0 text-amber-500" />
          <span
            className="flex-1 min-w-0 truncate text-amber-900 dark:text-amber-100"
            title={alert.command || undefined}
          >
            {scopeAlertText(alert)}
          </span>
          <button
            onClick={() => resolve(alert, 'add')}
            disabled={busy === alert.id}
            className="px-2.5 py-1 text-xs font-medium text-white bg-cyan-500 hover:bg-cyan-600 disabled:opacity-50 rounded transition-colors"
            title={`Add ${alert.host} to this assessment's scope`}
          >
            Add to scope
          </button>
          <button
            onClick={() => resolve(alert, 'dismiss')}
            disabled={busy === alert.id}
            className="px-2.5 py-1 text-xs font-medium text-neutral-600 dark:text-neutral-300 hover:bg-amber-100 dark:hover:bg-amber-900/40 disabled:opacity-50 rounded transition-colors"
          >
            Dismiss
          </button>
        </div>
      ))}
      {(hidden > 0 || error) && (
        <div className="flex items-center justify-between gap-2 px-3 py-1.5 text-xs">
          <span className="text-red-600 dark:text-red-400">{error}</span>
          {hidden > 0 && (
            <button
              onClick={() => setExpanded(true)}
              className="text-amber-700 dark:text-amber-300 hover:underline"
            >
              +{hidden} more
            </button>
          )}
        </div>
      )}
    </div>
  );
};

ScopeAlerts.propTypes = {
  assessmentId: PropTypes.oneOfType([PropTypes.string, PropTypes.number]).isRequired,
  subscribe: PropTypes.func,
};

export default ScopeAlerts;
