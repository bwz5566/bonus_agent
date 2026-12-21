"""智能体命令行：python -m bonus_agent.cli <命令> ...

  models [--remote]                        列出已配置的模型；--remote 用 Key 查询服务商实际可用的模型
  extract --datasets D.yaml [--model M] --out draft.yaml 文档...
                                           从规则文档抽取规则草稿和问题卡
  map --rules R.yaml [--model M] 数据.xlsx 推荐字段映射（启发式 + 大模型）
  auto [--model M] [--new] [--expected 期望结果.xlsx] [--pipeline] --out 案卷目录 文件或文件夹...
                                           全自动：大模型自主调用工具完成建模和试算，引擎计算，输出 Excel
                                           --out 是案卷目录：有问题时本轮停下等答复；在 questions.yaml 填答复、
                                           补充材料后用同一个目录再运行，从上一轮接着做（--new 从头开始）
                                           （--pipeline 改用固定流程：规划 → 抽取 → 计算）
  template-check --out 案卷目录             离线复算并核对金额及材料指纹，供财务确认
  confirm --out 案卷目录 --by 确认人 [--note 说明] [--no-review] [--only-result] [--revision 方案/修订 ...] [--no-revisions] [数据文件...]
                                           财务确认最新一轮结果：复算核对后把规则、映射和调整冻结为 案卷目录/template/，
                                           以后每期用 bonus run-template 计算，不再调用大模型
  negcheck --out 案卷目录 --cases negative_cases.json [--sheet 表名=工作表 ...] 材料...
                                           坏数据回归：用该案卷的规则（不调用大模型）在逐个改坏的数据上重算，
                                           列出每种坏数据有没有被拦住
  regress [--suite 场景.yaml] [--runs 3] [--model M] [--checker M2] [--only Q1,Q3] [--max-minutes 120] [--resume] [--baseline 上次目录] --out 目录
                                           固定回归：每个场景跑 N 次（默认 3），和期望结果逐分比对，
                                           汇总写入 目录/summary.json（完成率、正确率、算错没拦住、卡住原因）
                                           --baseline 上次的输出目录：跑完后逐场景对比，标出变差的场景
  regress-compare 上次目录 这次目录         对比两次回归（不调用模型）：每次修复后看有没有别的场景变差
  serve --data 数据目录 [--host 127.0.0.1] [--port 8080] [--model M] [--checker M2] [--max-tokens N] [--max-steps N]
                                           --checker：独立复读、独立算式改用另一个模型交叉验证（连不上时退回主模型）
                                           内网网页服务：看问题、填答复、传材料、运行下一轮、确认、按模板计算
  user add --data 数据目录 用户名 --roles editor,approver [--display 姓名]
                                           添加或修改网页用户（口令从终端输入，只存哈希）
  user single --data 数据目录 用户名        保留指定现有账号及原口令，启用全部核算/审批功能，停用其他登录账号
"""
from __future__ import annotations

import argparse
from bonus_agent.adaptive_limits import DEFAULT_MODEL_STEPS
import json
import math
import os
import time
from decimal import Decimal
import sys
from pathlib import Path

import yaml

