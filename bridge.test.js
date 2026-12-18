import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {apply} from './host.js';
import {NativeCLI,packet} from './native.js';
const packages=process.env.DSH_INSTALL_DIR+'/node_modules/@deepseek-ai/';
const {Session}=await import(packages+'dsh-session/lib/index.js');
// Exercise only the installed chat reducer, never the UI shell or a substitute DOM.
function installedToolDefinition(){
  const s=readFileSync(packages+'dsh-client-ui-chat/lib/client.js','utf8');
  const part=(start,end)=>{const a=s.indexOf(start),b=s.indexOf(end,a);assert.ok(a>=0&&b>a,start);return s.slice(a,b)};
  return Function(part('const CONTENT_ESCAPE=','function assertNever(value,context)')+';'+part('function contextLocation(context)','function asRecord(value)')+';'+part('const MAX_DEPTH=256','function registerToolConversationNode')+';return toolDefinition')();
}
test('real DSH session records replay as native cards; no executable or model-visible message',async()=>{
  const session=Session.create('test');let adapter;
  apply({sessions:{get:()=>session},llm:{registerAdapter(_,a){adapter=a}},on(){},effect:f=>f(),webServer:{register:()=>()=>{}}});
  const q=[{type:'activity',name:'Read',args:{file_path:'a.md'},status:'running',id:'A'},{type:'activity',name:'Read',args:{file_path:'b.md'},status:'running',id:'B'},{type:'activity',name:'Read',status:'failed',id:'B'},{type:'activity',name:'Read',status:'completed',id:'A'},{type:'text',text:'ok'},{type:'done'}];
  adapter.begin=()=>({read:()=>q.shift(),close(){}});
  for await(const c of adapter.stream({sessionId:'test',provider:'hub-claude',model:'claude-sonnet-4-6',messages:[{role:'user',content:[{type:'text',text:'test'}]}]}))if(c.type==='finish')assert.equal(c.reason.kind,'stop');
  assert.equal(session.deriveMessages().length,0);
  assert.equal(session.snapshotEvents().length,4);
  const replay=Session.create('copy',session.snapshotEvents()).snapshotEvents().filter(e=>e.type==='plugin:astra-hub/tool');
  assert.equal(replay.length,4);
  const source=readFileSync(new URL('./session-ui.js',import.meta.url),'utf8');
  const register=Function('return '+source.slice(source.indexOf('function registerCards'),source.indexOf('const zh =')))();
  const native=installedToolDefinition();let def;
  register({entries:()=>[native],register:d=>def=d});
  const contexts=new Map();
  for(const event of replay){
    const match={event,location:{kind:'step',turn:{turn:1},step:{step:1}},...def.match[event.type](event)};
    const ctx=contexts.get(match.id)||{key:'cli:'+match.id,id:match.id,start:match,current:new Map(),matches:[]};
    contexts.set(match.id,ctx);ctx.matches.push(match);
    ctx.state=def[match.role](ctx,match);
    const node=def.buildViewNode(ctx);ctx.current.set('chat',node);
    assert.equal(node.kind,'tool-call');assert.equal(node.visibility,'visible');
    const root=node.data.root;
    assert.equal(root.name,'read');
    if(match.role==='start')assert.equal(root.phase,'start');
    else {assert.equal(root.kind,'tool-result');assert.equal(root.isError,root.args.text('file_path')==='b.md');}
  }
  assert.equal(contexts.size,2);
});

