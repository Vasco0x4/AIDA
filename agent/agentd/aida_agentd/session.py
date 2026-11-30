"""Claude Code sessions driven by the backend's commands, several at once.

Each session (``Session``) has its own ClaudeSDKClient, owned by a single
task (``LiveClient``): it connects, runs the commands queued for it (query,
interrupt, set_model) and disconnects, as the SDK asks. A child task reads
the session's messages and turns them into events.

``Agentd`` routes the backend's messages to the sessions by their session_id
(the latest session when a message has none, as older backends send). The
sessions all run in this one container: they share the workspace and the cap
on workers running at once.

States (contract, 3.2): idle, starting, running, waiting_approval,
interrupted, budget_reached, error, ended, held_by_terminal.
"""
from __future__ import annotations

import asyncio
import itertools
import logging
import os
import re
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Deque, Dict, List, Optional, Set, Tuple

import claude_agent_sdk
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    SystemMessage,
    ToolPermissionContext,
)

from . import AGENTD_VERSION, files, policy, protocol, workers
from .channel import Channel
from .config import MCP_SERVER_NAME, Config
from .translate import INPUT_STRING_LIMIT, _clip_strings, clip, iter_texts, mentions_budget, translate

log = logging.getLogger("aida_agentd.session")

APPROVAL_MODES = ("settings", "ask_all")
BUSY_STATES = ("starting", "running", "waiting_approval")
INTERRUPT_TIMEOUT = 15.0
# After an interrupt, the CLI ends the turn with a result. If none comes,
# the state still moves on.
INTERRUPT_SETTLE = 10.0
ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
MAX_PROMPT_ARG = 100_000
# Sessions kept when they no longer run, to answer hello and resumes; the
# oldest go first.
KEPT_SESSIONS = 20

DENY_MESSAGES = {
    "timeout": "AIDA: the command was not approved in time (approval timeout). "
               "Do not retry it unchanged; explain what you wanted to run.",
    "aida_unreachable": "AIDA: the AIDA backend could not be reached to approve the command.",
    "interrupted": "AIDA: the operator interrupted the session.",
    "session_stopped": "AIDA: the session was stopped.",
    "terminal_handoff": "AIDA: the session was handed over to the terminal.",
    "replaced": "AIDA: a new session replaced this one.",
    "session_error": "AIDA: the session ended unexpectedly.",
    "unsupported_tool": "AIDA: this tool can't be approved.",
    "worker_stopped": "AIDA: the operator stopped this worker. Do not run anything else: end "
                      "your mission now and report what you found so far.",
}


def deny_message(reason: Optional[str]) -> str:
    if reason in DENY_MESSAGES:
        return DENY_MESSAGES[reason]
    if reason:
        return f"AIDA: the operator refused the command: {clip(reason, 2000)[0]}"
    return "AIDA: the operator refused the command."


def valid_session_id(value: Any) -> bool:
    return isinstance(value, str) and bool(SESSION_ID.match(value))


def _deny(reason: str) -> dict:
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }}


@dataclass
class SessionInfo:
    session_id: str
    resume: bool
    model: Optional[str]
    approval_mode: str
    system_prompt: str
    env: Dict[str, str]
    max_turns: Optional[int] = None
    # Workers the lead may launch (workers.clean_agents) and how many at once.
    agents: Dict[str, dict] = field(default_factory=dict)
    max_workers: Optional[int] = None
    # A new session that starts as a copy of this session's conversation.
    fork_from: Optional[str] = None


@dataclass
class PendingCheck:
    check_id: str
    future: "asyncio.Future[Tuple[str, Optional[str]]]"
    envelope: dict
    created: float
    deadline: float
    tool_use_id: Optional[str] = None
    command: str = ""
    waiting_human: bool = False
    pending_command_id: Any = None
    agent_id: Optional[str] = None


