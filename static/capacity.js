/* Local report viewer. The page never contacts a test target or sends the selected file. */
(() => {
    'use strict';
    const MAX_BYTES = 1048576;
    const modes = {
        asgi_postgres:'本机隔离 · 原 Webhook',
        asgi_business_source:'本机隔离 · 业务来源',
        preproduction_readonly:'预生产只读'
    };
    const readRoutes = {workspace:'工作台', jobs:'任务列表'};
    const fleets={loopback_processes:'本机多进程',staging_nodes:'跨节点 · 预生产只读',loopback_ingress:'本机告警联调',isolated_containers:'本机隔离容器'};
    const phases={warmup:'预热',steady:'正常分流',withdrawn:'摘流承载',recovered:'恢复分流'};
    const routes = {
        firing:'新告警', duplicate:'重复投递', workspace:'工作台', detail:'任务详情', resolved:'恢复通知'
    };
    const reasons = {
        load_not_sustained:'未维持计划速率', insufficient_cycles:'完成周期不足', audit_mismatch:'持久化核对未通过',
        error_budget:'请求错误率超限或无请求', route_p95:'接口 P95 超限或缺测', safety_stop:'触发保护停止',
        http_401:'认证失败', http_403:'未获授权', http_429:'请求限流', timeout:'请求超时',
        contract_mismatch:'响应格式或状态异常', transport_error:'传输异常', excess_failures:'请求错误过多',
        backpressure:'并发饱和或调度滞后', database_busy_or_not_isolated:'专用库忙或未隔离',
        database_not_empty:'专用库内已有业务数据', unmigrated_database:'专用库尚未迁移',
        cleanup_scope_invalid:'清理范围未通过校验', cleanup_incomplete:'未确认清理完成',
        child_interrupted_verify_isolation:'进程中断，请核查隔离库', unexpected_search_path:'数据库搜索路径不符',
        outside_window:'测试窗口未开始或剩余时间不足', identity_mismatch:'实例或版本不符', anchor_mismatch:'控制任务不一致',
        request_failed:'请求异常',invalid_response:'响应不符合约定',read_size:'响应过大',gateway_mismatch:'网关标识不匹配',
        resolution_mismatch:'跨实例恢复核对失败',config_rejected:'监控程序拒绝配置',monitor_start:'监控程序启动失败',
        cleanup:'隔离库清理未确认',stop_not_verified:'未能确认进程退出',instance_start:'实例启动失败',
        inconsistent_measurements:'实测数据不一致',child_interrupted:'演练进程中断',unexpected_encoding:'响应编码异常'
    };
    // Only validated numbers may enter a copied command. Never read shell
    // fragments, credentials, hosts or paths from the selected file.
    function commandFor(plan,business) {
        const command = 'python -m oncall_ops.capacity run '+(business?'--business-source ':'')+'--confirm oncall_capacity';
        if(!plan) return command+' --rates 2,5,10 --seconds 10 --workers 8 --warmup 2';
        return command+' --rates '+plan.rates.join(',')+' --seconds '+plan.seconds+
            ' --workers '+plan.workers+' --warmup '+plan.warmup+' --min-cycles '+plan.min_cycles+
            ' --timeout-ms '+plan.timeout_ms+' --p95-ms '+plan.p95_ms+' --max-error-pct '+plan.max_error_pct;
    }
    const check = valid => { if (!valid) throw new Error('invalid-report'); };
    const count = (v,low=0,high=1e9) => Number.isSafeInteger(v) && v>=low && v<=high;
    const number = (v,low=0,high=1e9) => Number.isFinite(v) && v>=low && v<=high;
    const id = value => typeof value==='string' && /^[a-f0-9]{32}$/.test(value);
    const reason = code => {
        const name = String(code||'').replace(/^(stage|warmup|steady|withdrawn|recovered):/,'');
        if(/^api-0[1-8]:(sample|p95)$/.test(name))return name.slice(0,6)+(name.endsWith('p95')?' 接口 P95 超限':' 周期不足');
        return Object.hasOwn(reasons,name) ? reasons[name] : /^http_[45]\d\d$/.test(name) ? 'HTTP '+name.slice(5) : '运行中断，请核查测试环境';
    };
    function validateStats(value) {
        for (const name of ['requests','successes','errors','timeouts','limited']) check(count(value[name]));
        check(value.successes+value.errors===value.requests && value.timeouts+value.limited<=value.errors);
        const times=[value.p50_ms,value.p95_ms,value.p99_ms];
        if (value.requests) {
            check(number(value.error_pct,0,100) && Math.abs(value.error_pct-100*value.errors/value.requests)<0.000051);
            check(times.every(v=>number(v)) && times[0]<=times[1] && times[1]<=times[2]);
        } else check(value.error_pct===null && times.every(v=>v===null));
    }
    function validateStage(stage,plan,rate,readonly,warmup=false) {
        const names=readonly?readRoutes:routes;
        validateStats(stage);
        check(stage.rate===rate && stage.planned===rate*(warmup?plan.warmup:plan.seconds));
        for(const k of ['started','dropped','completed','unissued','peak_in_flight']) check(count(stage[k]));
        for(const k of ['elapsed_s','cpu_seconds','rps','cycles_per_second']) check(number(stage[k]));
        check(stage.started+stage.dropped+stage.unissued===stage.planned && stage.completed<=stage.started);
        check(Array.isArray(stage.failures) && stage.failures.length<=10);
        for (const f of stage.failures) check(typeof f.route==='string' && Object.hasOwn(names,f.route) && typeof f.code==='string');
        check(stage.aborted===null || typeof stage.aborted==='string');
        check(Object.keys(names).length===Object.keys(stage.routes).length);
        const entries=Object.keys(names).map(name=>stage.routes[name]);
        entries.forEach(validateStats);
        for(const key of ['requests','errors','timeouts','limited']) check(entries.reduce((n,r)=>n+r[key],0)===stage[key]);
        const a=stage.audit;
        check(typeof a.valid==='boolean');
        if(readonly) check(a.read_only===true && a.valid===(stage.started===stage.completed));
        else {
            check(a.read_only!==true);
            for(const k of ['jobs','notifications','resolved','pending']) check(a[k]===null || count(a[k]));
            if(a.valid) check(a.jobs===stage.started && a.jobs===stage.completed && a.pending===a.jobs &&
                              a.resolved===a.jobs && a.notifications===2*a.jobs);
        }
        check(Array.isArray(stage.reasons) && stage.reasons.length<=12 && stage.reasons.every(r=>typeof r==='string'));
        check(typeof stage.passed==='boolean' && stage.passed===(stage.reasons.length===0));
        if(stage.passed) check(!stage.aborted && a.valid && stage.completed===stage.planned &&
            stage.completed>=(warmup?1:plan.min_cycles) && stage.errors*100<=plan.max_error_pct*stage.requests &&
            entries.every(r=>r.requests===stage.completed && r.p95_ms!==null && (warmup || r.p95_ms<=plan.p95_ms)));
    }
    function validateFleetMetrics(x,names) {
        validateStats(x);
        check(number(x.rps) && x.routes && !Array.isArray(x.routes));
        for(const [k,r] of Object.entries(x.routes)){
            check(Object.hasOwn(names,k));
            validateStats(r);
        }
        for(const key of ['requests','errors','limited','timeouts']){
            check(Object.values(x.routes).reduce((a,v)=>a+v[key],0)===x[key]);
        }
    }
    function validateFleetPhase(s,p,active,remote) {
        const warm=s.name==='warmup', seconds=warm?p.warmup:p.seconds;
        const names=remote?readRoutes:{...routes,verify:'恢复核对'};
        check(s.planned===seconds*p.rate && s.anchor_nodes===active.length);
        check(Array.isArray(s.nodes) && s.nodes.length===active.length && typeof s.passed==='boolean');
        check(typeof s.audit.valid==='boolean' && (s.aborted===null || typeof s.aborted==='string'));
        for(const k of ['started','completed','scheduler_drops','concurrency_drops','unissued'])check(count(s[k]));
        check(s.started+s.scheduler_drops+s.concurrency_drops+s.unissued===s.planned && s.completed<=s.started);
        check(number(s.elapsed_s) && number(s.max_lag_ms) && count(s.peak_in_flight,0,p.workers));
        if('cycle_max_ms' in s || 'cycle_p95_ms' in s){
            check(s.completed?number(s.cycle_p95_ms) && number(s.cycle_max_ms,s.cycle_p95_ms,s.elapsed_s*1000+.1):
                s.cycle_max_ms===null && s.cycle_p95_ms===null);
        }
        if('first_drop' in s){
            const e=s.first_drop;
            if(e===null) check(!s.scheduler_drops && !s.concurrency_drops);
            else {
                check(count(e.index,0,s.planned-1) && count(e.in_flight,0,s.peak_in_flight));
                check(e.kind==='concurrency'?e.in_flight===p.workers && s.concurrency_drops>0:e.kind==='scheduler' && s.scheduler_drops>0);
                check(Array.isArray(e.requests) && e.requests.length<=e.in_flight);
                for(const r of e.requests) check(active.includes(r.slot) && Object.hasOwn(names,r.route) &&
                    typeof r.route==='string' && number(r.waiting_ms,0,s.elapsed_s*1000+.1));
            }
        }
        check(Array.isArray(s.reasons) && s.reasons.length<=20 && s.reasons.every(k=>typeof k==='string'));
        check(s.passed===(s.reasons.length===0));
        validateFleetMetrics(s,names);
        const validateRps=x=>check(Math.abs(x.rps*s.elapsed_s-x.requests)<=s.elapsed_s*.0006+x.rps*.00006+.000001);
        s.nodes.forEach((node,i)=>{
            check(node.slot===active[i] && count(node.started) && count(node.completed,0,node.started));
            validateFleetMetrics(node,names);
            if(!s.passed)return;
            validateRps(node);
            const expected=j=>Math.floor((s.planned+active.length-1-j)/active.length);
            const own=expected(i),peer=expected((i+active.length-1)%active.length);
            check(node.started===own && node.completed===own && (warm||own>=p.minimum));
            for(const k of Object.keys(names)){
                const n=['workspace','firing','resolved'].includes(k)?own:peer;
                const r=node.routes[k];
                check(n===0?!r:r?.requests===n && (warm||r.p95_ms<=p.p95_ms));
            }
        });
        for(const key of ['requests','started','completed','errors','timeouts','limited']){
            check(s.nodes.reduce((n,item)=>n+item[key],0)===s[key]);
        }
        for(const k of Object.keys(names)){
            const r=s.routes[k];
            if(s.passed)check(r?.requests===s.planned);
            check(s.nodes.reduce((n,item)=>n+(item.routes[k]?.requests||0),0)===(r?.requests||0));
        }
        if(s.passed){
            validateRps(s);
            check(s.elapsed_s>=seconds-.01 && s.elapsed_s<=seconds+120 && s.max_lag_ms<=1000/p.rate+.001);
            check(s.completed===s.planned && s.peak_in_flight>=1 && s.errors===0 && s.aborted===null && s.failure===null);
            const a=s.audit;
            check(a.valid && (remote?a.anchor_checked===s.completed:
                a.jobs===s.completed && a.resolved===a.jobs && a.notifications===2*a.jobs && a.pending===a.jobs && a.critical===Math.ceil(a.jobs/5)));
        }
    }
    function completedContainerCycle(d) {
        const e=d.environment,c=d.cycle;
        return e.internal_network===true && e.network_namespaces===2 && e.tls_verified===true &&
            e.model==='metric_fixture' && e.release==='docker-local-v1' && c?.environment==='staging' &&
            c.excluded_as_exercise===true && JSON.stringify(c.scrapes)==='[1,0,1]' &&
            JSON.stringify(c.checkout_status)==='[200,503,200]' && number(c.failure_to_complete_ms,0,300000) &&
            number(c.recovery_ms,0,300000) && ['jobs','published','completed','resolved','verified','attempts'].every(k=>c[k]===1);
    }
    function validateFleet(d) {
        check(typeof d.mode==='string' && Object.hasOwn(fleets,d.mode) && id(d.run_id));
        const remote=d.mode==='staging_nodes', ingress=d.mode==='loopback_ingress', docker=d.mode==='isolated_containers', reads=remote||docker;
        const t=d.topology,p=d.plan;
        check(Array.isArray(t) && count(t.length,2,remote?8:(ingress||docker)?2:4));
        const slots=t.map((n,i)=>{
            check(n.slot==='api-0'+(i+1) && (remote?typeof n.zone==='string' && /^zone-0[1-8]$/.test(n.zone):n.zone==='local'));
            return n.slot;
        });
        check(typeof d.passed==='boolean' && (d.passed?d.stop_reason===null:typeof d.stop_reason==='string'));
        check(typeof d.created_at==='string' && typeof d.finished_at==='string' && Date.parse(d.created_at)<=Date.parse(d.finished_at));
        check(remote?d.cleanup_verified===null:typeof d.cleanup_verified==='boolean');
        check(Array.isArray(d.phases) && d.environment && typeof d.environment==='object');
        if(remote)check(new Set(t.map(n=>n.zone)).size>=2);
        if(d.passed){
            if(remote)check(d.environment.target_count===t.length && /^[a-z0-9-]{1,40}$/.test(d.environment.release) &&
                typeof d.environment.profile_digest==='string' && /^[0-9a-f]{64}$/.test(d.environment.profile_digest));
            else if(docker){
                check(d.cleanup_verified && d.step==='complete' && d.comparison===null && completedContainerCycle(d));
            }
            else check(d.cleanup_verified && d.distinct_processes===t.length && count(d.environment.postgres_major,1,100));
        }
        if(ingress){
            check(!d.phases.length && !Object.keys(p).length && d.comparison===null);
            const a=d.audit;
            if(d.passed)check(d.step==='complete' && d.receiver.environment==='staging' && a.valid===true &&
                a.jobs===1 && a.pending===1 && a.resolved===1 && count(a.notifications,1) && a.matching_job===true &&
                JSON.stringify(a.scrapes)==='[1,0,1]' && number(d.to_firing_ms) && number(d.to_resolved_ms));
            return d;
        }
        check(count(p.rate,1,reads?5:100) && count(p.seconds,2,reads?40:180) && count(p.warmup,0,15));
        check(count(p.timeout_ms,100,reads?5000:10000) && count(p.p95_ms,1,p.timeout_ms) && count(p.workers,1,reads?4:32));
        check(count(p.withdraw,1,t.length) && count(p.minimum,5,5000) && p.seconds*p.rate>=p.minimum*t.length);
        const budget=p.seconds*3+p.warmup;
        check(budget<=(reads?120:555) && budget*p.rate<=10000);
        const order=Object.keys(phases).slice(p.warmup?0:1);
        check(d.phases.length<=order.length);
        d.phases.forEach((s,i)=>{
            check(s.name===order[i] && (!i||d.phases[i-1].passed));
            validateFleetPhase(s,p,slots.filter((_,j)=>s.name!=='withdrawn'||j+1!==p.withdraw),reads);
        });
        if(d.passed){
            check(d.phases.length===order.length && d.phases.every(s=>s.passed));
            if(!reads)check(d.process_stopped===true && d.instance_replaced===true && number(d.restart_ms,.001,90000));
        }
        const cmp=d.comparison;
        if(cmp!==null){
            check(typeof cmp.comparable==='boolean');
            if(cmp.comparable){
                check(id(cmp.baseline_id) && cmp.baseline_id!==d.run_id && Array.isArray(cmp.phases) && cmp.phases.length===d.phases.length);
                cmp.phases.forEach((diff,i)=>check(diff.name===d.phases[i].name && number(diff.rps_delta,-1e9) &&
                    (diff.p95_ms_delta===null||number(diff.p95_ms_delta,-1e9)) && count(diff.completed_delta,-10000,0)));
            }
        }
        return d;
    }
    function parseReport(raw) {
        check(typeof raw==='string' && raw.length<=MAX_BYTES);
        const data=JSON.parse(raw);
        if(data.schema==='oncall.fleet.report.v1')return validateFleet(data);
        const readonly=data.mode==='preproduction_readonly';
        check(data.schema_version===1 && typeof data.mode==='string' && Object.hasOwn(modes,data.mode) && id(data.run_id));
        check(typeof data.created_at==='string' && Number.isFinite(Date.parse(data.created_at)));
        check(typeof data.passed==='boolean' && typeof data.cleanup_verified==='boolean');
        check(data.stop_reason===null || typeof data.stop_reason==='string');
        const p=data.plan;
        check(Array.isArray(p.rates) && count(p.rates.length,1,10) &&
              p.rates.every((r,i)=>count(r,1,200) && (!i || r>p.rates[i-1])));
        check(count(p.seconds,1,300) && count(p.warmup,0,30) && count(p.workers,1,64) && count(p.timeout_ms,100,10000));
        check(count(p.p95_ms,1,p.timeout_ms) && number(p.max_error_pct,0,10) && count(p.min_cycles,1,20000));
        check(p.rates.reduce((a,b)=>a+b,0)*p.seconds+p.rates[0]*p.warmup<=20000);
        check(p.seconds*p.rates.length+p.warmup<=(readonly?120:900));
        if(readonly) check(p.rates.at(-1)<=5 && p.workers<=4 && p.timeout_ms<=5000);
        check(Array.isArray(data.stages) && data.stages.length<=p.rates.length);
        if(data.warmup) {
            check(p.warmup>0);
            validateStage(data.warmup,p,p.rates[0],readonly,true);
        }
        if(data.stages.length && p.warmup) check(data.warmup?.passed===true);
        data.stages.forEach((s,i)=>{
            check(!i || data.stages[i-1].passed);
            validateStage(s,p,p.rates[i],readonly);
        });
        check(data.highest_passed_rate===(data.stages.filter(s=>s.passed).at(-1)?.rate??null));
        if(data.passed) check(data.cleanup_verified && !data.stop_reason && data.stages.length===p.rates.length &&
                             data.stages.every(s=>s.passed));
        const diff=data.comparison;
        if(diff!=null) {
            check(typeof diff.comparable==='boolean' && Array.isArray(diff.stages));
            if(diff.comparable) {
                check(id(diff.baseline_id) && diff.stages.length===data.stages.length);
                diff.stages.forEach((d,i)=>{
                    check(d.rate===data.stages[i].rate);
                    for (const k of ['rps_delta','p95_ms_delta','error_pct_delta']) check(d[k]===null || number(d[k],-1e9));
                });
            }
        }
        return data;
    }

    function el(tag,cls,...items) {
        const item=document.createElement(tag);
        if(cls) item.className=cls;
        item.append(...items.filter(x=>x!=null));
        return item;
    }
    const box=(cls,...children)=>el('div',cls,...children);
    const row=(...children)=>box('op-row',...children);
    const note=text=>el('p','op-note',text);
    const h=text=>el('h2','',text);
    const fmt=(v,suffix='')=>Number.isFinite(v)?v.toLocaleString('zh-CN',{maximumFractionDigits:4})+suffix:'—';
    const signed=(n,suffix)=>Number.isFinite(n)?(n>0?'+':'')+fmt(n,suffix):'—';
    const badge=(text,ok)=>el('span',ok?'cp-pass':'cp-fail',text);
    const btn=(text,action,cls='oc-secondary')=>{
        const button=el('button',cls,text);
        button.type='button';button.onclick=action;return button;
    };
    function cliCard(plan,mode) {
        const card=box('op-card cp-guide',h('在独立测试环境生成报告'));
        card.append(note('1. 创建空白专用库 oncall_capacity。将 DATABASE_URL 和 TEST_DATABASE_URL 设置为同一个本机回环地址，核对库名后执行 alembic upgrade head。'));
        function line(value) {
            const code=el('code','',value);
            const copy=btn('复制命令',async()=>{
                try {
                    await navigator.clipboard.writeText(value);
                    copy.textContent='已复制';
                } catch {
                    copy.textContent='请手动复制';
                    const selection=window.getSelection?.();
                    selection?.selectAllChildren(code);
                }
            });
            return box('cp-cli',code,copy);
        }
        card.append(note('2. 选择接收入口。每个周期依次执行新告警、重复投递、工作台查询、任务详情和恢复通知。'));
        if(!mode)card.append(el('strong','','本机多进程 · 正常、摘流与恢复'),
            line('python -m oncall_ops.fleet lab --confirm oncall_capacity --instances 3 --rate 5 --seconds 15 --workers 8 --warmup 3 --out ../fleet.json'),
            note('完整容器联调需要本机 Docker、Compose 和 uv。执行 python -m oncall_ops.sandbox --help 查看使用方法。'),
            note('真实监控联调使用 oncall_ops.fleet ingress。预生产跨节点只读使用 oncall_ops.fleet read，需事先授权节点、窗口和网关。详见 docs/fleet.md。'));
        const localModes=mode?[mode]:['asgi_postgres','asgi_business_source'];
        for (const key of localModes) {
            const business=key==='asgi_business_source';
            const command=commandFor(plan,business);
            const prefix=business?'../business-':'../';
            card.append(el('strong','',modes[key]),line(command+' --out '+prefix+'capacity.json'),
                note('首轮通过后，使用同一入口和计划复测。新报告会附带各档与基线的差值。'),
                line(command+' --baseline '+prefix+'capacity.json --out '+prefix+'compare.json'));
        }
        card.append(note('另支持预生产只读报告。需先授权专用网关、只读身份和演练标识，查看参数请运行 python -m oncall_ops.capacity read --help。'));
        return card;
    }
    function bar(value,max,caption,warning=false) {
        const p=el('progress',warning?'cp-warn':'');
        p.max=Math.max(1,max);p.value=value??0;
        p.setAttribute('aria-label',caption);
        return p;
    }
    function phase(stage,plan,maxRps,delta,open,warmup=false) {
        const details=el('details','cp-phase');
        details.open=open;
        const text=(warmup?'预热 · ':'')+stage.rate+' 周期/秒';
        const readonly=stage.audit.read_only===true;
        const names=readonly?readRoutes:routes;
        const entries=Object.entries(names).map(([key,name])=>[name,stage.routes[key]]);
        const highest=Math.max(plan.p95_ms,...entries.map(([,r])=>r.p95_ms||0));
        const throughput=box('cp-throughput',el('span','',fmt(stage.rps,' 请求/秒')),
                             bar(stage.rps,maxRps,'实测吞吐 '+fmt(stage.rps)));
        details.append(el('summary','cp-stage',el('strong','',text),throughput,
            el('span','','P95 '+fmt(stage.p95_ms,' ms')),el('span','','错误 '+fmt(stage.error_pct,'%')),
            badge(stage.passed?'通过':'未通过',stage.passed)));
        const body=box('cp-detail');
        if(!stage.passed) body.append(box('op-conflict',stage.reasons.map(reason).join(' · '),
            stage.aborted?' · '+reason(stage.aborted):''));
        if(delta) body.append(box('cp-delta','相对基线　吞吐 '+signed(delta.rps_delta,' 请求/秒')+
            '　P95 '+signed(delta.p95_ms_delta,' ms')+'　错误率 '+signed(delta.error_pct_delta,' 个百分点')));
        body.append(note('完成 '+stage.completed+' / '+stage.planned+' 个周期 · 跳过 '+stage.dropped+
            ' · 未发起 '+stage.unissued+' · 实际 '+fmt(stage.cycles_per_second,' 周期/秒')+' · 并发峰值 '+stage.peak_in_flight),
            note('请求 '+stage.requests+' · 失败 '+stage.errors+' · 限流 '+stage.limited+' · 超时 '+stage.timeouts+
                 ' · 历时 '+fmt(stage.elapsed_s,' 秒')+' · 进程 CPU '+fmt(stage.cpu_seconds,' 秒')));
        const table=box('cp-routes',box('cp-route cp-head',...['接口','请求数','P50','P95 · 毫秒','P99','错误率'].map(v=>el('span','',v))));
        const cell=(name,text,extra=null)=>box('cp-value',el('span','cp-mobile',name+' '),text,extra);
        for(const [name,r] of entries){
            const warn=!warmup && (r.p95_ms===null || r.p95_ms>plan.p95_ms);
            table.append(box('cp-route',el('b','',name),cell('请求',fmt(r.requests)),cell('P50',fmt(r.p50_ms)),
                cell('P95',el('span',warn?'cp-danger':'',fmt(r.p95_ms)),bar(r.p95_ms,highest,name+' P95',warn)),
                cell('P99',fmt(r.p99_ms)),cell('错误',fmt(r.error_pct,'%'))));
        }
        const a=stage.audit;
        body.append(table,readonly?badge(a.valid?'只读请求核对通过':'只读请求核对异常',a.valid):
            row(note('任务 '+fmt(a.jobs)+' · 通知 '+fmt(a.notifications)+' · 已恢复 '+fmt(a.resolved)+
            ' · 待投递 '+fmt(a.pending)),badge(a.valid?'持久化核对通过':'持久化核对异常',a.valid)));
        if(stage.failures.length) body.append(note('失败样本　'+stage.failures.map(f=>names[f.route]+' · '+reason(f.code)).join('，')));
        details.append(body);
        return details;
    }
    function fleetDashboard(d){
        const head=box('op-card cp-chart',row(h(fleets[d.mode]),badge(d.passed?'本轮通过':'本轮未通过',d.passed)));
        const metric=(name,value,unit)=>box('op-card op-stat',name,el('strong','',value),note(unit));
        const info=box('op-card cp-guide',h('核验范围'),note('运行编号 '+d.run_id+' · '+new Date(d.created_at).toLocaleString('zh-CN')));
        if(d.stop_reason)head.append(box('op-conflict','停止原因 · '+reason(d.stop_reason)));
        if(d.cleanup_verified===false)head.append(box('op-conflict','隔离环境清理未确认，复验前请先核查。'));
        if(d.mode==='loopback_ingress'){
            const a=d.audit;
            const summary=box('op-stats',metric('触发耗时',fmt(d.to_firing_ms),'毫秒 · 自进程退出起'),
                metric('恢复耗时',fmt(d.to_resolved_ms),'毫秒 · 自采集恢复起'),
                metric('诊断任务',fmt(a?.jobs),'同一告警周期'),metric('待投递消息',fmt(a?.pending),'未启动消费者'));
            head.append(note('隔离回环网卡 · 两个独立 API 进程 · 专用 PostgreSQL 库'),
                row(note('Prometheus 采集 → 规则触发 → Alertmanager → 业务来源 → 同一任务恢复'),badge(d.passed?'采集 1 → 0 → 1':'未完成',d.passed)));
            info.append(note('停掉被监控实例后，接收实例继续处理告警。通过要求只创建一条诊断任务和一条待发消息，并确认恢复归属。'),
                note('此次演练未启动队列消费和模型，也未向企业业务来源投递。'));
            return box('op-flow cp-dashboard',summary,head,info);
        }
        const p=d.plan,remote=d.mode==='staging_nodes',docker=d.mode==='isolated_containers',reads=remote||docker;
        if(docker){
            head.append(note('独立内网 · 两个 API 容器 · 预生产只读协议 · 同一宿主机。消费进程读取实测指标，模型使用固定测试逻辑。'));
            if(completedContainerCycle(d)){
                head.append(box('cp-delta','业务接口 200 → 503 → 200　·　故障触发至消费完成 '+fmt(d.cycle.failure_to_complete_ms,' ms')+
                    '　·　恢复 '+fmt(d.cycle.recovery_ms,' ms')),note('消息发布 1 次 · 诊断完成 1 次 · 已恢复并复盘 · 已排除演练样本。下列统计仅包括两个实例上的只读请求。'));
            }
        }
        const active=d.phases.filter(s=>s.name!=='warmup');
        const total=k=>active.reduce((n,s)=>n+s[k],0);
        const summary=box('op-stats',metric(remote?'预生产节点':docker?'API 容器':'本机进程',d.topology.length,remote?new Set(d.topology.map(n=>n.zone)).size+' 个故障域':'同一主机'),
            metric('正式请求数',fmt(total('requests')),'不含预热及身份探测'),metric('完成周期',fmt(total('completed')),'计划 '+fmt(3*p.rate*p.seconds)),
            metric('失败请求',fmt(total('errors')),'跳过 '+fmt(total('concurrency_drops')+total('scheduler_drops'))+' · 未发起 '+fmt(total('unissued'))));
        head.append(note('全局每秒 '+p.rate+' 个周期 · 正式阶段各 '+p.seconds+' 秒 · 每个实例至少 '+p.minimum+' 个周期 · 单实例每条路径 P95 ≤ '+p.p95_ms+' ms'),
            note(reads?'摘流由客户端暂停选择一个目标。没有停止节点、删除 Pod 或修改负载均衡配置。':
                '本机停掉一个 API 进程，保持全局到达率后重启。此结果无法验证异机网络、故障域或生产容量。'));
        if(d.comparison)head.append(note(d.comparison.comparable?'对照基线 '+d.comparison.baseline_id.slice(0,12)+' · 展开各阶段查看变化':'环境发生变化，已跳过比较。'));
        const peak=Math.max(...d.phases.map(s=>s.rps),1), names=reads?readRoutes:{...routes,verify:'恢复核对'};
        for(const [i,s] of d.phases.entries()){
            const entry=el('details','cp-phase');
            entry.open=s.name==='withdrawn'||!s.passed;
            const part=box('cp-detail');
            entry.append(el('summary','cp-stage',el('strong','',phases[s.name]),
                box('cp-throughput',el('span','',fmt(s.rps,' 请求/秒')),bar(s.rps,peak,phases[s.name]+' 吞吐')),
                el('span','','P95 '+fmt(s.p95_ms,' ms')),el('span','','错误 '+fmt(s.errors)),badge(s.passed?'通过':'未通过',s.passed)),part);
            if(!s.passed)part.append(box('op-conflict',s.reasons.map(reason).join(' · '),s.aborted?' · '+reason(s.aborted):''));
            const delta=d.comparison?.comparable?d.comparison.phases[i]:null;
            if(delta)part.append(box('cp-delta','本轮相对基线 · 吞吐 '+signed(delta.rps_delta,' 请求/秒')+'　P95 '+signed(delta.p95_ms_delta,' ms')+'　完成周期 '+signed(delta.completed_delta,'')));
            part.append(note('完成 '+s.completed+' / '+s.planned+' 个周期 · 请求 '+s.requests+' · 限流 '+s.limited+' · 超时 '+s.timeouts+' · 最大调度滞后 '+fmt(s.max_lag_ms,' ms')),
                note('控制任务在 '+s.anchor_nodes+' 个实例上一致 · 峰值并发 '+s.peak_in_flight+' · 调度跳过 '+s.scheduler_drops+' · 并发跳过 '+s.concurrency_drops+' · 未发起 '+s.unissued));
            if(s.cycle_max_ms!=null)part.append(note('完整周期 P95 '+fmt(s.cycle_p95_ms,' ms')+' · 最长 '+fmt(s.cycle_max_ms,' ms')));
            if(s.first_drop){
                const drop=s.first_drop,oldest=drop.requests.reduce((a,r)=>!a||r.waiting_ms>a.waiting_ms?r:a,null);
                part.append(box('op-conflict','第 '+(drop.index+1)+' 个计划周期首次因'+(drop.kind==='scheduler'?'调度滞后':'并发已满')+
                    '跳过 · 在途周期 '+drop.in_flight+(oldest?' · 当时等待最久的请求为 '+oldest.slot+' '+names[oldest.route]+' '+fmt(oldest.waiting_ms,' ms'):'')));
            }
            const table=box('cp-routes',box('cp-route cp-head',...['实例 / 接口','请求','P50','P95 · 毫秒','P99','失败'].map(t=>el('span','',t))));
            const max=Math.max(p.p95_ms,...s.nodes.flatMap(n=>Object.values(n.routes).map(r=>r.p95_ms||0)));
            const cell=(label,value,extra)=>box('cp-value',el('span','cp-mobile',label+' '),value,extra);
            for(const n of s.nodes){
                const zone=d.topology.find(v=>v.slot===n.slot).zone;
                table.append(row(el('strong','',n.slot+' · '+(remote?zone:'本机')),note('主发周期 '+n.completed+' / '+n.started+' · 请求 '+n.requests+' · P95 '+fmt(n.p95_ms,' ms'))));
                for(const [key,r] of Object.entries(n.routes)){
                    const bad=s.name!=='warmup' && r.p95_ms>p.p95_ms;
                    table.append(box('cp-route',el('b','',names[key]),cell('请求',r.requests),cell('P50',fmt(r.p50_ms)),
                        cell('P95',el('span',bad?'cp-danger':'',fmt(r.p95_ms)),bar(r.p95_ms,max,n.slot+' '+names[key]+' P95',bad)),cell('P99',fmt(r.p99_ms)),cell('失败',r.errors)));
                }
            }
            part.append(table,row(note(reads?'只读核对 '+fmt(s.audit.anchor_checked)+' 次':
                '任务 '+fmt(s.audit.jobs)+' · 恢复 '+fmt(s.audit.resolved)+' · 待投递 '+fmt(s.audit.pending)),badge(s.audit.valid?'核对通过':'核对异常',s.audit.valid)));
            head.append(entry);
        }
        info.append(note('计划摘流 '+d.topology[p.withdraw-1].slot+' · 并发上限 '+p.workers+' · 单请求超时 '+p.timeout_ms+' ms'),
            note(docker?'只读网关、TLS 和队列位于同一隔离网络，未验证实际跨主机带宽和故障切换。':remote?'逐实例确认预生产网关、版本和请求标识，复验前请重新核准授权窗口与目标。':
                '进程替换'+(d.instance_replaced===true?'已确认':'未确认')+' · 实例重新就绪耗时 '+fmt(d.restart_ms,' ms')+' · 隔离库清理'+(d.cleanup_verified?'已确认':'未确认')));
        return box('op-flow cp-dashboard',summary,head,info);
    }
    function dashboard(data) {
        if(data.schema==='oncall.fleet.report.v1')return fleetDashboard(data);
        const p=data.plan;
        const readonly=data.mode==='preproduction_readonly';
        const stages=data.stages;
        const summary=box('op-stats');
        const metric=(name,value,caption)=>box('op-card op-stat',name,el('strong','',value),note(caption));
        summary.append(metric('最高通过档位',fmt(data.highest_passed_rate),readonly?'只读周期 / 秒':'告警周期 / 秒'),
            metric('已测档位',stages.length+' / '+p.rates.length,'每档 '+p.seconds+' 秒'),
            metric('正式请求数',fmt(stages.reduce((n,s)=>n+s.requests,0)),'不含预热'),
            readonly?metric('失败请求',fmt(stages.reduce((n,s)=>n+s.errors,0)),'不含预热'):
                metric('连接池峰值',fmt(data.peak_pool_connections),'本次占用连接数'));
        const chart=box('op-card cp-chart',row(h(modes[data.mode]+' · 分档结果'),badge(data.passed?'整轮通过':'整轮未通过',data.passed)));
        chart.append(note('正式档位每个接口 P95 ≤ '+p.p95_ms+' ms · 错误率 ≤ '+fmt(p.max_error_pct,'%')+
            ' · 至少 '+p.min_cycles+' 个完整周期 · 并发上限 '+p.workers+' · 超时 '+p.timeout_ms+' ms'));
        if(data.stop_reason) chart.append(box('op-conflict','停止原因 · '+reason(data.stop_reason)));
        if(!readonly && !data.cleanup_verified) chart.append(box('op-conflict','尚未确认隔离库清理完成，请先核对数据库状态。'));
        if(data.comparison) chart.append(note(data.comparison.comparable?'与基线 '+data.comparison.baseline_id.slice(0,12)+
            ' 对照，展开档位查看本轮减基线的变化。':'环境不一致，已跳过基线比较。'));
        const max=Math.max(...stages.map(item=>item.rps),data.warmup?.rps||0);
        if(data.warmup) chart.append(phase(data.warmup,p,max,null,!stages.length,true));
        stages.forEach((s,i)=>chart.append(phase(s,p,max,data.comparison?.comparable?data.comparison.stages[i]:null,i===stages.length-1)));
        if(stages.length<p.rates.length) chart.append(note('尚未运行 '+p.rates.slice(stages.length).join('、')+' 周期/秒。'));
        const context=el('details','op-card cp-context',el('summary','','测试环境与复验命令'));
        const env=data.environment||{};
        const safe=v=>typeof v==='string' && /^[a-zA-Z0-9_.-]{1,40}$/.test(v)?v:'—';
        context.append(note('运行编号 '+data.run_id+' · '+new Date(data.created_at).toLocaleString('zh-CN')),
            note(safe(env.system)+' · Python '+safe(env.python)+' · CPU '+fmt(env.cpu_count)+
                (readonly?'':' · PostgreSQL '+fmt(env.postgres_major)+' · 迁移 '+safe(env.migration))),
            readonly?note('复验前核对原始预生产授权和只读网关设置。查看参数请执行 python -m oncall_ops.capacity read --help。'):
            note('下列命令沿用报告中的计划参数。请使用新的输出文件，并保留原始基线。'),readonly?null:cliCard(p,data.mode));
        return box('op-flow cp-dashboard',summary,chart,context);
    }
    function mount(root) {
        let generation=0,disposed=false;
        const input=el('input');
        input.type='file'; input.accept='.json,application/json';input.hidden=true;
        input.setAttribute('aria-label','选择容量压测报告');
        const status=el('p','cp-status');
        status.setAttribute('role','status');
        const content=box('op-flow cp-content');
        const clear=btn('清除',reset);
        const chooser=btn('选择报告',()=>input.click(),'oc-primary');
        const heading=row(box('op-stack',h('容量压测报告'),note('仅在当前浏览器读取本地文件。页面不会上传报告或发起压测。')),
            box('op-buttons',chooser,clear));
        const scope=box('cp-scope',el('strong','','测试范围'),el('span','','本机演练使用隔离应用和 PostgreSQL，预生产只读演练仅访问工作台和任务列表。均不测试消息消费、SSE、模型或诊断完成耗时，不能直接推算生产容量。'));
        root.classList.add('cp-view');
        root.replaceChildren(heading,input,status,content,scope);
        function reset() {
            generation++;
            status.textContent='';clear.hidden=true;input.value='';
            const area=btn('',()=>input.click(),'cp-drop');
            const icon=el('span','cp-icon','⇩');
            icon.setAttribute('aria-hidden','true');
            area.append(icon,el('strong','','拖放一份压测报告，或点击选择'),el('span','op-note','支持本机多进程、隔离容器、监控联调、跨节点只读及已有容量 JSON 报告，最大 1 MiB。'));
            content.replaceChildren(area,cliCard());
        }
        async function read(files) {
            const token=++generation;
            status.textContent='读取中…';
            try{
                const file=files?.[0];
                check(files?.length===1 && file && /\.json$/i.test(file.name) && count(file.size,1,MAX_BYTES));
                const raw=await file.text();
                if(disposed || generation!==token)return;
                const data=parseReport(raw);
                content.replaceChildren(dashboard(data));
                clear.hidden=false;
                status.textContent='';
            } catch {
                if(!disposed && generation===token) status.textContent='未载入。请选择一份格式完整的容量 JSON 报告，最大 1 MiB。'+
                    (clear.hidden?'':'下方仍显示上一份报告。');
            }
        }
        input.onchange=()=>{ const files=Array.from(input.files);input.value='';read(files); };
        root.ondragover=e=>{ e.preventDefault();root.classList.add('cp-drag'); };
        root.ondragleave=()=>root.classList.remove('cp-drag');
        root.ondrop=e=>{e.preventDefault();root.classList.remove('cp-drag');read(Array.from(e.dataTransfer.files));};
        reset();
        return ()=>{
            disposed=true; generation++;
            root.ondragover=root.ondragleave=root.ondrop=input.onchange=null;
            root.classList.remove('cp-view','cp-drag');
            root.replaceChildren();
        };
    }
    if(typeof window!=='undefined') window.OnCallCapacity={mount};
    if(typeof module!=='undefined') module.exports={mount,parseReport};
})();
