"""真 LiteLLM + 真 Postgres 两个容器，上游是本进程里的假模型。test_proxy 和 test_e2e 共用。"""

import asyncio
import contextlib
import json
import secrets
import threading
import time
import urllib.request
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from fake_model import Model
from test_harness_container import docker

LITELLM = "litellm/litellm@sha256:3da50b8ad7c69c7188b1da1bde3c42f0b60d87abdf4d931a374e916dfc041c31"
POSTGRES = "postgres@sha256:e7642ac3e515e24afb33f63eb6a21f3326e4c0ae6110129f5ef206ee48502c93"
CONFIG = Path(__file__).parent.parent / "deploy" / "litellm.yaml"
# 只在测试里有：没有价格的型号、上游连不上的型号
EXTRA = """\
  - model_name: ens-unpriced
    litellm_params: {model: anthropic/ens-unpriced, api_key: x, api_base: os.environ/ANTHROPIC_API_BASE}
  - model_name: ens-down
    litellm_params: {model: anthropic/claude-haiku-5-5, api_key: x, api_base: "http://127.0.0.1:1"}
"""
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class Upstream(Model):
    """请求里带 UPSTREAM=状态码 时返回那个错误。"""

    async def messages(self, request):
        text = await request.text()
        if "UPSTREAM=" in text:
            status = int(text.split("UPSTREAM=")[1][:3])
            return web.json_response({"type": "error", "error": {"type": "api_error", "message": "boom-upstream"}},
                                     status=status, headers={"retry-after": "0"})
        return await super().messages(request)


class Stack:
    def __init__(self, directory: Path):
        tag = secrets.token_hex(4)
        self.network = f"ens-llm-test-{tag}"
        self.proxy, self.database = f"ens-llm-proxy-{tag}", f"ens-llm-db-{tag}"
        self.directory = directory
        self.admin = "sk-" + secrets.token_hex(24)  # LiteLLM 要求 sk- 开头
        self.upstream_key = "up-" + secrets.token_hex(16)
        self.upstream = Upstream()
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)

    def on_loop(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(30)

    def start(self):
        docker("network", "create", self.network)
        gateway = json.loads(docker("network", "inspect", self.network))[0]["IPAM"]["Config"][0]["Gateway"]
        self.thread.start()
        self.server = None

        async def serve():
            server = TestServer(self.upstream.app(), host=gateway)
            await server.start_server()
            return server

        self.server = self.on_loop(serve())
        config = self.directory / "litellm.yaml"
        config.write_text(CONFIG.read_text().replace("litellm_settings:", EXTRA + "litellm_settings:"))
        password = secrets.token_hex(16)
        docker("run", "-d", "--name", self.database, "--network", self.network, "--label", "ens.test=llm",
               "-e", f"POSTGRES_PASSWORD={password}", "-e", "POSTGRES_DB=litellm", POSTGRES)
        env = {"LITELLM_MASTER_KEY": self.admin, "ANTHROPIC_API_KEY": self.upstream_key,
               "ANTHROPIC_API_BASE": str(self.server.make_url("")).rstrip("/"),
               "DATABASE_URL": f"postgresql://postgres:{password}@{self.database}:5432/litellm",
               "LITELLM_LOCAL_MODEL_COST_MAP": "True"}
        docker("run", "-d", "--name", self.proxy, "--network", self.network, "--label", "ens.test=llm",
               "-p", "127.0.0.1::4000", "-v", f"{config}:/app/config.yaml:ro",
               *[a for k, v in env.items() for a in ("-e", f"{k}={v}")],
               LITELLM, "--config", "/app/config.yaml", "--port", "4000")
        self.url = "http://" + docker("port", self.proxy, "4000/tcp").split()[0]
        deadline = time.monotonic() + 240
        while True:
            with contextlib.suppress(OSError), OPENER.open(self.url + "/health/readiness", timeout=5):
                return
            assert time.monotonic() < deadline, docker("logs", "--tail", "50", self.proxy)
            time.sleep(1)

    def stop(self):
        docker("rm", "-f", "-v", self.proxy, self.database, check=False)
        if self.thread.is_alive():
            if self.server:
                self.on_loop(self.server.close())
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(10)
        docker("network", "rm", self.network, check=False)

    def key_info(self, key: str) -> dict:
        request = urllib.request.Request(f"{self.url}/key/info?key={key}",
                                         headers={"Authorization": f"Bearer {self.admin}"})
        with OPENER.open(request, timeout=15) as response:
            return json.load(response)["info"]


@pytest.fixture(scope="module")
def llm(tmp_path_factory):
    try:
        for image in (LITELLM, POSTGRES):
            docker("image", "inspect", image)
    except Exception:
        pytest.skip("没有 Docker 或本地没有 LiteLLM、Postgres 镜像")
    stack = Stack(tmp_path_factory.mktemp("llm"))
    try:
        stack.start()
        yield stack
    finally:
        stack.stop()
