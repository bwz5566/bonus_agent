"""
title: 奖金计算数据表直传
author: bonus_agent_ops
version: 2.1.0
description: 将本人选定的表格和制度原件直传到奖金计算服务，大附件分段传输并核对完整摘要。
requirements: httpx
"""

# Derived from the team's Open WebUI uploader in 69532d4. This file must
# work as a single import in Open WebUI. No shell or credential in tool output.
import base64
import contextlib
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
from typing import Optional
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field

_MCP_LIMIT = (6 * 1024**2 - 64 * 1024) * 3 // 4
_PART = 3 * 1024**2


def _storage():
    for prefix in ("open_webui", "apps.webui"):
        try:
            files = __import__(f"{prefix}.models.files", fromlist=["Files"]).Files
        except (ImportError, AttributeError):
            continue
        try:
            storage = __import__(f"{prefix}.storage.provider", fromlist=["Storage"]).Storage
        except (ImportError, AttributeError):
            storage = None
        return files, storage
    return None, None


class _Selection(Exception):
    pass


class _BeforeUpload(Exception):
    """Connection failure before any attachment left the WebUI."""


def _json(**fields):
    return json.dumps(fields, ensure_ascii=False)


def _client(timeout):
    return httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False)


def _name(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 160 or value.strip() != value
            or value in (".", "..") or re.search(r'[<>:"/\\|?*\x00-\x1f]', value)):
        raise _Selection("附件名为空或包含路径，请用普通文件名重新上传。")
    return value


def _digest(stream):
    digest = hashlib.sha256()
    total = 0
    while chunk := stream.read(1024 * 1024):
        total += len(chunk)
        digest.update(chunk)
        if total > 50 * 1024**2:
            raise _Selection("单个附件超过核算服务的 50 MiB 限制。")
    if not total:
        raise _Selection("存在空附件，请检查原件。")
    stream.seek(0)
    return digest.hexdigest(), total


