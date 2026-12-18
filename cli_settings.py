"""Local CLI-only settings. Never return stored keys to the client."""
import json
import os
import re
import tempfile
from pathlib import Path

import hub


def check(ok):
    if not ok:
        raise ValueError('invalid')


def atomic(path, text):
    check(path.parent.resolve() == path.parent and not path.is_symlink())
    with tempfile.NamedTemporaryFile('w', dir=path.parent, encoding='utf-8', delete=False) as f:
        f.write(text)
    Path(f.name).replace(path)


def overrides():
    path = hub.CFG / 'web-routes.json'
    check(path.resolve() == path)
    if not path.exists():
        return {}
    st = path.stat()
    check(path.is_file() and st.st_uid == os.getuid() and not st.st_mode & 0o077)
    return json.loads(path.read_text())


def valid_url(url):
    return isinstance(url, str) and len(url)<500 and re.fullmatch(r'https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?(?:/[a-zA-Z0-9_./~-]*)?',url)


def extra(name):
    return re.fullmatch(r'(?:astra|claude)-extra-[a-z0-9][a-z0-9-]{0,39}',name)


def save_api(req):
    name = req['name']
    check(name in hub.PROVIDERS or extra(name))
    source = req['source']
    check(hub.CFG.resolve()==hub.CFG)
    hub.CFG.mkdir(mode=0o700,parents=True,exist_ok=True)
    settings = overrides()
    previous = settings.get(name,{})
    limits={}
    for key in ('window','max'):
        value=req.get(key,previous.get(key))
        if value not in (None,''):
            check(type(value) is int and 0<value<=100000000)
            limits[key]=value
    if 'window' in limits:
        check(limits['window']>=4096 and limits.get('max',0)<limits['window'])
    if extra(name) and source!='default':
        check(source=='custom')
        model=req.get('model',previous.get('model','')).strip()
        check(re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,150}',model) and 'window' in limits)
        limits['model']=model
        allowed=['low','medium','high','xhigh','max']+(['ultra','persistent'] if name.startswith('astra') else [])
        values=req.get('effort',previous.get('effort',[]))
        check(isinstance(values,list) and all(k in allowed for k in values))
        limits['effort']=list(dict.fromkeys(values))
    if source == 'custom':
        url = req['url'].strip().rstrip('/')
        check(valid_url(url))
        old = settings.get(name,{})
        key = req.get('key','').strip()
        if not key and old.get('url')==url:
            key = old.get('key','')
        check(re.fullmatch(r'[!-~]{1,4096}',key))
        settings[name] = {'url':url,'key':key}
    elif source == 'default':
        settings.pop(name,None)
    else:
        raise ValueError('Use a custom provider')
    if name in settings:
        settings[name].update(limits)
    atomic(hub.CFG/'web-routes.json',json.dumps(settings))


def launch(preset, endpoint):
    if extra(preset):
        row=overrides()[preset]
        check(valid_url(row['url']) and row.get('key'))
        base='astra' if preset.startswith('astra-') else 'opus'
        group=hub.PRESETS[base][0]
        prior,provider=hub.PRESETS[base],hub.PROVIDERS[group]
        try:
            hub.PRESETS[base]=(group,row['model'])
            hub.PROVIDERS[group]=(provider[0],row['url'])
            cmd,env=hub.config(base,False)
        finally:
            hub.PRESETS[base],hub.PROVIDERS[group]=prior,provider
        env['HUB_API_KEY' if base=='astra' else 'ANTHROPIC_AUTH_TOKEN']=row['key']
        return cmd,env
    group = hub.PRESETS[preset][0]
    ref, url = hub.PROVIDERS[group]
    row = overrides().get(group,{})
    if 'key' in row:
        key,url = row['key'],row['url']
        check(valid_url(url))
    else:
        raise RuntimeError('binding')
    check(key)
    previous = hub.PROVIDERS[group]
    try:
        hub.PROVIDERS[group] = (ref,url)
        cmd,env = hub.config(preset,False)
    finally:
        hub.PROVIDERS[group] = previous
    env['HUB_API_KEY' if group.startswith('astra') else 'ANTHROPIC_AUTH_TOKEN'] = key
    return cmd,env


def valid_name(name):
    return isinstance(name,str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,99}', name)


