"""启动记忆服务：python -m agent_ensemble.memory"""

import logging
import os
from pathlib import Path

from aiohttp import web

from ..tokens import load_or_create
from .server import make_app

HOST, PORT = "127.0.0.1", 8702


def main() -> None:
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    home = Path(os.environ.get("ENS_HOME", Path.home() / ".agent-ensemble"))
    port = int(os.environ.get("ENS_MEMORY_PORT", PORT))
    token = load_or_create(home / "memory-admin-token")
    hosts = [h.strip() for h in os.environ.get("ENS_LISTEN", HOST).split(",") if h.strip()] or [HOST]
    app = make_app(token, home / "memory.db")
    web.run_app(app, host=hosts, port=port,
                print=lambda _: print(f"记忆服务已启动：{'、'.join(hosts)} 端口 {port}", flush=True))


if __name__ == "__main__":
    main()