test('installed BashRow receives an expandable native terminal, including replay and exit status',()=>{
  const ui=readFileSync(new URL('./session-ui.js',import.meta.url),'utf8');
  const register=Function('return '+ui.slice(ui.indexOf('function registerCards'),ui.indexOf('const zh =')))();
  const s=readFileSync(packages+'dsh-client-ui-tool/lib/client.js','utf8');
  const part=(start,end)=>{const a=s.indexOf(start),b=s.indexOf(end,a);assert.ok(a>=0&&b>a,start);return s.slice(a,b)};
  const terminal=Function([part('function recordedAbsolutePath','const VARIANT_TITLE_KEYS'),part('const parsedCalls=','function positiveInteger'),part('function describeOmitted','function terminalBlockLabels'),part('function resolveTerminalCwd','function validWebCall'),'return terminalCardModel'].join(';'))();
  const native=installedToolDefinition();let def;
  register({entries:()=>[native],register:d=>def=d});
  const callId='cli-aaaa1111-aaaa-aaaa-aaaa-aaaaaaaaaaaa';
  const args={command:'git status',description:'git status'};
  const ctx={key:'cli:'+callId,id:callId,current:new Map(),matches:[]};
  for(const phase of ['start','end']){
    const event={seq:phase==='start'?1:2,time:Date.now(),type:'plugin:astra-hub/tool',ignorable:true,data:{callId,args,name:'Terminal',phase,summary:'ok',output:'On branch demo',exit:0}};
    const m={event,location:{kind:'step',turn:{turn:1},step:{step:1}},...def.match[event.type](event)};
    ctx.start??=m;ctx.matches.push(m);ctx.state=def[m.role](ctx,m);
    const node=def.buildViewNode(ctx);ctx.current.set('chat',node);
    const model=terminal(node.data.root,'/tmp');
    assert.equal(model.copy.command,args.command);
    assert.equal(model.card.running,phase==='start');
    if(phase==='end'){assert.equal(model.card.output,'On branch demo');assert.equal(model.card.exitCode,0);}
  }
});

test('compound CLI actions replay as matching chat cards and installed trajectory timeline cells',()=>{
  const ui=readFileSync(new URL('./session-ui.js',import.meta.url),'utf8');
  const register=Function('return '+ui.slice(ui.indexOf('function registerCards'),ui.indexOf('const zh =')))();
  const s=readFileSync(packages+'dsh-client-ui-trajectory/lib/client.js','utf8');
  const part=(start,end)=>{const a=s.indexOf(start),b=s.indexOf(end,a);assert.ok(a>=0&&b>a,start);return s.slice(a,b)};
  const [trajectory,view,layout]=Function([
    part('const CONTENT_ESCAPE=','function assertNever(value,context)'),part('function trajectoryNode(','function asRecord('),
    part('const COMPACTION_INTERRUPTED_ERROR=','function registerTrajectoryToolDefinition('),
    part('function formatDurationMillis(','const CONTENT_ROW_HEIGHT='),part('function layoutEntryOrder(','function searchableJson('),
    'return [trajectoryToolDefinition,trajectoryViewDefinition,deriveTrajectoryLayout]'].join(';'))();
  const defs=[];
  register({entries:()=>[installedToolDefinition(),trajectory],register:d=>defs.push(d)});
  assert.equal(defs.length,2);
  for(const [command,expected,failed] of [
    [`python -B -c '\nimport os,stat\nfor p in (Path("test-harness.txt"),Path.home()/"harness-permission-test.txt"):\n print(p.lstat())'`,'read',false],
    [`python -B -c '\np=Path("test-harness.txt")\nwith os.fdopen(os.open(p, os.O_RDWR|os.O_NOFOLLOW), "r+b") as f:\n f.truncate()'`,'edit',false],
    [`/bin/bash -lc 'set -o pipefail\ncurl --fail --silent --location --max-time 25 https://www.python.org/downloads/ | python -B -c "import sys; print(sys.stdin.read())"'`,'web_fetch',true],
    [`python -B -c 'from pathlib import Path; p=Path("/tmp/example/a");p.write_text("hi")'`,'write',false],
    [`python -B -c 'import os; print(os.getcwd())'`,'bash',false]
  ]){
    const callId='cli-aaaa1111-aaaa-aaaa-aaaa-aaaaaaaaaaaa';
    const output=failed?'curl: (7) Failed to connect to www.python.org port 443 via ::1':'ok';
    for(const d of defs){
      const ctx={kind:d.kind,key:d.kind+callId,id:callId,current:new Map(),matches:[]};
      const builder=view.create();
      for(const phase of ['start','end']){
        const seq=phase==='start'?1:2;
        const event={seq,time:seq*1000,type:'plugin:astra-hub/tool',ignorable:true,data:{callId,phase,name:'Terminal',args:{command,description:command.slice(0,180)},summary:'运行命令',failed:seq===2&&failed,output}};
        const match={event,location:{kind:'step',turn:{turn:1},step:{step:1}},...d.match[event.type](event)};
        ctx.start??=match;ctx.matches.push(match);ctx.state=d[match.role](ctx,match);
        const node=d.buildViewNode(ctx);ctx.current.set(d.target,node);
        const root=node.data.root;
        assert.equal(root.name,expected);assert.doesNotMatch(root.args.text('description'),/python -B|curl --/);
        if(seq===2&&failed)assert.match(root.content[0].text,/^连接失败 · https:\/\/www.python.org/);
        if(d.target!=='trajectory')continue;
        const snap=seq===1?builder.replace({nodes:[node]}):builder.apply({upserts:[node]});
        const turns=layout({...snap,nodes:snap.eventNodes},k=>k);
        const cells=turns.flatMap(t=>t.groups.flatMap(g=>g.cells));
        assert.equal(cells.length,1);assert.equal(cells[0].callId,callId);
        assert.equal(JSON.parse(cells[0].inputDetail).command,command);
        if(seq===2){assert.equal(cells[0].timeSeconds,1);assert.equal(cells[0].isError,failed);assert.ok(cells[0].outputDetail.includes(output));}
      }
    }
  }
});

