// Docker is the isolation boundary. node:vm alone is NOT a security sandbox.
import vm from 'node:vm';
import {writeSync} from 'node:fs';
import os from 'node:os';
import readline from 'node:readline';
import {fileURLToPath} from 'node:url';
import {validate, parseWorkflow} from '../workflow-generator/validate.mjs';
import {compileSchema} from './schema.mjs';

export const MAX_AGENT_CALLS = 1000;
export const MAX_BATCH_SIZE = 4096;
export function concurrencyLimit(value = process.env.CLAUDE_CODE_WORKFLOW_MAX_CONCURRENT_AGENTS) {
  if (value === 'unlimited') return 'unlimited';
  if (value === undefined) return Math.max(1, Math.min(16, os.availableParallelism() - 2));
  const n = typeof value === 'string' && /^\d+$/.test(value) ? Number(value) : value;
  if (!Number.isInteger(n) || n < 1 || n > 256) throw new Error('Concurrency must be an integer from 1 to 256');
  return n;
}
function semaphore(limit) {
  if (limit === 'unlimited') return async fn => await fn();
  let active = 0;
  const queue = [];
  return async fn => {
    if (active >= limit) await new Promise(resolve => queue.push(resolve)); else active++;
    try { return await fn(); }
    finally { if (queue.length) queue.shift()(); else active--; }
  };
}
const clone = x => x === undefined ? undefined : JSON.parse(JSON.stringify(x));
// Native hooks stringify primitives without invoking object-controlled coercion.
const hookString = x => x === null || !['object', 'function'].includes(typeof x) ? String(x) : `[${typeof x}]`;
const stable = x => JSON.stringify(x, function (_, v) {
  return v && typeof v === 'object' && !Array.isArray(v)
    ? Object.fromEntries(Object.keys(v).sort().map(k => [k, v[k]])) : v;
});
// Display metadata is not part of native call identity. Unknown options are
// ignored by agent(), so they must not spuriously invalidate a replay either.
export const agentIdentity = input => ({prompt:input?.prompt, options:Object.fromEntries(
  ['schema','model','effort','isolation','agentType','bashCommandClamp','sessionKey']
    .filter(k => input?.options?.[k] !== undefined).map(k => [k,input.options[k]]))});

