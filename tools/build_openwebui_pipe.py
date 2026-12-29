"""Build an inspectable, single-source Open WebUI function from local Python modules.

No wheel, network, code loader, project files, prompts from cases, or secrets are
needed at install time. Each factory is ordinary Python in a separate scope.
"""
import argparse
import ast
import importlib.util
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENTRY = "integrations.openwebui_bonus_pipe"
# Small leaf modules of otherwise unrelated subsystems. Only include the used
# definitions. The entire calculation workflow, contracts and checks are kept.
ONLY = {
    "bonus_agent.agent_transport": "TransportError",
    "bonus_agent.web_links": "re IPv4Address IPv6Address public_origin",
    "bonus_agent.llm": "json math LLMError model_json_decoder",
    "bonus_agent.mcp.calculator": "date Decimal json hashlib wire encode digest",
    "bonus_agent.calculation_cli": (
        "json re Path WaitingForUser NeedEvidence fingerprint Workflow digest run conversation manifest"
    ),
    "bonus_agent.calculation_openai": "output_format final_message extract ReplyFormatError SessionStop strict_object",
    "bonus_agent.calculation_session": (
        "closing Path json sqlite3 hashlib time Meter ModelSession SessionStop ReservationTooLarge ReplyFormatError strict_object"
    ),
    "bonus_core.data.table": "date datetime timedelta unicodedata re _DATE to_date _to_date ConvertError",
    "bonus_core.dsl.models": "Decimal to_decimal",
    "bonus_core.calculator.excel_projection": "month_key",
    "bonus_agent.parsing.docs": (
        "Block ParsedDoc md_table parse_docx parse_pptx dataclass field Path hashlib re mimetypes math "
        "CURRENT_SOURCE_READER LEGACY_SOURCE_READER"
    ),
}


def names(stmt):
    if isinstance(stmt, (ast.ImportFrom, ast.Import)):
        return {a.asname or a.name for a in stmt.names}
    if isinstance(stmt, ast.Assign):
        return {n.id for n in stmt.targets if isinstance(n, ast.Name)}
    return {getattr(stmt, "name", "")}


def source(module):
    file = ROOT.joinpath(*module.split(".")).with_suffix(".py")
    tree = ast.parse(file.read_text("utf-8-sig"))
    if module in ONLY:
        wanted = set(ONLY[module].split())
        tree.body = [s for s in tree.body if names(s) & wanted]
    return tree


def symbol(mod):
    return "_package_" + mod.replace(".", "_")


class LocalImports(ast.NodeTransformer):
    def __init__(self, name, pending):
        self.name, self.pending = name, pending

    def visit_ImportFrom(self, node):
        if node.module == "__future__":
            return None
        if node.level:
            mod = importlib.util.resolve_name("." * node.level + (node.module or ""), self.name.rsplit(".", 1)[0])
        else:
            mod = node.module
        if mod.split(".")[0] not in {"bonus_agent", "bonus_core", "integrations"}:
            return node
        statements = []
        for item in node.names:
            assert item.name != "*"
            dep = mod if node.module else mod + "." + item.name
            self.pending.add(dep)
            value = symbol(dep) + "()" + ("." + item.name if node.module else "")
            statements.extend(ast.parse((item.asname or item.name) + " = " + value).body)
        return statements


