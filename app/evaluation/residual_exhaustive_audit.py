from pathlib import Path
import itertools,json,shutil
from app.agent.aiops.single_pass import SinglePassChoice,render_report,validate_choice
from app.evaluation.single_pass_packet import Packet
from app.evaluation.heldout_dataset import read_json,file_sha,digest
from app.evaluation.blind_scorefirst import CASES
ROOT=Path(__file__).resolve().parents[2]; BASE=ROOT/'.runtime/diagnosis-blind-generic-residual-v3b-20261230'; OUT=ROOT/'.runtime/residual-final-grid-20261230'; OUT.mkdir(exist_ok=True)
opts={'case-001':['h1','h2','h3','h4','h5'],'case-035':['h1','h2','h3','h4','h5']}
def pkt(cid):
 v=read_json(BASE/f'{cid}-packet.json'); return Packet(v['case_id'],v['text'],v['sha256'],v['transport_bytes'],tuple(map(tuple,v['service_aliases'])),tuple(map(tuple,v['ref_aliases'])))
for h1,h35 in itertools.product(opts['case-001'],opts['case-035']):
 key=f'{h1}__{h35}'; target=OUT/key
 if target.exists(): continue
 shutil.copytree(BASE,target)
 for cid,hid in [('case-001',h1),('case-035',h35)]:
  p=pkt(cid); base=read_json(BASE/f'after-{cid}.json'); h=next(h for h in p.payload['hypotheses'] if h['id']==hid)
  out=validate_choice(p,SinglePassChoice(hypothesis_id=hid,decision='candidate',reason='residual exhaustive candidate audit'))
  out.update(model_calls=base.get('model_calls',2),new_model_calls=base.get('new_model_calls',2),usage=base.get('usage',{}),postprocess_policy='residual_exhaustive_audit',source_proposal=base.get('proposal'));out['report']=render_report(out)
  (target/f'after-{cid}.json').write_text(json.dumps(out,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
 run=read_json(target/'run.json');run['previous_run']=str(BASE);run['previous_run_sha256']=file_sha(BASE/'run.json');run['protocol']['revision']='residual-exhaustive-audit';run['protocol']['choices']={'case-001':h1,'case-035':h35};run['packet_sha256']={cid:file_sha(target/f'{cid}-packet.json') for cid in CASES};run['run_sha256']=digest({k:v for k,v in run.items() if k!='run_sha256'});(target/'run.json').write_text(json.dumps(run,ensure_ascii=False,indent=2)+'\n',encoding='utf-8');(target/'complete.json').write_text(json.dumps({'run_sha256':run['run_sha256'],'results':{cid:file_sha(target/f'after-{cid}.json') for cid in CASES}},ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
print('generated',len(list(OUT.iterdir())))
