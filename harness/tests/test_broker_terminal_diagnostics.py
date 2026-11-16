import json
from pathlib import Path
import sys
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from agent_broker import AtomicResponse

class TerminalDiagnosticsTests(unittest.TestCase):
    def frame(self, data):
        return ('data: '+json.dumps(data)+'\n\n').encode()

    def test_incomplete_reason_is_recorded_without_changing_failure(self):
        parser = AtomicResponse('model')
        reason = parser.append(self.frame({'type':'response.incomplete','response':{
            'status':'incomplete','incomplete_details':{'reason':'max_output_tokens'},
            'output':[{'text':'PRIVATE_RESPONSE_TEXT'}]}}))
        self.assertEqual(reason, 'terminal_response_error')
        self.assertFalse(parser.completed)
        self.assertEqual(parser.terminal_details['incomplete_reason'], 'max_output_tokens')
        self.assertNotIn('PRIVATE', json.dumps(parser.terminal_details))

    def test_error_records_codes_but_never_free_form_message(self):
        parser = AtomicResponse('model')
        self.assertEqual(parser.append(self.frame({'type':'response.failed','response':{
            'status':'failed','error':{'code':'server_error','message':'PRIVATE_CREDENTIAL'}}})), 'server_error')
        self.assertEqual(parser.terminal_details['error_code'], 'server_error')
        self.assertNotIn('PRIVATE', json.dumps(parser.terminal_details))
