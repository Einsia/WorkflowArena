
Runtime details:

- Public execution diagnostics are in transcriptDir. Consult them when a
  result is empty, unexpected, or truncated: journal.jsonl holds each agent
  return value, progress.jsonl holds progress, agent-*.jsonl holds worker
  task prompts, visible messages and tool activity, and agent-*.json holds
  worker summaries. Completion notifications list failures and give an
  output_file path to the full workflow result.

- Named workflows are resolved within this trial under
  .claude/workflows using meta.name. scriptPath selects an
  allowed script file.

- Isolated worktrees start from the current workspace at dispatch.
  Integrate their changes explicitly.

- budget measures output tokens across the trial. Reaching its
  target stops new dispatch; already-running work may finish
  within the remaining time limit, so usage can exceed the target.
