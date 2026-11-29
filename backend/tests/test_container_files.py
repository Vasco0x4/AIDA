"""
utils/container_files.write_file_in_container: uploads reach the container
through `docker exec -i` (stdin), since the backend's Docker API has no
`docker cp`. A fake `docker` on PATH records what it's asked.
"""
import asyncio
import os
import stat
import sys

import pytest

from utils.container_files import write_file_in_container

FAKE_DOCKER = """#!{python}
import json, os, sys
data = sys.stdin.buffer.read()
with open(os.environ["FAKE_DOCKER_LOG"], "w") as f:
    json.dump({{"argv": sys.argv[1:], "stdin": data.decode("latin-1")}}, f)
if os.environ.get("FAKE_DOCKER_FAIL"):
    sys.stderr.write("sh: can't create /x: Permission denied\\n")
    sys.exit(1)
"""


@pytest.fixture
def fake_docker(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(FAKE_DOCKER.format(python=sys.executable))
    docker.chmod(docker.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "log.json"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(log))
    return log


def test_bytes_go_through_exec_stdin_and_the_path_stays_an_argument(fake_docker):
    import json
    path = "/workspace/Acme/context/a b'$(touch x)\".txt"
    data = bytes(range(256)) * 4096
    asyncio.run(write_file_in_container("aida-pentest", data, path))
    call = json.loads(fake_docker.read_text())
    assert call["argv"] == ["exec", "-i", "aida-pentest", "sh", "-c", 'cat > "$1"', "sh", path]
    assert call["stdin"].encode("latin-1") == data


def test_a_failure_is_reported(fake_docker, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_FAIL", "1")
    with pytest.raises(RuntimeError, match="Permission denied"):
        asyncio.run(write_file_in_container("aida-agent-1", b"x", "/x"))
