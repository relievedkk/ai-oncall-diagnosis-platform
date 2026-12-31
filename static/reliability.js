/* Operator views. Text-only rendering for labels, reasons and telemetry. */
(() => {
    'use strict';
    function el(tag, cls, ...items) {
        const node = document.createElement(tag);
        if (cls) node.className = cls;
        node.append(...items.filter(v => v != null));
        return node;
    }
    const note = text => el('span', 'op-note', text);
    const headings = (cls, ...labels) => el('div','rr-grid rr-hd '+cls, ...labels.map(title=>el('span',null,title)));
    const row = (...items) => el('div', 'op-row', ...items);
    const tools = (...items) => el('div', 'op-buttons', ...items);
    const stack = (...items) => el('div', 'rr-stack', ...items);
    const tag = (text, tone='') => el('span', 'rr-tag ' + tone, text);
    const dt = value => new Date(value).toLocaleString('zh-CN', {
        month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit', second:'2-digit', hour12:false
    });
    const link = (text, route) => {
        const a = el('a', 'op-link', text);
        a.href = '#' + route;
        return a;
    };
    const btn = (text, click, cls='oc-secondary') => {
        const b = el('button', cls, text);
        b.type = 'button';
        b.onclick = click;
        return b;
    };
    function select(label, options, value, change) {
        const box = el('select');
        box.setAttribute('aria-label', label);
        options.forEach(([key, text]) => box.add(new Option(text, key)));
        box.value = String(value);
        box.onchange = () => change?.(box.value);
        return box;
    }
    const stats = values => el('section', 'rr-stats', ...values.map(([label, value, cls]) =>
        stack(note(label), el('strong',cls,value))));
    const fmt = (v,suffix='') => v == null ? '—' : Number(v.toFixed(5)).toLocaleString('zh-CN',{maximumFractionDigits:5}) + suffix;
    const state = key => ({
        completed:'完成', failed:'失败', interrupted:'中断', queued:'排队中', running:'执行中',
        dead_lettered:'转入死信', retrying:'等待重试', published:'已发送', publishing:'发送中',
        pending:'待处理', resolved:'已恢复', observed:'已采集', ok:'成功', error:'错误',
        lease_lost:'失去租约', incomplete:'未完成', rate_limited:'限流', skipped:'跳过', approved:'已审批'
    })[key] || key;
    const states = {ok:'达标', exhausted:'超出预算', no_data:'暂无样本', insufficient:'样本不足',
                    unavailable:'监控不可用',partial:'数据不完整',demo:'演练数据'};
    const statusTone = key => ['ok','completed','published','resolved'].includes(key) ? 'good'
        : ['critical','exhausted','error','failed','dead_lettered','rate_limited'].includes(key) ? 'bad'
        : ['warning','insufficient','retrying','lease_lost'].includes(key) ? 'warn' : '';
    const label = key => tag(states[key] || state(key),statusTone(key));
    function httpReading(data) {
        if (data.reason==='mixed_sources') {
            return tools(tag('来源混杂','warn'),note('查询同时包含业务和回放流量。已跳过预算计算，请按来源分开采集。'));
        }
        if (data.total==null || data.state==='no_data') {
            return tools(label(data.state),note('没有可信的 HTTP 样本，不能据此判断服务是否达标。'));
        }
        const demo=data.state==='demo'||data.is_demo;
        const target=demo?'演练数据不计入业务预算。':
            '目标 '+data.target+'% · 最少 '+fmt(data.minimum)+' 次 · 剩余预算 '+fmt(data.remaining,' 次');
        const body=stack(tools(demo?tag('演练数据','warn'):label(data.state),
            note('HTTP 非 5xx 占比 '+fmt(data.actual,'%')+' · 估算请求 '+fmt(data.total)+' 次')),note(target));
        if (data.by_class && data.special_statuses) {
            const counts=data.by_class, special=data.special_statuses;
            body.append(note('4xx 约 '+fmt(counts['4xx'])+' 次，其中 444 约 '+fmt(special['444'])+
                ' 次，499 约 '+fmt(special['499'])+' 次。5xx 约 '+fmt(counts['5xx'])+' 次。'));
            if (special['444']>0 || special['499']>0) {
                body.append(note('非 5xx 统计包含 444、499。请结合网关规则和客户端体验排查连接中断。'));
            }
        }
        return body;
    }
    function loader(root, ctrl, render) {
        let generation = 0;
        const slot = el('div','op-stack');
        slot.setAttribute('aria-live','polite');
        async function load(path, draw) {
            const id = ++generation;
            slot.setAttribute('aria-busy','true');
            slot.replaceChildren(note('正在读取数据…'));
            try {
                const data = await ctrl.api(path);
                if (generation === id) draw(data, slot);
            } catch (e) {
                if (generation === id) slot.replaceChildren(row(note(e.status ? e.message : '读取失败，请重试'),btn('重试',()=>load(path,draw))));
            } finally {
                if (generation === id) slot.removeAttribute('aria-busy');
            }
        }
        render(load, slot);
        return () => { generation++; };
    }

    function mountIncidents(root, ctrl) {
        return loader(root, ctrl, (load, slot) => {
            let view = 'active', hours=24, windowSize=15, q='', offset=0;
            const limit=20;
            const input=el('input');
            input.placeholder='搜索服务、规则或实例';
            input.type='search';
            input.setAttribute('aria-label',input.placeholder);
            input.maxLength=100;
            const query=()=>{ q=input.value.trim(); refresh(); };
            const filters = el('form','op-tools',input, btn('查询', query,'oc-primary'),
                select('归组窗口',[5,15,30,60].map(v=>[v,v+' 分钟归组']),windowSize,v=>{windowSize=v;refresh();}),
                select('恢复历史',[24,72,168,720].map(v=>[v,'恢复历史 '+v/24+' 天']),hours,v=>{hours=v;refresh();}));
            filters.onsubmit = e => {e.preventDefault();query();};
            root.append(row(stack(el('h2',null,'告警事件'),note('同服务、同规则按首次接入时间归组。未恢复告警不受历史范围限制。')),
                        btn('刷新',()=>refresh(offset))),filters,slot);
            slot.classList.add('rr-content');
            function refresh(position=0) {
                offset=position;
                load('incidents?'+new URLSearchParams({view,hours,window:windowSize,q,offset,limit}), draw);
            }
            function draw(d, box) {
                const tabs = el('div','rr-tabs');
                for (const [id,name] of [['active','待关注'],['muted','已静默'],['resolved','已恢复'],['all','全部']]) {
                    const tab = btn(name+'  '+(d.counts[id]||0),()=>{view=id;refresh();},'rr-tab');
                    tab.setAttribute('aria-pressed',String(view===id));
                    tabs.append(tab);
                }
                const table = el('section','rr-table', row(tabs,note('更新于 '+dt(d.as_of))));
                box.replaceChildren(stats([['收到通知',fmt(d.notifications)],['告警周期',fmt(d.periods)],
                         ['归组后',fmt(d.counts.all)],['严重未恢复',fmt(d.critical),'bad']]));
                if (d.truncated) box.append(tag('仅计算优先级排序后的 '+d.scope_limit+' 条记录，请在工作台核对其余任务。','warn'));
                box.append(table);
                if(!d.items.length) table.append(el('p','rr-empty','此范围暂无匹配的告警'));
                else table.append(headings('','告警规则与服务','优先级','周期 / 通知','最近接入','关联与操作'));
                for (const g of d.items) {
                    const details = el('details','rr-group');
                    const title = stack(el('strong',null,g.rule || '未命名告警'),note(g.service+(g.source?' · '+g.source:'')));
                    const flags = g.view==='muted'?tag('已静默'):g.resolved?tag('已恢复','good'):null;
                    details.append(el('summary','rr-grid',title,tools(tag(g.severity,statusTone(g.severity)),flags),
                        el('span',null,g.jobs.length+' / '+g.notifications),note(dt(g.last)),
                        el('span','rr-toggle',g.links.length?g.links.length+' 个关联':'查看明细')));
                    const inner=el('div','rr-inside');
                    const actions = tools(link('主告警','job/'+g.lead),link('执行链路','reliability/'+g.lead),
                                         link('服务监控','services/'+encodeURIComponent(g.service)));
                    const area=el('div','rr-stack');
                    if (g.rule) actions.append(btn('静默记录',()=>showHistory(g,area),'op-link'));
                    if (d.can_write && (g.mutable || g.silence.active)) actions.append(
                        btn(g.silence.active?'解除静默':'临时静默',()=>edit(g,area),'oc-secondary'));
                    inner.append(row(actions,note('首次接入 '+dt(g.start))));
                    if (g.silence.active) inner.append(note('规则静默至 '+dt(g.silence.expires_at)+' · '+g.silence.actor+' · '+g.silence.reason+
                        (g.view==='active'?' · 当前组含不可静默告警，继续展示':'')));
                    inner.append(area);
                    if(g.links.length) {
                        const links=stack(note('依赖关系与接入时间相近，仅供排查。沿依赖方向最多展示三跳。'));
                        for(const rel of g.links) {
                            const path = rel.relation==='consumer' ? [...rel.path].reverse() : rel.path;
                            const diff = rel.delta_seconds;
                            links.append(tools(tag(rel.relation==='consumer'?'调用方':'依赖方'),
                                link(path.join(' → '),'job/'+rel.job),note(!diff?'同时接入':(diff>0?'晚 ':'早 ')+Math.abs(diff)+' 秒')));
                        }
                        inner.append(links);
                    }
                    for(const j of g.jobs) inner.append(row(
                        tools(tag(j.severity,statusTone(j.severity)),link(j.instance||j.id,'job/'+j.id),note(state(j.status)+' · '+j.notifications+' 次通知')),
                        tools(note(j.resolved_at?'恢复于 '+dt(j.resolved_at):dt(j.created_at)),link('追踪','reliability/'+j.id))));
                    details.append(inner);
                    table.append(details);
                }
                if (offset || d.total>limit) {
                    const prev=btn('上一页',()=>refresh(Math.max(0,offset-limit)));
                    prev.disabled=!offset;
                    const next=btn('下一页',()=>refresh(offset+limit));
                    next.disabled=offset+limit>=d.total;
                    box.append(row(note('共 '+d.total+' 组'),tools(prev,next)));
                }
            }
            async function showHistory(g,area) {
                const list=stack(note('最近 50 次操作'));
                area.replaceChildren(list);
                try {
                    const data=await ctrl.api('jobs/'+g.lead+'/silence');
                    if (!data.items.length) list.append(note('暂无静默记录'));
                    for(const item of data.items) list.append(note(dt(item.created_at)+' · '+item.actor+' · '+
                        (item.created_at===item.expires_at?'解除':'静默至 '+dt(item.expires_at))+' · '+item.reason));
                } catch(e) { list.append(note(e.message)); }
            }
            function edit(g,area) {
                const lift=g.silence.active;
                const reason=el('input');
                reason.maxLength=300;
                reason.placeholder='填写原因，最多 300 字';
                reason.setAttribute('aria-label','操作原因');
                const duration=select('静默时长',[15,30,60,120].map(v=>[v,v+' 分钟']),30);
                const feedback=note('');
                const submit=btn(lift?'确认解除':'确认静默',async()=>{
                    if(!reason.value.trim()){ feedback.textContent='请填写操作原因';return; }
                    submit.disabled=true;
                    try {
                        await ctrl.api('jobs/'+g.lead+'/silence',{version:g.silence.version,minutes:lift?0:Number(duration.value),reason:reason.value.trim()});
                        if (!root.isConnected) return;
                        view=lift?'active':'muted';
                        refresh();
                    } catch(e) {
                        feedback.textContent=e.status===409?'状态已变化，请刷新后复核':e.message;
                        submit.disabled=false;
                    }
                },'oc-primary');
                area.replaceChildren(note((g.source||'原接入通道')+' · '+g.service+' / '+g.rule+' 的所有实例。只影响本页 warning 和 info 展示，告警接收、通知与诊断保持运行。'),
                    el('div','op-tools',lift?null:duration,reason,submit,btn('取消',()=>area.replaceChildren())),feedback);
                reason.focus();
            }
            refresh();
        });
    }

    function mountReliability(root,ctrl,id) {
        return loader(root,ctrl,(load,slot)=>{
            if(id) {
                const refresh=()=>load('jobs/'+id+'/trace',trace);
                root.append(row(tools(link('‹ 服务目标','reliability'),link('打开诊断','job/'+id)),btn('刷新',refresh)),slot);
                refresh();
                return;
            }
            let days=30, service='';
            const refresh=()=>load('slo?'+new URLSearchParams({days,service}),draw);
            const search=el('input');
            search.type='search';
            search.maxLength=255;
            search.placeholder='精确服务名';
            search.setAttribute('aria-label','精确服务名');
            const filter=()=>{service=search.value.trim();refresh();};
            search.onkeydown=e=>{if(e.key==='Enter')filter();};
            root.append(row(stack(el('h2',null,'服务可靠性目标'),note('统计生产来源和原通道的自动诊断，排除预生产。超时、失败和死信消耗预算，时限内尚未完成的任务暂不计入。')),
                       el('div','op-tools',search,select('统计天数',[1,7,14,30,90].map(d=>[d,'近 '+d+' 天']),days,v=>{days=v;filter();}),
                       btn('查询',filter,'oc-primary'),btn('重置',()=>{search.value='';filter();}))),slot);
            function draw(data,box) {
                const items=data.items;
                const n=key=>items.filter(i=>i.state===key).length;
                const table=el('section','rr-table',row(el('h2',null,'诊断按时完成率'),note('更新于 '+dt(data.as_of))));
                box.replaceChildren(stats([['服务数',items.length],['达标',n('ok'),'good'],['超出预算',n('exhausted'),'bad'],
                    ['样本不足或缺测',items.length-n('ok')-n('exhausted')]]));
                if(data.truncated) box.append(tag('窗口超过 '+data.limit+' 个任务，暂不判断达标，请筛选单个服务或缩短时间范围。','warn'));
                box.append(table);
                if(!items.length) table.append(el('p','rr-empty','暂无可见服务或诊断数据'));
                else table.append(headings('rr-slo','服务 / 目标','完成率','超时或失败 / 样本','剩余预算 · 次','完成耗时 P95','评估'));
                for (const item of items) {
                    const details=el('details','rr-group');
                    const meter=el('progress');
                    meter.max=100;
                    meter.value=item.actual??0;
                    meter.setAttribute('aria-label','按时完成率');
                    details.append(el('summary','rr-grid rr-slo',
                        stack(el('strong',null,item.service),note(item.deadline+' 秒内 ≥ '+item.target+'%')),
                        stack(el('span',null,fmt(item.actual,'%')),item.actual==null?null:meter),
                        el('span',null,item.bad+' / '+item.total),el('span',item.remaining<0?'bad':'',fmt(item.remaining)),
                        el('span',null,fmt(item.latency.p95,' 秒')),tools(label(item.state),el('span','rr-toggle'))));
                    const u=item.usage;
                    const inner=el('div','rr-inside',
                        tools(note('最少 '+item.minimum+' 个样本'),note('等待完成 '+item.pending),note('预算消耗速率 '+fmt(item.burn,' 倍')),
                              note('P95 取自 '+item.latency.n+' 个已完成任务')),
                        note('模型调用 '+(u.model_calls||0)+' 次 · 有用量 '+(u.metered_calls||0)+' 次 · 已观测成本 '+
                             (item.cost.observed_cny==null?'未估算':'¥'+item.cost.observed_cny+(item.cost.complete?'':'（部分）'))));
                    const actions=tools(link('服务监控','services/'+encodeURIComponent(item.service)));
                    if (item.latest) actions.append(link('最近一次执行链路','reliability/'+item.latest));
                    inner.append(actions);
                    if(item.availability) {
                        const live=stack();
                        const request=btn('查询 HTTP 可用性',async()=>{
                            request.disabled=true;
                            live.replaceChildren(note('正在查询 Prometheus…'));
                            try {
                                const d=await ctrl.api('availability?'+new URLSearchParams({service:item.service,days:data.days}));
                                live.replaceChildren(httpReading(d));
                            } catch(e) {live.replaceChildren(note(e.message));}
                            finally {request.disabled=false;}
                        });
                        actions.append(request);
                        inner.append(live);
                    }
                    if(item.bad) inner.append(note('最近消耗预算的任务，最多展示 10 条'));
                    for (const j of item.failures) inner.append(row(tools(note(dt(j.created_at)),link(j.rule||j.id,'job/'+j.id),
                        note(j.status==='completed'?'超时或缺少完成时间':state(j.status))),link('追踪','reliability/'+j.id)));
                    details.append(inner);
                    table.append(details);
                }
                box.append(note('预算按样本量 ×（1 − 目标完成率）减去超时或失败次数计算。消耗速率超过 1 倍表示已超支。展开服务可查看缺口及模型用量。'));
            }
            refresh();
        });
    }

    function trace(data,slot) {
        const models=data.models;
        const names={ingest:'接入', resolved:'恢复', publish:'投递', execute:'执行', model:'模型', step:'诊断步骤',
                     evidence:'证据',action:'处置',approval:'审批'};
        const track=el('section','rr-table',row(el('h2',null,'执行时间线'),note('本地时间 · '+data.spans.length+' 条记录')));
        slot.replaceChildren(row(stack(el('h2',null,(data.rule||'手动诊断')+' · '+data.service),el('code','rr-code','Trace ID  '+data.trace_id)),label(data.status)),
            stats([['执行尝试',data.attempt_count],['模型调用',models.model_calls],['观测到的调用错误',models.errors,'bad'],
                   ['模型时延 P95',fmt(models.latency_ms.p95,' ms')]]),
            note('调用记录 '+models.observed+' 条 · 返回用量 '+models.metered_calls+' 次 · 输入 '+fmt(models.input_tokens)+' / 输出 '+fmt(models.output_tokens)+
                 ' tokens · 已观测成本 '+(models.cost.observed_cny==null?'未估算':'¥'+models.cost.observed_cny+(models.cost.complete?'':'（部分）'))));
        if (data.clipped.length || data.attempt_count>50 || models.model_calls>models.observed) slot.append(note('部分链路缺少明细，可能处于执行中、超出保留范围或早于采集版本。'));
        slot.append(track);
        const start=Date.parse(data.spans[0].at);
        for(const s of data.spans) {
            const details=el('details','rr-group');
            const title=s.kind==='execute'?(s.legacy?'历史执行汇总':'第 '+s.label+' 次尝试'):s.label;
            details.append(el('summary','rr-grid rr-span',stack(note(dt(s.at)),note('+'+fmt((Date.parse(s.at)-start)/1000,' s'))),
                tools(el('b',null,names[s.kind]),el('span',null,title)),el('span',null,fmt(s.duration_ms,' ms')),
                tools(label(s.status),el('span','rr-toggle'))));
            const inner=el('div','rr-inside',el('code','rr-code','Span ID  '+s.id+'   ·   Parent  '+(s.parent||'—')));
            if(s.kind==='model') inner.append(note('输入 '+fmt(s.input_tokens)+' / 输出 '+fmt(s.output_tokens)+' tokens'));
            if(s.kind==='publish') inner.append(note('投递尝试 '+s.deliveries+' 次'));
            if(s.action_id) inner.append(link('打开处置单','remediation/'+s.action_id));
            details.append(inner);
            track.append(details);
        }
    }
    window.OnCallIncidents = {mount:mountIncidents};
    window.OnCallReliability = {mount:mountReliability};
})();
