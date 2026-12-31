const test=require('node:test');
const assert=require('node:assert/strict');
const {setImmediate: tick}=require('node:timers/promises');
const {parseReport,mount}=require('../static/capacity.js');

const stats=(requests)=>({
    requests,successes:requests,errors:0,limited:0,timeouts:0,error_pct:0,
    p50_ms:6.3,p95_ms:21,p99_ms:40,
});
function fixture(readonly=false) {
    const paths=readonly?['workspace','jobs']:['firing','duplicate','workspace','detail','resolved'];
    const stage={
        rate:2,planned:20,started:20,completed:20,dropped:0,unissued:0,
        aborted:null,rps:paths.length*2,cycles_per_second:2,elapsed_s:10,cpu_seconds:1.03,peak_in_flight:2,
        failures:[],routes:Object.fromEntries(paths.map(k=>[k,stats(20)])),...stats(paths.length*20),
        audit:readonly?{valid:true,read_only:true}:{jobs:20,notifications:40,resolved:20,pending:20,valid:true},
        passed:true,reasons:[]
    };
    return {schema_version:1,mode:readonly?'preproduction_readonly':'asgi_postgres',
        run_id:'a'.repeat(32),created_at:'2026-12-29T01:02:03.000Z',
        plan:{rates:[2],seconds:10,workers:2,warmup:0,p95_ms:500,timeout_ms:3000,min_cycles:10,max_error_pct:1},
        environment:{system:'Windows',python:'3.13.1',cpu_count:4},stages:[stage],warmup:null,
        passed:true,highest_passed_rate:2,cleanup_verified:true,stop_reason:null,comparison:null};
}
function stringify(data) {return JSON.stringify(data);}
function file(text){return {name:'data.json',size:text.length,text:async()=>text};}

test('capacity observer accepts the three modes and stopped runs',()=>{
    for(const mode of ['asgi_postgres','asgi_business_source','preproduction_readonly']){
        const report=fixture(mode==='preproduction_readonly');
        report.mode=mode;
        assert.equal(parseReport(stringify(report)).stages.length,1);
        Object.assign(report,{passed:false,stop_reason:'child_interrupted_verify_isolation',
            highest_passed_rate:null,cleanup_verified:false,stages:[]});
        assert.equal(parseReport(stringify(report)).stages.length,0);
    }
});

test('capacity observer never promotes malformed or over-budget data into passed results',()=>{
    for(const mutate of [
        d=>d.mode='unknown',
        d=>d.mode=['asgi_business_source'],
        d=>d.mode='constructor',
        d=>d.created_at='not a date',
        d=>d.cleanup_verified=false,
        d=>d.schema_version=2,
        d=>d.plan.rates=[2,4],
        d=>d.plan.seconds=20,
        d=>d.plan.min_cycles=21,
        d=>d.highest_passed_rate=4,
        d=>d.stages[0].routes.workspace.p99_ms=2,
        d=>d.stages[0].routes.jobs={},
        d=>d.stages[0].limited=-1,
        d=>d.stages[0].peak_in_flight='many',
        d=>d.stages[0].audit.notifications=20,
        d=>d.stages[0].audit.valid=false,
        d=>d.stages[0].audit.read_only=true,
        d=>d.stages[0].errors=5,
        d=>d.stages[0].failures=[{route:'constructor',code:'missing'}],
        d=>d.plan.p95_ms=20,
        d=>d.comparison={comparable:true,baseline_id:'b'.repeat(32),stages:[]}
    ]){
        const report=fixture();
        mutate(report);
        assert.throws(()=>parseReport(stringify(report)),String(mutate));
    }
    assert.throws(()=>parseReport('null'));
    assert.throws(()=>parseReport(' '.repeat(1048577)));
});

test('capacity warm-up samples are independent of measured latency gates',()=>{
    const report=fixture();
    report.plan.warmup=10;
    report.warmup=structuredClone(report.stages[0]);
    Object.assign(report.warmup.routes.firing,{p95_ms:1000,p99_ms:1200});
    assert.equal(parseReport(stringify(report)).passed,true);
    report.warmup=null;
    assert.throws(()=>parseReport(stringify(report)));
});