def build(webui_url="", grant=None, *, case_chat=None, case_tokens=None):
    pending, modules = {ENTRY}, {}
    while pending:
        mod = min(pending)
        pending.remove(mod)
        if mod not in modules:
            modules[mod] = LocalImports(mod, pending).visit(source(mod))
    entry = modules.pop(ENTRY)
    if case_chat is not None or case_tokens is not None:
        from hashlib import sha256
        if (not isinstance(case_chat,str) or not case_chat.strip()
                or type(case_tokens) is not int or not 0 < case_tokens < 2**63):
            raise ValueError("Specify one chat and its original positive case budget")
        case = sha256(json.dumps(case_chat, ensure_ascii=False).encode()).hexdigest()
        target, = [s for s in entry.body if "CASE_BUDGET" in names(s)]
        target.value = ast.parse(repr(dict(chat=case,tokens=case_tokens)),mode="eval").body
    if grant is not None:
        fields = {"chat","package","previous","ceiling","used","reserved","calls","next"}
        amounts = ("previous","ceiling","used","reserved","calls")
        if (type(grant) is not dict or set(grant)!=fields or type(grant["next"]) is not dict
                or not all(type(grant[k]) is int and 0<=grant[k]<2**63 for k in amounts)
                or not 0<grant["previous"]<grant["ceiling"] or not grant["calls"]
                or not all(type(x) is str and re.fullmatch("[0-9a-f]{64}",x)
                           for x in (grant["chat"],grant["package"],*grant["next"]))
                or not all(type(x) is int and x>0 for x in grant["next"].values())):
            raise ValueError("invalid deployment grant")
        if case_chat is not None and (grant["chat"]!=case or grant["next"] or grant["previous"]<case_tokens):
            raise ValueError("Case budget extension must belong exclusively to that original chat")
        target, = [s for s in entry.body if "GRANT" in names(s)]
        target.value = ast.parse(repr(grant),mode="eval").body
    if webui_url:
        # Reuse the same site validator used by the runtime, even when this
        # build script is launched without an editable installation.
        import runpy
        validate = runpy.run_path(str(ROOT / "bonus_agent" / "web_links.py"))["public_origin"]
        target, = [s for s in entry.body if "WEBUI_ORIGIN" in names(s)]
        target.value = ast.Constant(validate(webui_url))
    # The WebUI manifest reader requires triple quotes on separate lines.
    header = '"""' + entry.body.pop(0).value.value + '"""'
    blocks = [header, "import functools as _ft, types as _types"]
    for mod, tree in sorted(modules.items()):
        # Indent whole lines, preserving the exact text of multiline strings
        # by letting the AST writer quote string literals in function bodies.
        wrapper = ast.parse("@_ft.cache\ndef " + symbol(mod) + "():\n    return _types.SimpleNamespace(**locals())")
        wrapper.body[0].body[:0] = tree.body
        blocks.append("# " + mod + "\n" + ast.unparse(wrapper))
    # The admin installer should only load the Pipe interface. Load the
    # spreadsheet readers when the selected user actually invokes it.
    wrapper = ast.parse("@_ft.cache\ndef _agent_service():\n    return _types.SimpleNamespace(**locals())")
    wrapper.body[0].body[:0] = entry.body
    blocks.append(ast.unparse(wrapper))
    blocks.append('''
class Pipe:
    def __init__(self):
        self.name = "奖金核算与独立复核"
        self.file_handler = True

    async def pipe(self, body: dict, __user__: dict, __request__, __chat_id__=None,
                   __tools__=None, __files__=None, __task__=None, __event_emitter__=None, __metadata__=None):
        if __task__:
            return "奖金核算"
        if not __user__ or __user__.get("role") != "admin":
            return "仅已授权管理员可使用本次核算。"
        try:
            service = _agent_service()
        except ImportError as exc:
            return "核算组件缺少依赖 " + (exc.name or "未知") + "，未调用模型。"
        except Exception as exc:
            return "核算组件未能启动（" + type(exc).__name__ + "），未调用模型。"
        return await service.Pipe().pipe(body, __user__, __request__, __chat_id__,
                                         __tools__, __files__, __task__, __event_emitter__, __metadata__)
''')
    result = "\n\n".join(blocks) + "\n"
    compile(result, "<bonus-pipe>", "exec")
    return result


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out", type=Path)
    ap.add_argument("--webui-url", default="", help="Open WebUI browser origin. Defaults to the site's WEBUI_URL.")
    ap.add_argument("--budget-grant",type=Path,help="Local approved scope and ledger snapshot. No API keys.")
    ap.add_argument("--case-chat", help="Existing WebUI chat identifier for an explicitly budgeted trial")
    ap.add_argument("--case-tokens", type=int, help="Independent cumulative ceiling for that chat only")
    args = ap.parse_args()
    content = build(args.webui_url, json.loads(args.budget_grant.read_bytes()) if args.budget_grant else None,
                    case_chat=args.case_chat,case_tokens=args.case_tokens)
    version = re.search(r"^version: (\d+\.\d+\.\d+)$", content, re.M)[1]
    package = [{"id": "bonus_verified_" + version.replace(".", ""), "name": "奖金核算与独立复核 " + version,
                "type": "pipe", "content": content,
                "meta": {"description": "原件核算、独立复核、版本确认及 Excel 附件"}}]
    args.out.parent.mkdir(exist_ok=True, parents=True)
    args.out.write_text(json.dumps(package, ensure_ascii=False), encoding="utf8")
    print(args.out.name, args.out.stat().st_size)


if __name__ == "__main__":
    main()
