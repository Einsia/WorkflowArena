"""CLI adapters, using each harness's native wire protocol and fresh state.

Docker/filesystem/network enforcement belongs to the shared agent runner.
No Messages/Responses conversion or model-name substitution happens here.
"""
import json
from pathlib import Path

def iter_event_records(path):
    """Read newline-delimited JSON objects without splitting Unicode text separators."""
    with Path(path).open(encoding='utf-8') as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except ValueError:
                yield None
                continue
            yield event if isinstance(event, dict) else None


def message_blocks(event):
    """Diagnostic events may have a string message rather than a chat message."""
    message = event.get('message')
    content = message.get('content') if isinstance(message, dict) else None
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def audit_workflow_events(execution):
    """Count observed tools in execution logs; exclude separate host preflights."""
    native_names = {'Agent', 'Task', 'SendMessage', 'TeamCreate', 'TeamDelete',
                    'spawn_agent', 'wait_agent'}
    native = set()
    calls = {}
    declarations = []
    malformed = 0
    for path in sorted(Path(execution).rglob('events.jsonl')):
        for event in iter_event_records(path):
            if event is None:
                malformed += 1
                continue
            if event.get('type') == 'system' and event.get('subtype') == 'init':
                names = event.get('tools', [])
                names = [n for n in names if isinstance(n, str)] if isinstance(names, list) else []
                declarations.append({'event_file':str(path.relative_to(execution)), 'tools':names})
                native.update(set(names) & native_names)
            for block in message_blocks(event):
                if block.get('type') == 'tool_use' and isinstance(block.get('name'), str):
                    calls[(str(path), block.get('id'))] = {
                        'name':block['name'], 'id':block.get('id'), 'main':'main-turns' in path.parts}
    values = list(calls.values())
    return {'native_tools':sorted(native), 'declarations':declarations, 'tool_calls':values,
            'workflow_attempts':sum(x['name'].endswith('__Workflow') for x in values),
            'main_workflow_attempts':sum(x['main'] and x['name'].endswith('__Workflow') for x in values),
            'malformed_jsonl_lines':malformed}


CODEX_VERSION = '0.164.0'
CLAUDE_VERSION = '2.1.280'
OPENCODE_VERSION = '1.19.4'
DISABLED_CODEX_FEATURES = [
    'plugins', 'apps', 'multi_agent', 'memories', 'hooks', 'browser_use',
    'computer_use', 'image_generation', 'workspace_dependencies',
    'goals', 'sleep_tool', 'in_app_local_automation']

def codex_feature_options():
    # Local image inspection is task input, including rendered PDF/video frames.
    flags = ['--enable', 'view_image']
    for feature in DISABLED_CODEX_FEATURES:
        flags += ['--disable', feature]
    # The vendored CLI's native collaboration namespace remains available with
    # the V2 boolean feature disabled. Use the structured native-tool policy;
    # this applies to both the main solver and Workflow-created workers.
    flags += ['-c', 'features.multi_agent_v2={disable_native_tools=true,'
              'disable_direct_message=true,wait_agent_enabled=false}']
    return flags


def codex_options():
    flags = ['-c', 'web_search="disabled"', '-c', 'project_doc_max_bytes=0',
             '-c', 'features.skip_host_skill_discovery=true',
             '-c', 'suppress_unstable_features_warning=true']
    return flags + codex_feature_options()

def claude_command(binary, model, effort, *, resume_id=None, schema=None, read_only=False, workflow_mcp_url=None, system_prompt=""):
    # --bare disables automatic memory/project instructions; the explicit tool
    # allowlist prevents native Workflow/Agent/Skill/HTTP tools escaping the trial.
    tools = ['Read','Grep','Glob','Bash']
    if not read_only:
        tools += ['Edit','Write']
    if workflow_mcp_url:
        tools += ['mcp__workflowarena__Workflow','mcp__workflowarena__WorkflowList',
                  'mcp__workflowarena__WorkflowOutput','mcp__workflowarena__WorkflowStop',
                  'mcp__workflowarena__WorkflowControl']
    command = [str(binary), '-p', '--verbose', '--output-format', 'stream-json',
               '--bare', '--disable-slash-commands', '--setting-sources', '',
               '--strict-mcp-config', '--mcp-config', json.dumps({'mcpServers':
                   {'workflowarena':{'type':'http','url':workflow_mcp_url}} if workflow_mcp_url else {}}),
               '--tools', ','.join(tools),
               '--dangerously-skip-permissions', '--model', model, '--effort', effort]
    if system_prompt:
        command += ['--append-system-prompt', system_prompt]
    if resume_id:
        command += ['--resume', resume_id]
    if schema is not None:
        command += ['--json-schema', json.dumps(schema, separators=(',', ':'))]
    return command

