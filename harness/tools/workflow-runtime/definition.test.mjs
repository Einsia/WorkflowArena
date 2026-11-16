import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {executeWorkflow} from './runtime.mjs';

const definition = readFileSync(new URL('../../prompts/workflow-definition.md', import.meta.url), 'utf8');
const examples = [...definition.matchAll(/```js\n([\s\S]*?)\n```/g)].map(match => match[1]);
const passed = {passed:true, issues:[]};
const failed = {passed:false, issues:['Required output is missing']};

test('definition fan-out example preserves item identity and missing results', async () => {
  assert.equal(examples.length, 4);
  const result = await executeWorkflow({script:examples[0], args:{items:['a', 'b']},
    agentPolicy:{fixedWorker:true}}, async ({options}) => options.label === 'item-0' ? 'output-a' : null);
  assert.deepEqual(result.result, [
    {item:'a', result:'output-a', missing:false},
    {item:'b', result:null, missing:true},
  ]);
});

test('definition example handles verification, conditional repair and unresolved results', async () => {
  assert.equal(examples.length, 4);
  for (const [name, responses, expected] of [
    ['already correct', ['implemented', passed], 'verified'],
    ['repair succeeds', ['implemented', failed, 'repaired', passed], 'verified'],
    ['repair limit reached', ['implemented', failed, 'attempted', failed], 'unresolved'],
    ['implementation fails', [null], 'unresolved'],
    ['review fails', ['implemented', null], 'unresolved'],
    ['repair fails', ['implemented', failed, null], 'unresolved'],
  ]) {
    let calls = 0;
    const result = await executeWorkflow({script:examples[1], args:{maxRepairs:1},
      agentPolicy:{fixedWorker:true}}, async () => {
      assert.ok(calls < responses.length, `${name}: unexpected extra call`);
      return responses[calls++];
    });
    assert.equal(result.result.status, expected, name);
    assert.equal(calls, responses.length, name);
  }
});

test('definition inspect-then-choose example branches on findings and reports missing results', async () => {
  const findings = (files, complex) => ({files, complex});
  const run = (responder) => executeWorkflow({script:examples[2], agentPolicy:{fixedWorker:true}}, responder);
  const simple = await run(async ({options}) => options.schema ? findings(['a'], false) : 'ok');
  assert.equal(simple.result.status, 'done');
  const complete = await run(async ({options}) => options.schema ? findings(['a', 'b'], true) : 'ok');
  assert.deepEqual(complete.result, {status:'done', missing:[]});
  const partial = await run(async ({options}) => options.schema ? findings(['a', 'b'], true) : options.label === 'b' ? null : 'ok');
  assert.deepEqual(partial.result, {status:'partial', missing:['b']});
  const noInspection = await run(async () => null);
  assert.equal(noInspection.result.status, 'unresolved');
  const simpleFails = await run(async ({options}) => options.schema ? findings(['a'], false) : null);
  assert.equal(simpleFails.result.status, 'unresolved');
});

test('definition repeat-until-dry example stops when dry, on failure, or at the round limit', async () => {
  for (const [name, maxRounds, responses, expectedIssues, expectedCalls] of [
    ['dry round', 5, [{issues:['x']}, {issues:['y']}, {issues:[]}], ['x', 'y'], 3],
    ['round limit', 2, [{issues:['x']}, {issues:['y']}, {issues:['z']}], ['x', 'y'], 2],
    ['failed search', 5, [{issues:['x']}, null], ['x'], 2],
  ]) {
    let calls = 0;
    const result = await executeWorkflow({script:examples[3], args:{maxRounds}, agentPolicy:{fixedWorker:true}}, async () => {
      assert.ok(calls < responses.length, `${name}: unexpected extra call`);
      return responses[calls++];
    });
    assert.deepEqual(result.result.issues, expectedIssues, name);
    assert.equal(calls, expectedCalls, name);
  }
});
