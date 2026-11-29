/**
 * Approval cards of the agent console: what a command waiting for approval
 * looks like, why it waits, how long is left, and what a decision recorded.
 *
 * The agent's commands go through AIDA's existing approvals (pending_commands,
 * the Commands page, the open/closed/filter command settings): see section 5
 * of the backend ↔ aida-agentd contract.
 *
 * Pure (no React): unit-tested in src/utils/__tests__/agentApproval.test.js.
 */
import { timeOf } from './agentEvents.js';

/** "U+200B". */
export function codePoint(ch) {
  return `U+${ch.codePointAt(0).toString(16).toUpperCase().padStart(4, '0')}`;
}

/**
 * A character that doesn't show, or doesn't show as what bash reads: control
 * characters (a carriage return included), non-breaking and odd-width spaces,
 * zero-width characters, bidi controls, variation selectors, tag characters.
 */
export function isInvisible(cp) {
  return (
    (cp < 0x20 && cp !== 0x09 && cp !== 0x0a)
    || (cp >= 0x7f && cp <= 0x9f)
    || cp === 0xa0 || cp === 0xad || cp === 0x034f || cp === 0x061c
    || cp === 0x115f || cp === 0x1160 || cp === 0x17b4 || cp === 0x17b5 || cp === 0x180e
    || (cp >= 0x2000 && cp <= 0x200f)
    || (cp >= 0x2028 && cp <= 0x202f)
    || (cp >= 0x205f && cp <= 0x206f)
    || cp === 0x3000 || cp === 0x3164 || cp === 0xfeff || cp === 0xffa0
    || (cp >= 0xfe00 && cp <= 0xfe0f)
    || (cp >= 0xfff9 && cp <= 0xfffb)
    || (cp >= 0xe0000 && cp <= 0xe0fff)
  );
}

/**
 * The command as segments to render, so what the card shows is what bash
 * runs: plain text, invisible characters as a visible code point, and other
 * non-ASCII characters (a Cyrillic "а" that looks like "a") flagged.
 *
 * [{type: "text", text} | {type: "invisible", code} | {type: "unusual", text, code}]
 */
export function commandSegments(command) {
  const out = [];
  let plain = '';
  const flush = () => {
    if (plain) out.push({ type: 'text', text: plain });
    plain = '';
  };
  for (const ch of String(command ?? '')) {
    const cp = ch.codePointAt(0);
    if (cp === 0x09 || cp === 0x0a || (cp >= 0x20 && cp <= 0x7e)) {
      plain += ch;
    } else if (isInvisible(cp)) {
      flush();
      out.push({ type: 'invisible', code: codePoint(ch) });
    } else {
      flush();
      out.push({ type: 'unusual', text: ch, code: codePoint(ch) });
    }
  }
  flush();
  return out;
}

/** The distinct code points a careful reader must check, in order. */
export function suspiciousCharacters(command) {
  const seen = new Map();
  for (const s of commandSegments(command)) {
    if (s.type !== 'text' && !seen.has(s.code)) seen.set(s.code, s.type);
  }
  return [...seen.entries()].map(([code, type]) => ({ code, invisible: type === 'invisible' }));
}

/** How long a command is, when that matters (ported from the SaaS kit). */
export function commandShape(command) {
  const cmd = String(command ?? '');
  const lines = cmd.split('\n').length;
  if (lines === 1 && cmd.length <= 200) return null;
  return `${lines} line${lines === 1 ? '' : 's'} · ${cmd.length} characters — read it all before you approve`;
}

/**
 * Why this command waits, for the card:
 *   {kind: "ask_all"} · {kind: "keywords", keywords} · {kind: "closed"} · {kind: "other"}
 */
export function approvalReason({ matchedKeywords, approvalMode, executionMode } = {}) {
  if (approvalMode === 'ask_all') return { kind: 'ask_all', keywords: [] };
  const keywords = (matchedKeywords || []).filter((k) => typeof k === 'string' && k.trim());
  if (keywords.length) return { kind: 'keywords', keywords };
  if (executionMode === 'closed') return { kind: 'closed', keywords: [] };
  return { kind: 'other', keywords: [] };
}

