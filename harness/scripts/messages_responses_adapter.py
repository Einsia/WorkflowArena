"""Explicit, stateless Anthropic Messages -> Responses bridge for coding tools.

Only client-visible text and function calls are translated. No reasoning traces or
signatures are invented. Credentials and retry/deadline policy remain in AgentBroker.
"""
import json
import re
import uuid

ADAPTER = 'messages-to-responses-v1'
MAX_BYTES = 64 * 1024 * 1024


def _blocks(content):
    if isinstance(content, str):
        return [{'type': 'text', 'text': content}]
    if not isinstance(content, list) or any(not isinstance(b, dict) for b in content):
        raise ValueError('Expected text or a list of content blocks')
    return content


def _text(content):
    blocks = _blocks(content)
    if any(b.get('type') != 'text' for b in blocks):
        raise ValueError('This field only supports text blocks')
    return '\n'.join(b['text'] for b in blocks)


def _image(block):
    source = block.get('source', {})
    if source.get('type') == 'base64':
        url = 'data:' + source['media_type'] + ';base64,' + source['data']
    elif source.get('type') == 'url':
        url = source['url']
    else:
        raise ValueError('Unsupported image source')
    return {'type': 'input_image', 'image_url': url}


def messages_to_responses(payload):
    effort = payload.get('output_config', {}).get('effort')
    if effort not in ('low', 'medium', 'high', 'xhigh', 'max'):
        raise ValueError('Messages adapter requires explicit reasoning effort')
    if payload.get('stop_sequences'):
        raise ValueError('Responses adapter does not support stop_sequences')
    context = payload.get('context_management')
    if context and context != {'edits': [{'type': 'clear_thinking_20251015', 'keep': 'all'}]}:
        raise ValueError('Responses adapter does not support server context management')
    # Claude's keep-all default is a no-op: this bridge emits no native thinking blocks.
    result = {'model': payload['model'], 'input': [], 'store': False,
              'stream': payload.get('stream', False), 'reasoning': {'effort': effort}}
    if payload.get('system'):
        result['instructions'] = _text(payload['system'])
    for field, target in [('max_tokens', 'max_output_tokens'), ('temperature', 'temperature'), ('top_p', 'top_p')]:
        if field in payload:
            result[target] = payload[field]
    if payload.get('top_k') is not None:
        raise ValueError('Responses adapter does not support top_k')
    for message in payload['messages']:
        role = message.get('role')
        if role not in ('user', 'assistant', 'system', 'developer'):
            raise ValueError('Unsupported Messages role: ' + repr(role))
        pending = []
        def flush():
            if pending:
                result['input'].append({'role': role, 'content': list(pending)})
                pending.clear()
        for block in _blocks(message.get('content', [])):
            kind = block.get('type')
            if kind == 'text':
                pending.append({'type': 'output_text' if role == 'assistant' else 'input_text', 'text': block['text']})
            elif kind == 'image' and role == 'user':
                pending.append(_image(block))
            elif kind == 'tool_use' and role == 'assistant':
                flush()
                result['input'].append({'type': 'function_call', 'call_id': block['id'], 'name': block['name'],
                                        'arguments': json.dumps(block.get('input', {}), ensure_ascii=False)})
            elif kind == 'tool_result' and role == 'user':
                flush()
                content = block.get('content', '')
                if isinstance(content, str) or all(b.get('type') == 'text' for b in _blocks(content)):
                    output = _text(content)
                    if block.get('is_error'):
                        output = 'Tool error:\n' + output
                else:
                    output = []
                    if block.get('is_error'):
                        output.append({'type': 'input_text', 'text': 'Tool error:'})
                    for part in _blocks(content):
                        if part.get('type') == 'text':
                            output.append({'type': 'input_text', 'text': part['text']})
                        elif part.get('type') == 'image':
                            output.append(_image(part))
                        else:
                            raise ValueError('Unsupported tool result content')
                result['input'].append({'type': 'function_call_output', 'call_id': block['tool_use_id'], 'output': output})
            else:
                raise ValueError('Unsupported Messages content block: ' + str(kind))
        flush()
    if 'tools' in payload:
        result['tools'] = []
        for tool in payload['tools']:
            if tool.get('type') not in (None, 'custom'):
                raise ValueError('Only custom function tools are supported')
            result['tools'].append({'type': 'function', 'name': tool['name'],
                                    'description': tool.get('description', ''),
                                    'parameters': tool['input_schema']})
    choice = payload.get('tool_choice')
    if choice:
        kind = choice.get('type')
        if kind in ('auto', 'none', 'any'):
            result['tool_choice'] = {'any': 'required'}.get(kind, kind)
        elif kind == 'tool':
            result['tool_choice'] = {'type': 'function', 'name': choice['name']}
        else:
            raise ValueError('Unsupported tool choice')
        if 'disable_parallel_tool_use' in choice:
            result['parallel_tool_calls'] = not choice['disable_parallel_tool_use']
    fmt = payload.get('output_config', {}).get('format')
    if fmt:
        if fmt.get('type') != 'json_schema':
            raise ValueError('Unsupported output format')
        result['text'] = {'format': {'type': 'json_schema', 'name': 'response', 'schema': fmt['schema'], 'strict': True}}
    return result


