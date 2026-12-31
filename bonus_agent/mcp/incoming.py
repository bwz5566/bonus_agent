"""Bounded sequential original-file receiver. Never publish a partial table."""
import os
import re
from pathlib import Path
from threading import Lock
from time import time

from bonus_core.calculator.tables import MAX_BYTES, label, require
from .calculator import digest, encode

PART_BYTES = 3 * 1024**2
_LIMIT = 4 * MAX_BYTES
_LOCK = Lock()


def receive(store, name, raw, part):
    label(name)
    require(Path(name).suffix.lower() in {".xlsx", ".csv", ".docx", ".pptx", ".txt", ".md"}
            and not re.search(r'[<>:"/\\|?*]', name), "请提供受支持的原件文件名。")
    require(isinstance(part,dict) and set(part)=={"size","offset","sha256"}, "需要原件的 size、offset、sha256。")
    size, offset, expected = part["size"], part["offset"], part["sha256"]
    require(type(size) is int and PART_BYTES < size <= MAX_BYTES
            and type(offset) is int and 0 <= offset < size and offset % PART_BYTES == 0
            and len(raw) == min(PART_BYTES, size-offset), "原件分段位置或长度不正确。")
    require(isinstance(expected,str) and re.fullmatch(r"[a-f0-9]{64}", expected), "原件摘要无效。")
    folder = store.root / "incoming"
    target = folder / (digest(encode([name, size, expected])) + ".part")
    with _LOCK:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        require(not folder.is_symlink(), "请检查分段存储目录。")
        used = 0
        for f in folder.glob("*.part"):
            if not re.fullmatch(r"[a-f0-9]{64}\.part", f.name) or f.is_symlink():
                continue
            stat = f.stat()
            if stat.st_mtime < time()-86400:
                f.unlink(missing_ok=True)
            else:
                used += stat.st_size
        require(not target.is_symlink(), "分段暂存文件无效。")
        present = target.stat().st_size if target.exists() else 0
        require(offset <= present, f"原件分段不连续，请从偏移 {present} 继续，或从头重传同一份原件。")
        if present > offset:
            with target.open("rb") as stream:
                stream.seek(offset)
                require(stream.read(len(raw)) == raw, "同一偏移已收到不同内容，请重新核对原件。")
        else:
            require(used + len(raw) <= _LIMIT, "本账号待合并文件过多，请先完成之前的上传。")
            with os.fdopen(os.open(target, os.O_APPEND | os.O_WRONLY | os.O_CREAT, 0o600), "ab") as stream:
                try:
                    stream.write(raw)
                    stream.flush()
                except OSError:
                    stream.truncate(offset)
                    raise
        if offset + len(raw) != size:
            return dict(status="receiving", next_offset=offset+len(raw), sha256=expected, size=size)
        whole = target.read_bytes()
        target.unlink()
    require(len(whole)==size and digest(whole)==expected, "分段合并摘要与原件不一致，未导入。请从头重传原件。")
    return store.import_bytes(name, whole)
