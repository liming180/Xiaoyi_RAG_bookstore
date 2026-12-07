"""上传文件落盘：只接受 UTF-8 的 .md / .txt。"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from ..config import get_settings

ALLOWED_EXTENSIONS = (".md", ".txt")
MAX_BYTES = 2 * 1024 * 1024

REASON_EXT = "只接受 .md / .txt 文件"
REASON_SIZE = "文件超过 2MB"
REASON_EMPTY = "文件没有正文"
REASON_ENCODING = "文件编码不是 UTF-8"

_UNSAFE = re.compile(r"[^0-9A-Za-z._\-\u4e00-\u9fff]+")


def safe_filename(name: str) -> str:
    """只保留最后一段文件名，并替换文件系统敏感字符。"""
    raw = (name or "").replace("\\", "/").split("/")[-1].strip()
    if not raw:
        return ""
    cleaned = _UNSAFE.sub("_", raw)
    return cleaned[:180]


def decode_utf8(data: bytes) -> str:
    return data.decode("utf-8", errors="strict")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def storage_root() -> Path:
    root = Path(get_settings().storage_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def save(user_id: int, doc_id: str, filename: str, data: bytes) -> str:
    """返回相对 storage_root 的存储键。"""
    root = storage_root()
    folder = root / "documents" / str(user_id) / str(doc_id)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / safe_filename(filename)
    # 双重兜底：文件名已经被清洗过，这里再校验一次最终路径。
    if not str(target.resolve()).startswith(str(root)):
        raise ValueError("非法存储路径")
    target.write_bytes(data)
    return str(target.relative_to(root)).replace("\\", "/")


def read_text(storage_key: str) -> str:
    path = storage_root() / storage_key
    return path.read_text(encoding="utf-8")


def delete(storage_key: str) -> None:
    path = storage_root() / storage_key
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
