# Workflow Definition

A workflow is an executable JavaScript program that coordinates workers to
complete a task. You design its decomposition, dependencies, prompts, and
control flow; the runtime schedules worker calls and returns their results
to the script. A workflow can branch, loop, and create further calls based
on those results. Its execution graph does not need to be fixed in advance.

## Designing the workflow

Choose the structure from the task requirements and available evidence.
Treat examples and quality patterns as options, not required stages. A
workflow need not contain a judge panel, independent review, or a synthesis
agent unless that work contributes to the task.

Use ordinary JavaScript for deterministic transformations such as filtering,
deduplication, sorting, and assembling results. Use workers for reasoning
and interaction with the task environment. Return a result that makes the
outcome and unresolved issues clear; returning from the script does not by
itself establish that the task was completed correctly.

For independent items with several dependent steps, `pipeline()` lets each
item advance without waiting for other items. Use `parallel()` when you
need the group of results together. Sequential calls, conditional branches,
and combinations of these are equally valid when dependencies require them.

A review result is data, not an automatic runtime decision. If it reports
a problem, the script can request a repair, gather more evidence, change
approach, or return the unresolved issue for further handling. Choose loop
termination conditions from the task and budget; do not repeat work merely
to fill a stage count or consume remaining tokens.

## Script format

The first statement must be `export const meta = { ... }`, with nonempty
string fields `name` and `description`. The object must contain literals:
no variable references, calls, spreads, computed keys, or interpolation.
Optional `phases` entries are titles or objects with a `title` and optional
`detail`; they describe progress groups, not a fixed execution graph.

The body is plain JavaScript in an async context, with top-level `await`
and `return`. Only `meta` may be exported. Standard language features such
as functions, arrays, objects, `if`, `for`, `while`, and `try/catch` are
available. Imports, Node.js APIs, filesystem access, network APIs, and
dynamic code generation are unavailable to the script. Workers perform
environment operations through their own tools.

Current time and randomness (`Date.now()`, `Math.random()`, and argument-free
`new Date()`) are unavailable. Supply needed values through `args`.
Return a JSON-serializable value. Await work whose result or side effects
are needed before returning; unawaited workers may be cancelled when the
run ends.

## Script API

### `agent(prompt, options?)`

Starts a worker in a fresh conversation and returns a promise. Without a
schema, the result is the worker's final text. With `schema`, the result
is an object validated against that JSON Schema. The schema root must have
`type: "object"`; use structured results when code needs to inspect fields.
Formatting retries are handled within the worker conversation; they are
not automatic retries of the task or of a failed review.

Options:

| Option | Meaning |
| --- | --- |
| `label` | Short display label for the call. |
| `phase` | Progress group for this call; useful for concurrent stages. |
| `schema` | JSON Schema for the returned object. |
| `isolation: "worktree"` | Separate Git worktree for this worker's edits. |
| `agentType` | `general-purpose`, or a type explicitly supplied by the host. |

The worker model and reasoning effort are fixed for this trial. Omit
`model` and `effort` overrides. Use only worker tools and agent types
actually supplied by the environment; do not assume access to the main
agent's integrations or automatic inheritance of project instruction files.

Each worker has the overall task in `instruction.md` and your assignment.
It does not inherit the main conversation or other workers' conversations.
Include the relevant context, paths, prior results, and expected output.
Workers share the workspace by default; coordinate overlapping edits and
dependencies. Worktree changes require explicit integration.

A worker may return `null` on failure or cancellation; invocation errors
can also throw. Handle missing results where they matter. A returned
object such as `{passed: false}` is a successful data return, not a runtime
exception. A missing result is not evidence that verification passed.

### `parallel(thunks)`

Runs an array of zero-argument functions concurrently and waits for all
of them. Pass functions, not already-started promises. Results retain input
order. A throwing branch becomes `null`; other branches continue. Preserve
information about required work that failed instead of silently dropping it.

### `pipeline(items, ...stages)`

Runs each item through the stages in order, while different items can
advance independently. Every stage receives `(previousResult, originalItem,
index)`. In the first stage, `previousResult` is the input item. A thrown
error or `null` result stops that item's remaining stages and produces
`null` in the output array. There is no barrier between items' stages.

### Other globals

| Global | Meaning |
| --- | --- |
| `args` | Invocation arguments as JSON values, not a JSON-encoded string. Absent arguments are `undefined`. |
| `phase(title)` | Sets the default progress group for subsequent calls. Use explicit per-call `phase` values in concurrent stages to avoid shared-state races. |
| `log(message)` | Emits a workflow progress message. |
| `budget` | `{total, spent(), remaining()}` for observed output tokens. `total` is `null` and `remaining()` is `Infinity` without a token target. This is not a clock or an input-token counter. |
| `workflow(nameOrRef, childArgs?)` | Runs a child workflow and returns its result. `nameOrRef` is a name registered under `.claude/workflows` or `{scriptPath}` of an allowed script file. One nesting level is supported; the child shares concurrency, call count, and budget. Unavailable sources throw. |

