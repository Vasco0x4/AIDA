"""Entry point: `aida-agentd` (the container's main process)."""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys

from . import AGENTD_VERSION, files
from .config import Config
from .session import Agentd

log = logging.getLogger("aida_agentd")


async def run(config: Config) -> None:
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass

    if not config.enabled:
        # Started by an older `aida run`, or by hand: there is no AIDA channel,
        # but the container must stay up for `docker exec` (like `sleep infinity`).
        log.warning("AIDA_BACKEND_URL or AIDA_AGENT_KEY is not set: no AIDA channel, "
                    "the container stays up for the terminal mode")
        await stop.wait()
        return

    try:
        files.write_mcp_config(config)
    except OSError as exc:
        log.warning("could not write ~/.aida/mcp.json: %s", exc)

    agent = Agentd(config)
    await agent.detect_version()
    log.info("aida-agentd %s, Claude Code %s at %s, assessment %s, backend %s",
             AGENTD_VERSION, agent.claude_code_version or "?", config.cli_path or "(not found)",
             config.assessment_id or "?", config.backend_url)
    channel = asyncio.ensure_future(agent.channel.run())
    stopper = asyncio.ensure_future(stop.wait())
    done, _ = await asyncio.wait({channel, stopper}, return_when=asyncio.FIRST_COMPLETED)
    log.info("stopping")
    try:
        await asyncio.wait_for(agent.shutdown(), 20)
    except Exception as exc:
        log.warning("shutdown: %s", exc)
    for task in (channel, stopper):
        task.cancel()
    await asyncio.gather(channel, stopper, return_exceptions=True)


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("AIDA_AGENTD_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    # The SDK logs at INFO about its own internals; keep docker logs readable.
    logging.getLogger("claude_agent_sdk").setLevel(logging.WARNING)
    logging.getLogger("websockets").setLevel(logging.WARNING)
    try:
        asyncio.run(run(Config.from_env()))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
