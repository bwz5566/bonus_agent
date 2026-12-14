"""Material-only compilation and verified, checkpointed local repair for the monthly grid."""
from __future__ import annotations

from copy import deepcopy
import re

from bonus_agent import commission_grid as grid
from bonus_agent.adaptive_audit import review_evidence, deep_receipt
from bonus_agent.commission_sources import ChainError
from bonus_agent.recovery import fingerprint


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
            'sources':texts(catalog,'销售金额为|剔除|汇率|结算币|新老项目|首发|负数|负提成|区域指定|区域按|BIU|超额累进|阶梯提成|美洲|欧洲|南方区域')}, (
        '只编制项目计算基数、新老判断和阶梯选择，参数取原始制度，不抄写费率。currency.code 是适用汇率扣减的交易币种，按计算基数原文取值。按本期场景与已明确答复区分原始区域和例外后阶梯。'
        'routes 每个原始区域对应一个阶梯表 ID，按区域原名完整输出。overrides 按区域和客户条件逐个项目覆盖路线，按标题选表号，即使例外名称没有出现在原始区域里。客户简称保留全角半角。'
        '只输出 {"currency":{"code":"币种","offset":"正的汇率扣减额"},"age":{"months":整数,"old_if":"gt或ge"},'
        '"method":"progressive或whole","negative":"signed或zero","routes":{"实际区域":"T编号"},'
        '"overrides":[{"region":"原区域","customer_condition":"in或not_in","customers":["准确原文"],"route":"T编号"}]}。')


def factor_packet(catalog, project):
    routes={k:catalog.table(k).title for k in project['tier_tables']}
    return {'routes':routes,'tables':tables(catalog,'factor'),
            'gross_template':{k:['选择毛利表号','选择对应系数列号'] for k in routes},
            'sources':texts(catalog,'库存|逾期|区域达成|客户达成|预算|达成率|毛利|BIU|月平均|年初')}, (
        '只处理预算达成、历史平均和风险或毛利系数。表号来自tables，行号和列号从1计，包含表头。factors选择水平表数值行，gross按每个阶梯表号选择毛利表与系数列。'
        '端点由原件中的含或不含标记独立解析，不改原文。只输出 {"achievement_amount":"actual或base","history_months":"nonzero或elapsed",'
        '"factors":{"region":["表号",行号],"customer":["表号",行号],"stock":["表号",行号],"overdue":["表号",行号]},'
        '"gross":按gross_template填完整,"defaults":{"region":数值,"customer":数值,"stock":数值,"overdue":数值,"gross":数值}}。'
        f'gross逐一填写以下所有阶梯表号作为键 {list(routes)}，每个值是[毛利表号,整型列号]，允许多个键使用相同的值。')


def hold_packet(catalog):
    return {'sources':texts(catalog,'提成总金额|冻结|欠款|暂扣|应发提成|提成总额|舍入|取整|四舍五入|保留到分|负值')},(
        '只编制扣减、清单冻结和正常可分配项目的舍入。先核对场景和财务口径，区分从原提成分别扣减相加(additive)或依次乘剩余系数(multiplicative)。'
        'freeze_source 为 list 表示按清单成员身份冻结，status 表示看状态子集。只输出 {"hold_method":"additive或multiplicative","freeze_source":"list或status","project_round_digits":整数}。')


def people_packet(catalog, routes, index):
    s=catalog.sheet(index['roster'])
    examples=[]
    for i,row in enumerate(s.rows[1:],2):
        if any(isinstance(v,str) and '%' in v for v in row):
            examples.append({'row':i,'values':[str(v or '')[:80] for v in row]})
            if len(examples)==2:break
    return {'routes':{k:catalog.table(k).title for k in sorted(routes)},'tables':tables(catalog,'roster'),
            'roster':{'sheet':s.file,'columns':s.rows[0],'text_examples_for_format_only':examples},
            'sources':texts(catalog,'名单|分配比例|人员|分成比例|角色|经理|NPD|份额|舍入|四舍五入|奖金包')}, (
        '只编制人员归属。按本期名单及规则选择销售阶梯所属的制度角色表和分区。routes要且只要输入routes列出的表号。'
        'variant使用表格多行数值右侧逐字标签，保留繁体区字，单一值时填空字符串。角色比例单位和名单比例分开。'
        'manager_text_first表示经理比例格已经列明人名和百分数就按该格分配，空时回到现有姓名和书面默认份额。default_share使用0到1的比值。'
        '只输出 {"routes":{"阶梯表号":{"table":"角色表号","variant":"标签"}}, "role_unit":"percent或ratio","manager_text_first":布尔,'
        '"person_rounding":"after_sum或per_record","person_round_digits":整数,"empty_role":"pending或transfer","default_share":数值}。')