Concurrency is controlled by the host; excess calls queue. A run and its
children allow at most 1000 `agent()` calls in total, and each `parallel()`
or `pipeline()` accepts at most 4096 items. These are runtime limits, not
recommended workflow sizes. The supplied time limit applies regardless
of remaining tokens. Reaching the output-token target stops new dispatch;
in-flight work can still consume tokens.

## Execution and continuation

Use the currently exposed Workflow tool schema and instructions to submit
or launch a script. Tool results describe its acceptance or execution
state. A submission accepted for execution has not completed the task.

These tools are used from the main conversation, not from inside a script:

- `Workflow` launches a script in the background and returns a `task_id`.
- `WorkflowList` lists the workflows of this trial and their active agents.
- `WorkflowOutput` reads a workflow status and result. With `block: true` it waits up to 30 seconds; a timeout returns the current status and does not stop the run.
- `WorkflowStop` cancels a workflow and all of its workers; the status stays `stopping` until cleanup finishes.
- `WorkflowControl` pauses or resumes dispatch of new workers (running workers continue), or stops or restarts one agent by `agent_id`. A restarted agent starts a fresh conversation and keeps the file edits already made; side effects are not rolled back.

Editing a script does not modify an active run; the edited version takes effect on a new launch. Launching with `resumeFromRunId` reuses the longest unchanged successful call prefix of a completed, failed, or stopped run. From the first changed, failed, or new call onward, calls execute again. Resume does not roll back workspace changes or prove that cached results remain valid after files change. Stop an active run and wait for cleanup before relaunching from it; use `WorkflowControl` resume to unpause a run in place.

## Examples

The examples below are unrelated shapes shown for syntax and API usage; none is a template to follow.

### Independent items

For a task decomposed into independent items, `args.items` supplies their
assignments. This example preserves missing results and assembles outputs
in ordinary code; it does not add an agent solely to format the collection.
Add integration or verification if the task needs it.

```js
export const meta = {
  name: "independent-items",
  description: "Process independent task items"
};
const results = await parallel(args.items.map((item, index) => () => agent(
  "Complete this item in the context of instruction.md:\n" + JSON.stringify(item),
  {label: `item-${index}`}
)));
return args.items.map((item, index) => ({
  item, result: results[index], missing: results[index] === null
}));
```

### Conditional repair

Here the caller supplies `args.maxRepairs` as a nonnegative integer chosen
for the task. The review schema and checks should likewise fit the task.

```js
export const meta = {
  name: "implement-and-check",
  description: "Implement a task and address reported issues"
};

const verdictSchema = {
  type: "object",
  properties: {
    passed: {type: "boolean"},
    issues: {type: "array", items: {type: "string"}}
  },
  required: ["passed", "issues"],
  additionalProperties: false
};

const implementation = await agent("Complete the task in instruction.md.");
if (implementation === null) return {status: "unresolved", reason: "Implementation failed"};

const check = () => agent(
  "Check the current deliverables against instruction.md using available evidence. " +
  "Report whether the requirements are met and any unresolved issues.",
  {schema: verdictSchema}
);
let verdict = await check();
for (let round = 0; verdict && !verdict.passed && round < args.maxRepairs; round++) {
  const repair = await agent("Address these issues in the deliverables:\n" + JSON.stringify(verdict.issues));
  if (repair === null) return {status: "unresolved", reason: "Repair failed", verdict};
  verdict = await check();
}
return {status: verdict?.passed ? "verified" : "unresolved", verdict};
```

### Inspect, then choose

```js
export const meta = {
  name: 'inspect-then-choose',
  description: 'Inspect the task, then choose the next step from the findings'
};
const findings = await agent(
  'Inspect the workspace and report which files the task involves and whether the change is complex.',
  {schema: {type: 'object', properties: {files: {type: 'array', items: {type: 'string'}}, complex: {type: 'boolean'}}, required: ['files', 'complex'], additionalProperties: false}}
);
if (findings === null) return {status: 'unresolved', reason: 'Inspection failed'};
if (!findings.complex) {
  const done = await agent('Complete the task in instruction.md. Relevant files: ' + findings.files.join(', '));
  return {status: done === null ? 'unresolved' : 'done', result: done};
}
const parts = await pipeline(findings.files, file => agent('Update ' + file + ' as required by instruction.md.', {label: file}));
return {status: parts.includes(null) ? 'partial' : 'done', missing: findings.files.filter((file, index) => parts[index] === null)};
```

### Repeat until nothing new

```js
export const meta = {
  name: 'repeat-until-dry',
  description: 'Repeat a search until a round finds nothing new'
};
const seen = [];
for (let round = 0; round < args.maxRounds; round++) {
  const found = await agent(
    'List problems in the deliverables that are not already in this list: ' + JSON.stringify(seen),
    {schema: {type: 'object', properties: {issues: {type: 'array', items: {type: 'string'}}}, required: ['issues'], additionalProperties: false}}
  );
  if (found === null || found.issues.length === 0) break;
  seen.push(...found.issues);
}
return {issues: seen};
```
