"""Material-only compilation and verified, checkpointed local repair for the monthly grid."""
from __future__ import annotations

from copy import deepcopy
import re
from openpyxl.utils import column_index_from_string

from bonus_agent import commission_grid as grid
from bonus_agent.adaptive_audit import review_evidence, deep_receipt
from bonus_agent.commission_sources import ChainError
from bonus_agent.recovery import fingerprint


SOURCE_TOPICS={
    'project_policy':'销售金额为|剔除|汇率|结算币|新老项目|首发|负数|负提成|区域指定|区域按|BIU|超额累进|阶梯提成|美洲|欧洲|南方区域|奖励点数|首次发货|等于上界|等于下界|项目编号|每个项目一行',
    'coefficient_policy':'库存|逾期|区域达成|客户达成|预算|达成率|毛利|BIU|月平均|年初',
    'hold_policy':'提成总金额|冻结|欠款|暂扣|应发提成|提成总额|舍入|取整|四舍五入|保留到分|负值|可分配提成|回款状态',
    'roster':'名单|分配比例|人员|分成比例|角色|经理|NPD|份额|舍入|四舍五入|奖金包|每个人',
}
SCOPE_NOTES='归类项目|考核系数都|销售明细文件|同名|参考数据里|项目粒度|汇总口径|新增|封顶|保底|额外|不适用|按季度|跨年|另行|单独计奖'
# These operations do not exist in the monthly calculator. A matching
# coefficient or roster keyword elsewhere in the block cannot hide them.
LIMIT=re.compile(r'封顶|保底|上限|限额|最高(?:可)?(?:发放|计提|支付|不超)|'
                 r'(?:不得|不能|不可|至多|最多|不)超(?:过|出)|不高于|不多于|'
                 r'(?:奖金|提成|分配金额|实发).{0,15}(?:至多|最多|最高|最低|≤|>=|<=|≥)')


def source_coverage(catalog):
    """Account for all parsed text, including blocks outside keyword filters."""
    routed,remaining={},{}
    for uid,b in catalog.blocks.items():
        text=b['text']
        compact=re.sub(r'\s+','',text)
        if hit:=LIMIT.search(compact):
            excerpt=compact[max(0,hit.start()-60):hit.end()+100]
            raise grid.Unsupported(f"{b['file']} {b['where']} 存在可能改变金额的限额条件，按月流程不能直接套用：{excerpt}")
        owners=[owner for owner,pattern in SOURCE_TOPICS.items() if re.search(pattern,text)]
        if re.search(SCOPE_NOTES,text) and 'project_policy' not in owners:
            owners.append('project_policy')
        if owners:
            routed[uid]=owners
        else:
            remaining[uid]={k:b[k] for k in ('file','where','text')}
    return routed,remaining


def coverage_batches(remaining):
    packet={}
    size=0
    for uid,item in remaining.items():
        cost=sum(len(v) for v in item.values())
        if cost>4800:
            raise grid.Unsupported(f"{item['file']} {item['where']} 需要分段核对完整原文")
        if packet and (len(packet)>=24 or size+cost>4800):
            yield packet
            packet={};size=0
        packet[uid]=item;size+=cost
    if packet:yield packet


def comment_context(catalog, index, packet):
    """Resolve only the cited, bound project data cell. Never infer policy from a number."""
    result = {}
    for uid,item in packet.items():
        match = re.fullmatch(r'(.+)!([A-Z]{1,3})([1-9][0-9]*)（批注）',item['where'])
        if not match:
            continue
        tab,col,row = match[1],match[2],int(match[3])
        for role in ('launch','gross','unpaid'):
            binding = index.get('source',{}).get(role)
            if not binding:
                continue
            sheet = catalog.sheet(binding)
            if (sheet.file,sheet.name)!=(item['file'],tab) or not binding['header_row']<row<=len(sheet.rows):
                continue
            by_col = {v:k for k,v in binding['columns'].items()}
            if col not in by_col or 'month' not in binding['columns']:
                continue
            mcol = binding['columns']['month']
            try:
                value = sheet.literal(row,column_index_from_string(mcol))
                period = grid.month(value,item['where'])
            except (IndexError,ValueError,TypeError):
                continue
            result[uid] = dict(ledger=role,field=by_col[col],month_cell=mcol+str(row),
                               month=period,scope_months=index['periods'],row_in_period=period in index['periods'])
    return result


