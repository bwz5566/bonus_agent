"""One cumulative external-author receipt per case, separate from usage.json.

The caller owns the case gate across processes and supplies the path, never
the remote client. Only the current state is replayable. A reservation stays
open until its own request reports usage or proves it was never dispatched.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import stat
import threading

from bonus_agent.infra.atomic import output_reader, write_text


_FIELDS = {"ledger_id", "sequence", "stage", "used", "reserved", "run_id", "node_id"}
_LOCK = threading.RLock()
_MAX_BYTES = 16384


def _path(path: Path) -> Path:
    try:
        path = Path(path)
    except (TypeError, ValueError):
        raise ValueError("外部编制账本路径无效。") from None
    if (not path.name or path.suffix.lower() != ".json" or path.name.casefold() == "usage.json"
            or path.anchor.startswith(("\\\\", "//")) or re.match(r"(?i)(con|prn|aux|nul|com\d|lpt\d)\.", path.name)
            or ".." in path.parts or "\0" in str(path) or ":" in path.name or "\\" in path.name):
        raise ValueError("外部编制账本需使用独立的 JSON 文件。")
    # Also reject dangling links. Treating them as new ledgers resets usage.
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            raise ValueError("无法检查外部编制账本路径。") from None
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or (part == path and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))
                or (part != path and not stat.S_ISDIR(info.st_mode))):
            raise ValueError("外部编制账本路径包含链接或异常文件。")
    return path


def _count(value):
    return type(value) is int and value >= 0


def _validate(entry):
    if (type(entry) is not dict or entry.keys() != _FIELDS
            or type(entry["ledger_id"]) is not str or not re.fullmatch("[a-f0-9]{32}", entry["ledger_id"])
            or not all(_count(entry[k]) for k in ("sequence", "used", "reserved"))
            or not all(type(entry[k]) is str for k in ("stage", "run_id", "node_id"))):
        raise ValueError("外部编制账本字段无效，请核实累计用量。")
    if entry["stage"] == "sync":
        if entry["sequence"] or entry["reserved"] or entry["run_id"] or entry["node_id"]:
            raise ValueError("首次同步只允许登记历史已报告用量。")
    elif (entry["stage"] not in ("reserve", "settle") or not entry["sequence"]
          or (entry["stage"] == "reserve") != bool(entry["reserved"])
          or not all(re.fullmatch("[A-Za-z0-9_-]{1,128}", entry[k]) for k in ("run_id", "node_id"))):
        raise ValueError("外部编制用量的阶段、预留或节点编号无效。")
    return entry


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("外部编制账本含重复字段。")
    return result


def _read(path):
    def bounded_read(path):
        with path.open("rb") as stream:
            return stream.read(_MAX_BYTES + 1)
    try:
        raw = output_reader()(bounded_read, path)
        if len(raw) > _MAX_BYTES:
            raise ValueError
        return _validate(json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields))
    except FileNotFoundError:
        return None
    except (ValueError, OSError, RecursionError):
        raise ValueError("外部编制账本损坏或无法读取，请先核对，未重置用量。") from None


def read_meter(path: Path) -> dict | None:
    """Read the last durable receipt without creating a file or releasing funds."""
    with _LOCK:
        return _read(_path(path))


def update_meter(path: Path, *, ledger_id, sequence, stage, used, reserved,
                 run_id, node_id, remaining) -> dict:
    """Accept a snapshot, never a delta. Remaining is server-only headroom."""
    entry = _validate(dict(ledger_id=ledger_id, sequence=sequence, stage=stage, used=used,
                           reserved=reserved, run_id=run_id, node_id=node_id))
    if remaining is not None and not _count(remaining):
        raise ValueError("核算服务的剩余额度无效。")
    with _LOCK:
        path = _path(path)
        prior = _read(path)
        if entry == prior:
            return prior
        if prior and (ledger_id != prior["ledger_id"] or used < prior["used"]):
            raise ValueError("外部编制账本身份不一致或累计用量回退，请先核对。")
        if stage == "sync":
            if prior:
                raise ValueError("已有编制记录，不能用历史用量覆盖。")
        elif stage == "reserve":
            expected = prior["sequence"] + 1 if prior else 1
            if sequence != expected or prior and prior["stage"] == "reserve":
                raise ValueError("请求序号不连续，或上一请求仍有未核清的预留。")
            if prior and used != prior["used"]:
                raise ValueError("本次预留的历史用量与上一笔已记录用量不一致。")
            if remaining is not None and used + reserved > remaining:
                raise ValueError("核算服务余额不足以覆盖外部编制的累计用量和本次预留。")
        elif (not prior or prior["stage"] != "reserve"
              or any(prior[k] != entry[k] for k in ("sequence", "run_id", "node_id"))):
            raise ValueError("未找到同一任务、节点及请求编号下的有效预留。")
        # A settled overrun is a real charge. Never reject it based on the
        # estimate or remaining headroom. Subsequent reservations must stop.
        body = json.dumps(entry, ensure_ascii=True, separators=(",", ":")) + "\n"
        if len(body) > _MAX_BYTES:
            raise ValueError("外部编制账本字段过长。")
        try:
            write_text(path, body)
        except OSError:
            raise ValueError("无法保存外部编制用量，请先核对账本。") from None
        return entry


def view_meter(entry: dict) -> dict:
    """Only the worker can compare the hash to its private ledger identity."""
    _validate(entry)
    return {k: entry[k] for k in ("sequence", "stage", "used", "reserved")} | {
        "ledger_fingerprint": hashlib.sha256(entry["ledger_id"].encode("ascii")).hexdigest()
    }
