"""One Claude Code session at a time, driven by the backend's commands.

The `ClaudeSDKClient` of a session is owned by a single task (`LiveClient`):
it connects, runs the commands queued for it (query, interrupt, set_model)
and disconnects, as the SDK asks. A child task reads the session's messages
and turns them into events.

States (contract, 3.2): idle, starting, running, waiting_approval,
interrupted, budget_reached, error, ended, held_by_terminal.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Deque, Dict, List, Optional, Tuple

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
MAX_PROMPT_ARG = 100_000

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
}


def deny_message(reason: Optional[str]) -> str:
    if reason in DENY_MESSAGES:
        return DENY_MESSAGES[reason]
    if reason:
        return f"AIDA: the operator refused the command: {clip(reason, 2000)[0]}"
    return "AIDA: the operator refused the command."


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


class Agentd:
    """The daemon: the backend channel plus the current session."""

    def __init__(self, config: Config):
        self.config = config
        self.state = "idle"
        self.detail: Optional[dict] = None
        self.info: Optional[SessionInfo] = None
        self.live: Optional[LiveClient] = None
        self.pending: Dict[str, PendingCheck] = {}
        self.workers = workers.WorkerLimiter()
        self.claude_code_version: Optional[str] = None
        self.interrupting = False
        self.budget_hit = False
        self._ops = asyncio.Lock()
        self._stderr: Deque[str] = deque(maxlen=40)
        self._tasks: set = set()
        self.channel = Channel(config, self.handle, self.hello, self.resend)

    # --- channel callbacks ------------------------------------------------------

    @property
    def session_id(self) -> Optional[str]:
        return self.info.session_id if self.info else None

    def hello(self) -> dict:
        data = {
            "agentd_version": AGENTD_VERSION,
            "sdk_version": getattr(claude_agent_sdk, "__version__", None),
            "claude_code_version": self.claude_code_version,
            "state": self.state,
        }
        if self.info is not None:
            data["session_id"] = self.info.session_id
            data["model"] = self.info.model
            data["approval_mode"] = self.info.approval_mode
            data["live"] = bool(self.live and self.live.alive)
        if self.detail:
            data["detail"] = self.detail
        return data

    def resend(self) -> List[dict]:
        """Tool checks still waiting: sent again after each reconnection."""
        return [pc.envelope for pc in self.pending.values() if not pc.future.done()]

    async def handle(self, env: dict) -> None:
        kind, data = env["type"], env.get("data") or {}
        if kind == "tool.decision":
            self._decide(data)
        elif kind == "tool.pending":
            await self._mark_pending(data)
        elif kind == "session.start":
            self._spawn(self._op(self._start, data))
        elif kind == "session.message":
            self._spawn(self._op(self._message, data))
        elif kind == "session.interrupt":
            self._spawn(self._op(self._interrupt, data))
        elif kind == "session.set_model":
            self._spawn(self._op(self._set_model, data))
        elif kind == "session.set_approval_mode":
            self._spawn(self._op(self._set_approval_mode, data))
        elif kind == "session.stop":
            self._spawn(self._op(self._stop, data))
        elif kind == "terminal.handoff":
            self._spawn(self._op(self._handoff, data))
        elif kind == "terminal.release":
            self._spawn(self._op(self._release, data))
        elif kind == "welcome":
            pass
        else:
            log.info("ignored a message of unknown type %r", kind)

    def _spawn(self, coro) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _op(self, fn, data: dict) -> None:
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
        session_id = data.get("session_id") if isinstance(data.get("session_id"), str) else None
        resume = data.get("resume")
        resume = bool(session_id) if resume is None else bool(resume) and bool(session_id)
        if not session_id:
            session_id = str(uuid.uuid4())
        approval_mode = data.get("approval_mode")
        if approval_mode not in APPROVAL_MODES:
            approval_mode = "settings"
        max_turns = data.get("max_turns")
        await self._close_live("replaced")
        self.info = SessionInfo(
            session_id=session_id,
            resume=resume,
            model=data.get("model") if isinstance(data.get("model"), str) else None,
            approval_mode=approval_mode,
            system_prompt=data.get("system_prompt") if isinstance(data.get("system_prompt"), str) else "",
            env=_clean_env(data.get("env")),
            max_turns=max_turns if isinstance(max_turns, int) and max_turns > 0 else None,
            agents=workers.clean_agents(data.get("agents")),
            max_workers=workers.clean_max_workers(data.get("max_workers")),
        )
        self._write_files()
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
        if self.info is None:
            await self.error("no_session", "no session to send the message to: start one first")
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
        self._spawn(self._settle_interrupt())

    async def _settle_interrupt(self) -> None:
        await asyncio.sleep(INTERRUPT_SETTLE)
        if self.interrupting and self.state in BUSY_STATES:
            self.interrupting = False
            await self.set_state("interrupted")

    async def _set_model(self, data: dict) -> None:
        model = data.get("model") if isinstance(data.get("model"), str) else None
        if self.info is not None:
            self.info.model = model
        if self.live is not None and self.live.alive:
            await self.live.call(lambda c: c.set_model(model))
        await self.emit("message.system", {"subtype": "model_changed", "data": {"model": model}})

    async def _set_approval_mode(self, data: dict) -> None:
        mode = data.get("approval_mode")
        if mode not in APPROVAL_MODES:
            await self.error("invalid_request", f"unknown approval mode {mode!r}")
            return
        if self.info is not None:
            self.info.approval_mode = mode
        await self.emit("message.system", {"subtype": "approval_mode_changed",
                                           "data": {"approval_mode": mode}})

    async def _stop(self, data: dict) -> None:
        await self._close_live("session_stopped")
        if self.info is None:
            await self.set_state("idle")
            return
        self.info.env = {}  # the gateway token is revoked by the backend
        await self.set_state("ended", {"reason": "stopped"})

    async def _handoff(self, data: dict) -> None:
        prompt = data.get("system_prompt")
        if isinstance(prompt, str) and prompt and self.info is not None:
            self.info.system_prompt = prompt
        self._write_files(prompt if isinstance(prompt, str) else None)
        await self._close_live("terminal_handoff")
        if self.info is not None:
            self.info.env = {}
        await self.set_state("held_by_terminal")

    async def _release(self, data: dict) -> None:
        if self.state == "held_by_terminal":
            await self.set_state("ended", {"reason": "terminal_released"})

    # --- the Claude Code process --------------------------------------------------------

    def _write_files(self, prompt: Optional[str] = None) -> None:
        try:
            files.write_mcp_config(self.config)
            text = prompt if prompt is not None else (self.info.system_prompt if self.info else "")
            if text:
                files.write_system_prompt(self.config, text)
        except OSError as exc:
            log.warning("could not write ~/.aida files: %s", exc)

    def options(self) -> ClaudeAgentOptions:
        info = self.info
        assert info is not None
        env = dict(info.env)
        env.update({
            "CLAUDE_CONFIG_DIR": self.config.claude_config_dir,
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
            # aida-hook tells web sessions from terminal ones with it.
            "AIDA_SESSION_MODE": "web",
        })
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
                # Claude Code runs read-only commands (ls, cat...) without asking:
                # "ask" makes every Bash call reach can_use_tool, and AIDA.
                HookMatcher(matcher="Bash", hooks=[self.force_ask]),
                # The cap on workers running at once (workers.WorkerLimiter).
                HookMatcher(matcher="^(Task|Agent)$", hooks=[self.limit_workers]),
            ]},
            agents=workers.definitions(info.agents),
            env=env,
            model=info.model,
            resume=info.session_id if info.resume else None,
            session_id=None if info.resume else info.session_id,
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
        prompt = self.info.system_prompt if self.info else ""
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
        # A resumed session continues; a new one is resumed from now on.
        assert self.info is not None
        self.info.resume = True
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
        self.workers.clear()
        self.interrupting = False

    async def _on_live_exit(self, live: LiveClient, error: Optional[BaseException]) -> None:
        if live is not self.live:
            return  # closed on purpose
        self.live = None
        self._deny_all("session_error")
        self.workers.clear()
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
                self.claude_code_version = version
            new_id = data.get("session_id")
            if isinstance(new_id, str) and self.info is not None and new_id != self.info.session_id:
                log.info("Claude Code reports session %s (was %s)", new_id, self.info.session_id)
                self.info.session_id = new_id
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
        # Workers run in the foreground (background ones are refused), so none
        # outlives the turn: every slot is free again.
        self.workers.clear()
        # Checks still waiting are not refused here: a background subagent
        # (Agent tool) keeps running, and asking, after the main turn ends.
        await self.set_state(state, detail)

    # --- approvals ----------------------------------------------------------------------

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
        info = self.info
        reason = self.workers.check(use_id, tool_input,
                                    info.max_workers if info else None,
                                    info.agents.keys() if info else ())
        if reason is None:
            return {}
        log.info("worker launch refused: %s", reason)
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }}

    async def can_use_tool(self, tool_name: str, tool_input: dict,
                           context: ToolPermissionContext):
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
                          tool_use_id=context.tool_use_id, command=command)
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
        async with self._ops:
            await self._close_live("session_stopped")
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
