"""启动沙箱服务：python -m agent_ensemble.sandbox"""

import logging
import os
from pathlib import Path

from aiohttp import web

from ..tokens import load_or_create
from .docker import DockerProvider
from .server import make_app

HOST, PORT = "127.0.0.1", 8701


def main() -> None:
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    home = Path(os.environ.get("ENS_HOME", Path.home() / ".agent-ensemble"))
    port = int(os.environ.get("ENS_SANDBOX_PORT", PORT))
    token = load_or_create(home / "sandbox-admin-token")
    app = make_app(DockerProvider(), token, home / "commands.jsonl")
    web.run_app(app, host=HOST, port=port, print=lambda _: print(f"沙箱服务已启动：http://{HOST}:{port}"))


if __name__ == "__main__":
    main()
