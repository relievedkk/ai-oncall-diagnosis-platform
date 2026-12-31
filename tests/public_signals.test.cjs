'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { webcrypto } = require('node:crypto');
globalThis.crypto ??= webcrypto;

const { check, verify, compare } = require('../static/public-signals.js');
const snapshot = require('../static/public-signals-v1.json');
const copy = () => JSON.parse(JSON.stringify(snapshot));

test('bundled report and Python canonical digest agree in JavaScript', async () => {
    assert.equal(check(snapshot), true);
    assert.equal(await verify(snapshot), snapshot);
    const reverse = Object.fromEntries(Object.entries(copy()).reverse());
    assert.equal(await verify(reverse), reverse);
    assert.match(compare(snapshot,reverse), /完全一致/);
});

test('invalid sections, mislabeled scope and impossible counts are rejected', () => {
    const mutations = [
        r => delete r.source,
        r => r.source.loghub_revision = './relative-path',
        r => r.production_eligible = true,
        r => r.scope = 'enterprise',
        r => r.passed = false,
        r => r.metrics.rows++,
        r => r.metrics.cpu_windows++,
        r => r.metrics.series[0].name = '../other',
        r => r.metrics.series[1].name = r.metrics.series[0].name,
        r => r.metrics.series[0].eligible_points = Number.MAX_SAFE_INTEGER + 1,
        r => r.metrics.series[0].median_hits = 1000,
        r => r.logs.non_alert_matches++,
        r => r.logs.largest_pattern = 1001,
        r => r.logs.level_counts.FATAL--,
        r => r.events.correct_queue--,
        r => r.events.days[0].date = '2026-02-30',
        r => r.events.days[0].products = -1,
        r => r.events.days.reverse(),
        r => r.events.one_delivery_each = false,
        r => r.events.days = [],
        r => r.events = null,
        r => r.metrics = {},
        r => r.logs = undefined,
    ];
    for (const change of mutations) {
        const report = copy();
        change(report);
        assert.equal(check(report), false, String(change));
        assert.throws(() => compare(snapshot,report));
    }
    for (const value of [null,undefined,[],false,{},1]) assert.equal(check(value),false);
});

test('a valid shape is insufficient after an unverified local change', async () => {
    const report = copy();
    report.metrics.threshold_percent++;
    assert.equal(check(report),true);
    await assert.rejects(verify(report), /摘要/);
    await assert.rejects(verify({}), /格式/);
});

test('version change, outcome change and threshold change remain distinct', () => {
    const report = copy();
    report.source.incident_sha256 = 'a'.repeat(64);
    assert.match(compare(snapshot,report), /版本不同/);
    report.source = copy().source;
    report.metrics.threshold_percent++;
    assert.match(compare(snapshot,report), /阈值不同/);
    report.metrics.threshold_percent--;
    report.logs.pattern_count++;
    assert.match(compare(snapshot,report), /日志分组 127 → 128/);
    report.passed = report.events.passed = false;
    report.events.resolved--;
    assert.match(compare(snapshot,report), /未通过/);
    assert.match(compare(report,report), /未通过/);
});

test('unverified local reports are declined without Web Crypto', async () => {
    const descriptor=Object.getOwnPropertyDescriptor(globalThis, 'crypto');
    try {
        Object.defineProperty(globalThis,'crypto',{value:undefined,configurable:true});
        await assert.rejects(verify(snapshot),/无法校验/);
        assert.equal(await verify(snapshot,{bundled:true}), snapshot);
    } finally {
        Object.defineProperty(globalThis,'crypto',descriptor);
    }
});

const { checkDelivery, verifyDelivery } = require('../static/public-signals.js');
const delivery = require('../static/public-delivery-v1.json');

test('the separate delivery exercise matches this incident projection and its own digest', async () => {
    assert.equal(await verifyDelivery(delivery,snapshot),delivery);
    assert.equal(delivery.routes.critical+delivery.routes.default,snapshot.events.cycles);
    const changed=copy();
    changed.source.projection_sha256='0'.repeat(64);
    assert.equal(checkDelivery(delivery,changed),false);
    const unverified = {...delivery,reclaimed:1};
    assert.equal(checkDelivery(unverified,snapshot),true);
    await assert.rejects(verifyDelivery(unverified,snapshot),/摘要/);
});

test('a replay cannot relabel the exercise as production or hide failures', async () => {
    for (const change of [
        d=>d.scope='internal', d=>d.production_eligible=true, d=>d.workflow='online',
        d=>d.routes.critical++, d=>d.routes.default--, d=>d.routes=null, d=>d.cycles++,
        d=>d.published--, d=>d.completed--, d=>d.reports--, d=>d.remaining++,
        d=>d.broker_deliveries--, d=>d.duplicate_ignored++, d=>d.recovery_first--,
        d=>d.notifications++, d=>d.reclaimed=0, d=>d.model_calls=1,
    ]) {
        const altered=JSON.parse(JSON.stringify(delivery));
        change(altered);
        assert.equal(checkDelivery(altered,snapshot),false,String(change));
        await assert.rejects(verifyDelivery(altered,snapshot),/不匹配/);
    }
    for (const wrong of [null,{},[]]) {
        assert.equal(checkDelivery(wrong,snapshot),false);
        assert.equal(checkDelivery(delivery,wrong),false);
    }
});

const { checkHttp, verifyHttp, compareHttp, httpRatio } = require('../static/public-signals.js');
const http = require('../static/public-http-v1.json');
const copyHttp = () => JSON.parse(JSON.stringify(http));

test('HTTP status bands reconcile by hour and match the Python digest', async () => {
    assert.equal(await verifyHttp(http),http);
    assert.equal(http.day.total,178939);
    assert.equal(http.hours.length,24);
    assert.equal(http.day.classes['4xx'],50157);
    assert.equal(http.day.classes['5xx'],0);
    assert.equal(httpRatio(http.day,false),100);
    assert.equal(httpRatio(http.day,true).toFixed(2),'73.20');
    assert.equal(http.day.closed_444+http.day.closed_499,47956);
    assert.match(compareHttp(http,copyHttp()),/完全一致/);
    for(const hour of http.hours) {
        assert.ok(httpRatio(hour,true)>=0 && httpRatio(hour,true)<=httpRatio(hour,false));
    }
});

test('HTTP replay refuses broken time coverage, client counts, licence and authority', async () => {
    for(const change of [
        d=>d.scope='internal', d=>d.production_eligible=true, d=>d.source.license='unknown',
        d=>d.source.doi='10.5281/zenodo.0', d=>d.passed='yes', d=>d.day.total++,
        d=>d.hours[1].total++, d=>d.hours.length--, d=>d.day.classes['4xx']--,
        d=>d.hours[0].closed_444++, d=>d.day.closed_499=-1,
        d=>d.day.closed_444=Number.MAX_SAFE_INTEGER, d=>d.hours[2]=null, d=>d.day=null,
        d=>d.minimum_minute=d.peak_minute, d=>d.start='2025-12-01', d=>d.minute_count++,
    ]) {
        const d=copyHttp();
        change(d);
        assert.equal(checkHttp(d),false,String(change));
        await assert.rejects(verifyHttp(d));
    }
    for (const bad of [null,{},false,'',[],snapshot,delivery]) assert.equal(checkHttp(bad),false);
    const swapped=copyHttp();
    swapped.hours.reverse();
    assert.equal(checkHttp(swapped),true);
    await assert.rejects(verifyHttp(swapped),/摘要/);
    const version=copyHttp();
    version.minutes_sha256='0'.repeat(64);
    assert.match(compareHttp(http,version),/版本不同/);
});
