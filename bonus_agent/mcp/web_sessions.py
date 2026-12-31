"""Opt-in web front end to the same session host and MCP as bonus-session."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import threading
import sqlite3
from types import SimpleNamespace

from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..web_views import page, form, e
from ..calculation_session import SessionStop
from ..infra.atomic import write_text
from bonus_core.calculator.tables import MAX_BYTES
from . import session_host as host

STATUS = {
    "awaiting_answer": "需要核实业务口径",
    "usage_unresolved": "缺少模型用量回执，已停止",
    "stalled": "连续尝试未取得进展",
    "review_pending": "正在核对",
    "exported": "报表已生成，未审批",
    "budget_exhausted": "当前额度不足，未继续请求",
    "tool_pending": "正在执行计算",
    "delivery_pending": "正在生成报表",
    "ready": "正在编制",
    "delivery_interrupted": "导出中断",
    "review_interrupted": "复核中断",
    "calculation_interrupted": "计算中断",
}
JS = """(() => {
  const slot = document.getElementById('session-progress');
  async function update() {
    if (!slot.isConnected) return;
    if (!document.hidden) {
      try {
        const options = {cache: 'no-store', redirect: 'error'};
        const response = await fetch(location.pathname + '/progress', options);
        if (!response.ok) throw new Error('progress');
        const info = await response.json();
        slot.querySelector('#progress').textContent = info.label;
        if (!info.running) {
          const detail = await fetch(location.pathname, options);
          if (!detail.ok) throw new Error('detail');
          const page = new DOMParser().parseFromString(await detail.text(), 'text/html');
          const fresh = page.getElementById('session-progress');
          if (fresh && !fresh.querySelector('script')) {
            slot.replaceWith(fresh);
            return;
          }
        }
      } catch {
        slot.querySelector('#progress').textContent = '暂时无法更新进度，正在重连。请勿重复提交。';
      }
    }
    setTimeout(update, 4000);
  }
  setTimeout(update, 4000);
})();"""


def install(app, store, user, posted, need, max_parallel):
    model = os.environ["BONUS_PYTHON_WEB_MODEL"].strip()
    reviewer = os.getenv("BONUS_PYTHON_REVIEW_MODEL") or model
    limit = int(os.environ["BONUS_PYTHON_WEB_LIMIT"])
    if limit <= 0 or host.provider_for(model) != host.provider_for(reviewer):
        raise ValueError("请配置正数的单案上限和同服务商的编制、复核模型。")
    provider = host.provider_for(model)
    secret = os.getenv("BONUS_PYTHON_SECRETS")
    endpoint = os.getenv("BONUS_PYTHON_LOOPBACK")
    guard = threading.RLock()
    active = set()
    slots = threading.BoundedSemaphore(max(1, max_parallel))

    def owner(u):
        need(u, "editor")
        return store.root / "python-sessions" / hashlib.sha256(u["name"].encode()).hexdigest()

    def locate(cid, u):
        if not re.fullmatch("[0-9a-f]{24}", cid):
            raise HTTPException(404)
        folder = owner(u) / cid
        if folder.is_symlink() or not (folder / "session.json").is_file():
            raise HTTPException(404)
        return folder

    def read(folder):
        cfg = json.loads((folder / "session.json").read_bytes())
        f = folder / "chat.json"
        raw = f.read_bytes() if f.is_file() else b"{}"
        state = json.loads(raw)
        version = hashlib.sha256(raw).hexdigest()
        return cfg, state, version

    def launch(folder, username, reply=None, version=None, correction=None):
        with guard:
            cfg, state, current = read(folder)
            if (
                folder in active
                or (version and version != current)
                or state.get("verified")
                and state.get("artifact")
            ):
                raise HTTPException(409, "任务已启动或版本已更新，请刷新后查看。")
            if state.get("status") in ("stalled", "usage_unresolved", "budget_exhausted"):
                raise HTTPException(409, "请先核对停止原因。不能重复运行。")
            if (cfg["model"], cfg["reviewer"], cfg["endpoint"]) != (model, reviewer, endpoint) or cfg[
                "limit"
            ] > limit:
                raise HTTPException(409, "服务设置与建案时不一致，已停止。")
            if bool(state.get("pending")) != bool(reply) or (
                correction and (reply or not state or state.get("verified") or "paid_turn" in state)
            ):
                raise HTTPException(400, "请先回答当前问题。")
            args = SimpleNamespace(
                work=folder,
                limit=cfg["limit"],
                python=True,
                auto_export=True,
                model=model,
                review_model=reviewer,
                secrets=Path(secret) if secret else None,
                loopback_mcp=endpoint,
                allocation=cfg["allocation"],
                reply=reply,
                correct_reply=correction,
                request=None if state else cfg["goal"],
                answer_bank=None,
                files=None if state else [folder / "inputs" / f for f in cfg["files"]],
                consult=False,
                focus=False,
                download=None,
                report=False,
                prepare_only=False,
            )
            active.add(folder)

        def worker():
            try:
                with slots:
                    if "editor" not in store.users.load().get(username, {}).get("roles", ()):
                        raise SessionStop("账号已停用，未启动模型。")
                    write_text(folder / "problem.txt", "")
                    asyncio.run(host.resilient_run(args))
            except Exception as exc:
                text = (
                    str(exc)[:500]
                    if isinstance(exc, SessionStop)
                    else type(exc).__name__ + "，执行中断，请检查配置和当前材料。"
                )
                write_text(folder / "problem.txt", text)
            finally:
                with guard:
                    active.discard(folder)

        threading.Thread(target=worker, daemon=True, name="calculation-" + folder.name).start()
        return RedirectResponse("/python/" + folder.name, status_code=303)

    def summary(folder, state):
        with guard:
            running = folder in active
        code = state.get("status", "ready")
        label = STATUS.get(code, "任务已保存")
        if not running and code not in {
            "exported",
            "stalled",
            "usage_unresolved",
            "awaiting_answer",
            "budget_exhausted",
        }:
            label = "任务已暂停，可从已保存进度继续"
        info = "本案尚未计费"
        db = folder / "usage.sqlite"
        if db.exists():
            try:
                usage = host.Meter.inspect(db)
                info = f"已用 {usage['used']:,}，预留 {usage['reserved']:,}，剩余 {usage['remaining']:,} tokens"
            except (sqlite3.Error, TypeError):
                info = "正在核对用量，请稍后查看"
        return dict(running=running, label=f"{label} · {info}")

    @app.get("/python", response_class=HTMLResponse)
    def index(u: dict = Depends(user)):
        base = owner(u)
        links = []
        for f in sorted(base.glob("*/session.json"), key=lambda f: f.stat().st_mtime, reverse=True):
            if re.fullmatch("[0-9a-f]{24}", f.parent.name):
                goal = json.loads(f.read_bytes())["goal"]
                links.append(f'<p><a href="/python/{f.parent.name}">{e(goal[:100])}</a></p>')
        create = form(
            "/python/new",
            f"""
            <p>编制 {e(model)}　复核 {e(reviewer)}　单案最高 {limit:,} tokens</p>
            <p><label>核算需求 <input name="goal" required maxlength="3000" placeholder="计算本季应计奖金，按团队汇总"></label></p>
            <p><label>业务原件 <input type="file" name="files" required multiple></label></p>
            <p>只上传本批原件，不上传参考答案。</p>
            <p><label>本案累计用量上限 <input type="number" name="limit" min="1" max="{limit}" required></label></p>
            <p><label><input type="checkbox" name="allocation" value="yes"> 还要按人分配</label></p>
            <p><label><input type="checkbox" name="consent" value="yes" required> 同意将所需的材料及答复提交到 {e(provider)} 官方模型接口核算并产生费用，仅作试算。</label></p>
            <button>开始核算</button>""",
            u["csrf"],
            upload=True,
        )
        return page(
            "自主核算",
            f"<h1>自主核算</h1><section>{create}</section><section><h2>我的记录</h2>{''.join(links)}</section>",
            u,
        )

    @app.post("/python/new")
    async def create(request: Request, u: dict = Depends(user)):
        base = owner(u)
        fields = await posted(request, u)
        goal = str(fields.get("goal", "")).strip()
        cap = str(fields.get("limit", ""))
        files = fields.getlist("files")
        if not (
            fields.get("consent") == "yes"
            and 0 < len(goal) <= 3000
            and cap.isascii()
            and cap.isdecimal()
            and len(cap) <= 16
            and 0 < int(cap) <= limit
            and files
        ):
            raise HTTPException(400, "请核实材料、目标、授权及用量上限。")
        names = []
        for file in files:
            name = getattr(file, "filename", "") or ""
            if (
                not re.fullmatch(
                    r'[^.~/\\<>:"|?*\x00-\x1f][^/\\<>:"|?*\x00-\x1f]{0,195}\.(?:csv|xlsx|txt|md|docx|pptx)',
                    name,
                    re.I,
                )
                or name.casefold() in {n.casefold() for n in names}
                or not 0 < (file.size or 0) <= MAX_BYTES
                or re.fullmatch(
                    r"(con|prn|aux|nul|lpt[0-9¹²³]|com[0-9¹²³])", name.split(".")[0].rstrip(), re.I
                )
            ):
                raise HTTPException(400, "请核实附件格式、大小及是否有同名文件。")
            names.append(name)
        folder = base / secrets.token_hex(12)
        inbox = folder / "inputs"
        inbox.mkdir(parents=True, mode=0o700)
        for name, file in zip(names, files, strict=True):
            with (inbox / name).open("xb") as dest:
                while block := await file.read(1024 * 1024):
                    dest.write(block)
        host.save(
            folder / "session.json",
            dict(
                files=names,
                model=model,
                reviewer=reviewer,
                endpoint=endpoint,
                goal=goal,
                limit=int(cap),
                allocation=fields.get("allocation") == "yes",
            ),
        )
        return launch(folder, u["name"])

    @app.get("/python/progress.js")
    def script(u: dict = Depends(user)):
        owner(u)
        return Response(JS, media_type="application/javascript")

    @app.get("/python/{cid}/progress")
    def progress(cid: str, u: dict = Depends(user)):
        folder = locate(cid, u)
        return summary(folder, read(folder)[1])

    @app.get("/python/{cid}", response_class=HTMLResponse)
    def detail(cid: str, u: dict = Depends(user)):
        folder = locate(cid, u)
        cfg, state, version = read(folder)
        status = summary(folder, state)
        url = "/python/" + cid
        body = f'<p><a href="/python">我的记录</a></p><h1>{e(cfg["goal"])}</h1><section id="session-progress"><p id="progress" role="status">{e(status["label"])}</p>'
        body += f"<p>{len(cfg['files'])} 份原件 · 编制 {e(cfg['model'])} · 复核 {e(cfg['reviewer'])} · 上限 {cfg['limit']:,} tokens</p>"
        if status["running"]:
            body += '<script src="/python/progress.js"></script>'
        elif state.get("status") == "exported":
            info = state.get("preview") or {}
            body += f'<p>试算总额 {e(info.get("total", ""))}　尚未审批或发放</p><a href="{url}/excel">下载 Excel</a>'
        else:
            issue = folder / "problem.txt"
            reason = issue.read_text("utf8") if issue.exists() else ""
            if reason or state.get("stop_reason"):
                body += f'<p class="bad">{e(reason or state["stop_reason"])}</p>'
            if state.get("status") not in ("stalled", "usage_unresolved", "budget_exhausted"):
                inner = f'<input type="hidden" name="version" value="{version}">'
                if state.get("pending"):
                    inner += f'<p style="white-space:pre-wrap">{e(state["history"][-1]["content"])}</p><textarea name="reply" required maxlength="6000"></textarea>'
                body += form(url, inner + "<p><button>按本案剩余额度继续</button></p>", u["csrf"])
                if not state.get("pending") and not state.get("verified") and "paid_turn" not in state:
                    for n, d in enumerate(state.get("discussions", []), 1):
                        if d.get("reply_at") is None:
                            continue
                        question = e(state["history"][d["at"]]["content"])
                        answer = e(state["history"][d["reply_at"]]["content"])
                        edit = f'<input type="hidden" name="version" value="{version}"><input type="hidden" name="index" value="{n}">'
                        edit += f'<p style="white-space:pre-wrap">{question}</p><textarea name="correction" required maxlength="6000">{answer}</textarea>'
                        edit += "<p>替换本组完整答复，原记录保留，旧复核失效。</p><button>修订并使用本案剩余额度重算</button>"
                        body += (
                            f"<details><summary>修订第 {n} 组答复</summary>"
                            + form(url, edit, u["csrf"])
                            + "</details>"
                        )
        return page("自主核算", body + "</section>", u)

    @app.post("/python/{cid}")
    async def resume(cid: str, request: Request, u: dict = Depends(user)):
        folder = locate(cid, u)
        fields = await posted(request, u)
        v = str(fields.get("version", ""))
        reply = str(fields.get("reply", "")).strip()
        if not v or len(reply) > 6000:
            raise HTTPException(400, "请核对问题版本和答复。")
        replacement = None
        if "correction" in fields:
            from .python_client import decision_id

            number = str(fields.get("index", ""))
            val = str(fields["correction"]).strip()
            state = read(folder)[1]
            if (
                not re.fullmatch("[1-9][0-9]{0,7}", number)
                or not 0 < len(val) <= 6000
                or int(number) > len(state.get("discussions", []))
                or reply
            ):
                raise HTTPException(400, "修订内容或问题编号无效。")
            replacement = (number, val, decision_id(state))
        return launch(folder, u["name"], reply or None, v, replacement)

    @app.get("/python/{cid}/excel")
    def excel(cid: str, u: dict = Depends(user)):
        folder = locate(cid, u)
        state = read(folder)[1]
        meta = state.get("artifact", {})
        name = meta.get("saved_attachment", "")
        path = folder / name
        if not (
            state.get("status") == "exported"
            and re.fullmatch(r"[A-Za-z0-9_-]+\.xlsx", name)
            and path.is_file()
            and not path.is_symlink()
        ):
            raise HTTPException(409, "当前版本还没有可用的报表。")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != meta.get("sha256"):
            raise HTTPException(409, "文件发生变化，已暂停交付。")
        return Response(
            data,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": 'attachment; filename="bonus-' + cid + '.xlsx"'},
        )
