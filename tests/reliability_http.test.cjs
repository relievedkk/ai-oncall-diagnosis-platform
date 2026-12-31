'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { runInNewContext } = require('node:vm');
const { setImmediate: tick } = require('node:timers/promises');
const { day } = require('../static/public-http-v1.json');
const source = readFileSync(require.resolve('../static/reliability.js'), 'utf8');

class Element {
    constructor(tag) { this.tag = tag; this.children = []; this.attributes = {}; }
    setAttribute(key, value) { this.attributes[key] = value; }
    removeAttribute(key) { delete this.attributes[key]; }
    append(...items) { this.children.push(...items); }
    add(item) { this.append(item); }
    replaceChildren(...items) { this.children = items; }
    get text() {
        return this.children.map(x => x instanceof Element ? x.text : String(x)).join(' ');
    }
    *nodes() {
        yield this;
        for (const item of this.children) if (item instanceof Element) yield* item.nodes();
    }
}

async function scenario(answers) {
    const root = new Element('section');
    const calls = [];
    const service = 'store & checkout';
    const context = {
        window: {}, document: { createElement: tag => new Element(tag) },
        Option: class extends Element {}, URLSearchParams
    };
    runInNewContext(source, context);
    const result = {
        days: 7, as_of: '2026-12-08T00:00:02Z',
        items: [{service, state:'no_data', deadline:40, target:99.9, total:0, bad:0,
            actual:null, minimum:10, pending:0, latency:{n:0}, usage:{}, cost:{},
            failures:[], availability:true}]
    };
    const ctrl = { async api(path) {
        calls.push(path);
        if (path.startsWith('slo?')) return result;
        const value = answers.shift();
        if (value instanceof Error) throw value;
        return value;
    }};
    const unmount = context.window.OnCallReliability.mount(root, ctrl);
    await tick();
    const button = [...root.nodes()].find(n => n.tag === 'button' && n.text === '查询 HTTP 可用性');
    assert.ok(button, root.text);
    assert.equal(calls.length, 1, 'HTTP traffic must only be queried on demand');
    return { unmount, calls, async query() {
        const pending = button.onclick();
        assert.equal(button.disabled, true);
        assert.match(root.text, /正在查询 Prometheus/);
        await pending;
        assert.equal(button.disabled, false);
        assert.equal(calls.at(-1), 'availability?service=store+%26+checkout&days=7');
        return root.text.split('查询 HTTP 可用性').at(-1).split('预算按样本量')[0];
    }};
}

const demo = {
    total: day.total, state:'demo', is_demo:true, actual:100, by_class:day.classes,
    special_statuses:{444:day.closed_444,499:day.closed_499}, target:99.9, remaining:null
};

test('service details distinguish 100% non-5xx from the actual public 4xx counts', async () => {
    const page = await scenario([demo, {...demo, state:'ok', remaining:125}]);
    for (let i = 0; i < 2; i++) {
        const text = await page.query();
        assert.match(text, /HTTP 非 5xx 占比 100%/);
        for (const count of [day.total, day.classes['4xx'], day.closed_444, day.closed_499]) {
            assert.ok(text.includes(count.toLocaleString('zh-CN')));
        }
        assert.match(text, /演练数据不计入业务预算/);
        assert.match(text, /排查连接中断/);
        assert.doesNotMatch(text, /剩余预算|达标|请求成功率/);
    }
    page.unmount();
});

test('mixed sources and gaps clear any previously displayed service budget', async () => {
    const page = await scenario([
        {state:'ok', total:1200, actual:100, target:99.9, minimum:100, remaining:1.2},
        {...demo, state:'unavailable', reason:'mixed_sources'},
        {state:'no_data', total:0},
        {state:'unavailable'}
    ]);
    assert.match(await page.query(), /剩余预算 1.2 次/);
    const mixed = await page.query();
    assert.match(mixed, /来源混杂.*已跳过预算计算/);
    assert.doesNotMatch(mixed, /剩余预算|100%|达标/);
    for (let i = 0; i < 2; i++) {
        const empty = await page.query();
        assert.match(empty, /没有可信的 HTTP 样本/);
        assert.doesNotMatch(empty, /剩余预算|100%|非 5xx 占比/);
    }
    page.unmount();
});

test('service query can be retried after a temporary Prometheus error', async () => {
    const page = await scenario([new Error('监控暂不可用'), demo]);
    assert.match(await page.query(), /监控暂不可用/);
    const recovered = await page.query();
    assert.match(recovered, /演练数据/);
    assert.doesNotMatch(recovered, /监控暂不可用/);
    assert.equal(page.calls.length, 3);
    page.unmount();
});