def message_usage(usage):
    if not isinstance(usage, dict):
        raise ValueError('Missing response usage')
    incoming, outgoing = usage.get('input_tokens'), usage.get('output_tokens')
    cached = (usage.get('input_tokens_details') or {}).get('cached_tokens', 0)
    if any(type(v) is not int or v < 0 for v in (incoming, outgoing, cached)) or cached > incoming:
        raise ValueError('Invalid response usage')
    return {'input_tokens': incoming - cached, 'output_tokens': outgoing,
            'cache_read_input_tokens': cached, 'cache_creation_input_tokens': 0}


def responses_to_message(response, model):
    if response.get('model') != model:
        raise ValueError('Responses model mismatch')
    incomplete = response.get('status') == 'incomplete'
    if response.get('status') not in ('completed', 'incomplete'):
        raise ValueError('Response did not complete successfully')
    if incomplete and (response.get('incomplete_details') or {}).get('reason') != 'max_output_tokens':
        raise ValueError('Unsupported incomplete response')
    content = []
    for item in response.get('output', []):
        kind = item.get('type')
        if kind == 'message':
            for part in item.get('content', []):
                if part.get('type') == 'output_text':
                    content.append({'type': 'text', 'text': part['text']})
                elif part.get('type') == 'refusal':
                    content.append({'type': 'text', 'text': part['refusal']})
                else:
                    raise ValueError('Unsupported Responses message content')
        elif kind == 'function_call':
            if incomplete:
                raise ValueError('Incomplete function call is not executable')
            arguments = json.loads(item['arguments'])
            if not isinstance(arguments, dict):
                raise ValueError('Function arguments must be an object')
            content.append({'type': 'tool_use', 'id': item['call_id'], 'name': item['name'], 'input': arguments})
        elif kind != 'reasoning':
            raise ValueError('Unsupported Responses output item: ' + str(kind))
    return {'id': 'msg_' + response.get('id', uuid.uuid4().hex), 'type': 'message', 'role': 'assistant',
            'model': model, 'content': content, 'stop_sequence': None,
            'stop_reason': 'max_tokens' if incomplete else 'tool_use' if any(b['type'] == 'tool_use' for b in content) else 'end_turn',
            'usage': message_usage(response.get('usage'))}


def sse(event):
    return ('event: ' + event['type'] + '\ndata: ' + json.dumps(event, ensure_ascii=False) + '\n\n').encode()


