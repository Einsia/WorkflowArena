"""Public execution observations; reasoning and provider metadata are excluded."""
import json
import re
import threading
from pathlib import Path


def public_text(value, redactions=(), limit=2000):
    text = str(value)
    for secret in redactions:
        if secret: text = text.replace(str(secret), '[redacted]')
    text = re.sub(r'(?i)\b(?:sk-[\w-]+|bearer\s+\S+)', '[redacted]', text)
    return text[:limit]


def public_failure(report):
    if report.get('accepted'): return None
    if report.get('cleanup_errors'): return 'cleanup_unverified'
    if report.get('timed_out'): return 'timeout'
    if report.get('cancelled_after_workflow_end'): return 'cancelled'
    kind = report.get('failure_kind')
    return kind if kind in {'schema','budget','permission','infrastructure'} else 'harness_or_transport'


class PublicProgress:
    """Tail bounded progress, with optional visible-message/tool projection."""
    def __init__(self, path, callback, redactions=(), transcript=False):
        self.path, self.callback, self.redactions = Path(path), callback, redactions
        self.transcript = transcript
        self.done = threading.Event()
        self.tools = {}
        self.thread = threading.Thread(target=self.run, daemon=True)

    def event(self, event):
        if self.transcript:
            from workflow_feedback import transcript_records
            for record in transcript_records(event):
                self.callback({'event':'transcript', 'record':record})
        clean = lambda text: public_text(text, self.redactions)
        item = event.get('item') or {}
        if item.get('type') == 'command_execution':
            self.callback({'event':'command', 'status':item.get('status'),
                'command':clean(item.get('command','')), 'output':clean(item.get('aggregated_output','')),
                'exit_code':item.get('exit_code')})
        if event.get('type') == 'assistant':
            for block in event.get('message',{}).get('content',[]):
                if block.get('type') == 'tool_use' and block.get('name') == 'Bash':
                    self.tools[block['id']] = clean(block.get('input',{}).get('command',''))
                    self.callback({'event':'command','status':'running','command':self.tools[block['id']]})
        if event.get('type') == 'user':
            content = event.get('message',{}).get('content',[])
            for block in content if isinstance(content,list) else []:
                if block.get('type') == 'tool_result' and block.get('tool_use_id') in self.tools:
                    self.callback({'event':'command','status':'failed' if block.get('is_error') else 'completed',
                        'command':self.tools.pop(block['tool_use_id']), 'output':clean(block.get('content',''))})

    def run(self):
        with self.path.open() as stream:
            while True:
                position = stream.tell()
                line = stream.readline(8*1024*1024)
                if line.endswith('\n'):
                    try:
                        value = json.loads(line)
                        if isinstance(value,dict): self.event(value)
                    except (ValueError, TypeError): pass
                else:
                    stream.seek(position)
                    if self.done.is_set(): return
                    self.done.wait(.1)

    def start(self): self.thread.start()
    def finish(self):
        self.done.set()
        self.thread.join(timeout=2)


class ResponseUsage:
    """One logical native API request, cumulative output-token observations."""
    def __init__(self, callback):
        self.callback, self.observed = callback, 0
        self.has_usage = False

    def observe(self, data):
        events = []
        for frame in data.decode('utf-8', errors='replace').replace('\r\n','\n').split('\n\n'):
            payload = '\n'.join(line[5:].lstrip() for line in frame.splitlines() if line.startswith('data:'))
            if payload:
                try: events.append(json.loads(payload))
                except ValueError: pass
        if not events:
            try: events = [json.loads(data)]
            except ValueError: return
        for event in events:
            if not isinstance(event,dict): continue
            kind = event.get('type')
            if kind == 'message_start': usage = event.get('message',{}).get('usage',{})
            elif kind in ('response.completed','response.incomplete','response.failed'):
                usage = event.get('response',{}).get('usage',{}) or {}
            elif kind in ('message_delta','message') or event.get('object') == 'response':
                usage = event.get('usage',{}) or {}
            else: continue
            value = usage.get('output_tokens')
            if type(value) is int and value >= 0: self.has_usage = True
            if type(value) is int and value > self.observed:
                delta, self.observed = value-self.observed, value
                if self.callback: self.callback(delta)
