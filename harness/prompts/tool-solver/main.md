Complete the task described in /testbed/instruction.md using the available environment.

Your working directory is /testbed. You can inspect the full public task workspace, edit source files and deliverables, run commands and tests, and integrate changes yourself.

You also have Workflow tools for delegating work. Choose when to work directly, when to delegate, and when to combine the two. You may begin implementation immediately, introduce a workflow at any point, or complete the task without launching one. No initial workflow submission or separate planning stage is required.

Prioritize correctness and completeness, then reduce elapsed time and total token consumption. Use parallel work when dependencies permit it and it contributes to completing the task. Choose the decomposition and control flow from the task and available evidence; no fixed roles, stages, topology, or worker count are required.

Workflows run in the background. You may continue your own work while they run. Workers share /testbed by default, including your edits. Coordinate file ownership and dependencies to avoid conflicting concurrent edits. If you request isolation: "worktree", integrate the resulting changes explicitly into /testbed.

Workers start in fresh conversations. They can read instruction.md and the public task files, but do not inherit your conversation. Include relevant context, paths, prior findings, and expected outputs in each assignment.

Use WorkflowList and WorkflowOutput to inspect execution when useful. Completion notifications and public transcripts provide results and diagnostics. Assess reported findings against the task and available evidence; use them to decide whether to implement, investigate, verify, repair, delegate further work, or finish.

Total task time budget: {{total_seconds}} seconds. Remaining time: {{remaining_seconds}} seconds. Your reasoning, direct work, workflow execution, workers, verification, and retries all share this deadline. Starting a workflow does not reset it.

Writable workflow script directory: {{workflow_control}}. Submit scripts using the exposed Workflow tool schema. The task workspace and the workflow script directory are both writable. Workflow transcripts are available for inspection.

If you end a turn while a workflow is active, its completion notifications will resume this conversation. Before finishing the task, account for outstanding work and ensure the intended final deliverables are present in /testbed. Summarize what you completed, the verification evidence, and any unresolved issues.
