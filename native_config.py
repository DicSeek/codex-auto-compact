"""Opt-in, reversible configuration of Codex's own context guard. Never copy a full config to logs."""
import os
import re
import tempfile
from pathlib import Path

try:
    import tomllib
except ImportError:  # The monitor itself also runs on Python 3.9/3.10.
    tomllib = None

KEY = "model_auto_compact_token_limit"
MARKER = "# Codex Auto Compact managed token limit v2"
BLOCK = re.compile(re.escape(MARKER) + r"\r?\n" + KEY + r" = ([0-9]+)\r?\n")


def inspect(home):
    path = Path(home) / "config.toml"
    if path.is_symlink():
        raise ValueError("配置文件是链接，未修改。")
    if tomllib is None:
        raise ValueError("修改原生压缩设置需要便携版或 Python 3.11 以上版本。")
    try:
        original = path.read_bytes()
    except FileNotFoundError:
        original = b""
    text = original.decode("utf-8-sig")
    try:
        data = tomllib.loads(text)
    except ValueError:
        raise ValueError("当前配置无法解析，未修改。") from None
    match = BLOCK.match(text)
    if not match and MARKER in text:
        raise ValueError("托管配置已被手动编辑，请先核对。")
    return path, original, text, data.get(KEY), match


def configure(home, limit):
    """Only prepend/remove our canonical block. All other TOML bytes are preserved."""
    path, original, text, current, match = inspect(home)
    if current is not None and not match:
        raise ValueError("已存在用户设置的 model_auto_compact_token_limit，保留原值。")
    if limit is not None and (type(limit) is not int or not 4096 <= limit <= 10**10):
        raise ValueError("原生压缩阈值需为 4096 到 10000000000 之间的整数。")
    if not match and limit is None:
        return False
    body = text[match.end():] if match else text
    newline = "\r\n" if "\r\n" in text else "\n"
    if limit is not None:
        body = f"{MARKER}{newline}{KEY} = {limit}{newline}" + body
    if tomllib.loads(body).get(KEY) != limit:
        raise ValueError("原生阈值校验失败，未修改。")
    updated = body.encode("utf-8-sig" if original.startswith(b"\xef\xbb\xbf") else "utf-8")
    if updated == original:
        return False
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".compact-", delete=False) as stream:
            tmp = Path(stream.name)
            stream.write(updated)
            stream.flush()
            os.fsync(stream.fileno())
        if path.is_symlink() or (path.read_bytes() if path.exists() else b"") != original:
            raise ValueError("配置同时被其他程序修改，请重新检查。")
        os.replace(tmp, path)
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)
    return True