class LiveClient:
    """A ClaudeSDKClient and the task that owns it."""

    def __init__(self, options: ClaudeAgentOptions,
                 on_message: Callable[[Any], Awaitable[None]],
                 on_exit: Callable[["LiveClient", Optional[BaseException]], Awaitable[None]]):
        self.options = options
        self._on_message = on_message
        self._on_exit = on_exit
        self._commands: "asyncio.Queue[Tuple[Any, Optional[asyncio.Future]]]" = asyncio.Queue()
        self._connected = asyncio.Event()
        self._closed = asyncio.Event()
        self._connect_error: Optional[BaseException] = None
        self._closing = False
        self._task: Optional[asyncio.Task] = None
        self.alive = False

    async def start(self) -> None:
        self._task = asyncio.ensure_future(self._run())
        await self._connected.wait()
        if self._connect_error is not None:
            raise self._connect_error

    async def call(self, fn: Callable[[ClaudeSDKClient], Awaitable[Any]]) -> Any:
        if not self.alive:
            raise claude_agent_sdk.CLIConnectionError("the session is not running")
        fut = asyncio.get_running_loop().create_future()
        self._commands.put_nowait((fn, fut))
        return await fut

    async def close(self) -> None:
        self._closing = True
        if self._task is None:
            return
        self._commands.put_nowait((None, None))
        await self._closed.wait()

    async def _run(self) -> None:
        client = ClaudeSDKClient(options=self.options)
        try:
            await client.connect()
        except asyncio.CancelledError:
            self._connect_error = claude_agent_sdk.CLIConnectionError("cancelled")
            self._connected.set()
            self._closed.set()
            raise
        except Exception as exc:  # CLINotFoundError, CLIConnectionError, ProcessError...
            self._connect_error = exc
            self._connected.set()
            self._closed.set()
            return
        self.alive = True
        self._connected.set()
        reader = asyncio.ensure_future(self._read(client))
        try:
            while True:
                fn, fut = await self._commands.get()
                if fn is None:
                    break
                try:
                    result = await fn(client)
                    if fut is not None and not fut.done():
                        fut.set_result(result)
                except Exception as exc:
                    if fut is not None and not fut.done():
                        fut.set_exception(exc)
        finally:
            self.alive = False
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
            try:
                await client.disconnect()
            except Exception:
                log.exception("disconnect failed")
            while not self._commands.empty():
                _, fut = self._commands.get_nowait()
                if fut is not None and not fut.done():
                    fut.set_exception(claude_agent_sdk.CLIConnectionError("the session closed"))
            self._closed.set()

    async def _read(self, client: ClaudeSDKClient) -> None:
        error: Optional[BaseException] = None
        try:
            async for message in client.receive_messages():
                try:
                    await self._on_message(message)
                except Exception:
                    log.exception("error handling a %s", type(message).__name__)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = exc
        if not self._closing:
            # The CLI went away on its own: report it, then close this client.
            self.alive = False
            try:
                await self._on_exit(self, error)
            finally:
                self._commands.put_nowait((None, None))


