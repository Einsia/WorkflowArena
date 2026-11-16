"""Native Messages buffering: no failed-attempt tool events reach the harness."""
import json,sys,tempfile,unittest,urllib.request
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import agent_broker as module
MODEL='claude-sonnet-5-5'
def frame(event):return ('data: '+json.dumps(event)+'\n\n').encode()
def message(text='recovered',model=MODEL):
 return [frame({'type':'message_start','message':{'id':'msg_test','type':'message','role':'assistant','model':model,'content':[],'usage':{'input_tokens':2,'output_tokens':0}}}),
         frame({'type':'content_block_start','index':0,'content_block':{'type':'text','text':''}}),
         frame({'type':'content_block_delta','index':0,'delta':{'type':'text_delta','text':text}}),
         frame({'type':'content_block_stop','index':0}),
         frame({'type':'message_delta','delta':{'stop_reason':'end_turn','stop_sequence':None},'usage':{'output_tokens':9}}),
         frame({'type':'message_stop'})]
def response(frames,status=200):
 class Response:
  status_code=status
  headers={'Content-Type':'text/event-stream'}
  def __enter__(self):return self
  def __exit__(self,*args):pass
  def iter_content(self,chunk_size):
   for item in frames:
    if isinstance(item,Exception):raise item
    yield item
 return Response()
def call(broker):
 payload={'model':MODEL,'stream':True,'max_tokens':100,'output_config':{'effort':'medium'},'messages':[{'role':'user','content':'fixture'}]}
 req=urllib.request.Request(f'http://127.0.0.1:{broker.port}/v1/messages',json.dumps(payload).encode(),headers={'Content-Type':'application/json'})
 with urllib.request.urlopen(req,timeout=5) as r:return r.read()
class MessagesAtomicTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
  self.config=self.root/'provider.json'
  self.config.write_text(json.dumps({'base_url':'https://provider.invalid/v1','key':'fixture-not-a-credential','models':[MODEL],'wire_api':'messages'}))
 def tearDown(self):self.tmp.cleanup()
 def broker(self,**kwargs):
  return module.AgentBroker(self.root/'broker.jsonl',provider_config=self.config,model=MODEL,wire_api='messages',fixed_effort='medium',deny_native_agents=True,retry_overload=True,atomic_responses=True,max_provider_attempts=2,request_timeout=3,**kwargs)
 def test_partial_tool_is_hidden_before_identical_request_retry(self):
  failed=message('discarded')[:1]+[
   frame({'type':'content_block_start','index':0,'content_block':{'type':'tool_use','id':'failed_tool','name':'Bash','input':{}}}),
   frame({'type':'content_block_delta','index':0,'delta':{'type':'input_json_delta','partial_json':'{"command":"FAILED_COMMAND"}'}})]
  with patch.object(module.requests,'post',side_effect=[response(failed),response(message())]) as post,patch.object(module,'retry_delay',return_value=.001):
   with self.broker() as broker:
    seen=[];broker.output_token_observer=seen.append
    self.assertEqual(broker.max_provider_attempts,2)
    body=call(broker)
  self.assertNotIn(b'FAILED_COMMAND',body);self.assertIn(b'recovered',body)
  self.assertEqual(body.count(b'"type": "message_stop"'),1)
  self.assertEqual(post.call_count,2)
  self.assertEqual(post.call_args_list[0].kwargs['json'],post.call_args_list[1].kwargs['json'])
  rows=[json.loads(s) for s in (self.root/'broker.jsonl').read_text().splitlines()]
  attempts=[r for r in rows if r.get('event')=='provider_attempt']
  self.assertFalse(attempts[0]['events_delivered']);self.assertGreater(attempts[0]['discarded_response_bytes'],0)
  self.assertEqual(seen,[9])
 def test_connection_drop_and_split_sse_recover(self):
  complete=b''.join(message())
  with patch.object(module.requests,'post',side_effect=[response(message()[:2]+[module.requests.exceptions.ChunkedEncodingError()]),response([complete[:17],complete[17:]])]),patch.object(module,'retry_delay',return_value=.001):
   with self.broker() as broker:body=call(broker)
  self.assertIn(b'recovered',body);self.assertEqual(body.count(b'"type": "message_start"'),1)
 def test_wrong_model_is_not_retried_or_delivered(self):
  with patch.object(module.requests,'post',return_value=response(message(model='wrong-model'))) as post:
   with self.broker() as broker:body=call(broker)
  self.assertEqual(post.call_count,1);self.assertNotIn(b'recovered',body);self.assertIn(b'model_mismatch',body)
 def test_missing_stop_never_becomes_success(self):
  with patch.object(module.requests,'post',return_value=response(message()[:-1])),patch.object(module,'retry_delay',return_value=.001):
   with self.broker() as broker:body=call(broker)
  self.assertNotIn(b'recovered',body);self.assertIn(b'missing_response_completed',body)
 def test_malformed_completion_and_after_completion_rejected(self):
  a=module.AtomicResponse(MODEL,'messages')
  self.assertIsNone(a.append(message()[0]))
  self.assertEqual(a.append(frame({'type':'message_stop'})),'incomplete_message')
  b=module.AtomicResponse(MODEL,'messages')
  for f in message():self.assertIsNone(b.append(f))
  self.assertTrue(b.completed)
  self.assertEqual(b.append(frame({'type':'ping'})),'data_after_completion')
 def test_native_agent_declaration_still_rejected(self):
  with patch.object(module.requests,'post') as post:
   with self.broker() as broker:
    payload={'model':MODEL,'stream':True,'max_tokens':100,'output_config':{'effort':'medium'},'messages':[{'role':'user','content':'fixture'}],'tools':[{'name':'Agent','description':'native','input_schema':{'type':'object'}}]}
    req=urllib.request.Request(f'http://127.0.0.1:{broker.port}/v1/messages',json.dumps(payload).encode(),headers={'Content-Type':'application/json'})
    with self.assertRaises(urllib.error.HTTPError) as e:urllib.request.urlopen(req,timeout=5)
    self.assertEqual(e.exception.code,403)
  post.assert_not_called()
if __name__=='__main__':unittest.main()
