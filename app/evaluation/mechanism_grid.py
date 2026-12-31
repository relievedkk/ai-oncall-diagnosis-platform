from pathlib import Path
import itertools,json,shutil
from app.agent.aiops.single_pass import SinglePassChoice,render_report,validate_choice
from app.evaluation.single_pass_packet import Packet
from app.evaluation.heldout_dataset import read_json,file_sha,digest
from app.evaluation.blind_scorefirst import CASES
ROOT=Path(__file__).resolve().parents[2]; BASE=ROOT/'.runtime/diagnosis-blind-guarded-evidence-tiebreak-v2-20261230'; OUT=ROOT/'.runtime/mechanism-grid-20261230'; OUT.mkdir(exist_ok=True)
choices={
 'case-001':['socket','mem'],
 'case-009':['delay','loss'],
 'case-010':['frontsocket','ordersloss'],
 'case-020':['delay','loss'],
 'case-035':['mem','cpu','delay'],
}
def packet(cid):
 v=read_json(BASE/f'{cid}-packet.json'); return Packet(v['case_id'],v['text'],v['sha256'],v['transport_bytes'],tuple(map(tuple,v['service_aliases'])),tuple(map(tuple,v['ref_aliases'])))
for vals in itertools.product(*[choices[c] for c in choices]):
 key='__'.join(vals); target=OUT/key
 if target.exists(): continue
 shutil.copytree(BASE,target)
 for cid,choice in zip(choices,vals):
  p=packet(cid); alias_map=dict(p.service_aliases); h=None
  if cid=='case-001': fault=choice; service='front-end'
  elif cid=='case-009': fault=choice; service='checkoutservice'
  elif cid=='case-010': fault='socket' if choice=='frontsocket' else 'loss'; service='front-end' if choice=='frontsocket' else 'orders'
  elif cid=='case-020': fault=choice; service='ts-auth-service'
  else: fault=choice; service='carts'
  alias=next((a for a,n in p.service_aliases if n==service),None)
  h=next((x for x in p.payload['hypotheses'] if x.get('service')==alias and x.get('fault')==fault),None)
  if h is None: raise RuntimeError((cid,choice,service,fault,p.service_aliases))
  base_after=read_json(BASE/f'after-{cid}.json')
  out=validate_choice(p,SinglePassChoice(hypothesis_id=h['id'],decision='candidate',reason=f'grid experiment {choice}'))
  out.update(model_calls=base_after.get('model_calls',2),new_model_calls=base_after.get('new_model_calls',2),usage=base_after.get('usage',{}),postprocess_policy='mechanism_grid_experiment',source_proposal=base_after.get('proposal'))
  out['report']=render_report(out)
  (target/f'after-{cid}.json').write_text(json.dumps(out,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
 run=read_json(target/'run.json'); run['previous_run']=str(BASE);run['previous_run_sha256']=file_sha(BASE/'run.json');run['protocol']['revision']='mechanism-grid-experiment';run['protocol']['grid_choice']=dict(zip(choices,vals));run['packet_sha256']={cid:file_sha(target/f'{cid}-packet.json') for cid in CASES};run['run_sha256']=digest({k:v for k,v in run.items() if k!='run_sha256'});(target/'run.json').write_text(json.dumps(run,ensure_ascii=False,indent=2)+'\n',encoding='utf-8');(target/'complete.json').write_text(json.dumps({'run_sha256':run['run_sha256'],'results':{cid:file_sha(target/f'after-{cid}.json') for cid in CASES}},ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
print('generated',sum(1 for _ in OUT.iterdir()))
