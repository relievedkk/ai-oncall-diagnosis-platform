const test = require('node:test');
const assert = require('node:assert/strict');
const {upstream, value} = require('../static/observability.js');

test('impact traversal is bounded and excludes the origin in a cyclic graph', () => {
    const services = [
        {name:'api', depends_on:['orders', 'billing']},
        {name:'orders', depends_on:['api', 'billing']},
        {name:'billing', depends_on:['api']},
        {name:'other', depends_on:[]},
        {name:'web', depends_on:['api']}
    ];
    const impact = upstream(services, 'billing');
    assert.deepEqual(impact.direct, ['api', 'orders']);
    assert.deepEqual(impact.all, ['api', 'orders', 'web']);
    assert.deepEqual(upstream(services, 'other'), {direct:[], all:[]});
});

test('metric display separates empty, failed, zero and inapplicable readings', () => {
    assert.equal(value('up', {status:'available', up_targets:0, current_series:3}), '0 / 3');
    assert.equal(value('error_rate', {status:'available', latest:0}), '0%');
    assert.equal(value('error_rate', {status:'no_traffic'}), '无流量');
    assert.equal(value('cpu', {status:'no_data'}), '无数据');
    assert.equal(value('cpu', {status:'timeout'}), '查询超时');
    assert.equal(value('cpu', {status:'stale'}), '末次缺样');
    assert.equal(value('cpu'), '未配置');
    assert.equal(value('latency_p95', {status:'available', latest:0.025}), '25 ms');
});