def validate_coverage_response(packet,reply):
    decisions=reply.get('decisions')
    if not isinstance(decisions,dict):decisions={}
    missing=sorted(set(packet)-set(decisions))
    grid.require(not missing and not set(decisions)-set(packet),
                 f'补充审核必须逐条覆盖本片原文，缺少 {missing}，多出 {sorted(set(decisions)-set(packet))}')
    for uid,d in decisions.items():
        item=packet[uid]
        grid.require(isinstance(d,str) and d in (*SOURCE_TOPICS,'context'),
                     f"{uid} {item['file']} {item['where']} 存在按月流程无法落实的内容：{item['text'][:150]}")
    grid.require(reply.get('status')=='PASS' and isinstance(reply.get('reason'),str) and reply['reason'].strip(),
                 '补充原文需要重新核验，未取得明确审核依据')
    return decisions


SCOPE_PROMPT=(
    '只审查未被常规节点直接选中的原文，逐个编号决定去向。标题、文档说明、无新计算义务的展示要求用 context。'
    '已有报表提供逐项目公式底稿、未回款标记、分月及全期资金与人员汇总。只评估所给原文本身，不因未提供其他节点的原件而推测缺项。'
    '项目范围、汇率、新老、超额累进阶梯用 project_policy，预算、历史出货和毛利等系数用 coefficient_policy，'
    '清单冻结、分别暂扣和逐项目到分用 hold_policy，按制度和名单分配、人员累计到分用 roster。'
    '任何不能完整表达的计算、排除、例外、新输出要求或不确定条件用 unsupported，不能归为背景。'
    '只输出 {"status":"PASS","decisions":{"原文编号":"去向"},"reason":"实际判断依据"}。每个编号必须恰好出现一次。')


def texts(catalog, words):
    return {k:{'file':v['file'],'where':v['where'],'text':v['text']} for k,v in catalog.blocks.items()
            if re.search(words,v['text'])}


def tables(catalog, kind):
    return {k:{'page':catalog.table(k).page, 'title':catalog.table(k).title, 'rows':catalog.table(k).rows}
            for k in grid.grid_tables(catalog,kind)}


def select_program(catalog, period, state):
    if state.get('monthly_grid_disabled'):
        return None
    index=grid.discover(catalog,period,state)
    if not index:
        return None
    try:
        catalog,_=grid.split_roster_answers(catalog,state)
        scopes,regions,filters,evidence=grid.signals(catalog,index)
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        state['monthly_grid_disabled']=str(exc)
        return None
    return index,scopes,regions,filters,evidence


def project_packet(catalog, regions, filters):
    available=tables(catalog,'project')
    capabilities={
        'routes':'销售单原始区域对应的常规阶梯。保持原始销售区域用于预算分组。',
        'overrides':'能逐项目判断原区域和客户简称。in 表示属于，not_in 表示不属于。命中时只切换阶梯与对应毛利表，其他指标仍用原区域。',
        'route_ids':{tid:t['title'].split(' | ')[0:3] for tid,t in available.items()},
    }
    return {'regions':regions,'written_filters':filters,'tables':available,'capabilities':capabilities,
            'sources':texts(catalog,SOURCE_TOPICS['project_policy'])}, (
        '只编制项目计算基数、新老判断和阶梯选择，参数取原始制度，不抄写费率。currency.code 是适用汇率扣减的交易币种，按计算基数原文取值。按本期场景与已明确答复区分原始区域和例外后阶梯。'
        'routes 每个原始区域对应一个阶梯表 ID，按区域原名完整输出。overrides 按区域和客户条件逐个项目覆盖路线，按标题选表号，即使例外名称没有出现在原始区域里。客户简称保留全角半角。'
        '只输出 {"currency":{"code":"币种","offset":"正的汇率扣减额"},"age":{"months":整数,"old_if":"gt或ge"},'
        '"method":"progressive或whole","negative":"signed或zero","routes":{"实际区域":"T编号"},'
        '"overrides":[{"region":"原区域","customer_condition":"in或not_in","customers":["准确原文"],"route":"T编号"}]}。')


def factor_packet(catalog, project):
    routes={k:catalog.table(k).title for k in project['tier_tables']}
    return {'routes':routes,'tables':tables(catalog,'factor'),
            'gross_template':{k:['选择毛利表号','选择对应系数列号'] for k in routes},
            'sources':texts(catalog,SOURCE_TOPICS['coefficient_policy'])}, (
        '只处理预算达成、历史平均和风险或毛利系数。表号来自tables，行号和列号从1计，包含表头。factors选择水平表数值行，gross按每个阶梯表号选择毛利表与系数列。'
        '端点由原件中的含或不含标记独立解析，不改原文。只输出 {"achievement_amount":"actual或base","history_months":"nonzero或elapsed",'
        '"factors":{"region":["表号",行号],"customer":["表号",行号],"stock":["表号",行号],"overdue":["表号",行号]},'
        '"gross":按gross_template填完整,"defaults":{"region":数值,"customer":数值,"stock":数值,"overdue":数值,"gross":数值}}。'
        f'gross逐一填写以下所有阶梯表号作为键 {list(routes)}，每个值是[毛利表号,整型列号]，允许多个键使用相同的值。')


