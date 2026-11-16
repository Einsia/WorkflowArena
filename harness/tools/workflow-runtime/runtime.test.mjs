import test from 'node:test';
import assert from 'node:assert/strict';
import {executeWorkflow, concurrencyLimit} from './runtime.mjs';
const meta = `export const meta = {name:'example',description:'Example'};\n`;
const run = (body, worker=async()=> 'ok', extra={}) => executeWorkflow({script:meta+body,...extra},worker);
const json = value => JSON.parse(JSON.stringify(value));

test('unlimited dispatch exceeds numeric ceiling without queuing ready agents',async()=>{
  assert.equal(concurrencyLimit('unlimited'),'unlimited');
  const n=300; let started=0, release;
  const gate=new Promise(r=>release=r);
  const timer=setTimeout(()=>release(),3000);
  try {
    const result=await run(`return await parallel(Array.from({length:300},(_,i)=>()=>agent(String(i))));`,async()=>{
      started++; if(started===n)release(); await gate; return String(started);
    },{maxConcurrency:'unlimited'});
    assert.equal(result.result.length,n);
    assert.ok(result.result.every(x=>x===String(n)));
  } finally {clearTimeout(timer);}
});

test('optional args, schemas, labels, phases and arbitrary final results', async()=> {
  assert.equal((await run(`return typeof args;`)).result,'undefined');
  for (const args of [null, false, 0, 'text', ['a'], {x:1}])
    assert.deepEqual((await run(`return args;`,undefined,{args})).result,args);
  assert.equal((await run(`return await agent('Inspect');`)).result,'ok');
  assert.deepEqual((await run(`return [];`)).result,[]);
});
test('parallel is a barrier and retains failures at original indices',async()=>{
  let active=0,peak=0;
  const output=await run(`return await parallel([() => agent('a'), () => {throw Error('bad')}, () => agent('b')]);`,
    async({prompt})=>{peak=Math.max(peak,++active);await new Promise(r=>setTimeout(r,5));active--;return prompt;},{maxConcurrency:16});
  assert.deepEqual(output.result,['a',null,'b']);assert.equal(peak,2);
  await assert.rejects(run(`return await parallel([1]);`),/functions/);
});
test('pipeline callback gets prior result, original item, index; null short circuits',async()=>{
  let finishSlow;
  const started=[];
  const output=await run(`return await pipeline(['slow','fast','bad'],
    (value, original, index) => agent(value + ':' + original + ':' + index),
    (value, original, index) => agent('next:' + value + ':' + original + ':' + index));`,async({prompt})=>{
      started.push(prompt);
      if(prompt.startsWith('bad'))return null;
      if(prompt.startsWith('slow'))await new Promise(r=>{finishSlow=r;});
      if(prompt.startsWith('next:fast'))finishSlow();
      return prompt;
    },{maxConcurrency:16});
  assert.deepEqual(output.result,['next:slow:slow:0:slow:0','next:fast:fast:1:fast:1',null]);
  assert.ok(started.indexOf('next:fast:fast:1:fast:1')<started.indexOf('next:slow:slow:0:slow:0'));
  assert.deepEqual((await run(`return await pipeline([1,2], x => {if(x===1)throw Error('bad');return x;}, x=>x*2);`)).result,[null,4]);
});
test('phase groups do not constrain permissions and explicit phase wins',async()=>{
  const phases=[];
  await run(`phase('Custom'); await agent('a'); await agent('b',{phase:'Other'});`,async e=>{phases.push(e.options.phase);return 'ok';});
  assert.deepEqual(phases,['Custom','Other']);
});
test('schema contradiction is checked before model dispatch and dynamic schemas work',async()=>{
  let calls=0;
  await assert.rejects(run(`return await agent('x',{schema:{type:'object',required:['x'],additionalProperties:false}});`,async()=>{calls++;return {};}),/forbidden property/);
  assert.equal(calls,0);
  assert.deepEqual((await run(`return await agent('x',{schema:args});`,async()=>({x:1}),{args:{type:'object',properties:{x:{type:'number'}},required:['x']}})).result,{x:1});
  await assert.rejects(run(`return await agent('x',{schema:{type:'object'}});`,async()=> 'wrong'),/schema mismatch/);
  assert.equal((await run(`return await agent('x',{schema:{type:'object'}});`,async()=>null)).result,null);
});
test('no 32-call cap; agent queue allows more than four concurrent writers',async()=>{
  let active=0,peak=0;
  const output=await run(`return (await pipeline(Array.from({length:40},(_,i)=>i), i=>agent('write '+i))).length;`,async()=>{
    peak=Math.max(peak,++active);await new Promise(r=>setTimeout(r,2));active--;return 'wrote';},{maxConcurrency:8});
  assert.equal(output.result,40);assert.equal(peak,8);
  await assert.rejects(run(`for(let i=0;i<1001;i++)await agent('x');`),/1000/);
  for(const api of ['parallel','pipeline'])await assert.rejects(run(`return await ${api}(Array(4097).fill(()=>null));`),/4096/);
});
test('date and randomness are disabled but deterministic Date, Set, Promise and loops work',async()=>{
  for(const expr of ['Date.now()','Math.random()','new Date()','Date()','new Date(0).constructor.now()',
                    "Object.getOwnPropertyDescriptor(Date,'now').value()"])
    await assert.rejects(run(`return ${expr};`),/Nondeterministic/);
  assert.equal((await run(`let i=0;while(i<2)i++;return new Date(0).toISOString();`)).result,'1970-01-01T00:00:00.000Z');
  assert.equal((await run(`return typeof process + ':' + typeof fetch + ':' + typeof require;`)).result,'undefined:undefined:undefined');
});
test('native permissive hooks, empty pipelines, and unawaited calls retain script result',async()=>{
  assert.equal((await run(`return await agent(42, null);`,async e=>e.prompt)).result,'42');
  assert.equal((await run(`return await agent('x',{schema:null,extra:true});`)).result,'ok');
  assert.deepEqual((await run(`return await pipeline([],42);`)).result,[]);
  assert.equal((await run(`agent('x');return 'early';`)).result,'early');
  await assert.rejects(run(`return await agent('x',{disallowedTools:['Bash']});`),/not supported/);
});
test('resume replays successful prefix in start order, invalidates suffix after changed or null call',async()=>{
  const first=await run(`return await parallel(['a','b','c'].map(x=>()=>agent(x)));`,async({prompt})=>prompt==='b'?null:prompt);
  const dispatched=[];
  const second=await run(`return await parallel(['a','b','c'].map(x=>()=>agent(x)));`,async({prompt})=>{dispatched.push(prompt);return prompt;},{resume:first});
  assert.deepEqual(dispatched,['b','c']);assert.deepEqual(second.result,['a','b','c']);
  dispatched.length=0;
  await run(`return await parallel(['a','changed','c'].map(x=>()=>agent(x)));`,async({prompt})=>{dispatched.push(prompt);return prompt;},{resume:second});
  assert.deepEqual(dispatched,['changed','c']);
});
test('unchanged concurrent multistage runs replay without repeating side effects', async () => {
  for (const body of [
    `return await pipeline(['A','B'], (_, x)=>agent('first:'+x), (_, x)=>agent('second:'+x));`,
    `return await parallel(['A','B'].map(x=>async()=>{await agent('first:'+x);return agent('second:'+x);}));`,
    `return await Promise.all(['A','B'].map(async x=>{await agent('first:'+x);return agent('second:'+x);}));`,
  ]) {
    const dispatched=[];
    const first=await run(body, async ({prompt})=>{
      dispatched.push(prompt);
      if (prompt==='first:A') await new Promise(r=>setTimeout(r,20));
      return prompt;
    });
    assert.deepEqual(dispatched,['first:A','first:B','second:B','second:A']);
    for (let i=0, checkpoint=first; i<2; i++) {
      dispatched.length=0;
      checkpoint=await run(body, async ({prompt})=>{dispatched.push(prompt);return prompt;},{resume:checkpoint});
      assert.deepEqual(dispatched,[]);
      assert.deepEqual(checkpoint.result,first.result);
    }
  }
});
test('replay releases simultaneous completions together and handles edited dependencies', async () => {
  const body=`return await pipeline(['A','B'], (_,x)=>agent('first:'+x), (_,x)=>agent('second:'+x));`;
  const first=await run(body,async ({prompt})=>prompt);
  const dispatched=[];
  await run(body,async ({prompt})=>{dispatched.push(prompt);return prompt;},{resume:first});
  assert.deepEqual(dispatched,[]);
  const edited=await run(`await agent('first:A');return await agent('changed');`,
    async ({prompt})=>{dispatched.push(prompt);return prompt;},{resume:first});
  assert.equal(edited.result,'changed');
  assert.deepEqual(dispatched,['changed']);
});
test('multistage replay invalidates only the suffix after a changed call', async () => {
  const body=`return await pipeline(['A','B'], (_,x)=>agent('first:'+x), (_,x)=>agent(args+x));`;
  const first=await run(body,async ({prompt})=>{
    if(prompt==='first:A')await new Promise(r=>setTimeout(r,20));
    return prompt;
  },{args:'second:'});
  const dispatched=[];
  await run(body,async ({prompt})=>{dispatched.push(prompt);return prompt;},{args:'changed:',resume:first});
  assert.deepEqual(dispatched,['changed:B','changed:A']);
});
test('historical checkpoints remain readable and unsupported stall controls fail explicitly', async () => {
  const old={calls:[{input:{prompt:'a',options:{}},status:'completed',result:'saved'}]};
  const result=await run(`return await agent('a');`,async()=>{throw Error('must reuse');},{resume:old});
  assert.equal(result.result,'saved');
  await assert.rejects(run(`return await agent('a',{stallMs:1000});`),/does not support stallMs/);
});
test('nested workflows share calls, concurrency and budget, with independent args',async()=>{
  const output=await run(`return await workflow('child',[1,2]);`,async()=>({__workflowAgentResponse:true,result:'ok',outputTokens:3}),
    {budget:{total:10},workflows:{child:meta+`return await pipeline(args, x=>agent(String(x)));`}});
  assert.deepEqual(output.result,['ok','ok']);assert.equal(output.stats.agent_calls,2);assert.equal(output.stats.output_tokens,6);
  await assert.rejects(run(`return await workflow('child');`,undefined,{workflows:{child:meta+`return await workflow('child');`}}),/one level/);
  await assert.rejects(run(`await agent('a');return await agent('b');`,async()=>({__workflowAgentResponse:true,result:'ok',outputTokens:5}),{budget:{total:5}}),/budget/);
});
test('all documented worker options reach adapter unchanged',async()=>{
  let options;
  await run(`return await agent('x',args);`,async e=>{options=e.options;return 'ok';},{args:{model:'deepseek',effort:'low',isolation:'worktree',agentType:'reviewer'}});
  assert.deepEqual(json(options),{model:'deepseek',effort:'low',isolation:'worktree',agentType:'reviewer'});
  for(const value of [0,257,1.5,'bad'])assert.throws(()=>concurrencyLimit(value));
  assert.equal(concurrencyLimit('256'),256);
});
test('child scriptPath is resolved by the host without granting script filesystem access',async()=>{
  const refs=[];
  const result=await executeWorkflow({script:meta+`return await workflow({scriptPath:'child.js'},'input');`},async()=> 'ok',()=>{},async ref=>{
    refs.push(json(ref));return meta+`return args;`;
  });
  assert.equal(result.result,'input');assert.deepEqual(refs,[{scriptPath:'child.js'}]);
});

