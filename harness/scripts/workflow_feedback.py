"""Portable public feedback matching native workflow observation semantics.

Normalize visible messages/tools rather than publishing raw harness events:
those also contain provider metadata, credentials and reasoning blocks.
"""
import json
import re

from workflow_observation import public_text


def public_value(value, redactions=()):
    if isinstance(value, str):
        return public_text(value, redactions, limit=None)
    if isinstance(value, dict):
        return {k: ('[redacted]' if re.search(
            r'(?i)^(authorization|api[_-]?key|access[_-]?token|password|secret)$', k)
            else public_value(v, redactions)) for k, v in value.items()}
    if isinstance(value, list):
        return [public_value(v, redactions) for v in value]
    return value


def visible_content(content):
    if isinstance(content, str):
        return content
    # Images, thinking/signatures, encrypted reasoning and other opaque blocks
    # stay in host-only native records. Keep visible text without a preview cap.
    return [{'type':'text','text':b.get('text','')} for b in content
            if isinstance(b, dict) and b.get('type') == 'text'] if isinstance(content, list) else []


def transcript_records(event):
    kind = event.get('type')
    if kind in ('assistant', 'user'):
        if event.get('isApiErrorMessage'):
            return []
        content = event.get('message', {}).get('content', [])
        if isinstance(content, str):
            return [{'type':kind, 'content':content}]
        records = []
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get('type') == 'text':
                records.append({'type':kind, 'content':block.get('text','')})
            elif block.get('type') == 'tool_use':
                records.append({'type':'tool_use', 'id':block.get('id'),
                                'name':block.get('name'), 'input':block.get('input')})
            elif block.get('type') == 'tool_result':
                records.append({'type':'tool_result', 'tool_use_id':block.get('tool_use_id'),
                                'is_error':block.get('is_error',False),
                                'content':visible_content(block.get('content',[]))})
        return records
    if kind not in ('item.started', 'item.updated', 'item.completed'):
        return []
    item = event.get('item') or {}
    item_kind = item.get('type')
    if item_kind == 'agent_message':
        return [{'type':'assistant', 'id':item.get('id'), 'content':item.get('text','')}]
    fields = {
        'command_execution': ('command','aggregated_output','exit_code','status'),
        'file_change': ('changes','status'),
        'mcp_tool_call': ('server','tool','arguments','result','error','status'),
        'web_search': ('query','action'),
        'todo_list': ('items',),
    }.get(item_kind)
    if fields is None:
        return []
    return [{'type':'tool_event', 'event':kind, 'id':item.get('id'), 'name':item_kind,
             **{k:item[k] for k in fields if k in item}}]


def completion_notice(value, result_limit=8000, failures_limit=8000):
    """Bound each notification field; never cut serialized JSON mid-record.

    Native 2.1.280 limits inline results to 8000 characters and gives the full
    output path plus journal/replay guidance. MCP uses JSON instead of XML.
    """
    notice = dict(value)
    # Native completion carries aggregate counts, not every agent/progress row.
    notice.pop('agents', None)
    notice.pop('logs', None)
    encoded = json.dumps(value.get('result'), ensure_ascii=False)
    if len(encoded) > result_limit:
        notice['result'] = None
        notice['result_preview'] = encoded[:result_limit]
        notice['result_truncated'] = True
        notice['result_chars'] = len(encoded)
    failures = value.get('failures', [])
    if len(json.dumps(failures, ensure_ascii=False)) > failures_limit:
        notice['failures'] = []
        notice['failures_preview'] = json.dumps(failures, ensure_ascii=False)[:failures_limit]
        notice['failures_truncated'] = True
    return notice