class MessagesStream:
    """Incremental conversion with fail-closed completion and bounded buffers."""
    def __init__(self, model):
        self.model = model
        self.ident = 'msg_' + uuid.uuid4().hex
        self.started = self.finished = False
        self.items = {}
        self.blocks = {}
        self.size = 0

    def start(self):
        if self.started:
            return []
        self.started = True
        return [sse({'type': 'message_start', 'message': {'id': self.ident, 'type': 'message',
                     'role': 'assistant', 'model': self.model, 'content': [], 'stop_reason': None,
                     'stop_sequence': None, 'usage': {'input_tokens': 0, 'output_tokens': 0}}})]

    def block(self, key, kind, item=None):
        if key in self.blocks:
            prior = self.blocks[key]
            if kind != prior['kind'] or (kind == 'tool' and (item['call_id'], item['name']) != prior['identity']):
                raise ValueError('Streamed tool identity changed')
            return []
        self.blocks[key] = {'index': len(self.blocks), 'kind': kind, 'value': '', 'closed': False}
        b = self.blocks[key]
        if kind == 'tool':
            b['identity'] = (item['call_id'], item['name'])
        content = {'type': 'text', 'text': ''} if kind == 'text' else {
            'type': 'tool_use', 'id': item['call_id'], 'name': item['name'], 'input': {}}
        return self.start() + [sse({'type': 'content_block_start', 'index': b['index'], 'content_block': content})]

    def delta(self, key, value):
        b = self.blocks[key]
        if b['closed']:
            raise ValueError('Content after block completion')
        b['value'] += value
        self.size += len(value.encode())
        if self.size > MAX_BYTES:
            raise ValueError('Response buffer limit')
        return [sse({'type': 'content_block_delta', 'index': b['index'], 'delta':
                    {'type': 'text_delta', 'text': value} if b['kind'] == 'text' else
                    {'type': 'input_json_delta', 'partial_json': value}})]

    def finish_value(self, key, value):
        b = self.blocks[key]
        if not value.startswith(b['value']):
            raise ValueError('Completed content disagrees with streamed content')
        result = self.delta(key, value[len(b['value']):]) if value != b['value'] else []
        if not b['closed']:
            if b['kind'] == 'tool':
                if not isinstance(json.loads(value), dict):
                    raise ValueError('Tool arguments must be an object')
            b['closed'] = True
            result.append(sse({'type': 'content_block_stop', 'index': b['index']}))
        return result

    def event(self, event):
        kind = event.get('type', '')
        if self.finished:
            raise ValueError('Data after terminal response')
        response = event.get('response') or {}
        if response.get('model') and response['model'] != self.model:
            raise ValueError('Responses model mismatch')
        if kind in ('error', 'response.failed'):
            self.finished = True
            err = event.get('error') or response.get('error') or {'type': 'api_error', 'message': 'Upstream response failed'}
            return [sse({'type': 'error', 'error': err})]
        index = event.get('output_index')
        if kind == 'response.output_item.added':
            item = event['item']; self.items[index] = item
            if item.get('type') == 'function_call' and item.get('call_id') and item.get('name'):
                return self.block((index, 'tool'), 'tool', item)
        elif kind in ('response.output_text.delta', 'response.refusal.delta'):
            key = (index, event.get('content_index', 0))
            return self.block(key, 'text') + self.delta(key, event['delta'])
        elif kind == 'response.function_call_arguments.delta':
            item = self.items.get(index, {})
            if not item.get('call_id') or not item.get('name'):
                raise ValueError('Tool delta without tool identity')
            key = (index, 'tool')
            return self.block(key, 'tool', item) + self.delta(key, event['delta'])
        elif kind in ('response.completed', 'response.incomplete'):
            message = responses_to_message(response, self.model)  # Validate before publishing completion.
            result = self.start()
            expected = set()
            for i, item in enumerate(response.get('output', [])):
                if item['type'] == 'function_call':
                    key = (i, 'tool'); expected.add(key)
                    result += self.block(key, 'tool', item)
                    result += self.finish_value(key, item['arguments'])
                elif item['type'] == 'message':
                    for j, part in enumerate(item.get('content', [])):
                        key = (i, j); expected.add(key)
                        result += self.block(key, 'text')
                        result += self.finish_value(key, part.get('text', part.get('refusal', '')))
            if expected != set(self.blocks):
                raise ValueError('Final response omitted streamed content')
            result += [sse({'type': 'message_delta', 'delta': {'stop_reason': message['stop_reason'], 'stop_sequence': None},
                            'usage': message['usage']}), sse({'type': 'message_stop'})]
            self.finished = True
            return result
        return []


def translated_chunks(chunks, model, *, stream):
    if not stream:
        body = bytearray()
        for chunk in chunks:
            body.extend(chunk)
            if len(body) > MAX_BYTES:
                raise ValueError('Response buffer limit')
        yield json.dumps(responses_to_message(json.loads(body), model)).encode()
        return
    converter = MessagesStream(model)
    pending = bytearray()
    for chunk in chunks:
        pending.extend(chunk)
        if len(pending) > MAX_BYTES:
            raise ValueError('SSE frame limit')
        while True:
            match = re.search(br'\r?\n\r?\n', pending)
            if not match:
                break
            frame = bytes(pending[:match.start()]); del pending[:match.end()]
            data = '\n'.join(line[5:].lstrip() for line in frame.decode().splitlines() if line.startswith('data:'))
            if not data or data == '[DONE]':
                continue
            for output in converter.event(json.loads(data)):
                yield output
    if pending.strip() or not converter.finished:
        raise ValueError('Truncated Responses stream')