def audit_claude_events(path):
    result = {'turn_completed':False, 'usage':{}, 'errors':[], 'tool_events':[],
              'malformed_jsonl_lines':0, 'thread_id':None, 'final_text':None,
              'resolved_models':[], 'permission_denials':[]}
    for event in iter_event_records(path):
        if event is None:
            result['malformed_jsonl_lines'] += 1
            continue
        if event.get('session_id'):
            result['thread_id'] = event['session_id']
        if event.get('type') == 'assistant':
            for block in message_blocks(event):
                if block.get('type') == 'tool_use':
                    result['tool_events'].append({'type':block.get('name'), 'id':block.get('id')})
        if event.get('type') != 'result':
            continue
        result['turn_completed'] = event.get('subtype') == 'success' and not event.get('is_error')
        result['schema_error'] = event.get('subtype') == 'error_max_structured_output_retries'
        if not result['turn_completed']:
            result['errors'].append(event)
        result['permission_denials'] = event.get('permission_denials', [])
        result['resolved_models'] = sorted(event.get('modelUsage', {}))
        usage = event.get('usage', {})
        for key in ('input_tokens', 'output_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens'):
            value = usage.get(key)
            if type(value) in (int, float):
                result['usage'][key] = value
        # Claude input_tokens excludes cache, unlike Responses total input.
        result['usage']['total_input_tokens'] = sum(result['usage'].get(k, 0) for k in
            ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens'))
        result['usage']['input_tokens_includes_cache'] = False
        if 'structured_output' in event:
            result['final_text'] = json.dumps(event['structured_output'], ensure_ascii=False)
        elif isinstance(event.get('result'), str):
            result['final_text'] = event['result']
    return result

OPENCODE_ENV = {
    'OPENCODE_DISABLE_MODELS_FETCH': '1', 'OPENCODE_DISABLE_AUTOUPDATE': '1',
    'OPENCODE_DISABLE_LSP_DOWNLOAD': '1', 'OPENCODE_DISABLE_CLAUDE_CODE': '1',
    'OPENCODE_DISABLE_PROJECT_CONFIG': '1', 'OPENCODE_DISABLE_EXTERNAL_SKILLS': '1'}

def opencode_config(base_url, model, *, read_only=False, workflow_mcp_url=None, wire_api='messages', effort='high'):
    if wire_api not in ('messages', 'responses'):
        raise ValueError('Unsupported OpenCode wire API')
    # Probed against 1.19.4: '*':'deny' plus explicit allows leaves only these tools in the request,
    # which removes native subagents (task), webfetch, skill and todowrite. MCP tools need their own allow.
    allowed = ['read', 'grep', 'glob', 'bash'] + ([] if read_only else ['edit', 'write'])
    permission = {'*': 'deny'}
    permission.update({name: 'allow' for name in allowed})
    config = {'autoupdate': False, 'share': 'disabled', 'enabled_providers': ['workflowarena'],
              'permission': permission,
              'provider': {'workflowarena': {
                  'npm': '@ai-sdk/anthropic', 'name': 'WorkflowArena broker',
                  'options': {'baseURL': base_url, 'apiKey': 'workflowarena-broker-placeholder'},
                  'models': {model: {'name': model, 'tool_call': True, 'reasoning': True,
                                     'attachment': False, 'temperature': True,
                                     'limit': {'context': 200000, 'output': 32000}}}}}}
    if wire_api == 'responses':
        provider = config['provider']['workflowarena']
        provider['npm'] = '@ai-sdk/openai'
        provider['models'][model]['options'] = {'reasoningEffort': effort, 'store': False}
        provider['models'][model]['variants'] = {effort: {'reasoningEffort': effort}}
    if workflow_mcp_url:
        config['mcp'] = {'workflowarena': {'type': 'remote', 'url': workflow_mcp_url}}
        permission['workflowarena_*'] = 'allow'
    return config

def opencode_command(binary, model, *, resume_id=None, wire_api='messages', effort='high'):
    # Responses variants emit broker-checkable reasoning.effort; legacy Messages stays unchanged.
    # Provider/MCP/permission settings travel in OPENCODE_CONFIG_CONTENT (see opencode_config);
    # the caller appends the prompt and must run the process with stdin closed (/dev/null), or it hangs.
    command = [str(binary), 'run', '--format', 'json', '--auto', '--model', 'workflowarena/' + model]
    if wire_api == 'responses':
        command += ['--variant', effort]
    if resume_id:
        command += ['--session', resume_id]
    return command

def audit_opencode_events(path):
    result = {'turn_completed': False, 'usage': {}, 'errors': [], 'tool_events': [],
              'malformed_jsonl_lines': 0, 'thread_id': None, 'final_text': None,
              'resolved_models': []}
    totals = {'output_tokens': 0, 'input_tokens': 0, 'cache_read_input_tokens': 0,
              'cache_creation_input_tokens': 0}
    finished = False
    last_reason = None
    for event in iter_event_records(path):
        if event is None:
            result['malformed_jsonl_lines'] += 1
            continue
        if event.get('sessionID'):
            result['thread_id'] = event['sessionID']
        part = event.get('part') if isinstance(event.get('part'), dict) else {}
        kind = event.get('type')
        if kind == 'text' and isinstance(part.get('text'), str):
            result['final_text'] = part['text']
        elif kind == 'tool_use':
            result['tool_events'].append({'type': part.get('tool'), 'id': part.get('callID') or part.get('id')})
        elif kind == 'error':
            result['errors'].append(event)
        elif kind == 'step_finish':
            finished = True
            last_reason = part.get('reason')
            tokens = part.get('tokens') if isinstance(part.get('tokens'), dict) else {}
            cache = tokens.get('cache') if isinstance(tokens.get('cache'), dict) else {}
            def num(value):
                return value if type(value) in (int, float) else 0
            # Reasoning tokens are billed as output, matching the provider's completion count.
            totals['output_tokens'] += num(tokens.get('output')) + num(tokens.get('reasoning'))
            totals['input_tokens'] += num(tokens.get('input'))
            totals['cache_read_input_tokens'] += num(cache.get('read'))
            totals['cache_creation_input_tokens'] += num(cache.get('write'))
    result['usage'] = dict(totals)
    # Like Claude, input_tokens here excludes cache; total_input_tokens is the normalized figure.
    result['usage']['total_input_tokens'] = (totals['input_tokens'] + totals['cache_read_input_tokens']
                                             + totals['cache_creation_input_tokens'])
    result['usage']['input_tokens_includes_cache'] = False
    result['turn_completed'] = bool(finished and last_reason == 'stop' and not result['errors'])
    return result
