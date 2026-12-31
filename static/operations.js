/* Incident reviews and diagnosis quality. Never persist drafts or raw evidence in the browser. */
(() => {
    'use strict';
    const statuses = {completed:'执行完成',failed:'执行失败',dead_lettered:'已转死信',interrupted:'已中断'};
    const outcomes = {diagnosed:'给出诊断',insufficient_evidence:'证据不足',dependency_failed:'依赖失败',
        budget_exhausted:'预算耗尽',no_active_alerts:'无活跃告警',legacy_unverified:'旧报告未校验',unreported:'无结构化结论'};
    const findings = {unknown:'尚未查明',confirmed:'已确认根因',false_alarm:'误报'};
    const proof = {failed:'工具错误',missing:'无有效数据',observed:'有效观测',demo:'演示数据'};
    const node = (tag, text, cls) => {
        const el = document.createElement(tag);
        if (cls) el.className = cls;
        if (text != null) el.textContent = text;
        return el;
    };
    const box = (cls,...items) => {
        const el = node('div',null,cls);
        el.append(...items);
        return el;
    };
    const note = text => node('p',text,'op-note');
    const title = text => node('h2',text);
    const date = raw => OnCallWorkspace.date(raw,true);
    const percent = (hit,n) => n ? Number((100 * hit / n).toFixed(1)) + '%' : '未评估';
    const label = (map,key) => Object.hasOwn(map,key) ? map[key] : '—';
    const btn = (text,click,cls='oc-secondary') => {
        const b = node('button',text,cls);
        b.type='button';
        b.onclick=click;
        return b;
    };
    function input(name,value,max,placeholder='',kind='text') {
        const el = node(kind==='area'?'textarea':'input');
        if (kind !== 'area') el.type=kind;
        el.maxLength=max;
        el.value=value || '';
        el.name=name;
        el.placeholder=placeholder;
        el.autocomplete='off';
        el.setAttribute('aria-label',placeholder || name);
        return el;
    }
    function options(name,values,current) {
        const el = node('select');
        el.setAttribute('aria-label',name);
        for (const [value,text] of Object.entries(values)) el.add(new Option(text,value));
        el.value=current;
        return el;
    }
    function field(text,control) {
        const el=node('label',null,'op-field');
        control.setAttribute('aria-label',text);
        el.append(node('span',text),control);
        return el;
    }
    const fail = (parent,e,retry) => parent.replaceChildren(box('op-card',title(
        e.status === 403 ? '当前账号无查看权限' : e.status === 404 ? '未找到任务或复盘版本' : '读取失败，请重试'
    ), btn('重新加载',retry)));
    const timeLabel = seconds => seconds == null ? '—' : seconds < 60 ? seconds+' 秒' :
        seconds < 3600 ? +(seconds/60).toFixed(1)+' 分钟' : +(seconds/3600).toFixed(1)+' 小时';
    function listView(root,ctrl,analysis) {
        let generation=0;
        ctrl.reviewFilters ??= {days:30,service:'',state:'all',offset:0};
        const filter=ctrl.reviewFilters;
        const form=node('form',null,'op-tools');
        const days=options('统计范围',{1:'最近 24 小时',7:'最近 7 天',30:'最近 30 天',90:'最近 90 天'},filter.days);
        const state=options('复盘状态',{all:'全部终态任务',pending:'待复盘',draft:'草稿',published:'已发布',scored:'有已发布版本',unpublished:'未发布复盘',wrong:'错误确诊',missed:'确认根因未命中'},filter.state);
        const service=input('service',filter.service,255,'按服务标识精确筛选','search');
        const body=box('op-flow');
        const submit=btn('查询');
        submit.type='submit';
        form.append(days,service);
        if (!analysis) form.append(state);
        form.append(submit,btn('重置',()=>{days.value='30';service.value='';state.value='all';apply();},'op-link'));
        const heading=box('op-row',title(analysis?'诊断效果与运行成本':'复盘记录'),form);
        root.replaceChildren(heading,body);
        function apply() {
            Object.assign(filter,{days:days.value,service:service.value.trim(),offset:0,state:state.value});
            load();
        }
        form.onsubmit=e=>{e.preventDefault();apply();};
        days.onchange=state.onchange=apply;
        const page = delta => {filter.offset+=delta;load();root.parentNode.scrollTop=0;};
        async function load() {
            const ticket=++generation;
            body.replaceChildren(note('正在读取任务…'));
            const params=new URLSearchParams({days:filter.days,service:filter.service});
            if (!analysis) {
                params.set('state',filter.state);
                params.set('offset',filter.offset);
            }
            try {
                const data=await ctrl.api((analysis?'insights?':'reviews?')+params);
                if (ticket!==generation) return;
                body.replaceChildren();
                if (analysis) return renderInsights(body,ctrl,data);
                if (!data.items.length && filter.offset) {filter.offset=0;return load();}
                if (!data.items.length) {
                    body.append(box('op-card',title('没有符合条件的终态任务'),note('调整时间或状态筛选。排队中、诊断中和重试中的任务暂不开放复盘。')));
                    return;
                }
                const card=box('op-card op-queue');
                const list=box('op-list');
                list.append(box('op-item op-columns',...['任务 / 服务','执行状态','复盘进度','改进项','操作'].map(n=>node('span',n))));
                for (const item of data.items) {
                    const go=()=>ctrl.navigate('reviews/'+item.diagnosis_id);
                    const name=item.trigger==='manual'?'手动告警诊断':item.alert_name || item.service;
                    const stage=item.published?'已发布':item.version?'草稿':'待复盘';
                    const reason=item.actor_name ? item.actor_name+' · v'+item.version : '未填写';
                    const overdue=item.open_actions.filter(a=>new Date(a.due+'T23:59:59.999') < new Date()).length;
                    const action=box('op-stack',node('span',overdue ? overdue+' 项逾期' : item.open_actions.length ? item.open_actions.length+' 项未完成' : '—',overdue?'op-bad':''));
                    if(item.open_actions.length) action.append(note(item.open_actions[0].owner+' · '+item.open_actions[0].due));
                    const edit=item.published?'查看复盘':item.version?'查看草稿':ctrl.app.currentUser.role==='viewer'?'查看详情':'填写复盘';
                    list.append(box('op-item',
                        box('op-stack',btn(name,go,'op-link'),note(item.service+' · '+date(item.created_at))),
                        node('span',label(statuses,item.status),item.status==='completed'?'':'op-bad'),
                        box('op-stack',node('span',stage,item.published?'op-good':''),note(reason)),
                        action,btn(edit,go,'op-link')));
                }
                const prev=btn('上一页',()=>page(-data.limit)),next=btn('下一页',()=>page(data.limit));
                prev.disabled=!data.offset;
                next.disabled=data.total<=data.offset+data.limit;
                card.append(list,box('op-row',note('共 '+data.total+' 条 · 第 '+(1+Math.floor(data.offset/data.limit))+' 页'),box('op-buttons',prev,next)));
                body.append(card);
            } catch (e) {if(ticket===generation) fail(body,e,load);}
        }
        load();
        return ()=>generation++;
    }

    const stat=(name,value,hint,tone='')=>box('op-card op-stat '+tone,
        node('span',name),node('strong',value),note(hint));
    function metric(name,hit,total) {
        const graph=node('progress');
        graph.max=total || 1;
        graph.value=hit;
        graph.setAttribute('aria-label',name);
        return box('op-bar',node('span',name),graph,
            node('b',percent(hit,total)),note(hit+' / '+total));
    }
    function renderInsights(body,ctrl,data) {
        const c=data.counts;
        if (!data.n) {
            body.append(box('op-card',title('所选范围没有任务'),note('选择更长的时间范围或清除服务筛选。')));
            return;
        }
        if(data.truncated) body.append(note('样本超过查询上限，下方所有指标仅涵盖最近 '+data.n+' 个任务。请缩短时间范围。'));
        const ratio=(a,b)=>a+' / '+b+' 条';
        const jump=(state='scored')=>{Object.assign(ctrl.reviewFilters,{state,offset:0});ctrl.navigate('reviews');};
        body.append(box('op-stats',
            stat('可见任务',data.n.toLocaleString(),c.terminal+' 条终态 · '+c.retried+' 条有重试'),
            stat('复盘覆盖率',percent(c.published,c.terminal),'已发布 '+ratio(c.published,c.terminal)),
            stat('服务与机理均命中',percent(c.exact,c.confirmed),'人工确认 '+ratio(c.exact,c.confirmed),'op-good'),
            stat('错误确诊率',percent(c.wrong,c.issued),'可判定的明确诊断 '+ratio(c.wrong,c.issued),c.wrong?'op-bad':'')));
        const quality=box('op-card',box('op-row',title('根因判断'),btn('回查样本',()=>jump(),'op-link')),
            metric('候选含正确服务',c.candidate_hit,c.confirmed),
            metric('首选服务命中',c.service_hit,c.confirmed),
            metric('服务与机理命中',c.exact,c.confirmed),
            note('以人工确认的 '+c.confirmed+' 条为分母，失败和未给出结论均保留。另有 '+c.unknown+' 条未查明、'+c.false_alarm+' 条误报。'),
            box('op-buttons',btn('未发布复盘',()=>jump('unpublished'),'op-link'),btn('未命中样本',()=>jump('missed'),'op-link'),btn('错误确诊样本',()=>jump('wrong'),'op-link')));
        const compare=box('op-card',title('历史结果与固定基线'),
            metric('当时的诊断结果',c.paired_hit,c.paired),
            metric('直接选告警服务',c.baseline_hit,c.paired),
            note('同一批已确认的自动告警，仅比较根因服务。读取发布时保存的结果，未重新运行模型。'),
            note('错误确诊率的分母为给出完整诊断且能人工判定的任务，含实际误报。仅有候选、缺少完整证据的任务不计入明确诊断。'));
        body.append(box('op-grid',quality,compare));
        const timing=box('op-card',title('处理时长与负载'),
            box('op-time op-label',...['阶段','中位数','P95','样本量'].map(s=>node('span',s))));
        for (const [key,text] of [['queue','首次排队'],['completion','到达终态'],['recovery','告警恢复']]) {
            const s=data.latencies[key];
            timing.append(box('op-time',node('span',text),node('b',timeLabel(s.p50)),node('b',timeLabel(s.p95)),node('span',s.n)));
        }
        timing.append(note('从任务创建开始计时，排除缺失或倒序的时间戳。峰值每分钟创建 '+data.peak_per_minute+' 条任务。'));
        const cost=data.cost;
        const usage=box('op-card',title('模型消耗'),
            box('op-row',node('span','已观测部分估价'),node('strong',cost.observed_cny==null?'暂无估价':'¥ '+cost.observed_cny)),
            metric('用量记录覆盖',c.metered_calls,c.model_calls),
            note('共预留 '+c.model_calls+' 次调用 · '+(c.model_input_bytes/1024).toFixed(1)+' KiB 输入。当前单任务预算为 '+data.budget.calls+' 次、'+(data.budget.bytes/1024).toFixed(0)+' KiB。'),
            note('已记录输入 '+c.input_tokens.toLocaleString()+'、输出 '+c.output_tokens.toLocaleString()+' tokens。'+(cost.priced?'按每百万输入 / 输出 ¥'+cost.rates.join(' / ¥')+' 估算。':'未设置输入和输出单价。')),
            note(cost.complete?'为当前统一单价估算，实际费用以服务商账单为准。':'部分调用缺少完整用量，不提供全量费用。'));
        body.append(box('op-grid',timing,usage));
        const summary=box('op-card',title('终态任务的报告结论'));
        for(const [k,n] of Object.entries(data.outcomes)) summary.append(metric(label(outcomes,k),n,c.terminal));
        summary.append(note('已发布复盘中的工具记录 · '+c.observed+' 条有效，'+c.missing+' 条无数据，'+c.failed+' 条工具失败，'+c.demo+' 条演示。每个任务最多统计前 64 条。'));
        const trend=box('op-card',title('每日任务量 · UTC'));
        const plot=box('op-plot');
        const peak=Math.max(0,...data.days.map(d=>d.total));
        if (!peak) {
            trend.append(note('当前范围没有每日记录。'));
            body.append(box('op-grid',summary,trend));
            return;
        }
        const readout=note('');
        const range=node('input');
        range.type='range';
        range.min=0;
        range.max=data.days.length-1;
        range.value=range.max;
        range.setAttribute('aria-label','每日任务量，使用方向键查看有任务的日期');
        const bars=[];
        for (const day of data.days) {
            const bar=node('div',null,'op-day');
            bar.title=day.day+' · '+day.total+' 条，其中 '+day.errors+' 条执行异常';
            bar.setAttribute('aria-hidden','true');
            bars.push(bar);
            bar.style.height=(day.total/peak*100)+'%';
            const bad=node('span');
            bad.style.height=day.total ? day.errors/day.total*100+'%' : '0';
            bar.append(bad);plot.append(bar);
        }
        const inspect=()=>{
            const current=bars[range.valueAsNumber];
            for(const bar of bars) bar.classList.toggle('is-active',bar===current);
            range.setAttribute('aria-valuetext',current.title);
            readout.textContent=current.title;
        };
        range.oninput=inspect;
        range.onpointermove=event=>{
            if(event.pointerType!=='mouse' || event.buttons) return;
            const rect=plot.getBoundingClientRect();
            range.value=Math.floor((event.clientX-rect.left)/rect.width*bars.length);
            inspect();
        };
        inspect();
        if(bars.length>1) plot.append(range);
        trend.append(readout,plot,box('op-row',note(data.days[0].day),note(data.days.at(-1).day)),note('仅展示有任务的日期。蓝色为常规任务，橙色为失败、中断或死信。峰值 '+peak+' 条 / 日。'));
        body.append(box('op-grid',summary,trend));
    }

    function reportText(data) {
        // Indent all operator-supplied strings as literals, including new lines.
        const body=data.content,s=data.snapshot || {};
        const line=value=>'    '+String(value || '—').replace(/\r\n?|\n/g,'\n    ');
        return ['# 故障复盘 · v'+data.selected,line([s.alert,s.service,data.id].join(' · ')),
            line([data.actor,data.selected_at,label(findings,body.finding)].join(' · ')),
            '## 影响范围',line(body.impact),'## 根因分析',line([body.service,body.fault_type,body.cause].filter(Boolean).join('\n')),
            '## 处理与验证',line(body.resolution),'## 改进项',...body.actions.map(a=>line([a.done?'已完成':'待完成',a.task,a.owner,a.due].join(' · '))),
            '## 诊断记录',line([label(outcomes,s.outcome),s.prediction,s.fault].filter(Boolean).join(' · ')),
            line(['告警开始',s.started,'接入',s.received,'执行结束',s.completed,'告警恢复',s.resolved].map(v=>v||'—').join(' ')),
            ...(s.observations || []).map(o=>line([o.at,o.source,label(proof,o.state),o.ref].join(' · ')))].join('\n\n');
    }
    function download(data) {
        const url=URL.createObjectURL(new Blob([reportText(data)],{type:'text/markdown;charset=utf-8'}));
        const link=node('a');
        link.download='incident-'+data.id+'-v'+data.selected+'.md';
        link.href=url;
        link.click();
        setTimeout(()=>URL.revokeObjectURL(url),3000);
    }
    function replay(data) {
        const s=data.snapshot;
        if (!s) return box('op-card',note('历史草稿未冻结诊断数据。'));
        const grade=s.grade;
        const card=box('op-card',title(grade?'发布时的诊断记录':'原始诊断'),
            note('第 '+s.attempt+' 次执行 · '+label(statuses,s.status)),
            box('op-facts',node('span','告警服务'),node('b',s.service || '—'),
                node('span','实例'),node('b',s.instance || '未记录'),
                node('span','诊断结果'),node('b',label(outcomes,s.outcome || 'unreported')),
                node('span','候选根因'),node('b',[s.prediction,s.fault].filter(Boolean).join(' · ') || '未给出')));
        if (grade) {
            const hit=value=>value==null?'未评估':value?'命中':'未命中';
            card.append(title('历史对照'),box('op-facts',node('span','候选服务'),node('b',hit(grade.candidate_hit)),
                node('span','首选服务'),node('b',hit(grade.service_hit)),
                node('span','服务与机理'),node('b',hit(grade.exact)),
                node('span','告警服务基线'),node('b',hit(grade.baseline_hit))));
        }
        const events=[['告警开始',s.started],['接入任务',s.received],['执行结束',s.completed],['告警恢复',s.resolved]]
            .filter(([,ts])=>ts).map(([text,at])=>({text,at}));
        for (const ob of s.observations) events.push({text:ob.source+' · '+label(proof,ob.state),at:ob.at,ob});
        events.sort((a,b)=>Date.parse(a.at)-Date.parse(b.at));
        const timeline=box('op-timeline');
        const counter=note('');
        let pos=events.length;
        const start=btn('从头回放',()=>{pos=1;render();});
        const next=btn('下一步',()=>{pos++;render();});
        const all=btn('全部',()=>{pos=events.length;render();},'op-link');
        function render() {
            timeline.replaceChildren();
            for (const {text,at,ob} of events.slice(0,pos)) {
                const event=box('op-event',node('b',text),note(date(at)));
                if(ob) {
                    if(ob.service || ob.instance) event.append(note([ob.service,ob.instance].filter(Boolean).join(' · ')));
                    if(ob.start || ob.end) event.append(note(date(ob.start)+' 至 '+date(ob.end)));
                    if(ob.range) event.append(note('观测范围 '+ob.range.join(' – ')));
                    if(ob.ref) event.append(note(ob.ref));
                }
                timeline.append(event);
            }
            next.disabled=pos>=events.length;
            counter.textContent=pos+' / '+events.length+' 步';
            timeline.scrollTop=timeline.scrollHeight;
        }
        card.append(box('op-row',title('事件回放'),counter),box('op-buttons',start,next,all),timeline,
            note('按记录时间展示，保留任务历次采集的证据摘要。'+(s.truncated?'仅保留前 64 条工具记录。':'')+'不会发起模型调用或执行修复。'));
        render();
        return card;
    }
    function reviewEditor(data,ctrl,load,historyMode,active) {
        const drafts=ctrl.reviewDrafts ??= new Map();
        const prior=drafts.get(data.id);
        const edit=data.can_edit;
        const applyDraft=edit && prior && prior.version===data.version && prior.attempt===data.attempt;
        const body=applyDraft ? prior.content : data.content;
        const form=node('form',null,'op-card op-editor');
        const fields=node('fieldset');
        fields.disabled=!edit;
        const finding=options('复盘结论',findings,body.finding);
        const service=input('service',body.service,255,'如 orders');
        const fault=input('fault',body.fault_type,160,'统一的故障机理标签');
        const impact=input('impact',body.impact,2000,'影响的业务、用户和持续时间','area');
        const cause=input('cause',body.cause,4000,'确认依据，或暂时无法判定的原因','area');
        const resolution=input('resolution',body.resolution,2000,'采取的措施、验证结果和遗留风险','area');
        const findingFields=box('op-pair',field('实际根因服务',service),field('故障机理',fault));
        const actions=box('op-actions');
        const notice=note('');
        notice.setAttribute('role','status');
        const heading=box('op-row',title('复盘结论'),node('span',data.selected?'v'+data.selected+(data.published?' · 已发布':' · 草稿'):'待复盘','op-badge'));
        form.append(heading);
        if (data.selected) form.append(note(data.actor+' · '+date(data.selected_at)));
        if (data.published_version && data.published_version!==data.selected) {
            form.append(btn('查看纳入质量统计的 v'+data.published_version,()=>load(data.published_version),'op-link'));
        }
        const add=btn('＋ 添加改进项',()=>{addAction({});saveLocal();});
        function addAction(item) {
            if (actions.children.length>=20) return;
            const task=input('task',item.task,300,'改进任务');
            const owner=input('owner',item.owner,100,'负责人');
            const due=input('due',item.due,10,'截止日期','date');
            const done=input('done','',1,'已完成','checkbox');
            done.checked=!!item.done;
            const doneLabel=node('label','已完成');
            doneLabel.prepend(done);
            for (const field of [task,owner,due]) field.required=true;
            const row=box('op-action',task,owner,due,doneLabel);
            if (edit) row.append(btn('移除',()=>{row.remove();add.disabled=false;saveLocal();},'op-link'));
            actions.append(row);
            add.disabled=actions.children.length>=20;
        }
        for(const action of body.actions) addAction(action);
        const change=()=>{findingFields.hidden=finding.value!=='confirmed';};
        finding.onchange=change;
        change();
        fields.append(field('人工判定',finding),findingFields,field('影响范围',impact),field('根因分析',cause),
            field('处理与验证',resolution),box('op-row',title('后续改进'),edit?add:note(body.actions.length+' 项')),actions);
        form.append(fields);
        const content=()=>({
            finding:finding.value,service:service.value.trim(),fault_type:fault.value.trim(),impact:impact.value.trim(),
            cause:cause.value.trim(),resolution:resolution.value.trim(),
            actions:[...actions.children].map(row=>{
                const [task,owner,due,done]=row.querySelectorAll('input');
                return {task:task.value.trim(),owner:owner.value.trim(),due:due.value,done:done.checked};
            })
        });
        function saveLocal(){
            if(!edit)return;
            drafts.set(data.id,{version:data.version,attempt:data.attempt,content:content()});
            notice.textContent='更改暂存于当前页面，离开浏览器前请保存。';
        }
        fields.oninput=saveLocal;
        fields.onchange=saveLocal;
        form.onsubmit=e=>e.preventDefault();
        if(historyMode) form.append(btn('返回当前版本',()=>load()));
        if(data.published) form.append(btn('导出 Markdown',()=>download(data)));
        if(!edit) return form;
        if (applyDraft) notice.textContent='已恢复当前页面内的未提交内容。';
        if(prior && !applyDraft){
            const diff=node('details',null,'op-conflict');
            const pending=prior.content;
            diff.append(node('summary','已有新版本，展开对照未提交的内容'),node('pre',[
                '判定　'+label(findings,pending.finding),
                '根因　'+[pending.service,pending.fault_type].filter(Boolean).join(' · '),
                '影响　'+pending.impact, '分析　'+pending.cause, '处理　'+pending.resolution,
                ...pending.actions.map(a=>[a.done?'已完成':'待完成',a.task,a.owner,a.due].join(' · '))
            ].join('\n')));
            diff.append(note('下方已显示服务器最新版本。请核对以上差异后合并内容并重新提交。'));
            form.insertBefore(diff,fields);
        }
        const buttons=box('op-buttons',btn('保存草稿',()=>save(false)),btn(data.published?'发布修订':'发布复盘',()=>save(true),'oc-primary'));
        form.append(note('草稿对有权限的同事可见。发布后保存证据快照，并用本版本更新质量统计。请勿填写凭据或个人信息。'),buttons,notice);
        async function save(publish) {
            if (!form.reportValidity()) return;
            const c=content();
            if (publish && (!c.impact || !c.cause || !c.resolution || (c.finding==='confirmed' && (!c.service || !c.fault_type)))) {
                notice.textContent='发布前请填写影响、根因分析和处理结果，确认根因时还需填写服务与机理。';
                return;
            }
            saveLocal();
            fields.disabled=true;
            for (const b of buttons.children) b.disabled=true;
            notice.textContent='正在保存…';
            try {
                await ctrl.api('jobs/'+data.id+'/review',{content:c,attempt:data.attempt,version:data.version,publish});
                if (drafts.get(data.id)?.version===data.version) drafts.delete(data.id);
                if(!active()) return;
                ctrl.app.showNotification(publish?'已发布复盘，质量统计已更新':'草稿已保存','success');
                load();
            } catch(e) {
                if (!active()) return;
                if (e.status===409) {load();return;}
                fields.disabled=false;
                for(const b of buttons.children)b.disabled=false;
                notice.textContent=e.status===422?'未保存。请核对日期、文本内容和根因标签，未知的根因请选择“尚未查明”。':
                    e.status?e.message:'保存结果未知，请刷新后核对版本。';
            }
        }
        return form;
    }
    function detail(root,ctrl,id) {
        let gen=0;
        const path='jobs/'+id+'/review';
        async function load(version) {
            const ticket=++gen;
            const active=()=>gen===ticket;
            root.replaceChildren(note('正在读取复盘记录…'));
            try {
                const data=await ctrl.api(path+(version?'?version='+version:''));
                if(!active())return;
                const s=data.snapshot || {};
                const trail=box('op-card',title('修订记录'));
                const more=btn('更早的记录',async()=>{
                    more.disabled=true;
                    try{
                        const other=await ctrl.api(path+'?before='+more.dataset.before);
                        if(active())history(other.versions);
                    }catch{more.textContent='读取失败，点击重试';}
                    finally{more.disabled=false;}
                },'op-link');
                function history(items){
                    more.remove();
                    for(const item of items) {
                        const text='v'+item.version+' · '+(item.published?'已发布':'草稿')+' · '+item.actor_name+' · '+date(item.created_at);
                        trail.append(btn(text,()=>load(item.version),'op-link'));
                    }
                    if(items.at(-1)?.version>1){more.dataset.before=items.at(-1).version;trail.append(more);}
                }
                history(data.versions);
                if(!data.versions.length)trail.append(note('暂无修订。'));
                const top=box('op-row',box('op-stack',btn('‹ 全部复盘',()=>ctrl.navigate('reviews'),'op-link'),
                    title(s.alert || s.service || id)),btn('查看诊断任务',()=>ctrl.navigate('job/'+id)));
                root.replaceChildren(top,box('op-split',reviewEditor(data,ctrl,load,!!version,active),box('op-stack',replay(data),trail)));
            } catch(e) {if(active())fail(root,e,()=>load(version));}
        }
        load();
        return ()=>gen++;
    }
    if (typeof window!=='undefined') {
        window.OnCallReviews={mount:(root,ctrl,id)=>id?detail(root,ctrl,id):listView(root,ctrl,false)};
        window.OnCallInsights={mount:(root,ctrl)=>listView(root,ctrl,true)};
    }
    if (typeof module!=='undefined') module.exports={percent,reportText,timeLabel};
})();