export async function executeWorkflow(start, requestAgent, emit = () => {}, resolveWorkflow = null) {
  if (start.agentPolicy?.workerSessions && start.resume)
    throw new Error('Worker sessions profile cannot replay workflow checkpoints');
  const concurrency = concurrencyLimit(start.maxConcurrency);
  const limit = semaphore(concurrency), journal = [], outstanding = new Set();
  const replay = start.resume?.calls ?? [];
  let replayValid = true, calls = 0, spent = start.budget?.spent ?? start.resume?.spent ?? start.resume?.stats?.output_tokens ?? 0;
  let settlementOrder = 0, replayTick = null, sourceLoads = 0;
  const waitingReplay = new Map();
  // Persist the causal frontier as well as completion order. Returning cached
  // values immediately changes which pipeline item issues its next call first.
  const settled = index => {
    Object.assign(journal[index], {settlementOrder: settlementOrder++, settledAfter: calls});
    checkpoint(index);
  };
  const scheduleReplay = () => {
    if (replayTick !== null || !waitingReplay.size) return;
    replayTick = setImmediate(() => {
      replayTick = null;
      const entries = [...waitingReplay.entries()].sort((a, b) =>
        replay[a[0]].settlementOrder - replay[b[0]].settlementOrder);
      const frontier = replay[entries[0][0]].settledAfter;
      if (replayValid && frontier > calls) {
        // A source lookup or live worker may still cause the missing calls.
        if (sourceLoads || outstanding.size > waitingReplay.size) return;
        // An edited script may now await a formerly concurrent call. Release
        // its matched prefix, but never reuse the remaining suffix blindly.
        replayValid = false;
      }
      for (const [index, resolve] of entries) {
        if (replayValid && replay[index].settledAfter !== frontier) break;
        waitingReplay.delete(index);
        settled(index);
        resolve(clone(journal[index].result));
      }
      scheduleReplay();
    });
  };
  const total = start.budget?.total ?? null;
  if (total !== null && (!Number.isFinite(total) || total < 0)) throw new Error('Invalid token budget');
  const observedSpent = () => Math.max(spent, start.budget?.externalSpent ?? 0);
  const remaining = () => total === null ? Infinity : Math.max(0, total - observedSpent());
  const policyViolations = [];
  const violate = message => {
    policyViolations.push(message); emit({type:'policy_violation', error:message});
    throw new Error(message);
  };
  const checkpoint = index => emit({type: 'checkpoint', version: 2, index, call: clone(journal[index]), spent});

  async function run(script, args, depth = 0, parent = null) {
    if (typeof script !== 'string') throw new Error('Workflow script must be a string');
    const checked = validate(script);
    if (!checked.valid) throw new Error(`Invalid workflow: ${JSON.stringify(checked.errors)}`);
    let currentPhase;
    emit({type: 'meta', meta: checked.meta, parent, limits: {maxAgentCalls: MAX_AGENT_CALLS, maxConcurrency: concurrency}});
    const agent = (prompt, options = {}) => {
      const work = (async () => {
        prompt = hookString(prompt);
        options = options && typeof options === 'object' ? clone(options) : {};
        if (options.sessionKey !== undefined) {
          if (!start.agentPolicy?.workerSessions) violate('Worker sessions extension is not enabled');
          if (typeof options.sessionKey !== 'string' || !/^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(options.sessionKey))
            throw new Error('Invalid sessionKey');
          if (options.isolation !== undefined) throw new Error('sessionKey currently requires the shared workspace');
        }
        if (start.agentPolicy?.fixedWorker) {
          if ('model' in options || 'effort' in options)
            violate('Fixed-worker trial forbids model/effort overrides');
          if (options.agentType !== undefined && !(start.agentPolicy.agentTypes ?? ['general-purpose']).includes(options.agentType))
            violate('Undeclared agentType in fixed-worker trial');
          if (options.isolation === 'remote') violate('Remote isolation is not in the benchmark contract');
        }
        // Unknown native options are ignored, but never silently discard a
        // permission-narrowing option that this backend cannot enforce.
        if (options.bashCommandClamp !== undefined)
          throw new Error('Configured backend cannot enforce agent option: bashCommandClamp');
        if (options.stallMs !== undefined)
          throw new Error('Configured backend does not support stallMs or automatic stalled-agent restarts');
        if (options.disallowedTools !== undefined)
          throw new Error('agent option disallowedTools is not supported');
        if (options.schema === null) delete options.schema;
        for (const key of ['label','phase','model','agentType']) if (options[key] !== undefined && typeof options[key] !== 'string')
          throw new TypeError(`${key} must be a string`);
        if (options.effort !== undefined && !['low','medium','high','xhigh','max'].includes(options.effort))
          throw new Error('Invalid agent effort');
        if (options.isolation !== undefined && !['worktree','remote'].includes(options.isolation))
          throw new Error('Invalid agent isolation');
        if (options.phase === undefined && currentPhase !== undefined) options.phase = currentPhase;
        const check = options.schema === undefined ? null : compileSchema(options.schema);
        const index = calls++;
        if (calls > MAX_AGENT_CALLS) throw new Error('Agent call limit 1000 exceeded');
        const id = `agent-${String(index + 1).padStart(4, '0')}`;
        const input = {prompt, options};
        const cached = replay[index];
        // Once one call differs/fails, the entire suffix runs again in start order.
        if (replayValid && cached?.status === 'completed' && cached.result !== null &&
            stable(agentIdentity(cached.input)) === stable(agentIdentity(input))) {
          journal[index] = {input, status: 'completed', result: clone(cached.result)};
          emit({type: 'agent_cached', id, parent});
          if (Number.isInteger(cached.settlementOrder) && Number.isInteger(cached.settledAfter)) {
            return await new Promise(resolve => {
              waitingReplay.set(index, resolve);
              scheduleReplay();
            });
          }
          // Old journals lack scheduling evidence; retain legacy prefix replay.
          settled(index);
          return clone(cached.result);
        }
        replayValid = false;
        journal[index] = {input, status: 'running'}; checkpoint(index);
        try {
          const result = await limit(async () => {
            if (remaining() <= 0) throw new Error('Workflow token budget exceeded');
            emit({type: 'agent_started', id, parent, options});
            // Schema retries belong to the SAME worker context, not repeated agent() calls.
            const response = await requestAgent({type: 'agent', id, prompt, options, parent,
              tokenBudgetRemaining: Number.isFinite(remaining()) ? remaining() : null});
            const envelope = response && response.__workflowAgentResponse === true;
            const value = envelope ? response.result : response;
            if (envelope) spent = Number.isFinite(response.totalSpent)
              ? Math.max(spent, response.totalSpent) : spent + Math.max(0, Number(response.outputTokens) || 0);
            if (value !== null) {
              if (check) { const error = check(value); if (error) throw new Error(`Agent ${id} schema mismatch: ${error}`); }
              else if (typeof value !== 'string') throw new Error(`Agent ${id} without schema must return text or null`);
            }
            return value;
          });
          journal[index] = {input, status: result === null ? 'failed' : 'completed', result: clone(result)};
          settled(index);
          return result;
        } catch (error) {
          journal[index] = {input, status: 'failed', error: String(error.message ?? error)};
          settled(index); throw error;
        }
      })();
      outstanding.add(work);
      const finished = () => { outstanding.delete(work); scheduleReplay(); };
      work.then(finished, finished);
      return work;
    };
    function batch(items, name) {
      if (!Array.isArray(items)) throw new TypeError(`${name} requires an array`);
      if (items.length > MAX_BATCH_SIZE) throw new Error(`${name} accepts at most ${MAX_BATCH_SIZE} items`);
    }
    const settle = async (fn, index, name) => {
      try { return await fn(); }
      catch (error) { emit({type: 'item_error', operation: name, index, error: String(error.message ?? error)}); return null; }
    };
    const parallel = async thunks => {
      batch(thunks, 'parallel');
      if (thunks.some(f => typeof f !== 'function')) throw new TypeError('parallel requires functions, not promises');
      return Promise.all(thunks.map((fn, i) => settle(fn, i, 'parallel')));
    };
    const pipeline = async (items, ...stages) => {
      batch(items, 'pipeline');
      if (!items.length) return [];
      if (stages.some(f => typeof f !== 'function')) throw new TypeError('pipeline stages must be functions');
      return Promise.all(items.map((original, i) => settle(async () => {
        let value = await original;
        for (const stage of stages) { if (value === null) break; value = await stage(value, original, i); }
        return value;
      }, i, 'pipeline')));
    };
    const phase = title => {
      title = hookString(title);
      currentPhase = title; emit({type: 'phase', name: title, parent});
    };
    const workflow = async (ref, childArgs) => {
      if (depth) throw new Error('Workflow nesting is limited to one level');
      const key = typeof ref === 'string' ? ref : ref?.scriptPath;
      if (start.agentPolicy?.frozen && !Object.hasOwn(start.workflows ?? {}, key))
        violate('Frozen trial cannot load an unregistered or mutable child workflow');
      let child = start.workflows?.[key];
      if (child === undefined && resolveWorkflow) {
        sourceLoads++;
        try { child = await resolveWorkflow(ref); }
        finally { sourceLoads--; scheduleReplay(); }
      }
      if (typeof child !== 'string') throw new Error(`Unknown or unreadable workflow: ${key}`);
      return run(child, clone(childArgs), depth + 1, key);
    };
    const ast = parseWorkflow(script), first = ast.body[0];
    const source = script.slice(0, first.start) + ' '.repeat(first.declaration.start-first.start) + script.slice(first.declaration.start);
    const context = vm.createContext({agent, parallel, pipeline, phase, workflow,
      log: message => emit({type: 'log', message: hookString(message), parent}), args: clone(args),
      budget: Object.freeze({total, spent: observedSpent, remaining})}, {codeGeneration: {strings: false, wasm: false}});
    // Patch the context's own built-ins, never the host's. Deterministic dates remain usable.
    new vm.Script(`{
      const NativeDate = Date;
      const forbidden = () => { throw new Error('Nondeterministic clock/randomness is unavailable in workflows'); };
      NativeDate.now = forbidden;
      globalThis.Date = new Proxy(NativeDate, {
        apply: forbidden,
        construct(target, args) { if (!args.length) return forbidden(); return Reflect.construct(target, args); },
        get(target, key) { return key === 'now' ? forbidden : Reflect.get(target, key); }
      });
      NativeDate.prototype.constructor = globalThis.Date;
      Object.freeze(NativeDate);
      Math.random = forbidden;
    }`).runInContext(context);
    return await new vm.Script(`(async () => {\n${source}\n})()`, {filename: 'workflow.js'})
      .runInContext(context, {timeout: 30000});
  }
  let result;
  try { result = await run(start.script, start.args); }
  catch (error) {
    // A token target blocks new dispatch; it does not cancel existing work.
    // The external hard deadline still bounds this drain.
    if (/token budget exceeded/i.test(String(error.message ?? error)))
      await Promise.allSettled([...outstanding]);
    throw error;
  }
  if (policyViolations.length) throw new Error('Benchmark policy violation: ' + policyViolations[0]);
  // Native returns the script value even when it launches unawaited agents.
  // The host owns cancellation of work left active when the run ends.
  return {result: clone(result) ?? null, stats: {agent_calls: calls, output_tokens: spent}, calls: journal};
}

