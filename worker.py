"""One invocation per user operation. No raw environment or exception on stdout."""

import hashlib
import re
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hub

import cli_settings as cli
ROOT = hub.ROOT
# Extend only the in-process map used by the existing, guarded symlink helper.
# Catalog entries never activate in either CLI merely by being installed.
def discover_skills():
    base = Path.home() / '.dsh/skills'
    if base.is_symlink():
        return
    for spec in base.glob('*/SKILL.md'):
        name = spec.parent.name
        if (re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._-]{0,99}', name)
                and not spec.parent.is_symlink() and not spec.is_symlink()
                and spec.is_file() and name not in hub.SKILLS.values()):
            hub.SKILLS.setdefault(name, name)


discover_skills()


def info(cwd=None):
    root = Path(cwd) if cwd else ROOT
    skills = cli.skills()
    overrides = cli.overrides()
    routes = {}
    for g, (var, url) in hub.PROVIDERS.items():
        ready = []
        row = overrides.get(g,{})
        if 'key' in row:
            ready.append('custom')
        routes[g] = {
            'window':row.get('window'), 'max':row.get('max'),
            'custom':row.get('url'), 'defaultUrl':url, 'override':g in overrides,
            'url':row.get('url',url),
            'source':'custom',
            "ready": ready,
        }
    models=dict(hub.PRESETS)
    for name,row in overrides.items():
        if cli.extra(name):
            routes[name]={key:row.get(key) for key in ('url','model','window','max','effort')}
            routes[name].update(source='custom',ready=['custom'],custom=row['url'],override=True,extra=True)
            models[name]=[name,row['model']]
    return {
        "root": str(root),
        "skills": skills,
        "routes": routes,
        "models": models,
        "files": [
            {
                "path": str(f),
                "size": f.stat().st_size,
                "hash": hashlib.sha256(f.read_bytes()).hexdigest()[:12],
            }
            for f in (
                root / "AGENTS.md",
                root / "CLAUDE.md",
                Path.home() / ".dsh/AGENTS.md",
            )
            if not f.is_symlink() and f.is_file() and f.stat().st_size<=2000000
        ],
    }


def discover(req):
    # Only contact a saved custom URL with its own credential. No redirects,
    # no response bodies in errors, no forwarding DSH credentials elsewhere.
    import http.client
    import urllib.parse
    name=req['name']
    row=cli.overrides().get(name,{})
    cli.check(row.get('key') and cli.valid_url(row.get('url')))
    target=urllib.parse.urlsplit(row['url'])
    path=target.path.rstrip('/')
    if not name.startswith('astra') and not path.endswith('/v1'):
        path+='/v1'
    headers={'Authorization':'Bearer '+row['key']}
    if not name.startswith('astra'):
        headers['anthropic-version']='2023-06-01'
        headers['x-api-key']=row['key']
    conn=http.client.HTTPSConnection(target.hostname,target.port,timeout=10)
    try:
        conn.request('GET',path+'/models',headers=headers)
        res=conn.getresponse()
        if res.status!=200:
            return {'status':res.status,'models':[]}
        payload=json.loads(res.read(1000000))
        models=[item['id'] for item in payload.get('data',[]) if isinstance(item,dict) and isinstance(item.get('id'),str) and re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,150}',item['id']) and row['key'] not in item['id']]
        return {'status':200,'models':models[:300]}
    except (ValueError,OSError,http.client.HTTPException):
        return {'status':0,'models':[]}
    finally:
        conn.close()


def main(req):
    op = req["op"]
    if op=='discover':
        return discover(req)
    if op == 'apiSave':
        cli.save_api(req)
        return info(req.get('cwd'))
    if op in ('skillRead','skillSave','skillToggle'):
        result=cli.manage_skill(req)
        return result if op=='skillRead' else info(req.get('cwd'))
    if op == "info":
        return info(req.get('cwd'))
    raise ValueError('unknown')

if __name__=='__main__':
    print(json.dumps(main(json.loads(sys.stdin.readline())),ensure_ascii=False))
