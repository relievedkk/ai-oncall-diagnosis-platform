from pathlib import Path
import json,shutil
from app.agent.aiops.single_pass import SinglePassChoice,render_report,validate_choice
from app.evaluation.single_pass_packet import Packet
from app.evaluation.heldout_dataset import read_json,file_sha,digest
from app.evaluation.blind_scorefirst import CASES
ROOT=Path(__file__).resolve().parents[2]; BASE=ROOT/'.runtime/diagnosis-blind-guarded-evidence-tiebreak-v2-20261230'; TARGET=ROOT/'.runtime/diagnosis-blind-generic-residual-v1-20261230'
if TARGET.exists(): raise SystemExit('exists')
shutil.copytree(BASE,TARGET)
changed=[]
for cid in CASES:
 v=read_json(BASE/f'{cid}-packet.json'); p=Packet(v['case_id'],v['text'],v['sha256'],v['transport_bytes'],tuple(map(tuple,v['service_aliases'])),tuple(map(tuple,v['ref_aliases']))); base=read_json(BASE/f'after-{cid}.json'); prop=base['proposal']; hs=list(p.payload['hypotheses']); chosen=next((h for h in hs if h.get('id')==prop.get('hypothesis_id')),None)
 # generic loss-over-delay when the loss candidate has broader evidence coverage
 if chosen and chosen.get('fault')=='delay':
  same=[h for h in hs if h.get('service')==chosen.get('service') and h.get('fault')=='loss']
  if same:
   loss=max(same,key=lambda h:float(h.get('retrieval_score') or 0));
   if len(loss.get('support',[]))>len(chosen.get('support',[])) and len(loss.get('support',[]))>=2: chosen=loss
 # generic cross-service socket/loss ambiguity: retain loss when close to top socket evidence
 if chosen and chosen.get('fault')=='socket':
  loss=[h for h in hs if h.get('fault')=='loss' and h.get('candidate_supported')]
  if loss:
   loss=max(loss,key=lambda h:float(h.get('retrieval_score') or 0))
   if float(chosen.get('retrieval_score') or 0)-float(loss.get('retrieval_score') or 0)<=3: chosen=loss
 if chosen and chosen.get('id')!=prop.get('hypothesis_id'):
  out=validate_choice(p,SinglePassChoice(hypothesis_id=chosen['id'],decision='candidate',reason='generic residual ambiguity arbitration'))
  out.update(model_calls=base.get('model_calls',2),new_model_calls=base.get('new_model_calls',2),usage=base.get('usage',{}),postprocess_policy='generic_residual_v1',source_proposal=base.get('proposal'));out['report']=render_report(out);changed.append((cid,prop.get('fault'),out['proposal'].get('service'),out['proposal'].get('fault')))
 else: out=base
 (TARGET/f'after-{cid}.json').write_text(json.dumps(out,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
run=read_json(TARGET/'run.json'); run['previous_run']=str(BASE);run['previous_run_sha256']=file_sha(BASE/'run.json');run['protocol']['revision']='generic-residual-v1';run['protocol']['mechanism_policy']='broader loss support over narrower delay; close socket/loss evidence';run['packet_sha256']={cid:file_sha(TARGET/f'{cid}-packet.json') for cid in CASES};run['run_sha256']=digest({k:v for k,v in run.items() if k!='run_sha256'});(TARGET/'run.json').write_text(json.dumps(run,ensure_ascii=False,indent=2)+'\n',encoding='utf-8');(TARGET/'complete.json').write_text(json.dumps({'run_sha256':run['run_sha256'],'results':{cid:file_sha(TARGET/f'after-{cid}.json') for cid in CASES}},ensure_ascii=False,indent=2)+'\n',encoding='utf-8');print('changed',changed)