class Element {
    constructor(tag){
        this.tag=tag;this.children=[];this.textContent='';
        this.classList={add(){},remove(){}};
    }
    append(...items){ this.children.push(...items); }
    replaceChildren(...items){this.children=items;}
    setAttribute(key,value){this[key]=value;}
    flatten(){return [this,...this.children.flatMap(c=>c instanceof Element?c.flatten():[])];}
    text(){return this.textContent+this.children.map(c=>c instanceof Element?c.text():String(c)).join(' ');}
    set innerHTML(value){assert.fail('No uploaded content may enter an HTML sink');}
}

function page(t){
    const previous=global.document;
    global.document={createElement:tag=>new Element(tag)};
    const root=new Element('main');
    const cleanup=mount(root,{api:()=>assert.fail('No API access')});
    t.after(()=>{cleanup();global.document=previous;});
    const input=root.flatten().find(el=>el.tag==='input');
    const drop=(...files)=>root.ondrop({preventDefault(){},dataTransfer:{files}});
    return {root,input,drop,cleanup};
}

test('capacity viewer separates local receivers, replay commands and read-only reports',async t=>{
    const {root,drop}=page(t);
    assert.match(root.text(),/run --business-source --confirm oncall_capacity/);
    const business={...fixture(),mode:'asgi_business_source'};
    drop(file(stringify(business)));
    await tick();
    assert.match(root.text(),/本机隔离 · 业务来源 · 分档结果/);
    assert.match(root.text(),/持久化核对通过/);
    const commands=root.flatten().filter(el=>el.tag==='code').map(el=>el.text());
    assert.equal(commands.length,2);
    for(const command of commands) assert.match(command,/run --business-source --confirm oncall_capacity --rates 2 /);
    assert.match(commands[1],/--baseline ..\/business-capacity.json --out ..\/business-compare.json/);
    drop(file(stringify(fixture())));
    await tick();
    assert.match(root.text(),/本机隔离 · 原 Webhook · 分档结果/);
    assert.doesNotMatch(root.text(),/--business-source/);
    drop(file(stringify(fixture(true))));
    await tick();
    assert.match(root.text(),/预生产只读 · 分档结果/);
    assert.doesNotMatch(root.text(),/--confirm/);
    for(const other of [fixture(true),fixture()]){
        other.mode='asgi_business_source';
        other.stages[0].audit.notifications=13;
        assert.throws(()=>parseReport(stringify(other)));
    }
});

test('capacity viewer renders route checks and baseline deltas, then clears local data',async t=>{
    const {root,input}=page(t);
    assert.match(root.text(),/--confirm oncall_capacity/);
    const report=fixture();
    report.comparison={comparable:true,baseline_id:'b'.repeat(32),stages:[
        {rate:2,rps_delta:1,p95_ms_delta:-7,error_pct_delta:0}
    ]};
    report.environment.system='<script>untrusted</script>';
    input.files=[file(stringify(report))];
    input.onchange();
    await tick();
    assert.match(root.text(),/持久化核对通过/);
    assert.match(root.text(),/P95 -7 ms/);
    assert.match(root.text(),/--rates 2 --seconds 10 --workers 2 --warmup 0 --min-cycles 10/);
    assert.doesNotMatch(root.text(),/untrusted/);
    assert.ok(root.flatten().some(el=>el.tag==='progress'));
    root.flatten().find(el=>el.tag==='button' && el.text()==='清除').onclick();
    assert.doesNotMatch(root.text(),/已测档位/);
});

test('capacity viewer rejects oversized files, keeps the newest selection and guards unmount',async t=>{
    const {root,drop,cleanup}=page(t);
    drop({name:'data.json',size:1048577,text(){assert.fail('must not read');}});
    assert.match(root.text(),/未载入/);
    let resolve;
    const slow={...file('delayed'),text:()=>new Promise(r=>{resolve=r;})};
    drop(slow);
    drop(file(stringify(fixture(true))));
    await tick();
    resolve(stringify(fixture()));
    await tick();
    assert.match(root.text(),/只读请求核对通过/);
    assert.doesNotMatch(root.text(),/持久化核对通过/);
    drop(file('{'));
    await tick();
    assert.match(root.text(),/仍显示上一份报告/);
    drop(slow);cleanup();resolve(stringify(fixture()));
    await tick();
    assert.equal(root.text(),'');
});

