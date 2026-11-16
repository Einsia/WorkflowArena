"""Render the user-reviewed writable-main prompt without a generation stage."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROMPTS = ROOT / 'prompts'


def render_prompt(*, first, total, remaining, control, feedback):
    from worker_sessions import configuration
    if configuration()['mode'] != 'off':
        raise ValueError('Reviewed tool-solver profile uses fresh worker contexts')
    name = 'main.md' if first else 'continuation.md'
    prompt = (PROMPTS / 'tool-solver' / name).read_text()
    values = {'total_seconds': f'{total:g}', 'remaining_seconds': f'{remaining:.3f}',
              'workflow_control': str(control),
              'feedback_json': json.dumps(feedback, ensure_ascii=False)}
    # Substitute template tokens once; feedback itself is opaque data.
    import re
    prompt = re.sub(r'\{\{(\w+)\}\}', lambda m: values[m.group(1)], prompt)
    if first:
        for name in ('workflow-definition.md', 'workflow-contract.md'):
            prompt += '\n\n' + (PROMPTS / name).read_text()
    return prompt
