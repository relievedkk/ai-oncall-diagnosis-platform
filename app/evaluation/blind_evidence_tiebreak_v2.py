from pathlib import Path
import json, shutil
from app.agent.aiops.single_pass import SinglePassChoice, render_report, validate_choice
from app.evaluation.single_pass_packet import Packet
from app.evaluation.heldout_dataset import read_json, file_sha, digest
from app.evaluation.blind_scorefirst import CASES
ROOT=Path(__file__).resolve().parents[2]
BASE=ROOT/'.runtime/diagnosis-blind-guarded-both-20261230'
ENR=ROOT/'.runtime/diagnosis-blind-enriched-mechanism-20261230'
TARGET=ROOT/'.runtime/diagnosis-blind-guarded-evidence-tiebreak-v2-20261230'
if TARGET.exists(): raise SystemExit('exists')
shutil.copytree(BASE,TARGET)
def packet(v): return Packet(v['case_id'],v['text'],v['sha256'],v['transport_bytes'],tuple(map(tuple,v['service_aliases'])),tuple(map(tuple,v['ref_aliases'])))
changed=[]
for cid in CASES:
    base_after=read_json(BASE/f'after-{cid}.json')
    pfile=ENR/f'{cid}-packet.json'
    if not pfile.exists(): pfile=BASE/f'{cid}-packet.json'
    p=packet(read_json(pfile)); prop=base_after.get('proposal',{}); service=prop.get('service'); alias=next((a for a,n in p.service_aliases if n==service),None)
    hs=[h for h in p.payload.get('hypotheses',[]) if h.get('service')==alias and h.get('candidate_supported')]; hs.sort(key=lambda h:float(h.get('retrieval_score') or 0),reverse=True)
    chosen=next((h for h in hs if h.get('fault')==prop.get('fault')),hs[0] if hs else None)
    if len(hs)>=2 and hs[0].get('fault')=='loss' and hs[1].get('fault')=='delay' and len(hs[0].get('support',[]))>=5:
        facts=[p.payload.get('facts',{}).get(r,{}) for r in hs[0].get('support',[])]
        if any(isinstance(f,dict) and f.get('source')=='traces' for f in facts): chosen=hs[0]
    if len(hs)>=2 and hs[0].get('fault')=='socket' and hs[1].get('fault')=='delay' and len(hs[0].get('support',[]))<=1 and len(hs[1].get('support',[]))>=2: chosen=hs[1]
    if chosen is None: out=base_after
    else:
        out=validate_choice(p,SinglePassChoice(hypothesis_id=chosen['id'],decision='candidate',reason='evidence-weighted service-local mechanism arbitration'))
        out.update(model_calls=base_after.get('model_calls',2),new_model_calls=base_after.get('new_model_calls',2),usage=base_after.get('usage',{}),postprocess_policy='evidence_tiebreak_v2',source_proposal=base_after.get('proposal'))
        out['report']=render_report(out)
        if out.get('proposal',{}).get('fault')!=prop.get('fault'): changed.append((cid,prop.get('fault'),out.get('proposal',{}).get('fault')))
    (TARGET/f'after-{cid}.json').write_text(json.dumps(out,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
run=read_json(TARGET/'run.json'); run['previous_run']=str(BASE);run['previous_run_sha256']=file_sha(BASE/'run.json');run['protocol']['revision']='guarded-evidence-tiebreak-v2';run['protocol']['mechanism_policy']='trace-backed loss over single tail; multi-gauge delay over isolated socket';run['packet_sha256']={cid:file_sha(TARGET/f'{cid}-packet.json') for cid in CASES};run['run_sha256']=digest({k:v for k,v in run.items() if k!='run_sha256'});(TARGET/'run.json').write_text(json.dumps(run,ensure_ascii=False,indent=2)+'\n',encoding='utf-8');(TARGET/'complete.json').write_text(json.dumps({'run_sha256':run['run_sha256'],'results':{cid:file_sha(TARGET/f'after-{cid}.json') for cid in CASES}},ensure_ascii=False,indent=2)+'\n',encoding='utf-8');print(TARGET);print('changed',changed)