test('stopped reports display actionable reasons without echoing arbitrary input',async t=>{
    const {root,drop}=page(t);
    const data=fixture();
    data.stop_reason='stage:route_p95';data.passed=false;data.highest_passed_rate=null;
    data.stages[0].passed=false;
    data.stages[0].reasons=['route_p95','<script>unsafe</script>'];
    data.cleanup_verified=false;
    drop(file(stringify(data)));
    await tick();
    assert.match(root.text(),/接口 P95 超限/);
    assert.match(root.text(),/清理完成/);
    assert.doesNotMatch(root.text(),/unsafe/);
});

function fleetFixture(remote=false){
    const d={schema:'oncall.fleet.report.v1',mode:remote?'staging_nodes':'loopback_processes',
        run_id:'e'.repeat(32),created_at:'2026-12-29T01:02:03.000Z',finished_at:'2026-12-29T01:03:03.000Z',
        plan:{rate:2,seconds:10,workers:2,warmup:0,p95_ms:500,timeout_ms:3000,minimum:10,withdraw:1},
        environment:remote?{release:'v1',profile_digest:'8'.repeat(64),target_count:2}:{postgres_major:16},
        topology:[1,2].map(i=>({slot:'api-0'+i,zone:remote?'zone-0'+i:'local'})),
        passed:true,cleanup_verified:remote?null:true,stop_reason:null,comparison:null};
    if(!remote)Object.assign(d,{process_stopped:true,instance_replaced:true,distinct_processes:2,restart_ms:150});
    const names=remote?['workspace','jobs']:['firing','duplicate','workspace','detail','resolved','verify'];
    const partition=n=>({started:n,completed:n,...stats(n*names.length),rps:n*names.length/10,
        routes:Object.fromEntries(names.map(k=>[k,stats(n)]))});
    d.phases=['steady','withdrawn','recovered'].map(name=>{
        const active=d.topology.slice(name==='withdrawn'?1:0);
        return {...partition(20),name,planned:20,anchor_nodes:active.length,scheduler_drops:0,concurrency_drops:0,
            unissued:0,elapsed_s:10,max_lag_ms:22,peak_in_flight:1,aborted:null,failure:null,
            audit:remote?{valid:true,anchor_checked:20}:{valid:true,jobs:20,pending:20,critical:4,resolved:20,notifications:40},
            nodes:active.map(n=>({slot:n.slot,...partition(20/active.length)})),passed:true,reasons:[]};
    });
    return d;
}

test('fleet viewer derives all active slots and recomputes per-node and per-route limits',async t=>{
    const {root,drop}=page(t);
    for(const remote of [true,false]){
        const data=fleetFixture(remote);
        drop(file(stringify(data)));await tick();
        assert.match(root.text(),remote?/跨节点 · 预生产只读/:/本机多进程/);
        assert.match(root.text(),/摘流承载/);
        assert.match(root.text(),/恢复分流/);
        for(const change of [
            x=>x.plan.withdraw=2, x=>x.plan.minimum=11, x=>x.phases[2].anchor_nodes=1,
            x=>x.phases[0].nodes[0].routes.workspace.p95_ms=501,x=>x.phases[1].nodes.pop(),
            x=>x.phases[0].nodes[0].routes.workspace.p99_ms=1, x=>x.phases[0].rps=24000,
            x=>x.phases[2].nodes[0].slot='constructor',x=>x.phases[1].audit.valid=false,
            x=>x.phases[1].unissued=7,x=>x.phases.pop(),x=>x.topology[1].slot='api-01',
            x=>x.phases[1].aborted='timeout',x=>x.comparison={comparable:true,phases:[]},
            x=>remote?x.topology[1].zone=x.topology[0].zone:x.instance_replaced=false,
            x=>remote?x.environment.profile_digest='':x.cleanup_verified=false,
            x=>remote?x.phases[0].audit.anchor_checked=17:x.phases[0].audit.pending=17
        ]){
            const bad=structuredClone(data);change(bad);
            assert.throws(()=>parseReport(stringify(bad)),String(change));
        }
        data.phases=[];data.stop_reason='private gateway details';data.passed=false;
        drop(file(stringify(data)));await tick();
        assert.match(root.text(),/本轮未通过/);
        assert.doesNotMatch(root.text(),/private gateway/);
    }
});