class Tools:
    class Valves(BaseModel):
        base_url: str = Field("", description="受信任的内部网页服务根地址，本机回环 HTTP 或 HTTPS")
        username: str = Field("", description="核算服务 editor 账号")
        password: str = Field("", repr=False, description="核算服务口令",
                              json_schema_extra={"input": {"type": "password"}})
        openwebui_user_id: str = Field("", description="授权使用这个账号的 Open WebUI 用户 ID")
        timeout_seconds: int = Field(120, ge=10, le=1800)
        prefer_mcp: bool = Field(False, description="优先使用对话中已绑定的奖金 MCP，大文件需服务端支持分段")

    def __init__(self):
        self.valves = self.Valves()

    async def _entries(self, user, files, metadata, names, include_history):
        uid = self.valves.openwebui_user_id.strip()
        if not uid or not isinstance(user, dict) or user.get("id") != uid:
            raise _Selection("请管理员核对当前 Open WebUI 用户和工具配置的用户 ID。")
        if include_history:
            raise _Selection("请在本条消息重新附上要上传的原件，以免混入旧批次材料。")
        current = files if files is not None else (metadata or {}).get("files")
        if not isinstance(current, list) or not current:
            raise _Selection("当前消息没有附件。请从本机选择原始附件上传后再试。")
        Files, Storage = _storage()
        found, seen = {}, set()
        for item in current:
            if not isinstance(item, dict):
                raise _Selection("当前消息的附件清单不完整。")
            obj = item.get("file") if isinstance(item.get("file"), dict) else {}
            fid = item.get("id") or obj.get("id")
            if (not Files or not isinstance(fid, str) or not fid or item.get("type") == "filesystem"
                    or item.get("machine_id") or obj.get("machine_id")):
                raise _Selection("仅支持当前用户已上传的原件。请先将“我的机器”文件作为普通附件添加到本条消息。")
            if fid in seen:
                continue
            seen.add(fid)
            rec = Files.get_file_by_id(fid)
            if inspect.isawaitable(rec):
                rec = await rec
            if not rec or getattr(rec, "user_id", None) != uid or getattr(rec, "id", None) != fid:
                raise _Selection("无法确认附件属于当前用户，未发送任何文件。")
            meta = rec.meta if isinstance(getattr(rec, "meta", None), dict) else {}
            name = _name(meta.get("name") or getattr(rec, "filename", None))
            if name.casefold() in found:
                raise _Selection("当前消息含有同名附件，请改成不同文件名后重新上传。")
            found[name.casefold()] = (name, rec.path)
        if names is not None:
            if not isinstance(names, list) or not names:
                raise _Selection("请明确选择附件名，或不传文件名以选择本条消息全部附件。")
            wanted = {_name(n).casefold() for n in names}
            if not wanted <= found.keys():
                raise _Selection("有指定文件不在本条消息中，未发送任何文件。")
            found = {k: r for k, r in found.items() if k in wanted}
        selected = []
        for name, stored in found.values():
            if not stored:
                raise _Selection("存储中找不到原件，请重新上传。")
            if not os.path.isfile(stored) and Storage:
                stored = Storage.get_file(stored)
                if inspect.isawaitable(stored):
                    stored = await stored
            path = Path(stored)
            if path.is_symlink() or not path.is_file():
                raise _Selection("存储中无法读取原件，请重新上传。")
            selected.append((name, path))
        return selected

    async def list_chat_files(self, include_history: bool = False, __files__: Optional[list] = None,
                              __metadata__: Optional[dict] = None, __user__: Optional[dict] = None) -> str:
        """列出本条消息里本人已上传的附件名称和字节数。"""
        try:
            entries = await self._entries(__user__, __files__, __metadata__, None, include_history)
            return _json(ok=True, count=len(entries),
                         files=[dict(name=n, bytes=p.stat().st_size) for n, p in entries])
        except _Selection as exc:
            return _json(ok=False, error=str(exc))
        except Exception:
            return _json(ok=False, error="无法读取当前附件。请检查存储权限。")

    def _destination(self):
        cfg = self.valves
        base = cfg.base_url.strip().rstrip("/")
        dest = urlsplit(base)
        if (not cfg.username or not cfg.password or not dest.hostname or dest.username is not None
                or dest.password is not None or dest.path or dest.query or dest.fragment
                or not (dest.scheme == "https" or (dest.scheme == "http" and
                          dest.hostname in {"127.0.0.1", "::1", "localhost"}))):
            raise _Selection("请配置受信的独立网页服务根地址和登录账号。MCP 代理无法处理网页登录。")
        return base

    async def import_bonus_tables(self, filenames: list[str], __files__: Optional[list] = None,
                                  __metadata__: Optional[dict] = None, __user__: Optional[dict] = None) -> str:
        """仅传本人明确选择的 CSV、XLSX、PPTX、DOCX、MD、TXT 计算原件。大文件自动分段，不传参考答案。"""
        import asyncio
        try:
            if not filenames:
                raise _Selection("请明确列出本次计算需要的数据表。")
            entries = await self._entries(__user__, __files__, __metadata__, filenames, False)
            if any(Path(n).suffix.lower() not in {".csv", ".xlsx", ".pptx", ".docx", ".txt", ".md"} for n, _ in entries):
                raise _Selection("仅接受 XLSX、CSV、PPTX、DOCX、TXT 和 MD 原件。")
            if self.valves.prefer_mcp:
                return await self._selected_mcp(entries, __metadata__, "")
            try:
                return await asyncio.to_thread(self._import, entries)
            except _BeforeUpload as exc:
                return await self._selected_mcp(entries, __metadata__, str(exc))
        except _Selection as exc:
            return _json(ok=False, error=str(exc))
        except Exception as exc:
            return _json(ok=False, error=f"核对直传文件或回执失败（{type(exc).__name__}）。请核对原件，暂勿计算。")

    @staticmethod
    def _receipt(info, name, sha, size):
        if (not isinstance(info, dict) or info.get("sha256") != sha or info.get("name") != name
                or not isinstance(info.get("source_id"), str)
                or not re.fullmatch("[0-9a-f]{64}", info["source_id"])
                or not isinstance(info.get("sheets"), dict)):
            raise _Selection("上传内容与本地文件不一致或回执不完整，请核对原件。")
        return dict(name=name, sha256=sha, bytes=size, source_id=info["source_id"], sheets=info["sheets"])

    async def _selected_mcp(self, entries, metadata, reason):
        # Only the live tool chosen for this chat. No credentials, URLs or IDs from model arguments.
        import asyncio
        metadata = metadata or {}
        tool = (metadata.get("tools") or {}).get("bonus_agent_bonus_import") or {}
        client = (metadata.get("mcp_clients") or {}).get("bonus_agent")
        send = tool.get("callable")
        prefix = reason + "。" if reason else ""
        if (tool.get("type") != "mcp" or not callable(send) or client is None
                or tool.get("client") is not client):
            raise _Selection(f"{prefix}本对话没有可核实的奖金 MCP 连接。请选中奖金核算工具，核对服务地址。")
        schema = (tool.get("spec") or {}).get("parameters") or {}
        if any(path.stat().st_size > _MCP_LIMIT for _, path in entries) and "part" not in schema.get("properties", {}):
            raise _Selection(f"{prefix}当前 MCP 未声明分段能力。请更新服务至 1.0.2 或以上，在新对话重试。未发送原件。")
        receipts = []
        for name, path in entries:
            with path.open("rb") as stream:
                sha, size = await asyncio.to_thread(_digest, stream)
                step = _PART if size > _MCP_LIMIT else size
                for off in range(0, size, step):
                    raw = await asyncio.to_thread(stream.read, min(step, size-off))
                    if len(raw) != min(step, size-off):
                        raise _Selection(f"{name} 在传输中变化，请重新选择原件。")
                    params = dict(name=name, content_base64=base64.b64encode(raw).decode("ascii"))
                    if size > _MCP_LIMIT:
                        params["part"] = dict(offset=off, size=size, sha256=sha)
                    try:
                        result = await send(**params)
                        if isinstance(result,list) and len(result)==1 and result[0].get("type")=="text":
                            result = result[0]["text"]
                        if isinstance(result,str):
                            result = json.loads(result)
                    except Exception as exc:
                        raise _Selection(f"{prefix}{name} 第 {off//step+1} 段没有取得 MCP 回执（{type(exc).__name__}）。") from None
                    if not isinstance(result,dict) or result.get("status") == "invalid":
                        raise _Selection(f"{prefix}奖金 MCP 无法读取 {name}（{size} 字节）。请核对原件格式及分段是否完整。")
                    if off + len(raw) < size and not (
                        result.get("status")=="receiving" and result.get("next_offset")==off+len(raw)
                        and result.get("size")==size and result.get("sha256")==sha and "source_id" not in result
                    ):
                        raise _Selection(f"{name} 第 {off//step+1} 段回执不一致，已中止。")
            receipts.append(dict(self._receipt(result,name,sha,size), parts=off//step+1))
        return _json(ok=True, tables=receipts, transport="bonus_agent_bonus_import", **({"notice": reason} if reason else {}))

    def _import(self, entries):
        base = self._destination()
        route = "/calculations/import"
        receipts = []
        with _client(self.valves.timeout_seconds) as session:
            try:
                login = session.post(base + "/login", data={"username": self.valves.username,
                                     "password": self.valves.password, "next": route}, follow_redirects=False)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                raise _BeforeUpload(f"网页直传登录地址无法连接（{type(exc).__name__}）") from None
            if (login.status_code != 303 or login.headers.get("location") != route
                    or "bonus_session" not in session.cookies):
                raise _Selection("计算服务登录失败。")
            access = session.get(base + route, follow_redirects=False)
            if access.status_code != 200:
                raise _Selection("账号不能导入数据表，请检查计算版本和绑定账号。")
            csrf = access.json()["csrf"]
            for name, path in entries:
                with path.open("rb") as stream:
                    sha, size = _digest(stream)
                    response = session.post(base + route, data={"csrf": csrf},
                                            files={"file": (name, stream, "application/octet-stream")},
                                            follow_redirects=False)
                    if response.status_code != 200:
                        raise _Selection(f"{name} 网页导入失败（HTTP {response.status_code}，{size} 字节），请检查文件格式、大小和权限。")
                    info = response.json()
                    receipts.append(self._receipt(info, name, sha, size))
        return _json(ok=True, tables=receipts)


class LegacyTools(Tools):
    """Historical case bridge for local compatibility tests. Not Open WebUI's Tools class."""

    async def upload_chat_files_to_bonus_case(
        self, case_id: str, filenames: Optional[list[str]] = None, area: str = "materials",
        include_history: bool = False, __files__: Optional[list] = None,
        __metadata__: Optional[dict] = None, __user__: Optional[dict] = None,
    ) -> str:
        """按附件名上传本条消息的原件。请勿选择参考答案。返回清单后核对整个案卷再确认材料。"""
        import asyncio
        try:
            if not re.fullmatch(r"[0-9a-f]{12}", case_id) or area != "materials":
                raise _Selection("需要有效案卷编号，仅允许输入材料。参考答案由经办人在独立网页单独保管。")
            entries = await self._entries(__user__, __files__, __metadata__, filenames, include_history)
            return await asyncio.to_thread(self._send, case_id, entries)
        except _Selection as exc:
            return _json(ok=False, error=str(exc))
        except Exception:
            return _json(ok=False, error="直传未能取得成功回执。请先核对案卷文件清单，再决定是否重传。")

    def _send(self, cid, entries):
        cfg = self.valves
        base = self._destination()
        route = f"/cases/{cid}"
        with contextlib.ExitStack() as stack:
            expected, parts = [], []
            for name, path in entries:
                source = stack.enter_context(path.open("rb"))
                sha, size = _digest(source)
                expected.append(dict(name=name, sha256=sha, bytes=size))
                parts.append(("files", (name, source, "application/octet-stream")))
            with _client(cfg.timeout_seconds) as session:
                login = session.post(base + "/login", data={"username": cfg.username,
                                     "password": cfg.password, "next": route}, follow_redirects=False)
                if (login.status_code != 303 or login.headers.get("location") != route
                        or "bonus_session" not in session.cookies):
                    raise _Selection("核算服务登录失败，请检查内部服务地址和账号。")
                page = session.get(base + route, follow_redirects=False)
                token = re.search(r"""name=['"]csrf['"]\s+value=['"]([^'"]+)['"]""", page.text)
                if page.status_code != 200 or not token:
                    raise _Selection("案卷不可编辑。请检查案卷编号及登录权限。")
                receipt = session.post(base + route + "/materials", data={"csrf": token[1]},
                                       files=parts, headers={"X-Bonus-Materials": "add-only"}, follow_redirects=False)
                if receipt.status_code != 303 or receipt.headers.get("location", "").split("?", 1)[0] != route:
                    raise _Selection("服务没有确认收到附件。请核对案卷和原件，不能直接开始计算。")
        return _json(ok=True, case_id=cid, area="materials", uploaded_count=len(expected),
                     expected_files=expected, verified=False,
                     next_step="用 bonus_inspect_materials 核对原计划完整清单，确认文件名、字节数和摘要一致，再调用 bonus_finalize_materials。")
