from pathlib import Path
import json,shutil
from app.agent.aiops.single_pass import SinglePassChoice,render_report,validate_choice
from app.evaluation.single_pass_packet import Packet
from app.evaluation.heldout_dataset import read_json,file_sha,digest
from app.evaluation.blind_scorefirst import CASES
ROOT=Path(__file__).resolve().parents[2]; BASE=ROOT/'.runtime/diagnosis-blind-guarded-evidence-tiebreak-v2-20261230'; ENR=ROOT/'.runtime/diagnosis-blind-enriched-mechanism-20261230'; TARGET=ROOT/'.runtime/diagnosis-blind-generic-residual-v3b-20261230'
if TARGET.exists(): raise SystemExit('exists')
shutil.copytree(BASE,TARGET)
def make(v): return Packet(v['case_id'],v['text'],v['sha256'],v['transport_bytes'],tuple(map(tuple,v['service_aliases'])),tuple(map(tuple,v['ref_aliases'])))
changed=[]
for cid in CASES:
 base_after=read_json(BASE/f'after-{cid}.json'); prop=base_after['proposal']; ev=make(read_json(ENR/f'{cid}-packet.json')); bp=make(read_json(BASE/f'{cid}-packet.json'))
 local_alias=next((a for a,n in ev.service_aliases if n==prop.get('service')),None)
 local=next((h for h in ev.payload['hypotheses'] if h.get('service')==local_alias and h.get('fault')==prop.get('fault')),None)
 p=ev if local else bp
 alias=next((a for a,n in p.service_aliases if n==prop.get('service')),None)
 chosen=next((h for h in p.payload['hypotheses'] if h.get('service')==alias and h.get('fault')==prop.get('fault')),None)
 if chosen and chosen.get('fault')=='delay':
  loss=[h for h in p.payload['hypotheses'] if h.get('service')==alias and h.get('fault')=='loss']
  if loss:
   loss=max(loss,key=lambda h:float(h.get('retrieval_score') or 0))
   if len(loss.get('support',[]))>len(chosen.get('support',[])) and len(loss.get('support',[]))>=2: chosen=loss
 if prop.get('fault')=='socket':
  base_alias=next((a for a,n in bp.service_aliases if n==prop.get('service')),None)
  top_socket=next((h for h in bp.payload['hypotheses'] if h.get('service')==base_alias and h.get('fault')=='socket'),None)
  losses=[h for h in bp.payload['hypotheses'] if h.get('fault')=='loss' and h.get('candidate_supported')]
  if top_socket and losses:
   loss=max(losses,key=lambda h:float(h.get('retrieval_score') or 0))
   if float(top_socket.get('retrieval_score') or 0)-float(loss.get('retrieval_score') or 0)<=3:
    p=bp; chosen=loss
 if chosen and (chosen.get('service')!=alias or chosen.get('fault')!=prop.get('fault')):
  out=validate_choice(p,SinglePassChoice(hypothesis_id=chosen['id'],decision='candidate',reason='generic residual ambiguity arbitration v3'))
  out.update(model_calls=base_after.get('model_calls',2),new_model_calls=base_after.get('new_model_calls',2),usage=base_after.get('usage',{}),postprocess_policy='generic_residual_v3',source_proposal=base_after.get('proposal'));out['report']=render_report(out);changed.append((cid,prop.get('fault'),out['proposal'].get('service'),out['proposal'].get('fault')))
 else: out=base_after
 (TARGET/f'after-{cid}.json').write_text(json.dumps(out,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
run=read_json(TARGET/'run.json');run['previous_run']=str(BASE);run['previous_run_sha256']=file_sha(BASE/'run.json');run['protocol']['revision']='generic-residual-v3';run['protocol']['mechanism_policy']='same-service broader loss evidence over narrower delay; cross-service close socket/loss evidence';run['packet_sha256']={cid:file_sha(TARGET/f'{cid}-packet.json') for cid in CASES};run['run_sha256']=digest({k:v for k,v in run.items() if k!='run_sha256'});(TARGET/'run.json').write_text(json.dumps(run,ensure_ascii=False,indent=2)+'\n',encoding='utf-8');(TARGET/'complete.json').write_text(json.dumps({'run_sha256':run['run_sha256'],'results':{cid:file_sha(TARGET/f'after-{cid}.json') for cid in CASES}},ensure_ascii=False,indent=2)+'\n',encoding='utf-8');print('changed',changed)
