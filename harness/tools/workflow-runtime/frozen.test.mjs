import test from 'node:test';
import assert from 'node:assert/strict';
import {executeWorkflow} from './runtime.mjs';
const meta="export const meta={name:'frozen',description:'test'};";
const run=(script,worker=async()=> 'ok',options={})=>executeWorkflow({script:meta+script,...options},worker);

test('label/phase-only edits replay results, behavioral edits restart suffix',async()=>{
  let requests=0;
  const worker=async()=>{requests++;return 'ok';};
  const first=await run("phase('before'); return await agent('x',{label:'old'});",worker);
  const second=await run("phase('after'); return await agent('x',{label:'new'});",worker,{resume:first});
  assert.equal(requests,1);
  assert.equal(second.calls[0].input.options.label,'new');
  await run("return await agent('changed',{label:'new'});",worker,{resume:second});
  assert.equal(requests,2);
});

test('fixed-worker overrides cannot be hidden by catch or parallel null handling',async()=>{
  let calls=0;const worker=async()=>{calls++;return 'ok';};
  const options={agentPolicy:{fixedWorker:true,frozen:true}};
  for (const script of [
    "try {await agent('x',{model:'other'});} catch {} return 'done';",
    "return await parallel([()=>agent('x',{effort:'low'})]);",
    "return await pipeline([1],()=>agent('x',{agentType:'hidden-expert'}));",
    "try {await workflow({scriptPath:'unfrozen.js'});} catch {} return 'done';"
  ]) await assert.rejects(run(script,worker,options),/Benchmark policy violation/);
  assert.equal(calls,0);
});

test('frozen scripts retain result-driven branching and generation budget is shared',async()=>{
  const output=await run("let answer=await agent('inspect'); if(answer==='ok') return await agent('fix'); return answer;",
    async()=>({__workflowAgentResponse:true,result:'ok',outputTokens:2}),
    {agentPolicy:{fixedWorker:true,frozen:true},budget:{total:10,spent:5}});
  assert.equal(output.result,'ok');assert.equal(output.stats.output_tokens,9);
  let calls=0;
  await assert.rejects(run("return await agent('fix');",async()=>{calls++;return 'ok';},{budget:{total:5,spent:5}}),/budget/);
  assert.equal(calls,0);
});

test('concurrency limit one queues calls without rewriting script',async()=>{
  const script="return await parallel(['a','b','c'].map(x=>()=>agent(x)));";
  let active=0,peak=0;
  const worker=async({prompt})=>{peak=Math.max(peak,++active);await new Promise(r=>setTimeout(r,3));active--;return prompt;};
  const output=await run(script,worker,{maxConcurrency:1});
  assert.deepEqual(output.result,['a','b','c']);assert.equal(peak,1);
});
