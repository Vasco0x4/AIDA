"""
Backend side of aida-agentd, the Agent SDK daemon of the agent containers.

- hub: the open aida-agentd connections (one per assessment);
- auth: agent keys on the channel and on /api/agentd/command-log;
- channel: what to do with each frame aida-agentd sends;
- approvals: tool.check -> AIDA command settings -> pending_commands;
- sessions: starting, steering and stopping a session from the web;
- containers: the agent container, behind a small interface (aida-runner);
- prompt / llm: the system prompt and the gateway token of a session.

Everything here keeps state in memory (open connections, approval timers):
the backend runs a single uvicorn worker, like the existing WebSocket manager.
"""
