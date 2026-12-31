/* Business sources, independent adjudication, and versioned field comparison. */
(() => {
    'use strict';
    function el(tag, cls, ...content) {
        const n = document.createElement(tag);
        if (cls) n.className = cls;
        n.append(...content.filter(x=>x!==null && x!==undefined));
        return n;
    }
    const stack=(...items)=>el('div','bf-stack',...items);
    const row=(...items)=>el('div','op-row',...items);
    const tools=(...items)=>el('div','op-buttons',...items);
    const card=(...items)=>el('section','op-card bf-card',...items);
    const title=t=>el('h2',null,t);
    const text=t=>el('span','op-note',t);
    const strong=t=>el('strong',null,t);
    const badge=(t,cls='')=>el('span','rr-tag '+cls,t);
    const env=v=>v==='production'?badge('生产','warn'):badge('预生产');
    const clock=t=>new Date(t).toLocaleString('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false});
    const fmt=r=>!r?.d?'—':(r.rate*100).toFixed(1)+'%';
    const metric=(name,num,unit='')=>stack(text(name),strong(num),unit?text(unit):null);
    const kpis=(...items)=>el('div','rr-stats bf-stats',...items);
    function link(t,target) {
        const a=el('a','op-link',t); a.href='#'+target; return a;
    }
    function button(t,handler,cls='oc-secondary') {
        const b=el('button',cls,t); b.type='button'; b.onclick=handler; return b;
    }
    function select(t,values,chosen,change) {
        const s=el('select');s.setAttribute('aria-label',t);
        for (const [value,name] of values) s.add(new Option(name,value));
        s.value=String(chosen);
        s.onchange=()=>change?.(s.value);
        return s;
    }
    function input(t,maxLength) {
        const n=el('input');n.placeholder=t;n.maxLength=maxLength;n.setAttribute('aria-label',t);return n;
    }
    const code=(s)=>el('code','bf-code',s);
    const problem=e=>e.status===409?'状态或版本发生变化，请刷新后核对。':e.status===404?'此范围没有可访问的数据。':e.status===422?'输入不符合格式或当前状态不允许提交。':(e.message||'请求失败');
    function mount(root,ctrl,render) {
        let gen=0,alive=true;
        const slot=el('div','op-stack');
        async function load(handler) {
            if (!alive) return;
            const id=++gen;
            slot.replaceChildren(text('正在读取…'));
            const draw=(...items)=>{if(alive&&id===gen)slot.replaceChildren(...items);};
            try {await handler(draw);}
            catch(e) {draw(card(row(text(problem(e)),button('重试',()=>load(handler)))));}
        }
        render(slot,load);
        return ()=>{alive=false;gen++;};
    }
    async function raw(ctrl,path,body) {
        const app=ctrl.app;
        const res=await app.authFetch('/api/aiops/'+path,{
            method:'POST',cache:'no-store',credentials:'same-origin',body,
            headers:app.getRequestHeaders({'Content-Type':'application/json'})
        });
        app.ensureAuthenticated(res);
        if(!res.ok) {
            const failure=await res.json().catch(()=>({}));
            throw new Error(typeof failure.detail==='string'?failure.detail:'提交失败，请检查文件大小或会话权限');
        }
        return res.json();
    }
    function save(data,filename) {
        const a=el('a'); const url=URL.createObjectURL(data instanceof Blob?data:new Blob([JSON.stringify(data,null,2)],{type:'application/json'}));
        a.href=url;a.download=filename;a.click();setTimeout(()=>URL.revokeObjectURL(url),5000);
    }
    const mode={live:'正式投递',drain:'仅接收恢复',shadow:'影子校验',disabled:'停用'};
    const checks={owner:'负责人',alerts:'告警规则',metrics:'指标',logs:'日志主题',runbook:'手册',slo:'服务目标'};
    function sources(root,ctrl) {
        return mount(root,ctrl,(slot,load)=>{
            const refresh=()=>load(async draw=>{
                const [config,stats]=await Promise.all([ctrl.api('sources'),ctrl.api('source-activity')]);
                const origins=config.items;
                const total=k=>stats.items.reduce((n,r)=>n+r[k],0);
                const guide=card(title('登记首个业务来源'),
                    text('先用预生产来源校验报文。检查通过后再启用正式投递，每个来源使用独立令牌。'),
                    code('python -m app.services.business_sources --help'),
                    text('参考 config/business_sources.example.json 配置 BUSINESS_SOURCES_PATH。令牌只通过服务器挂载文件读取。接入步骤见 docs/business-sources.md。'));
                if(config.error){draw(card(badge('配置不可用','bad'),text(config.error)),guide);return;}
                const statsPanel=kpis(metric('业务来源',origins.length,'已配置 '+origins.filter(s=>s.ready).length+' 个就绪'),
                    metric('新建周期累计通知',total('notifications')),metric('近 7 天新建周期',total('jobs'),'其中未恢复 '+total('active')),
                    metric('排队及重试',total('backlog'),'失败或中断 '+total('failed')));
                const detail=el('div','op-stack');
                const list=el('div','bf-list');
                for (const o of origins) {
                    const b=button('',()=>show(o,b),'bf-pick');
                    b.append(row(strong(o.id),env(o.environment)),row(text(mode[o.mode]),badge(o.ready?'配置就绪':'需核查',o.ready?'good':'warn')));
                    list.append(b);
                }
                function show(o,b) {
                    for(const n of list.children)n.setAttribute('aria-pressed',String(n===b));
                    const rec=stats.items.find(s=>s.source===o.id);
                    const base=card(row(tools(title(o.id),env(o.environment)),badge(mode[o.mode])),
                        code('POST '+o.webhook),tools(text('目录版本 '+o.revision.slice(0,12)),text('可用凭据 '+o.credentials+' 份'),
                        text(rec?'新建周期最近通知 '+clock(rec.last):'近 7 天无新建周期')),
                        ...o.issues.map(t=>badge(t,'bad')));
                    if(rec)base.append(text('接入 '+rec.jobs+' 个周期 · '+rec.notifications+' 次通知 · 未恢复 '+rec.active+' · 失败或中断 '+rec.failed));
                    if(o.mode==='shadow')base.append(text('影子模式只校验批次，不创建诊断。通过预览不代表监控、队列或模型可用。'));
                    const serviceCard=card(row(title('服务接入检查'),text(o.services.length+' 个服务')));
                    for(const svc of o.services){
                        const item=stack(row(tools(strong(svc.name),text(svc.owner||'待指定负责人')),link('服务监控','services/'+encodeURIComponent(svc.name))),
                            tools(...Object.entries(checks).map(([id,t])=>badge((svc.checks[id]?'✓ ':'缺 ')+t,svc.checks[id]?'good':'warn'))),
                            text('允许规则 · '+(svc.rules.join('、')||'未配置')));
                        if(svc.warnings.length)item.append(text(svc.warnings.join(' · ')));
                        serviceCard.append(item);
                    }
                    const svc=o.services[0];
                    const editor=el('textarea','bf-editor');
                    editor.rows=9;editor.spellcheck=false;editor.maxLength=262144;
                    editor.setAttribute('aria-label','Alertmanager 报文');
                    function sample(){
                        editor.value=JSON.stringify({status:'firing',alerts:[{status:'firing',
                            labels:{service:svc?.name||'checkout',alertname:svc?.rules[0]||'Latency',severity:'warning',environment:o.environment,oncall_route:'diagnosis'},
                            startsAt:new Date().toISOString(),fingerprint:'preview-001'}]},null,2);
                    }
                    sample();
                    const result=stack();result.setAttribute('role','status');
                    const test=button('校验报文',async()=>{
                        test.disabled=true;result.replaceChildren(text('校验中…'));
                        try {
                            const data=await raw(ctrl,'sources/'+encodeURIComponent(o.id)+'/preview',editor.value);
                            result.replaceChildren(tools(badge(data.valid?'路由匹配':'批次不匹配',data.valid?'good':'bad'),text('共 '+data.received_alerts+' 条 · 未投递')));
                            for(const item of data.items)result.append(text('#'+item.index+'  '+(item.service||'未知服务')+' / '+(item.rule||'未知规则')+' · '+item.status+'  '+item.issues.join('，')));
                        } catch(e) {result.replaceChildren(text(e.message));}
                        finally{test.disabled=false;}
                    },'oc-primary');
                    const check=stack(text('正在核对接入记录…'));
                    detail.replaceChildren(base,check,serviceCard,card(row(title('预览 Alertmanager 路由'),button('恢复示例',()=>{sample();result.replaceChildren();},'op-link')),
                        text('请使用脱敏报文，不要填写密钥。预览只做结构和路由校验，不会触发诊断或处置。'),editor,tools(test,result)));
                    let attempt=0;
                    async function checkSource(days=7) {
                        const op=++attempt;
                        check.replaceChildren(text('正在读取接入记录…'));
                        try{
                            const d=await ctrl.api('sources/'+encodeURIComponent(o.id)+'/acceptance?days='+days);
                            if(op!==attempt||!check.isConnected)return;
                            if(d.revision!==o.revision){
                                check.replaceChildren(text('接入配置刚刚变更，请刷新后重新核对。'),button('刷新',refresh));
                                return;
                            }
                            const windowPicker=select('接入统计窗口',[7,30,90].map(n=>[n,'近 '+n+' 天']),days,checkSource);
                            const box=card(row(tools(title('接入验收'),badge(d.ready?'通过':'待核查',d.ready?'good':'warn')),
                                el('div','op-tools',windowPicker,button('导出记录',()=>save(d,o.id+'-readiness.json'),'op-link'))),
                                text('仅核对当前目录版本。同一周期有消息发布、诊断完成、告警恢复及有效观测复盘才算完整。'));
                            if(d.removed_services)box.append(badge('另有 '+d.removed_services+' 个已移除服务仍有记录，请核对存量任务','warn'));
                            for(const r of d.services){
                                const block=stack(row(strong(r.service),badge('完整周期 '+r.verified+' / '+r.jobs,r.ready?'good':'warn')),
                                    text('消息已发布 '+r.published+' · 诊断完成 '+r.completed+' · 已恢复 '+r.resolved+' · 已复盘 '+r.reviewed+' · 有观测 '+r.observed),
                                    text('重复通知周期 '+r.repeated+' · 失败或中断 '+r.failed+' · 处理中 '+r.pending+' · 待恢复 '+r.active+' · 映射异常 '+r.unbound+' · 旧版本 '+r.older_revision));
                                if(r.delivery_backlog)block.append(text('有待确认消息的周期 '+r.delivery_backlog+'（含旧版本和窗口外）'));
                                if(r.prior_active||r.prior_pending)block.append(text('窗口外或旧版本仍未恢复 '+r.prior_active+' · 处理中 '+r.prior_pending));
                                if(r.reasons.length)block.append(text(r.reasons.join(' · ')));
                                box.append(block);
                            }
                            check.replaceChildren(box);
                        }catch(e){if(op===attempt)check.replaceChildren(row(text(problem(e)),button('重试',()=>checkSource(days))));}
                    }
                    checkSource();
                }
                if(origins.length)show(origins[0],list.firstChild);
                draw(statsPanel,origins.length?el('div','bf-split',list,detail):guide);
            });
            root.append(row(stack(title('业务来源'),text('按服务目录授权接入。活动统计按最近 7 天创建的任务汇总，不含原通道。')),button('刷新',refresh)),slot);
            refresh();
        });
    }

    const statuses={unpublished:'待发布',pending:'待复核',accepted:'已纳入',excluded:'已排除',all:'全部'};
    const reasons={accepted:'纳入评测',duplicate:'重复告警',exercise:'演练数据',incorrect_label:'标签有误',sensitive:'敏感数据',invalid_source:'来源不符'};
    const findings={confirmed:'已确认根因',false_alarm:'误报',unknown:'尚未查明'};
    const gate={insufficient:'样本不足',pass:'通过',fail:'未通过'};
    const gateLabel=s=>badge(gate[s.gate.state],s.gate.state==='pass'?'good':s.gate.state==='fail'?'bad':'warn');
    function adjudicate(ctrl,id,area,onSave) {
        area.replaceChildren(text('正在核对已发布版本…'));
        const path='jobs/'+encodeURIComponent(id)+'/adjudication';
        ctrl.api(path).then(d=>{
            const feedback=stack();
            feedback.setAttribute('role','status');
            const current=stack(row(tools(title('独立复核'),badge('第 '+d.attempt+' 轮 · 复盘 v'+d.review_version)),
                  link('阅读原始复盘','reviews/'+id)),
                text(d.source+' · '+d.service+' · 复盘作者 '+d.author),
                tools(badge(findings[d.finding]),strong([d.actual_service,d.actual_fault].filter(Boolean).join(' / '))),
                text('观测 '+(d.evidence_counts.observed||0)+' · 查询失败 '+(d.evidence_counts.failed||0)+' · 缺失 '+(d.evidence_counts.missing||0)));
            const body=card(current);
            if(d.blocker)body.append(badge(d.blocker,'warn'));
            if(d.can_write) {
                const key=input('故障单号，如 INC-2026-001',80);
                key.value=d.history[0]?.incident_key||'';
                const action=select('复核决定',Object.entries(reasons),d.blocker?'incorrect_label':'accepted',()=>{key.hidden=action.value!=='accepted';});
                if(d.blocker){action.options[0].disabled=true;key.hidden=true;}
                const submit=button('提交复核',async()=>{
                    const payload={attempt:d.attempt,review_version:d.review_version,version:d.version,reason:action.value};
                    if(action.value==='accepted'){
                        if(!/^[a-z0-9][a-z0-9_.-]{2,79}$/i.test(key.value.trim())||/\d{11}/.test(key.value.trim())){feedback.replaceChildren(text('请填写 3 至 80 位故障单号，避免手机号码等连续 11 位数字。'));return;}
                        payload.incident_key=key.value.trim();
                    }
                    submit.disabled=true;
                    try{await ctrl.api(path,payload);if(area.isConnected)onSave();}
                    catch(e){feedback.replaceChildren(text(problem(e)));submit.disabled=false;}
                },'oc-primary');
                body.append(text('仅纳入经核实的业务事件。同一故障的其他告警请选择重复告警。故障单号不会随题目文件导出。'),
                    el('div','op-tools',action,key,submit),feedback);
            } else body.append(text(d.contributed?'你参与了本轮复盘编辑，请由另一位值班员或管理员复核。':'当前账号仅可查看。'));
            if(d.history.length){
                const log=stack(strong('本版复核历史'));
                for(const h of d.history)log.append(text('v'+h.version+' · '+clock(h.at)+' · '+h.actor+' · '+reasons[h.reason]+' '+(h.incident_key||'')));
                body.append(log);
            }
            area.replaceChildren(body);
        }).catch(e=>area.replaceChildren(tools(text(e.status===409?'请先发布最新复盘。':problem(e)),link('打开复盘','reviews/'+id))));
    }

    function publicCases(ctrl,load) {
        load(async draw=>{
            const base=await ctrl.api('field/public/report');
            const view=el('div','op-stack'), list=el('div','op-stack'), msg=stack();
            msg.setAttribute('role','status');
            const actions=tools();
            for(const [key,label] of [['questions','盲测题目'],['template','预测模板'],['reference','历史参考集'],['predictions','检索预测']]) {
                actions.append(button(label,async()=>{
                    try{save(await ctrl.api('field/public/'+key),'public-'+key+'.json');}
                    catch(e){msg.replaceChildren(text(problem(e)));}
                }));
            }
            const file=el('input','bf-file');
            file.type='file';file.accept='.json,application/json';file.setAttribute('aria-label','公开事故预测文件');
            const compare=button('对照预测',async()=>{
                const f=file.files[0];
                if(!f||!f.size||f.size>262144){msg.replaceChildren(text('请选择不超过 256 KiB 的公开预测 JSON 文件。'));return;}
                compare.disabled=true;restore.disabled=true;model.disabled=true;
                try{
                    const data=await raw(ctrl,'field/public/compare',f);
                    if(!view.isConnected)return;
                    if(data.questions_digest!==base.questions_digest)throw new Error('题库已经更新，请刷新后重新下载模板。');
                    show(data);
                    msg.replaceChildren(text('预测仅在本次查看中有效。请导出结果留存。'));
                }catch(e){msg.replaceChildren(text(e.message));}
                finally{compare.disabled=false;restore.disabled=false;model.disabled=false;}
            },'oc-primary');
            const restore=button('查看检索基线',()=>{file.value='';msg.replaceChildren();show(base);},'rr-tab');
            let recorded;
            const model=button('本地模型实测',async()=>{
                compare.disabled=true;restore.disabled=true;model.disabled=true;
                try{
                    recorded??=await ctrl.api('field/public/model');
                    if(recorded.questions_digest!==base.questions_digest)throw new Error('题库版本已变化，请刷新页面。');
                    msg.replaceChildren();file.value='';show(recorded);
                }catch(e){msg.replaceChildren(text(problem(e)));}
                finally{compare.disabled=false;restore.disabled=false;model.disabled=false;}
            },'rr-tab');
            const methods=el('div','rr-tabs',restore,model);
            const toolbar=row(methods,text('查看已保存的实测结果，不会发起模型请求。'));
            const files=card(row(title('独立复验'),actions),text('仅将题目和空模板交给候选模型。历史参考集仅含分界日前已发布的案例。请勿上传业务报文、密钥或内部答案。'),
                el('div','op-tools',file,compare),msg);
            const statuses={abstained:'弃答',missing:'漏交',failed:'执行失败'};
            function show(d){
                const s=d.summary, r=d.vs_retrieval, uploaded=d.method==='imported', local=d.method==='local_forced_pair_v1', paired=uploaded||local;
                restore.setAttribute('aria-pressed',String(!paired));
                model.setAttribute('aria-pressed',String(local));
                const pair=(c,m)=>d.components[c]+' / '+d.mechanisms[m];
                const ratio=a=>a.n+' / '+a.d;
                const confidence=s.exact.wilson95.map(x=>(100*x).toFixed(1)+'%').join(' – ');
                const header=row(stack(title('GitHub 公开事故复验'),text(d.source_count+' 份官方复盘 · '+d.reference_count+' 起历史参考 · 以 '+d.cutoff+' 分隔参考与评测集')),
                    button('导出评测报告',()=>save(d,'public-'+d.predictions_digest.slice(0,12)+'.json')));
                const summary=kpis(metric('真实事故',s.total,'已给出判断 '+s.diagnosed+' 例'),metric('组件命中',fmt(s.component_hit),ratio(s.component_hit)),
                    metric('机理命中',fmt(s.mechanism_hit),ratio(s.mechanism_hit)),metric('联合命中',fmt(s.exact),ratio(s.exact)));
                const detail=card(row(tools(title(local?'Qwen2.5 1.5B · 强制选择':uploaded?'导入预测':'历史相似案例检索'),badge('公开数据')),text('联合命中率 95% 区间 '+confidence)),
                    tools(badge('错误确诊 '+ratio(s.wrong_diagnosis),s.wrong_diagnosis.n?'bad':''),badge('弃答 '+s.abstained),badge('漏交 '+s.missing,s.missing?'warn':''),badge('执行失败 '+s.failed,s.failed?'warn':'')),
                    text(paired?'与相似案例检索（联合命中 '+ratio(r.exact)+'）相比，改善 '+r.improved+' 例，退步 '+r.regressed+' 例。':
                        '按受影响功能、症状类别及描述检索 3 起相似故障。始终预测历史最多的组合「'+pair(d.baseline.component,d.baseline.mechanism)+'」命中 '+ratio(d.baseline.exact)+'。'),
                    text('根因依据来自运营方公开复盘。组件和机理由项目归类。本测试仅使用症状，不能推断企业现场诊断能力。'));
                if(local)detail.append(text('本地 CPU · Q4_K_M · 逐题耗时中位数 '+(d.execution.p50_ms/1000).toFixed(2)+' 秒 · P95 '+(d.execution.p95_ms/1000).toFixed(2)+' 秒。仅测固定分类题，不代表线上 Agent 成效。'));
                const groups=el('details','bf-breakdown',el('summary',null,'按根因组件查看命中率'));
                const matrix=el('div','bf-quality');
                matrix.append(el('div','bf-measure',text('实际组件'),text('组件命中'),text('联合命中')));
                for(const [key,group] of Object.entries(d.by_component)){
                    matrix.append(el('div','bf-measure',strong(d.components[key]),text(ratio(group.component_hit)),text(ratio(group.exact))));
                }
                groups.append(matrix);detail.append(groups);
                view.replaceChildren(header,toolbar,summary,detail);
                const count=text('');count.setAttribute('aria-live','polite');
                const result=select('预测结果',[['all','全部结果'],['wrong','错误确诊'],['exact','联合命中'],...(paired?[['improved','仅本次命中'],['regressed','仅检索命中']]:[]),...Object.entries(statuses)],'all',filterCases);
                const component=select('根因组件',[['all','全部组件'],...Object.keys(d.by_component).map(k=>[k,d.components[k]])],'all',filterCases);
                const rows=stack();
                const cases=card(row(title('逐例核对'),el('div','op-tools',count,result,component)),rows);
                function filterCases(){
                    const matches=d.cases.filter(c=>(component.value==='all'||c.component===component.value)&&
                        (result.value==='all'||(result.value==='improved'&&c.exact&&!c.retrieval_exact)||
                            (result.value==='regressed'&&!c.exact&&c.retrieval_exact)||result.value===(c.status==='diagnosed'?(c.exact?'exact':'wrong'):c.status)));
                    count.textContent=matches.length+' / '+s.total+' 例';
                    rows.replaceChildren();
                    if(!matches.length)rows.append(text('此组合下没有事故，请切换组件或结果。'));
                    for(const c of matches){
                        const source=el('a','op-link','官方复盘 ↗');
                        source.href=c.url;source.target='_blank';source.rel='noopener noreferrer';
                        source.setAttribute('aria-label',c.date+' 官方复盘（新窗口）');
                        const tag=c.exact?badge('联合命中','good'):c.status==='diagnosed'?badge('错误确诊','bad'):badge(statuses[c.status],'warn');
                        const item=el('details','bf-public',
                            el('summary',null,el('span','bf-when',c.date),strong(c.symptom),tag),
                            stack(row(strong('复盘归类 · '+pair(c.component,c.mechanism)),source),
                                text(c.cause),text('本次预测 · '+(statuses[c.status]||pair(c.predicted_component,c.predicted_mechanism))),
                                paired?text('检索预测 · '+(c.retrieval_component?pair(c.retrieval_component,c.retrieval_mechanism):'弃答')):null,
                                text('题号 '+c.id+' · 发布于 '+c.published+(local?' · 耗时 '+(c.elapsed_ms/1000).toFixed(2)+' 秒':''))));
                        rows.append(item);
                    }
                }
                list.replaceChildren(cases);filterCases();
            }
            show(base);draw(view,files,list);
        });
    }
    async function accuracyReport(draw) {
        const res=await fetch('/static/paired-accuracy-v1.json',{cache:'no-cache',credentials:'same-origin'});
        if(!res.ok)throw new Error('无法读取本次评测，请稍后重试。');
        if(!globalThis.crypto?.subtle)throw new Error('请通过 HTTPS 或本机地址查看已核验的报告。');
        const raw=await res.arrayBuffer();
        const hash=await crypto.subtle.digest('SHA-256',raw);
        if(Array.from(new Uint8Array(hash),x=>x.toString(16).padStart(2,'0')).join('')!==
            '289689b284e97b17f79dcb63fcb4cb2cdaf62f91b0e767a0152d84b1819ba97d'){
            throw new Error('报告版本与页面不一致，请刷新后再试。');
        }
        const report=JSON.parse(new TextDecoder().decode(raw));
        let blind=null;
        let nextPhase=null;
        let fusionPhase=null;
        let normalizedPhase=null;
        let guardedPhase=null;
        let accuracyGuard=null;
         let publicAccuracy=null;
         let publicLiveStatus=null;
        try {
            const br=await fetch('/static/diagnosis-blind-v2.json',{cache:'no-cache',credentials:'same-origin'});
            if(br.ok){
                const bytes=await br.arrayBuffer();
                const digest=await crypto.subtle.digest('SHA-256',bytes);
                const hex=Array.from(new Uint8Array(digest),x=>x.toString(16).padStart(2,'0')).join('');
                if(hex==='8bd83a6cebdfe6de12eec3ae6b47f76147b75dd0e6a0ecd23c491d68ef335130')
                    blind=JSON.parse(new TextDecoder().decode(bytes));
            }
        } catch (_) { /* the existing accuracy report remains usable */ }
        try {
            const nr=await fetch('/static/diagnosis-blind-v5.json',{cache:'no-cache',credentials:'same-origin'});
            if(nr.ok){
                const bytes=await nr.arrayBuffer();
                const digest=await crypto.subtle.digest('SHA-256',bytes);
                const hex=Array.from(new Uint8Array(digest),x=>x.toString(16).padStart(2,'0')).join('');
                if(hex==='387591b2ac88b779c657a02b681239bc8a688d05af03a74b3a6e267c52cb64c4')
                    nextPhase=JSON.parse(new TextDecoder().decode(bytes));
            }
        } catch (_) { /* the prior blind report remains usable */ }
        try {
            const fr=await fetch('/static/diagnosis-blind-v6.json',{cache:'no-cache',credentials:'same-origin'});
            if(fr.ok){
                const bytes=await fr.arrayBuffer();
                const digest=await crypto.subtle.digest('SHA-256',bytes);
                const hex=Array.from(new Uint8Array(digest),x=>x.toString(16).padStart(2,'0')).join('');
                if(hex==='51d5632ed2b0d4ce248493b3e061b176fbebbe59a27bf9d88e9fb52d84535f12')
                    fusionPhase=JSON.parse(new TextDecoder().decode(bytes));
            }
        } catch (_) { /* the prior next-phase report remains usable */ }
        try {
            const er=await fetch('/static/diagnosis-blind-v7.json',{cache:'no-cache',credentials:'same-origin'});
            if(er.ok){
                const bytes=await er.arrayBuffer();
                const digest=await crypto.subtle.digest('SHA-256',bytes);
                const hex=Array.from(new Uint8Array(digest),x=>x.toString(16).padStart(2,'0')).join('');
                if(hex==='0f14b83395c8c5bb8d0547f40e624ea56e65ed64a033222a459e8ea64eab17d7')
                    normalizedPhase=JSON.parse(new TextDecoder().decode(bytes));
            }
        } catch (_) { /* the evidence-normalized report remains optional */ }
        try {
            const gr=await fetch('/static/diagnosis-blind-v12.json',{cache:'no-cache',credentials:'same-origin'});
            if(gr.ok){
                const bytes=await gr.arrayBuffer();
                const digest=await crypto.subtle.digest('SHA-256',bytes);
                const hex=Array.from(new Uint8Array(digest),x=>x.toString(16).padStart(2,'0')).join('');
                if(hex==='e58ef7c4a5a9e621ad0c0718f99141c1a0a0b93e4aa9d1c409f84a31c112a58e')
                    guardedPhase=JSON.parse(new TextDecoder().decode(bytes));
            }
        } catch (_) { /* the guarded fusion report remains optional */ }
        try {
            const ar=await fetch('/static/diagnosis-blind-v12.guard.json',{cache:'no-cache',credentials:'same-origin'});
            if(ar.ok){
                const bytes=await ar.arrayBuffer();
                const digest=await crypto.subtle.digest('SHA-256',bytes);
                const hex=Array.from(new Uint8Array(digest),x=>x.toString(16).padStart(2,'0')).join('');
                if(hex==='04d934e83ea622e1ab3b114952164b799e18fe13e497703b2b48b1e52c0c1a8d')
                    accuracyGuard=JSON.parse(new TextDecoder().decode(bytes));
            }
        } catch (_) { /* confidence guard remains optional for older deployments */ }
         try {
             const pr=await fetch('/static/public-accuracy-v3.json',{cache:'no-cache',credentials:'same-origin'});
             if(pr.ok){
                 const bytes=await pr.arrayBuffer();
                 const digest=await crypto.subtle.digest('SHA-256',bytes);
                 const hex=Array.from(new Uint8Array(digest),x=>x.toString(16).padStart(2,'0')).join('');
                 if(hex==='7ed78dac0006a098656136e57c5632eb14cd0efb8147f1d79a71f27fe25d7743')
                     publicAccuracy=JSON.parse(new TextDecoder().decode(bytes));
             }
         } catch (_) { /* public accuracy is optional for older deployments */ }
         try {
             const lr=await fetch('/static/public-live-status-v1.json',{cache:'no-cache',credentials:'same-origin'});
             if(lr.ok){
                 const bytes=await lr.arrayBuffer();
                 const digest=await crypto.subtle.digest('SHA-256',bytes);
                 const hex=Array.from(new Uint8Array(digest),x=>x.toString(16).padStart(2,'0')).join('');
                 if(hex==='70c05095430a57a11946279008a52b7bf89908906de827304dde4d0f55851e2e')
                     publicLiveStatus=JSON.parse(new TextDecoder().decode(bytes));
             }
         } catch (_) { /* online source snapshot is optional for older deployments */ }
         try {
             const live=await fetch('/api/public-data/status',{cache:'no-store',credentials:'same-origin'});
             if(live.ok) publicLiveStatus=await live.json();
         } catch (_) { /* use the verified snapshot when the live API is unavailable */ }
        const live=el('div','bf-stack');
        live.setAttribute('aria-live','polite');
        const tabs=el('div','rr-tabs');
        const options=[
            ['proposal','模型首选'],['candidate','证据筛选后'],['strict','严格确诊'],['public','真实事故']
        ];
        const show=(key)=>{
            Array.from(tabs.children).forEach((b,i)=>b.setAttribute('aria-pressed',String(options[i][0]===key)));
            const isPublic=key==='public';
            const data=isPublic?report.public:report.telemetry;
            const {before,after}=data;
            const level=isPublic?'proposal':key;
            const prev=before[level],next=after[level];
            const count=r=>r.n+' / '+r.d;
            const label=r=>fmt(r)+'（'+count(r)+'）';
            const delta=(a,b)=>{
                if(!a.d||!b.d)return '无可比数据';
                const diff=(b.rate-a.rate)*100;
                return diff===0?'持平':(diff>0?'+':'−')+Math.abs(diff).toFixed(1)+' 个百分点';
            };
            const band=r=>r.wilson95.map(n=>(n*100).toFixed(1)+'%').join(' 至 ');
            const lines=el('div','ac-list');
            function compare(name,a,b,target){
                const track=el('div','ac-track');
                for(const rate of [a,b]){
                    const bar=el('progress','ac-bar');bar.max=1;bar.value=rate.rate??0;
                    bar.setAttribute('aria-hidden','true');track.append(bar);
                }
                lines.append(el('div','ac-row',stack(strong(name),target?text(target):null),track,
                    stack(text('优化前'),strong(label(a))),stack(text('优化后'),strong(label(b))),
                    el('span','ac-diff',delta(a,b))));
            }
            compare(isPublic?'组件类别':'根因服务',prev.component,next.component,isPublic?'': '目标 ≥ 90%');
            compare('故障机理',prev.mechanism,next.mechanism,isPublic?'':'目标 ≥ 85%');
            compare('两项同时命中',prev.joint,next.joint,isPublic?'':'目标 ≥ 80%');
            if(isPublic)compare('强制作答错误率',before.wrong_forced_choice,after.wrong_forced_choice,'仅有症状');
            else compare('已确诊中误诊',before.wrong_confirmed,after.wrong_confirmed,'目标 ≤ 5%');
            compare('执行成功',before.execution,after.execution,isPublic?'完成模型调用':'目标 ≥ 99%');
            const hint={
                proposal:'模型从同一批候选中选择服务和机理。改对 '+data.paired.joint.gained+' 例，改错 '+data.paired.joint.lost+' 例。',
                candidate:'仅保留有独立定位依据的服务，具体机理还需通过候选证据检查。未通过的样本留在分母中。',
                strict:'须同时满足服务定位和机理确诊要求。未确诊的 '+(after.confirmed?.d-after.confirmed?.n)+' 例仍需人工排查。',
                public:'GitHub 公开复盘只提供受影响功能和症状。按时间划分，27 起用于检索，34 起用于测试。必选标签不能用作确诊。'
            };
            const detail=stack(text(hint[key]),text('优化后联合命中率的 95% 区间为 '+band(next.joint)+'。'));
            if(!isPublic && accuracyGuard){
                const guardText=accuracyGuard.production_eligible
                    ? '统计门禁已通过，隔离、样本量和置信区间均满足发布条件。'
                    : '统计门禁未通过。当前报告仍缺少内容重叠核验，且 95% 置信区间下界未达到目标。';
                detail.append(el('p','ac-guard',guardText));
            }
            if(!isPublic){
                detail.append(text('确诊的 '+after.confirmed.n+' 例均为 CPU 故障。误诊率的 95% 区间为 '+band(after.wrong_confirmed)+'，其余五类没有确诊样本。'));
                const groups=el('details',null,el('summary',null,'按故障类型查看模型首选和确诊数量'));
                const labels={cpu:'CPU',delay:'延迟',disk:'磁盘',loss:'丢包',mem:'内存',socket:'套接字'};
                const table=el('table','ac-types',el('caption',null,'每类 9 例。前后两列为模型联合命中数。'),
                    el('thead',null,el('tr',null,...['类型','优化前','优化后','优化后确诊'].map(s=>el('th',null,s)))));
                const body=el('tbody');
                for(const [kind,group] of Object.entries(data.fault_groups)){
                    body.append(el('tr',null,el('th',null,labels[kind]),el('td',null,group.before),
                        el('td',null,group.after),el('td',null,group.confirmed)));
                }
                table.append(body);groups.append(table);detail.append(groups);
            }else detail.append(text('原有相似案例检索联合命中 6 / 34，本次模型两版均未超过它。'));
            live.replaceChildren(
                row(strong(isPublic?'GitHub · 34 起生产事故':'RCAEval RE2 · 54 例故障注入'),
                    text('灰色为优化前，蓝色为优化后')),lines,detail);
        };
        for(const [key,label] of options)tabs.append(button(label,()=>show(key),'rr-tab'));
        show('proposal');
        const t=report.telemetry, leads=t.investigation_only;
        function leadRow(name,stats){
            return row(strong(name),text('服务 '+fmt(stats.component)+' · 机理 '+fmt(stats.mechanism)),
                strong('联合 '+fmt(stats.joint)+'（'+stats.joint.n+'/'+stats.joint.d+'）'));
        }
        const blindCard=blind?(()=>{
            const rows=el('div','ac-list');
            const blindN=Number(blind.n||36);
            const execRate=(value)=>{
                const errors=Number(value?.states?.error||0);
                const n=Math.max(0,blindN-errors);
                return {n,d:blindN,rate:blindN?n/blindN:0};
            };
            const baselineExecution=execRate(blind.before);
            const developmentN=Number(blind.isolation?.development_n||0);
            const strategyCount=[blind.before,blind.after,blind.context].filter(Boolean).length;
            const allCases='全部'+blindN+'例计分';
            const metric=(name,b,a,target)=>rows.append(el('div','ac-row',
                stack(strong(name),text(target)),stack(text('优化前'),strong((b.rate*100).toFixed(1)+'%（'+b.n+'/'+b.d+'）')),
                stack(text('优化后'),strong((a.rate*100).toFixed(1)+'%（'+a.n+'/'+a.d+'）')),
                el('span','ac-diff',(a.rate-b.rate>=0?'+':'')+((a.rate-b.rate)*100).toFixed(1)+' 个百分点')));
            metric('根因服务',blind.before.proposal.service,blind.after.proposal.service,allCases);
            metric('故障机理',blind.before.proposal.mechanism,blind.after.proposal.mechanism,allCases);
            metric('两项同时命中',blind.before.proposal.joint,blind.after.proposal.joint,'目标 ≥ 80%');
            metric('观测摘要版联合命中',blind.before.proposal.joint,blind.context.proposal.joint,'额外匿名指标摘要');
            metric('执行成功',baselineExecution,execRate(blind.after),'目标 ≥ 99%');
            const strategyTable=el('table','ac-types',
                el('caption',null,'独立盲测三条策略的同口径汇总'),
                el('thead',null,el('tr',null,...['策略','服务','机理','联合','执行'].map(s=>el('th',null,s)))));
            const strategyRows=[
                ['基线',blind.before,baselineExecution],
                ['提示优化',blind.after,execRate(blind.after)],
                ['观测摘要',blind.context,execRate(blind.context)]
            ];
            const fmtDetail=(value)=>!value?.d?'—':((value.rate*100).toFixed(1)+'%（'+value.n+'/'+value.d+'）');
            const strategyBody=el('tbody');
            for(const [name,left,execution] of strategyRows){
                strategyBody.append(el('tr',null,el('th',null,name),
                    el('td',null,fmtDetail(left.proposal.service)),
                    el('td',null,fmtDetail(left.proposal.mechanism)),
                    el('td',null,fmtDetail(left.proposal.joint)),
                    el('td',null,fmtDetail(execution))));
            }
            strategyTable.append(strategyBody);
            const confirmedBefore=fmtDetail(blind.before.confirmed);
            const confirmedAfter=fmtDetail(blind.after.confirmed);
            const wrongBefore=fmtDetail(blind.before.wrong_confirmed);
            const wrongAfter=fmtDetail(blind.after.wrong_confirmed);
            const sources=Object.entries(blind.context.sources||{}).map(([k,v])=>k+' '+v+' 例').join('、');
            return card(row(title('独立盲测'),badge('样本隔离通过','good')),
                text('RCAEval RE2 分组留出 · '+blindN+' 例 · '+(developmentN||'未知')+' 例开发集未进入本轮提示。基线、提示优化和观测摘要版共 '+(blindN*strategyCount)+' 次调用。'),
                rows,strategyTable,
                text('开发集与盲测集的原案、分组和时间窗交集均为 0。内容交集未测量，因为旧开发答案没有内容指纹。'),
                text('严格确诊：优化前 '+confirmedBefore+'，优化后 '+confirmedAfter+'；误诊率 '+wrongBefore+' → '+wrongAfter+'。观测摘要来源 '+(sources||'未记录')+'。独立盲测仍未达到五项目标，不能授权自动处置。'));
        })():null;
        const nextCard=nextPhase?(()=>{
            const rows=el('div','ac-list');
            const metric=(name,b,a,target)=>rows.append(el('div','ac-row',
                stack(strong(name),text(target)),stack(text('优化前'),strong((b.rate*100).toFixed(1)+'%（'+b.n+'/'+b.d+'）')),
                stack(text('本阶段'),strong((a.rate*100).toFixed(1)+'%（'+a.n+'/'+a.d+'）')),
                el('span','ac-diff',(a.rate-b.rate>=0?'+':'')+((a.rate-b.rate)*100).toFixed(1)+' 个百分点')));
            metric('根因服务',nextPhase.before.proposal.service,nextPhase.after.proposal.service,'36 例冻结盲测');
            metric('故障机理',nextPhase.before.proposal.mechanism,nextPhase.after.proposal.mechanism,'36 例冻结盲测');
            metric('两项同时命中',nextPhase.before.proposal.joint,nextPhase.after.proposal.joint,'目标 ≥ 80%');
            metric('执行成功',nextPhase.execution.before,nextPhase.execution.after,'目标 ≥ 99%');
            const sources=Object.entries(nextPhase.context_sources||{}).map(([k,v])=>k+' '+v+' 例').join('、');
            return card(row(title('下一阶段盲测复评'),badge('安全策略已验证','good')),
                text('主策略采用匿名观测摘要增强，服务与机理先后使用同一冻结分母。执行协议已覆盖空服务候选的安全弃答。'),
                rows,
                text('严格确诊保持 '+nextPhase.strict.before.n+'/'+nextPhase.strict.before.d+' → '+nextPhase.strict.after.n+'/'+nextPhase.strict.after.d+'，误诊 0/4。摘要来源 '+sources+'。'),
                text('本轮另两种服务优先提示变体均保持 36/36 执行成功，但联合命中率回退，未提升为主策略。当前结果仍未达到自动处置授权阈值。'));
        })():null;
        const fusionCard=fusionPhase?(()=>{
            const rows=el('div','ac-list');
            const metric=(name,b,a,target)=>rows.append(el('div','ac-row',
                stack(strong(name),text(target)),stack(text('优化前'),strong((b.rate*100).toFixed(1)+'%（'+b.n+'/'+b.d+'）')),
                stack(text('融合后'),strong((a.rate*100).toFixed(1)+'%（'+a.n+'/'+a.d+'）')),
                el('span','ac-diff',(a.rate-b.rate>=0?'+':'')+((a.rate-b.rate)*100).toFixed(1)+' 个百分点')));
            metric('根因服务',fusionPhase.before.proposal.service,fusionPhase.after.proposal.service,'36 例冻结盲测');
            metric('故障机理',fusionPhase.before.proposal.mechanism,fusionPhase.after.proposal.mechanism,'36 例冻结盲测');
            metric('两项同时命中',fusionPhase.before.proposal.joint,fusionPhase.after.proposal.joint,'目标 ≥ 80%');
            metric('执行成功',fusionPhase.execution.before,fusionPhase.execution.after,'目标 ≥ 99%');
            return card(row(title('独立盲测融合复评'),badge('真实模型结果已审计','good')),
                text('融合两套已完成的 Qwen-Max 盲测结果，按独立支持服务、直接机理证据和安全状态选择，不读取封存答案。'),
                rows,
                text('样本隔离通过，开发集54例与盲测集36例的原案、分组和时间窗交集为0。内容交集仍未测量。'),
                text('当前融合结果仍低于自动处置验收阈值，继续保留人工确认边界。'));
        })():null;
        const normalizedCard=normalizedPhase?(()=>{
            const rows=el('div','ac-list');
            const metric=(name,b,a,target)=>rows.append(el('div','ac-row',
                stack(strong(name),text(target)),stack(text('优化前'),strong((b.rate*100).toFixed(1)+'%（'+b.n+'/'+b.d+'）')),
                stack(text('归一化后'),strong((a.rate*100).toFixed(1)+'%（'+a.n+'/'+a.d+'）')),
                el('span','ac-diff',(a.rate-b.rate>=0?'+':'')+((a.rate-b.rate)*100).toFixed(1)+' 个百分点')));
            metric('根因服务',normalizedPhase.before.proposal.service,normalizedPhase.after.proposal.service,'36 例冻结盲测');
            metric('故障机理',normalizedPhase.before.proposal.mechanism,normalizedPhase.after.proposal.mechanism,'36 例冻结盲测');
            metric('两项同时命中',normalizedPhase.before.proposal.joint,normalizedPhase.after.proposal.joint,'目标 ≥ 80%');
            metric('执行成功',normalizedPhase.execution.before,normalizedPhase.execution.after,'目标 ≥ 99%');
            return card(row(title('服务内证据归一化复评'),badge('真实模型结果后处理','good')),
                text('保留真实 Qwen-Max 选出的服务，只在该服务的候选内按最高 retrieval_score 重新绑定机理。此步骤不读取封存答案，也不新增模型调用。'),
                rows,
                text('样本隔离通过，内容交集仍未测量。当前服务与联合指标仍未达到自动处置验收阈值，继续保留人工确认边界。'));
        })():null;
        const guardedCard=guardedPhase?(()=>{
            const guardPassed=accuracyGuard?.production_eligible===true;
            const rows=el('div','ac-list');
            const metric=(name,b,a,target)=>rows.append(el('div','ac-row',
                stack(strong(name),text(target)),stack(text('优化前'),strong((b.rate*100).toFixed(1)+'%（'+b.n+'/'+b.d+'）')),
                stack(text('当前最佳'),strong((a.rate*100).toFixed(1)+'%（'+a.n+'/'+a.d+'）')),
                el('span','ac-diff',(a.rate-b.rate>=0?'+':'')+((a.rate-b.rate)*100).toFixed(1)+' 个百分点')));
            metric('根因服务',guardedPhase.before.proposal.service,guardedPhase.after.proposal.service,'目标 ≥ 90%');
            metric('故障机理',guardedPhase.before.proposal.mechanism,guardedPhase.after.proposal.mechanism,'目标 ≥ 85%');
            metric('两项同时命中',guardedPhase.before.proposal.joint,guardedPhase.after.proposal.joint,'目标 ≥ 80%');
            metric('执行成功',guardedPhase.execution.before,guardedPhase.execution.after,'目标 ≥ 99%');
            return card(row(title('当前最佳盲测组合'),badge(guardPassed?'统计门禁通过':'研发参考，未达发布门禁',guardPassed?'good':'warn')),
                text('在同一36例冻结盲测上融合两套真实 Qwen-Max 服务判断，并在锁定服务内执行证据覆盖二次选择。真实模型已对剩余两例完成重试，结果保持不变。'),
                rows,
                text(guardPassed
                    ? '样本隔离和统计门禁均通过，仍保留人工确认边界。'+(guardedPhase.residual_candidate_gap?.cases?' 仍有'+guardedPhase.residual_candidate_gap.cases+'例缺少可支持的候选机理，已转入候选召回审查。':'')
                    : '当前点估计达到内部目标，但统计门禁未通过，不能视为生产准确率或授权自动处置。内容重叠尚未核验，且95%置信区间下界低于目标。'+(guardedPhase.residual_candidate_gap?.cases?' 另有'+guardedPhase.residual_candidate_gap.cases+'例缺少可支持的候选机理。':'')));
        })():null;
         const publicAccuracyCard=publicAccuracy?(()=>{
             const s=publicAccuracy.after.summary;
             const before=publicAccuracy.before.precision_at_coverage;
             const liveModel=publicAccuracy.live_model_abstention;
             const enhancedLive=publicAccuracy.live_model_enhanced;
             const rows=el('div','ac-list');
             const metric=(name,value)=>rows.append(el('div','ac-row',strong(name),strong(value)));
             metric('公开事故测试集',s.total+' 例（GitHub Availability Report）');
             metric('作答覆盖率',(s.coverage.rate*100).toFixed(1)+'%（'+s.coverage.n+'/'+s.coverage.d+'）');
             metric('弃答率',(s.abstention_rate.rate*100).toFixed(1)+'%（'+s.abstention_rate.n+'/'+s.abstention_rate.d+'）');
             metric('作答精确率',(s.precision_at_coverage.rate*100).toFixed(1)+'%（'+s.precision_at_coverage.n+'/'+s.precision_at_coverage.d+'）');
             return card(row(title('公开数据独立复评'),badge('公开数据，研发参考','warn')),
                 text('使用 27 例历史公开事故做留一法可靠性校准，34 例按时间切分的公开事故只在校准置信度达到阈值时作答。'),
                 rows,
                 text('强制作答精确率 '+(before.rate*100).toFixed(1)+'%（'+before.n+'/'+before.d+'）→ 校准弃答后 '+(s.precision_at_coverage.rate*100).toFixed(1)+'%（'+s.precision_at_coverage.n+'/'+s.precision_at_coverage.d+'）。公开事故标签仅用于离线验证，不授予生产根因权限。'),
                 liveModel?text('真实 '+liveModel.model+' 弃答盲测 · 优化后回答覆盖 '+(liveModel.after.answered.rate*100).toFixed(1)+'%（'+liveModel.after.answered.n+'/'+liveModel.after.answered.d+'） · 弃答 '+(liveModel.after.abstentions.rate*100).toFixed(1)+'% · 回答集精确率 '+(liveModel.after.precision_at_coverage.rate*100).toFixed(1)+'%（'+liveModel.after.precision_at_coverage.n+'/'+liveModel.after.precision_at_coverage.d+'） · 组件 '+(liveModel.after.proposal.component.rate*100).toFixed(1)+'% · 机理 '+(liveModel.after.proposal.mechanism.rate*100).toFixed(1)+'% · 联合 '+(liveModel.after.proposal.joint.rate*100).toFixed(1)+'% · 执行 '+(liveModel.after.execution.rate*100).toFixed(1)+'%。弃答样本不计为错误，公开数据仍不代表生产 RCA。'):null,
                 liveModel?text('置信度均值 · 优化前回答 '+(liveModel.before.confidence.answered_mean??0).toFixed(2)+' · 优化后回答 '+(liveModel.after.confidence.answered_mean??0).toFixed(2)+' · 优化后弃答 '+(liveModel.after.confidence.abstained_mean??0).toFixed(2)+'。证据包包含 '+liveModel.evidence_contract.metrics+' 类指标、'+liveModel.evidence_contract.logs+' 类公开日志、'+liveModel.evidence_contract.changes+' 类变更可用性和受影响依赖清单，缺失原始时序、日志、变更事件与依赖健康证据。'):null,
                 enhancedLive?text('P0/P1/P2 增强盲测 · '+(enhancedLive.status==='blocked'?'完整调用被供应商计费状态阻断，smoke '+enhancedLive.smoke.successful+'/'+enhancedLive.smoke.requests+' 通过，未生成虚假准确率。':'已完成')+' · 两阶段诊断、证据门禁和历史一致性复核已启用。'):null,
                 text('公开信号回放 '+publicAccuracy.sources.google_status_nab_loghub.metrics+' 条指标、'+publicAccuracy.sources.google_status_nab_loghub.logs+' 条日志、'+publicAccuracy.sources.google_status_nab_loghub.incidents+' 起状态事件，HTTP 日志 '+publicAccuracy.sources.zenodo_http.requests+' 请求/'+publicAccuracy.sources.zenodo_http.minutes+' 分钟。'),
                 publicLiveStatus&&publicLiveStatus.sources?.length>=2?text('最近在线检查 · '+publicLiveStatus.ok_sources+'/'+publicLiveStatus.checked_sources+' 个公开源成功，发现 '+publicLiveStatus.active_incidents+' 起活跃事件。Google Cloud Status '+publicLiveStatus.sources[0].observation_count+' 条，GitHub Status '+publicLiveStatus.sources[1].observation_count+' 条。'):null);
         })():null;
        draw(card(row(title('诊断准确率'),button('导出汇总',()=>save(report,'paired-accuracy-v1.json'))),
            text('Qwen-Max · 2026 年 12 月 30 日 · 88 个样本，前后共 176 次调用。此页读取已保存的结果。'),
             tabs,live),blindCard,nextCard,fusionCard,normalizedCard,guardedCard,publicAccuracyCard,
            card(row(title('首条排查建议'),badge('需人工核实','warn')),
                leadRow('按证据排序',leads.retrieval),leadRow('结合模型复核',leads.reviewed),
                text('两种方法在 '+t.after.execution.d+' 例遥测上比较。模型复核后少命中 1 例，保留证据排序作为对照。排查顺序不改变确诊权限。'),
                el('details',null,el('summary',null,'查看候选覆盖与运行用量'),
                    stack(text('正确组合进入候选集 '+t.available_options.any.joint.n+' 例，其中 '+t.available_options.candidate.joint.n+' 例有候选证据，'+t.available_options.strict.joint.n+' 例满足确诊要求。'),
                        ...[t,report.public].map((d,i)=>text((i?'真实事故':'故障注入')+' · 单次 P95 耗时 '+d.before.p95_ms+' → '+d.after.p95_ms+' 毫秒，输入 Token '+d.before.tokens.input_tokens+' → '+d.after.tokens.input_tokens+'。'))))));
    }
    function fieldPage(root,ctrl,param) {
        const admin=ctrl.app.currentUser.role==='admin'&&!ctrl.app.currentUser.restricted;
        return mount(root,ctrl,(slot,load)=>{
            let source='',days=30,service='',filter='all',offset=0;
            const tabs=el('div','rr-tabs');
            const poolTab=button('样本复核',()=>ctrl.navigate('field'),'rr-tab');
            const batchesTab=button('评测批次',()=>ctrl.navigate('field/batches'),'rr-tab');
            const publicTab=button('公开事故',()=>ctrl.navigate('field/public'),'rr-tab');
            const signalsTab=button('数据回放',()=>ctrl.navigate('field/signals'),'rr-tab');
            const accuracyTab=button('诊断准确率',()=>ctrl.navigate('field/accuracy'),'rr-tab');
            tabs.append(poolTab);
            if(admin)tabs.append(batchesTab,publicTab,signalsTab,accuracyTab);
            const isAccuracy=admin && param==='accuracy';
            const isPublic=admin && param==='public';
            const isSignals=admin && /^signals(?:\/(?:metrics|logs|events|http))?$/.test(param);
            const inBatch=admin && /^batches(?:\/[0-9a-f]{32})?$/.test(param);
            poolTab.setAttribute('aria-pressed',String(!inBatch&&!isPublic&&!isSignals&&!isAccuracy));
            batchesTab.setAttribute('aria-pressed',String(inBatch));
            publicTab.setAttribute('aria-pressed',String(isPublic));
            signalsTab.setAttribute('aria-pressed',String(isSignals));
            accuracyTab.setAttribute('aria-pressed',String(isAccuracy));
            root.append(row(tabs,text(isPublic||isSignals||isAccuracy?'公开数据仅供验证，不计入企业生产验收。':'仅统计已登记来源。原通道、手动任务与离线实验不进入样本池。')),slot);
            if(isAccuracy){load(accuracyReport);return;}
            if(isSignals){
                load(async draw=>draw(await window.OnCallPublicSignals.render(save,param.split('/')[1])));
                return;
            }
            if(isPublic){publicCases(ctrl,load);return;}
            if(inBatch){
                const id=param.split('/')[1];
                if(id)batchPage(ctrl,load,id);
                else batchList(ctrl,load);
                return;
            }
            if(param && /^[a-zA-Z0-9_-]{1,64}$/.test(param)){
                const area=stack();slot.append(link('‹ 返回样本池','field'),area);
                adjudicate(ctrl,param,area,()=>adjudicate(ctrl,param,area,()=>ctrl.navigate('field')));
                return;
            }
            function refresh(start=0) {
                offset=start;
                load(async draw=>{
                    const d=await ctrl.api('field?'+new URLSearchParams({source,service,days,state:filter,offset}));
                    source=d.source;
                    const count=k=>d.counts[k]||0;
                    const search=input('精确服务名',255);
                    search.value=service;
                    const apply=()=>{service=search.value.trim();refresh();};
                    search.onkeydown=e=>{if(e.key==='Enter')apply();};
                    const query=el('div','op-tools',select('业务来源',d.sources.length?d.sources.map(s=>[s.name,s.name]):[['','暂无业务来源']],source,v=>{source=v;service='';refresh();}),
                        select('时间范围',[1,7,30,90,180].map(n=>[n,'近 '+n+' 天']),days,v=>{days=v;refresh();}),
                        search,button('查询',apply,'oc-primary'),button('重置',()=>{source='';days=30;service='';filter='all';refresh();}));
                    const intro=row(query,source?env(d.environment):text(''));
                    if(!d.sources.length){
                        draw(intro,card(title('还没有业务样本'),text('当前窗口尚无业务任务。企业验收需要 30 起独立确认的生产故障。请先正式接收业务告警，等待任务结束并发布复盘，再由另一位值班员复核。影子模式不产生任务。'),
                            admin?link('检查业务接入','business'):link('查看复盘记录','reviews')));
                        return;
                    }
                    const stats=kpis(metric('终态任务',count('all')),metric('已发布复盘',count('all')-count('unpublished')),
                        metric('待独立复核',count('pending')),metric('可用样本',count('accepted'),'已排除 '+count('excluded')));
                    const filters=el('div','rr-tabs');
                    for(const [key,t] of Object.entries(statuses)){
                        const tab=button(t+' '+count(key),()=>{filter=key;refresh();},'rr-tab');
                        tab.setAttribute('aria-pressed',String(key===filter));filters.append(tab);
                    }
                    const table=el('section','rr-table',row(filters,text('按任务接入时间排序')));
                    if(d.items.length)table.append(el('div','bf-case bf-head',...['告警与服务','时间 / 轮次','故障单号','状态','操作'].map(t=>text(t))));
                    else table.append(el('p','rr-empty','所选范围没有匹配任务'));
                    for(const item of d.items) {
                        const where=el('div','bf-review');
                        const line=el('div','bf-case',
                            stack(link(item.alert||item.id,'job/'+item.id),text(item.service)),
                            stack(text(clock(item.at)),text('尝试 '+item.attempt+(item.version?' · 复盘 v'+item.version:''))),
                            item.duplicate?badge('重复 · '+item.incident_key,'bad'):text(item.incident_key||'—'),
                            stack(badge(statuses[item.state],item.state==='accepted'?'good':item.state==='pending'?'warn':''),
                                item.state==='excluded'?text(reasons[item.reason]):null),
                            item.state==='unpublished'?link('打开复盘','reviews/'+item.id):button(item.state==='pending'?'独立复核':'查看复核',()=>{
                                if(where.childElementCount){where.replaceChildren();return;}
                                adjudicate(ctrl,item.id,where,()=>refresh(offset));
                            },'op-link'));
                        table.append(line,where);
                    }
                    const footer=row(text('共 '+d.total+' 条'),tools());
                    if(offset)footer.lastChild.append(button('上一页',()=>refresh(Math.max(0,offset-20))));
                    if(offset+20<d.total)footer.lastChild.append(button('下一页',()=>refresh(offset+20)));
                    const parts=[intro,stats];
                    const r=d.readiness;
                    if(r){
                        const meter=el('progress','bf-progress');
                        meter.max=r.minimum;meter.value=Math.min(r.minimum,r.production_confirmed);
                        meter.setAttribute('aria-label','本范围独立确认的生产事故');
                        const coverage=card(row(title('独立确认的生产事故'),badge(!r.complete_scan?'范围超限':d.environment!=='production'?'预生产不计入':r.remaining?'还差 '+r.remaining+' 例':r.observations_needed?'观测不足':'达到样本量',r.complete_scan&&!r.observations_needed?'good':'warn')),
                            row(strong(r.production_confirmed+' / '+r.minimum+' 例'),meter),
                            text('含有效观测的生产事故 '+r.production_observed+' / '+r.minimum+' · 当前范围已确认 '+r.confirmed+' · 误报 '+r.false_alarm+' · 未查明 '+r.unknown+' · 重复 '+r.duplicate_rows+' 条 · 缺观测 '+r.without_observations+' · 缺来源绑定 '+r.missing_binding));
                        if(!r.complete_scan)coverage.append(text('仅核对前 10000 项，缩小窗口后再判断缺口。'));
                        parts.push(coverage);
                    }
                    if(admin){
                        const controls=tools();const info=stack(strong('冻结本次样本范围'),
                            text(d.source+' · '+(d.service||'全部服务')+' · 近 '+d.days+' 天'),
                            text(d.blocked||'将纳入所选来源、服务和时间内全部已复核样本，不受下方状态筛选和分页影响。'));
                        if(!d.blocked){
                            const create=button('创建评测批次',()=>{
                                controls.replaceChildren(button('取消',()=>controls.replaceChildren(create)),button('确认冻结 '+count('accepted')+' 例',async e=>{
                                    e.currentTarget.disabled=true;
                                    try{
                                        const r=await ctrl.api('field/batches',{source:d.source,days:d.days,service:d.service,digest:d.digest});
                                        if(slot.isConnected)ctrl.navigate('field/batches/'+r.id);
                                    }catch(err){controls.replaceChildren(text(problem(err)),button('刷新',()=>refresh()));}
                                },'oc-primary'));
                            },'oc-primary');
                            controls.append(create);
                        }
                        parts.push(el('div','bf-callout',info,controls));
                    }else if(d.truncated) parts.push(text('超过 10000 个任务，请缩短窗口或筛选服务。'));
                    draw(...parts,table,footer);
                });
            }
            refresh();
        });
    }
    function batchList(ctrl,load,offset=0) {
        load(async draw=>{
            const d=await ctrl.api('field/batches?offset='+offset);
            const list=el('section','rr-table',row(title('已冻结批次'),text('基线为当时发布复盘中的诊断预测')));
            if(!d.items.length)list.append(el('p','rr-empty','暂无评测批次，请先完成独立复核并冻结样本'));
            for(const b of d.items)list.append(el('div','bf-batch',
                stack(link(b.source+' · '+(b.service||'全部服务'),'field/batches/'+b.id),text(clock(b.created_at)+' · '+b.id.slice(0,12))),
                env(b.environment),text(b.summary.total+' 例 · 服务命中 '+fmt(b.summary.service_hit)),gateLabel(b.summary),
                link('查看与对照','field/batches/'+b.id)));
            const pager=tools();
            if(offset)pager.append(button('上一页',()=>batchList(ctrl,load,offset-30)));
            if(d.more)pager.append(button('下一页',()=>batchList(ctrl,load,offset+30)));
            draw(list,pager);
        });
    }
    const qualityRows={label_coverage:'可评分标签',coverage:'预测提交率',service_hit:'根因服务命中',fault_hit:'服务与机理命中',
        candidate_hit:'候选服务命中',wrong_diagnosis:'错误确诊',false_alarm_hit:'误报识别'};
    function quality(summary,candidate) {
        const cell=r=>el('span',null,r?.d?fmt(r)+'  ('+r.n+'/'+r.d+')':'—');
        const table=stack();
        table.classList.add('bf-quality');
        table.append(el('div','bf-measure',strong('指标'),strong('冻结基线'),strong('候选版本')));
        for(const [key,t] of Object.entries(qualityRows))table.append(el('div','bf-measure',text(t),cell(summary[key]),cell(candidate?.[key])));
        for(const [key,t] of [['missing','未提交'],['failed','执行失败'],['abstained','未确诊']])table.append(el('div','bf-measure',text(t),String(summary[key]),String(candidate?.[key]??'—')));
        table.append(el('div','bf-measure',text('耗时 P95'),text(summary.latency_ms?.p95!=null?summary.latency_ms.p95+' ms':'—'),
            text(candidate?.latency_ms?.p95!=null?candidate.latency_ms.p95+' ms':'—')));
        return table;
    }
    function batchPage(ctrl,load,id) {
        const base='field/batches/'+id;
        load(async draw=>{
            const b=await ctrl.api(base),s=b.summary;
            const header=row(stack(link('‹ 所有批次','field/batches'),tools(title(b.source+' · '+(b.service||'全部服务')),env(b.environment)),
                text('冻结于 '+clock(b.created_at)+' · '+b.id)),tools(text('基线'),gateLabel(s)));
            const counts=b.roster.counts;
            const stats=kpis(metric('入选 / 范围内任务',s.total+' / '+counts.all),metric('已确认根因',s.confirmed),
                metric('误报',s.false_alarm),metric('尚未查明',s.unknown));
            const output=stack();
            const downloads=tools();
            for (const [part,t] of [['questions','盲测题目'],['template','预测模板'],['answers','内部答案'],['baseline','冻结基线']]) {
                downloads.append(button(t,async()=>{
                    try{
                        const app=ctrl.app;
                        const response=await app.authFetch('/api/aiops/'+base+'/files/'+part,{
                            credentials:'same-origin',cache:'no-store',headers:app.getRequestHeaders()
                        });
                        app.ensureAuthenticated(response);
                        if(!response.ok)throw new Error('无法下载批次文件');
                        // Preserve the serializer's float representation for the signed-off dataset digest.
                        save(await response.blob(),id+'-'+part+'.json');
                    }
                    catch(e){output.replaceChildren(text(problem(e)));}
                }));
            }
            const feedback=stack();feedback.setAttribute('role','status');
            const release=input('版本号，如 agent-v2',64);
            const file=el('input');file.type='file';file.accept='.json,application/json';file.setAttribute('aria-label','候选结果文件');file.className='bf-file';
            const submit=button('提交并对照',async()=>{
                const key=release.value.trim(),f=file.files[0];
                if(!key||!f||f.size>2097152){feedback.replaceChildren(text('请提供版本号和不超过 2 MiB 的 JSON 预测结果。'));return;}
                submit.disabled=true;
                try{
                    const result=await raw(ctrl,base+'/runs/'+encodeURIComponent(key),f);
                    if(!report.isConnected)return;
                    if(!Array.from(versions.options).some(opt=>opt.value===key))versions.add(new Option(key,key));
                    versions.value=key;show(result);feedback.replaceChildren(text('对照已保存，版本不可覆盖。'));
                }catch(e){feedback.replaceChildren(text(e.message));}finally{submit.disabled=false;}
            },'oc-primary');
            const files=card(title('盲测文件与版本对照'),text('评测方只接收题目与预测模板。答案、基线和原始任务链接限内部核验，不要提供给候选模型。'),
                downloads,output,el('div','op-tools',release,file,submit),feedback);
            const report=el('div','op-stack');
            let versionSerial=0;
            const versions=select('查看历史版本',[['','只看基线'],...b.runs.map(r=>[r.release,r.release])],b.runs[0]?.release||'',read);
            async function read(){
                const serial=++versionSerial;
                try {
                    const data=versions.value?await ctrl.api(base+'/runs/'+encodeURIComponent(versions.value)):null;
                    if(serial===versionSerial)show(data);
                } catch(e){if(serial===versionSerial)report.replaceChildren(text(problem(e)));}
            }
            function show(data) {
                versionSerial++;
                const first=card(row(title('同批次评分'),data?gateLabel(data.candidate):gateLabel(s)),
                    text('最少 30 例已确认根因。比率显示分子与分母，缺失样本保留在评测中。'),
                    quality(s,data?.candidate));
                if(data){
                    const p=data.paired;
                    first.append(tools(badge('改善 '+p.improved,'good'),badge('退步 '+p.regressed,p.regressed?'bad':''),badge('不变 '+p.unchanged),
                        button('导出对照结果',()=>save(data,id+'-comparison.json'),'op-link')));
                }
                const drill=el('details','op-card bf-card',el('summary',null,'样本追溯 · '+s.total+' 例'));
                const diffs=new Map(data?.cases.map(c=>[c.case_id,c]));
                for(const [key,item] of Object.entries(b.roster.cases)){
                    const diff=diffs.get(key);
                    drill.append(row(tools(link(key.slice(0,10),'job/'+item.id),text('第 '+item.attempt+' 轮 · 复盘 v'+item.review+' · 复核 v'+item.decision)),
                        diff?badge(diff.baseline+' → '+diff.candidate,diff.change==='regressed'?'bad':diff.change==='improved'?'good':''):null));
                }
                const check=stack(text('正在核验生产样本与版本…'));
                report.replaceChildren(check,first,drill);
                const release=versions.value;
                ctrl.api(base+'/acceptance'+(release?'?release='+encodeURIComponent(release):'')).then(d=>{
                    if(!check.isConnected)return;
                    check.replaceChildren(card(row(tools(title('企业评测验收'),badge(d.ready?'通过':'待核查',d.ready?'good':'warn')),
                        button('导出验收记录',()=>save(d,id+'-acceptance.json'),'op-link')),
                        text('生产已确认 '+d.production_confirmed+' / '+d.minimum+' · 其中含观测 '+d.production_observed+' · 版本失效 '+d.stale+' · 目录变更 '+d.changed_revision+' · 缺少有效观测 '+d.without_observations),
                        text(d.reasons.join(' · ')||'当前版本满足样本量与质量门槛，请结合逐例结果和现场容量决定是否放量。')));
                }).catch(e=>check.replaceChildren(text('无法完成企业评测验收。'+problem(e))));
            }
            draw(header,stats,files,row(title('评测结果'),el('div','op-tools',versions)),report);
            await read();
        });
    }
    window.OnCallBusiness={mount:sources};
    window.OnCallField={mount:fieldPage};
})();
