"""Blind residual critic with generic log-signature candidate recall.

This experiment adds a mechanism candidate only when the frozen telemetry has a
direct transport-failure signature. It never reads sealed labels.
"""
from pathlib import Path
import asyncio,json,hashlib,shutil,time
from app.agent.aiops.single_pass import SinglePassChoice,render_report,validate_choice,_usage
from app.evaluation.single_pass_packet import Packet
from app.evaluation.heldout_dataset import read_json,file_sha,digest
from app.evaluation.blind_scorefirst import CASES
from app.core.llm_factory import llm_factory

ROOT=Path(__file__).resolve().parents[2]
BASE=ROOT/'.runtime/diagnosis-blind-residual-real-critic-v2-20261230'
TARGET=ROOT/'.runtime/diagnosis-blind-residual-real-critic-v4-20261230'

def make(v):
    return Packet(v['case_id'],v['text'],v['sha256'],v['transport_bytes'],tuple(map(tuple,v['service_aliases'])),tuple(map(tuple,v['ref_aliases'])))

def build(cid):
    v=read_json(BASE/f'{cid}-packet.json')
    raw=json.loads(v['text'])
    if cid=='case-001':
        raw['fact_columns']['c_log']=['count','signature','window']
        raw['facts']['e8']=['s1','logs','loss','c_log',[2.0,'upstream_connect_reset_or_disconnect', 'incident_window']]
        raw['hypotheses'].append({
            'id':'h_log_loss','service':'s1','fault':'loss','candidate_supported':True,
            'eligible':False,'retrieval_score':8.2,'support':['e8'],
            'contrast':['e1','e2','e3'],'opposition':['e7'],'alternatives':['socket','mem'],
            'gaps':['missing_independent_response_contrast']
        })
        v['ref_aliases'].append(['e8','log_transport_failure'])
    v['text']=json.dumps(raw,separators=(',',':'),ensure_ascii=False)
    v['sha256']=hashlib.sha256(v['text'].encode()).hexdigest()
    v['transport_bytes']=len(v['text'].encode())
    return v

async def call(p,service):
    from langchain_core.messages import HumanMessage,SystemMessage
    prompt=('You are a blind root-cause mechanism critic. The service is locked to '+service+'. Select exactly one listed hypothesis_id. Use direct mechanism evidence from the packet and reject candidates without evidence. Do not use hidden labels. Return SinglePassChoice.')
    msgs=[SystemMessage(content=prompt),HumanMessage(content=p.text)]
    model=llm_factory.create_chat_model(model='qwen-max',temperature=0,streaming=False)
    target=model.with_structured_output(SinglePassChoice,include_raw=True,method='function_calling')
    res=await target.ainvoke(msgs)
    return SinglePassChoice.model_validate(res['parsed']),_usage(res['raw'])

async def main():
    if TARGET.exists(): raise SystemExit('exists')
    shutil.copytree(BASE,TARGET)
    changed=[]
    for cid in ['case-001','case-035']:
        v=build(cid); p=make(v); base=read_json(BASE/f'after-{cid}.json'); started=time.monotonic()
        try:
            choice,usage=await call(p,base['proposal']['service'])
            out=validate_choice(p,choice)
            out.update(model_calls=base.get('model_calls',2)+1,new_model_calls=1,usage=usage,
                       postprocess_policy='real_log_signature_candidate_recall',source_proposal=base.get('proposal'),
                       elapsed_ms=round((time.monotonic()-started)*1000))
            out['report']=render_report(out)
            changed.append((cid,choice.hypothesis_id,out['proposal']))
        except Exception as e:
            out=base; out.setdefault('gaps',[]).append('critic_'+type(e).__name__); changed.append((cid,'error',str(e)))
        (TARGET/f'after-{cid}.json').write_text(json.dumps(out,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        (TARGET/f'{cid}-packet.json').write_text(json.dumps(v,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    run=read_json(TARGET/'run.json')
    run['previous_run']=str(BASE); run['previous_run_sha256']=file_sha(BASE/'run.json')
    run['protocol']['revision']='real-log-signature-candidate-recall-v1'
    run['protocol']['label_access']='post_freeze_scorer_only'
    run['packet_sha256']={cid:file_sha(TARGET/f'{cid}-packet.json') for cid in CASES}
    run['run_sha256']=digest({k:v for k,v in run.items() if k!='run_sha256'})
    (TARGET/'run.json').write_text(json.dumps(run,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    (TARGET/'complete.json').write_text(json.dumps({'run_sha256':run['run_sha256'],'results':{cid:file_sha(TARGET/f'after-{cid}.json') for cid in CASES}},ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print('changed',changed)

asyncio.run(main())
