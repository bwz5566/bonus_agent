"""Replay completed local cases against current code, without a model or reapproval.

Only pass trusted, locally generated output directories. This compares prior
calculation evidence. It cannot grant approval, publish results or send files.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import json
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bonus_agent import case as cs, commission_revision as rv
from bonus_agent.adaptive_compiler import replay_settlement
from bonus_agent.adaptive_images import attach_reviewed_images
from bonus_agent.adaptive_questions import attach_question_authority
from bonus_agent.adaptive_rules import attach_authorized_rules, attach_image_authority
from bonus_agent.commission_sources import Catalog
from bonus_agent.recovery import fingerprint


def replay(out: Path):
    """Rebuild the saved contract and verify the complete calculation receipts."""
    case = cs.load_case(out)
    if not case or case.get("_recovery") or not case.get("rounds"):
        raise ValueError("没有当前完整案卷，不能用恢复副本代替。")
    last = case["rounds"][-1]
    state = rv.state_of(case) or {}
    if last.get("status") != "OK" or state.get("status") != "OK" or not rv.approval_matches(state):
        raise ValueError("本版没有已确认总额和已完成的正式结果。")
    receipt = state.get("adaptive_report_validation") or {}
    if (receipt.get("status") != "PASS" or not receipt.get("settlement_digest")
            or receipt.get("basis_digest") != state.get("basis_digest")):
        raise ValueError("缺少这版项目或结算的完整回读记录。")
    paths = [Path(item["path"]) for item in last["source_inputs"]]
    if (not paths or [p.name for p in paths] != state["source_order"]
            or cs.fingerprint(paths) != state["files"]):
        raise ValueError("核算原件或顺序已改变。")
    catalog = Catalog.for_saved_contract(paths, state)
    answers, scope = state.get("questions", []), state.get("question_scope")
    attach_authorized_rules(catalog, state.get("active_rules", []))
    attach_image_authority(catalog, answers, scope)
    attach_question_authority(catalog, answers, scope)
    attach_reviewed_images(catalog, state)
    overrides = state.get("recipient_overrides", [])
    rv.attach_recipient_sources(catalog, overrides)
    program, basis, settlement, _ = replay_settlement(
        catalog, deepcopy(state["adaptive_basis_contract"]), deepcopy(state["adaptive_roster_contract"]),
        state["period"], overrides=overrides,
    )
    if fingerprint(basis) != receipt["basis_digest"]:
        raise ValueError("项目复算和本版登记的项目结果不同。")
    if fingerprint(settlement) != receipt["settlement_digest"]:
        raise ValueError("项目一致，人员或奖金包复算和登记结果不同。")
    return state, last, receipt, basis, settlement, catalog, program


def rebuild(out: Path, directory: Path) -> dict:
    """Write only to a new private subdirectory, never to a case or its history."""
    from bonus_agent.adaptive_compiler import saved_plan_kind
    from bonus_agent.adaptive_export import write_adaptive_workbook
    from bonus_agent.commission_export import write_workbook

    if directory.resolve().is_relative_to(out.parent.resolve()) or directory.exists():
        raise ValueError("复算文件必须使用案卷以外的全新目录。")
    state, _, receipt, basis, settlement, catalog, program = replay(out)
    directory.mkdir(exist_ok=False)
    trial = directory / "local-replay.xlsx"
    kind = saved_plan_kind(state["adaptive_basis_contract"])
    if kind == "award":
        from bonus_agent.award_planner import Evidence
        from bonus_agent.award_report import workbook
        proof = workbook(trial, Evidence(catalog, state), state, basis, settlement, program=program)
    elif kind == "grid":
        proof = write_workbook(trial, basis, settlement, state["specs"], state, catalog=catalog)
    else:
        if state.get("adaptive_record_detail_proof") or state.get("adaptive_outcome_proof"):
            raise ValueError("带明细扩展的报表需要先按原合同重建明细。")
        proof = write_adaptive_workbook(trial, basis, settlement, state,
                                       layout=state["adaptive_output_contract"], program=program, catalog=catalog)
    if not proof or not trial.is_file() or proof.get("format") != receipt["readback"].get("format"):
        raise ValueError("复算文件未通过回读或交付格式发生变化。")
    return dict(recreated="READ_BACK", same_proof=fingerprint(proof)==fingerprint(receipt["readback"]),
                proof=proof)


def _archive_receipt(out, last):
    """The same receipt is checked again when a user opens a review copy."""
    try:
        cs.check_round_archive(out, last)
    except cs.ConfirmError:
        return 0
    return len(last["outputs"])


def verify(out: Path, *, observe=None) -> dict:
    """Check one saved program. Keep arithmetic and delivery checks distinct."""
    state, last, receipt, basis, settlement, _, _ = replay(out)
    if observe is not None:
        # Local scoring only. No reference figures enter the calculation.
        observe(state, basis, settlement)
    result = dict(period=state["period"], objects=len(basis["projects"]), total=str(basis["pool"]),
                  calculation="MATCH", delivery="UNVERIFIED")
    if not settlement.get("summary_only"):
        result.update({k: str(settlement[k]) for k in ("allocated", "pending", "residual")})
    try:
        current, checked, outputs = cs._checked_round(out)
        if (current.get("_recovery") or checked != last or not outputs.get("excel")
                or rv.state_of(current).get("adaptive_report_validation") != receipt):
            raise ValueError("复算期间版本发生变化或缺少工作簿。")
    except cs.DeliveryError as exc:
        result.update(delivery_issue=exc.reason, reason=str(exc), file_issues=list(exc.issues))
    except (OSError, ValueError) as exc:
        result.update(delivery_issue="verification_failed", reason=type(exc).__name__ if isinstance(exc, OSError) else str(exc))
    else:
        result["delivery"] = "MATCH"
    count = _archive_receipt(out, last)
    result.update(archive="MATCH" if count else "UNVERIFIED", archive_files=count)
    return result


def _copy_round_for_drill(out, destination, last):
    """Copy verified bytes and evidence only. Never synthesize a financial approval."""
    import shutil
    from bonus_agent.commission_artifacts import REF, STORE, _path

    case_dir = out.parent
    archive = out / "history" / f"第{last['n']}轮"
    target = destination / "out"
    original = json.loads((out / cs.CASE_FILE).read_bytes())
    if original["rounds"][-1] != last:
        raise ValueError("案卷版本已改变。")
    # Preserve the actual source path bindings, signed receipts and decisions.
    for name in (cs.CASE_FILE, rv.FILE, "questions.yaml", "commission_checkpoint.json"):
        if (out / name).is_file():
            shutil.copyfile(out / name, target / name)
    ref = (rv.state_of(original) or {}).get(REF)
    if ref:
        file = _path(out, ref["digest"])
        (target / STORE).mkdir()
        shutil.copyfile(file, target / STORE / file.name)
    for item in last.get("source_inputs", []):
        src = Path(item["path"]).resolve()
        if src.is_relative_to(case_dir / "materials"):
            dest = destination / src.relative_to(case_dir)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
    roles = case_dir / "material_view_records"
    if roles.is_dir():
        if roles.is_symlink() or any(p.is_symlink() or not p.resolve().is_relative_to(roles)
                                     for p in roles.rglob("*")):
            raise ValueError("材料用途存档引用了外部路径。")
        shutil.copytree(roles, destination / roles.name)
    # Rehearse an unavailable live workbook first. Only the actual history
    # registered in this round is supplied to the temporary test case.
    evidence = target / "history" / archive.name
    evidence.mkdir(parents=True)
    for name in [cs.CASE_FILE, *(value[0] for value in last["outputs"].values())]:
        shutil.copyfile(archive / name, evidence / name)
    cs.check_round_archive(target, last)


def _publish_drill_copy(target, last):
    import shutil
    import tempfile
    from bonus_agent.infra.atomic import publish_staged

    archive = target / "history" / f"第{last['n']}轮"
    with tempfile.TemporaryDirectory(dir=target, prefix=".result_candidate_") as folder:
        staged = Path(folder).resolve()
        if staged.parent != target:
            raise ValueError("交付演练目录错误。")
        outputs = last["outputs"]
        files = {k: staged / name for k, (name, _) in outputs.items()}
        for file in files.values():
            shutil.copyfile(archive / file.name, file)
        cs.check_output_files(staged, outputs)
        publish_staged(staged, target, files, lambda: rv.validate_current(target, cs.load_case(target), final=True))
    cs.check_output_files(target, last["outputs"])


def _check_result_values(call, version, basis, settlement):
    """Verify every Agent view independently of the production grouping logic."""
    all_rows = settlement["people"]
    people = [row for row in all_rows if row.get("destination") == "person"]
    pending = [row for row in all_rows if row.get("destination") == "pending"]
    if len(people) + len(pending) != len(all_rows):
        raise ValueError("MCP 核验遇到未知的金额去向。")
    totals = {k: settlement[k] for k in ("allocated", "pending", "residual", "components") if k in settlement}
    expected = dict(version=version, pool=basis["pool"], totals=basis["totals"],
                    projects=len(basis["projects"]), settlement=totals, people_count=len(people),
                    pending_category_count=len(pending), recipient_count=len(all_rows),
                    summary_only=settlement.get("summary_only", False))
    summary = call("bonus_result", version=version, view="summary")
    if any(k not in summary or summary[k] != v for k, v in expected.items()):
        raise ValueError("MCP 汇总金额、去向、人数或版本与已核验明细不同。")
    # Count and total alone cannot detect two amounts assigned to the wrong
    # projects. Derive expected pages from the verified file, not the API.
    projects = [dict(key=key, amount=item["alloc"]) for key, item in basis["projects"].items()]
    allocations = settlement["rows"]
    views = (("people", all_rows), ("individuals", people), ("pending", pending),
             ("projects", projects), ("rows", allocations))
    # Bound pagination by the verified row count. Always test empty views too.
    size = 50
    pages = 0
    for view, rows in views:
        for offset in range(0, max(1, len(rows)), size):
            page = call("bonus_result", version=version, view=view, offset=offset, limit=size)
            end = offset + size
            position = f"MCP {view} 第 {offset // size + 1} 页"
            if (page.get("view") != view or page.get("version") != version or page.get("offset") != offset
                    or page.get("count") != len(rows) or "next_offset" not in page
                    or page["next_offset"] != (end if end < len(rows) else None)):
                raise ValueError(f"{position} 的明细类型、版本、总行数或翻页位置不正确。")
            items = page.get("items")
            if not isinstance(items, list) or len(items) != len(rows[offset:end]):
                raise ValueError(f"{position} 返回的行数与已核验明细不同。")
            for index, item in enumerate(items, offset):
                if item != rows[index]:
                    raise ValueError(f"{position} 的第 {index + 1} 条记录与已核验明细不同，请核对项目、人员、角色和金额。")
            pages += 1
    return dict(mcp_amounts="MATCH", mcp_projects=expected["projects"],
                mcp_allocation_rows=len(allocations), mcp_detail_pages=pages,
                mcp_people=len(people), mcp_pending_categories=len(pending))


def _drill_amounts(target):
    case, _, _, details = cs.verified_details(target)
    receipt = (rv.state_of(case) or {}).get("adaptive_report_validation")
    if receipt is not None:
        if (receipt.get("status") != "PASS"
                or any(fingerprint(details[k]) != receipt.get(k + "_digest") for k in ("basis", "settlement"))):
            raise ValueError("已发布明细与本版项目或人员核验记录不同。")
    return details["basis"], details["settlement"]


def _check_downloads(client, token, cid, expected, *, last=None, target=None):
    """Exercise real in-process HTTP routes, including the authenticated MCP export."""
    import hashlib
    headers = {"Accept": "application/json, text/event-stream", "Authorization": "Bearer " + token}

    def call(tool, **params):
        res = client.post("/internal/cases/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool, "arguments": {"case_id": cid, **params}}})
        if res.status_code != 200 or res.json().get("error"):
            raise ValueError(f"{tool} 调用失败。")
        rpc = res.json()["result"]
        if rpc.get("isError"):
            raise ValueError(f"{tool} 未能核验本版。")
        return rpc.get("structuredContent") or json.loads(rpc["content"][0]["text"])

    status = call("bonus_status")
    if last is not None:
        n = last["n"]
        archive = status.get("delivery", {}).get("archive") or {}
        route = f"/cases/{cid}/archives/{status['version']}/{n}/{expected}/result.xlsx"
        if (status.get("status") != "OK" or status["delivery"]["status"] != "UNVERIFIED"
                or status["delivery"]["reason"] != "missing" or archive.get("review_url") != route
                or not archive.get("evidence_only") or not archive.get("requires_web_login")):
            raise ValueError("缺件时没有明确区分同轮留档和正式文件。")
        page = client.get(f"/cases/{cid}", follow_redirects=False)
        if (page.status_code != 200 or route not in page.text or "仅供核对" not in page.text
                or "下载正式结果（Excel）" in page.text):
            raise ValueError("网页没有明确区分留档与正式下载。")
        reply = client.get(route, follow_redirects=False)
        if reply.status_code != 200 or hashlib.sha256(reply.content).hexdigest() != expected:
            raise ValueError("同轮留档下载与已核验的工作簿不符。")
        if client.get(f"/cases/{cid}/exports/{status['version']}/{expected}/result.xlsx").status_code != 409:
            raise ValueError("留档被误当作正式交付。")
        return route
    if (status.get("status") != "OK" or status.get("delivery", {}).get("status") != "READABLE"
            or "archive" in status["delivery"]):
        raise ValueError("隔离案卷不是可读取的核验版本。")
    result = call("bonus_export", version=status["version"])
    pinned = f"/cases/{cid}/exports/{status['version']}/{expected}/result.xlsx"
    if result.get("sha256") != expected or result.get("download_url") != pinned:
        raise ValueError("MCP 导出没有绑定到本次核验版本。")
    for url in (f"/cases/{cid}/dl/out/result.xlsx", pinned):
        reply = client.get(url, follow_redirects=False)
        if reply.status_code != 200 or hashlib.sha256(reply.content).hexdigest() != expected:
            raise ValueError("下载的内容与本次核验文件不同。")
    return _check_result_values(call, status["version"], *_drill_amounts(target))


def rehearse_delivery(out, *, scratch=None):
    """Exercise publishing and authenticated downloads in a disposable local copy."""
    import secrets
    import socket
    import tempfile
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    from bonus_agent.web import Store, create_app

    def forbidden(*args, **kwargs):
        raise RuntimeError("离线交付演练禁止网络连接和模型调用。")

    out = Path(out).resolve()
    root = Path(scratch or tempfile.gettempdir()).resolve()
    if root.is_relative_to(out.parent):
        raise ValueError("交付演练目录不能放进原案。")
    connect = socket.socket.connect

    def local_only(sock, address):
        # Windows asyncio implements its internal socketpair over loopback.
        if isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1"):
            return connect(sock, address)
        forbidden()

    with patch.object(socket.socket, "connect", local_only), patch.object(socket, "create_connection", forbidden):
        current, last, outputs = cs._load_verified_round(out)
        del current
        count = _archive_receipt(out, last)
        if not count:
            raise ValueError("同轮留档不全或核验未通过，不能进行交付演练。")
        digest = outputs["excel"][1]
        meta = json.loads((out.parent / "meta.json").read_bytes())
        with tempfile.TemporaryDirectory(dir=root, prefix="bonus-delivery-") as folder:
            tmp = Path(folder).resolve()
            if tmp.parent != root:
                raise ValueError("交付演练临时目录错误。")
            token, password = secrets.token_urlsafe(40), secrets.token_urlsafe(24)
            account = "local-drill"
            store = Store(tmp)
            store.users.add(account, password, ["editor"])
            cid = store.create("离线交付演练", account, scenario=meta.get("scenario"),
                               execution=meta.get("execution"), period=meta.get("period"),
                               award_target=meta.get("award_target"), agent_user=account,
                               organization_scope=meta.get("organization_scope"))
            _copy_round_for_drill(out, store.dir(cid), last)
            app = create_app(tmp, forbidden, mcp_user=account, mcp_token=token+"-calc", legacy_case_token=token)
            with TestClient(app, base_url="http://127.0.0.1:8080") as client:
                login = client.post("/login", data={"username": account, "password": password},
                                    follow_redirects=False)
                if login.status_code != 303:
                    raise ValueError("本地演练登录失败。")
                review_link = _check_downloads(client, token, cid, digest, last=last)
                _publish_drill_copy(store.dir(cid) / "out", last)
                amounts = _check_downloads(client, token, cid, digest, target=store.dir(cid) / "out")
                if client.get(review_link).status_code != 409:
                    raise ValueError("恢复正式文件后，旧核对入口仍然生效。")
            if cs._load_verified_round(out)[1] != last:
                raise ValueError("演练期间原案版本已改变。")
    return dict(status="MATCH", files=count, web="MATCH", mcp="MATCH", tokens=0, **amounts,
                archive_review="MATCH", unavailable_export="BLOCKED", restored_review="BLOCKED")


def main(argv=None):
    ap = argparse.ArgumentParser(description="本机复算已完成的案卷，核对原件、项目、结算及交付文件。")
    ap.add_argument("out", nargs="+", type=Path, help="可信的本地案卷输出目录，含 case.json")
    ap.add_argument("--rehearse-delivery", action="store_true", help="在私有临时目录演练留档发布、网页和 MCP 下载，不替换原案。")
    args = ap.parse_args(argv)
    failed = False
    for path in args.out:
        try:
            result = verify(path)
        except Exception as exc:
            result = {"calculation": "UNVERIFIED", "delivery": "UNVERIFIED",
                      "reason": f"{type(exc).__name__} {exc}"}
        if args.rehearse_delivery:
            if result["calculation"] != "MATCH" or result.get("archive") != "MATCH":
                result["drill"] = {"status": "SKIPPED", "reason": "未通过核算或同轮留档核验"}
            else:
                try:
                    result["drill"] = rehearse_delivery(path)
                except Exception as exc:
                    result["drill"] = {"status": "UNVERIFIED", "reason": type(exc).__name__}
            failed |= result["drill"]["status"] != "MATCH"
        print(json.dumps({"path": str(path), **result}, ensure_ascii=False), flush=True)
        failed |= result["delivery"] != "MATCH"
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
