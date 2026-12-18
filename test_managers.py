import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import native
import cli_settings as cli
import worker


class CardDetails(unittest.TestCase):
    def pair(self, start, end):
        events = native.Events({'HUB_API_KEY':'secret-sample'})
        with patch('native.send') as emit:
            events.started(dict(id='one',**start))
            events.completed(dict(id='one',**end))
            return [call.kwargs for call in emit.call_args_list]

    def test_shell_categories_and_real_output(self):
        for command,kind in [('cat a.py','Read'),('ls src','Glob'),('rg hello src','Grep'),('pwd','Terminal'),('echo ok > a','Write'),('curl https://example.org','WebFetch')]:
            with self.subTest(command=command):
                a,b=self.pair({'type':'commandExecution','command':f"/bin/bash -lc 'source /tmp/activate; {command}'"},{'aggregatedOutput':'hi secret-sample','exitCode':0})
                self.assertEqual(a['name'],kind)
                self.assertEqual(b['output'],'hi [redacted]')
                self.assertIn(command,a['args']['command'])

    def test_late_actions(self):
        a,b=self.pair({'type':'commandExecution','command':'custom read'}, {'commandActions':[{'type':'read','path':'demo'}]})
        self.assertEqual((a['name'],b['name'],b['args']['file_path']),('Terminal','Read','demo'))

    def test_claude_results(self):
        a,b=self.pair({'type':'tool_use','name':'Edit','input':{'file_path':'foo','old_string':'first','new_string':'second'}},{'content':[{'type':'text','text':'ok'}]})
        self.assertEqual(b['meta']['diffs'][0]['newText'],'second')
        self.assertEqual(b['output'],'ok')

    def test_sensitive_output(self):
        for path in ['.env','keys.env','web-routes.json','.credentials.yaml']:
            a,b=self.pair({'type':'commandExecution','command':f'cat {path}'},{'aggregatedOutput':'DO_NOT_LOG'})
            self.assertNotIn('DO_NOT_LOG',str(b))


class Settings(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        (self.root/'sources.json').write_text(json.dumps(dict.fromkeys(cli.hub.PROVIDERS,'cli')))
        change=patch.multiple(cli.hub,CFG=self.root,SKILLS={},get_key=lambda *_:'DUMMY')
        change.start()
        self.addCleanup(change.stop)

    def test_save_launch_reset(self):
        for group,preset,key in [('astra','astra','HUB_API_KEY'),('claude','opus','ANTHROPIC_AUTH_TOKEN')]:
            req=dict(op='apiSave',name=group,source='custom',url='https://example.org/v1',key='sample-key')
            reply=worker.main(req)
            self.assertNotIn('sample-key',json.dumps(reply))
            self.assertEqual((self.root/'web-routes.json').stat().st_mode & 0o777,0o600)
            cmd,env=cli.launch(preset,False)
            self.assertEqual(env[key],'sample-key')
            self.assertIn(req['url'],str(cmd)+env.get('ANTHROPIC_BASE_URL',''))
            self.assertNotIn('sample-key',str(cmd))
            with self.assertRaises(ValueError):
                worker.main(dict(req,url='https://other.example.org',key=''))
            worker.main(dict(req,source='default'))
            with self.assertRaises(RuntimeError):cli.launch(preset,None)

    def test_skill_lifecycle(self):
        text='---\nname: sample\ndescription: hello\n---\nbody'
        req=dict(op='skillSave',name='sample',text=text,create=True)
        worker.main(req)
        worker.main(dict(op='skillToggle',name='sample',engine='codex',on=True))
        r=worker.main(dict(req,create=False,text=text+' 2'))['skills']['sample']
        self.assertTrue(r['codex'])
        self.assertFalse(r['claude'])
        self.assertEqual((self.root/'codex/skills/sample/SKILL.md').read_text(),text+' 2')
        worker.main(dict(op='skillToggle',name='sample',engine='codex',on=False))
        self.assertFalse((self.root/'codex/skills/sample').is_symlink())
        self.assertTrue((self.root/'library/sample/SKILL.md').is_file())
        with self.assertRaises(ValueError):worker.main(dict(req,name='../sample'))
        with self.assertRaises(ValueError):worker.main(req)


class ContextWindow(unittest.TestCase):
    def test_claude_window_only_from_current_model(self):
        event=native.Events({'ANTHROPIC_MODEL':'selected'})
        with patch('native.send') as send:
            event.capacity({'other':{'contextWindow':123}})
            send.assert_not_called()
            event.capacity({'selected':{'contextWindow':200000},'other':{'contextWindow':123}})
            send.assert_called_once_with('meter',window=200000)
