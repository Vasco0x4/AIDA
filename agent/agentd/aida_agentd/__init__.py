"""
aida-agentd: the Agent SDK daemon of an AIDA agent container.

It is the container's main process (it replaces `sleep infinity`) and runs as
the unprivileged `aida` user. It opens an outgoing WebSocket to the AIDA
backend (no port is opened in the container), and drives one Claude Code
session at a time with the Agent SDK (`ClaudeSDKClient`):

- the backend sends commands (start, message, interrupt, model, approval
  mode, tool decisions, stop, terminal hand-off);
- aida-agentd sends back the session's messages as events, its state, and a
  `tool.check` for every Bash command, which the backend approves with AIDA's
  command settings.

The gateway token and the model slots come with each `session.start`: the
container itself holds no LLM secret. See contrat-aida-agentd.md (shared
notes) for the protocol.
"""

AGENTD_VERSION = "0.1.0"
PROTOCOL_VERSION = 1
