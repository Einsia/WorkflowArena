// Adapter half of the shared, deterministic native conformance fixtures.
import fs from 'node:fs';
import {executeWorkflow} from './runtime.mjs';
const fixture = JSON.parse(fs.readFileSync(0, 'utf8'));
const meta = "export const meta={name:'conformance',description:'Local conformance probe'};\n";
const events = [];
let workerRequests = 0;
try {
  const start = {script: fixture.script ?? meta + fixture.body,
    workflows: Object.fromEntries(Object.entries(fixture.children ?? {}).flatMap(([name,body])=>
      [[name,meta+body],[`.claude/workflows/${name}.js`,meta+body]])),
    ...('args' in fixture ? {args: fixture.args} : {})};
  const worker = async ({prompt, options}) => {
    workerRequests++;
    const value = prompt.match(/WFA_REPLY_([A-Za-z0-9_]+)/)?.[1] ?? 'ok';
    if (value === 'SLOW') await new Promise(r => setTimeout(r, 150));
    return options.schema ? {value} : value;
  };
  let output = await executeWorkflow(start, worker, event => events.push(event));
  if (fixture.resume_body) output = await executeWorkflow({...start, script: meta + fixture.resume_body, resume: output},
    worker, event => events.push(event));
  console.log(JSON.stringify({status:'completed', result: output.result,
    worker_requests: workerRequests,
    agents: output.stats.agent_calls, logs: events.filter(e=>e.type==='log').map(e=>e.message)}));
} catch (error) {
  console.log(JSON.stringify({status:'failed', error: String(error.message ?? error)}));
}
