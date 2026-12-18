import test from 'node:test';
import assert from 'node:assert/strict';
import {NativeCLI} from './native.js';
import {bindPermissions} from './permissions.js';

function fixture(mode='workspace-write', approval='ask') {
  const session={id:'test'};
  const agent={session};
  const calls=[], replies=[], requests=[], reports=[];
  let changed;
  const ctx={on:(key,fn)=>{changed=fn},agents:{get:()=>agent},sessions:{get:()=>session},
    permissionPresets:{current:()=>mode},sandboxPolicy:{resolve:()=>({mode})},
    approval:{overrideOf:()=>approval,request:async r=>{calls.push(r);return 'allowed-once'}}};
  const cli=new NativeCLI(req=>{
    requests.push(req);
    const q=[{type:'activity',name:'Bash',id:'one',status:'running'},
      {type:'approval',id:7,tool:'bash',itemId:'one',reason:'Codex CLI\ncommand preview'},
      {type:'activity',name:'Bash',id:'one',status:'completed'},
      {type:'text',text:'ok'},{type:'done'}];
    const controller=new AbortController();
    return {signal:controller.signal,read:()=>q.shift(),write:d=>replies.push(d),close:()=>controller.abort()};
  },(_,data)=>reports.push(data));
  bindPermissions(ctx,cli,o=>o.live);
  const options={provider:'hub-codex',model:'gpt-5',sessionId:'test',live:true,reasoningEffort:'high',messages:[{role:'user',content:[{type:'text',text:'hello'}]}]};
  return {cli,calls,replies,requests,reports,ctx,agent,options,change:()=>changed(session,{type:'sandbox/mode'}),run:()=>Array.fromAsync(cli.stream(options))};
}
test('only the original agent gets a one-shot request; the audit reason omits command details', async()=>{
  const f=fixture(); const chunks=await f.run();
  assert.equal(chunks.at(-1).reason.kind,'stop');
  assert.equal(f.calls[0].agent,f.agent);assert.equal(f.calls[0].callId,f.reports.find(e=>e.card).card.callId);
  assert.equal(f.calls[0].reason,'Codex CLI');assert.match(f.calls[0].displayReason.zh,/preview/);
  assert.deepEqual(f.replies,[{id:7,allow:true}]);assert.equal(f.requests[0].effort,'high');
  assert.equal((await f.cli.resolveModel(f.options.provider,f.options.model)).reasoning.efforts.at(-1).name,'high');
});
test('no grant on rejection, unavailable UI or adapter errors',async()=>{
  for(const outcome of ['rejected','cancelled','unavailable','error']){
    const f=fixture();f.ctx.approval.request=async()=>{if(outcome==='error')throw Error();return outcome};
    await f.run();assert.deepEqual(f.replies,[{id:7,allow:false}]);
  }
});
test('full access stays scoped to a live turn, never grants an unexpected escalation',async()=>{
  const f=fixture('danger-full-access','never');await f.run();
  assert.equal(f.requests[0].policy.mode,'danger-full-access');assert.equal(f.calls.length,0);assert.equal(f.replies[0].allow,false);
  f.options.purpose='title';await f.run();assert.equal(f.requests[1].policy.mode,'read-only');
  delete f.options.purpose;f.options.live=false;await f.run();assert.equal(f.requests[2].policy.mode,'read-only');
});
test('permission switch withdraws pending approval and discards late confirmation',async()=>{
  const f=fixture();f.ctx.approval.request=async req=>{f.change();assert.ok(req.signal.aborted);return 'allowed-once'};
  const chunks=await f.run();assert.equal(chunks.at(-1).reason.kind,'aborted');assert.ok(!f.replies.some(x=>x.allow));
});
