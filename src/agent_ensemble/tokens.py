"""存放在本机文件里的长期凭证。"""

import os
import secrets
from pathlib import Path


def load_or_create(path: Path) -> str:
    """读取凭证，首次使用时生成。文件仅本人可读。"""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return path.read_text().strip()
    token = secrets.token_urlsafe(32)
    with os.fdopen(fd, "w") as f:
        f.write(token)
    return token
