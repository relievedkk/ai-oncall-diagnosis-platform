const assert = require('node:assert/strict');
const test = require('node:test');
const {groups, countGroup, outcome, handoffText, route, followUp, demoLogIssues, Controller} = require('../static/workspace.js');

const job = {
    diagnosis_id: 'diag-abc_123', trigger: 'alertmanager', alert_name: 'HTTP 高延迟',
    status: 'completed', service: 'checkout', alert_status: 'firing',
    diagnosis_result: {
        outcome: 'insufficient_evidence', summary: '等待日志确认', next_checks: ['核对网关日志']
    },
    alert: {owner: 'private-owner'}, evidence: [{payload: 'raw-private-log'}]
};

test('status filters partition the queue and missing states count as zero', () => {
    const counts = {queued: 3, running: 2, retrying: 1, completed: 5, failed: 2, interrupted: 1, dead_lettered: 1};
    assert.deepEqual(groups.map(([, key]) => countGroup(counts, key)), [15, 3, 3, 5, 4]);
    assert.equal(countGroup({}, 'retrying,running'), 0);
});

test('job route accepts durable identifiers only', () => {
    assert.deepEqual(route('#assistant'), {assistant: true, id: null});
    assert.equal(route('#job/diag-abc_123').id, job.diagnosis_id);
    for (const hash of ['#job/', '#job/../workspace', '#job/id?more', '#job/' + 'a'.repeat(65)]) {
        assert.equal(route(hash).id, null);
    }
});

test('completed jobs do not imply a confirmed cause or a resolved alert', () => {
    assert.equal(outcome(job), '证据不足');
    const text = handoffText(job, {assignee_name: '甲', status: 'reviewed'});
    assert.match(text, /已复核/);
    assert.match(text, /告警中/);
    assert.match(text, /核对网关日志/);
    assert.doesNotMatch(text, /raw-private-log|private-owner|已恢复/);
    assert.equal(outcome({...job, diagnosis_result: {outcome: 'diagnosed'}}), '结论待复核');
    assert.equal(outcome({...job, diagnosis_result: null, report: 'old'}), '旧报告未校验');
});

test('unfinished retries never present a previous attempt as the current conclusion', () => {
    for (const status of ['queued', 'running', 'retrying']) {
        const attempt = {...job, status};
        assert.equal(outcome(attempt), '等待结果');
        assert.doesNotMatch(handoffText(attempt), /等待日志确认|核对网关日志/);
        assert.doesNotMatch(followUp(attempt), /等待日志确认|核对网关日志/);
    }
});

test('follow-up drafts only use bounded report context and never submit automatically', () => {
    const prompt = followUp({...job, diagnosis_result: {...job.diagnosis_result, summary:'检查'.repeat(1500)}});
    assert.ok(prompt.length <= 1000);
    assert.match(prompt, /checkout/);
    assert.doesNotMatch(prompt, /raw-private-log|private-owner/);
    const input = {value: '', focus() {}};
    const app = {messageInput: input, isIdentityCurrent: () => true, showNotification() {}};
    Controller.prototype.fillQuestion.call({app}, prompt);
    assert.equal(input.value, prompt);
    Controller.prototype.fillQuestion.call({app}, '后来的问题');
    assert.equal(input.value, prompt);
});

test('manual follow-ups mention only service leads checked by the diagnostic tools', () => {
    const scan = {
        ...job, service: 'manual', trigger: 'manual',
        diagnosis_result: {...job.diagnosis_result, hypotheses: [
            {service:'checkout'}, {service:'checkout'}, {service:'not-observed'},
            {service:'orders'}, {service:'private text'}, null
        ]},
        evidence: [
            {source:'query_service_logs', payload:{query:{service_name:'checkout'}, result:'raw-private-log'}},
            {source:'query_service_metric', payload:{query:{service_name:'orders'}}},
            {source:'query_service_logs', payload:{query:{service_name:'private text'}}}
        ]
    };
    const draft = followUp(scan);
    assert.match(draft, /待核查服务 checkout、orders/);
    assert.doesNotMatch(draft, /not-observed|private|checkout、checkout/);
    assert.doesNotMatch(followUp({...scan,status:'retrying'}), /checkout|orders|待核查/);
    assert.doesNotMatch(followUp({...scan,evidence:[]}), /checkout|orders|待核查/);
});