def hold_packet(catalog):
    return {'sources':texts(catalog,SOURCE_TOPICS['hold_policy'])},(
        '只编制扣减、清单冻结和正常可分配项目的舍入。先核对场景和财务口径，区分从原提成分别扣减相加(additive)或依次乘剩余系数(multiplicative)。'
        'freeze_source 为 list 表示按清单成员身份冻结，status 表示看状态子集。只输出 {"hold_method":"additive或multiplicative","freeze_source":"list或status","project_round_digits":整数}。')


def people_packet(catalog, routes, index):
    s=catalog.sheet(index['roster'])
    examples=[]
    heading=index['roster']['header_row']
    for i,row in enumerate(s.rows[heading:],heading+1):
        if any(isinstance(v,str) and '%' in v for v in row):
            examples.append({'row':i,'values':[str(v or '')[:80] for v in row]})
            if len(examples)==2:break
    return {'routes':{k:catalog.table(k).title for k in sorted(routes)},'tables':tables(catalog,'roster'),
            'allowed_variants':{tid:grid.role_variants(catalog.table(tid)) for tid in grid.grid_tables(catalog,'roster')},
            'roster':{'sheet':s.file,'columns':s.rows[heading-1],'text_examples_for_format_only':examples},
            'sources':texts(catalog,SOURCE_TOPICS['roster'])}, (
        '只编制人员归属。按本期名单及规则选择销售阶梯所属的制度角色表和分区。routes要且只要输入routes列出的表号。'
        'variant只从所选表号的allowed_variants中逐字选取。单值表只允许空字符串。新老项目是程序按月龄选择的列，不是分区。'
        '角色比例单位和名单比例分开。同名人员以材料中的完整姓名区分，英文部分不能省略。'
        'manager_text_first表示经理比例格已经列明人名和百分数就按该格分配，空时回到现有姓名和书面默认份额。default_share使用0到1的比值。'
        '只输出 {"routes":{"阶梯表号":{"table":"角色表号","variant":"标签"}}, "role_unit":"percent或ratio","manager_text_first":布尔,'
        '"person_rounding":"after_sum或per_record","person_round_digits":整数,"empty_role":"pending或transfer","default_share":数值}。')


def reason(exc):
    if isinstance(exc,KeyError):
        return '返回内容缺少必需字段 '+str(exc)
    return str(exc)[:600]


def approved_source_candidates(stored):
    """Extract candidates from a previously verified approval, never from a draft."""
    saved=stored.get('adaptive_basis_contract') or {}
    routes=saved.get('parts',{}).get('source_routes') or {}
    cache=stored.get('grid_scope_reviews') or {}
    candidates={}
    reviews=saved.get('source_reviews')
    if not (isinstance(cache,dict) and isinstance(routes,dict) and isinstance(reviews,list)):return {}
    for receipt in reviews:
        if not isinstance(receipt,dict):continue
        digest=receipt.get('inputs')
        if not isinstance(digest,str) or cache.get(digest)!=receipt:continue
        reply=receipt.get('response')
        decisions=reply.get('decisions') if isinstance(reply,dict) else None
        if (isinstance(decisions,dict) and decisions and
                all(routes.get(uid)==[owner] for uid,owner in decisions.items())):
            candidates[digest]=deepcopy(receipt)
    return candidates


def _scope_prefix(state,identity):
    return fingerprint([identity,state.get('revision_id'),state.get('question_scope'),
                        state.get('material_source_proof'),state.get('active_rules',[])])


