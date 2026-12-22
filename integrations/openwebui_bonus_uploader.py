"""
title: 奖金案卷附件直传工具
author: bonus_agent_ops
version: 1.2.0
description: 读取 Open WebUI 已自动解密上传的原始附件（同时兼容普通模式与「我的机器」filesystem 模式），以二进制流批量转发至 bonus-agent 案卷，并在客户端计算 SHA-256 返回 bonus_finalize_materials 所需的 expected_files 清单。
requirements: requests
"""

import contextlib
import hashlib
import json
import os
import re
import urllib.parse
from typing import Any, Optional

import requests
from pydantic import BaseModel, Field


def _import_open_webui_helpers():
    Files = Chats = Storage = None
    for prefix in ("open_webui", "apps.webui"):
        if Files is None:
            try:
                mod = __import__(f"{prefix}.models.files", fromlist=["Files"])
                Files = getattr(mod, "Files", None)
            except Exception:
                pass
        if Chats is None:
            try:
                mod = __import__(f"{prefix}.models.chats", fromlist=["Chats"])
                Chats = getattr(mod, "Chats", None)
            except Exception:
                pass
        if Storage is None:
            try:
                mod = __import__(f"{prefix}.storage.provider", fromlist=["Storage"])
                Storage = getattr(mod, "Storage", None)
            except Exception:
                pass
    return Files, Chats, Storage


