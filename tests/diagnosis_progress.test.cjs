const assert = require('node:assert/strict');
const fs = require('node:fs');
const test = require('node:test');
const vm = require('node:vm');
const DiagnosisStream = require('../static/diagnosis-stream.js');
const OnCallWorkspace = require('../static/workspace.js');

function element() {
    return {
        isConnected: true, children: [], classList: {add() {}, remove() {}}, setAttribute() {},
        append(...items) { this.children.push(...items); },
        appendChild(item) { this.children = this.children.filter(child => child !== item); this.append(item); },
        replaceChildren(...items) { this.children = items; },
        get lastElementChild() { return this.children.at(-1); },
        get innerHTML() { return this.html; },
        set innerHTML(value) { this.html = value; this.replaceChildren(); },
        querySelector(selector) {
            for (const item of this.children) {
                if (item.className?.split(' ').includes(selector.slice(1))) return item;
                const nested = item.querySelector(selector);
                if (nested) return nested;
            }
        }
    };
}

const flush = () => new Promise(resolve => setImmediate(resolve));
const issue = 'Invalid evidence reference ev-1: failed, truncated, demo or malformed evidence';
const result = {
    schema_version: 1, outcome: 'insufficient_evidence', summary: '订单服务超时原因待核实',
    observations: [{text:'请求超时', evidence_refs:['ev-2']}, {text:'没有可用引用的推测', evidence_refs:[]}],
    validation_issues: [issue], limitations: ['样本有限'], next_checks: ['核查订单服务']
};
function setup(cache = new Map()) {
    const info = {posts:0, now:100, routes:[]};
    const context = {
        console, DiagnosisStream, OnCallWorkspace, window: {}, document: {createElement:element, addEventListener() {}},
        Date: class extends Date { static now() { return info.now; } },
        setInterval(fn) { info.tick = fn; return 1; }, clearInterval() { info.tick = null; },
        localStorage: {getItem:k=>cache.get(k), setItem:(k,v)=>cache.set(k,v), removeItem:k=>cache.delete(k)},
        async fetch(url, options) {
            if (options.method === 'POST') {
                info.posts++;
                return Response.json({diagnosis_id:'task_7',events_url:'/api/aiops/jobs/task_7/events'});
            }
            info.lastId = options.headers['Last-Event-ID'];
            return new Response(new ReadableStream({start(controller) { info.controller = controller; }}));
        },
    };
    vm.runInNewContext(fs.readFileSync(require.resolve('../static/app.js'), 'utf8') +
        '\nthis.App = AIOnCallApp;', context);
    const app = Object.create(context.App.prototype);
    const row = element(), wrapper = element(), content = element();
    wrapper.className = 'message-content-wrapper';
    content.className = 'message-content loading-message-content';
    wrapper.append(content);
    row.append(wrapper);
    Object.assign(app, {
        currentUser:{id:'alice'}, sessionId:'s1', currentChatHistory:[], chatHistories:[],
        workspace: {navigate:route=>info.routes.push(route)}, getRequestHeaders: () => ({}),
        messageInput:{value:'草稿',placeholder:'提问'}, addLoadingMessage:()=>row,
        renderMarkdown:text=>text, highlightCodeBlocks() {}, newChat() {}, updateCurrentChatHistory() {},
        showNotification() {}, updateUI() { this.messageInput.disabled = this.isStreaming; }
    });
    const emit = async (id, event) => {
        info.controller.enqueue(new TextEncoder().encode('id: ' + id + '\ndata: ' + JSON.stringify(event) + '\n\n'));
        await flush();
    };
    return {app, info, row, content, emit};
}

