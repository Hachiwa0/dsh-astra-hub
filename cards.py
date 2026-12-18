"""Display projection only. Never evaluate shell text or read target files."""
import re
import shlex
from pathlib import Path

SENSITIVE = re.compile(r'(?i)(?:web-routes\.json|\.env\b|\.credentials|keys\.env|auth\.json|id_rsa|id_ed25519|\.pem\b|\.netrc|/secrets/|\b(?:printenv|env|set|export)\s*$)')


def preview(value, clean, size=12000):
    text = clean(value)
    if 'PRIVATE KEY-----' in text:
        return '[敏感内容已隐藏]'
    text = re.sub(r'(?i)(bearer\s+|(?:api[_-]?key|token|password|secret|authorization|cookie)[\w\-]*[\"\x27 ]*[:=]\s*|--(?:token|password|api-key)\s+)[^\n]+', r'\1[redacted]', text)
    text = re.sub(r'(?i)\b(?:sk-|gh[pousr]_|github_pat_)[a-z0-9_-]{10,}', '[redacted]', text)
    text = re.sub(r'(https?://)(?:[^/\s]+@)?([^?\s#]+)(?:[?#][^\s]*)?', r'\1\2', text)
    return text[:size] + ('\n… [已截断]' if len(text) > size else '')


def shell_kind(command, actions, args):
    try:
        words = shlex.split(command)
        if len(words) >= 3 and Path(words[0]).name in ('bash','sh','zsh','dash') and words[1].endswith('c'):
            command = words[2]
        command = re.sub(r'^(?:source|\.)\s+[^;\n]+?(?:;|&&|\n)\s*', '', command).strip()
        words = shlex.split(command)
    except ValueError:
        words = []
    args['description'] = args.get('description') or ' '.join(command.split())[:180] or 'Shell'
    action = actions[0] if len(actions) == 1 and isinstance(actions[0],dict) else {}
    kind = action.get('type')
    path = action.get('path') or action.get('name')
    binary = Path(words[0]).name if words else ''
    operands = [w for w in words[1:] if not w.startswith('-')]
    last = operands[-1] if operands else None
    if re.fullmatch(r'python(?:3(?:\.\d+)?)?',binary):
        # Never interpret quoted Python comparisons as shell redirection.
        return 'Terminal'
    if binary in ('cat','head','tail','bat','nl') and '|' in words and all(w in ('head','tail','wc','sort','uniq') for w in [words[i+1] for i,v in enumerate(words[:-1]) if v=='|']):
        candidates=[w for w in words[1:words.index('|')] if not w.startswith('-')]
        if candidates and not re.search(r'[;&\n]',command):
            args['file_path']=candidates[-1]
            return 'Read'
    if re.search(r'[;|&\n]',command) and kind not in ('read','listFiles','search'):
        return 'Terminal'
    redirect = re.search(r'(?<![2>])>>?\s*["\x27]?([^\s"\x27>]+)',command)
    if redirect and redirect[1] != '/dev/null':
        args['file_path'] = redirect[1]
        return 'Write'
    if kind == 'listFiles' or binary in ('ls','tree','find','fd') or (binary=='rg' and '--files' in words):
        flag=next((v for v in ('-name','-g','--glob') if v in words[:-1]),None)
        pattern=words[words.index(flag)+1] if flag else '*'
        paths=[v for v in operands if v!=pattern]
        args.update(path=path or (paths[0] if paths else '.'),pattern=pattern)
        return 'Glob'
    if kind == 'search' or binary in ('grep','rg','ag','egrep'):
        args.update(pattern=action.get('query') or (operands[0] if operands else command),path=path or (last if len(operands)>1 else '.'))
        return 'Grep'
    if binary in ('curl','wget'):
        url = next((v for v in operands if v.startswith(('http://','https://'))),None)
        if url:
            args['url'] = url
            return 'WebFetch'
    if last and (binary in ('touch','tee') or (binary=='sed' and '-i' in words)):
        args['file_path'] = last
        return 'Edit' if binary=='sed' else 'Write'
    if kind=='read' or binary in ('cat','head','tail','less','bat','nl') or (binary=='sed' and '-n' in words):
        if path or last:
            args['file_path'] = path or last
            return 'Read'
    return 'Terminal'


