import test from 'node:test';
import assert from 'node:assert/strict';
import {validate} from './validate.mjs';
const meta = `export const meta = {name:'example',description:'Example'};`;
test('official literal style, optional phases and options', () => {
  assert.equal(validate(meta + `return await agent('Inspect');`).valid,true);
  assert.equal(validate(meta.replace("description:'Example'", "description:'Example',phases:[{title:'Inspect',detail:'Read'},'Finish']") + `phase('Other'); return [];`).valid,true);
});
test('ordinary JS and dynamic options are not experiment policy violations', () => {
  const result=validate(meta+`let i=0; while(i++<2) { await agent('x',{model:args.model,schema:args.schema}); } return new Set();`);
  assert.equal(result.valid,true,JSON.stringify(result.errors));
});
test('rejects imports and nonliteral metadata without executing source', () => {
  for (const source of [meta+`return import('fs');`,meta.replace("'example'","args.name"),
    meta.replace("description:'Example'", "...args"),'import x from "fs";'+meta])
    assert.equal(validate(source).valid,false);
  assert.equal(validate(meta+`throw new Error('never evaluated');`).valid,true);
});