test('incremental checkpoints scale linearly with call count and preserve journal updates', async () => {
  async function measure(n) {
    const checkpoints=[];
    const result=await executeWorkflow({script:"export const meta={name:'scale',description:'scale'}; return await parallel(Array.from({length:args.n},(_,i)=>()=>agent(args.prompt+i)));",
      args:{n,prompt:'x'.repeat(2048)},maxConcurrency:16},async()=> 'ok',event=>{
        if(event.type==='checkpoint')checkpoints.push(event);
      });
    const recovered=[];
    for(const event of checkpoints) {
      assert.equal(event.version,2);assert.equal(event.calls,undefined);
      recovered[event.index]=event.call;
    }
    assert.deepEqual(recovered,result.calls);
    return checkpoints.reduce((n,event)=>n+Buffer.byteLength(JSON.stringify(event)),0);
  }
  const small=await measure(25),large=await measure(100);
  assert.ok(large/small<4.1,`${large}/${small} should grow linearly`);
});

test('external trial spend is shared without adding the same worker tokens twice',async()=>{
  const start={script:'export const meta={name:"budget",description:"budget"}; await agent("a"); return [budget.spent(),budget.remaining()];',
    budget:{total:100,spent:10}};
  const result=await executeWorkflow(start,async()=>{
    start.budget.externalSpent=30;
    return {__workflowAgentResponse:true,result:'ok',outputTokens:5,totalSpent:30};
  });
  assert.deepEqual(result.result,[30,70]);
});


test('budget rejection drains already-running agents before returning', async()=>{
  let finished=false;
  const start={script:meta+`const slow=agent('slow'); await agent('fast'); await agent('late'); return slow;`,
    budget:{total:5},maxConcurrency:2};
  await assert.rejects(executeWorkflow(start,async request=>{
    if(request.prompt==='slow') {await new Promise(r=>setTimeout(r,40));finished=true;}
    return {__workflowAgentResponse:true,result:'ok',outputTokens:5};
  }),/budget exceeded/);
  assert.equal(finished,true);
});