def details(item, name, args, clean, running):
    raw = item.get('input') or {}
    if not isinstance(raw,dict):
        raw = {}
    command = item.get('command') or raw.get('command') or ''
    if name in ('Bash','Terminal') and isinstance(command,str) and command.strip():
        args['command'] = preview(command,clean,6000)
        if item.get('cwd'):
            args['workdir'] = clean(item['cwd'])[:500]
        if raw.get('description'):
            args['description'] = preview(raw['description'],clean,250)
        name = shell_kind(args['command'],item.get('commandActions') or [],args)
    if name in ('Glob','Grep') and raw.get('pattern'):
        args['pattern'] = preview(raw['pattern'],clean,500)
    if item.get('type') == 'webSearch':
        action = item.get('action') or {}
        if action.get('url'):
            name = 'WebFetch'
            args = {'url':preview(action['url'],clean,500)}
        elif isinstance(action.get('queries'),list) and action['queries']:
            args['queries'] = [preview(x,clean,400) for x in action['queries'][:10]]
    if name=='View image' and item.get('path'):
        args['file_path'] = clean(item['path'])[:500]
    hidden = SENSITIVE.search(str(args.get('file_path',''))+' '+str(command)) or any(SENSITIVE.search(p) for p in args.get('paths',[]))
    if hidden and command:
        args['command'] = args['description'] = '[敏感命令已隐藏]'
    if name in ('Grep','Glob','WebSearch','WebFetch'):
        args['description'] = args.get('url') or ', '.join(args.get('queries',[])) or ' · '.join(filter(None,[args.get('pattern'),args.get('path')])) or args.get('description','')
    if running:
        return name,args,{},''
    if hidden:
        return name,args,{},'[敏感内容已隐藏]'
    output = item.get('aggregatedOutput') or item.get('content') or ''
    if isinstance(output,list):
        output = '\n'.join(str(x.get('text','')) for x in output if isinstance(x,dict) and x.get('type')=='text')
    meta = {}
    if name in ('Write','Edit') and args.get('file_path'):
        changes = item.get('changes') or []
        if changes:
            diffs=[]
            for c in changes[:20]:
                if not isinstance(c,dict) or not c.get('path'):
                    continue
                patch=c.get('diff') or ''
                op=(c.get('kind') or {}).get('type')
                if op in ('add','delete'):
                    old,new=(None,patch) if op=='add' else (patch,'')
                elif op=='update' and '@@' in patch:
                    lines=patch[patch.index('@@'):].splitlines()
                    old='\n'.join(line[1:] for line in lines if line.startswith((' ','-')))
                    new='\n'.join(line[1:] for line in lines if line.startswith((' ','+')))
                else:
                    continue
                if len(new)+len(old or '')>12000 or sum(len(d['newText'])+len(d['oldText'] or '') for d in diffs)>20000:
                    diffs=[]
                    break
                diffs.append(dict(path=clean(c['path'])[:500],oldText=preview(old,clean) if old is not None else None,newText=preview(new,clean)))
            if diffs and len(diffs)==len(changes) and item.get('status')=='completed':
                meta['diffs']=diffs
            output = '\n'.join(str(c.get('path',''))+'\n'+str(c.get('diff','')) for c in changes if isinstance(c,dict))
        new = raw.get('new_string',raw.get('content'))
        old = raw.get('old_string')
        if isinstance(new,str) and (old is None or isinstance(old,str)) and item.get('status')=='completed':
            meta['diffs'] = [dict(path=args['file_path'],oldText=preview(old,clean,5000) if old is not None else None,newText=preview(new,clean,5000))]
    return name,args,meta,preview(output,clean)
