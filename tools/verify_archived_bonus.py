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
        proof = workbook(trial, Evidence(catalog, state), state, basis, settlement)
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
    """Independently verify a complete saved round. Never repair or replace active files."""
    n = last.get("n")
    if type(n) is not int or n <= 0:
        return 0
    folder = out / "history" / f"第{n}轮"
    try:
        if folder.resolve() != out.resolve() / "history" / folder.name:
            return 0
        recorded = json.loads((folder / cs.CASE_FILE).read_bytes())
        if recorded["rounds"][-1] != last:
            return 0
        outputs = last["outputs"]
        cs.check_output_files(folder, outputs)
        if outputs.get("excel", [None])[0] == "result.xlsx":
            return len(outputs)
    except (OSError, ValueError, TypeError, KeyError, IndexError):
        return 0
    return 0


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
        result.update(delivery_issue=exc.reason, reason=str(exc))
    except (OSError, ValueError) as exc:
        result.update(delivery_issue="verification_failed", reason=type(exc).__name__ if isinstance(exc, OSError) else str(exc))
    else:
        result["delivery"] = "MATCH"
    count = _archive_receipt(out, last)
    result.update(archive="MATCH" if count else "UNVERIFIED", archive_files=count)
    return result


def main(argv=None):
    ap = argparse.ArgumentParser(description="本机复算已完成的案卷，核对原件、项目、结算及交付文件。")
    ap.add_argument("out", nargs="+", type=Path, help="可信的本地案卷输出目录，含 case.json")
    failed = False
    for path in ap.parse_args(argv).out:
        try:
            result = verify(path)
        except Exception as exc:
            result = {"calculation": "UNVERIFIED", "delivery": "UNVERIFIED",
                      "reason": f"{type(exc).__name__} {exc}"}
        print(json.dumps({"path": str(path), **result}, ensure_ascii=False), flush=True)
        failed |= result["delivery"] != "MATCH"
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