from bonus_agent.extract_rules import extract, load_datasets
from bonus_agent.llm import LLM, LLMError, list_remote, load_config
from bonus_agent.suggest_mapping import suggest
from bonus_core.data.table_detect import detect
from bonus_core.dsl.models import RuleSet


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="bonus-agent")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("models")
    p.add_argument("--remote", action="store_true", help="调用服务商 /models 接口，核对已配置模型能否调用")
    p = sub.add_parser("extract")
    p.add_argument("--datasets", required=True, help="数据字典 YAML，或任意一份含 datasets 的规则文件")
    p.add_argument("--model")
    p.add_argument("--name", default="规则草稿")
    p.add_argument("--version", default="draft")
    p.add_argument("--direct-images", action="store_true", help="不单独转写图片，直接看图抽取")
    p.add_argument("--out", required=True)
    p.add_argument("docs", nargs="+")
    p = sub.add_parser("map")
    p.add_argument("--rules", required=True)
    p.add_argument("--model")
    p.add_argument("--no-llm", action="store_true")
    p.add_argument("data", nargs="+")
    scen_dir = dict(help="本机场景目录（放场景包、规则版本和场景记忆），可写多个；也可设环境变量 BONUS_SCENARIO_DIRS")
    p = sub.add_parser("scenarios", help="列出场景和已发布的规则版本")
    p.add_argument("--scenario-dir", action="append", default=[], **scen_dir)
    p = sub.add_parser("publish", help="把已确认的编制案卷发布成场景的下一个规则版本")
    p.add_argument("--scenario", required=True)
    p.add_argument("--out", required=True, help="已确认的案卷目录（里面有 template/）")
    p.add_argument("--by", required=True, help="发布人")
    p.add_argument("--note", default="")
    p.add_argument("--scenario-dir", action="append", default=[], **scen_dir)
    p = sub.add_parser("compute", help="计算模式：按场景已发布的规则版本算本期数据，不调用大模型")
    p.add_argument("--scenario", required=True)
    p.add_argument("--version", help="规则版本，如 v2；不写用最新发布的版本")
    p.add_argument("--period", help="核算期间，如 2026-09、2026Q3、2026、2026-07~2026-09；不写用发布时的期间")
    p.add_argument("--out", required=True, help="结果目录")
    p.add_argument("--scenario-dir", action="append", default=[], **scen_dir)
    p.add_argument("data", nargs="+", help="本期数据文件")
    p = sub.add_parser("impact", help="改规则前后对比：同一份数据按已发布版本和新模板各算一遍，列出汇总、每个人、每个对象的变化（不调用大模型）")
    p.add_argument("--scenario", required=True)
    p.add_argument("--version", help="对比的已发布版本，不写用最新")
    p.add_argument("--out", required=True, help="新规则所在的案卷目录（里面有 template/），或模板目录")
    p.add_argument("--period", help="核算期间")
    p.add_argument("--scenario-dir", action="append", default=[], **scen_dir)
    p.add_argument("data", nargs="+", help="用来对比的数据文件（通常是上一期的）")
    p = sub.add_parser("confirm")
    p.add_argument("--out", required=True, help="案卷目录")
    p.add_argument("--by", required=True, help="确认人")
    p.add_argument("--note", default="", help="确认说明")
    p.add_argument("--no-review", action="store_true", help="口径单（口径单.json）已在线下逐条核对，不检查网页上的确认记录")
    p.add_argument("--only-result", action="store_true", help="只确认本轮结果，不录入模板（已有模板不动）")
    p.add_argument("--revision", action="append", default=None, help="录入模板的人工调整修订（方案/修订名，可写多次）；录入的调整以后每期都会自动带上")
    p.add_argument("--no-revisions", action="store_true", help="本轮的人工调整修订都不录入模板")
    p.add_argument("data", nargs="*", help="复算用的数据文件（默认用该轮的输入文件）")
    p = sub.add_parser("template-check", help="离线复算候选模板并核对完整金额基线")
    p.add_argument("--out", required=True, help="已出正式结果的案卷目录")
    revisions = p.add_mutually_exclusive_group()
    revisions.add_argument("--revision", action="append", help="用于复算的人工调整修订（方案/修订名，可写多次）")
    revisions.add_argument("--no-revisions", action="store_true", help="只使用依赖所需的修订")
    p.add_argument("data", nargs="*", help="复算用的数据文件（默认用该轮的输入文件）")
    p = sub.add_parser('confirm-totals',help='核对预核算后确认指定版本总额；不会调用模型')
    p.add_argument('--out',required=True)
    p.add_argument('--scheme',required=True)
    p.add_argument('--digest',required=True,help='workflow.json中待确认方案的basis内容指纹')
    p.add_argument('--by',required=True)
    p = sub.add_parser('reexport',help='从已核验固定提成案卷生成新报表版本，不改变金额或原审批，不调用模型')
    p.add_argument('--out',required=True,help='原案卷输出目录')
    p.add_argument('--by',required=True,help='实际报表修订人')
    p = sub.add_parser("negcheck")
    p.add_argument("--out", required=True, help="案卷目录（读其中 case.json 的规则）")
    p.add_argument("--cases", required=True, help="坏数据用例 JSON")
    p.add_argument("--sheet", action="append", default=[], help="数据表名=工作表名，可写多次")
    p.add_argument("files", nargs="+", help="原始材料文件或文件夹")
    p = sub.add_parser("regress")
    p.add_argument("--suite", default=str(Path(__file__).resolve().parent.parent / "evals" / "regress.yaml"),
                   help="场景配置 YAML（默认 evals/regress.yaml）")
    p.add_argument("--runs", type=int, default=3, help="每个场景跑几次，默认 3")
    p.add_argument("--model")
    p.add_argument("--checker", help="交叉验证（独立复读、独立算式）用的另一个模型，如 qwen-a；不写就用主模型自己验证")
    p.add_argument("--only", default="", help="只跑这些场景，逗号分隔")
    p.add_argument("--out", required=True, help="输出目录：每次运行的案卷和 summary.json")
    p.add_argument("--max-steps", type=int, default=150)
    p.add_argument("--max-tokens", type=int, default=4_000_000)
    p.add_argument("--max-minutes", type=float, default=0, help="单次运行（含自动接续）最多多少分钟，超过就跳过这一次接着跑下一个；0 表示不限")
    p.add_argument("--resume", action="store_true", help="接着上次没跑完的跑：同一个 --out 里已跑完的不再跑")
    p.add_argument("--check-only", action="store_true", help="只检查模型能不能调用（主模型和交叉验证模型），不开跑")
    p.add_argument("--baseline", help="上一次回归的输出目录（或 summary.json）：跑完后逐场景对比，标出变差的场景")
    p = sub.add_parser("regress-compare")
    p.add_argument("old", help="上一次回归的输出目录或 summary.json")
    p.add_argument("new", help="这一次回归的输出目录或 summary.json")
    p = sub.add_parser("serve")
    p.add_argument("--data", required=True, help="数据目录：用户、案卷、材料和结果都在这里")
    p.add_argument("--host", default="127.0.0.1", help="默认只监听本机；内网访问请放在 HTTPS 反向代理后面")
    p.add_argument("--port", type=int, default=8080, help="默认 8080（8000 留给本地 vLLM）")
    p.add_argument("--model")
    p.add_argument("--checker", help="交叉验证（独立复读、独立算式）用的另一个模型，如 qwen-a；不写就用主模型自己验证")
    p.add_argument("--mcp-user", help="为一个已有核算账号启用本机 /mcp，令牌从 BONUS_MCP_TOKEN 读取。默认关闭。")
    p.add_argument("--max-parallel", type=int, default=2, help="同时最多运行几个案卷")
    p.add_argument("--max-steps", type=int, default=DEFAULT_MODEL_STEPS, help=f"每轮最多多少次模型请求（自适应核算；审计日志不计入），默认 {DEFAULT_MODEL_STEPS}；累计token和时间上限仍生效")
    p.add_argument("--max-tokens", type=int, default=8_000_000,
                   help="每个网页案卷的累计 token 上限，默认 800 万，跨续跑和服务重启保留用量")
    p.add_argument("--max-seconds", type=float, help="单案卷作业墙时上限；默认240分钟，显式0不设整案墙时，单请求仍有超时和有预算重试")
    p.add_argument("--no-timeout-recovery", action="store_true",help="关闭有预算的单请求中断自动恢复；默认仅确证的墙时超时或服务端断连可额外请求一次，原未知额度保留")
    p.add_argument("--case-token-limit", action="append", default=[], metavar="CASE_ID=TOKENS",
                   help="仅指定案卷使用此累计 token 上限，可重复指定不同案卷。环境变量 BONUS_CASE_TOKEN_LIMITS 可用逗号分隔。")
    p.add_argument("--unlimited-case-tokens", action="append", default=[], metavar="CASE_ID",
                   help="为指定案卷解除累计 token 上限，继续记账；可以重复传入案卷编号")
    p = sub.add_parser("user")
    p.add_argument("action", choices=["add", "single"])
    p.add_argument("--data", required=True)
    p.add_argument("name")
    p.add_argument("--roles", default="editor,approver", help="新增账号默认全部功能；需要分工时才明确指定 editor 或 approver")
    p.add_argument("--display", default="", help="显示的姓名（记入答复人、确认人）")
    p.add_argument("--password-stdin", action="store_true", help="从标准输入读口令（脚本用）")
    p = sub.add_parser("auto")
    p.add_argument("--scenario", help="场景（编制模式）：带上场景说明、输入模板检查和场景记忆；不写按通用流程")
    p.add_argument("--scenario-dir", action="append", default=[], **scen_dir)
    p.add_argument("--no-memory", action="store_true", help="不使用场景记忆（评测时用，避免沿用以前的答复）")
    p.add_argument("--period", help="核算期间，如 2026-09、2026Q3、2026、2026-07~2026-09；新编制必须指定，续跑可沿用上一轮")
    p.add_argument("--period-confirmation", help="只有人工确认材料声明与实际所选核算期间不同仍应按所选期间时，填写程序输出的本版设置签名")
    p.add_argument("--award", help="其他奖编制时明确本次独立奖项名称；不会将其他制度或历史奖金一并计入")
    p.add_argument("--organization", help="所属事业群/部门。其他事业群或部门的提成奖使用 department_commission 独立场景，或选择已配置实际组织的专用场景。")
    p.add_argument("--model")
    p.add_argument("--checker", help="交叉验证（独立复读、独立算式）用的另一个模型，如 qwen-a；不写就用主模型自己验证")
    p.add_argument("--answers", help="财务答复文件（默认读案卷目录里的 questions.yaml）")
    p.add_argument("--out", required=True, help="案卷目录：每轮的输出、问题和工作区都在这里，下一轮接着用")
    p.add_argument("--new", action="store_true", help="忽略案卷目录里上一轮的工作，从头开始")
    p.add_argument("--max-files", type=int, default=30, help="一批最多处理的文件数，防止误传整个目录")
    p.add_argument("--max-steps", type=int, default=DEFAULT_MODEL_STEPS, help=f"安全上限：自适应核算每轮实际模型请求数，其他工作流为工具步数；默认 {DEFAULT_MODEL_STEPS}，完成即停")
    p.add_argument("--max-tokens", type=int, default=4_000_000, help="模型费用上限；普通CLI默认新增窗口，网页案卷默认累计，以--budget-scope为准")
    p.add_argument("--budget-scope", choices=('case','window'), help="case=案卷累计额度；window=本次新增额度。两者均保留此前已用及未确认预留记录")
    p.add_argument("--max-seconds", type=float, help="本次作业的秒数上限；显式0表示不设整案墙时，单请求仍有超时与有预算重试")
    p.add_argument("--no-timeout-recovery", action="store_true",help="关闭有预算的单请求墙时或确证服务端断连自动恢复；原未知用量不退款")
    p.add_argument("--expected", help="期望结果 Excel，只在算完后用来逐个对象核对，不会交给智能体；不要放在输入文件夹里")
    p.add_argument("--expected-column", help="期望结果中应得金额的列名（自动识别不出或有几列时指定）")
    p.add_argument("--pipeline", action="store_true", help="使用固定流程（规划 → 抽取 → 计算），不让模型自主调度")
    p.add_argument("paths", nargs="+", help="本批次的规则文档、Excel 数据，或只包含它们的文件夹")
    a = ap.parse_args(argv)

    if a.cmd in ("auto","serve") and a.max_seconds is not None:
        if not math.isfinite(a.max_seconds) or a.max_seconds < 0:
            ap.error("--max-seconds 必须是非负有限秒数；0表示不设整案墙时")
        if a.cmd=="auto" and a.pipeline:
            ap.error("--max-seconds 仅支持智能体工作流，不能与 --pipeline 同用")

    if a.cmd in {"scenarios", "publish", "compute", "impact"}:
        return _scenario_cmd(a)

    if a.cmd=='reexport':
        from bonus_agent import case as cs
        from bonus_agent.commission_report import reexport_fixed_case
        try:workbook,meta=reexport_fixed_case(Path(a.out),a.by)
        except (cs.ConfirmError,cs.CaseBusyError,ValueError,OSError) as exc:
            print(f'不能重新导出：{exc}');return 1
        print(f'已生成报表版本 {meta["id"]}：{workbook}')
        print('逐项目、逐角色及人员金额与原正式结果一致；原报告和审批未修改。')
        return 0

    if a.cmd == "user":
        import getpass

        from bonus_agent.web import Users
        if a.action=='single':
            try:
                backup=Users(Path(a.data)/'users.yaml').single(a.name)
            except (ValueError,RuntimeError,OSError) as e:
                print(f'失败：{e}');return 1
            print(f'仅保留现有账号 {a.name}，原密码不变，具备全部核算及审批功能。')
            if backup:print('原账户配置已保留为非活动备份；其他账号不能登录。')
            return 0
        if a.password_stdin:
            pw = sys.stdin.readline().rstrip("\n")
        else:
            pw = getpass.getpass("口令（至少 8 位）：")
            if pw != getpass.getpass("再输一次："):
                print("两次输入不一致")
                return 1
        try:
            Users(Path(a.data) / "users.yaml").add(a.name, pw, [r for r in a.roles.split(",") if r], a.display)
        except ValueError as e:
            print(f"失败：{e}")
            return 1
        print(f"已保存用户 {a.name}（{a.roles}）")
        return 0
    if a.cmd == "regress":
        from bonus_agent import regress as rg
        scenarios = rg.load_suite(a.suite)
        only = [x.strip() for x in a.only.split(",") if x.strip()]
        unknown = set(only) - {s.name for s in scenarios}
        if unknown:
            print(f"场景配置里没有：{'、'.join(sorted(unknown))}（有：{'、'.join(s.name for s in scenarios)}）")
            return 1
        scenarios = [s for s in scenarios if not only or s.name in only]
        missing = [f"{s.name}：{p}" for s in scenarios for p in s.inputs + [s.expected, s.answers] if p and not p.exists()]
        if missing:
            print("找不到这些文件，对应场景会跳过：\n  " + "\n  ".join(missing))
            if len({m.split("：", 1)[0] for m in missing}) == len(scenarios):
                return 1
        cfg = load_config()
        name = a.model or cfg["default"]
        hist = cfg["models"].get(name, {}).get("max_history_chars", 40000)
        ok, checks = rg.preflight(LLM.from_config(a.model, cfg, a.checker))
        print("模型检查：\n  " + "\n  ".join(checks), flush=True)
        if not ok:
            print("主模型调不通，没有开跑。请先确认模型服务已启动、地址和 key 正确。")
            return 1
        if a.check_only:
            return 0
        summary = rg.run_suite(scenarios, Path(a.out), lambda: LLM.from_config(a.model, cfg, a.checker), runs=a.runs,
                               meta={"模型": name, "交叉验证模型": a.checker or "", "场景配置": str(a.suite)}, max_steps=a.max_steps,
                               max_tokens=a.max_tokens, max_history_chars=hist,
                               max_minutes=a.max_minutes, resume=a.resume)
        print("\n" + "\n".join(rg.lines(summary)))
        print(f"\n汇总已写入 {Path(a.out) / rg.SUMMARY}")
        if a.baseline:
            print(f"\n和 {a.baseline} 对比：\n" + "\n".join(rg.compare(summary, rg.load_summary(a.baseline))))
        return 0 if summary["总计"]["算错没拦住"] == 0 else 2
    if a.cmd == "regress-compare":
        from bonus_agent import regress as rg
        print("\n".join(rg.compare(rg.load_summary(a.new), rg.load_summary(a.old))))
        return 0
    if a.cmd == "negcheck":
        from bonus_agent import case as cs
        from bonus_agent.auto import collect_files
        from bonus_agent.negcheck import replay, report
        case = cs.load_case(Path(a.out))
        if not case or not case.get("workspace"):
            print(f"{a.out} 里没有案卷记录（case.json）")
            return 1
        sheets = dict(s.split("=", 1) for s in a.sheet)
        try:
            res = replay(case["workspace"], collect_files(a.files), json.loads(Path(a.cases).read_text(encoding="utf-8")), sheets)
        except ValueError as e:
            print(f"失败：{e}")
            return 1
        print("\n".join(report(res)))
        return 0 if all(r.blocked for r in res) else 3
    if a.cmd == "serve":
        from bonus_agent.web import serve
        configured = os.environ.get("BONUS_CASE_TOKEN_LIMITS", "").strip()
        limits = [*a.case_token_limit, *(configured.split(",") if configured else [])]
        serve(a.data, a.host, a.port, a.model, max_parallel=a.max_parallel, checker=a.checker,
              max_steps=a.max_steps, max_tokens=a.max_tokens, unlimited_case_tokens=a.unlimited_case_tokens,
              **({"case_token_limits": limits} if limits else {}),
              **({'mcp_user':a.mcp_user} if a.mcp_user is not None else {}),
              auto_timeout_recovery=not a.no_timeout_recovery,
              **({'max_seconds':a.max_seconds} if a.max_seconds is not None else {}))
        return 0
    cfg = load_config()
    if a.cmd == "models":
        remote: dict[str, set[str] | str] = {}
        if a.remote:
            for prov in sorted({m["provider"] for m in cfg["models"].values()}):
                if prov == "local_vllm":   # 选型阶段还没部署，查不到是正常的
                    try:
                        remote[prov] = set(list_remote(prov, cfg))
                    except LLMError:
                        remote[prov] = "本地 vLLM 还未部署（选型完成、部署后才需要），已跳过"
                    continue
                try:
                    remote[prov] = set(list_remote(prov, cfg))
                except LLMError as e:
                    remote[prov] = str(e)
        for name, m in cfg["models"].items():
            mark = "（默认）" if name == cfg["default"] else ""
            tags = [g for g, ms in [("候选", cfg.get("candidates", []))] + list(cfg.get("groups", {}).items())
                    if name in ms]
            line = f"{name}{mark}: {m['provider']} / {m['model']}" + (f"  [{', '.join(tags)}]" if tags else "")
            if a.remote:
                r = remote[m["provider"]]
                line += "  无法查询" if isinstance(r, str) else ("  可用" if m["model"] in r else "  不可用")
            print(line)
        for prov, r in remote.items():
            if isinstance(r, str):
                print(f"\n{r}")
            else:
                print(f"\n{prov} 共返回 {len(r)} 个模型，其中名字含 vl / 3.5 / 3.6 的：")
                print("  " + ", ".join(x for x in sorted(r) if any(k in x for k in ("vl", "3.5", "3.6", "omni"))))
        return 0

    if a.cmd == "extract":
        llm = LLM.from_config(a.model, cfg)
        res = extract(llm, a.docs, load_datasets(a.datasets), name=a.name, version=a.version,
                      direct_images=a.direct_images)
        out = Path(a.out)
        if res.ruleset is not None:
            out.write_text(res.ruleset.dump_yaml(), encoding="utf-8")
            print(f"规则草稿已写出：{out}")
        qpath = out.with_suffix(".questions.json")
        qpath.write_text(json.dumps({
            "questions": [q.model_dump() for q in res.questions],
            "issues": [i.to_dict() for i in res.issues],
            "transcripts": res.transcripts,
            "usage": vars(res.usage),
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"问题卡与校验结果：{qpath}")
        for q in res.questions:
            print(f"  ? {q.text}  选项：{' / '.join(q.options)}")
        for i in res.issues:
            print(f"  {i}")
        if res.error:
            print(f"失败：{res.error}")
        return 0 if res.ok else 1

    if a.cmd == "map":
        rs = RuleSet.load(a.rules)
        llm = None if a.no_llm else LLM.from_config(a.model, cfg)
        m = suggest(rs, [s for f in a.data for s in detect(f)], llm)
        print(yaml.safe_dump({k: v.model_dump(exclude_none=True) for k, v in m.items()}, allow_unicode=True, sort_keys=False))
        return 0
    if a.cmd == 'confirm-totals':
        from bonus_agent.case import ConfirmError,confirm_totals
        try:
            result=confirm_totals(Path(a.out),a.scheme,a.digest,a.by)
        except ConfirmError as exc:
            print(f'不能确认：{exc}');return 1
        print(f'已确认 {result["scheme"]} 总额；用同一输出目录继续auto进行人员分配。')
        return 0
    if a.cmd == "template-check":
        from bonus_agent.case import CaseBusyError, ConfirmError, check_template
        try:
            result = check_template(Path(a.out), [Path(x) for x in a.data] or None,
                                    revisions=[] if a.no_revisions else a.revision)
        except (CaseBusyError, ConfirmError) as exc:
            print(f"候选模板复算失败：{exc}")
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if a.cmd == "confirm":
        from bonus_agent.case import CaseBusyError, ConfirmError, confirm, confirm_options
        opts = confirm_options(Path(a.out))
        if not a.only_result:     # 录入前先列出要录入什么：规则改动、人工调整修订
            print(f"第 {opts['round']} 轮将录入模板的规则" + ("（相对已有模板的改动）" if opts["has_template"] else "") + "：")
            for line in opts["rule_changes"] or ["规则没有改动"]:
                print(f"  - {line}")
            for r in opts["revisions"]:
                must = f"（方案 {'、'.join(r['required_by'])} 引用了它的结果，必须录入）" if r["required_by"] else ""
                print(f"  修订 {r['key']}{'（本轮新增）' if r['new'] else ''}{must}：" + "；".join(
                    f"{x['node']} {x['amount']}（{x['reason']}）" for x in r["adjustments"][:5])
                      + ("……" if len(r["adjustments"]) > 5 else ""))
        revisions = [] if a.no_revisions else a.revision
        try:
            tpl = confirm(Path(a.out), a.by, a.note, [Path(x) for x in a.data] or None, review=not a.no_review,
                          save_template=not a.only_result, revisions=revisions)
        except (CaseBusyError, ConfirmError) as e:
            print(f"不能确认：{e}")
            if opts["revisions"] and revisions is None and not a.only_result:
                print("选择：--revision 方案/修订（可写多次）录入指定修订；--no-revisions 都不录入；--only-result 只确认结果不录入模板")
            return 1
        if tpl is None:
            print(f"已确认第 {opts['round']} 轮结果，未录入模板（已有模板不动）")
            return 0
        print(f"已确认并冻结为模板：{tpl}（按模板复算，与该轮结果逐分一致）")
        print(f"以后每期：bonus run-template --template {tpl} --out 结果目录 数据文件...")
        print("属于某个场景时，发布成场景的规则版本：bonus-agent publish --scenario 场景 --out 案卷目录 --by 发布人")
        return 0
    if a.cmd == "auto" and not a.pipeline:
        return _agent(a, cfg)
    if a.cmd == "auto":
        from bonus_agent.auto import run_auto
        answers = yaml.safe_load(Path(a.answers).read_text(encoding="utf-8")) if a.answers else None
        llm = LLM.from_config(a.model, cfg, a.checker)
        print(f"使用模型 {llm.name}（固定流程）", flush=True)

        def show(files):
            print(f"本批次共 {len(files)} 个文件：", flush=True)
            for f in files:
                print(f"  {f}", flush=True)
            print("统筹规划中 ...", flush=True)

        ar = run_auto(llm, a.paths, a.out, answers=answers, max_files=a.max_files, on_files=show)
        po = ar.plan
        if po.plan:
            print(f"\n【规划】{po.plan.summary}")
            print("  分配层级：" + " → ".join(lv.level for lv in po.plan.hierarchy))
            for n, m in po.mapping.items():
                print(f"  数据表 {n} ← {m.file}/{m.sheet}（{len(m.columns)} 个字段）")
            for w in po.warnings:
                print(f"  注意：{w}")
        if ar.result is not None:
            print(f"\n【结果】奖金池 {Decimal(ar.result.pool):,}，结果已写入 {ar.outputs.get('excel')}")
        if ar.questions:
            print(f"\n【待确认问题】{len(ar.questions)} 个（已按建议理解先算，答复后用 --answers 重跑）：")
            for stage, q in ar.questions:
                print(f"  [{stage}] {q.text}  选项：{' / '.join(q.options)}")
        for i in ar.issues:
            if i.severity == "warning":
                print(f"  {i}")
        if ar.error:
            print(f"\n失败：{ar.error}")
            for e in po.errors:
                print(f"  - {e}")
        print(f"\n输出目录：{a.out}（规则 rules.yaml、映射 mapping.yaml、问题 questions.yaml、日志 agent_log.json）")
        u = llm.usage
        print(f"调用 {u.calls} 次，输入 {u.prompt_tokens} tokens，输出 {u.completion_tokens} tokens，耗时 {u.latency_s:.0f} 秒")
        return 0 if ar.ok else 1
    return 2


def _scenario_cmd(a) -> int:
    from bonus_agent.scenarios import Registry, ScenarioError
    from bonus_agent.scenarios import releases as rl
    reg = Registry(a.scenario_dir)
    try:
        if a.cmd == "scenarios":
            for sc in reg.list():
                rels = reg.releases(sc.id)
                print(f"{sc.label}：" + ("；".join(r.summary for r in rels) if rels else "还没有发布的规则版本")
                      + f"\n    场景包 {sc.dir}" + (f"\n    {sc.description.strip()}" if sc.description.strip() else ""))
            print(f"\n规则版本和场景记忆保存在：{reg.home}")
            return 0
        if a.cmd == "publish":
            from bonus_agent.case import load_case
            out = Path(a.out)
            case = load_case(out) or {}
            if not case.get("confirmed"):
                print(f"{out} 还没有确认（先 bonus-agent confirm）")
                return 1
            if case["confirmed"].get("template", "") is None:
                print(f"{out} 最近一次确认只确认了结果、没有录入模板，不能发布（重新确认并录入模板后再发布）")
                return 1
            qs = yaml.safe_load((out / "questions.yaml").read_text(encoding="utf-8")) if (out / "questions.yaml").exists() else []
            rel = rl.publish(reg, a.scenario, out / "template", a.by, a.note, source=str(out), questions=qs,
                             repairs=(case.get("workspace") or {}).get("repairs"))
            print(f"已发布 {reg.get(a.scenario).name} 规则版本 {rel.version}：{rel.dir}")
            for x in rel.info["acceptance"]:
                print(f"  验收「{x['id']}」通过：" + "；".join(x["lines"]))
            return 0
        if a.cmd == "impact":
            rel = rl.get_release(reg, a.scenario, a.version)
            new = Path(a.out) / "template" if (Path(a.out) / "template").is_dir() else Path(a.out)
            imp = rl.impact(rel.dir, new, [Path(x) for x in a.data], a.period)
            print(f"和已发布版本 {rel.version} 比：")
            print("\n".join(rl.impact_lines(imp)))
            return 0
        c = rl.compute(reg, a.scenario, [Path(x) for x in a.data], a.out, a.version, a.period)
    except rl.InputError as e:
        print(f"不能计算：{e}\n（检查结果已写入 {Path(a.out) / '输入检查.txt'}）")
        return 1
    except ScenarioError as e:
        print(f"失败：{e}")
        return 1
    except Exception as e:      # 计算引擎报的数据问题（如缺列、主键重复）
        print(f"计算失败：{e}")
        return 1
    print(f"按 {c.release.scenario} 规则版本 {c.release.version} 算完（未调用大模型）"
          + (f"，核算期间 {c.period}" if c.period else "") + "：")
    print(c.report.text())
    for w in c.warnings:
        print(f"  提醒：{w}")
    for p in c.written:
        print(f"  {p}")
    return 0


def _agent(a, cfg) -> int:
    wall_started=time.monotonic()
    from bonus_agent.agent import ToolError, run_agent
    from bonus_agent.commission_sources import ChainError
    from bonus_agent.recovery import RunBudget, DEFAULT_JOB_SECONDS

    from bonus_agent import case as cs
    answers = yaml.safe_load(Path(a.answers).read_text(encoding="utf-8")) if a.answers else None
    from bonus_agent.scenarios import Registry, ScenarioError
    from bonus_agent.scenarios.context import prepare_author_case
    try:
        scenario = prepare_author_case(Registry(a.scenario_dir),a.scenario,a.paths,a.out,
            use_memory=not a.no_memory,period=a.period,resume=not a.new,award_target=getattr(a,'award',None),require_award=True,
            organization_scope=getattr(a,'organization',None))
        if scenario:scenario.period_confirmation=getattr(a,'period_confirmation',None) or ''
    except ScenarioError as e:
        print(f"失败：{e}")
        return 1
    llm = LLM.from_config(a.model, cfg, a.checker)
    hist = cfg["models"][llm.name].get("max_history_chars", 40000)
    print(f"使用模型 {llm.name}，智能体开始工作 ...", flush=True)

    trace = os.environ.get("BONUS_AGENT_TRACE")     # 调试用：每一步的完整参数和结果逐行写入这个文件（JSON Lines）

    def show(n, step):
        args = json.dumps(step.args, ensure_ascii=False)
        if trace:
            with open(trace, "a", encoding="utf-8") as f:
                f.write(json.dumps({"n": n, "tool": step.tool, "args": step.args, "ok": step.ok, "result": step.result},
                                   ensure_ascii=False) + "\n")
        print(f"  [{n:02d}] {step.tool} {args[:100]}{'…' if len(args) > 100 else ''}", flush=True)
        lines = step.result.splitlines() or [""]
        if step.ok:
            print(f"       ✓ {lines[0][:150]}", flush=True)
        else:   # 失败时显示完整原因，方便判断是模型的问题还是规则表达不了
            print(f"       ✗ {lines[0][:300]}", flush=True)
            for ln in lines[1:20]:
                print(f"         {ln[:300]}", flush=True)
            if len(lines) > 20:
                print(f"         ……共 {len(lines)} 行，完整内容见 agent_log.json", flush=True)

    try:
        out=Path(a.out).resolve();web_case=out.name=='out' and (out.parent/'meta.json').is_file()
        budget_dir=(out.parent if web_case else out)/'.model_budget'
        limit_scope=getattr(a,'budget_scope',None) or ('case' if web_case else 'window')
        with cs.case_lock(budget_dir):
            budget=RunBudget.for_case(budget_dir/'usage.json',out,llm.usage.prompt_tokens+llm.usage.completion_tokens,a.max_tokens,
                                       limit_scope=limit_scope,max_seconds=a.max_seconds if a.max_seconds is not None else DEFAULT_JOB_SECONDS,
                                       auto_timeout_recovery=not getattr(a,'no_timeout_recovery',False))
            print(f"额度范围：{'案卷累计' if limit_scope=='case' else '本次新增'}，剩余 {budget.snapshot()['remaining_tokens']} tokens；已用及未知预留保留",flush=True)
            ar = run_agent(llm, a.paths, out, answers=answers, max_steps=a.max_steps, max_tokens=budget.max_tokens,
                           exclude=[a.expected] if a.expected else [],max_history_chars=hist, resume=not a.new,
                           max_files=a.max_files, on_step=show, scenario=scenario, period=a.period, run_budget=budget)
    except (ToolError,ChainError,cs.CaseBusyError) as e:
        print(f"失败：{e}")
        return 1
    if ar.ws.summary:
        print(f"\n【方案】{ar.ws.summary}")
    for name, revs in ar.results.items():
        for rev, res in revs.items():
            label = "" if ar.single else f"「{name}{'' if rev == 'R0' else ' ' + rev}」"
            print(f"【结果】{label}奖金池 {Decimal(res.pool):,}")
    if ar.results:
        print(f"结果已写入 {ar.outputs.get('excel')}" + ("" if ar.single else "（各方案明细见同目录 result_*.xlsx）"))
        print(f"【复算核对】{ar.recheck}")
    if a.expected and ar.results:
        from bonus_agent.compare import compare_expected, report
        lines = report(compare_expected(ar.results, a.expected, a.expected_column))
        (Path(a.out) / "expected_check.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        print("\n【与期望结果核对】（已写入 expected_check.txt）")
        for ln in lines:
            print(f"  {ln}")
    if ar.round > 1:
        ch = "；".join(f"{k} {'、'.join(v)}" for k, v in (ar.changes or {}).items() if v) or "无"
        print(f"\n【第 {ar.round} 轮】文件变化：{ch}；规则改动：{'；'.join(ar.rule_changes) or '无'}")
        if ar.compared:
            print(f"  与上一轮相比金额变化的对象 {len(ar.diff_rows)} 个（见 result.xlsx「与上一轮对比」）")
    if ar.questions:
        print(f"\n【问题】{len(ar.questions)} 个：")
        for q in ar.questions:
            state = (f"已答复：{q.answer}" if q.answer else f"已撤回：{q.withdrawn}" if q.withdrawn
                     else "等待答复" if q.blocking else "提示")
            print(f"  {q.id}. {q.text}  选项：{' / '.join(q.options) or '无'}  [{state}]")
    if ar.status == "NEEDS_CONFIRMATION":
        print(f"\n【状态】NEEDS_CONFIRMATION：{len(ar.pending)} 个问题等财务答复，本轮不出结果。")
        print(f"  下一步：在 {Path(a.out) / 'questions.yaml'} 的 answer 填写答复（有补充材料放进材料文件夹），"
              f"然后用同一个 --out 再运行一次，会从这一轮接着做。")
    if ar.status == 'AWAITING_TOTAL_CONFIRMATION':
        print('\n【等待总额确认】请核对总额预核算.xlsx，再在页面确认，或使用confirm-totals命令确认指定版本。人员正式金额尚未生成。')
    if ar.status == 'AWAITING_REVIEW':
        print('\n【等待独立复核】'+ar.ws.workflow.get('review_error',{}).get('error',''))
    if ar.error:
        from bonus_agent.failure import to_text
        print(f"\n未完成：{to_text(ar.error, diagnosis=ar.failure_context).replace('点「重试」', '用同一个 --out 再运行一次')}\n  详细信息：{ar.error}")
    print(f"\n输出目录：{a.out}（result*.xlsx、rules*.yaml、mapping.yaml、questions.yaml、agent_log.json）")
    u = llm.usage
    cached = f"（其中命中缓存 {u.cached_tokens}）" if u.cached_tokens else ""
    print(f"共 {len(ar.steps)} 步，调用模型 {u.calls} 次，输入 {u.prompt_tokens} tokens{cached}，输出 {u.completion_tokens} tokens，"
          f"平均每次输入 {u.prompt_tokens // max(u.calls, 1)}，模型请求耗时 {u.latency_s:.0f} 秒，本轮总耗时 {time.monotonic()-wall_started:.0f} 秒"
          + (f"；其中 {ar.deep_steps} 步出错后深度思考" if ar.deep_steps else ""))
    for r in ar.ws.triage_report():
        print(f"材料预筛：{r}")
    return {"OK": 0, "NEEDS_CONFIRMATION": 3,'AWAITING_TOTAL_CONFIRMATION':3,'AWAITING_REVIEW':3}.get(ar.status, 1)


if __name__ == "__main__":
    sys.exit(main())
