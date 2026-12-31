const {test} = require('node:test');
const assert = require('node:assert/strict');
const {size, mutation} = require('../static/knowledge.js').OnCallKnowledge;

test('knowledge actions only expose publishing a template when the ledger confirms its absence', () => {
    assert.equal(mutation({can_upload: true, template: true, status: 'template'}), 'publish');
    assert.equal(mutation({can_upload: false, template: true, status: 'template'}), null);
    for (const status of ['legacy', 'unknown', 'pending', 'indexed']) {
        assert.equal(mutation({can_upload: true, can_rebuild: true, template: true, status}), null);
    }
});

test('knowledge rebuilding is hidden from readers and unavailable when the ledger is unknown', () => {
    assert.equal(mutation({can_upload: true, can_rebuild: false, status: 'pending'}), null);
    assert.equal(mutation({can_rebuild: true, status: 'unknown'}), null);
    assert.equal(mutation({can_rebuild: true, status: 'pending'}), 'rebuild');
    assert.equal(mutation({can_rebuild: true, status: 'legacy'}), 'rebuild');
});

test('knowledge file size preserves small text sizes and displays configured upper bounds', () => {
    assert.equal(size(211), '211 B');
    assert.equal(size(2048), '2.0 KB');
    assert.equal(size(10 * 1024 * 1024), '10.0 MB');
});
