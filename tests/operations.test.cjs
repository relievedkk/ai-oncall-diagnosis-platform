const {test} = require('node:test');
const assert = require('node:assert/strict');
const {moduleRoute} = require('../static/workspace.js');
const {percent,reportText,timeLabel} = require('../static/operations.js');

test('module routing supports decoded identifiers and rejects ambiguous job routes', () => {
    assert.deepEqual(moduleRoute('#services/checkout'), {key:'services',param:'checkout'});
    assert.deepEqual(moduleRoute('#knowledge/%E6%94%AF%E4%BB%98'), {key:'knowledge',param:'支付'});
    for(const key of ['#reviews/../other','#reviews/a%2Fb','#reviews/%zx','#constructor','#assistant']) {
        assert.equal(moduleRoute(key),null);
    }
});

test('empty and low-quality cohorts stay distinguishable', () => {
    assert.equal(percent(0,0),'未评估');
    assert.equal(percent(0,8),'0%');
    assert.equal(percent(1,3),'33.3%');
    assert.equal(timeLabel(null),'—');
    assert.equal(timeLabel(0),'0 秒');
});

test('export uses the saved version and emits untrusted fields as Markdown literals', () => {
    const md=reportText({
        selected:7, id:'demo', actor:'Lin', selected_at:'2026-12-29',
        snapshot:{alert:'A',service:'checkout',observations:[]},
        content:{finding:'unknown',impact:'one\r\n# injected\n\n<img src=x>',cause:'TBD',
            resolution:'resolved',actions:[{task:'review',owner:'张工',due:'2026-12-30',done:false}]}
    });
    assert.match(md,/故障复盘 · v7/);
    assert.match(md,/张工/);
    assert.doesNotMatch(md,/^(# injected|<img)/m);
});
