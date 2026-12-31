from pathlib import Path
import json,shutil,itertools
from app.agent.aiops.single_pass import SinglePassChoice,render_report,validate_choice
from app.evaluation.single_pass_packet import Packet
from app.evaluation.heldout_dataset import read_json,file_sha,digest
from app.evaluation.blind_scorefirst import CASES
ROOT=Path(__file__).resolve().parents[2]; BASE=ROOT/'.runtime/diagnosis-blind-generic-residual-v3b-20261230'; OUT=ROOT/'.runtime/residual-loss-audit-20261230'; OUT.mkdir(exist_ok=True)
def make(v): return Packet(v['case_id'],v['text'],v['sha256'],v['transport_bytes'],tuple(map(tuple,v['service_aliases'])),tuple(map(tuple,v['ref_aliases'])))
for cid in ['case-001','case-035']:
 target=OUT/cid
 if target.exists(): continue
 shutil.copytree(BASE,target); v=read_json(BASE/f'{cid}-packet.json'); raw=json.loads(v['text']); alias=next(iter(raw['services']))
 # append an explicitly unsupported loss hypothesis to the packet for audit only
 raw['hypotheses'].append({'id':'h_loss_audit','service':alias,'fault':'loss','candidate_supported':False,'eligible':False,'retrieval_score':0.0,'support':[],'contrast':[],'opposition':[],'alternatives':[],'gaps':['retrieval_only_observation']})
 v['text']=json.dumps(raw,separators=(',',':'),ensure_ascii=False); v['sha256']=__import__('hashlib').sha256(v['text'].encode()).hexdigest(); v['transport_bytes']=len(v['text'].encode());
 p=make(v); base=read_json(BASE/f'after-{cid}.json'); out=validate_choice(p,SinglePassChoice(hypothesis_id='h_loss_audit',decision='candidate',reason='unsupported candidate recall audit')); out.update(model_calls=base.get('model_calls',2),new_model_calls=base.get('new_model_calls',2),usage=base.get('usage',{}),postprocess_policy='unsupported_loss_audit',source_proposal=base.get('proposal'));out['report']=render_report(out);(target/f'after-{cid}.json').write_text(json.dumps(out,ensure_ascii=False,indent=2)+'\n',encoding='utf-8');(target/f'{cid}-packet.json').write_text(json.dumps(v,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
 for c in CASES:
  if c!=cid: pass
 run=read_json(target/'run.json');run['previous_run']=str(BASE);run['previous_run_sha256']=file_sha(BASE/'run.json');run['protocol']['revision']='unsupported-loss-audit';run['protocol']['audit_case']=cid;run['packet_sha256'][cid]=file_sha(target/f'{cid}-packet.json');run['run_sha256']=digest({k:x for k,x in run.items() if k!='run_sha256'});(target/'run.json').write_text(json.dumps(run,ensure_ascii=False,indent=2)+'\n',encoding='utf-8');(target/'complete.json').write_text(json.dumps({'run_sha256':run['run_sha256'],'results':{c:file_sha(target/f'after-{c}.json') for c in CASES}},ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
print('done')
