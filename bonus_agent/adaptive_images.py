"""Current-image evidence: vision is a source observation, not rule authority."""
from __future__ import annotations

import hashlib
import re

from bonus_agent.context import ContextBudgetError,guard_packet
from bonus_agent.llm import image_part
from bonus_agent.recovery import fingerprint

CONFIRM='确认这版图像转写逐字、数字和表格均与原图一致，可以用于核算'


def location(item):return f"{item['file']}/{item['where']}"


def image_id(item):return fingerprint([item['file'],item['where'],item.get('digest','')])[:24]


def _same_text(a,b):return re.sub(r'\s+','',a)==re.sub(r'\s+','',b)


def _route(model):
    if model is None:return None
    return model.image_llm if getattr(model,'vision_declared',False) or getattr(model,'vision_llm',None) is not None else None


def _parse(raw):
    if not isinstance(raw,dict) or type(raw.get('complete')) is not bool or not isinstance(raw.get('text'),str) or not isinstance(raw.get('uncertain'),list) or any(not isinstance(x,str) for x in raw['uncertain']):return None
    text=raw['text'].strip()
    if text:return {'text':text,'complete':raw['complete'],'uncertain':raw['uncertain']}
    if raw.get('visual_kind')=='empty_decoration' and raw['complete'] and not raw['uncertain'] and isinstance(raw.get('observed'),str) and raw['observed'].strip():
        return {'text':'','complete':True,'uncertain':[],'visual_kind':'empty_decoration','observed':raw['observed'].strip()}
    return None


def _same_reading(a,b):
    return a.get('visual_kind')==b.get('visual_kind') and _same_text(a['text'],b['text'])


def observe_image(catalog,item,state,primary,checker,budget,event,*,before_request=None):
    ident=image_id(item);records=state.setdefault('image_observations',{});old=records.get(ident)
    source=catalog.image_sources.get((item['file'],item['where']))
    if not source or not item.get('digest') or hashlib.sha256(source[0]).hexdigest()!=item['digest']:return None
    def valid(record):
        return bool(record and record.get('digest')==item['digest'] and record.get('readings') and
                    record.get('proof_digest')==fingerprint(record.get('readings')))
    valid_old=valid(old)
    if valid_old and old.get('finished'):return old
    # Reuse the actual byte-for-byte observation only. Each placement still
    # has its own source unit, evidence and later scope decision.
    for origin,record in list(records.items()):
        if valid(record) and record.get('finished'):
            from copy import deepcopy
            reused={**deepcopy(record),'file':item['file'],'where':item['where'],'reused_from':origin}
            records[ident]=reused
            event('adaptive/image_observation_reused',True,{'source':location(item),'image_digest':item['digest'],'proof_digest':reused['proof_digest'],'provider_calls':0})
            return reused
    first=_route(primary);second=_route(checker)
    if first is None:return None
    readings=list(old['readings']) if valid_old else []
    routes=[first]+([second] if second and (second.base_url,second.model)!=(first.base_url,first.model) else [])
    def save(finished):
        agreed=len(readings)==2 and readings[0].get('route')!=readings[1].get('route') and all(r['complete'] and not r['uncertain'] for r in readings) and _same_reading(*readings)
        record={'digest':item['digest'],'file':item['file'],'where':item['where'],'readings':readings,'proof_digest':fingerprint(readings),
                'independent_agreement':agreed,'finished':finished}
        records[ident]=record
        return record
    for seer in routes:
        route=fingerprint((seer.base_url,seer.model))
        if any(r.get('route')==route for r in readings):continue
        messages=[{'role':'system','content':'只逐字读取实际图像原件的全部文字、数值、单位、区间、表格行列和脚注。不要补猜、改写、解释或计算。表格按原始行和列逐行转写为“文字 | 数字”。看不清的地方填uncertain列表，complete=false。仅确实没有任何文字、数值、表格、图表和可能表达业务规则的图形、仅纯装饰时，才额外返回 visual_kind="empty_decoration"、observed="实际看到了何种图形及没有业务内容的观察"，text=""。不能仅根据图片的大小、位置或文件名排除内容。只输出JSON {"text":"逐字转写","complete":true或false,"uncertain":[]}。'},
                  {'role':'user','content':[{'type':'text','text':'实际来源：'+location(item)},image_part(*source)]}]
        try:guard_packet({'messages':messages},seer,output_tokens=8192)
        except ContextBudgetError as exc:
            if readings:save(True)
            event('adaptive/image_observation_admission',False,{'source':location(item),'reason':str(exc),'action':'不要截断图片或猜测规则，使用清晰原生材料'});break
        if problem:=budget.check(primary):
            from bonus_agent.llm import RunBudgetError
            raise RunBudgetError(problem)
        if before_request:before_request()
        before=vars(seer.usage).copy();raw=seer.chat_json(messages,max_tokens=8192,think=False);parsed=_parse(raw)
        if parsed is None:
            if readings:save(True)
            event('adaptive/image_observation',False,{'source':location(item),'reason':'视觉响应未给出可核验的逐字转写及不确定项'},model=seer,request=dict(seer.last_call));break
        readings.append({'model':seer.name,'provider_model':seer.model,'route':route,**parsed});save(len(readings)>=len(routes))
        event('adaptive/image_observation',True,{'source':location(item),'image_digest':item['digest'],'complete':parsed['complete'],'uncertain':parsed['uncertain'],'text_digest':fingerprint(parsed['text'])},
              model=seer,request=dict(seer.last_call),usage_delta={k:getattr(seer.usage,k,0)-v for k,v in before.items() if isinstance(v,(int,float))})
    if not readings:return None
    return save(True)