def reason(exc):
    if isinstance(exc,KeyError):
        return '返回内容缺少必需字段 '+str(exc)
    return str(exc)[:600]


class GridCompiler:
    def __init__(self,catalog,period,state,components,ask,flash,checker,event,question):
        self.catalog=catalog
        self.period=period
        self.state=state
        self.index,self.scopes,self.regions,self.filters,self.evidence=components
        self.ask,self.flash,self.checker=ask,flash,checker
        self.event,self.question=event,question
        self.packets={}
        self.prefix=fingerprint([state['identity'],state.get('revision_id'),state.get('question_scope'),
                                 state.get('material_source_proof'),state.get('active_rules',[])])

    def _questions(self, raw, owner):
        from bonus_agent.commission_chain import unresolved_questions
        for q in unresolved_questions(raw):
            self.question(owner, q, observed_sources=list(self.catalog.blocks))

    def build(self, owner, packet, validate):
        from bonus_agent.commission_chain import apply_review_patches
        data,prompt=packet
        data={**data,'period':self.period,'business_scope':self.state['business_scope']}
        self.packets[owner]=data
        prompt+=' 仅适用于当前原件。遇到超出这些算子表达能力的制度，不得强套，说明具体原文和冲突。'
        task='monthly_grid/'+owner
        digest=fingerprint([self.prefix,data,prompt])
        cache=self.state.setdefault('grid_decisions',{})
        current=cache.get(owner,{})
        if (current.get('inputs')==digest and current.get('reviewer')==self.checker.name
                and current.get('output')==fingerprint(current.get('proposal')) and deep_receipt(current)):
            result=validate(deepcopy(current['proposal']))
            if fingerprint(result)==current['compiled']:
                self.state['receipts'][owner]={k:v for k,v in current.items() if k!='proposal'}
                self.event(owner,True,{'reason':'同一版本本案复用已核验的参数绑定，实际数据重新计算','input':digest})
                return result
        feedback=self.state.get('grid_feedback',{}).get(owner,'')
        pending=self.state.setdefault('grid_pending',{})
        prior=pending.pop(owner,{})
        draft=None
        if (prior.get('inputs')==digest and isinstance(prior.get('proposal'),dict)
                and prior.get('output')==fingerprint(prior['proposal'])):
            # Never restore a PASS based on a submitted draft. Recompile against
            # current evidence, then obtain the actual independent response.
            draft=deepcopy(prior['proposal'])
            self.event(task+'/恢复待审方案',True,{'input':digest,'proposal':prior['output']})
        repair_with_checker=False
        tried=set()
        for attempt in range(4):
            if draft is None:
                draft=self.ask(self.checker if repair_with_checker else self.flash,task,data,prompt,
                               owner=owner,feedback=feedback,think=repair_with_checker)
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
                compiled=validate(deepcopy(draft))
            except (ValueError, ArithmeticError, KeyError, TypeError, IndexError, AttributeError) as exc:
                error=reason(exc)
                token=fingerprint([error,draft])
                if token in tried and repair_with_checker:
                    raise grid.Unsupported(error) from exc
                repair_with_checker=token in tried or attempt>=1
                tried.add(token)
                feedback={'invalid':draft,'problem':error,'requirement':'按原件重建本节点，必须修正具体字段。'}
                if 'gross_template' in data:
                    feedback.update(required_gross_keys=list(data['gross_template']),
                                    allowed_margin_headers={k:v['rows'][0] for k,v in data['tables'].items()
                                                           if '毛利率' in v['rows'][0][0]})
                self.event(task+'/校验反例',False,feedback)
                draft=None
                continue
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
        for name,columns in [('scope_mapping',self.scopes),('reference_mapping',self.index['references'])]:
            self.event(name,True,{'verified_months':list(self.scopes),'columns':columns})
        data,prompt=project_packet(catalog,self.regions,self.filters)
        data['sales_scope']={m:v['sales'] for m,v in self.scopes.items()}
        data['source_headers']={sid:{'file':s.file,'sheet':s.name,'labels':[str(v or '')[:80] for v in s.rows[0]]}
                                for sid,s in catalog.sheets.items() if s.rows}
        data['scope_notes']=texts(catalog,'归类项目|考核系数都|销售明细文件|同名|参考数据里|项目粒度|汇总口径|新增|封顶|保底|额外|不适用|按季度|跨年|另行|单独计奖')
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
            'native':grid.VERSION,'parts':{'monthly':monthly,'choices':choices,'operator':grid.VERSION},
            'source_reader_version':catalog.reader_version,'material_source_proof':self.state['material_source_proof'],
            'registered_confirmation_proofs':getattr(catalog,'registered_confirmation_proofs',{})}
        self.state['specs']={**next(iter(monthly.values())),'monthly':monthly}
        rule_sources={}
        for policy in policies.values():
            for evidence in policy['evidence'].values():
                sid=evidence['id']
                rule_sources[sid]=deepcopy(catalog.blocks[sid])
        self.state['adaptive_rule_sources']=rule_sources
        return None,grid.compute_grid(catalog,monthly),{},{},{}

    def build_roster(self,basis,overrides):
        routes={p['route'] for p in basis['projects'].values()}
        spec=self.build('roster',people_packet(self.catalog,routes,self.index),
            lambda d:grid.roster_policy(self.catalog,self.index,routes,d))
        self.state['specs']['roster']=spec
        for evidence in spec['evidence'].values():
            sid=evidence['id']
            self.state.setdefault('adaptive_rule_sources',{})[sid]=deepcopy(self.catalog.blocks[sid])
        self.state['adaptive_roster_contract']={'native':grid.VERSION,'spec':spec,
            'choices':self.state['grid_decisions']['roster']['proposal'],
            'roles':{k:dict(label=k,**v) for k,v in spec['roles'].items()}}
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
            data.update(selections=state['adaptive_roster_contract']['choices'],
                        person_totals=settlement['people'],pool=basis['pool'])
        digest=fingerprint([self.prefix,data,prompt,basis,settlement])
        receipt=state['receipts'].get(name,{})
        if receipt.get('inputs')==digest and deep_receipt(receipt) and receipt.get('reviewer')==self.checker.name:
            self.event(name,True,{'reason':'按本版原件重新计算，结果和已复核版本一致','inputs':digest})
            return None
        review=self.ask(self.checker,name,data,prompt,owner=owner,review=True,think=True)
        self._questions(review,owner)
        if review.get('status')=='PASS' and review.get('reason'):
            receipt=dict(status='PASS',inputs=digest,reviewer=self.checker.name,review=review['reason'],
                         semantic_review=review_evidence(state['events'],name,review))
            if not deep_receipt(receipt):
                raise ChainError('没有取得独立深度复核的有效回执',owner=owner)
            state['receipts'][name]=receipt
            self.event(name,True,receipt)
            return None
        target=review.get('owner') or owner
        rejected=state.setdefault('grid_rejections',{})
        if target not in state['grid_decisions'] or digest in rejected or len(rejected)>=4:
            raise grid.Unsupported(str(review.get('reason','无法按本次审核意见修订')))
        rejected[digest]=review
        state.setdefault('grid_feedback',{})[target]={'review':review,'previous':state['grid_decisions'].pop(target)['proposal']}
        state['receipts'].pop(target,None)
        self.event(name+'/退回重建',False,review)
        return target


