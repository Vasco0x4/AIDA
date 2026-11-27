import { useEffect, useState } from 'react';
import { getSession, isMissingRoute } from '../services/agentService';

/**
 * The agent's status for the assessment page pill: GET /session once, then
 * agent_status (and state events) on the page's assessment WebSocket.
 * `available` is false on a backend without the agent routes.
 */
export function useAgentStatus(assessmentId, subscribe) {
  const [value, setValue] = useState({ available: null, status: null });

  useEffect(() => {
    if (!assessmentId) return undefined;
    let cancelled = false;
    getSession(assessmentId)
      .then((status) => {
        if (!cancelled) setValue({ available: true, status });
      })
      .catch((e) => {
        if (!cancelled) setValue({ available: isMissingRoute(e) ? false : null, status: null });
      });
    return () => {
      cancelled = true;
    };
  }, [assessmentId]);

  useEffect(() => {
    if (!subscribe || !assessmentId) return undefined;
    const ours = (data, message) => {
      const owner = data?.assessment_id ?? message?.assessment_id;
      return owner === undefined || owner === null || Number(owner) === Number(assessmentId);
    };
    const offs = [
      subscribe('agent_status', (data, message) => {
        if (ours(data, message) && data && typeof data === 'object') setValue({ available: true, status: data });
      }),
      subscribe('agent_event', (data, message) => {
        const row = data?.event || data;
        if (!ours(row, message) || row?.type !== 'state' || !row.data?.state) return;
        setValue((prev) => (prev.status?.session && (!row.session_id || row.session_id === prev.status.session.id)
          ? { ...prev, status: { ...prev.status, session: { ...prev.status.session, state: row.data.state } } }
          : prev));
      }),
    ];
    return () => offs.forEach((off) => off());
  }, [subscribe, assessmentId]);

  return value;
}