/**
 * Seconds left before the request times out (the agent is then refused), or
 * null when unknown. `timeoutSeconds`: the command's own, else the setting.
 */
export function remainingSeconds(createdAt, timeoutSeconds, nowMs = Date.now()) {
  const t0 = timeOf(createdAt);
  const total = Number(timeoutSeconds);
  if (t0 === null || !Number.isFinite(total) || total <= 0) return null;
  return Math.max(0, Math.ceil((t0 + total * 1000 - nowMs) / 1000));
}

/** "4:05", "0:09". */
export function formatCountdown(seconds) {
  if (seconds === null || seconds === undefined) return '';
  const s = Math.max(0, Math.floor(seconds));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

/**
 * What a decision recorded, in words (after the SaaS approvalVerdict). The
 * routes answer the row as it stands after the call; an "already …" refusal
 * comes back as an error detail.
 *   approve: true for Approve; row: {status, resolved_by, rejection_reason}
 */
export function verdictMessage(approve, row, reasonSent) {
  const status = row?.status;
  const by = row?.resolved_by ? ` by ${row.resolved_by}` : '';
  if (approve && (status === 'approved' || status === 'executed')) {
    return { ok: true, text: 'Approved — relayed to the agent.' };
  }
  if (!approve && status === 'rejected') {
    const sent = (reasonSent || '').trim();
    return { ok: true, text: sent ? 'Denied — the agent gets your reason.' : 'Denied — the agent skips it.' };
  }
  if (status === 'timeout') return { ok: false, text: 'Too late — the request had timed out and the agent was refused.' };
  if (status === 'failed') return { ok: false, text: 'The command failed after approval.' };
  if (status && status !== 'pending') {
    return { ok: false, text: `Already ${status}${by} — your decision was not recorded.` };
  }
  return { ok: false, text: 'Not decided — the request is still pending.' };
}

/** A route error ("Command is already rejected": decided first elsewhere) as a verdict. */
export function verdictFromError(detail) {
  const m = /already (\w+)/i.exec(String(detail || ''));
  if (m) {
    const status = m[1].toLowerCase();
    if (status === 'timeout') return verdictMessage(true, { status });
    return { ok: false, text: `Already ${status} — your decision was not recorded.` };
  }
  return { ok: false, text: detail ? String(detail) : 'That didn’t go through. Try again.' };
}

/**
 * Pair the assessment's pending commands with the calls of the thread that
 * asked for them: tool.check isn't stored in agent_events (contract 4.3), so
 * this is how the card lands under its call. Same command; asked at or after
 * the call (2 s of slack between clocks); a waiting request goes with a call
 * that has no result yet; the closest call wins. Waiting requests are placed
 * first: the live card must not lose its call to an older decided request.
 *
 *   calls:   [{toolUseId, command, at, result}]   (thread order)
 *   pending: [{id, command, created_at, status}]
 * → {byTool: Map(toolUseId → pending), unmatched: [pending]}
 */
export function matchApprovals(calls, pending) {
  const byTool = new Map();
  const unmatched = [];
  const used = new Set();
  const sorted = [...(pending || [])].sort((a, b) => (timeOf(a.created_at) ?? 0) - (timeOf(b.created_at) ?? 0));
  const requests = [...sorted.filter((p) => p.status === 'pending'), ...sorted.filter((p) => p.status !== 'pending')];
  for (const p of requests) {
    const command = String(p.command ?? '').trim();
    const asked = timeOf(p.created_at);
    let best = null;
    for (const c of calls || []) {
      if (!c.toolUseId || used.has(c.toolUseId) || c.command !== command) continue;
      const at = timeOf(c.at);
      if (asked !== null && at !== null && at > asked + 2000) continue;
      if (p.status === 'pending' && c.result) continue;
      if (!best || (at ?? 0) >= (timeOf(best.at) ?? 0)) best = c;
    }
    if (best) {
      used.add(best.toolUseId);
      byTool.set(best.toolUseId, p);
    } else {
      unmatched.push(p);
    }
  }
  return { byTool, unmatched };
}
