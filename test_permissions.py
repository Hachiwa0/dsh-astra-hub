import io
import json
import threading
import unittest
from unittest.mock import patch
from types import SimpleNamespace
import native
import claude_engine
import codex_engine


class TestSessionAuthority(unittest.TestCase):
    def setUp(self):
        self.policy = {'mode':'workspace-write', 'approval':'ask'}
        self.bridge = native.ApprovalBridge(native.Events({'HUB_API_KEY':'test-private-value'}), self.policy)

    def test_command_reply_is_bound_and_redacted(self):
        params = {'itemId':'op1','command':'echo test-private-value'}
        with patch('native.send') as send, patch('sys.stdin', io.StringIO('{"id":1,"allow":true}\n{"id":1,"allow":true}\n')):
            self.assertTrue(self.bridge.request('item/commandExecution/requestApproval',params))
            self.assertNotIn('test-private-value',send.call_args.kwargs['reason'])
            self.assertFalse(self.bridge.request('item/commandExecution/requestApproval',params))

    def test_claude_ask_write_web_bash(self):
        for tool, data in [('Bash',{'command':'pwd'}),('Write',{'file_path':'/outside/a'}),('WebFetch',{'url':'https://example.org'})]:
            for answer in (True, False):
                with self.subTest(tool=tool,answer=answer):
                    proc=SimpleNamespace(cwd='/workspace',stdin=io.BytesIO())
                    runner=claude_engine._Runner(proc,{})
                    runner.policy=self.policy
                    decision={'id':self.bridge.serial+1,'allow':answer}
                    with patch('native.send') as send, patch('sys.stdin',io.StringIO(json.dumps(decision)+'\n')):
                        runner._on_control_request({'request_id':'sample','request':{'subtype':'can_use_tool','tool_use_id':'abc','tool_name':tool,'input':data}},lambda *_:None,self.bridge,threading.Event())
                        self.assertEqual(send.call_args.kwargs['itemId'],'abc')
                    response=json.loads(proc.stdin.getvalue())['response']
                    self.assertEqual(response['request_id'],'sample')
                    self.assertEqual(response['response']['behavior'],'allow' if answer else 'deny')
                    if answer:self.assertEqual(response['response']['updatedInput'],data)

    def test_workdir_and_isolated_modes(self):
        self.assertEqual(claude_engine.decide_live('Edit',{'file_path':'src/test'},'/project',self.policy),'allow')
        self.assertEqual(claude_engine.decide_live('Edit',{'file_path':'../test'},'/project',self.policy),'ask')
        self.assertEqual(claude_engine.decide_live('Write',{'file_path':'a'},'/project',{'mode':'read-only'}),'deny')
        self.assertEqual(codex_engine.execution_policy(self.policy)[1],'on-request')
        self.assertEqual(codex_engine.execution_policy(None)[2],{'type':'readOnly','networkAccess':False})
        self.assertEqual(codex_engine.execution_policy({'mode':'danger-full-access','approval':'never'})[2],{'type':'dangerFullAccess'})

    def test_codex_permission_grant_never_persists(self):
        sent=[]
        session=SimpleNamespace(_send=sent.append)
        with patch('native.send'),patch('sys.stdin',io.StringIO('{"id":1,"allow":true}\n')):
            codex_engine._Session._on_server_request(session,11,'item/permissions/requestApproval',{'permissions':{'network':{'enabled':True}}},self.bridge,threading.Event())
        self.assertEqual(sent[0]['result'],{'permissions':{'network':{'enabled':True}},'scope':'turn'})

    def test_tool_targets_not_file_contents(self):
        with patch('native.send') as emit:
            self.bridge.events.started({'type':'fileChange','id':'1','changes':[{'kind':{'type':'add'},'path':'demo.txt','diff':'private'}]})
            self.assertEqual(emit.call_args.kwargs['name'],'Write')
            self.assertEqual(emit.call_args.kwargs['args']['file_path'],'demo.txt')
            self.assertNotIn('private',str(emit.call_args))
            self.bridge.events.started({'type':'tool_use','name':'WebFetch','input':{'url':'https://example.org/?secret=hidden'}})
            self.assertEqual(emit.call_args.kwargs['args']['url'],'https://example.org/')
