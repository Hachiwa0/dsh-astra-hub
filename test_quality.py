import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import native
import cli_settings as settings
import worker
import cards
import claude_engine


class Quality(unittest.TestCase):
    def test_paths(self):
        for tool in ['Read','Write']:
            self.assertEqual(claude_engine.decide_live(tool,{'file_path':'a'},'/project',{'mode':'workspace-write'}),'allow')

    def test_commands(self):
        for cmd,kind in [('cat a.txt | head -n 2','Read'),('python -c \'print(1 > 0)\'','Terminal'),('rg --files -g "*.js"','Glob')]:
            args={}
            self.assertEqual(cards.shell_kind(cmd,[],args),kind)
            if kind=='Glob':self.assertEqual((args['path'],args['pattern']),('.','*.js'))

    def test_diffs(self):
        change={'type':'fileChange','status':'completed','changes':[{'kind':{'type':'update'},'path':'a','diff':'@@ -1 +1 @@\n-one\n+two\n'}]}
        _,_,meta,_=cards.details(change,'Edit',{'file_path':'a'},str,False)
        self.assertEqual(meta['diffs'],[{'path':'a','oldText':'one','newText':'two'}])

    def test_custom_profiles_and_native_skills(self):
        with tempfile.TemporaryDirectory() as d,patch.multiple(settings.hub,CFG=Path(d),SKILLS={},get_key=lambda *_:None):
            root=Path(d)
            (root/'sources.json').write_text(json.dumps(dict.fromkeys(settings.hub.PROVIDERS,'cli')))
            for family in ['astra','claude']:
                name=family+'-extra-demo'
                req={'op':'apiSave','name':name,'model':'example/model','source':'custom','url':'https://example.org/v1','key':'dummy-sample','window':120000,'max':12000,'effort':['low']}
                info=worker.main(req)
                self.assertEqual(info['routes'][name]['window'],120000)
                self.assertNotIn('dummy-sample',json.dumps(info))
                cmd,env=settings.launch(name,None)
                self.assertIn('example/model',cmd)
                self.assertNotIn('dummy-sample',str(cmd))
                with self.assertRaises(ValueError):worker.main(dict(req,max=150000))
                self.assertNotIn(name,worker.main(dict(req,source='default'))['routes'])
            folder=root/'codex/skills/external';folder.mkdir(parents=True)
            spec=folder/'SKILL.md';spec.write_text('Example skill')
            self.assertTrue(settings.skills()['codex:external']['codex'])
            for on in [False,True]:
                settings.manage_skill(dict(op='skillToggle',name='codex:external',engine='codex',on=on))
                self.assertEqual(spec.exists(),on)
            self.assertEqual(spec.read_text(),'Example skill')
