/* Decisions stay in the authenticated workbench. No local storage or automatic POST retries. */
(() => {
    'use strict';
    const status = {
        awaiting_approval:'待审批', approved:'已批准', proposed:'已提案', executing:'执行中',
        reconciling:'核对结果中', verifying:'验证中', succeeded:'已成功', rolling_back:'回滚中',
        rolled_back:'已回滚', failed:'失败', rejected:'已驳回', expired:'已过期', denied:'策略拒绝'
    };
    const reason = {
        approval_required:'需要人工审批', scale_https_approval:'真实扩容需人工确认', policy_allowed:'符合策略',
        mode_off:'处置已停用', circuit_breaker_open:'服务已熔断', service_disabled:'服务未授权当前模式',
        action_not_allowed:'动作未授权', service_busy:'已有处置正在进行', cooldown_active:'服务处于冷却期',
        missing_evidence:'缺少有效证据', budget_exhausted:'处置数达到上限', missing_target_state:'缺少可信的目标状态',
        stateful_target:'目标不是无状态服务', capacity_exceeded:'超过副本上限', scale_https_not_authorized:'目标或动作不在真实扩容白名单'
    };
    const running = new Set(['approved','proposed','executing','reconciling','verifying','rolling_back']);
    const node = (tag,text,cls) => {
        const el=document.createElement(tag);
        if(text!=null)el.textContent=text;
        if(cls)el.className=cls;
        return el;
    };
    const box = (cls,...children) => {
        const el=node('div',null,cls);
        el.append(...children);
        return el;
    };
    const title = text=>node('h2',text);
    const note = text=>node('p',text,'op-note');
    const btn = (text,action,cls='oc-secondary')=>{
        const el=node('button',text,cls);
        el.type='button'; el.onclick=action; return el;
    };
    const date = value=>value?new Date(value).toLocaleString('zh-CN',{hour12:false}):'—';
    const live = item=>item.adapter==='scale_https';
    const channel = item=>node('span',live(item)?'真实变更':'模拟演练',live(item)?'rm-tag rm-warn':'rm-tag');
    const badge = item=>{
        const good=item.status==='succeeded', bad=item.circuit_breaker_open||item.status==='failed';
        return node('span',item.circuit_breaker_open?'失败 · 已熔断':status[item.status],
            'rm-tag '+(good?'rm-good':bad?'rm-bad':item.status==='awaiting_approval'?'rm-warn':''));
    };
    function action(item){
        if(item.action_type==='scale_out')return item.baseline_replicas!=null ?
            '扩容 '+item.baseline_replicas+' → '+(item.baseline_replicas+1)+' 副本':'扩容 1 个副本';
        if(item.action_type==='restart_instance')return '重启实例 '+item.intent.instance_id;
        return '回退至 '+item.intent.revision;
    }
    function facts(rows){
        const el=node('dl',null,'rm-facts');
        for(const [name,value] of rows)el.append(node('dt',name),node('dd',value));
        return el;
    }
    function mount(root,ctrl,id){
        let generation=0,timer,disposed=false,sending=false;
        const base='/api/remediations';
        const app=ctrl.app;
        const active=g=>!disposed && generation===g;
        const endpoint=id?base+'/'+encodeURIComponent(id):base;
        const goBack=()=>ctrl.navigate('remediation');
        const message=code=>({
            403:'当前账号没有权限，或登录保护已失效。请重新登录后核对。',
            404:'找不到这条处置记录。',
            409:'审批条件或状态已变更，请重新核对任务、目标和权限。',
            410:'审批已过期，需重新诊断。'
        }[code]||'请求未能确认，请刷新后核对最新记录。');
        async function request(path,decision){
            const response=await app.authFetch(path,{
                credentials:'same-origin',cache:'no-store',
                headers:app.getRequestHeaders(decision?{'Content-Type':'application/json'}:{}),
                method:decision?'POST':'GET',body:decision?JSON.stringify(decision):undefined
            });
            app.ensureAuthenticated(response);
            if(!response.ok)throw Object.assign(new Error(),{status:response.status});
            return response.json();
        }
        const refresh=()=>btn('刷新',()=>load());
        function list(data){
            const select=node('select');
            select.setAttribute('aria-label','处置状态');
            for(const [value,text] of Object.entries({'':'全部状态',...status})){
                const option=node('option',text);
                option.value=value; select.append(option);
            }
            select.value=ctrl.remediationStatus||'';
            select.onchange=()=>{ctrl.remediationStatus=select.value;load();};
            const heading=box('op-row',box('op-buttons',title('处置中心'),
                data.mode==='off'?node('span','已停用','rm-tag'):channel(data)),
                box('op-tools',select,refresh()));
            const body=box('op-card op-queue rm-list');
            if(!data.items.length){
                body.append(box('rm-empty',node('strong',select.value?'没有符合条件的记录':'暂无处置提案'),
                    note(select.value?'切换状态可查看其他记录。':'诊断生成处置提案后，可在这里核对服务、证据和审批状态。')));
            }else{
                body.append(box('op-item op-columns',...['目标服务 · 动作','通道 / 风险','状态','创建时间','操作'].map(t=>node('span',t))));
                for(const item of data.items){
                    const open=()=>ctrl.navigate('remediation/'+item.id);
                    body.append(box('op-item',box('op-stack',btn(item.target_service,open,'op-link'),note(action(item))),
                        box('op-stack',channel(item),note(item.risk_level.toUpperCase())),
                        badge(item),node('span',date(item.created_at),'op-note'),
                        btn(item.status==='awaiting_approval'?'查看审批':'查看详情',open,'op-link')));
                }
            }
            root.replaceChildren(heading,box('op-flow',
                note('按创建时间倒序，最多显示最近 100 条。切换状态可独立查询待审批提案。'),body));
        }
        function decisionPanel(item){
            const panel=box('op-card op-editor',title('人工审批'));
            if(!['admin','operator'].includes(app.currentUser?.role)||app.currentUser.restricted){
                panel.append(note('当前账号仅可查阅处置记录。'));return panel;
            }
            const real=live(item);
            const input=node('input');
            const approve=btn(real?'批准真实扩容':'批准模拟演练',()=>send('approve'),'oc-primary');
            const reject=btn('驳回',()=>send('reject'),'oc-secondary');
            const feedback=node('div',null,'op-bad');
            feedback.setAttribute('role','alert');
            if(real){
                panel.append(box('rm-warning',node('strong','将提交真实变更'),node('p',
                    action(item)+'。验证未通过时，仅在确认此次变更仍由当前处置控制后尝试恢复。结果无法确认将阻止后续处置。')));
                const label=node('label','输入目标服务名 '+item.target_service+' 以确认','op-field');
                input.autocomplete='off'; input.spellcheck=false; input.maxLength=128;
                input.oninput=()=>{approve.disabled=sending||input.value!==item.target_service;};
                approve.disabled=true;label.append(input);panel.append(label);
            }else panel.append(note('此提案只会模拟执行，不会修改基础设施。'));
            panel.append(note('审批截止 '+date(item.approval_expires_at)),box('op-buttons',approve,reject),feedback);
            async function send(decision){
                if(sending||disposed||!panel.isConnected)return;
                if(real&&decision==='approve'&&input.value!==item.target_service)return;
                sending=true;
                approve.disabled=reject.disabled=input.disabled=true;
                const payload={decision};
                if(real&&decision==='approve')payload.confirm_service=input.value;
                const g=++generation;
                try{
                    const updated=await request(endpoint+'/decision',payload);
                    if(active(g))detail(updated);
                }catch(e){
                    if(active(g))feedback.replaceChildren(note(message(e.status)),refresh());
                }finally{sending=false;}
            }
            return panel;
        }
        function detail(item){
            const heading=box('op-row',box('op-stack',btn('‹ 全部处置',goBack,'op-link'),title(item.target_service)),
                box('op-buttons',btn('查看诊断任务',()=>ctrl.navigate('job/'+item.diagnosis_id)),refresh()));
            const summary=box('op-card',box('op-buttons',channel(item),node('strong',item.risk_level.toUpperCase()),badge(item)),
                title(action(item)),node('p',item.intent.reason,'rm-copy'),
                note('策略判定 · '+(reason[item.policy_reason]||reason[item.policy_reason.replace(/^scale_https_/,'')]||item.policy_reason)));
            if(item.failure_reason)summary.append(box('rm-warning',node('span',item.failure_reason)));
            const proof=box('op-card',title('提案证据 · '+item.evidence.filter(x=>x.success).length+' / '+item.evidence.length+' 项有效'));
            if(!item.evidence.length)proof.append(note('没有可核对的证据。'));
            for(const entry of item.evidence){
                const details=node('details',null,'rm-proof');
                details.append(node('summary',entry.source+' · '+(entry.success?'提案时有效':'未采用')+' · '+date(entry.collected_at)),
                    node('p',entry.summary||'未提供摘要','rm-copy'),
                    note(entry.success?'有效期至 '+date(entry.valid_until):'校验结果 '+(entry.validation_reason||'无有效观测')),
                    note('SHA-256 '+entry.sha256));
                if(entry.success&&item.status==='awaiting_approval')details.open=true;
                proof.append(details);
            }
            const side=box('op-stack');
            if(item.status==='awaiting_approval')side.append(decisionPanel(item));
            const records=[['提案人',item.requested_by],['创建',date(item.created_at)]];
            if(item.approved_by) records.push([item.status==='rejected'?'驳回人':'审批人','ID '+item.approved_by]);
            for(const [label,time] of [['批准',item.approved_at],['开始执行',item.started_at],['完成',item.completed_at]]){
                if(time)records.push([label,date(time)]);
            }
            records.push(['最近更新',date(item.updated_at)],['处置编号',item.id]);
            side.append(box('op-card',title('处置记录'),facts(records)));
            if(item.verification||item.result){
                const verify=item.verification;
                const report=box('op-card',title('执行与验证'));
                if(verify)report.append(node('strong',verify.success?'验证通过':'验证未通过',verify.success?'op-good':'op-bad'));
                const state=verify?.observation;
                if(state?.desired_replicas!=null)report.append(facts([
                    ['期望副本',state.desired_replicas],['可用副本',state.available_replicas],
                    ['健康检查',state.guards_passed?'通过':'未通过']
                ]));
                if(item.status==='rolled_back')report.append(note('已回滚并核对恢复后的副本数。'));
                const raw=node('details',null,'rm-proof');
                raw.append(node('summary','查看执行记录'),node('pre',JSON.stringify({result:item.result,verification:verify},null,2)));
                report.append(raw);side.append(report);
            }
            root.replaceChildren(heading,box('op-split',box('op-stack',summary,proof),side));
            clearTimeout(timer);
            if(running.has(item.status))timer=setTimeout(()=>load(true),5000);
        }
        async function load(silent=false){
            if(disposed||sending)return;
            const g=++generation;
            clearTimeout(timer);
            if(!silent)root.replaceChildren(note('正在读取处置记录…'));
            const filter=!id&&ctrl.remediationStatus?'?status='+encodeURIComponent(ctrl.remediationStatus):'';
            try{
                const data=await request(endpoint+filter);
                if(active(g))id?detail(data):list(data);
            }catch(e){
                if(!active(g))return;
                const controls=box('op-buttons',refresh());
                if(id)controls.append(btn('全部处置',goBack));
                root.replaceChildren(box('op-card',title(message(e.status)),controls));
            }
        }
        load();
        return ()=>{disposed=true;generation++;clearTimeout(timer);};
    }
    window.OnCallRemediation={mount};
})();
