"""
aida-agentd's tests. They need the agentd venv (claude-agent-sdk, websockets)
plus pytest and pytest-asyncio; the simplest is a throwaway agent container:

    docker run --rm --user root -v "$PWD/agent:/src:ro" --entrypoint sh aida-agent:dev -c \
      '/opt/aida-agentd/venv/bin/pip install -q pytest pytest-asyncio &&
       cd /tmp && /opt/aida-agentd/venv/bin/python -m pytest -q -p no:cacheprovider /src/agentd/tests'

They import the package from the source tree, not from the image.
"""
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
