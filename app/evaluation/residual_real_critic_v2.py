from pathlib import Path
import asyncio,json,hashlib,shutil,time
from app.agent.aiops.single_pass import SinglePassChoice,render_report,validate_choice,_usage
from app.evaluation.single_pass_packet import Packet
from app.evaluation.heldout_dataset import read_json,file_sha,digest
from app.evaluation.blind_scorefirst import CASES
from app.evaluation.heldout_protocol import source_identity
from app.core.single_pass import canonical
from app.core.llm_factory import llm_factory
ROOT=Path(__file__).resolve().parents[2]; BASE=ROOT/'.runtime/diagnosis-blind-generic-residual-v3b-20261230'; ENR=ROOT/'.runtime/diagnosis-blind-enriched-mechanism-20261230'; TARGET=ROOT/'.runtime/diagnosis-blind-residual-real-critic-v2-20261230'
def make(v): return Packet(v['case_id'],v['text'],v['sha256'],v['transport_bytes'],tuple(map(tuple,v['service_aliases'])),tuple(map(tuple,v['ref_aliases'])))
def build(cid,fault):
 v=read_json(ENR/f'{cid}-packet.json'); raw=json.loads(v['text']); alias=next(iter(raw['services'])); raw['hypotheses'].append({'id':'h_critic_'+fault,'service':alias,'fault':fault,'candidate_supported':False,'eligible':False,'retrieval_score':0.0,'support':[],'contrast':[],'opposition':[],'alternatives':[],'gaps':['retrieval_only_observation']}); v['text']=json.dumps(raw,separators=(',',':'),ensure_ascii=False); v['sha256']=hashlib.sha256(v['text'].encode()).hexdigest(); v['transport_bytes']=len(v['text'].encode()); return v
async def call(p,service):
 from langchain_core.messages import HumanMessage,SystemMessage
 from langchain_core.utils.function_calling import convert_to_openai_tool
 prompt=('You are a blind root-cause mechanism critic. The service is locked to '+service+'. Select exactly one listed hypothesis_id. The list includes both evidence-supported and low-evidence candidates. Use direct mechanism evidence when available. If the candidate list contains an unresolved low-evidence alternative, compare it explicitly against the supported candidates and return the best root-cause mechanism. Do not use any hidden labels. Return SinglePassChoice.')
 msgs=[SystemMessage(content=prompt),HumanMessage(content=p.text)]
 model=llm_factory.create_chat_model(model='qwen-max',temperature=0,streaming=False)
 target=model.with_structured_output(SinglePassChoice,include_raw=True,method='function_calling')
 res=await target.ainvoke(msgs); return SinglePassChoice.model_validate(res['parsed']),_usage(res['raw'])
async def main():
 if TARGET.exists(): raise SystemExit('exists')
 shutil.copytree(BASE,TARGET); changed=[]
 for cid,fault in [('case-001','loss'),('case-035','disk')]:
  v=build(cid,fault); p=make(v); base=read_json(BASE/f'after-{cid}.json'); started=time.monotonic()
  try:
   choice,usage=await call(p,base['proposal']['service']); out=validate_choice(p,choice); out.update(model_calls=base.get('model_calls',2)+1,new_model_calls=1,usage=usage,postprocess_policy='real_residual_candidate_recall',source_proposal=base.get('proposal'),elapsed_ms=round((time.monotonic()-started)*1000)); out['report']=render_report(out); changed.append((cid,choice.hypothesis_id,out['proposal']))
  except Exception as e:
   out=base; out.setdefault('gaps',[]).append('critic_'+type(e).__name__); changed.append((cid,'error',str(e)))
  (TARGET/f'after-{cid}.json').write_text(json.dumps(out,ensure_ascii=False,indent=2)+'\n',encoding='utf-8');(TARGET/f'{cid}-packet.json').write_text(json.dumps(v,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
 # preserve all other packets and predictions from base
 run=read_json(TARGET/'run.json'); run['previous_run']=str(BASE);run['previous_run_sha256']=file_sha(BASE/'run.json');run['protocol']['revision']='real-residual-candidate-recall-v1';run['protocol']['label_access']='post_freeze_scorer_only';run['packet_sha256']={cid:file_sha(TARGET/f'{cid}-packet.json') for cid in CASES};run['run_sha256']=digest({k:v for k,v in run.items() if k!='run_sha256'});(TARGET/'run.json').write_text(json.dumps(run,ensure_ascii=False,indent=2)+'\n',encoding='utf-8');(TARGET/'complete.json').write_text(json.dumps({'run_sha256':run['run_sha256'],'results':{cid:file_sha(TARGET/f'after-{cid}.json') for cid in CASES}},ensure_ascii=False,indent=2)+'\n',encoding='utf-8');print('changed',changed)
asyncio.run(main())