test('only unambiguous, explicitly simulated log exclusions get a demo explanation', () => {
    const issue = 'Invalid evidence reference ev-1: failed, truncated, demo or malformed evidence';
    const raw = {is_demo:true, source:'demo.cls.search_log', records:['raw-private-log']};
    const entry = result => ({evidence_type:'log', source:'query_service_logs', payload:{evidence_ref:'ev-1', result}});
    const scan = {
        ...job, diagnosis_result: {...job.diagnosis_result, validation_issues:[issue, 'unrelated']},
        evidence:[entry(JSON.stringify(raw))]
    };
    assert.deepEqual(demoLogIssues(scan), [issue]);
    assert.deepEqual(demoLogIssues({...scan, evidence:[entry(raw)]}), [issue]);
    assert.match(followUp(scan), /演练日志/);
    assert.doesNotMatch(followUp(scan), /ev-1|raw-private-log|unrelated/);
    for (const evidence of [[], [entry('{')], [entry({...raw,is_demo:false})],
        [entry({...raw,source:'cls.SearchLog'})], [entry(raw),entry(raw)]]) {
        assert.deepEqual(demoLogIssues({...scan,evidence}), []);
    }
    assert.deepEqual(demoLogIssues({...scan,status:'running'}), []);
});

test('handoff writes reuse the authenticated session and carry its CSRF header', async () => {
    const body = {version: 0, action: 'claim'};
    const app = {
        getRequestHeaders: h => ({...h, 'X-CSRF-Token': 'test-only'}),
        ensureAuthenticated: r => assert.equal(r.status, 409),
        authFetch: async (url, options) => {
            assert.equal(url, '/api/aiops/jobs/demo/handoff');
            assert.equal(options.credentials, 'same-origin');
            assert.equal(options.method, 'POST');
            assert.equal(options.headers['X-CSRF-Token'], 'test-only');
            assert.equal(options.cache, 'no-store');
            assert.deepEqual(JSON.parse(options.body), body);
            return {ok: false, status: 409};
        }
    };
    await assert.rejects(Controller.prototype.api.call({app}, 'jobs/demo/handoff', body), {status: 409});
});

test('manual scan summary keeps units, scope and demo labels without exposing log bodies', () => {
    const {scanReadings} = require('../static/workspace.js');
    const scope = {task_scope:'aiops:new', success:true, query:{service_name:'orders',lookback_minutes:15}};
    const metric = {source:'prometheus',is_demo:true,success:true,service_name:'orders',data_status:'available',
        time_range:{start:'2026-12-30T12:30:00Z',end:'2026-12-30T12:45:00Z'},
        metric:'latency_p95',unit:'seconds',latest:0.8649};
    const reading = (data) => ({source:'query_service_metric',evidence_type:'metric',
        payload:{...scope,query:{...scope.query,metric:data.metric},result:[{type:'text', text:JSON.stringify(data)}]}});
    const logs = {source:'query_service_logs',evidence_type:'log',payload:{...scope,result:JSON.stringify({
        success:true, is_demo:true, service_name:'orders', source:'demo.cls.search_log',query:{From:1000,To:901000},
        returned_count:1,records:[{service:'orders',message:'private detail'}]})}};
    const scan = {diagnosis_id:'new',trigger:'manual',status:'completed',attempt_count:1,
        evidence:[reading(metric),logs,reading({...metric,metric:'error_rate',unit:'ratio',latest:0.01832})]};
    assert.deepEqual(scanReadings(scan),['演练 · orders　P95 865 ms · 返回 1 条错误日志 · 错误率 1.83%']);
    for (const override of [{data_status:'stale'}, {success:false},{service_name:'other'},
        {time_range:{}}, {unit:'ms'}, {truncated:true}, {latest:null}]) {
        assert.deepEqual(scanReadings({...scan,evidence:[reading({...metric,...override})]}),[]);
    }
    for (const override of [{status:'running'}, {diagnosis_id:'old'}, {attempt_count:2}]) {
        assert.deepEqual(scanReadings({...scan,...override}),[]);
    }
});