async function main() {
  const input = readline.createInterface({input: process.stdin, crlfDelay: Infinity});
  const pending = new Map();
  let started = false, finished = false, sourceRequests = 0, budget;
  // Node normally makes pipes nonblocking; restore blocking mode for writeSync.
  process.stdout._handle?.setBlocking?.(true);
  // Docker stdout is a pipe: synchronous bounded writes exert backpressure on the host reader.
  const emit = message => {
    const buffer = Buffer.from(`${JSON.stringify(message)}\n`);
    let offset = 0;
    while (offset < buffer.length) offset += writeSync(1, buffer, offset, buffer.length-offset);
  };
  const finish = (message, code) => {
    if (finished) return;
    finished = true; emit(message); input.close();
    process.stdout.write('', () => process.exit(code));
  };
  input.on('line', line => {
    if (finished) return;
    let message;
    try { message = JSON.parse(line); }
    catch { finish({type:'error',error:'Invalid JSON input'},1); return; }
    if (!started) {
      started = true;
      if (message.type !== 'start') { finish({type:'error',error:'First message must have type=start'},1); return; }
      budget = message.budget ??= {};
      executeWorkflow(message, request => new Promise((resolve, reject) => {
        pending.set(request.id,{resolve,reject}); emit(request);
      }), emit, ref => new Promise((resolve, reject) => {
        const id = `source-${++sourceRequests}`;
        pending.set(id, {resolve, reject}); emit({type:'workflow_source',id,ref});
      })).then(value => finish({type:'result',...value},0), error => finish({type:'error',error:String(error.message ?? error)},1));
      return;
    }
    if (message.type === 'budget_update') {
      budget.externalSpent = Math.max(budget.externalSpent ?? 0, Number(message.spent) || 0);
      return;
    }
    const response = pending.get(message.id);
    if (!response) { finish({type:'error',error:`Unknown/duplicate response id: ${message.id}`},1); return; }
    pending.delete(message.id);
    if (Object.hasOwn(message,'error')) response.reject(new Error(String(message.error)));
    else if (Object.hasOwn(message,'result') && message.id.startsWith('source-')) response.resolve(message.result);
    else if (Object.hasOwn(message,'result')) response.resolve({__workflowAgentResponse:true,
      result:message.result,outputTokens:message.outputTokens,totalSpent:message.totalSpent});
    else response.reject(new Error('Agent response requires result or error'));
  });
  input.on('close', () => { if (!finished) finish({type:'error',error:'Host input closed before workflow completed'},1); });
}
if (process.argv[1] === fileURLToPath(import.meta.url)) await main();
