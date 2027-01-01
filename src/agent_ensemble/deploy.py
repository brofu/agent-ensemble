"""ens up / ens down：用 Docker Compose 启停全部服务（deploy/compose.yaml）。

--mock 时叠加 deploy/compose.mock.yaml，模型换成本地的假服务（mock.py），不读取也不保存真实的 key。
--subscription（实验，仅限本人）时叠加 deploy/compose.subscription.yaml：用订阅网关代替 LiteLLM 和 Postgres，
登录凭证由用户用官方 claude setup-token 得到，只交给 harness 里的官方 CLI。
一个 ENS_HOME 首次 up 时定下模式，之后不能换，免得几种数据混在一起。
"""

import contextlib
import getpass
import hashlib
import os
import re
import secrets
import sqlite3
import subprocess
import sys
from pathlib import Path

from .cli import MAX_USAGE, MOCK_NOTE, SUBSCRIPTION_NOTE, call, home, is_mock, mode, port
from .sandbox.harness import NETWORK
from .tokens import load_or_create

PROJECT = "agent-ensemble"
SOCKET = "/var/run/docker.sock"
MIN_ENGINE = 28  # 更早的引擎不支持沙箱网络的 isolated 网关：27 报错，26 及以前悄悄忽略
IMAGES = ("harness", "coding", "web", "services")
OAUTH = "CLAUDE_CODE_OAUTH_TOKEN"
MODES = {"real": ("真实", "uv run ens up"), "mock": ("mock", "uv run ens up --mock"),
         "subscription": ("订阅", "uv run ens up --subscription")}


def repository() -> Path:
    root = Path(__file__).resolve().parents[2]
    if not (root / "deploy" / "compose.yaml").is_file():
        sys.exit("找不到仓库里的 deploy 目录。请在克隆的仓库里运行：uv run ens")
    return root


def run(*args: str, check: bool = True, capture: bool = True) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items()  # 子进程用不到 key 和登录凭证
           if not k.startswith("ANTHROPIC_") and k != OAUTH}
    try:
        done = subprocess.run(args, env={**env, "ENS_HOME": str(home().resolve())},
                              capture_output=capture, text=True)
    except OSError as e:
        sys.exit(f"运行不了 {args[0]}：{e.strerror}")
    if check and done.returncode:
        sys.exit(f"命令失败：{' '.join(args)}\n{done.stderr or ''}".rstrip())
    return done


def compose_files() -> list[str]:
    extra = {"mock": ["compose.mock.yaml"], "subscription": ["compose.subscription.yaml"]}
    names = ["compose.yaml", *extra.get(mode(), [])]
    return [a for name in names for a in ("-f", str(repository() / "deploy" / name))]


def compose(*args: str, **kw) -> subprocess.CompletedProcess:
    return run("docker", "compose", "--env-file", str(home().resolve() / "compose.env"),
               *compose_files(), *args, **kw)


def check_docker() -> None:
    if run("docker", "version", check=False).returncode:
        sys.exit("连不上 Docker。请确认已安装并启动，且当前用户能运行 docker version")
    if run("docker", "compose", "version", check=False).returncode:
        sys.exit("缺少 Docker Compose，请安装 docker compose 插件")


def check_engine(mock: bool) -> None:
    """隔离做不到就不启动。mock 只跑固定剧本，隔离弱一些也可以，但要说清楚。"""
    version = run("docker", "version", "--format", "{{.Server.Version}}").stdout.strip()
    major = int(re.match(r"\d*", version)[0] or 0)
    if major >= MIN_ENGINE:
        return
    problem = f"Docker 引擎 {version} 太旧，沙箱可能连得到宿主机（Docker Desktop 上是它的虚拟机）"
    if not mock or major == 27:
        sys.exit(f"{problem}。请升级到 {MIN_ENGINE} 或更新的版本")
    print(f"警告：{problem}。mock 可以继续；用真实模型之前请升级到 {MIN_ENGINE} 以上", flush=True)


