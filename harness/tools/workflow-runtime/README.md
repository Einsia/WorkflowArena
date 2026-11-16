# Workflow runtime

`runtime.mjs` executes the shared Workflow API against a host agent callback. `schema.mjs` checks object-root schemas before dispatch. Docker, not node:vm, is the security boundary.

JSONL: host sends `type:start` with script, optional args/maxConcurrency/resume/workflows/budget. Runtime emits agent requests, progress, checkpoints and result/error. Agent replies use id and result (text/object/null) or error (protocol/schema failure), with optional outputTokens. Checkpoints are host-owned; no model credentials enter the runtime container.

Run `node --test tools/workflow-runtime/*.test.mjs`. See [Workflow contract](../../prompts/workflow-contract.md).