class Session:
    """One Claude Code session: its settings, state, process and waiting checks."""

    def __init__(self, agentd: "Agentd", info: SessionInfo, seq: int = 0):
        self.agentd = agentd
        self.config = agentd.config
        self.info = info
        # Creation order: the highest is the latest session.
        self.seq = seq
        self.state = "idle"
        self.detail: Optional[dict] = None
        self.live: Optional[LiveClient] = None
        self.pending: Dict[str, PendingCheck] = {}
        self.interrupting = False
        self.budget_hit = False
        # Workers the operator stopped: every action of theirs is refused.
        self.stopped_agents: Set[str] = set()
        self._ops = asyncio.Lock()
        self._stderr: Deque[str] = deque(maxlen=40)

    @property
    def session_id(self) -> str:
        return self.info.session_id

    @property
    def channel(self) -> Channel:
        return self.agentd.channel

    @property
    def workers(self) -> workers.WorkerLimiter:
        return self.agentd.workers

    @property
    def running(self) -> bool:
        """A Claude Code process, a busy state or the terminal: not to be dropped."""
        return (self.state in BUSY_STATES or self.state == "held_by_terminal"
                or bool(self.live and self.live.alive))

    def summary(self) -> dict:
        data = {
            "session_id": self.session_id,
            "state": self.state,
            "model": self.info.model,
            "approval_mode": self.info.approval_mode,
            "live": bool(self.live and self.live.alive),
        }
        if self.detail:
            data["detail"] = self.detail
        return data

    async def op(self, fn, data: dict) -> None:
        async with self._ops:
            try:
                await fn(data)
            except Exception as exc:
                log.exception("%s failed", fn.__name__)
                await self.error("internal_error", f"{type(exc).__name__}: {exc}")

    # --- events -------------------------------------------------------------------

    async def emit(self, kind: str, data: dict) -> None:
        await self.channel.emit(kind, data, self.session_id)

    async def error(self, code: str, message: str) -> None:
        await self.emit("error", {"code": code, "message": clip(message, 4000)[0]})

    async def set_state(self, state: str, detail: Optional[dict] = None) -> None:
        if state == self.state and not detail and not self.detail:
            return
        self.state, self.detail = state, detail
        data: dict = {"state": state}
        if detail:
            data["detail"] = detail
        await self.emit("state", data)

    # --- session commands ---------------------------------------------------------

    async def _start(self, data: dict) -> None:
        prompt = data.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            await self.error("invalid_request", "session.start needs a prompt")
            return
        if self.state == "held_by_terminal":
            await self.error("session_busy", "the terminal holds the session")
            return
        # A start that names its session resumes it, unless it says otherwise.
        named = valid_session_id(data.get("session_id"))
        resume = data.get("resume")
        resume = named if resume is None else bool(resume) and named
        fork_from = data.get("fork_from")
        if resume or not valid_session_id(fork_from) or fork_from == self.session_id:
            fork_from = None
        approval_mode = data.get("approval_mode")
        if approval_mode not in APPROVAL_MODES:
            approval_mode = "settings"
        max_turns = data.get("max_turns")
        await self._close_live("replaced")
        self.info = SessionInfo(
            session_id=self.session_id,
            resume=resume,
            model=data.get("model") if isinstance(data.get("model"), str) else None,
            approval_mode=approval_mode,
            system_prompt=data.get("system_prompt") if isinstance(data.get("system_prompt"), str) else "",
            env=_clean_env(data.get("env")),
            max_turns=max_turns if isinstance(max_turns, int) and max_turns > 0 else None,
            agents=workers.clean_agents(data.get("agents")),
            max_workers=workers.clean_max_workers(data.get("max_workers")),
            fork_from=fork_from,
        )
        self.stopped_agents.clear()
        self.agentd.write_files(self.info.system_prompt)
        await self.set_state("starting")
        if await self._open_live():
            await self._send_prompt(prompt)

    async def _message(self, data: dict) -> None:
        text = data.get("text")
        if not isinstance(text, str) or not text.strip():
            await self.error("invalid_request", "session.message needs a text")
            return
        if self.state == "held_by_terminal":
            await self.error("session_busy", "the terminal holds the session")
            return
        if self.live is None or not self.live.alive:
            if not self.info.env:
                await self.error("no_session", "the session is not running: resume it first")
                return
            # The CLI exited (crash, or stopped after an error): resume it.
            self.info.resume = True
            await self.set_state("starting")
            if not await self._open_live():
                return
        await self._send_prompt(text)

    async def _interrupt(self, data: dict) -> None:
        if self.live is None or not self.live.alive or self.state not in BUSY_STATES:
            return
        self.interrupting = True
        try:
            await asyncio.wait_for(self.live.call(lambda c: c.interrupt()), INTERRUPT_TIMEOUT)
        except Exception as exc:
            log.warning("interrupt failed: %s", exc)
            await self.error("interrupt_failed", str(exc))
        self._deny_all("interrupted")
        self.agentd.spawn(self._settle_interrupt())

    async def _settle_interrupt(self) -> None:
        await asyncio.sleep(INTERRUPT_SETTLE)
        if self.interrupting and self.state in BUSY_STATES:
            self.interrupting = False
            await self.set_state("interrupted")

    async def _set_model(self, data: dict) -> None:
        model = data.get("model") if isinstance(data.get("model"), str) else None
        self.info.model = model
        if self.live is not None and self.live.alive:
            await self.live.call(lambda c: c.set_model(model))
        await self.emit("message.system", {"subtype": "model_changed", "data": {"model": model}})

    async def _set_approval_mode(self, data: dict) -> None:
        mode = data.get("approval_mode")
        if mode not in APPROVAL_MODES:
            await self.error("invalid_request", f"unknown approval mode {mode!r}")
            return
        self.info.approval_mode = mode
        await self.emit("message.system", {"subtype": "approval_mode_changed",
                                           "data": {"approval_mode": mode}})

    async def _stop(self, data: dict) -> None:
        await self._close_live("session_stopped")
        self.info.env = {}  # the gateway token is revoked by the backend
        await self.set_state("ended", {"reason": "stopped"})

    async def _handoff(self, data: dict) -> None:
        prompt = data.get("system_prompt")
        if isinstance(prompt, str) and prompt:
            self.info.system_prompt = prompt
        self.agentd.write_files(self.info.system_prompt)
        await self._close_live("terminal_handoff")
        self.info.env = {}
        await self.set_state("held_by_terminal")

    async def _release(self, data: dict) -> None:
        if self.state == "held_by_terminal":
            await self.set_state("ended", {"reason": "terminal_released"})

    async def _stop_worker(self, data: dict) -> None:
        """Every further action of the worker is refused: it ends and reports."""
        agent_id = data.get("agent_id")
        if not valid_session_id(agent_id):
            await self.error("invalid_request", "worker.stop needs the worker's agent_id")
            return
        self.stopped_agents.add(agent_id)
        for pc in list(self.pending.values()):
            if pc.agent_id == agent_id and not pc.future.done():
                pc.future.set_result(("deny", "worker_stopped"))
        await self.emit("message.system", {"subtype": "worker_stop_requested",
                                           "data": {"agent_id": agent_id}})

    # --- the Claude Code process --------------------------------------------------------

    def options(self) -> ClaudeAgentOptions:
        info = self.info
        env = dict(info.env)
        env.update({
            "CLAUDE_CONFIG_DIR": self.config.claude_config_dir,
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
            # aida-hook tells web sessions from terminal ones with it.
            "AIDA_SESSION_MODE": "web",
        })
        # A new session gets its own id; a copy also loads the conversation it
        # copies (resume + fork_session); a resumed one only names its own.
        resume, session_id, fork = None, info.session_id, False
        if info.resume:
            resume, session_id = info.session_id, None
        elif info.fork_from:
            resume, fork = info.fork_from, True
        return ClaudeAgentOptions(
            cli_path=self.config.cli_path,
            cwd=self.config.workspace,
            setting_sources=[],
            system_prompt=self._system_prompt_option(),
            mcp_servers={MCP_SERVER_NAME: self.config.mcp_server()},
            strict_mcp_config=True,
            permission_mode="default",
            can_use_tool=self.can_use_tool,
            hooks={"PreToolUse": [
                # Every tool: a worker the operator stopped may do nothing more.
                HookMatcher(matcher=None, hooks=[self.refuse_stopped]),
                # Claude Code runs read-only commands (ls, cat...) without asking:
                # "ask" makes every Bash call reach can_use_tool, and AIDA.
                HookMatcher(matcher="Bash", hooks=[self.force_ask]),
                # The cap on workers running at once (workers.WorkerLimiter).
                HookMatcher(matcher="^(Task|Agent)$", hooks=[self.limit_workers]),
            ]},
            agents=workers.definitions(info.agents),
            env=env,
            model=info.model,
            resume=resume,
            session_id=session_id,
            fork_session=fork,
            max_turns=info.max_turns,
            disallowed_tools=["WebSearch"],
            stderr=self._on_stderr,
        )

    def _system_prompt_option(self):
        """The prompt the backend sent, as a CLI argument when it fits in one.

        A single argument is capped at 128 KB on Linux; a bigger prompt goes
        through a fresh file. Not ~/.aida/system-prompt.md: the agent may edit
        that one (it is the terminal's copy).
        """
        prompt = self.info.system_prompt
        if len(prompt.encode("utf-8")) <= MAX_PROMPT_ARG:
            return prompt
        directory = self.config.aida_dir / "run"
        path = directory / f"system-prompt-{uuid.uuid4().hex}.md"
        files.write_private(path, prompt)
        return {"type": "file", "path": str(path)}

    async def _open_live(self) -> bool:
        try:
            os.makedirs(self.config.workspace, exist_ok=True)
        except OSError:
            pass
        self._stderr.clear()
        live = LiveClient(self.options(), self._on_sdk_message, self._on_live_exit)
        self.live = live
        try:
            await live.start()
        except Exception as exc:
            if self.live is live:
                self.live = None
            await self.error("cli_start_failed", f"{type(exc).__name__}: {exc}{self._stderr_tail()}")
            await self.set_state("error", {"code": "cli_start_failed"})
            return False
        # A resumed session continues; a new one (or a copy) is resumed from now on.
        self.info.resume = True
        self.info.fork_from = None
        return True

    async def _send_prompt(self, text: str) -> None:
        assert self.live is not None
        await self.emit("message.user", {"text": clip(text, 256 * 1024)[0]})
        self.interrupting = False
        self.budget_hit = False
        if self.state not in ("running", "waiting_approval"):
            await self.set_state("running")
        await self.live.call(lambda c: c.query(text))

    async def _close_live(self, reason: str) -> None:
        live = self.live
        if live is None:
            self._deny_all(reason)
            return
        self.live = None
        if live.alive and self.state in BUSY_STATES:
            self.interrupting = True
            try:
                await asyncio.wait_for(live.call(lambda c: c.interrupt()), INTERRUPT_TIMEOUT)
            except Exception as exc:
                log.info("interrupt before closing failed: %s", exc)
        self._deny_all(reason)
        await live.close()
        self.workers.clear(self.session_id)
        self.interrupting = False

    async def _on_live_exit(self, live: LiveClient, error: Optional[BaseException]) -> None:
        if live is not self.live:
            return  # closed on purpose
        self.live = None
        self._deny_all("session_error")
        self.workers.clear(self.session_id)
        message = f"{type(error).__name__}: {error}" if error else "Claude Code exited"
        await self.error("cli_exited", message + self._stderr_tail())
        await self.set_state("error", {"code": "cli_exited"})

    def _on_stderr(self, line: str) -> None:
        line = line.rstrip()
        if line:
            self._stderr.append(clip(line, 1000)[0])
            log.debug("claude: %s", line)

    def _stderr_tail(self) -> str:
        if not self._stderr:
            return ""
        return "\n" + "\n".join(list(self._stderr)[-10:])

    async def _on_sdk_message(self, message: Any) -> None:
        if isinstance(message, SystemMessage) and message.subtype == "init":
            data = message.data or {}
            version = data.get("claude_code_version")
            if isinstance(version, str):
                self.agentd.claude_code_version = version
            new_id = data.get("session_id")
            if valid_session_id(new_id) and new_id != self.session_id:
                log.info("Claude Code reports session %s (was %s)", new_id, self.session_id)
                self.agentd.rename(self, new_id)
        self.workers.observe(message)
        for kind, data in translate(message):
            await self.emit(kind, data)
        if any(mentions_budget(text) for text in iter_texts(message)):
            self.budget_hit = True
        if isinstance(message, AssistantMessage) and self.state not in ("running", "waiting_approval"):
            if not self.interrupting:
                await self.set_state("running")
        if isinstance(message, ResultMessage):
            await self._on_result(message)

    async def _on_result(self, message: ResultMessage) -> None:
        detail: Optional[dict] = None
        if self.interrupting or message.terminal_reason in ("aborted_streaming", "aborted_tools"):
            state = "interrupted"
        elif self.budget_hit or message.subtype == "error_max_budget_usd":
            state = "budget_reached"
        elif message.is_error:
            state = "error"
            detail = {"subtype": message.subtype}
            if message.api_error_status is not None:
                detail["api_error_status"] = message.api_error_status
        else:
            state = "idle"
            if message.subtype != "success":
                detail = {"subtype": message.subtype}
        self.interrupting = False
        self.budget_hit = False
        # A foreground worker can't outlive the turn; one in the background
        # goes on (its task_notification frees its slot).
        self.workers.clear(self.session_id, keep_background=True)
        # Checks still waiting are not refused here: a background subagent
        # (Agent tool) keeps running, and asking, after the main turn ends.
        await self.set_state(state, detail)

    # --- approvals ----------------------------------------------------------------------

    async def refuse_stopped(self, hook_input: Any, tool_use_id: Optional[str], context: Any) -> dict:
        """PreToolUse on every tool: nothing more for a worker the operator stopped."""
        agent_id = hook_input.get("agent_id") if isinstance(hook_input, dict) else None
        if isinstance(agent_id, str) and agent_id in self.stopped_agents:
            return _deny(DENY_MESSAGES["worker_stopped"])
        return {}

    async def force_ask(self, hook_input: Any, tool_use_id: Optional[str], context: Any) -> dict:
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "ask",
            "permissionDecisionReason": "AIDA approves every Bash command",
        }}

    async def limit_workers(self, hook_input: Any, tool_use_id: Optional[str], context: Any) -> dict:
        """PreToolUse on the sub-agent tool: the cap on workers running at once."""
        hook_input = hook_input if isinstance(hook_input, dict) else {}
        tool_input = hook_input.get("tool_input")
        tool_input = tool_input if isinstance(tool_input, dict) else {}
        use_id = tool_use_id or hook_input.get("tool_use_id")
        reason = self.workers.check(use_id, tool_input, self.info.max_workers,
                                    self.info.agents.keys(), owner=self.session_id)
        if reason is None:
            return {}
        log.info("worker launch refused: %s", reason)
        return _deny(reason)

    async def can_use_tool(self, tool_name: str, tool_input: dict,
                           context: ToolPermissionContext):
        if context.agent_id and context.agent_id in self.stopped_agents:
            return PermissionResultDeny(message=DENY_MESSAGES["worker_stopped"])
        if tool_name == policy.BASH:
            return await self.check_bash(tool_input or {}, context)
        decision = policy.decide(tool_name, tool_input or {}, self.config.workspace,
                                 str(self.config.aida_dir))
        if decision.allow:
            return PermissionResultAllow()
        log.info("refused %s: %s", tool_name, decision.message)
        return PermissionResultDeny(message=decision.message)

    def approval_timeout(self) -> float:
        value = self.channel.welcome.get("approval_timeout_seconds")
        if isinstance(value, (int, float)) and value > 0:
            return float(value)
        return self.config.default_approval_timeout

    async def check_bash(self, tool_input: dict, context: ToolPermissionContext):
        loop = asyncio.get_running_loop()
        check_id = str(uuid.uuid4())
        command = tool_input.get("command") if isinstance(tool_input.get("command"), str) else ""
        clipped_input, _ = _clip_strings(dict(tool_input), INPUT_STRING_LIMIT)
        data = {"check_id": check_id, "tool": policy.BASH, "input": clipped_input,
                "tool_use_id": context.tool_use_id}
        if context.agent_id:
            data["agent_id"] = context.agent_id
        env = protocol.envelope("tool.check", data, self.session_id)
        now = loop.time()
        pc = PendingCheck(check_id=check_id, future=loop.create_future(), envelope=env,
                          created=now, deadline=now + self.approval_timeout() + self.config.approval_grace,
                          tool_use_id=context.tool_use_id, command=command,
                          agent_id=context.agent_id or None)
        self.pending[check_id] = pc
        try:
            # Not kept in the replay buffer: resend() sends it again while it waits.
            await self.channel.send(env)
            while True:
                remaining = pc.deadline - loop.time()
                if remaining <= 0:
                    decision, reason = "deny", "aida_unreachable"
                    break
                try:
                    decision, reason = await asyncio.wait_for(asyncio.shield(pc.future), remaining)
                    break
                except asyncio.TimeoutError:
                    continue  # the deadline may have moved (tool.pending)
        except asyncio.CancelledError:
            # The CLI dropped the request (interrupt): the turn's result sets the state.
            self.pending.pop(check_id, None)
            raise
        self.pending.pop(check_id, None)
        if pc.waiting_human and self.state == "waiting_approval" \
                and not any(p.waiting_human for p in self.pending.values()):
            detail = {"check_id": check_id, "decision": decision}
            if reason:
                detail["reason"] = clip(reason, 2000)[0]
            await self.set_state("running", detail)
        if decision == "allow":
            return PermissionResultAllow()
        return PermissionResultDeny(message=deny_message(reason))

    def _decide(self, data: dict) -> None:
        pc = self.pending.get(data.get("check_id"))
        if pc is None or pc.future.done():
            log.info("decision for a check that is no longer waiting")
            return
        decision = data.get("decision")
        if decision not in ("allow", "deny"):
            decision = "deny"
        reason = data.get("reason") if isinstance(data.get("reason"), str) else None
        pc.future.set_result((decision, reason))

    async def _mark_pending(self, data: dict) -> None:
        pc = self.pending.get(data.get("check_id"))
        if pc is None or pc.future.done():
            return
        pc.waiting_human = True
        pc.pending_command_id = data.get("pending_command_id")
        timeout = data.get("timeout_seconds")
        if isinstance(timeout, (int, float)) and timeout > 0:
            pc.deadline = max(pc.deadline, pc.created + float(timeout) + self.config.approval_grace)
        await self.set_state("waiting_approval", {
            "check_id": pc.check_id,
            "pending_command_id": pc.pending_command_id,
            "tool_use_id": pc.tool_use_id,
            "command": clip(pc.command, 4096)[0],
        })

    def _deny_all(self, reason: str) -> None:
        for pc in list(self.pending.values()):
            if not pc.future.done():
                pc.future.set_result(("deny", reason))