def write_private(path: Path, text: str) -> None:
    """写一个仅本人可读的文件。"""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        os.fchmod(fd, 0o600)
        f.write(text)


def api_key(path: Path, replace: bool) -> str:
    if not replace and path.is_file() and (key := path.read_text().strip()):
        return key
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        if not sys.stdin.isatty():
            sys.exit("没有 Anthropic API key。请设置环境变量 ANTHROPIC_API_KEY，或在终端里运行")
        key = getpass.getpass("ANTHROPIC_API_KEY（输入不回显）：").strip()
    if not key or not key.isprintable() or set(key) & set(" '\"\\"):
        sys.exit("API key 为空或含有不该有的字符")
    write_private(path, key)
    return key


def oauth_token(path: Path, replace: bool) -> str:
    if not replace and path.is_file() and (token := path.read_text().strip()):
        return token
    token = os.environ.get(OAUTH, "").strip()
    if not token:
        hint = "请先在自己的机器上运行 claude setup-token 得到订阅登录凭证"
        if not sys.stdin.isatty():
            sys.exit(f"没有订阅登录凭证。{hint}，再设置环境变量 {OAUTH}，或在终端里运行")
        print(hint, flush=True)
        token = getpass.getpass(f"{OAUTH}（输入不回显）：").strip()
    if not token or not token.isascii() or not token.isprintable() or set(token) & set(" '\"\\"):
        sys.exit("登录凭证为空或含有不该有的字符")
    write_private(path, token)
    return token


def check_mode(mock: bool, subscription: bool = False) -> None:
    root = home()
    if (root / "mode").is_file():
        used = (root / "mode").read_text().strip()
    elif any((root / name).exists() for name in ("secrets", "kernel", "token", "compose.env")):
        used = "real"  # 有记录之前就用过的目录
    else:
        return
    if used != ("mock" if mock else "subscription" if subscription else "real"):
        was, command = MODES.get(used, MODES["real"])
        sys.exit(f"{root} 是{was}模式的数据目录，不能换模式。继续用它请运行 {command}；"
                 "要换模式请设环境变量 ENS_HOME 指向另一个目录")


def prepare(replace_key: bool, mock: bool = False, subscription: bool = False) -> None:
    """建目录，生成缺少的凭证，写给 compose 的环境文件。"""
    root = home().resolve()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root.chmod(0o700)
    write_private(root / "mode", "mock" if mock else "subscription" if subscription else "real")
    private = root / "secrets"
    for path in (private, root / "kernel", root / "artifacts", root / "sandbox", root / "memory"):
        path.mkdir(exist_ok=True, mode=0o700)
    if subscription:
        (root / "gateway").mkdir(exist_ok=True, mode=0o700)
        oauth_token(private / "claude-oauth-token", replace_key)
    else:  # mock 模式只给占位值，不碰真实的 key
        key = "mock-not-a-key" if mock else api_key(private / "anthropic-api-key", replace_key)
    load_or_create(root / "token")
    load_or_create(private / "sandbox-admin-token")
    load_or_create(private / "memory-admin-token")
    admin = private / "proxy-admin-key"
    if not admin.exists():
        write_private(admin, "sk-" + secrets.token_hex(24))  # LiteLLM 要求 sk- 开头
    if not subscription:  # LiteLLM 和 Postgres 的设置
        admin_key = admin.read_text().strip()
        password = load_or_create(private / "db-password")
        write_private(private / "postgres.env", f"POSTGRES_PASSWORD='{password}'\n")
        env = {"ANTHROPIC_API_KEY": key, "LITELLM_MASTER_KEY": admin_key,
               "DATABASE_URL": f"postgresql://postgres:{password}@postgres:5432/litellm"}
        if base := "http://mock:8703" if mock else os.environ.get("ANTHROPIC_API_BASE"):  # 不设则用官方地址
            env["ANTHROPIC_API_BASE"] = base
        write_private(private / "litellm.env", "".join(f"{k}='{v}'\n" for k, v in env.items()))
    # 单个文件挂进目录挂载里时要有落脚点，先建好免得由 Docker 建成 root 的
    sandbox = ("sandbox-admin-token", *(["claude-oauth-token"] if subscription else []))
    for folder, names in (("kernel", ("token", "sandbox-admin-token", "memory-admin-token", "proxy-admin-key")),
                          ("sandbox", sandbox), ("memory", ("memory-admin-token",)),
                          *([("gateway", ("proxy-admin-key",))] if subscription else [])):
        for name in names:
            os.close(os.open(root / folder / name, os.O_WRONLY | os.O_CREAT, 0o600))
    (root / "kernel" / "artifacts").mkdir(exist_ok=True, mode=0o700)


