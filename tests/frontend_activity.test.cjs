const test = require('node:test');
const assert = require('node:assert/strict');
const { axisTop, intervalLabel, points } = require('../static/activity.js');
const { countGroup, badgeCount, groups } = require('../static/workspace.js');

const start = Date.parse('2026-09-01T16:00:00Z');
const series = {
    started_at: new Date(start).toISOString(),
    interval_seconds: 3600,
    bins: [
        { queued: 1, completed: 2 },
        {},
        { running: 1, retrying: 2, failed: 1, dead_lettered: 1, interrupted: 1 },
    ],
};
const failures = groups[4][1];
const project = (state) => points(series, state, countGroup, failures);

test('visible count labels stay compact without changing the numeric totals', () => {
    assert.equal(badgeCount(0), '0');
    assert.equal(badgeCount(1234), '1,234');
    assert.equal(badgeCount(12500), '1.3万');
    assert.equal(badgeCount(200000000), '2亿');
});

test('chart preserves empty time slots without extrapolating unseen jobs', () => {
    const data = project('');
    assert.deepEqual(
        data.map((p) => p.count),
        [3, 0, 6]
    );
    assert.deepEqual(
        data.map((p) => p.failed),
        [0, 0, 3]
    );
    assert.equal(data[0].from, start);
    assert.equal(data[0].to, data[1].from);
    assert.equal(data.at(-1).to, start + 10800000);
    for (const input of [null, {}, { ...series, started_at: '?' }, { ...series, interval_seconds: 0 }]) {
        assert.deepEqual(points(input, '', countGroup, failures), []);
    }
});

test('submitted state groups filter both the volume and the error series', () => {
    const combined = groups.slice(1).map((group) => project(group[1]));
    for (const [i, all] of project('').entries()) {
        for (const key of ['count', 'failed']) {
            assert.equal(
                combined.reduce((sum, group) => sum + group[i][key], 0),
                all[key]
            );
        }
    }
    assert.equal(project(groups[2][1]).at(-1).failed, 0);
    assert.equal(project(groups[2][1]).at(-1).count, 3);
    assert.equal(project(failures).at(-1).failed, 3);
    assert.equal(project('interrupted').at(-1).count, 1);
});

test('axis ticks remain integral and enclose the data for every order of magnitude', () => {
    for (const peak of [0, 1, 2, 3, 4, 6, 9, 11, 39, 49, 50, 301, 9999, 1234567]) {
        const top = axisTop(peak);
        assert.ok(top >= peak && top > 0);
        assert.equal(top % 4, 0);
    }
    assert.equal(intervalLabel(120), '每 2 分钟');
    assert.equal(intervalLabel(21600), '每 6 小时');
    assert.equal(intervalLabel(259200), '每 3 天');
    assert.equal(intervalLabel(123), '每 123 秒');
});