class GridCompiler:
    def __init__(self,catalog,period,state,components,ask,flash,checker,event,question,*,agent_led=False):
        self.catalog,self.roster_answers=grid.split_roster_answers(catalog,state)
        self.period=period
        self.state=state
        self.index,self.scopes,self.regions,self.filters,self.evidence=components
        self.ask,self.flash,self.checker=ask,flash,checker
        self.event,self.question=event,question
        self.agent_led=agent_led
        self.packets={}
        self.supplemental={}
        self.prior_drafts=state.pop('prior_grid_drafts',{}) if agent_led else {}
        self.prefix=_scope_prefix(state,state['identity'])

    def _questions(self, raw, owner):
        from bonus_agent.commission_chain import unresolved_questions
        for q in unresolved_questions(raw):
            self.question(owner, q, observed_sources=list(self.catalog.blocks))

    def _revalidate_source(self, data, digest):
        # Match the COMPLETE current input under the old program identity.
        # Different instructions, answers, cell context or reviewer miss.
        prior=self.state.get('prior_approved_basis') or {}
        identity=prior.get('identity')
        approval=prior.get('approval') or {}
        if (not self.agent_led or not identity or self.state.get('grid_feedback')
                or approval.get('status')!='PASS'
                or any(not prior.get(k) or prior[k]!=approval.get(k) for k in ('identity','contract','digest'))
                or prior.get('basis_revision','')!=self.state.get('basis_revision','')):
            return None
        old=fingerprint([_scope_prefix(self.state,identity),data,SCOPE_PROMPT,self.checker.name])
        item=(self.state.get('prior_grid_sources') or {}).get(old)
        if not deep_receipt(item):return None
        proof=item['semantic_review']
        reply=item.get('response')
        if (item.get('inputs')!=old or item.get('source_digest')!=fingerprint(data['sources'])
                or item.get('cell_context',{})!=data.get('cell_context',{})
                or not isinstance(reply,dict) or reply.get('questions')
                or proof.get('model')!=self.checker.name or proof.get('simulated')
                or not proof.get('response_id') or proof.get('response_digest')!=fingerprint(reply)):
            return None
        try:validate_coverage_response(data['sources'],reply)
        except grid.Unsupported:return None
        return dict(deepcopy(item),inputs=digest,revalidated_from=old)

    def cover_sources(self):
        routed,remaining=source_coverage(self.catalog)
        self.supplemental={}
        cache=self.state.setdefault('grid_scope_reviews',{})
        proofs=[]
        for i,packet in enumerate(coverage_batches(remaining),1):
            task=f'monthly_grid/source_coverage/{i}'
            data={'period':self.period,'business_scope':self.state['business_scope'],'sources':packet}
            context=comment_context(self.catalog,self.index,packet)
            if context:
                data['cell_context']=context
                data['scope_note']=('按原件对应行的月份判断批注影响。只有局部数值、没有跨行规则，且该项目行不在本期，'
                                    '可归 context 并写出依据。包含跨期要求、通用规则或影响当期的含糊备注必须单独核实。')
            digest=fingerprint([self.prefix,data,SCOPE_PROMPT,self.checker.name])
            if digest not in cache and (checked:=self._revalidate_source(data,digest)):
                cache[digest]=checked
                self.event(task+'/复验原文分类',True,{'inputs':digest,'previous':checked['revalidated_from'],
                    'provider_calls':0,'reason':'原文、适用范围、审核要求和独立复核回执均已核对，按原分类继续。'})
            receipt=cache.get(digest,{})
            reply=receipt.get('response',{})
            if not (deep_receipt(receipt) and receipt.get('inputs')==digest and receipt.get('source_digest')==fingerprint(packet)
                    and receipt['semantic_review'].get('response_digest')==fingerprint(reply)):
                feedback=''
                for attempt in range(2):
                    reply=self.ask(self.checker,task,data,SCOPE_PROMPT,owner='scope_mapping',review=True,
                                   think=True,feedback=feedback)
                    self._questions(reply,'scope_mapping')
                    try:validate_coverage_response(packet,reply)
                    except grid.Unsupported as exc:
                        decisions=reply.get('decisions')
                        if (attempt or reply.get('status')!='PASS' or
                            isinstance(decisions,dict) and 'unsupported' in decisions.values()):
                            raise
                        feedback={'problem':str(exc),'required_source_ids':list(packet)}
                        self.event(task+'/核对缺项',False,feedback)
                        continue
                    break
                receipt=dict(inputs=digest,source_digest=fingerprint(packet),response=deepcopy(reply),status='PASS',
                             semantic_review=review_evidence(self.state['events'],task,reply))
                if context:
                    receipt['cell_context']=context
                if not deep_receipt(receipt):
                    raise ChainError('补充原文缺少独立审核回执',owner='scope_mapping')
                cache[digest]=receipt
            decisions=validate_coverage_response(packet,reply)
            for uid,owner in decisions.items():
                routed[uid]=[owner]
                if owner!='context':
                    self.supplemental.setdefault(owner,{})[uid]=packet[uid]
            proofs.append(deepcopy(receipt))
            self.event(task,True,{'inputs':digest,'decisions':decisions})
        grid.require(set(routed)==set(self.catalog.blocks),'尚有未核验原文，不能按现有规则计算')
        self.state.pop('prior_grid_sources',None)
        self.event('monthly_grid/原文覆盖',True,{'routes':routed,'reviewed_extra':len(remaining)})
        return {'routes':routed,'reviews':proofs}

    def build(self, owner, packet, validate):
        from bonus_agent.commission_chain import apply_review_patches
        data,prompt=packet
        data={**data,'period':self.period,'business_scope':self.state['business_scope']}
        if self.agent_led:
            from bonus_agent.ledger_author import author_packet
            data,prompt=author_packet(owner,data,prompt)
        if owner in self.supplemental:
            data['sources']={**data.get('sources',{}),**self.supplemental[owner]}
        self.packets[owner]=data
        prompt+=' 仅适用于当前原件。逐条检查本节点适用的原文，包括附带例外。发现现有字段不能表达的制度时，返回 {"status":"UNSUPPORTED","reason":"具体原文和冲突"}，不得强套。'
        task='monthly_grid/'+owner
        digest=fingerprint([self.prefix,data,prompt])
        cache=self.state.setdefault('grid_decisions',{})
        current=cache.get(owner,{})
        if (current.get('inputs')==digest and current.get('reviewer')==self.checker.name
                and current.get('output')==fingerprint(current.get('proposal'))
                and (not self.agent_led or owner not in ('hold_policy','roster')
                     or 'python' in (current.get('proposal') or {}))
                and (deep_receipt(current) or self.agent_led and current.get('status')=='VALIDATED')):
            result=validate(deepcopy(current['proposal']))
            if fingerprint(result)==current['compiled']:
                if deep_receipt(current):
                    self.state['receipts'][owner]={k:v for k,v in current.items() if k!='proposal'}
                self.event(owner,True,{'reason':'同一版本本案重新验证参数绑定，实际数据重新计算','input':digest,'status':current['status']})
                return result
        feedback=self.state.get('grid_feedback',{}).get(owner,'')
        rejected=feedback.get('previous') if isinstance(feedback,dict) else None
        pending=self.state.setdefault('grid_pending',{})
        prior=pending.pop(owner,{})
        draft=None
        if (prior.get('inputs')==digest and isinstance(prior.get('proposal'),dict)
                and prior.get('output')==fingerprint(prior['proposal'])):
            # Never restore a PASS based on a submitted draft. Recompile against
            # current evidence, then obtain the actual independent response.
            draft=deepcopy(prior['proposal'])
            self.event(task+'/恢复待审方案',True,{'input':digest,'proposal':prior['output']})
        elif (owner in ('project_policy','coefficient_policy','hold_policy') and not feedback
              and isinstance(self.prior_drafts.get(owner),dict)):
            # One fresh validation attempt. A failing proposal follows exactly
            # the same repair loop and independent review as a new candidate.
            draft=self.prior_drafts.pop(owner)
            self.event(task+'/复验原方案',True,{'input':digest,'proposal':fingerprint(draft)})
        repair_with_checker=False
        tried=set()
        for attempt in range(4):
            if draft is None:
                draft=self.ask(self.checker if repair_with_checker else self.flash,task,data,prompt,
                               owner=owner,feedback=feedback,think=repair_with_checker or self.agent_led)
                if draft.get('status')=='UNSUPPORTED':
                    why=str(draft.get('reason') or '存在额外计奖条件')[:600]
                    if repair_with_checker:raise grid.Unsupported(why)
                    feedback={'problem':why,'declared_capabilities':data.get('capabilities',{}),
                              'requirement':'独立核对原文和可用字段。如果算子确实能完整表达，重编当前节点。若缺少必要能力，明确指出未支持的原文并返回 UNSUPPORTED。'}
                    self.event(task+'/复查适用范围',False,feedback)
                    repair_with_checker=True
                    draft=None
                    continue
                self._questions(draft,owner)
            try:
                if self.agent_led and rejected is not None and draft==rejected:
                    raise ValueError('原样返回了独立复核已指出问题的方案。请核对反例并修改相关字段，'
                                     '或指出不能表达的原文。复核意见 '+str(self.state['grid_feedback'][owner]['review'])[:640])
                if self.agent_led and owner in ('hold_policy','roster') and 'python' not in draft:
                    raise ValueError('缺少 python 算式。必须与本节点的其他字段一并提交。')
                compiled=validate(deepcopy(draft))
            except grid.SourceOutsideGrid:
                # Repeating a monthly prompt cannot change a source. Let the
                # general compiler inspect the full material, including additions.
                raise
            except (ValueError, ArithmeticError, KeyError, TypeError, IndexError, AttributeError) as exc:
                error=reason(exc)
                token=fingerprint([error,draft])
                if token in tried and repair_with_checker:
                    raise grid.Unsupported(error) from exc
                repair_with_checker=token in tried or attempt>=1
                tried.add(token)
                feedback={'invalid':draft,'problem':error,'requirement':'按原件重建本节点，必须修正具体字段。'}
                if 'allowed_variants' in data:
                    feedback.update(allowed_variants=data['allowed_variants'],
                                    requirement='逐条按选定的角色表号核对 variant，只能原样选用对应列表中的一项。项目年龄已由程序确定。')
                if 'gross_template' in data:
                    feedback.update(required_gross_keys=list(data['gross_template']),
                                    allowed_margin_headers={k:v['rows'][0] for k,v in data['tables'].items()
                                                           if '毛利率' in v['rows'][0][0]})
                self.event(task+'/校验反例',False,feedback)
                draft=None
                continue
            if self.agent_led:
                cache[owner]=dict(inputs=digest,output=fingerprint(draft),compiled=fingerprint(compiled),
                                  reviewer=self.checker.name,status='VALIDATED',proposal=deepcopy(draft))
                self.state['receipts'].pop(owner,None)
                self.state.get('grid_feedback',{}).pop(owner,None)
                # The dependency graph records completion of *compilation* on
                # the owner node. Independent approval is a separate event
                # and must never be inferred from this draft checkpoint.
                self.event(owner,True,{'status':'VALIDATED','compiled':fingerprint(compiled),
                        'message':'已通过结构与公式校验，完成逐笔试算后交独立模型复核。'})
                return compiled
            pending[owner]=dict(inputs=digest,proposal=deepcopy(draft),output=fingerprint(draft))
            self.event(task+'/提交复核',True,{'draft_digest':pending[owner]['output'],'status':'待独立复核'})
            review=self.ask(self.checker,task,data,prompt,owner=owner,candidate=draft,review=True,think=True,
                            candidate_validation={'status':'PASS','compiled_digest':fingerprint(compiled)})
            pending.pop(owner,None)
            self._questions(review,owner)
            if review.get('status')=='PASS':
                proof=review_evidence(self.state['events'],task,review,candidate=draft)
                receipt=dict(inputs=digest,output=fingerprint(draft),compiled=fingerprint(compiled),status='PASS',
                             semantic_review=proof,reviewer=self.checker.name,reason=review['reason'])
                if not deep_receipt(receipt):
                    raise ChainError('没有取得独立深度复核的有效回执',owner=owner)
                cache[owner]={**receipt,'proposal':deepcopy(draft)}
                self.state['receipts'][owner]=receipt
                self.event(owner,True,{'receipt':receipt,'rules':compiled.get('evidence',{})})
                return compiled
            patches=review.get('patches')
            if not patches:
                raise grid.Unsupported(review.get('reason','审核没有提供可应用修改'))
            new=apply_review_patches(draft,patches,owner=owner)
            if new==draft or fingerprint(new) in tried:
                raise grid.Unsupported('重复修改没有新的证据 '+str(review.get('reason','')))
            tried.add(fingerprint(draft))
            self.event(task+'/修正后重新核验',True,{'reason':review['reason'],'before':fingerprint(draft),'after':fingerprint(new)})
            draft=new
        raise grid.Unsupported('多次修订未能同时通过来源和独立审核 '+str(feedback)[:240])

    def build_basis(self):
        catalog=self.catalog
        coverage=self.cover_sources()
        for name,columns in [('scope_mapping',self.scopes),('reference_mapping',self.index['references'])]:
            self.event(name,True,{'verified_months':list(self.scopes),'columns':columns})
        data,prompt=project_packet(catalog,self.regions,self.filters)
        data['sales_scope']={m:v['sales'] for m,v in self.scopes.items()}
        data['source_headers']={sid:{'file':s.file,'sheet':s.name,'labels':[str(v or '')[:80] for v in s.rows[grid.header_row(s)-1]],
                                           **({'header_row':grid.header_row(s)} if grid.header_row(s)!=1 else {})}
                                for sid,s in catalog.sheets.items() if s.rows}
        data['scope_notes']=texts(catalog,SCOPE_NOTES)
        prompt+=' 核对项目范围和销售字段。若存在未纳入本次计算的额外计奖条件，回复 {"status":"UNSUPPORTED","reason":"具体材料原文"}。'
        project=self.build('project_policy', (data,prompt),
            lambda d:grid.project_policy(catalog,self.regions,self.filters,self.evidence,d))
        factor=self.build('coefficient_policy',factor_packet(catalog,project),
            lambda d:grid.coefficient_policy(catalog,project,d))
        hold=self.build('hold_policy',hold_packet(catalog),lambda d:grid.hold_policy(catalog,d))
        policies=dict(project_policy=project,coefficient_policy=factor,hold_policy=hold)
        monthly=grid.bind_months(catalog,self.index,self.scopes,policies)
        choices={k:self.state['grid_decisions'][k]['proposal'] for k in policies}
        self.state['adaptive_basis_contract']={
            # Only the decisions define the financial version. Request IDs
            # and review prose are evidence, not changes to the approved rule.
            'native':grid.VERSION,'parts':{'monthly':monthly,'choices':choices,'operator':grid.VERSION,'source_routes':coverage['routes']},
            'source_reviews':coverage['reviews'],
            'source_reader_version':catalog.reader_version,'material_source_proof':self.state['material_source_proof'],
            'registered_confirmation_proofs':getattr(catalog,'registered_confirmation_proofs',{})}
        self.state['specs']={**next(iter(monthly.values())),'monthly':monthly}
        if self.agent_led:
            self.state['adaptive_basis_contract']['parts']['authoring']='agent-expressions-v1'
        rule_sources={}
        for policy in policies.values():
            for evidence in policy['evidence'].values():
                sid=evidence['id']
                rule_sources[sid]=deepcopy(catalog.blocks[sid])
        self.state['adaptive_rule_sources']=rule_sources
        from bonus_agent.source_quality import grid_quality
        basis,proof=grid_quality(catalog,monthly,grid.compute_grid(catalog,monthly),state=self.state)
        if proof:self.state['adaptive_basis_contract']['parts']['source_quality']=proof
        return None,basis,{},{},{}

    def build_roster(self,basis,overrides):
        routes={p['route'] for p in basis['projects'].values()}
        data,prompt=people_packet(self.catalog,routes,self.index)
        if self.roster_answers:
            data['confirmed_roster_answers']=self.roster_answers
            prompt+=(' 对照 confirmed_roster_answers 的实际答复和本期原文。仅当所有答复均明确沿用原名单逐角色计算、'
                     '同人汇总、不跨人转移时，追加 answer_effects 对象，键为每个问题ID，值为 as_listed。'
                     '若要求跨人转移、合并角色行、变更分配公式或影响项目核算，必须返回 UNSUPPORTED 和原文。')
        def validate(d):
            grid.require_roster_effects(d,self.roster_answers)
            return grid.roster_policy(self.catalog,self.index,routes,d)
        spec=self.build('roster',(data,prompt),validate)
        self.state['specs']['roster']=spec
        for evidence in spec['evidence'].values():
            sid=evidence['id']
            self.state.setdefault('adaptive_rule_sources',{})[sid]=deepcopy(self.catalog.blocks[sid])
        self.state['adaptive_roster_contract']={'native':grid.VERSION,'spec':spec,
            'choices':self.state['grid_decisions']['roster']['proposal'],
            'roles':{k:dict(label=k,**v) for k,v in spec['roles'].items()}}
        if self.roster_answers:
            self.state['adaptive_roster_contract']['confirmed_roster_answers']=deepcopy(self.roster_answers)
        return None,basis,grid.compute_people(self.catalog,spec,basis,self.period,overrides)

    def review(self,name,data,prompt,basis,settlement=None):
        state=self.state
        owner='roster' if settlement is not None else 'hold_policy'
        data=dict(data,period=self.period,business_scope=state['business_scope'])
        if settlement is None:
            data.update(monthly_totals=basis['monthly_totals'],totals=basis['totals'],
                        selections=state['adaptive_basis_contract']['parts']['choices'],
                        physical_bindings=self.index,
                        source_notes=texts(self.catalog,'快照|标记.*剔除|销售单月份|首发日期|销售单.*客户简称|本位币|欠款清单'))
        else:
            data.update(selections=state['adaptive_roster_contract']['choices'],pool=basis['pool'])
            if self.roster_answers:
                data['confirmed_roster_answers']=self.roster_answers
        if proof:=state['adaptive_basis_contract']['parts'].get('source_quality'):
            from bonus_agent.source_quality import decision_summary
            data['confirmed_source_choices']=decision_summary(proof)
        from bonus_agent.ledger_author import audit_sections, verify_ledger
        from bonus_agent.adaptive_final_review_packets import review_sections
        # This gate covers every row, including rows outside the semantic examples.
        verified = verify_ledger(basis, settlement)
        sections = audit_sections(data,self.packets,verified,people=settlement is not None)
        digest=fingerprint([self.prefix,sections,basis,settlement,self.checker.name,
                            state.get('model_route_fingerprint')])
        receipt=state['receipts'].get(name,{})
        if receipt.get('inputs')==digest and deep_receipt(receipt) and receipt.get('reviewer')==self.checker.name:
            self.event(name,True,{'reason':'按本版原件重新计算，结果和已复核版本一致','inputs':digest})
            return None
        self.event(name+'/逐笔核验',True,dict(verified,sections=list(sections)))
        def send(task,packet,criteria,responsible):
            nonlocal owner
            owner=responsible
            return self.ask(self.checker,task,packet,criteria,owner=responsible,review=True,think=True)
        review,proof=review_sections(state,name,sections,send,self.event,self.checker.name)
        self._questions(review,owner)
        if review.get('status')=='PASS' and review.get('reason'):
            receipt=dict(status='PASS',inputs=digest,reviewer=self.checker.name,review=review['reason'],
                         semantic_review=proof,verified=verified)
            if not deep_receipt(receipt):
                raise ChainError('没有取得独立深度复核的有效回执',owner=owner)
            state['receipts'][name]=receipt
            self.event(name,True,receipt)
            return None
        target=review.get('owner') or owner
        if self.agent_led and target in ('scope_mapping','reference_mapping') and settlement is None:
            # These bindings are derived from the source, never editable by a
            # draft for another node. Route true binding failures to the DSL.
            raise grid.Unsupported(str(review.get('reason') or '独立复核要求重建取数绑定'))
        rejected=state.setdefault('grid_rejections',{})
        if target not in state.get('grid_decisions',{}) or digest in rejected or len(rejected)>=4:
            raise grid.Unsupported(str(review.get('reason','无法按本次审核意见修订')))
        rejected[digest]=review
        state.setdefault('grid_feedback',{})[target]={'review':review,'previous':state['grid_decisions'].pop(target)['proposal']}
        state['receipts'].pop(target,None)
        self.event(name+'/退回重建',False,review)
        return target