def catalog():
    sources = {n:Path.home()/'.dsh/skills'/p for n,p in hub.SKILLS.items()}
    base = hub.CFG/'library'
    if base.resolve()==base:
        for f in base.glob('*/SKILL.md'):
            if valid_name(f.parent.name) and f.resolve()==f:
                sources.setdefault(f.parent.name,f.parent)
    return {n:p for n,p in sources.items() if valid_name(n) and p.resolve()==p and (p/'SKILL.md').is_file() and not (p/'SKILL.md').is_symlink()}


def slot(engine,name):
    check(engine in ('codex','claude') and valid_name(name))
    path = hub.CFG/engine/'skills'/name
    check(path.parent.resolve()==path.parent)
    return path


def skills():
    result = {}
    for n,p in catalog().items():
        with (p/'SKILL.md').open(errors='replace') as f:
            desc = re.search(r'^description:\s*(.+)$',f.read(3000),re.M)
        row = {'local':p.parent==hub.CFG/'library','description':desc[1].strip(' "\x27')[:260] if desc else ''}
        for e in ('codex','claude'):
            target = slot(e,n)
            row[e] = target.is_symlink() and target.resolve()==p
            row[e+'Locked'] = os.path.lexists(target) and not row[e]
        result[n] = row
    # Native installations are not owned links. Keep per-engine identities,
    # including disabled entries; never follow arbitrary third-party symlinks.
    for engine in ('codex','claude'):
        for enabled,folder in [(True,'skills'),(False,'disabled-skills')]:
            directory=hub.CFG/engine/folder
            if directory.resolve()!=directory:
                continue
            for f in directory.glob('*/SKILL.md'):
                name=f.parent.name
                if not valid_name(name) or f.resolve()!=f or not f.is_file():
                    continue
                with f.open(errors='replace') as stream:
                    desc=re.search(r'^description: *(.*)$',stream.read(3000),re.M)
                result[engine+':'+name]={'native':engine,'local':False,'description':desc[1][:260] if desc else '',
                    'codex':False,'claude':False,engine:enabled,'codexLocked':engine!='codex','claudeLocked':engine!='claude'}
    return result


def native_skill(req):
    engine, name = req['name'].split(':',1)
    check(engine in ('codex','claude') and valid_name(name))
    source=slot(engine,name)
    disabled=hub.CFG/engine/'disabled-skills'/name
    check(disabled.parent.resolve()==disabled.parent)
    current=source if os.path.lexists(source) else disabled
    path=current/'SKILL.md'
    check(path.resolve()==path and path.is_file())
    if req['op']=='skillRead':
        check(path.stat().st_size<=200000)
        return {'text':path.read_text()}
    check(req['op']=='skillToggle' and req['engine']==engine and isinstance(req['on'],bool))
    target=source if req['on'] else disabled
    if target!=current:
        check(not os.path.lexists(target) and current.resolve()==current and target.resolve()==target)
        target.parent.mkdir(mode=0o700,exist_ok=True)
        current.rename(target)


def manage_skill(req):
    name = req['name']
    if ':' in name:
        return native_skill(req)
    check(valid_name(name))
    p = catalog().get(name)
    base = hub.CFG/'library'
    if req['op']=='skillSave':
        text = req['text']
        check(isinstance(text,str) and len(text)<=60000 and text.strip())
        check(base.resolve()==base and (base/name).resolve()==base/name)
        check(re.fullmatch('[a-z0-9]+(?:-[a-z0-9]+)*',name) and len(name)<=64)
        head, sep, body = text.removeprefix('---\n').partition('\n---\n')
        check(text.startswith('---\n') and sep and body.strip() and re.search(r'^name: *'+re.escape(name)+r' *$',head,re.M) and re.search(r'^description: *\S',head,re.M))
        if req.get('create') is True:
            check(not p and name not in hub.SKILLS)
            (base/name).mkdir(mode=0o700,parents=True,exist_ok=False)
        else:
            check(p==base/name)
        atomic(base/name/'SKILL.md',text)
        return
    check(p)
    if req['op']=='skillRead':
        f=p/'SKILL.md'
        check(f.stat().st_size<=200000)
        return {'text':f.read_text()}
    target=slot(req['engine'],name)
    check(isinstance(req['on'],bool))
    if os.path.lexists(target):
        check(target.is_symlink() and target.resolve()==p)
        if not req['on']:
            target.unlink()
    elif req['on']:
        target.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
        target.symlink_to(p,target_is_directory=True)
