"""Write a file inside a pentest or agent container.

The backend reaches Docker through aida-runner's allowlisted API
(runner/aida_docker_proxy.py), which has no archive endpoint: `docker cp`
is refused. The bytes go through `docker exec -i` instead, on the command's
stdin. The file belongs to the container's user (root in aida-pentest and
Exegol, `aida` in an agent container), like the other workspace files.
"""
import asyncio


async def write_file_in_container(container: str, data: bytes, path: str,
                                  timeout: float = 120.0) -> None:
    """Write ``data`` to ``path`` in ``container``; raises RuntimeError on failure.

    ``path`` is passed as an argument of ``sh -c``, never in the script, so
    no quoting can break out.
    """
    process = await asyncio.create_subprocess_exec(
        "docker", "exec", "-i", container, "sh", "-c", 'cat > "$1"', "sh", path,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(process.communicate(data), timeout=timeout)
    except asyncio.TimeoutError:
        process.kill()
        await process.communicate()
        raise RuntimeError(f"writing {path} in {container} timed out after {timeout:.0f}s")
    if process.returncode != 0:
        detail = stderr.decode(errors="replace").strip() or f"exit code {process.returncode}"
        raise RuntimeError(f"could not write {path} in {container}: {detail}")