def source_hash(name: str) -> str:
    """镜像的构建输入变了就要重建。"""
    root = repository()
    files = [root / "images" / name / "Dockerfile"]
    if name not in ("coding", "web"):
        files += [root / "pyproject.toml", root / "uv.lock", *sorted(  # 含网页的静态文件
            p for p in (root / "src").rglob("*") if p.is_file() and "__pycache__" not in p.parts)]
    digest = hashlib.sha256()
    for path in files:
        digest.update(f"{path.relative_to(root)}\0{hashlib.sha256(path.read_bytes()).hexdigest()}\n".encode())
    return digest.hexdigest()[:16]


def build_images() -> None:
    args = []
    if proxy := os.environ.get("HTTPS_PROXY"):
        if sys.platform == "darwin":  # 构建在 Docker Desktop 的虚拟机里，本机代理要换个名字才连得到
            proxy = re.sub(r"(//(?:[^/@]*@)?)(127\.0\.0\.1|localhost)(?=[:/]|$)", r"\1host.docker.internal", proxy)
        args += ["--proxy", proxy]
    if ca := os.environ.get("SSL_CERT_FILE"):
        args += ["--ca", ca]
    for name in IMAGES:
        wanted = source_hash(name)
        found = run("docker", "image", "inspect", "--format", '{{index .Config.Labels "ens.source"}}',
                    f"ens-{name}:dev", check=False)
        if found.stdout.strip() != wanted:
            print(f"构建镜像 ens-{name}:dev ……", flush=True)
            run("sh", str(repository() / "images" / "build.sh"), *args, "--label", f"ens.source={wanted}",
                name, capture=False)


def settings() -> dict[str, str]:
    suffix = {"mock": "-mock", "subscription": "-sub"}.get(mode(), "")  # 各模式默认不共用容器、网络和数据卷
    return {"ENS_HOME": str(home().resolve()), "ENS_UID": str(os.getuid()), "ENS_GID": str(os.getgid()),
            "ENS_KERNEL_PORT": str(port()),
            "ENS_HARNESS_NETWORK": os.environ.get("ENS_HARNESS_NETWORK", NETWORK + suffix),
            "ENS_HARNESS_SCOPE": os.environ.get("ENS_HARNESS_SCOPE", "1" + suffix),
            "ENS_COMPOSE_PROJECT": os.environ.get("ENS_COMPOSE_PROJECT", PROJECT + suffix)}


def docker_gid() -> str:
    """容器里看到的 socket 属组。macOS 上和宿主机看到的不一样，所以进容器查。"""
    return run("docker", "run", "--rm", "--network", "none", "-v", f"{SOCKET}:{SOCKET}",
               "ens-services:dev", "stat", "-c", "%g", SOCKET).stdout.strip()


def remove_stray_network(name: str) -> None:
    """开发时手动起的沙箱服务建的网络，compose 不认，没人用就删掉重建。"""
    found = run("docker", "network", "inspect", "--format",
                '{{index .Labels "com.docker.compose.project"}}|{{index .Labels "ens.control"}}', name, check=False)
    if found.returncode == 0 and found.stdout.strip() == "|1":
        run("docker", "network", "rm", name)


