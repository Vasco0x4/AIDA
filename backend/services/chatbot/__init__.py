"""Chatbot-audit methodology: the conversation harness and its transports.

A rate-limited, fully-logged pipe to an authorized target chatbot, plus the
mission state machine with the two human gates. The attacker agents (Claude
Code subagents) drive it through the AIDA `chatbot_*` MCP tools; this package
is the mechanism those tools are built on. See prompts/PrePrompt-Chatbot.txt
for the methodology the agent follows.
"""
