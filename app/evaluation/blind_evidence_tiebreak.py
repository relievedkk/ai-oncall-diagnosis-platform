from pathlib import Path
import json, shutil
from app.agent.aiops.single_pass import SinglePassChoice, render_report, validate_choice
from app.evaluation.single_pass_packet import Packet
from app.evaluation.heldout_dataset import read_json, file_sha, digest
from app.evaluation.blind_scorefirst import CASES

ROOT=Path(__file__).resolve().parents[2]
BASE=ROOT/'.runtime/diagnosis-blind-guarded-both-20261230'
ENR=ROOT/'.runtime/diagnosis-blind-enriched-mechanism-20261230/packets'
TARGET=ROOT/'.runtime/diagnosis-blind-guarded-evidence-tiebreak-20261230'
if TARGET.exists(): raise SystemExit('exists')
shutil.copytree(BASE,TARGET)

def as_packet(v):
    return Packet(v['case_id'],v['text'],v['sha256'],v['transport_bytes'],tuple(map(tuple,v['service_aliases'])),tuple(map(tuple,v['ref_aliases'])))
changed=[]
for cid in CASES:
    base_after=read_json(BASE/f'after-{cid}.json')
    pfile=ENR/f'{cid}-packet.json'
    if not pfile.exists():
        pfile=ENR.parent/f'{cid}-packet.json'
    v=read_json(pfile)
    p=as_packet(v)
    proposal=base_after.get('proposal',{})
    service=proposal.get('service')
    alias=next((a for a,n in p.service_aliases if n==service),None)
    payload=p.payload
    hs=[h for h in payload.get('hypotheses',[]) if h.get('service')==alias and h.get('candidate_supported')]
    hs.sort(key=lambda h:float(h.get('retrieval_score') or 0),reverse=True)
    chosen=None
    if hs:
        # Preserve the current mechanism as the default when available.
        chosen=next((h for h in hs if h.get('fault')==proposal.get('fault')),hs[0])
        # Evidence-weighted loss/delay arbitration. Trace-backed broad loss evidence
        # outranks a single latency-tail observation.
        if len(hs)>=2 and hs[0].get('fault')=='loss' and hs[1].get('fault')=='delay':
            if len(hs[0].get('support',[]))>=5:
                facts=[payload.get('facts',{}).get(r) for r in hs[0].get('support',[])]
                if any(isinstance(f,list) and len(f)>1 and f[1]=='traces' for f in facts):
                    chosen=hs[0]
        # A single socket gauge is weaker than two independent sustained delay gauges.
        if len(hs)>=2 and hs[0].get('fault')=='socket' and hs[1].get('fault')=='delay':
            if len(hs[0].get('support',[]))<=1 and len(hs[1].get('support',[]))>=2:
                chosen=hs[1]
        # When memory and CPU are both weak single gauges, prefer a supported
        # multi-gauge delay candidate.
        if len(hs)>=3 and [h.get('fault') for h in hs[:3]]==['mem','cpu','delay']:
            if len(hs[2].get('support',[]))>=2 and len(hs[0].get('support',[]))<=1 and len(hs[1].get('support',[]))<=1:
                chosen=hs[2]
    if chosen is None:
        # no local enriched match, keep the original prediction and packet
        out=base_after
    else:
        out=validate_choice(p,SinglePassChoice(hypothesis_id=chosen['id'],decision='candidate',reason='evidence-weighted service-local mechanism arbitration'))
        out.update(model_calls=base_after.get('model_calls',2),new_model_calls=base_after.get('new_model_calls',2),usage=base_after.get('usage',{}),postprocess_policy='evidence_tiebreak_v1',source_proposal=base_after.get('proposal'))
        out['report']=render_report(out)
        if out.get('proposal',{}).get('fault') != base_after.get('proposal',{}).get('fault'):
            changed.append((cid,base_after.get('proposal',{}).get('fault'),out.get('proposal',{}).get('fault')))
    (TARGET/f'after-{cid}.json').write_text(json.dumps(out,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
# update run metadata and complete hashes
run=read_json(TARGET/'run.json')
run['previous_run']=str(BASE)
run['previous_run_sha256']=file_sha(BASE/'run.json')
run['protocol']['revision']='guarded-evidence-tiebreak-v1'
run['protocol']['mechanism_policy']='trace-backed loss over single tail; multi-gauge delay over isolated socket/mem/cpu'
run['packet_sha256']={cid:file_sha(TARGET/f'{cid}-packet.json') for cid in CASES}
run['run_sha256']=digest({k:v for k,v in run.items() if k!='run_sha256'})
(TARGET/'run.json').write_text(json.dumps(run,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
comp={'run_sha256':run['run_sha256'],'results':{cid:file_sha(TARGET/f'after-{cid}.json') for cid in CASES}}
(TARGET/'complete.json').write_text(json.dumps(comp,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
print(TARGET)
print('changed',changed)
