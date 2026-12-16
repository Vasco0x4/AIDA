"""
Backend side of the agent containers, where Claude Code runs in the terminal.

- sessions: the sessions of an assessment, and what `aida run` needs to run one;
- auth: the container's agent key on /api/agentd/command-log (aida-hook);
- agents: the workers a session's lead may launch;
- prompt / llm: the system prompt, the model and the gateway token of a session;
- containers: the name of an assessment's agent container.
"""
