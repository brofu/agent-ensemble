"""启动沙箱服务：python -m agent_ensemble.sandbox"""

import logging
import os
from pathlib import Path

from aiohttp import web

from ..tokens import load_or_create
from .docker import DockerProvider
from .harness import IMAGE, NETWORK, DockerHarness
from .server import make_app

HOST, PORT = "127.0.0.1", 8701


def main() -> None:
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    home = Path(os.environ.get("ENS_HOME", Path.home() / ".agent-ensemble"))
    port = int(os.environ.get("ENS_SANDBOX_PORT", PORT))
    token = load_or_create(home / "sandbox-admin-token")
    hosts = [h.strip() for h in os.environ.get("ENS_LISTEN", HOST).split(",") if h.strip()] or [HOST]
    harness = DockerHarness(os.environ.get("ENS_HARNESS_IMAGE", IMAGE), os.environ.get("ENS_HARNESS_NETWORK", NETWORK),
                            scope=os.environ.get("ENS_HARNESS_SCOPE", "1"))
    oauth = os.environ.get("ENS_OAUTH_TOKEN_FILE")
    app = make_app(DockerProvider(), token, home / "commands.jsonl", harness, Path(oauth) if oauth else None)
    web.run_app(app, host=hosts, port=port,
                print=lambda _: print(f"沙箱服务已启动：{'、'.join(hosts)} 端口 {port}"))


if __name__ == "__main__":
    main()