test('one submission, navigable while SSE is quiet, stable timer and expandable plain-text log', async () => {
    const {app, info, row, emit, content} = setup();
    const task = app.triggerAIOps();
    await app.triggerAIOps();
    await flush();
    assert.equal(info.posts, 1);
    assert.equal(app.isStreaming, true);
    assert.equal(app.messageInput.disabled, false);
    info.now += 65000;
    info.tick();
    assert.equal(row.querySelector('.diagnosis-elapsed').textContent,'已用 1:05');
    const link = row.querySelector('.oc-link');
    link.onclick();
    assert.ok(info.routes.includes('job/task_7'));
    await emit(1, {type:'status',stage:'job_created',message:'已进入队列'});
    assert.match(row.querySelector('.diagnosis-phase').textContent,/等待执行计划/);
    const log = row.querySelector('.diagnosis-events');
    log.open = true;
    await emit(2, {type:'plan',message:'共 2 步',plan:['<img>', '查询指标']});
    assert.equal(log.open,true);
    assert.match(log.lastElementChild.textContent,/<img>\n- 查询指标/);
    assert.doesNotMatch(log.lastElementChild.textContent,/##/);
    await emit(3, {type:'complete',response:'正常结束'});
    await task;
    assert.equal(info.tick,null);
    assert.equal(app.isStreaming,false);
    assert.equal(app.messageInput.placeholder,'提问');
    assert.equal(app.messageInput.value,'草稿');
    assert.match(content.innerHTML,/正常结束/);
    assert.equal(row.querySelector('.oc-link'),link);
    assert.equal(app.currentChatHistory.length,1);
});

test('refresh resumes the same job and original clock; terminal error keeps its partial report', async () => {
    const storage = new Map();
    const first = setup(storage);
    const pending = first.app.triggerAIOps();
    await flush();
    await first.emit(1, {type:'plan',plan:['查询告警'],message:'计划已就绪'});
    first.app.diagnosisClient.stop();
    first.info.controller.close();
    await pending;
    const {app, info, content, row, emit} = setup(storage);
    info.now += 84000;
    const task = app.resumePendingDiagnosis();
    await flush();
    assert.equal(info.posts,0);
    assert.equal(info.lastId,'1');
    assert.equal(row.querySelector('.diagnosis-elapsed').textContent,'已用 1:24');
    assert.equal(row.querySelector('.diagnosis-phase').textContent,'计划已就绪');
    await emit('terminal:1:failed',{type:'error',message:'某步骤失败',response:'部分报告\n'+issue,diagnosis_result:result});
    await task;
    assert.match(content.innerHTML,/诊断未完成/);
    assert.match(content.innerHTML,/证据不足/);
    assert.match(content.innerHTML,/请求超时/);
    assert.match(content.innerHTML,/核查订单服务/);
    assert.doesNotMatch(content.innerHTML,/Invalid evidence|没有可用引用的推测|根因已确认/);
    assert.match(row.querySelector('.diagnosis-report').lastElementChild.innerHTML,/部分报告/);
    assert.match(row.querySelector('.diagnosis-validation').textContent,/校验提示/);
    assert.equal(info.tick,null);
    assert.equal(app.currentChatHistory[0].diagnosisId,'task_7');
});

test('only verified simulation metadata explains the reason for the excluded log', async () => {
    for (const is_demo of [false,true]) {
        const {app, row} = setup();
        app.workspace.api = async () => ({
            diagnosis_id:'task_7', status:'completed',
            evidence:[{source:'query_service_logs', evidence_type:'log', payload:{
                evidence_ref:'ev-1', result:{is_demo, source:'demo.cls.search_log', records:['PRIVATE']}}}]
        });
        await app.explainDiagnosisIssues(row, 'task_7', result);
        const note = row.querySelector('.diagnosis-validation').textContent;
        assert.equal(note.includes('演练日志'), is_demo);
        assert.doesNotMatch(note,/PRIVATE|ev-1/);
    }
});

test('replanned steps and query receipts use durable event counts instead of worker fractions', async () => {
    const {app, row, emit} = setup();
    const task = app.triggerAIOps();
    await flush();
    const phase = () => row.querySelector('.diagnosis-phase').textContent;
    await emit(1, {type:'plan', attempt:1, plan:['查询告警', '查看指标']});
    await emit(2, {type:'step_complete', attempt:1, current_step:'查询告警', message:'步骤执行完成 (1/2)'});
    await emit(3, {type:'evidence', evidence_type:'alert', source:'query_prometheus_alerts', summary:'Prometheus 当前活跃告警：1 条'});
    await emit(4, {type:'plan', attempt:1, plan:['核对指标和日志']});
    const step = {type:'step_complete', attempt:1, current_step:'核对指标和日志', message:'步骤执行完成 (1/1)'};
    await emit(5, step);
    await emit(5, step);
    assert.equal(phase(), '本次已完成 2 个排查步骤');
    const metric = {type:'evidence', evidence_type:'metric', source:'query_service_metric',
        summary:'已采集 metric 证据，来源：query_service_metric'};
    for (let id = 6; id <= 11; id++) await emit(id, metric);
    await emit(11, metric);
    await emit(12, {type:'evidence', evidence_type:'log', source:'query_service_logs', success:false});
    assert.equal(phase(), '已收到 8 项查询结果，正在分析');
    const log = row.querySelector('.diagnosis-events').lastElementChild.textContent;
    assert.match(log,/第 2 步完成 · 核对指标和日志/);
    assert.match(log,/Prometheus 当前活跃告警：1 条/);
    assert.match(log,/查询结果 7 · 服务指标/);
    assert.match(log,/查询结果 8 · 服务日志/);
    assert.doesNotMatch(log,/1\/1|1\/2|query_service|metric|已采集|已验证/);
    await emit(13,{type:'step_complete', attempt:2});
    assert.equal(phase(), '本次已完成 1 个排查步骤');
    await emit(14, metric);
    assert.equal(phase(), '已收到 1 项查询结果，正在分析');
    await emit('terminal:2:completed', {type:'complete', response:'分析结束'});
    await task;
});
