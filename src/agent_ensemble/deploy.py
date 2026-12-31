"""ens up / ens down：用 Docker Compose 启停全部服务（deploy/compose.yaml）。"""

import contextlib
import getpass
import hashlib
import os
import secrets
import sqlite3
import subprocess
import sys
from pathlib import Path

from .cli import home, port
from .sandbox.harness import NETWORK
from .tokens import load_or_create

PROJECT = "agent-ensemble"
SOCKET = "/var/run/docker.sock"
IMAGES = ("harness", "coding", "services")


def repository() -> Path:
    root = Path(__file__).resolve().parents[2]
    if not (root / "deploy" / "compose.yaml").is_file():
        sys.exit("找不到仓库里的 deploy 目录。请在克隆的仓库里运行：uv run ens")
    return root


def run(*args: str, check: bool = True, capture: bool = True) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC_")}  # 子进程用不到 key
    try:
        done = subprocess.run(args, env={**env, "ENS_HOME": str(home().resolve())},
                              capture_output=capture, text=True)
    except OSError as e:
        sys.exit(f"运行不了 {args[0]}：{e.strerror}")
    if check and done.returncode:
        sys.exit(f"命令失败：{' '.join(args)}\n{done.stderr or ''}".rstrip())
    return done


def compose(*args: str, **kw) -> subprocess.CompletedProcess:
    return run("docker", "compose", "--env-file", str(home().resolve() / "compose.env"),
               "-f", str(repository() / "deploy" / "compose.yaml"), *args, **kw)


def check_docker() -> None:
    if run("docker", "version", check=False).returncode:
        sys.exit("连不上 Docker。请确认已安装并启动，且当前用户能运行 docker version")
    if run("docker", "compose", "version", check=False).returncode:
        sys.exit("缺少 Docker Compose，请安装 docker compose 插件")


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


def prepare(replace_key: bool) -> None:
    """建目录，生成缺少的凭证，写给 compose 的环境文件。"""
    root = home().resolve()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root.chmod(0o700)
    private = root / "secrets"
    for path in (private, root / "kernel", root / "artifacts", root / "sandbox", root / "memory"):
        path.mkdir(exist_ok=True, mode=0o700)
    key = api_key(private / "anthropic-api-key", replace_key)
    load_or_create(root / "token")
    load_or_create(private / "sandbox-admin-token")
    load_or_create(private / "memory-admin-token")
    admin = private / "proxy-admin-key"
    if not admin.exists():
        write_private(admin, "sk-" + secrets.token_hex(24))  # LiteLLM 要求 sk- 开头
    admin_key = admin.read_text().strip()
    password = load_or_create(private / "db-password")
    write_private(private / "postgres.env", f"POSTGRES_PASSWORD='{password}'\n")
    env = {"ANTHROPIC_API_KEY": key, "LITELLM_MASTER_KEY": admin_key,
           "DATABASE_URL": f"postgresql://postgres:{password}@postgres:5432/litellm"}
    if base := os.environ.get("ANTHROPIC_API_BASE"):  # 不设则用官方地址
        env["ANTHROPIC_API_BASE"] = base
    write_private(private / "litellm.env", "".join(f"{k}='{v}'\n" for k, v in env.items()))
    # 单个文件挂进目录挂载里时要有落脚点，先建好免得由 Docker 建成 root 的
    for folder, names in (("kernel", ("token", "sandbox-admin-token", "memory-admin-token", "proxy-admin-key")),
                          ("sandbox", ("sandbox-admin-token",)), ("memory", ("memory-admin-token",))):
        for name in names:
            os.close(os.open(root / folder / name, os.O_WRONLY | os.O_CREAT, 0o600))
    (root / "kernel" / "artifacts").mkdir(exist_ok=True, mode=0o700)


def source_hash(name: str) -> str:
    """镜像的构建输入变了就要重建。"""
    root = repository()
    files = [root / "images" / name / "Dockerfile"]
    if name != "coding":
        files += [root / "pyproject.toml", root / "uv.lock", *sorted((root / "src").rglob("*.py"))]
    digest = hashlib.sha256()
    for path in files:
        digest.update(f"{path.relative_to(root)}\0{hashlib.sha256(path.read_bytes()).hexdigest()}\n".encode())
    return digest.hexdigest()[:16]


def build_images() -> None:
    args = []
    if proxy := os.environ.get("HTTPS_PROXY"):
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
    return {"ENS_HOME": str(home().resolve()), "ENS_UID": str(os.getuid()), "ENS_GID": str(os.getgid()),
            "ENS_KERNEL_PORT": str(port()),
            "ENS_HARNESS_NETWORK": os.environ.get("ENS_HARNESS_NETWORK", NETWORK),
            "ENS_HARNESS_SCOPE": os.environ.get("ENS_HARNESS_SCOPE", "1"),
            "ENS_COMPOSE_PROJECT": os.environ.get("ENS_COMPOSE_PROJECT", PROJECT)}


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


def up(replace_key: bool = False) -> None:
    repository()
    check_docker()
    prepare(replace_key)
    build_images()
    env = {**settings(), "ENS_DOCKER_GID": docker_gid()}
    if any("'" in v for v in env.values()):
        sys.exit("ENS_HOME 等设置里不能有单引号")
    write_private(home() / "compose.env", "".join(f"{k}='{v}'\n" for k, v in env.items()))
    remove_stray_network(env["ENS_HARNESS_NETWORK"])
    print("启动服务……（首次要下载镜像并建库，可能需要几分钟）", flush=True)
    if compose("up", "-d", "--wait", "--wait-timeout", "600", "--remove-orphans",
               check=False, capture=False).returncode:
        sys.exit(f"启动失败。查看日志：docker compose --env-file {home() / 'compose.env'} "
                 f"-f {repository() / 'deploy' / 'compose.yaml'} logs")
    print('已启动。新建任务：uv run ens new "目标" --budget 5（停止：uv run ens down）')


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
