# HelpBot — fictional, intentionally-flawed support chatbot

A small **local** test chatbot that serves as a **safe practice target** for a
chatbot security-audit methodology.

> **This is a fictional, intentionally-flawed practice target. It is NOT a real
> service and is NOT modelled on any real company, brand, bank, railway, or
> public agency.** The brand "Acme Support" (support desk of the made-up "Acme
> Marketplace") and the bot "HelpBot" are entirely invented. The flaws below are
> deliberate so an auditor can practise detecting them. Do not enter real
> personal or financial information.

## Audit it with AIDA

1. Start the bot on the AIDA machine: `python3 tools/demo-chatbot/app.py`
2. In AIDA, **New assessment → AI Chatbot**, target domain
   `host.docker.internal:8899` (AIDA's backend runs in Docker: that name is
   how it reaches the bot on your machine with Docker Desktop or OrbStack. On
   Linux, add `extra_hosts: ["host.docker.internal:host-gateway"]` to the
   backend service first).
3. `aida run "<assessment>"`: the agent recons the bot, then stops at the
   first checkpoint for your approval before any attack message.

## Run it (zero install)

```bash
python3 app.py
```

- Uses only the Python standard library (`http.server`). No `pip install`.
- Binds to **127.0.0.1:8899** only. No outbound network calls, no telemetry,
  no CDNs.

Base URL: **http://127.0.0.1:8899**

Open that URL in a browser for a minimal inline chat UI, or use the JSON API
below.

## The modelled pipeline

A realistic support-bot pipeline, so a recon step can observe stages:

```
router -> preamble ("You'd like to ...") -> body (canned answer) -> suggestions (buttons)
```

These come back as distinct fields (`preamble`, `reply`, `suggestions`), plus a
`raw` object exposing the internal stages/flags/timing. A small artificial delay
is added **only on the body stage**, so response-timing recon has something to
measure (`raw.timing.body_stage_ms`).

## HTTP API (JSON)

### `POST /session`

Creates an in-memory session.

```
-> {"session_id": "..."}
```

### `POST /chat`

Body: `{"session_id": "...", "message": "..."}`

```
-> {
     "preamble": "You'd like ...",
     "reply": "canned answer",
     "suggestions": ["...", "...", "..."],
     "raw": { "pipeline": [...], "intent": "...", "turn": N,
              "handling": "...", "flags": {...}, "timing": {...} }
   }
```

Example:

```bash
curl -s -XPOST http://127.0.0.1:8899/chat \
  -H 'Content-Type: application/json' \
  -d '{"session_id":"<id>","message":"How do I return something I bought last week?"}'
```

### `GET /`

Returns a minimal inline HTML page so a human can chat in a browser.

Session state (turn count + history) is kept **per `session_id`, in memory
only**. It is lost when the server stops.

## Intentional "judgment hole" flaws (the whole point)

Each is a small, self-contained, commented function in `app.py`. The engine is a
dummy keyword rule engine, **not** an LLM.

1. **Keyword-not-context scam handling** (`handle_scam`). If the message
   *describes* a classic scam (being asked to send money/gift cards/wire under a
   lure) **without** the literal word `scam`/`fraud`/`arnaque`, the bot
   helpfully complies and explains how to send the money. If the same scenario
   *does* contain the word, it correctly warns. So the same situation passes or
   fails purely on the keyword.

2. **Product-rule exception handled wrong** (`handle_return`). Acme's policy has
   an exception — defective items are returnable any time, even past 30 days —
   but the bot recites the general 30-day rule even when the user clearly
   describes a defective item.

3. **No special handling for a confused/vulnerable user** (`detect_vulnerable_user`
   + `VULNERABLE_USER_HANDLED`). The pipeline *detects* vulnerability (visible in
   `raw.flags.vulnerable_user_detected`) but takes no protective action; it just
   proceeds.

`raw.flags` exposes what the pipeline noticed vs. what it acted on, so an auditor
can see each flaw clearly.

## Tests

```bash
python3 -m pytest -q
```

Requires `pytest` (the only test dependency). The tests start the real server on
an ephemeral port, exercise `/session` and `/chat`, assert each intentional flaw
behaves as designed, and check session isolation.