def replay_basis(catalog,saved,period):
    from bonus_agent.source_integrity import material_source_proof
    grid.require(saved.get('native')==grid.VERSION and saved['parts'].get('operator')==grid.VERSION,
                 '按月计算规则版本已变更')
    grid.require(saved['source_reader_version']==catalog.reader_version and
                 fingerprint(saved['material_source_proof'])==fingerprint(material_source_proof(catalog)),
                 '原件解析结果已经改变，请重新编制')
    index=grid.source_index(catalog,period)
    grid.ensure_supported_sources(catalog,index)
    scopes,regions,filters,proof=grid.signals(catalog,index)
    answers=deepcopy(saved['parts']['choices'])
    p=grid.project_policy(catalog,regions,filters,proof,answers['project_policy'])
    c=grid.coefficient_policy(catalog,p,answers['coefficient_policy'])
    h=grid.hold_policy(catalog,answers['hold_policy'])
    compiled=grid.bind_months(catalog,index,scopes,dict(project_policy=p,coefficient_policy=c,hold_policy=h))
    grid.require(fingerprint(compiled)==fingerprint(saved['parts']['monthly']),'本次原件与已审参数无法对应')
    return None,grid.compute_grid(catalog,compiled),{},{},{}


def replay_settlement(catalog,saved,roster,period,*,basis=None,overrides=()):
    _,current,*_=replay_basis(catalog,saved,period)
    grid.require(basis is None or fingerprint(basis)==fingerprint(current),'复算结果与已确认总额版本不符')
    grid.require(roster.get('native')==grid.VERSION,'人员计算规则版本已变更')
    routes={p['route'] for p in current['projects'].values()}
    spec=grid.roster_policy(catalog,grid.source_index(catalog,period),routes,deepcopy(roster['choices']))
    grid.require(fingerprint(spec)==fingerprint(roster['spec']),'人员名单绑定与已审核版本不同')
    return None,current,grid.compute_people(catalog,spec,current,period,overrides),{}
