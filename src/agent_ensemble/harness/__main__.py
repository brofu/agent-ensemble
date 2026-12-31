"""执行一次 Run：从标准输入读运行包。python -m agent_ensemble.harness"""

import argparse
import asyncio
import sys
from pathlib import Path

from .run import execute, load_packet


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m agent_ensemble.harness")
    parser.add_argument("--dir", type=Path, help="工作目录和配置目录放在这里，默认用临时目录")
    parser.add_argument("--max-retries", type=int, help="模型请求的重试次数，默认用 CLI 的默认值")
    args = parser.parse_args()
    try:
        packet = load_packet(sys.stdin.buffer.read())
    except ValueError as e:
        print(f"运行包有误：{e}", file=sys.stderr)
        sys.exit(2)
    sys.exit(asyncio.run(execute(packet, args.dir, args.max_retries)))


if __name__ == "__main__":
    main()
