import test from 'node:test';
import assert from 'node:assert/strict';
import {NativeCLI,deltaUsage,packet} from './native.js';
import {apply} from './index.js';
const user=text=>({role:'user',content:[{type:'text',text}]});
const opts={provider:'hub-codex',model:'astra',sessionId:'one',messages:[user('hello')]};
function harness(){
  let sent;
  const engine=new NativeCLI(req=>{
    sent=req;
    const events=[{type:'session',id:'thread'},{type:'text',text:'reply'},{type:'done'}];
    return {read:()=>events.shift(),close(){}};
  });
  return {engine,get sent(){return sent}};
}
test('edited assistant reply invalidates the CLI cursor',async()=>{
  const h=harness();const chunks=await Array.fromAsync(h.engine.stream(opts));
  const source={provider:opts.provider,model:opts.model,replayState:chunks.at(-1).replayState};
  const next=text=>packet({...opts,messages:[...opts.messages,{role:'assistant',source,content:[{type:'text',text}]},user('next')]});
  assert.equal(next('reply').resume,'thread');assert.equal(next('edited').resume,null);
});
test('reset counters are not billed as zero',()=>{
  const prior={inputTokens:100,outputTokens:50};
  assert.deepEqual(deltaUsage({inputTokens:15,outputTokens:5},prior),{inputTokens:15,outputTokens:5});
  assert.deepEqual(deltaUsage({inputTokens:115,outputTokens:55},prior),{inputTokens:15,outputTokens:5});
});
test('workspace switch follows the active session projection',()=>{
  const session={header:{cwd:'/initial'}};let engine;let cwd='/current';
  apply({workingDirectory:{get:s=>{assert.equal(s,session);return cwd}},sessions:{get:()=>session},llm:{registerAdapter(_,a){engine=a}},on(){},effect:f=>f(),webServer:{register:()=>()=>{}}});
  assert.equal(engine.directory('one'),'/current');cwd='/changed';assert.equal(engine.directory('one'),'/changed');
});
test('only attached user images travel to the CLI, never replay state',async()=>{
  const h=harness();const attachment={attachmentId:'example',width:8,height:8};
  h.engine.attachments={readImageRequest:async ref=>{assert.equal(ref,attachment);return {data:Buffer.from('example-image'),mediaType:'image/png'}}};
  const messages=[{role:'user',content:[{type:'image',attachment},{type:'image',attachment,offloaded:true}]}];
  const result=await Array.fromAsync(h.engine.stream({...opts,messages}));
  assert.equal(h.sent.images.length,1);assert.equal(h.sent.images[0].data,Buffer.from('example-image').toString('base64'));
  assert.ok(!JSON.stringify(result).includes(h.sent.images[0].data));
});
