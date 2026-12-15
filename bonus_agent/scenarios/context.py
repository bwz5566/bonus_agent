"""编制模式交给智能体的场景信息：场景说明（财务给的规则和口径）、输入模板和本次材料的检查结果、场景记忆。
这些都是场景包和财务确认过的内容，随场景变化；通用提示词里不写任何场景专属的内容。"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from bonus_agent.scenarios import InputTable, Registry, Scenario, ScenarioError
from bonus_agent.scenarios.inputs import check_inputs, template_text
from bonus_agent.scenarios.identity import is_adaptive_execution,LEGACY_SCHEME


def guide_file(reg: Registry, sc: Scenario) -> Path | None:
    """场景说明作为一份材料交给智能体（能按原文引用、核对出处）：放在本机场景目录下，内容变了才重写。"""
    return _stage_document(reg, sc, f"场景说明（{sc.name}）.md", sc.guide_text())


def _stage_document(reg, sc, name, text):
    if not text:
        return None
    p = reg.data_dir(sc.id) / "staged" / name
    if not p.exists() or p.read_text(encoding="utf-8") != text:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return p


def agent_brief(reg: Registry, sc: Scenario, files: list[str | Path], *, use_memory: bool = True,
                confirmations=(), output_source=None,memory_root=None) -> str:
    parts = [f"【场景】{sc.name}" + (f"：{sc.description.strip()}" if sc.description.strip() else "")
             + "\n本批次按这个场景计算，只用这个场景的规则和输入格式。"]
    guide = guide_file(reg, sc)
    if guide:
        parts.append(f"【场景说明】材料里的「{guide.name}」是财务为这个场景定的规则和口径，与其他材料同等效力；"
                     "与其他材料冲突、或说明里没写清楚的，用 ask_question 提问，不要自己选。")
    play = sc.playbook_text()
    if play:
        parts.append("【做法】这类奖金固定的做法：按下面的步骤做，表和表照这里写的关系连，每一步做完按这里的自查项核对后再往下走。"
                     "做法只管怎么做，不给参数和金额：参数、比例、名单、口径一律从材料原文读，并照常登记台账、摘条款。"
                     "本次材料和做法对不上（如多了一类表、少了一步、关系不一样）时以材料为准，用 ask_question 说明哪里不一样再继续：\n"
                     + play)
    tpl = template_text(sc)
    if tpl:
        rep = check_inputs(sc, files)
        parts.append("【输入模板】本场景每期的数据按下面的表和列提供：\n" + tpl + "\n" + rep.text()
                     + ("\n有错误时：先用 ask_question 请财务确认或补正数据，不要自己猜测或改用别的列。" if rep.errors else ""))
    if sc.outputs.strip():
        citation = f"原文可引用材料「{output_source.name}」。\n" if output_source else ""
        parts.append("【输出要求】" + citation + sc.outputs.strip())
    if confirmations:
        parts.append("【本批已确认口径】核算期间及所有原始规则、业务材料指纹已经匹配。"
                     "以下正式确认文件作为可引用依据；只登记实际参与计算的参数，行号、页码与例子是定位信息。"
                     "新财务答复与本记录冲突时须核对适用范围。\n"
                     + "\n\n".join(f"《{file.name}》原文：\n" + file.read_text(encoding="utf-8").strip()
                                      for file in confirmations))
    if use_memory and sc.memory:
        from bonus_agent.scenarios.memory import ScenarioMemory
        mem = (ScenarioMemory(memory_root/'memory.yaml') if memory_root is not None else reg.memory(sc.id)).brief()
        if mem:
            parts.append("【场景记忆】以前在这个场景里财务确认过的口径，以及已发布案卷的修复检查提示。问答口径在本次材料同样适用时可以采用，"
                         "在 note 里注明“沿用场景记忆”；修复提示仅原案验证，不能直接当成费率或默认政策。"
                         "材料变了、与本次材料冲突或拿不准是否适用时，仍要提问：\n" + mem)
    return "\n\n".join(parts)


@dataclass
class AgentScenario:
    """交给 run_agent 的场景信息：brief 放进任务说明，files 作为材料一起读（场景说明）。"""
    id: str
    brief: str
    files: list[Path] = field(default_factory=list)
    outputs: str = ""          # 场景的输出要求：有的话，规则里要写 report（汇总核算、分配人员金额）
    regressions: list[dict] = field(default_factory=list, repr=False)  # server-only holdout references; never in brief
    inputs: list[InputTable] = field(default_factory=list)
    supplements: list[Path] = field(default_factory=list)
    execution: str = 'generic'
    rule_store: Path | None = None  # fixed-chain, versioned financial decisions
    use_memory: bool = False
    memory_store: Path | None = None
    memory_requested: bool | None = None
    period_confirmation: str = ''
    award_scheme: str = ''
    planning: str = ''
    award_target: str = ''  # explicit one-award scope, case-local, not a financial rule
    business_scope: dict = field(default_factory=dict) # exact current organization/award applicability
    registered_confirmations: dict = field(default_factory=dict, repr=False) # actual matched scenario registrations, never model-authored


def expand(paths: list[str | Path]) -> list[Path]:
    out = []
    for p in map(Path, paths):
        out += sorted(x for x in p.rglob("*") if x.is_file()) if p.is_dir() else [p]
    return out


def _matching_confirmations(sc, materials, guide, period, *, scope=None):
    from bonus_agent.auto import collect_files
    from bonus_agent.case import fingerprint, sha256
    from bonus_core.data.period import Period

    if not period or not sc.confirmed_batches:
        return [],{}
    label = Period.parse(period).label
    matching_period = [entry for entry in sc.confirmed_batches if Period.parse(entry.period).label == label]
    if not matching_period:
        return [],{}
    hashes = fingerprint(collect_files(materials) + ([guide] if guide else []))
    selected = [];records={}
    for entry in matching_period:
        if entry.material_hashes != hashes:
            continue
        path = sc.file(entry.document)
        if not path.is_file() or sha256(path) != entry.document_sha256:
            raise ScenarioError(f"本批确认文件缺失或已修改：{entry.document}；须核对确认版本")
        selected.append(path)
        record={'period':label,'material_hashes':dict(entry.material_hashes),'guide_name':guide.name if guide else None,
                'document_sha256':entry.document_sha256,'business_scope':dict(scope or {})}
        if path.name in records and records[path.name]!=record:
            raise ScenarioError(f"本批确认文件名重复且登记不同：{path.name}；请核对实际确认来源")
        records[path.name]=record
    return list(dict.fromkeys(selected)),records


def prepare(reg: Registry, scenario_id: str, materials: list[str | Path], *, use_memory: bool = True,
            period: str | None = None, execution_override=None, native_preparation=False, include_input_contract=False,
            legacy_namespace=False) -> AgentScenario:
    sc = reg.get(scenario_id)
    from bonus_agent.scenarios.scope import validate_organization_materials,scope_note
    if sc.independent_scope:raise ScenarioError('独立部门核算请先通过正式编制入口明确所属事业群/部门；不能加载共享规则版本。')
    if sc.business_scope:
        try:validate_organization_materials(sc.organization_scope,materials)
        except ValueError as exc:raise ScenarioError(str(exc)) from None
    scope={} if legacy_namespace else sc.business_scope
    state_root=reg.data_dir(sc.id) if legacy_namespace else reg.state_dir(sc.id)
    guide = guide_file(reg, sc)
    output = _stage_document(reg, sc, f"场景输出要求（{sc.name}）.md", sc.outputs.strip())
    confirmations,registered = _matching_confirmations(sc, materials, guide, period,scope=scope)
    supplements = ([output] if output else []) + confirmations
    execution=execution_override or sc.execution
    if native_preparation and is_adaptive_execution(execution) and include_input_contract and sc.inputs:
        # The current input authority is an actual scene document, not an
        # eager legacy table-detection/cache check and never a polluting
        # hidden history prompt. It must be bound against physical sources.
        source=_stage_document(reg,sc,f'场景输入要求（{sc.name}）.md',template_text(sc))
        if source:supplements.append(source)
    cases = [{"id": c.id, "files": [str(sc.file(f)) for f in c.data], "expected": str(sc.file(c.expected)), "period": c.period}
             for c in sc.acceptance]
    brief = (f'【场景】{sc.name}；按当前实际规则、材料及本批答复核算。' if native_preparation and is_adaptive_execution(execution)
             else agent_brief(reg, sc, expand(materials), use_memory=use_memory,confirmations=confirmations, output_source=output,memory_root=state_root))
    if scope:brief+='\n'+scope_note(scope)
    return AgentScenario(sc.id, brief, ([guide] if guide else []) + supplements,
                         sc.outputs.strip(), cases, sc.inputs, supplements, execution,
                         state_root / 'commission_rules' / 'versions.json' if is_adaptive_execution(execution) else None,
                         bool(use_memory and sc.memory),state_root/'adaptive_memory.json',bool(use_memory),
                         award_scheme=LEGACY_SCHEME if sc.id=='sales_commission' else sc.name,business_scope=scope,registered_confirmations=registered)


def prepare_author_case(reg: Registry, scenario_id, materials, out, *,use_memory=True,period=None,resume=True,award_target=None,require_award=False,organization_scope=None):
    """One formal new-author route for Web/CLI, retain actual old contracts."""
    from bonus_agent import case as cs
    old=cs.load_case(Path(out),lightweight=True) if out and resume else None
    workspace=(old or {}).get('workspace') or {}
    legacy=bool(workspace and not workspace.get('workflow',{}).get('fixed_commission'))
    from bonus_agent.award_scope import normalize_target
    prior=workspace.get('workflow',{}).get('fixed_commission') or {}
    from bonus_agent.scenarios.scope import normalize_organization,actual_organization_claims,validate_organization_materials,scope_record,scope_note
    try:organization=normalize_organization(organization_scope)
    except ValueError as exc:raise ScenarioError(str(exc)) from None
    previous_scope=prior.get('business_scope') or {}
    if previous_scope and organization and organization!=previous_scope['organization']:
        raise ScenarioError('本案卷原有所属事业群/部门不同。请新建案卷，不能覆盖原有规则、金额和审批。')
    organization=organization or previous_scope.get('organization','')
    try:target=normalize_target(award_target)
    except ValueError as exc:raise ScenarioError(str(exc)) from None
    previous_target=prior.get('award_target','')
    if target and workspace and target!=previous_target:
        raise ScenarioError('本案卷原有核算奖项不同。请为新奖项新建案卷，保留原合同及审批。')
    target=target or previous_target
    if target:
        if scenario_id not in (None,'other_bonus') or legacy:
            raise ScenarioError('指定独立其他奖项时，请使用其他奖金的编制案卷；不能覆盖原有提成奖或旧规则。')
        scenario_id='other_bonus'
    if require_award and scenario_id=='other_bonus' and not workspace and not target:
        raise ScenarioError('其他奖请先明确本次要核算的一个奖项名称，例如“首单突破奖”或“专项改善奖”；完整制度可包含其他奖项，系统会独立审核适用范围。')
    if target:
        reg.get('other_bonus')
        # This generic scene can be used for wholly different departments and
        # awards. Only the actual materials uploaded for this case apply;
        # do not inject a previous scene guide, confirmations or input schema.
        if organization:
            try:validate_organization_materials(organization,materials)
            except ValueError as exc:raise ScenarioError(str(exc)) from None
        scope=scope_record(organization,target,'independent') if organization else {}
        return AgentScenario('other_bonus','只核算本案已选奖项，按实际材料审核范围。'+scope_note(scope),execution='adaptive',
            award_scheme='其他奖·'+target,award_target=target,planning='goal',use_memory=False,memory_requested=False,business_scope=scope)
    if not scenario_id:
        if legacy:return None
        scope=scope_record(organization,'奖金','independent') if organization else {}
        if organization:
            try:validate_organization_materials(organization,materials)
            except ValueError as exc:raise ScenarioError(str(exc)) from None
        return AgentScenario('','按本批真实奖金制度和材料核算；不开启跨案场景记忆。'+scope_note(scope),execution='adaptive',award_scheme='奖金核算',business_scope=scope)
    sc=reg.get(scenario_id)
    if sc.independent_scope:
        if not organization:
            observed={c['organization'] for c in actual_organization_claims(materials)}
            if len(observed)==1:organization=next(iter(observed))
        if not organization:raise ScenarioError('请填写本案实际所属事业群或部门，例如“第二事业群/工程部”；如果材料的制度标题已明确唯一事业群，也可直接上传。独立核算不会沿用第三事业群口径。')
        try:validate_organization_materials(organization,materials)
        except ValueError as exc:raise ScenarioError(str(exc)) from None
        scope=scope_record(organization,sc.award_name or sc.name,'independent')
        if previous_scope and scope!=previous_scope:raise ScenarioError('所属组织或奖项已经变化，请为新部门新建案卷。')
        return AgentScenario(sc.id,scope_note(scope),execution='adaptive',award_scheme=LEGACY_SCHEME,
                             use_memory=False,memory_requested=False,business_scope=scope)
    if sc.business_scope:
        if organization and organization!=sc.organization_scope:
            raise ScenarioError(f'所选场景仅适用「{sc.organization_scope}」，你填写的是「{organization}」。请选择其他事业群/部门独立核算或更正组织，不共享本场景规则。')
        if previous_scope and previous_scope!=sc.business_scope:raise ScenarioError('所选场景的组织/奖项范围与原案卷不同，请新建案卷。')
    elif organization:
        raise ScenarioError('这个共享场景未配置所属组织；请使用独立部门核算场景，或先明确场景的实际组织范围。')
    last=((old or {}).get('rounds') or [{}])[-1]
    include_template=not workspace or any(str(name).startswith('场景输入要求（') for name in last.get('files',{}))
    return prepare(reg,scenario_id,materials,use_memory=use_memory,period=period,
        execution_override='generic' if legacy else 'adaptive',native_preparation=not legacy,
        include_input_contract=include_template,legacy_namespace=bool(workspace and not previous_scope))