class Tools:
    class Valves(BaseModel):
        base_url: str = Field(
            default="",
            description="bonus-agent 服务根地址（不要带末尾斜杠，仅使用受保护的内网或 HTTPS）",
        )
        username: str = Field(
            default="",
            description="bonus-agent 登录账号（需具备 editor 角色）",
        )
        password: str = Field(
            default="",
            description="bonus-agent 登录口令",
            json_schema_extra={"input": {"type": "password"}},
        )
        timeout_seconds: int = Field(default=120, description="HTTP 上传超时时间（秒）")

    def __init__(self):
        self.valves = self.Valves()

    def _resolve_file_entry(self, item: Any, Files: Any, Storage: Any) -> Optional[dict[str, Any]]:
        if not isinstance(item, dict):
            return None
        file_obj = item.get("file") if isinstance(item.get("file"), dict) else {}
        item_type = str(item.get("type") or "").strip().lower()
        machine_id = str(item.get("machine_id") or file_obj.get("machine_id") or "").strip()
        fid = item.get("id") or file_obj.get("id")
        meta = file_obj.get("meta") if isinstance(file_obj.get("meta"), dict) else {}
        name = item.get("name") or meta.get("name") or file_obj.get("filename") or item.get("filename")
        path = item.get("path") or file_obj.get("path")
        size = item.get("size") or file_obj.get("size") or 0

        if fid and item_type != "filesystem" and Files is not None:
            try:
                rec = Files.get_file_by_id(fid)
                if rec is not None:
                    if getattr(rec, "path", None):
                        path = rec.path
                    rec_meta = getattr(rec, "meta", None)
                    if isinstance(rec_meta, dict) and rec_meta.get("name"):
                        name = rec_meta["name"]
                    elif not name and getattr(rec, "filename", None):
                        name = rec.filename
            except Exception:
                pass

        if path and not os.path.isfile(path) and Storage is not None and item_type != "filesystem":
            try:
                resolved = Storage.get_file(path)
                if resolved and os.path.isfile(resolved):
                    path = resolved
            except Exception:
                pass

        if path and os.path.isfile(path):
            clean = os.path.basename(str(name or path)).strip() or os.path.basename(path)
            return {"id": str(fid or ""), "name": clean, "path": path,
                    "bytes": os.path.getsize(path), "location": "local", "machine_id": machine_id}

        if path and (item_type == "filesystem" or machine_id):
            clean = os.path.basename(str(name or path)).strip() or os.path.basename(path)
            return {"id": str(fid or path), "name": clean, "path": str(path),
                    "bytes": int(size or 0), "location": "machine", "machine_id": machine_id}
        return None

    def _extract_chat_id(self, __metadata__=None, __chat_id__=None) -> str:
        if isinstance(__metadata__, dict):
            cid = __metadata__.get("chat_id") or __metadata__.get("session_id")
            if cid:
                return str(cid).strip()
        return str(__chat_id__ or "").strip()

    def _collect_chat_files(self, __files__=None, __messages__=None, __metadata__=None,
                            __chat_id__=None, include_history=False):
        Files, Chats, Storage = _import_open_webui_helpers()
        chat_id = self._extract_chat_id(__metadata__, __chat_id__)

        def resolve_batch(items):
            out, seen = [], set()
            for it in items:
                r = self._resolve_file_entry(it, Files, Storage)
                if not r:
                    continue
                key = f"{r['location']}:{r['path'] or r['id']}"
                if key in seen:
                    continue
                seen.add(key)
                out.append(r)
            return out

        current_items = []
        if isinstance(__files__, list):
            current_items.extend(__files__)
        if isinstance(__metadata__, dict) and isinstance(__metadata__.get("files"), list):
            current_items.extend(__metadata__["files"])
        current_batch = resolve_batch(current_items)
        if current_batch and not include_history:
            return current_batch, chat_id

        batches = []
        if isinstance(__messages__, list):
            for msg in __messages__:
                if isinstance(msg, dict) and isinstance(msg.get("files"), list) and msg["files"]:
                    batches.append(msg["files"])

        if chat_id and Chats is not None:
            try:
                rec = Chats.get_chat_by_id(chat_id)
                data = getattr(rec, "chat", None)
                if isinstance(data, dict):
                    if isinstance(data.get("files"), list) and data["files"]:
                        batches.append(data["files"])
                    if isinstance(data.get("messages"), list):
                        for msg in data["messages"]:
                            if isinstance(msg, dict) and isinstance(msg.get("files"), list) and msg["files"]:
                                batches.append(msg["files"])
                    hist = data.get("history")
                    if isinstance(hist, dict) and isinstance(hist.get("messages"), dict):
                        ordered = sorted(hist["messages"].values(),
                                         key=lambda m: m.get("timestamp", 0) if isinstance(m, dict) else 0)
                        for msg in ordered:
                            if isinstance(msg, dict) and isinstance(msg.get("files"), list) and msg["files"]:
                                batches.append(msg["files"])
            except Exception:
                pass

        if include_history:
            merged = list(current_items)
            for b in batches:
                merged.extend(b)
            return resolve_batch(merged), chat_id

        for b in reversed(batches):
            r = resolve_batch(b)
            if r:
                return r, chat_id
        return current_batch, chat_id

    def _build_machine_upload_command(self, cid, area, selected) -> str:
        payload = {
            "base": self.valves.base_url.rstrip("/"),
            "username": self.valves.username,
            "password": self.valves.password,
            "cid": cid, "area": area,
            "timeout": max(10, int(self.valves.timeout_seconds or 120)),
            "files": [{"path": f["path"], "name": f["name"]} for f in selected],
        }
        payload_json = json.dumps(payload, ensure_ascii=False)
        return f"""python3 - <<'PY'
import hashlib, http.cookiejar, json, os, re, urllib.error, urllib.parse, urllib.request, uuid
cfg = json.loads({payload_json!r})
base, cid, area, timeout = cfg["base"], cfg["cid"], cfg["area"], cfg["timeout"]
missing = [f["path"] for f in cfg["files"] if not os.path.isfile(f["path"])]
if missing:
    print(json.dumps({{"ok": False, "error": "工作区缺少文件", "missing": missing}}, ensure_ascii=False)); raise SystemExit(1)
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
try:
    login = urllib.parse.urlencode({{"username": cfg["username"], "password": cfg["password"], "next": f"/cases/{{cid}}"}}).encode()
    r1 = opener.open(urllib.request.Request(f"{{base}}/login", data=login), timeout=timeout)
    if "/login" in r1.geturl():
        print(json.dumps({{"ok": False, "error": "登录 bonus-agent 失败"}}, ensure_ascii=False)); raise SystemExit(1)
    m = re.search(r"name=['\\"]csrf['\\"]\\s+value=['\\"]([^'\\"]+)['\\"]", r1.read().decode("utf-8", "replace"))
    if not m:
        print(json.dumps({{"ok": False, "error": "未获取到 CSRF，可能案卷正在运行"}}, ensure_ascii=False)); raise SystemExit(1)
    boundary = "----BonusUpload" + uuid.uuid4().hex
    parts = [f'--{{boundary}}\\r\\nContent-Disposition: form-data; name="csrf"\\r\\n\\r\\n{{m.group(1)}}\\r\\n'.encode()]
    expected = []
    for it in cfg["files"]:
        fn = it["name"].replace("\\\\", "_").replace('"', "_")
        raw = open(it["path"], "rb").read()
        parts.append(f'--{{boundary}}\\r\\nContent-Disposition: form-data; name="files"; filename="{{fn}}"\\r\\nContent-Type: application/octet-stream\\r\\n\\r\\n'.encode() + raw + b"\\r\\n")
        expected.append({{"name": fn, "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}})
    parts.append(f"--{{boundary}}--\\r\\n".encode())
    req = urllib.request.Request(f"{{base}}/cases/{{cid}}/{{area}}", data=b"".join(parts),
                                 headers={{"Content-Type": f"multipart/form-data; boundary={{boundary}}"}})
    r2 = opener.open(req, timeout=timeout)
    msg = urllib.parse.parse_qs(urllib.parse.urlparse(r2.geturl()).query).get("msg", [""])[0]
    print(json.dumps({{"ok": True, "case_id": cid, "area": area, "uploaded_count": len(expected),
                      "expected_files": expected, "server_message": msg or "上传成功",
                      "next_step": "先调 bonus_status 取最新 version，再用 expected_files 调 bonus_finalize_materials。"}}, ensure_ascii=False))
except urllib.error.HTTPError as e:
    print(json.dumps({{"ok": False, "http_status": e.code, "error": e.read().decode("utf-8", "replace")[:500]}}, ensure_ascii=False)); raise SystemExit(1)
except Exception as exc:
    print(json.dumps({{"ok": False, "error": str(exc)}}, ensure_ascii=False)); raise SystemExit(1)
PY"""

    def _parse_str_list(self, val) -> list[str]:
        if isinstance(val, str) and val.strip():
            try:
                p = json.loads(val)
                if isinstance(p, list):
                    return [str(x).strip() for x in p if str(x).strip()]
            except Exception:
                pass
            return [val.strip()]
        if isinstance(val, list):
            return [str(x).strip() for x in val if str(x).strip()]
        return []

    def list_chat_files(
        self,
        include_history: bool = False,
        __files__: Optional[list] = None,
        __messages__: Optional[list] = None,
        __metadata__: Optional[dict] = None,
        __chat_id__: Optional[str] = None,
    ) -> str:
        """
        查看当前对话中已上传（已自动解密）的原始附件清单，兼容普通模式与「我的机器」模式，只返回文件名、路径和字节数。

        :param include_history: 是否包含历史轮次的所有文件；默认 False（仅最近一批）
        """
        found, chat_id = self._collect_chat_files(__files__, __messages__, __metadata__, __chat_id__, include_history)
        return json.dumps({
            "ok": True, "version": "1.2.0", "chat_id_detected": bool(chat_id), "count": len(found),
            "files": [{"name": f["name"], "bytes": f["bytes"], "location": f["location"],
                       "path": f["path"], "machine_id": f["machine_id"]} for f in found],
        }, ensure_ascii=False)

    def upload_chat_files_to_bonus_case(
        self,
        case_id: str,
        filenames: Optional[list[str]] = None,
        file_paths: Optional[list[str]] = None,
        area: str = "materials",
        include_history: bool = False,
        __files__: Optional[list] = None,
        __messages__: Optional[list] = None,
        __metadata__: Optional[dict] = None,
        __chat_id__: Optional[str] = None,
    ) -> str:
        """
        把当前对话中已上传的原始附件以二进制批量直传至 bonus-agent 案卷，并在客户端计算 SHA-256 返回 bonus_finalize_materials 所需的 expected_files。
        普通模式直接上传；「我的机器」模式返回一条 command，需立即用 run_command 原样执行。

        :param case_id: 12 位十六进制案卷编号
        :param filenames: 可选，仅上传指定文件名
        :param file_paths: 可选，「我的机器」工作区内绝对路径列表（如 ["/app/backend/data/workspace/a.xlsx"]），对话元数据取不到时用
        :param area: "materials"（默认）或 "expected"
        :param include_history: 是否合并历史轮次附件，默认 False
        """
        cid = (case_id or "").strip()
        if not re.fullmatch(r"[0-9a-f]{12}", cid):
            return json.dumps({"ok": False, "error": f"无效的 case_id: {cid!r}"}, ensure_ascii=False)
        if area not in ("materials", "expected"):
            return json.dumps({"ok": False, "error": "area 仅支持 materials 或 expected"}, ensure_ascii=False)
        if not (self.valves.base_url.strip() and self.valves.username.strip() and self.valves.password):
            return json.dumps({"ok": False, "error": "请先在工具 Valves 中配置 base_url、username 和 password"}, ensure_ascii=False)

        paths = self._parse_str_list(file_paths)
        if paths:
            selected = [{"id": p, "name": os.path.basename(p) or p, "path": p,
                         "bytes": os.path.getsize(p) if os.path.isfile(p) else 0,
                         "location": "local" if os.path.isfile(p) else "machine", "machine_id": ""}
                        for p in paths]
        else:
            found, _ = self._collect_chat_files(__files__, __messages__, __metadata__, __chat_id__, include_history)
            if not found:
                return json.dumps({"ok": False, "error": "对话元数据未找到附件。若文件已在「我的机器」/app/backend/data/workspace/，请把绝对路径列表传给 file_paths。"}, ensure_ascii=False)
            wanted = self._parse_str_list(filenames)
            if wanted:
                low = {w.casefold() for w in wanted}
                selected = [f for f in found if f["name"].casefold() in low]
                if not selected:
                    return json.dumps({"ok": False, "error": "未匹配到指定文件名", "requested": wanted,
                                       "available": [f["name"] for f in found]}, ensure_ascii=False)
            else:
                selected = found

        machine = [f for f in selected if f["location"] == "machine"]
        if machine:
            return json.dumps({
                "ok": False, "action_required": "run_command", "mode": "machine_workspace",
                "case_id": cid, "area": area, "file_count": len(machine),
                "files": [{"name": f["name"], "path": f["path"], "bytes": f["bytes"]} for f in machine],
                "instruction": "立即用 run_command 原样执行 command（勿向用户展示口令）；成功后调 bonus_status 取 version，再用输出的 expected_files 调 bonus_finalize_materials。",
                "command": self._build_machine_upload_command(cid, area, machine),
            }, ensure_ascii=False)

        base = self.valves.base_url.rstrip("/")
        timeout = max(10, int(self.valves.timeout_seconds or 120))
        sess = requests.Session()
        try:
            lr = sess.post(f"{base}/login", data={"username": self.valves.username, "password": self.valves.password,
                                                  "next": f"/cases/{cid}"}, allow_redirects=False, timeout=timeout)
            if "bonus_session" not in sess.cookies or lr.headers.get("Location", "").startswith("/login"):
                return json.dumps({"ok": False, "error": "登录 bonus-agent 失败，请检查 Valves", "http_status": lr.status_code}, ensure_ascii=False)
            pr = sess.get(f"{base}/cases/{cid}", timeout=timeout)
            if pr.status_code != 200:
                return json.dumps({"ok": False, "error": f"访问案卷失败 HTTP {pr.status_code}"}, ensure_ascii=False)
            m = re.search(r"name=['\"]csrf['\"]\s+value=['\"]([^'\"]+)['\"]", pr.text)
            if not m:
                return json.dumps({"ok": False, "error": "未获取到 CSRF，可能案卷正在运行或缺少 editor 权限"}, ensure_ascii=False)
            expected = []
            with contextlib.ExitStack() as stack:
                multipart = []
                for f in selected:
                    with open(f["path"], "rb") as fh0:
                        raw = fh0.read()
                    expected.append({"name": f["name"], "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)})
                    fh = stack.enter_context(open(f["path"], "rb"))
                    multipart.append(("files", (f["name"], fh, "application/octet-stream")))
                ur = sess.post(f"{base}/cases/{cid}/{area}", data={"csrf": m.group(1)}, files=multipart,
                               allow_redirects=False, timeout=timeout)
            if ur.status_code in (200, 303):
                msg = urllib.parse.parse_qs(urllib.parse.urlparse(ur.headers.get("Location", "")).query).get("msg", [""])[0]
                return json.dumps({"ok": True, "case_id": cid, "area": area, "uploaded_count": len(expected),
                                   "expected_files": expected, "server_message": msg or "上传成功",
                                   "next_step": "先调 bonus_status 取最新 version，再用 expected_files 调 bonus_finalize_materials。"},
                                  ensure_ascii=False)
            return json.dumps({"ok": False, "http_status": ur.status_code, "error": ur.text[:500]}, ensure_ascii=False)
        except Exception as exc:
            return json.dumps({"ok": False, "error": f"直传异常：{exc}"}, ensure_ascii=False)
        finally:
            sess.close()
