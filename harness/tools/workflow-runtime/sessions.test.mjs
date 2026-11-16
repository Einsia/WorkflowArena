import test from 'node:test';
import assert from 'node:assert/strict';
import {executeWorkflow} from './runtime.mjs';
const meta='export const meta={name:"sessions",description:"sessions"};';

test('sessions require explicit capability, validate keys, preserve normal result API',async()=>{
  let calls=[];
  const request=async e=>{calls.push(e);return 'done';};
  const script=meta+'await agent("first",{sessionKey:"solver"});return await agent("followup",{sessionKey:"solver"});';
  await assert.rejects(executeWorkflow({script},request),/not enabled/);
  assert.equal(calls.length,0);
  const start={script,agentPolicy:{workerSessions:true}};
  const result=await executeWorkflow(start,request);
  assert.equal(result.result,'done');assert.equal(result.stats.agent_calls,2);
  assert.deepEqual(calls.map(x=>x.options.sessionKey),['solver','solver']);
  await assert.rejects(executeWorkflow({...start,resume:{calls:result.calls}},request),/cannot replay/);
  for(const options of [{sessionKey:'../x'},{sessionKey:'solver',isolation:'worktree'}])
    await assert.rejects(executeWorkflow({...start,script:meta+`return await agent('x',${JSON.stringify(options)});`},request));
});
