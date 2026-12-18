window.__ModuleLoader__.load({
  id: '@local/astra-hub',
  factory(require) {
    const { createElement: h, useEffect, useState } = require('react');
    const ns = 'astra-native';
    // Project *only* in the UI. The host log has no synthetic tool/results,
    // and neither the DSH executor nor the next model request sees the calls.
    function registerCards(registry) {
      // Normalize on replay too. Descriptions are never used for execution or approval.
      function display(name, input) {
        const args={...input};
        const cmd=typeof args.command==='string'?args.command:'';
        if(!cmd || !['Terminal','Bash'].includes(name))return {name,args};
        const source=cmd.replaceAll(`'"'"'`,"'").replaceAll(`'\\''`,"'").replace(/\\(["'])/g,'$1')
          .replace(/^\s*(?:\S*\/)?(?:bash|sh|zsh|dash)\s+-\w*c\s+['"]?/, '')
          .replace(/^(?:\s*(?:source |\. |set -)[^;\n]*?(?:;|&&|\n))+/,'').trim();
        const as=(name,description,fields={})=>{
          const {command,description:old,...rest}=args;
          return {name,args:{description,...rest,...fields,command}};
        };
        const web=source.match(/(?:^|[;&|\n])\s*(?:\S*\/)?(?:curl|wget)\b[^|;\n]*?(https?:\/\/[^\s'"<>|;)]+)/i);
        const python=/(?:^|[\s/])python(?:3(?:\.\d+)?)?\s/.test(source);
        const url=web?.[1] || (python && source.match(/(?:urlopen|requests\.(?:get|head)|httpx\.get)\(\s*['"](https?:\/\/[^'"\s]+)/)?.[1]);
        if(url)return as('WebFetch',url,{url});
        if(python){
          const targets=[...source.matchAll(/\b(?:Path|open)\(\s*(?:r|b)?["']([^'"\n]{1,450})["']|Path\.home\(\)\s*\/\s*["']([^'"\n]{1,450})["']/g)]
            .map(m=>m[1]||'~/'+m[2]).filter(v=>!['rb','wb','r+b','w','r','a'].includes(v));
          const paths=[...new Set(targets)];
          const file=paths[0];
          const change=/\.(?:write|writelines|write_text|write_bytes|touch|truncate|unlink|rename|mkdir|chmod)\s*\(|\bO_(?:CREAT|TRUNC|WRONLY|APPEND)\b|\bopen\([^\n]*?,\s*['"][wax]/.test(source);
          const inspect=/\b(?:stat|lstat|fstat|exists|is_file|is_symlink|access|read|read_text|read_bytes|open|resolve)\s*\(|\bimport (?:os,\s*)?stat\b/.test(source);
          if(file && (change||inspect)){
            const type=change?(/\.(?:unlink|truncate|rename|chmod)\(|\bO_RDWR\b/.test(source)?'Edit':'Write'):'Read';
            return as(type,paths.join(' · ').slice(0,110),{file_path:file,paths});
          }
          if(/\.(?:glob|rglob|iterdir|listdir|walk)\(/.test(source))return as('Glob',file||'.',{path:file||'.',pattern:'*'});
          const script=source.match(/\b([\w.-]+\.py)\b/)?.[1];
          return as('Terminal',script?'Python · '+script:/\b(?:pytest|unittest)\b/.test(source)?'Python · 运行测试':'Python · 执行脚本');
        }
        const simple=source.match(/^(?:\S*\/)?([\w.-]+)(?:\s+([\w.-]+))?/);
        const tool=simple?.[1]||'Shell';
        const compact=/^(git|npm|pnpm|yarn|cargo|go|pip|uv|docker)$/.test(tool) && simple[2]?tool+' '+simple[2]:tool;
        const title=args.description||source;
        return as(name,title.length<65&&!/[\r\n;|]|(?:^|\s)-(?:lc|c|e)\s/.test(title)?title:compact);
      }
      function project(match, phase) {
        const { event, location } = match;
        const { callId, summary, failed, output, exit, meta } = event.data;
        const {name,args}=display(event.data.name,event.data.args);
        const names = { Read:'read', Glob:'glob', Grep:'grep', Terminal:'bash', Bash:'bash', Edit:'edit', Write:'write', NotebookEdit:'edit', WebSearch:'web_search', WebFetch:'web_fetch', 'View image':'read_image' };
        const tool = Object.hasOwn(names, name) ? names[name] : name;
        const at = { turn:location?.turn?.turn ?? 0, step:location?.step?.step ?? 0 };
        const shell=tool==='bash';
        const command=args.command;
        const body=typeof output==='string'?output:'';
        const failure=failed ? (/could not connect|failed to connect|connection refused/i.test(body)?'连接失败':/timed out/i.test(body)?'连接超时':/permission denied|operation not permitted/i.test(body)?'权限不足':/拒绝|未获授权/.test(summary)?'未获授权':'执行失败') : '';
        const target=args.url||args.file_path||args.description||name;
        const status=summary?.replace(/^运行命令\s*·\s*/, '');
        const text=(failed?`${failure} · ${String(target).split('\n')[0].slice(0,90)}\n\n`:'')+(shell ? (body || (failed || !command ? summary : '')) + (Number.isInteger(exit)?`\n[exit code: ${exit}]`:'')
          : [command && '$ '+command,body || (args.paths||args.queries||[args.url]).filter(Boolean).join('\n'),status].filter(Boolean).join('\n\n'));
        const data = phase === 'start'
          ? { ...at, callId, name:tool, arguments:JSON.stringify(args) }
          : { ...at, meta, message:{ source:{ callId }, content:[{ type:'text', text }], isError:!!failed } };
        return { ...match, event:{ seq:event.seq, time:event.time, type:phase === 'start' ? 'tool/call' : 'tool/result', data } };
      }
      // The installed trajectory ledger joins results to the assistant's call IDs.
      // Delegate every native step transition, augment only the final view copy.
      const assistant=registry.entries().find(d=>d.kind==='trajectory-assistant-step');
      if(assistant)registry.register({
        kind:'astra-trajectory-step',target:'trajectory',
        match(event){
          if(event.type==='plugin:astra-hub/tool'){
            const d=event.data;
            return event.ignorable&&d?.args&&typeof d.name==='string'&&/^cli-[a-f0-9-]{36}$/.test(d.callId)&&Number.isInteger(d.turn)&&Number.isInteger(d.step)?{id:`${d.turn}:${d.step}`,role:'update'}:null;
          }
          const matched=assistant.match(event);
          return matched?{...matched,exclusive:true}:null;
        },
        start:(ctx,m,r)=>assistant.start(ctx,m,r),
        update:(ctx,m)=>m.event.type==='plugin:astra-hub/tool'?ctx.state:assistant.update(ctx,m),
        publication:m=>m.event.type==='plugin:astra-hub/tool'?'immediate':assistant.publication?.(m)??'immediate',
        buildViewNode(ctx){
          const view=assistant.buildViewNode(ctx);
          if(!view?.data?.node)return view;
          const node=view.data.node;
          const calls=new Map();
          for(const m of ctx.matches){
            if(m.event.type!=='plugin:astra-hub/tool')continue;
            const {callId,name,arguments:argsRaw}=project(m,'start').event.data;
            calls.set(callId,{kind:'tool-call',callId,name,argsRaw});
          }
          if(!calls.size)return view;
          return {...view,data:{...view.data,node:{...node,blocks:[...calls.values(),...node.blocks]}}};
        }
      });
      for(const [kind,target,nativeKind] of [['astra-cli-trajectory','trajectory','trajectory-tool-call'],['astra-cli-call','chat','tool-call']]){
        const native=()=>registry.entries().find(d=>d.kind===nativeKind);
        registry.register({kind,target,
        match:{ 'plugin:astra-hub/tool': event => {
          const d = event.data;
          if (!event.ignorable || !d || typeof d.callId !== 'string' || !/^cli-[\da-f-]{36}$/.test(d.callId) ||
              typeof d.name !== 'string' || !d.args || !['start','end'].includes(d.phase) ||
              (d.phase === 'end' && typeof d.summary !== 'string')) return null;
          return { id:d.callId, role:d.phase === 'start' ? 'start' : 'update' };
        } },
        start:(ctx,m) => native()?.start(ctx, project(m,'start')) ?? null,
        update:(ctx,m) => {
          const def=native();
          if(!ctx.state || !def)return ctx.state;
          // Some CLI targets and command actions arrive only at completion.
          const start=project(m,'start');
          // Trajectory accepts only one start. Preserve the original clock when
          // rebuilding that start with targets reported on completion.
          start.event.time=ctx.start.event.time;
          start.event.seq=ctx.start.event.seq;
          const state=def.start(ctx,start);
          return def.update({...ctx,state},project(m,'end'));
        },
        buildViewNode:ctx => ctx.state ? native()?.buildViewNode(ctx) ?? null : null,
        });
      }
    }
    const zh = {
      discover:'测试已保存的渠道并获取模型',unavailable:'连接失败或不支持模型列表',routeName:'渠道标识（小写字母、数字、连字符）',addRoute:'新增渠道',deleteRoute:'删除渠道',efforts:'支持的思考档位',capacity:'上下文窗口（tokens）',maximum:'预留最大输出（tokens）',inherit:'跟随模型配置',autoInfo:'外部 CLI 不支持 DSH 原生 Auto 审查。当前只允许受限工作区操作。',replaceKey:'切换或恢复来源会移除此渠道的独立密钥，确认继续？',custom:'独立配置', reset:'恢复默认来源', follow:'跟随本机 CLI', privateKey:'密钥仅写入此内核的本机配置，不会显示或修改 DSH 密钥。更换地址必须重新输入。', keep:'留空保留原密钥', newKey:'输入新密钥', invalidApi:'请检查 HTTPS 地址和密钥。更换地址时必须输入新密钥。', newSkill:'新建技能',localSkill:'CLI 自建',shared:'共享',copySkill:'另存为 CLI 副本',skillName:'技能名称',skillError:'请检查名称是否重复、格式是否正确，或目录是否已被其他技能占用。',conflict:'同名目录未托管',skillHelp:'使用小写字母、数字和连字符。填写描述和正文，保存后分别启用。',view:'查看',skillDesc:'简要描述技能用途', engines:'所有内核', apiHelp:'仅修改 WebView 中对应的 CLI 渠道。共享此渠道的模型一起生效。', status:'状态',
      permissions:'会话权限',ask:'需要时询问',never:'不弹出审批',cliSkills:'同步到 Codex CLI 和 Claude Code',cliApi:'CLI 渠道与凭据来源',missingPage:'原版页面未加载。请确认对应插件已启用，然后刷新页面。',rebuild:'下次重建上下文', undo:'取消重建', rebuildHint:'下次调用此会话的 CLI 时，用 DSH 可见历史新建线程，不再续接 CLI 私有记录。不会清空聊天；只在本次服务运行期间有效。', scheduled:'已安排重建，可在下次调用前取消。', undone:'已取消重建。', title:'内核', context:'上下文', skills:'技能管理', api:'API 管理',
      caption:'在会话的模型选择器中切换内核。这里管理 Codex CLI 和 Claude Code 的配置。',
      refresh:'刷新', loading:'加载中…', error:'加载失败，请检查 DSH 连接后重试。', saved:'已保存，下次启动 CLI 时生效。',
      empty:'还没有请求记录。发送一条消息后回到这里查看。', choose:'选择最近会话', recent:'最近一次请求',
      history:'对话内容', system:'系统规则', developer:'开发者指令', user:'你的消息', assistant:'助手回复', tool:'工具结果', other:'其他内容',
      scope:'这里统计 DSH 准备的消息大小，不是模型实际消耗的 Token。',
      external:'外部内核使用自己的指令和工具。新线程接收可见对话历史，续接时仅发送新增消息；不转发 DSH 系统与开发者指令。',
      files:'工作区规则', filesHint:'以下文件可供内核读取，不代表本次全部载入。', workspace:'项目约定', global:'个人约定', claude:'Claude Code 项目入口',
      resumed:'续接原线程', fresh:'新建线程', sent:'本次发送的文本', declared:'模型声明窗口',reported:'CLI 报告窗口',notReported:'未报告',window:'最近一次上下文占用', unknown:'内核未报告占用，不能用累计用量推算。',
      skillsHint:'管理两个 CLI 共享的技能，不影响 DSH 的技能开关。', search:'搜索技能', all:'全部', enabled:'已启用', disabled:'未启用', partial:'部分启用', enable:'启用', disable:'停用', none:'没有符合条件的技能。',

      apiHint:'选择 已保存的 CLI 渠道。',
      configured:'已配置', missing:'缺少密钥', edit:'编辑', cancel:'取消', save:'保存', source:'密钥来源', endpoint:'API 地址', models:'使用的模型', diff:'两个来源的密钥不同。',
      activityHint:'仅统计所选会话最近一次外部内核调用。工具由 CLI 执行；会话估价由计费插件按模型单价计算。',
      failed:'失败', stopped:'已停止', running:'执行中', done:'完成', calls:'工具调用', input:'输入', output:'输出', cache:'缓存读取', writes:'缓存写入', time:'耗时',
      locked:'内核运行中，暂不能修改设置。', cardError:'工具事件未能写入会话。', noCli:'这次请求使用的是 DSH 原生内核。',

    };
    const en = {
      discover:'Test saved provider and list models',unavailable:'Connection failed or model listing unsupported',routeName:'Route slug',addRoute:'Add provider',deleteRoute:'Delete provider',efforts:'Supported reasoning levels',capacity:'Context window (tokens)',maximum:'Reserved output (tokens)',inherit:'Model default',autoInfo:'CLI Auto is restricted to workspace operations; native review is unavailable.',replaceKey:'Switching sources will remove this custom key. Continue?',custom:'Custom',reset:'Restore default source',follow:'Local CLI',privateKey:'Saved only in local engine settings. Changing the URL requires a new key.',keep:'Blank keeps the current key',newKey:'Enter a new key',invalidApi:'Check the HTTPS URL and key. URL changes require a new key.',newSkill:'New skill',localSkill:'CLI local',shared:'Shared',copySkill:'Save a CLI copy',skillName:'Skill name',skillError:'Check the name, format or directory conflict.',conflict:'Unmanaged directory',skillHelp:'Use lowercase letters, digits and hyphens. Fill in the description and body, save and enable per engine.',view:'View',skillDesc:'Describe this skill',engines:'All engines',apiHelp:'Applies to the listed WebView CLI models only.',status:'Status',
      permissions:'Permissions',ask:'Ask when required',never:'No prompts',cliSkills:'Sync to Codex CLI and Claude Code',cliApi:'CLI credential sources',missingPage:'Original page unavailable. Enable the corresponding plugin and refresh.',rebuild:'Rebuild on next call', undo:'Cancel rebuild', rebuildHint:'Start a new CLI thread from visible history on the next call in this session. Chat is not deleted. Pending changes expire on service restart.',scheduled:'Rebuild scheduled.',undone:'Rebuild cancelled.',title:'Engines', context:'Context', skills:'Skills', api:'API settings', caption:'Switch engines in the model picker. Manage Codex CLI and Claude Code here.',
      refresh:'Refresh',loading:'Loading…',error:'Could not load. Check the connection and retry.',saved:'Saved for the next CLI launch.',empty:'Send a message first to see request data.',choose:'Recent session',recent:'Last request',history:'Conversation',system:'System rules',developer:'Developer instructions',user:'Your messages',assistant:'Assistant replies',tool:'Tool results',other:'Other',scope:'Sizes describe DSH messages, not token use.',external:'CLI engines use their own instructions and tools. New threads receive visible history, resumed threads receive new messages only. DSH system and developer instructions are omitted.',files:'Workspace rules',filesHint:'Available files, not proof of inclusion.',workspace:'Project rules',global:'User rules',claude:'Claude Code project entry',resumed:'Resumed thread',fresh:'New thread',sent:'Text sent',declared:'Declared context',reported:'CLI-reported context',notReported:'Not reported',window:'Last context use',unknown:'No current context measurement. Cumulative usage is not a substitute.',skillsHint:'Shared CLI skills. DSH toggles are independent.',search:'Search skills',all:'All',enabled:'Enabled',disabled:'Disabled',partial:'Partial',enable:'Enable',disable:'Disable',none:'No matches.',apiHint:'Select a credential reference per provider. Edit DSH keys under Settings → Models.',configured:'Configured',missing:'Missing key',edit:'Edit',cancel:'Cancel',save:'Save',source:'Key source',endpoint:'API URL',models:'Models',diff:'The two sources differ.',activityHint:'Last CLI invocation only. The billing plugin estimates costs from model prices.',failed:'Failed',stopped:'Stopped',running:'Running',done:'Done',calls:'Tool calls',input:'Input',output:'Output',cache:'Cache read',writes:'Cache write',time:'Duration',locked:'Settings are locked during runs.',cardError:'Tool events could not be saved.',noCli:'This request used the native DSH engine.',
    };
    const css = `.ah-page{height:100%;width:100%;min-height:0;overflow:auto;flex:1;color:var(--dsw-alias-label-primary);font-size:14px;line-height:1.55;--border:color-mix(in srgb,currentColor 14%,transparent);--accent:var(--dsw-alias-state-business-primary)}
    .ah-body{max-width:1080px;margin:0 auto;padding:clamp(16px,4vw,48px) clamp(16px,4vw,42px) 80px;overflow-wrap:anywhere}.ah-controls h1{font-size:24px;margin:0}.ah-controls h2{font-size:16px;margin:22px 0 8px}.ah-controls p{margin:6px 0 14px}.ah-controls small,.ah-controls p{color:var(--dsw-alias-label-secondary);font-size:13px}.ah-controls button,.ah-controls select,.ah-controls input{font:inherit;color:inherit;background:transparent;padding:6px 12px;border-radius:8px;border:1px solid var(--border);max-width:100%;min-width:0}.ah-controls option{background:var(--dsw-alias-bg-document-preview);color:var(--dsw-alias-label-primary)}.ah-controls button{cursor:pointer}.ah-controls button:disabled{opacity:.5;cursor:default}.ah-controls button:hover:not(:disabled),.ah-controls button[aria-pressed=true]{background:var(--dsw-alias-card-fill-hover);color:var(--accent)}.ah-controls nav{border-bottom:1px solid var(--border);margin:16px 0 20px;display:flex;overflow:auto}.ah-controls nav button{white-space:nowrap;border:0;border-radius:0;border-bottom:2px solid transparent;padding:10px 12px}.ah-controls nav button[aria-pressed=true]{border-color:var(--accent);background:none}.ah-controls article{border:1px solid var(--border);border-radius:12px;padding:16px;margin:12px 0}.ah-row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.ah-grow{flex:1;min-width:0}.ah-controls .ah-tag{padding:2px 8px;border-radius:6px;background:var(--dsw-alias-card-fill);font-size:12px}.ah-controls .ah-grid{display:grid;gap:10px;grid-template-columns:repeat(auto-fit,minmax(112px,1fr));margin:14px 0}.ah-grid div{padding:12px;border-radius:10px;background:var(--dsw-alias-card-fill)}.ah-grid b{display:block;font-size:17px;font-variant-numeric:tabular-nums}.ah-controls progress{width:100%;height:7px;accent-color:var(--accent)}.ah-controls .ah-line{padding:9px 0;border-bottom:1px solid var(--border)}.ah-controls .ah-line:last-child{border:0}.ah-controls .ah-save{color:var(--accent);font-weight:600}
    .ah-stats{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));border:1px solid var(--border);border-radius:var(--dsw-radius-lg,16px);overflow:hidden;margin:12px 0;background:var(--dsw-alias-bg-layer-1)}.ah-stats span{padding:6px 12px;font-size:12px;color:var(--dsw-alias-label-secondary);border-right:1px solid var(--border)}.ah-stats b{color:var(--dsw-alias-label-primary);font-size:14px;margin-right:6px}.ah-controls .ah-manage{padding:0 16px;overflow:hidden}.ah-skill,.ah-provider{padding:14px 0;border-bottom:1px solid var(--border)}.ah-skill:last-child,.ah-provider:last-child{border:0}.ah-skill small,.ah-provider small{display:block}.ah-skill .ah-grow,.ah-provider .ah-grow{flex:1 1 230px}.ah-controls .ah-toggle{display:inline-flex;align-items:center;gap:6px;font-size:12px;cursor:pointer}.ah-toggle input{appearance:none;position:relative;border:none;background:var(--dsw-alias-label-tertiary);width:30px;height:18px;border-radius:10px;padding:0;cursor:pointer;margin:0}.ah-toggle input:checked{background:var(--accent)}.ah-toggle input:before{content:"";position:absolute;width:14px;height:14px;border-radius:50%;left:2px;top:2px;background:var(--dsw-alias-bg-layer-1)}.ah-toggle input:checked:before{left:14px}.ah-toggle input:disabled{opacity:.5;cursor:default}.ah-controls .ah-form{display:grid;gap:12px;margin:16px 0}.ah-form label{display:grid;gap:6px;font-size:13px}.ah-form input,.ah-form textarea,.ah-form select{width:100%;box-sizing:border-box}.ah-form textarea{resize:vertical;min-height:260px;border:1px solid var(--border);background:transparent;border-radius:8px;color:inherit;font:13px/1.6 monospace;padding:12px}.ah-controls .ah-primary{background:var(--dsw-alias-label-primary);color:var(--dsw-alias-bg-layer-1);font-weight:500}.ah-controls .ah-filter{flex:1 1 160px}.ah-manage .ah-row{gap:12px}.ah-controls .ah-feedback{color:var(--dsw-alias-label-secondary);font-size:13px}.ah-controls .ah-form p{margin:0}.ah-controls .ah-engine{margin-top:18px}@media(max-width:680px){.ah-stats{grid-template-columns:repeat(2,minmax(0,1fr))}.ah-skill .ah-grow{flex-basis:100%}}
`;
    const row = (...children) => h('div',{className:'ah-row'},...children);
    const grow = () => h('span',{className:'ah-grow'});
    const tag = text => h('small',{className:'ah-tag'},text);
    const hint = text => h('p',null,text);
    const bytes = n => n<1024 ? `${n} B` : `${(n/1024).toFixed(1)} KB`;
    const number = n => Number.isFinite(n) ? n.toLocaleString() : '—';
    const button = (text,onClick,disabled=false,selected,cls) => h('button',{type:'button',onClick,disabled,'aria-pressed':selected,className:cls},text);
    const article = (key,...children) => h('article',{key},...children);
    function Panel({t,useSessions}) {
      const current = useSessions(s => s.ids.find(id => s.byId[id]?.retainedBy?.mainView));
      const [chosen,select] = useState('');
      const [tab,setTab] = useState('context');
      const [meta,setMeta] = useState(null);
      const [busy,setBusy] = useState(false);
      const [note,setNote] = useState('');

      const [edit,setEdit] = useState('');
      const [draft,setDraft] = useState({});
      const [query,setQuery]=useState('');
      const [engine,setEngine]=useState('');
      const [status,setStatus]=useState('');
      function close(){setEdit('');setDraft({});setNote('');}
      function patch(values){setDraft(prev=>({...prev,...values}));setNote('');}
      const sessionId = chosen || current || meta?.recent?.[0]?.id;
      async function request(op,data={}) {
        const res = await fetch('/api/astra-hub',{method:'POST',credentials:'same-origin',headers:{'X-Astra-Hub':'1','Content-Type':'application/json'},body:JSON.stringify({op,sessionId,...data})});
        if (!res.ok) throw Error();
        return (await res.json()).value;
      }
      async function load(op='info',data) {
        if(busy) return;
        setBusy(true);setNote('');
        try {
          const v=await request(op,data);
          if(op==='discover'){setNote(v.status===200?'HTTP 200 · '+v.models.join(', '):t('unavailable')+(v.status?' · HTTP '+v.status:''));return;}
          if(op==='skillRead'){setEdit(data.name);setDraft({name:data.name,text:v.text});return;}
          setMeta(prev=>op==='info'?v:{...prev,...v});
          if(op!=='info'){setNote(t(op==='rebuild'?(v.rebuild?'scheduled':'undone'):'saved'));setEdit('');setDraft({});}
        } catch {setNote(t(op==='apiSave'?'invalidApi':op.startsWith('skill')?'skillError':'error'));} finally {setBusy(false);}
      }
      useEffect(()=>{let live=true;
        setBusy(true);setNote('');
        request('info').then(v=>{if(live)setMeta(v);},()=>{if(live)setNote(t('error'));}).finally(()=>{if(live)setBusy(false);});
        return ()=>{live=false;};
      },[sessionId]);
      const n=meta?.native;
      const external=n?.provider?.startsWith('hub-') || (!n?.provider && !!meta?.activity);
      const a=(!n || external) ? meta?.activity : null;
      const running=a?.state==='running';
      useEffect(()=>{if(!sessionId)return;let live=true;
        const timer=setInterval(()=>request('telemetry').then(data=>{if(live)setMeta(m=>m?{...m,...data}:m);}).catch(()=>{}),running?1500:4500);
        return ()=>{live=false;clearInterval(timer);};
      },[running,sessionId]);
      const locked=busy||running||meta?.busy;
      function context() {
        const groups=Object.entries(n?.messages||{});
        const total=groups.reduce((s,[,x])=>s+x.bytes,0);
        const used=a?.last?.totalTokens;
        return h('div',null,
          n ? article('history',row(h('b',null,t('history')),grow(),tag(n.model),tag(bytes(total))),
            ...groups.map(([role,x])=>h('div',{key:role,className:'ah-line'},row(t(role==='toolResult'?'tool':role),tag('× '+x.count),grow(),bytes(x.bytes)),h('progress',{value:x.bytes,max:total||1}))),hint(t('scope'))) : hint(t('empty')),
          external && hint(t('external')),
          a && article('window',row(h('b',null,a.engine),tag(t(a.resumed?'resumed':'fresh')),grow(),t('sent')+' '+bytes(a.inputBytes)),
            a.policy?.preset==='auto'&&hint(t('autoInfo')),
            row(t('declared'),grow(),a.declaredWindow?number(a.declaredWindow)+' tokens':'—'),
            row(t('reported'),grow(),a.window?number(a.window)+' tokens':t('notReported')),
            Number.isFinite(used)&&a.window>0?h('div',null,row(t('window'),grow(),`${number(used)} / ${number(a.window)} · ${Math.round(used/a.window*100)}%`),h('progress',{value:used,max:a.window})):Number.isFinite(used)?hint(t('window')+' · '+number(used)+' tokens'):hint(t('unknown')),
            hint(t('rebuildHint')),button(t(meta.rebuild?'undo':'rebuild'),()=>load('rebuild',{on:!meta.rebuild}),locked,meta.rebuild)),
          h('h2',null,t('files')),hint(t('filesHint')),
          ...meta.files.map(f=>article(f.path,row(h('b',null,t(f.path.endsWith('/CLAUDE.md')?'claude':f.path.startsWith(meta.root+'/')?'workspace':'global')),grow(),tag(bytes(f.size))),h('small',null,f.path))));
      }
      const field=(title,control)=>h('label',null,title,control);
      const choose=(title,value,change,items)=>h('select',{'aria-label':title,value,onChange:e=>change(e.target.value)},...items.map(([k,v,disabled])=>h('option',{key:k,value:k,disabled},v)));
      const save=(click,disabled)=>row(grow(),button(t('cancel'),close,busy),button(t('save'),click,disabled||locked,undefined,'ah-primary'));
      const feedback=()=>h('div',{className:'ah-feedback',role:'status'},busy?t('loading'):note);
      function skills(){
        const rows=Object.entries(meta.skills);
        const state=x=>x.codex&&x.claude?'enabled':x.codex||x.claude?'partial':'disabled';
        const filtered=rows.filter(([n,x])=>(!engine||x[engine])&&(!status||state(x)===status)&&`${n} ${x.description}`.toLowerCase().includes(query.trim().toLowerCase()));
        if(edit){
          const create=edit==='@new', readOnly=!create&&!meta.skills[edit]?.local;
          const valid=/^[a-z0-9]+(-[a-z0-9]+)*$/.test(draft.name)&&draft.name.length<=64;
          const rename=name=>patch({name,text:draft.text.replace(/^name:.*$/m,()=>`name: ${name}`)});
          return article('editor',row(h('b',null,create?t('newSkill'):edit),grow(),tag(t(readOnly?'shared':'localSkill'))),
            h('div',{className:'ah-form'},create&&hint(t('skillHelp')),create&&field(t('skillName'),h('input',{value:draft.name,onChange:e=>rename(e.target.value),placeholder:'my-skill',autoFocus:true})),
              field('SKILL.md',h('textarea',{value:draft.text,readOnly,spellCheck:false,onChange:e=>patch({text:e.target.value})})),feedback(),
              readOnly?row(grow(),button(t('cancel'),close),button(t('copySkill'),()=>{setEdit('@new');rename(edit.toLowerCase().replace(/[^a-z0-9]+/g,'-')+'-cli');},locked)):save(()=>load('skillSave',{...draft,create}),!valid||!draft.text.trim()||(create&&Object.hasOwn(meta.skills,draft.name)))));
        }
        return h('div',null,row(h('strong',null,t('skills')),grow(),button('+ '+t('newSkill'),()=>{close();setEdit('@new');setDraft({name:'',text:`---\nname: \ndescription: ${t('skillDesc')}\n---\n\n`});},locked,undefined,'ah-primary')),
          h('div',{className:'ah-stats'},...['all','enabled','partial','disabled'].map(k=>h('span',{key:k},h('b',null,rows.filter(([,v])=>k==='all'||state(v)===k).length),t(k)))),
          row(h('input',{className:'ah-filter',type:'search',placeholder:t('search'),'aria-label':t('search'),value:query,onChange:e=>setQuery(e.target.value)}),choose(t('engines'),engine,setEngine,[['',t('engines')],['codex','Codex CLI'],['claude','Claude Code']]),choose(t('status'),status,setStatus,[['',t('all')],...['enabled','partial','disabled'].map(k=>[k,t(k)])])),
          h('article',{className:'ah-manage'},!filtered.length&&hint(t('none')),...filtered.map(([name,x])=>h('div',{key:name,className:'ah-skill ah-row'},
            h('div',{className:'ah-grow'},row(h('b',null,name),tag(x.native||t(x.local?'localSkill':'shared'))),h('small',null,x.description||name)),
            ...['codex','claude'].map(e=>h('label',{className:'ah-toggle',key:e,title:x[e+'Locked']?t('conflict'):name},h('input',{type:'checkbox',role:'switch',checked:x[e],disabled:locked||x[e+'Locked'],'aria-label':`${name} ${e}`,onChange:event=>load('skillToggle',{engine:e,name,on:event.target.checked})}),e==='codex'?'Codex':'Claude')),
            button(t(x.local?'edit':'view'),()=>load('skillRead',{name}),busy)))),hint(t('skillsHint')));
      }
      function api(){
        const title=name=>name.includes('-extra-')?name.split('-extra-')[1]:name==='claude'?'Anthropic · Claude':'OpenAI · GPT-5';
        const models=name=>Object.values(meta.models).filter(([k])=>k===name).map(([,m])=>m);
        const provider=(name,x)=>{
          const creating=name==='@create';
          const open=edit===name, custom=draft.source==='custom';
          const src=k=>k==='custom'?t('custom'):k==='cli'?t('follow'):'DSH';
          const url=custom?draft.url:draft.source==='dsh'?x.dshUrl:x.defaultUrl;
          const needKey=!x.custom||x.custom!==draft.url?.trim().replace(/\/+$/,'');
          const commit=data=>{if(!x.custom||data.source==='custom'||window.confirm(t('replaceKey')))load('apiSave',{...data,name:creating?draft.prefix+draft.slug:name});};
          const begin=()=>{setNote('');setEdit(name);setDraft({model:x.model,effort:x.effort||[],source:x.source,url:x.custom||x.url,key:'',window:x.window??'',max:x.max??''});};
          return h('div',{className:'ah-provider',key:name},row(h('div',{className:'ah-grow'},row(h('b',null,creating?t('addRoute'):title(name)),tag(src(x.source))),h('small',null,x.url)),tag(t(x.ready.includes(x.source)?'configured':'missing')),button(t(open?'cancel':'edit'),open?close:begin,busy)),
            open&&h('div',{className:'ah-form'},
              creating&&field(t('routeName'),h('input',{value:draft.slug,onChange:e=>patch({slug:e.target.value})})),
              x.extra&&field('Model ID',h('input',{value:draft.model,onChange:e=>patch({model:e.target.value})})),
              x.extra&&row(t('efforts'),...['low','medium','high','xhigh','max',...((draft.prefix||name).startsWith('astra')?['ultra','persistent']:[])].map(k=>button(k,()=>patch({effort:draft.effort.includes(k)?draft.effort.filter(v=>v!==k):[...draft.effort,k]}),locked,draft.effort.includes(k)))),

              field(t('endpoint'),h('input',{type:'url',value:url||'',readOnly:!custom,onChange:e=>patch({url:e.target.value})})),
              custom?field('API Key',h('input',{type:'password',autoComplete:'new-password',value:draft.key,placeholder:t(needKey?'newKey':'keep'),onChange:e=>patch({key:e.target.value})})):row(button(t('edit')+' API Key / URL',()=>patch({source:'custom',url:url||'',key:''}),locked)),
              ...['window','max'].map(k=>field(t(k==='window'?'capacity':'maximum'),h('input',{type:'number',min:k==='window'?4096:1,placeholder:t('inherit'),value:draft[k],onChange:e=>patch({[k]:e.target.value===''?'':Number(e.target.value)})}))),
              x.custom&&button(t('discover'),()=>load('discover',{name}),busy),custom&&hint(t('privateKey')),row(t('models'),...models(name).map(tag)),feedback(),
              row(x.override&&button(t(x.extra?'deleteRoute':'reset'),()=>commit({source:'default'}),locked),grow(),save(()=>commit(draft),x.extra&&(!draft.model||!draft.window||creating&&(!draft.slug||Object.hasOwn(meta.routes,draft.prefix+draft.slug)))?true:custom?(!/^https:\/\//.test(draft.url)||(needKey&&!draft.key.trim())):draft.source===x.source&&draft.window===(x.window??'')&&draft.max===(x.max??'')))));
        };
        return h('div',null,hint(t('apiHelp')),...['Codex CLI','Claude Code'].map((k,i)=>h('section',{className:'ah-engine',key:k},row(h('strong',null,k),tag(i?'Anthropic Messages':'OpenAI Responses'),grow(),button('+ '+t('addRoute'),()=>{setEdit('@create');setDraft({prefix:i?'claude-extra-':'astra-extra-',source:'custom',slug:'',model:'',url:'',key:'',window:'',max:'',effort:[]});},locked)),h('article',{className:'ah-manage'},edit==='@create'&&draft.prefix.startsWith(i?'claude':'astra')&&provider('@create',{extra:true,source:'custom',ready:[]}),...Object.entries(meta.routes).filter(([name])=>name.startsWith('astra')===!i).map(([n,x])=>provider(n,x))))));
      }
      const manager=tab==='api'||tab==='skills';
      return h('div',{className:'ah-page'},h('style',null,css),h('div',{className:'ah-body'},
        h('div',{className:'ah-controls'},
        row(h('h1',null,t('title')),grow(),button(t('refresh'),()=>load(),busy)),hint(t('caption')),
        h('nav',null,...['context','skills','api'].map(k=>button(t(k),()=>{if(k!==tab){close();setTab(k);}},busy,tab===k))),
        tab==='context'&&meta?.recent?.length>0&&row(h('small',null,t('choose')),h('select',{'aria-label':t('choose'),value:sessionId||'',disabled:busy,onChange:e=>select(e.target.value)},current&&!meta.recent.some(r=>r.id===current)&&h('option',{value:current},current.slice(0,8)),...meta.recent.map(r=>h('option',{key:r.id,value:r.id},`${r.model} · ${new Date(r.at).toLocaleString()} · ${r.id.slice(0,8)}`)))),
        (!manager||!edit)&&feedback(),(running||meta?.busy)&&manager&&hint(t('locked')),
        meta && (tab==='api'?api():tab==='skills'?skills():context()))));
    }
    function Icon({size=18}) {
      return h('svg',{width:size,height:size,viewBox:'0 0 24 24',fill:'none',stroke:'currentColor',strokeWidth:1.7,strokeLinecap:'round','aria-hidden':true},h('rect',{x:5,y:5,width:14,height:14,rx:3}),h('rect',{x:9,y:9,width:6,height:6,rx:1}),h('path',{d:'M9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3'}));
    }
    return {inject:['slots','locale','uiConversation'],apply(ctx){
      ctx.effect(()=>ctx.locale.register(ns,{zh,en}),'astra-hub locale');
      registerCards(ctx.uiConversation.events);
      const t=ctx.locale.bind(ns);
      ctx.slots.inject('main',()=>ctx.slots.register({name:'main',key:ns,locale:ns,
        inject:()=>({t})},Panel));
      ctx.slots.inject('sidebar.panellist',()=>ctx.slots.register({name:'sidebar.panellist',id:ns,order:3,label:()=>t('title'),locale:ns},Icon));
    }};
  },
});
