'use strict';

const get = (id) => document.getElementById(id);
const state = { cases: [], selected: null, running: false, results: new Map() };
const labels = {
    diagnosed: '诊断结论待复核',
    insufficient_evidence: '证据不足',
    budget_exhausted: '预算耗尽',
    dependency_failed: '依赖失败',
    no_active_alerts: '无活跃告警',
    legacy_unverified: '未经结构化校验',
};
const kinds = { alert: '告警', metric: '指标', log: '日志', knowledge: '知识库' };
const tools = {
    query_prometheus_alerts: '查询当前告警',
    query_service_metrics: '读取服务指标',
    query_service_logs: '查询服务日志',
    retrieve_knowledge: '检索知识库',
};
const strategy = () => document.querySelector('input[name="strategy"]:checked').value;
const strategyName = (key) => (key === 'agent' ? 'Agent' : '固定流程');
const text = (value) => (typeof value === 'string' ? value : (JSON.stringify(value, null, 2) ?? ''));
const ordinal = (i) => String(i + 1).padStart(2, '0');

function append(parent, tag, value, className) {
    const element = document.createElement(tag);
    if (value != null) element.textContent = text(value);
    if (className) element.className = className;
    parent.append(element);
    return element;
}

function status(message, error = false) {
    get('run-status').classList.toggle('error', error);
    get('run-status').textContent = message;
}

function setBusy(value) {
    state.running = value;
    get('case-picker').disabled = get('experiment').disabled = get('run').disabled = value || !state.selected;
    for (const button of get('cases').children) button.disabled = value;
    get('result').setAttribute('aria-busy', String(value));
}

function selectCase(item) {
    if (state.running || !item || item === state.selected) return;
    state.selected = item;
    state.results.clear();
    get('case-picker').value = item.id;
    get('case-id').textContent = item.id;
    get('service').textContent = item.service || '';
    get('case-title').textContent = item.title || item.id;
    get('case-description').textContent = text(item.description || item.task || '仅使用本机的合成数据。');
    for (const button of get('cases').children) {
        button.setAttribute('aria-pressed', String(button.dataset.caseId === item.id));
    }
    setBusy(false);
    showStrategy();
}

function showStrategy() {
    const key = strategy();
    const saved = state.results.get(key);
    get('result').hidden = true;
    get('run-label').textContent = saved ? '再次重放' : '开始重放';
    if (saved) {
        renderResult(saved, key);
        status('已显示当前案例上次的' + (key === 'agent' ? ' Agent ' : '固定流程') + '结果');
    } else {
        status(
            state.results.size
                ? '此策略尚未运行，切回原策略可查看上次结果。'
                : '重放后可查看观测记录、证据引用和运行轨迹。',
        );
    }
}

// The two offline strategies return JSON text and structured objects respectively.
// Only use known fields for previews. Preserve the full observation and references below.
function evidenceRecord(item) {
    let record = item?.result;
    if (typeof record === 'string') {
        try {
            record = JSON.parse(record);
        } catch {
            return record;
        }
    }
    return record;
}

function evidencePreview(record) {
    if (typeof record === 'string') return record;
    if (!record || typeof record !== 'object') return '';
    if (record.success === false || record.error) return record.error || '未能获取观测';
    if (Array.isArray(record.alerts)) {
        if (!record.alerts.length) return '没有活跃告警';
        return record.alerts
            .map((alert) => alert.alertname || alert.labels?.alertname)
            .filter(Boolean)
            .join('、');
    }
    return (
        record.metrics ||
        record.summary ||
        record.records?.[0]?.message ||
        record.text ||
        (Array.isArray(record.records) && !record.records.length ? '未找到相关记录' : '')
    );
}

function raw(parent, value, label) {
    const pre = append(parent, 'pre', value);
    pre.tabIndex = 0;
    pre.setAttribute('aria-label', label);
}