def replay_basis(catalog,saved,period):
    from bonus_agent.source_integrity import material_source_proof
    catalog,_=grid.split_roster_answers(catalog)
    grid.require(saved.get('native')==grid.VERSION and saved['parts'].get('operator')==grid.VERSION,
                 '按月计算规则版本已变更')
    grid.require(saved['source_reader_version']==catalog.reader_version and
                 fingerprint(saved['material_source_proof'])==fingerprint(material_source_proof(catalog)),
                 '原件解析结果已经改变，请重新编制')
    # Previously published versions retain their original contract shape.
    # Enforce today's operator boundaries even for a legacy replay.
    routed,remaining=source_coverage(catalog)
    if 'source_routes' in saved['parts'] or 'source_reviews' in saved:
        reviews=saved.get('source_reviews',[])
        packets=list(coverage_batches(remaining))
        grid.require(len(packets)==len(reviews),'补充原文复核批次数量与原件不符')
        for packet,receipt in zip(packets,reviews):
            reply=receipt['response']
            grid.require(deep_receipt(receipt) and receipt.get('source_digest')==fingerprint(packet)
                         and receipt['semantic_review'].get('response_digest')==fingerprint(reply),
                         '补充原文审核意见或回执已变更')
            for uid,owner in validate_coverage_response(packet,reply).items():
                routed[uid]=[owner]
        grid.require(routed==saved['parts'].get('source_routes'),'原文与责任节点覆盖清单不一致，请重新绑定')
    index=grid.source_index(catalog,period)
    for receipt,packet in zip(saved.get('source_reviews',[]),coverage_batches(remaining)):
        if 'cell_context' in receipt or saved['parts'].get('authoring'):
            grid.require(comment_context(catalog,index,packet)==receipt.get('cell_context',{}),
                         '批注与原件所在行、适用月份的证据已变化')
    grid.ensure_supported_sources(catalog,index)
    scopes,regions,filters,proof=grid.signals(catalog,index)
    answers=deepcopy(saved['parts']['choices'])
    if saved['parts'].get('authoring'):
        grid.require('python' in answers['hold_policy'],'缺少已审项目算式')
    p=grid.project_policy(catalog,regions,filters,proof,answers['project_policy'])
    c=grid.coefficient_policy(catalog,p,answers['coefficient_policy'])
    h=grid.hold_policy(catalog,answers['hold_policy'])
    compiled=grid.bind_months(catalog,index,scopes,dict(project_policy=p,coefficient_policy=c,hold_policy=h))
    grid.require(fingerprint(compiled)==fingerprint(saved['parts']['monthly']),'本次原件与已审参数无法对应')
    basis=grid.compute_grid(catalog,compiled)
    if 'source_quality' in saved['parts']:
        from bonus_agent.source_quality import grid_quality
        basis,_=grid_quality(catalog,compiled,basis,saved=saved['parts']['source_quality'])
    return None,basis,{},{},{}


def replay_settlement(catalog,saved,roster,period,*,basis=None,overrides=()):
    _,current,*_=replay_basis(catalog,saved,period)
    catalog,answers=grid.split_roster_answers(catalog)
    grid.require(answers==roster.get('confirmed_roster_answers',{}),'本期实际人员答复已变更，需要重新编制并复核人员')
    grid.require_roster_effects(roster['choices'],answers)
    grid.require(basis is None or fingerprint(basis)==fingerprint(current),'复算结果与已确认总额版本不符')
    grid.require(roster.get('native')==grid.VERSION,'人员计算规则版本已变更')
    routes={p['route'] for p in current['projects'].values()}
    if saved['parts'].get('authoring'):
        grid.require('python' in roster['choices'],'缺少已审人员算式')
    spec=grid.roster_policy(catalog,grid.source_index(catalog,period),routes,deepcopy(roster['choices']))
    grid.require(fingerprint(spec)==fingerprint(roster['spec']),'人员名单绑定与已审核版本不同')
    return None,current,grid.compute_people(catalog,spec,current,period,overrides),{}