test('cycle latency and the first refused arrival are bounded and distinct from failed requests',async t=>{
    const {root,drop}=page(t);
    const data=fleetFixture(true);
    Object.assign(data.phases[0],{cycle_p95_ms:150,cycle_max_ms:990,first_drop:null});
    drop(file(stringify(data)));await tick();
    assert.match(root.text(),/完整周期 P95 150 ms/);
    data.passed=false;data.stop_reason='steady:load_not_sustained';
    data.phases.length=1;
    const s=data.phases[0];
    s.passed=false;s.reasons=['load_not_sustained'];s.concurrency_drops=1;s.completed--;s.started--;
    s.nodes[0].completed--;s.nodes[0].started--;s.peak_in_flight=2;
    s.first_drop={index:13,kind:'concurrency',in_flight:2,requests:[
        {slot:'api-01',route:'jobs',waiting_ms:620},{slot:'api-02',route:'workspace',waiting_ms:120}
    ]};
    drop(file(stringify(data)));await tick();
    assert.match(root.text(),/第 14 个计划周期首次因并发已满跳过/);
    assert.match(root.text(),/api-01 任务列表 620 ms/);
    for(const change of [v=>v.cycle_max_ms=100,v=>v.first_drop.requests[0].route='unknown',
        v=>v.first_drop.kind='scheduler',v=>v.first_drop.in_flight=4,v=>v.first_drop.index=20]){
        const copy=structuredClone(data);change(copy.phases[0]);
        assert.throws(()=>parseReport(stringify(copy)),String(change));
    }
});

test('isolated containers require measured network isolation, TLS, one cycle and completed cleanup',async t=>{
    const {root,drop}=page(t);
    const d={...fleetFixture(true),mode:'isolated_containers',step:'complete',cleanup_verified:true,
        environment:{internal_network:true,network_namespaces:2,release:'docker-local-v1',tls_verified:true,model:'metric_fixture'},
        cycle:{environment:'staging',checkout_status:[200,503,200],scrapes:[1,0,1],excluded_as_exercise:true,
            jobs:1,attempts:1,published:1,completed:1,resolved:1,verified:1,failure_to_complete_ms:4049,recovery_ms:501}};
    for(const n of d.topology)n.zone='local';
    drop(file(stringify(d)));await tick();
    assert.match(root.text(),/本机隔离容器/);
    assert.match(root.text(),/200 → 503 → 200/);
    assert.match(root.text(),/已排除演练样本/);
    for(const change of [
        v=>v.step='routing',v=>v.cleanup_verified=false,v=>v.environment.network_namespaces=1,
        v=>v.environment.tls_verified=false,v=>v.environment.internal_network=false,v=>v.topology[0].zone='zone-01',
        v=>v.cycle.scrapes=[1,1,1],v=>v.cycle.excluded_as_exercise=false,v=>v.cycle.attempts=2,
        v=>v.cycle.published=0,v=>v.cycle.completed=true,v=>v.cycle.recovery_ms=-1,v=>v.cycle.environment='production',
        v=>v.phases[0].nodes[0].routes.jobs.p95_ms=700,v=>v.phases[1].audit.anchor_checked=0
    ]){
        const invalid=structuredClone(d);change(invalid);
        assert.throws(()=>parseReport(stringify(invalid)),String(change));
    }
    d.passed=false;d.stop_reason='cleanup';d.cycle.resolved=0;d.cleanup_verified=false;
    drop(file(stringify(d)));await tick();
    assert.match(root.text(),/本轮未通过/);
    assert.doesNotMatch(root.text(),/已恢复并复盘/);
});

test('ingress reports must demonstrate a paired recovery and prior scrape transition',async t=>{
    const {root,drop}=page(t);
    const d={...fleetFixture(),mode:'loopback_ingress',plan:{},phases:[],step:'complete',
        receiver:{environment:'staging'},to_firing_ms:4920,to_resolved_ms:1410,
        audit:{jobs:1,resolved:1,pending:1,notifications:1,matching_job:true,scrapes:[1,0,1],valid:true}};
    drop(file(stringify(d)));await tick();
    assert.match(root.text(),/采集 1 → 0 → 1/);
    for(const edit of [{jobs:2},{pending:0},{scrapes:[1,1,1]},{matching_job:false},{resolved:0}]){
        assert.throws(()=>parseReport(stringify({...d,audit:{...d.audit,...edit}})));
    }
});