def up(replace_key: bool = False, mock: bool = False, subscription: bool = False,
       max_usage: float = MAX_USAGE) -> None:
    repository()
    if mock and replace_key:
        sys.exit("--mock 不使用 API key，不能和 --key 一起用")
    check_mode(mock, subscription)
    check_docker()
    check_engine(mock)
    prepare(replace_key, mock, subscription)
    if mock:
        print(MOCK_NOTE, flush=True)
    if subscription:
        print(f"{SUBSCRIPTION_NOTE}。会消耗你的订阅额度，只供本人使用", flush=True)
        if upstream := os.environ.get("ENS_SUBSCRIPTION_UPSTREAM"):
            print(f"警告：上游被 ENS_SUBSCRIPTION_UPSTREAM 改成了 {upstream}，登录凭证会发给它", flush=True)
    build_images()
    env = {**settings(), "ENS_DOCKER_GID": docker_gid()}
    if subscription:
        env["ENS_SUBSCRIPTION_UPSTREAM"] = os.environ.get("ENS_SUBSCRIPTION_UPSTREAM", "")
    if any("'" in v for v in env.values()):
        sys.exit("ENS_HOME 等设置里不能有单引号")
    write_private(home() / "compose.env", "".join(f"{k}='{v}'\n" for k, v in env.items()))
    remove_stray_network(env["ENS_HARNESS_NETWORK"])
    print("启动服务……（首次要下载镜像并建库，可能需要几分钟）", flush=True)
    if compose("up", "-d", "--wait", "--wait-timeout", "600", "--remove-orphans",
               check=False, capture=False).returncode:
        sys.exit(f"启动失败。查看日志：docker compose --env-file {home() / 'compose.env'} "
                 f"{' '.join(compose_files())} logs")
    if subscription:
        call("POST", "/v1/usage", {"max_usage": max_usage})  # 每次 up 重新起算
        print(f"订阅用量自现在起最多涨 {max_usage:g} 个百分点（响应里有用量数据时）")
    print('已启动。打开网页：uv run ens web；或命令行新建任务：uv run ens new "目标" --budget 5（停止：uv run ens down）')


def leftovers(scope: str) -> tuple[list[str], list[str]]:
    """本套服务的 harness 和沙箱：容器，网络。"""
    containers = run("docker", "ps", "-aq", "--filter", f"label=ens.harness={scope}").stdout.split()
    database, networks = home() / "kernel" / "kernel.db", []
    if database.is_file():
        # 沙箱标签里的 run_id 带内核库标识，别的实例的不动
        with contextlib.closing(sqlite3.connect(database)) as db:
            mine = f"-{db.execute('SELECT id FROM instance').fetchone()[0]}-"
        for found, command in ((containers, ("ps", "-a")), (networks, ("network", "ls"))):
            rows = run("docker", *command, "--filter", "label=ens.managed=1",
                       "--format", '{{.ID}} {{.Label "ens.run_id"}}').stdout.splitlines()
            found += [r.split()[0] for r in rows if mine in r]
    return containers, networks


def down() -> None:
    repository()
    check_docker()
    path = home() / "compose.env"
    if not path.is_file():
        return print("没有用 ens up 启动过，无需停止")
    saved = dict(line.split("=", 1) for line in path.read_text().splitlines() if "=" in line)
    scope = os.environ.get("ENS_HARNESS_SCOPE", saved["ENS_HARNESS_SCOPE"].strip("'"))
    compose("stop", "kernel", capture=False)  # 内核停止时清理 harness 和沙箱
    containers, networks = leftovers(scope)
    if containers:
        print(f"内核没清理完，删除遗留的 {len(containers)} 个容器")
        run("docker", "rm", "-f", "-v", *containers)
    if networks:
        run("docker", "network", "rm", *networks)
    compose("down", "--remove-orphans", capture=False)
    if any(leftovers(scope)):
        sys.exit("还有遗留的 harness 或沙箱容器，请用 docker ps -a 检查")
    print(f"已停止，数据保留在 {home()} 和 Docker 卷里")