function renderEvidence(result, evidence) {
    const host = get('observations');
    host.replaceChildren();
    const indexed = new Map(evidence.map((entry) => [entry.evidence_ref, entry]));
    const seen = new Set();
    const list = [];
    for (const item of result.observations || []) {
        const refs = item.evidence_refs || [];
        const items = refs.map((ref) => indexed.get(ref)).filter(Boolean);
        for (const ref of refs) seen.add(ref);
        list.push({ item, refs, items });
    }
    // Failed requests and empty scans can produce evidence but no observations.
    for (const entry of evidence) {
        if (!entry.evidence_ref || !seen.has(entry.evidence_ref)) {
            list.push({ refs: entry.evidence_ref ? [entry.evidence_ref] : [], items: [entry] });
        }
    }
    get('evidence-count').textContent = list.length + ' 条';
    if (!list.length) append(host, 'p', '未采集到可用的观测或证据。', 'hint');
    for (const { item, refs, items } of list) {
        const fold = append(host, 'details');
        const name =
            [...new Set(items.map((row) => kinds[row.evidence_type] || row.source || '工具'))].join('、') ||
            '观测记录';
        const summary = append(fold, 'summary', name + (item ? '' : ' · 工具记录'));
        const records = items.map(evidenceRecord);
        const description =
            records.map(evidencePreview).filter(Boolean).join(' · ') || text(item?.text) || '展开查看原始记录';
        append(
            summary,
            'span',
            description.length > 180 ? description.slice(0, 180) + '…' : description,
            'preview',
        );
        for (const [i, entry] of items.entries()) {
            const record = records[i];
            const info = append(fold, 'dl', null, 'evidence-info');
            for (const [label, value] of [
                ['服务', record?.service_name || entry.service_name],
                ['实例', record?.instance],
                ['采样时间', record?.timestamp],
                ['来源工具', entry.source],
                ['证据编号', entry.evidence_ref],
            ]) {
                if (!value) continue;
                const group = append(info, 'div');
                append(group, 'dt', label);
                append(group, 'dd', value);
            }
        }
        const unknown = refs.filter((ref) => !indexed.has(ref));
        if (unknown.length) append(fold, 'p', '未找到引用的证据 ' + unknown.join('、'), 'hint');
        if (!refs.length) append(fold, 'p', '无支持引用', 'hint');
        const source = append(fold, 'details', null, 'source');
        append(source, 'summary', '查看原始记录');
        if (item) {
            append(source, 'p', '原始观测', 'hint');
            raw(source, item.text, name + '原始观测');
        }
        if (items.length) {
            append(source, 'p', '证据明细', 'hint');
            raw(source, items.length === 1 ? items[0] : items, name + '证据明细');
        }
    }

    const candidates = get('hypotheses');
    candidates.replaceChildren();
    append(candidates, 'h3', '候选原因与反证');
    if (!result.hypotheses?.length) append(candidates, 'p', '尚无已记录的候选原因。', 'hint');
    for (const item of result.hypotheses || []) {
        append(candidates, 'p', item.description);
        append(
            candidates,
            'code',
            [
                '状态 ' + (item.status || '待核实'),
                '支持证据 ' + (item.supporting_refs?.join('、') || '无'),
                '反证 ' + (item.opposing_refs?.join('、') || '无'),
            ].join(' · '),
        );
    }
}

function stepTitle(item) {
    if (item.kind === 'model') {
        const operation = { Plan: '制定计划', executor: '执行步骤', Act: '调整计划', Response: '生成总结' }[
            item.operation
        ];
        return '脚本调用 · ' + (operation || item.operation || '模型响应');
    }
    return (
        tools[item.tool] ||
        item.event?.message ||
        item.tool ||
        item.name ||
        item.node ||
        item.type ||
        '运行步骤'
    );
}

