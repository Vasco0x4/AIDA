import { useCallback, useEffect, useState } from 'react';
import {
  canLaunchOnHost,
  isHostHelperAvailable,
  launchAidaOnHost,
  launchCommand,
} from '../services/hostHelperService';

/**
 * Opening a terminal on the host through the AIDA helper (tools/helper.py,
 * started by `aida start`): `aida run "<assessment>"` (agent) or
 * `aida --assessment "<assessment>"` (an AI CLI of this machine).
 * `active`: check the helper now (when the menu opens).
 */
export function useHostLaunch(assessmentName, active) {
  // null while checking, then whether the host helper answered.
  const [helperUp, setHelperUp] = useState(null);
  const [launching, setLaunching] = useState(null); // 'agent' | 'cli' | null
  const [result, setResult] = useState(null); // {type: 'success'|'error', mode, text}

  useEffect(() => {
    if (!active) return undefined;
    let cancelled = false;
    setHelperUp(null);
    isHostHelperAvailable().then((up) => {
      if (!cancelled) setHelperUp(up);
    });
    return () => {
      cancelled = true;
    };
  }, [active]);

  const launch = useCallback(async (mode) => {
    setLaunching(mode);
    setResult(null);
    try {
      const data = await launchAidaOnHost(assessmentName, mode);
      setResult(data.success
        ? { type: 'success', mode }
        : { type: 'error', mode, text: data.error || 'Could not open a terminal.' });
    } catch (e) {
      const detail = e.response?.data?.error;
      setResult({
        type: 'error',
        mode,
        text: detail
          ? `Could not open a terminal: ${detail}. Run the command below instead.`
          : 'The AIDA helper did not answer. Run the command below instead.',
      });
      if (!e.response) setHelperUp(false);
    } finally {
      setLaunching(null);
    }
  }, [assessmentName]);

  const launchable = canLaunchOnHost(assessmentName);
  return {
    helperUp,
    launching,
    result,
    launch,
    resetResult: () => setResult(null),
    launchable,
    canOpenTerminal: helperUp === true && launchable,
    agentCommand: launchCommand(assessmentName, 'agent'),
    cliCommand: launchCommand(assessmentName, 'cli'),
  };
}
