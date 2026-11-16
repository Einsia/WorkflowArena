# Workflow runtime and harness adapters

The shared interface supplies `Workflow`, `WorkflowList`, `WorkflowOutput`, `WorkflowStop` and `WorkflowControl` through MCP. Both harnesses execute the same JavaScript Workflow programs. Workers use `agent`, `parallel` and `pipeline`; ordinary JavaScript branches and loops control dependencies.

- [Workflow definition and examples](prompts/workflow-definition.md)
- [Workflow contract](prompts/workflow-contract.md)
- [Invocation schema](tools/workflow-runtime/workflow-invocation.schema.json)
- [Main-agent prompt](prompts/tool-solver/main.md)
- [Python host and worker dispatch](scripts/workflow_host.py)
- [Harness adapters](scripts/harness_adapters.py)
- [Task runner](../orchestrator/README.md)

The paper pins Codex 0.164.0 and Claude Code 2.1.280. Native sub-agent tools and automatic host instruction discovery are disabled. Main experiments use the same model, harness and effort for the main agent and workers. Workers start fresh; the public runner disables the optional named-session extension. Model credentials stay in the host broker; the Docker network exposes only its relay to the agents. Docker is the isolation boundary, not JavaScript's VM.

The host enforces a 14,400-second shared execution budget and at most 16 concurrent workers. Task preparation and native grading occur outside the execution window. CPU and memory declarations come from the task package. Outputs are written to a new run directory; shipped files contain no participant outputs or historical runs.

## Installation

Use a Linux x86-64 host with Docker, Git, Python 3.11+ and Node.js 22. Install the Python dependencies into your environment and the JavaScript validator dependencies:

```sh
python3 -m pip install -r harness/requirements.txt
npm ci --prefix harness/tools/workflow-generator --ignore-scripts --no-audit --no-fund
```

Install the exact official Linux CLI packages on the host. Set these variables to their extracted runtime directories:

```sh
export WORKFLOWARENA_CODEX_RUNTIME=/absolute/path/to/codex-runtime
export WORKFLOWARENA_CLAUDE_RUNTIME=/absolute/path/to/claude-package
```

The Codex directory must contain `bin/codex` and its adjacent vendor runtime files (the `package/vendor/x86_64-unknown-linux-musl/` subtree of `@openai/codex@0.164.0`). The Claude directory must contain the `claude` executable from `@anthropic-ai/claude-code-linux-x64@2.1.280`. These host paths are mounted read-only into Linux containers. Proprietary CLI binaries are not redistributed in this repository. Configure the runtime for the harness you intend to run. The public runner and isolated generator check its version inside the task image before making model calls.

Copy [provider.example.json](provider.example.json) outside the checkout, replace the endpoint/key/model, and restrict file access. For Claude Code, use a Messages-compatible endpoint and `"wire_api": "messages"`; Codex requires Responses. The adapter does not substitute models.

## Offline tests

```sh
python3 -B -m unittest discover -s harness/tests
node --test harness/tools/workflow-runtime/*.test.mjs harness/tools/workflow-generator/validator.test.mjs
```

The tests use fake workers and provider responses; they check protocol behavior, cancellation, schema validation and container-command boundaries without spending model credits. Real trials require the pinned CLIs, Docker images and a working provider endpoint.