function renderResult(data, key) {
    const result = data.diagnosis_result || {};
    const evidence = data.evidence || [];
    const trace = data.trace || [];
    get('result-title').textContent = strategyName(key) + ' 重放结果';
    get('outcome').textContent = labels[result.outcome] || result.outcome || '结果待复核';
    get('outcome').dataset.tone =
        result.outcome === 'dependency_failed'
            ? 'error'
            : result.outcome === 'no_active_alerts'
              ? 'neutral'
              : 'review';
    get('summary').textContent = result.summary || '没有可用的诊断总结。';
    get('metrics').replaceChildren();
    for (const [title, value] of [
        ['脚本调用', data.usage?.model_calls ?? '—'],
        ['工具调用', trace.filter((entry) => entry.kind === 'tool').length],
        ['证据记录', evidence.length],
        [
            '本机耗时',
            Number.isFinite(data.elapsed_seconds)
                ? Math.round(1000 * data.elapsed_seconds).toLocaleString('zh-CN') + ' ms'
                : '—',
        ],
    ]) {
        const group = append(get('metrics'), 'div');
        append(group, 'dt', title);
        append(group, 'dd', value);
    }
    renderEvidence(result, evidence);
    const limits = get('limitations');
    limits.replaceChildren();
    for (const [label, values] of [
        ['缺失证据', result.missing_evidence],
        ['后续检查', result.next_checks],
        ['范围限制', result.limitations],
        ['校验问题', result.validation_issues],
        ['运行错误', data.errors],
    ]) {
        if (!values?.length) continue;
        const group = append(limits, 'p');
        append(group, 'strong', label);
        append(group, 'span', values.map(text).join(' · '));
    }
    if (!limits.children.length) append(limits, 'p', '未记录额外限制，仍需人工复核。');
    get('trace-fold').open = get('raw-fold').open = false;
    get('step-count').textContent = trace.length + ' 步';
    get('trace').replaceChildren();
    for (const [i, item] of trace.entries()) {
        const row = append(get('trace'), 'li');
        const fold = append(row, 'details');
        const summary = append(fold, 'summary');
        append(summary, 'span', ordinal(i), 'step-number');
        append(summary, 'span', stepTitle(item));
        raw(fold, item, '步骤 ' + (i + 1) + ' 明细');
    }
    if (!trace.length) append(get('trace'), 'li', '该次重放未产生工具轨迹。');
    get('raw-result').textContent = JSON.stringify(data, null, 2);
    get('result').hidden = false;
}

async function run() {
    if (!state.selected || state.running) return;
    const key = strategy();
    const id = state.selected.id;
    const focused = document.activeElement === get('run');
    setBusy(true);
    get('result').hidden = true;
    get('run-label').textContent = '重放中…';
    status('正在收集工具证据和诊断轨迹…');
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 25000);
    try {
        const query = new URLSearchParams({ case_id: id, strategy: key });
        const response = await fetch('/api/replay?' + query, { signal: controller.signal });
        if (!response.ok) {
            const reason = {
                429: '另一个重放仍在运行，请稍后重试。',
                504: '本机重放超时，请稍后重试。',
            }[response.status];
            status(reason || '重放失败，请检查本机演练服务后重试。', true);
            return;
        }
        const data = await response.json();
        if (data.case_id !== id || data.strategy !== key || data.mode !== 'replay') {
            status('报告与当前的案例或策略不匹配，请重新运行。', true);
            return;
        }
        renderResult(data, key);
        state.results.set(key, data);
        status('重放完成 · ' + get('outcome').textContent);
    } catch (error) {
        status(
            error.name === 'AbortError'
                ? '本机请求超时，请稍后重试。'
                : '未取得重放结果，请检查本机服务后重试。',
            true,
        );
    } finally {
        clearTimeout(timer);
        setBusy(false);
        get('run-label').textContent = get('result').hidden ? '重试' : '再次重放';
        if (focused && document.activeElement === document.body) get('run').focus({ preventScroll: true });
    }
}

async function init() {
    get('retry').hidden = true;
    get('run').hidden = false;
    get('case-count').textContent = '加载中';
    status('正在加载案例…');
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 10000);
    try {
        const response = await fetch('/api/cases', { signal: controller.signal });
        if (!response.ok) throw new Error('cases');
        const data = await response.json();
        state.cases = data.cases;
        get('cases').replaceChildren();
        get('case-picker').replaceChildren();
        get('case-count').textContent = state.cases.length + ' 个';
        if (!state.cases.length) {
            status('没有可用的内置案例。');
            get('retry').hidden = false;
            get('run').hidden = true;
            return;
        }
        for (const [i, item] of state.cases.entries()) {
            const title = item.title || item.id;
            const button = append(get('cases'), 'button', '', 'case-button');
            button.type = 'button';
            button.dataset.caseId = item.id;
            append(button, 'span', ordinal(i), 'case-number');
            append(button, 'span', title);
            button.addEventListener('click', () => selectCase(item));
            append(get('case-picker'), 'option', ordinal(i) + '  ' + title).value = item.id;
        }
        selectCase(state.cases[0]);
    } catch {
        get('case-count').textContent = '未加载';
        get('retry').hidden = false;
        get('run').hidden = true;
        status('案例加载失败。请检查本机演练服务是否正在运行。', true);
    } finally {
        clearTimeout(timeout);
    }
}

get('run').addEventListener('click', run);
get('retry').addEventListener('click', init);
get('case-picker').addEventListener('change', (event) =>
    selectCase(state.cases.find((item) => item.id === event.target.value)),
);
get('experiment').addEventListener('change', showStrategy);
init();
