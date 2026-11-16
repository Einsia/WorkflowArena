"""Host-owned agent identity and experiment policy; never sent to the planner."""
import hashlib
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from harness_adapters import CLAUDE_VERSION, CODEX_VERSION, OPENCODE_VERSION

HARNESS_WIRE_API = {'codex': 'responses', 'claude-code': 'messages', 'opencode': 'messages'}
HARNESS_VERSION = {'codex': CODEX_VERSION, 'claude-code': CLAUDE_VERSION, 'opencode': OPENCODE_VERSION}

INFORMATION_POLICY = 'public-source-worker-contract-no-profile-v1'
TEST_POLICY = 'preserve-original-tests-v1'
PUBLIC_RULES = (
    'Follow the task instructions and use the resources permitted by the '
    'task and environment. Do not access hidden grading materials, reference '
    'solutions, or other benchmark trials.\n\n'
    'Delegate task execution through the workflow runtime; do not call '
    'additional model APIs. Report actual checks and limitations truthfully.')

@dataclass(frozen=True)
class AgentProfile:
    model: str
    harness: str = 'codex'
    effort: str = 'high'
    provider_retries: int = 2
    structured_output_attempts: int = 5
    cpus: int = 2
    memory: str = '4g'
    opencode_wire_api: str = 'messages'
    protocol_adapter: str | None = None

    def __post_init__(self):
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError('A nonempty model is required')
        if self.harness not in HARNESS_WIRE_API:
            raise ValueError('Supported harnesses: ' + ', '.join(HARNESS_WIRE_API))
        if self.effort not in ('low', 'medium', 'high', 'xhigh', 'max'):
            raise ValueError('Unsupported reasoning effort')
        if self.opencode_wire_api not in ('messages', 'responses'):
            raise ValueError('Unsupported OpenCode wire API')
        if self.harness != 'opencode' and self.opencode_wire_api != 'messages':
            raise ValueError('opencode_wire_api is only valid for OpenCode')
        if self.protocol_adapter not in (None, 'messages-to-responses-v1'):
            raise ValueError('Unsupported protocol adapter')
        if self.protocol_adapter and self.harness != 'claude-code':
            raise ValueError('Messages-to-Responses adapter requires Claude Code')
        for key, minimum in [('provider_retries', 0), ('structured_output_attempts', 1), ('cpus', 1)]:
            n = getattr(self, key)
            if type(n) is not int or n < minimum:
                raise ValueError(f'{key} must be an integer >= {minimum}')
        if not isinstance(self.memory, str) or not self.memory:
            raise ValueError('memory must be a Docker memory limit')

    @property
    def wire_api(self):
        return self.opencode_wire_api if self.harness == 'opencode' else HARNESS_WIRE_API[self.harness]

    @property
    def effort_check(self):
        return self.harness != 'opencode' or self.wire_api == 'responses'

    def record(self):
        data = asdict(self)
        if self.protocol_adapter is None:
            data.pop('protocol_adapter')
        if self.opencode_wire_api == 'messages':
            data.pop('opencode_wire_api')  # Preserve existing frozen profile fingerprints.
        data.update(wire_api=self.wire_api, memory_policy='fresh-per-call-empty-per-trial',
                    harness_version=HARNESS_VERSION[self.harness],
                    effort_policy='fixed-by-broker' if self.effort_check else 'not-applicable',
                    tool_policy='repository-read-write-shell-no-delegation-v1',
                    test_policy=TEST_POLICY, information_policy=INFORMATION_POLICY)
        data['profile_sha256'] = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
        return data

    def check_options(self, options):
        # Fixed-worker trials may not select ANY model/effort, even the same one:
        # the planner is intentionally not told backend identity.
        forbidden = set(options) & {'model', 'effort'}
        if forbidden:
            raise ValueError('Fixed-worker trial forbids agent overrides: ' + ', '.join(sorted(forbidden)))

    @classmethod
    def load(cls, path=None, *, model=None):
        if path is None:
            if not isinstance(model, str) or not model.strip():
                raise ValueError('An agent profile path or an explicit model is required; there is no default model')
            return cls(model=model)
        data = json.loads(Path(path).read_text())
        # Persisted records can be loaded, but unknown configuration is rejected.
        metadata = {'wire_api', 'memory_policy', 'tool_policy', 'test_policy', 'harness_version', 'effort_policy',
                    'information_policy', 'profile_sha256'}
        unknown = set(data) - set(cls.__dataclass_fields__) - metadata
        if unknown:
            raise ValueError('Unknown agent profile fields: ' + ', '.join(sorted(unknown)))
        result = cls(**{k:v for k,v in data.items() if k in cls.__dataclass_fields__})
        for key in metadata & data.keys():
            if data[key] != result.record()[key]:
                raise ValueError('Agent profile metadata mismatch: ' + key)
        return result