class Agentd:
    """The daemon: the backend channel and the sessions it runs."""

    # Commands for an existing session: the Session method that runs each.
    COMMANDS = {
        "session.message": "_message",
        "session.interrupt": "_interrupt",
        "session.set_model": "_set_model",
        "session.set_approval_mode": "_set_approval_mode",
        "session.stop": "_stop",
        "terminal.handoff": "_handoff",
        "terminal.release": "_release",
        "worker.stop": "_stop_worker",
    }

    def __init__(self, config: Config):
        self.config = config
        self.sessions: Dict[str, Session] = {}
        # One cap for the container: every session's workers count against it.
        self.workers = workers.WorkerLimiter()
        self.claude_code_version: Optional[str] = None
        self._seq = itertools.count(1)
        self._tasks: set = set()
        self.channel = Channel(config, self.handle, self.hello, self.resend)

    # --- sessions -----------------------------------------------------------------

    def latest(self) -> Optional[Session]:
        return max(self.sessions.values(), key=lambda s: s.seq, default=None)

    def session(self, session_id: Optional[str]) -> Optional[Session]:
        """The session a message names; the latest one when it names none."""
        if session_id is None:
            return self.latest()
        return self.sessions.get(session_id)

    def add(self, session_id: str) -> Session:
        session = self.sessions.get(session_id)
        if session is None:
            info = SessionInfo(session_id=session_id, resume=False, model=None,
                               approval_mode="settings", system_prompt="", env={})
            session = self.sessions[session_id] = Session(self, info, next(self._seq))
            self._prune(keep=session)
        else:
            session.seq = next(self._seq)  # the latest again
        return session

    def rename(self, session: Session, new_id: str) -> None:
        if self.sessions.get(session.session_id) is session:
            del self.sessions[session.session_id]
        session.info.session_id = new_id
        self.sessions[new_id] = session

    def _prune(self, keep: Session) -> None:
        extra = len(self.sessions) - KEPT_SESSIONS
        if extra <= 0:
            return
        idle = sorted((s for s in self.sessions.values() if s is not keep and not s.running),
                      key=lambda s: s.seq)
        for session in idle[:extra]:
            del self.sessions[session.session_id]

    def write_files(self, prompt: Optional[str] = None) -> None:
        """The MCP config, and the terminal's copy of the system prompt."""
        try:
            files.write_mcp_config(self.config)
            if prompt:
                files.write_system_prompt(self.config, prompt)
        except OSError as exc:
            log.warning("could not write ~/.aida files: %s", exc)

    # --- channel callbacks ------------------------------------------------------

    @property
    def session_id(self) -> Optional[str]:
        latest = self.latest()
        return latest.session_id if latest else None

    def hello(self) -> dict:
        data: dict = {
            "agentd_version": AGENTD_VERSION,
            "sdk_version": getattr(claude_agent_sdk, "__version__", None),
            "claude_code_version": self.claude_code_version,
            "sessions": [s.summary() for s in sorted(self.sessions.values(), key=lambda s: s.seq)],
        }
        # The latest session alone, as backends that know one session read it.
        latest = self.latest()
        data["state"] = latest.state if latest else "idle"
        if latest is not None:
            data["session_id"] = latest.session_id
            data["model"] = latest.info.model
            data["approval_mode"] = latest.info.approval_mode
            data["live"] = bool(latest.live and latest.live.alive)
            if latest.detail:
                data["detail"] = latest.detail
        return data

    def resend(self) -> List[dict]:
        """Tool checks still waiting: sent again after each reconnection."""
        return [pc.envelope for s in self.sessions.values() for pc in s.pending.values()
                if not pc.future.done()]

    def _by_check(self, check_id: Any) -> Optional[Session]:
        for session in self.sessions.values():
            if check_id in session.pending:
                return session
        return None

    async def handle(self, env: dict) -> None:
        kind, data = env["type"], env.get("data") or {}
        session_id = env.get("session_id") if valid_session_id(env.get("session_id")) else None
        if kind == "tool.decision":
            session = self._by_check(data.get("check_id"))
            if session is None:
                log.info("decision for a check that is no longer waiting")
            else:
                session._decide(data)
        elif kind == "tool.pending":
            session = self._by_check(data.get("check_id"))
            if session is not None:
                await session._mark_pending(data)
        elif kind == "session.start":
            named = data.get("session_id")
            target = named if valid_session_id(named) else session_id or str(uuid.uuid4())
            session = self.add(target)
            self.spawn(session.op(session._start, data))
        elif kind in self.COMMANDS:
            if kind == "terminal.handoff" and session_id is not None:
                # `aida run` may take a session this daemon never ran.
                session = self.add(session_id)
            else:
                session = self.session(session_id)
            if session is None:
                if kind == "session.message":
                    await self.channel.emit("error", {
                        "code": "no_session",
                        "message": "no session to send the message to: start one first"},
                        session_id)
                else:
                    log.info("%s for an unknown session", kind)
                return
            self.spawn(session.op(getattr(session, self.COMMANDS[kind]), data))
        elif kind == "welcome":
            pass
        else:
            log.info("ignored a message of unknown type %r", kind)

    def spawn(self, coro) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # --- life cycle ----------------------------------------------------------------------

    async def detect_version(self) -> None:
        if not self.config.cli_path:
            return
        try:
            proc = await asyncio.create_subprocess_exec(
                self.config.cli_path, "--version",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            out, _ = await asyncio.wait_for(proc.communicate(), 20)
            match = re.search(r"\d+\.\d+\.\d+", out.decode(errors="replace"))
            if match:
                self.claude_code_version = match.group(0)
        except Exception as exc:
            log.info("could not read the Claude Code version: %s", exc)

    async def shutdown(self) -> None:
        for session in list(self.sessions.values()):
            async with session._ops:
                await session._close_live("session_stopped")
        await self.channel.close()


def _clean_env(value: Any) -> Dict[str, str]:
    """The session environment from the backend: string names and values only."""
    if not isinstance(value, dict):
        return {}
    out = {}
    for name, val in value.items():
        if isinstance(name, str) and ENV_NAME.match(name) and isinstance(val, (str, int, float)):
            out[name] = str(val)
    return out