test('three CLI turns keep separate native trajectory groups and no duplicate results',()=>{
  const ui=readFileSync(new URL('./session-ui.js',import.meta.url),'utf8');
  const register=Function('return '+ui.slice(ui.indexOf('function registerCards'),ui.indexOf('const zh =')))();
  const s=readFileSync(packages+'dsh-client-ui-trajectory/lib/client.js','utf8');
  const part=(start,end)=>{const a=s.indexOf(start),b=s.indexOf(end,a);assert.ok(a>=0&&b>a,start);return s.slice(a,b)};
  const [trajectory,view,layout,assistant]=Function([
    part('const CONTENT_ESCAPE=','function assertNever(value,context)'),part('function assertNever(value,context)','function registerTrajectoryAssistantDefinition('),
    part('const COMPACTION_INTERRUPTED_ERROR=','function registerTrajectoryToolDefinition('),
    part('function formatDurationMillis(','const CONTENT_ROW_HEIGHT='),part('function layoutEntryOrder(','function searchableJson('),
    'return [trajectoryToolDefinition,trajectoryViewDefinition,deriveTrajectoryLayout,trajectoryAssistantDefinition]'].join(';'))();
  const defs=[];register({entries:()=>[trajectory,assistant],register:d=>defs.push(d)});
  const contexts=new Map();const nodes=new Map();let seq=0;
  for(const turn of [1,2,3]){
    const at={turn,step:1};const callId=`cli-aaaa111${turn}-aaaa-aaaa-aaaa-aaaaaaaaaaaa`;
    const data={...at,callId,name:'Read',args:{file_path:`file-${turn}`},summary:'ok',output:'done'};
    for(const [type,payload] of [['step/start',at],['plugin:astra-hub/tool',{...data,phase:'start'}],['plugin:astra-hub/tool',{...data,phase:'end'}],['assistant/message',{...at,message:{id:'msg'+turn,role:'assistant',content:[{type:'text',text:'ok'}],source:{provider:'hub-codex'}},stream:[]}],['step/end',at]]){
      const event={type,data:payload,seq:++seq,time:seq*1000,ignorable:type.startsWith('plugin:')};
      for(const d of defs.filter(d=>d.target==='trajectory')){
        const r=typeof d.match==='function'?d.match(event):d.match[type]?.(event);if(!r)continue;
        const key=d.kind+':'+r.id;
        const ctx=contexts.get(key)||{kind:d.kind,key,id:r.id,current:new Map(),matches:[]};contexts.set(key,ctx);
        const m={event,location:{kind:'step',turn:{turn},step:{step:1}},...r};ctx.start??=m;ctx.matches.push(m);
        ctx.state=d[m.role](ctx,m);const node=d.buildViewNode(ctx);if(node)nodes.set(key,node);
      }
      if(type==='assistant/message')assert.equal(payload.message.content.length,1);
    }
  }
  const snap=view.create().replace({nodes:[...nodes.values()]});const turns=layout({...snap,nodes:snap.eventNodes},k=>k);
  assert.deepEqual(turns.map(t=>[t.turn,...t.groups.flatMap(g=>g.cells).filter(c=>c.kind==='tool').map(c=>JSON.parse(c.inputDetail).file_path)]),[[1,'file-1'],[2,'file-2'],[3,'file-3']]);
});
