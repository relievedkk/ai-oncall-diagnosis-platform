const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const vm = require('node:vm');
const {setImmediate: tick} = require('node:timers/promises');

class Element {
    constructor(tag) { this.tag=tag; this.children=[]; this.isConnected=true; }
    append(...items){this.children.push(...items);}
    replaceChildren(...items){this.children=items;}
    setAttribute(name,value){this[name]=value;}
    flat(){return [this,...this.children.flatMap(child=>child.flat())];}
    find(text){return this.flat().find(el=>el.textContent===text);}
}

const item={
    id:'proposal-1', adapter:'scale_https', target_service:'orders', risk_level:'r2',
    action_type:'scale_out', baseline_replicas:2, status:'awaiting_approval', policy_reason:'scale_https_approval',
    evidence:[], intent:{reason:'<script>untrusted</script>'}
};

function fixture(role='operator') {
    const window={}, root=new Element('main'), calls=[];
    vm.runInNewContext(fs.readFileSync(require.resolve('../static/remediation.js'),'utf8'),{
        window,document:{createElement:tag=>new Element(tag)},clearTimeout,setTimeout
    });
    const ctrl={app:{
        currentUser:{role},
        authFetch:async(path,options)=>{
            calls.push({path,options});
            const result=options.method==='POST'?{...item,status:'approved'}:item;
            return {ok:true,json:async()=>result};
        },
        ensureAuthenticated(){},
        getRequestHeaders:headers=>({...headers,'X-CSRF-Token':'test'})
    }};
    const cleanup=window.OnCallRemediation.mount(root,ctrl,item.id);
    return {root,cleanup,calls};
}

test('live approval requires exact service, uses CSRF and suppresses double submission',async t=>{
    const {root,cleanup,calls}=fixture();
    t.after(cleanup);
    await tick();
    assert.equal(root.find(item.intent.reason).tag,'p');
    const button=root.find('批准真实扩容');
    const input=root.flat().find(el=>el.tag==='input');
    assert.equal(button.disabled,true);
    input.value='wrong';input.oninput();
    assert.equal(button.disabled,true);
    input.value='orders';input.oninput();
    assert.equal(button.disabled,false);
    await Promise.all([button.onclick(),button.onclick()]);
    assert.equal(calls.length,2);
    const {options,path}=calls[1];
    assert.equal(path,'/api/remediations/proposal-1/decision');
    assert.equal(options.method,'POST');
    assert.equal(options.headers['X-CSRF-Token'],'test');
    assert.deepEqual(JSON.parse(options.body),{decision:'approve',confirm_service:'orders'});
    assert.ok(root.find('已批准'));
});

test('viewers see no controls, and late responses cannot replace a different module',async t=>{
    const viewer=fixture('viewer');
    t.after(viewer.cleanup);
    const late=fixture();
    late.cleanup();
    await tick();
    assert.ok(viewer.root.find('当前账号仅可查阅处置记录。'));
    assert.equal(viewer.root.find('批准真实扩容'),undefined);
    assert.equal(late.root.find(item.intent.reason),undefined);
});