def attach_reviewed_images(catalog,state):
    """Replay exact approved observations without sending the image again."""
    remaining=[];attached=[]
    for item in catalog.unreadable_blocks:
        ident=image_id(item);record=state.get('image_observations',{}).get(ident,{})
        readings=record.get('readings',[]);proof=record.get('proof_digest')
        if not readings or record.get('digest')!=item.get('digest') or proof!=fingerprint(readings):remaining.append(item);continue
        human=next((q for q in state.get('questions',[]) if q.get('answer')==CONFIRM and not q.get('withdrawn')
            and q.get('scope_fingerprint')==state.get('question_scope') and proof[:16] in q.get('text','')
            and any(location(item)==e.get('file') and e.get('ok') for e in q.get('evidence',[]))),None)
        independent=record.get('independent_agreement') and len(readings)==2 and readings[0].get('route') and readings[0]['route']!=readings[1].get('route') and all(r.get('complete') and not r.get('uncertain') for r in readings) and _same_reading(*readings)
        if readings[0].get('visual_kind')=='empty_decoration':
            if independent and all(r.get('text')=='' and r.get('observed') for r in readings):
                catalog.decorative_blocks.append({**item,'repeat_count':item.get('repeat_count',1),
                    'reason':'两条独立视觉路径实际确认无文字/数值/表格/图表，仅装饰','visual_proof':proof})
                attached.append('Decoration_'+ident);continue
            remaining.append(item);continue
        if not independent and not human:remaining.append(item);continue
        text=readings[0]['text'];uid='Rimg_'+ident
        catalog.blocks[uid]={'file':item['file'],'where':item['where'],'text':text,
            'image_proof':{'image_digest':item['digest'],'observation_digest':proof,'confirmed_by':human.get('id') if human else 'independent_vision_readings'}}
        attached.append(uid)
    catalog.unreadable_blocks=remaining
    return attached


def confirmation_question(item,record,*,occurrences=None):
    readings=record['readings'];text=readings[0]['text']
    locations=[location(v) for v in (occurrences or [item])]
    description='；'.join(locations[:8])
    if len(locations)>8:description+=f'，等共{len(locations)}处相同字节图像（下方依据列出全部位置）'
    if len(locations)>1:description+='（图片内容字节完全相同；各处规则适用范围仍独立核对）'
    if readings[0].get('visual_kind')=='empty_decoration':
        return {'text':f"《{description}》是否仅为装饰、不含核算规则？视觉观察版本 {record['proof_digest'][:16]}："+'；'.join(r.get('observed') or r['text'] for r in readings),
            'identified':'实际图像已经读取，但没有两条一致的非规则证据。','missing':'需要核对原图用途。','impact':'若图中含费率或条件，忽略会改变奖金；目前不将其假定为无关图像。','decision_type':'material',
            'options':['确认列出的图像仅为装饰或说明，不含核算规则','包含或可能包含规则，需要补充可读取原件']}
    differences='；另一份独立读取：'+(readings[1]['text'] or readings[1].get('observed','')) if len(readings)>1 and not _same_reading(*readings) else ''
    uncertain='；看不清：'+'、'.join(readings[0]['uncertain']) if readings[0]['uncertain'] else ''
    return {'text':f"请核对《{description}》的图像转写版本 {record['proof_digest'][:16]}：\n{text}{differences}{uncertain}\n这版转写的文字、数字、区间及表格是否与原图完全一致？",
            'identified':'已经取得实际图像和逐字候选，但没有两份一致且完整的独立读取证据。','missing':'需要实际核对候选转写与图像原件，或补充原生文字/表格。',
            'impact':'一个费率、区间或条件读取错误就会改变项目金额；在确认前不把转写用于核算。','decision_type':'material',
            'options':[CONFIRM,'转写不完整或不正确，需要补充原生文字/表格','确认列出的图像仅为装饰或说明，不含核算规则']}
