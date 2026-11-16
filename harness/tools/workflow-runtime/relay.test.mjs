import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import readline from 'node:readline';

for (const wire of ['responses','messages']) {
  test(`relay preserves ${wire} paths and streams through a real HTTP connection`, async () => {
    let upstreamPath;
    let end;
    const upstream=http.createServer((req,res)=>{
      upstreamPath=req.url;
      req.resume();
      res.writeHead(200,{'Content-Type':'text/event-stream'});
      res.write('data: first\n\n');
      end=()=>res.end('data: last\n\n');
    }).listen(0,'127.0.0.1');
    await once(upstream,'listening');
    // Adapt only the listen address; execute the actual deployed relay module.
    const code=`import http from 'node:http';
      const listen=http.Server.prototype.listen;
      http.Server.prototype.listen=function(){return listen.call(this,0,'127.0.0.1',()=>console.log(this.address().port));};
      await import(${JSON.stringify(new URL('./relay.mjs',import.meta.url).href)});`;
    const child=spawn(process.execPath,['--input-type=module','-e',code],{
      env:{...process.env,WFA_BROKER_SOCKET:'',WFA_BROKER_WIRE_API:wire,
        WFA_BROKER_URL:`http://127.0.0.1:${upstream.address().port}`},stdio:['ignore','pipe','pipe']});
    const lines=readline.createInterface({input:child.stdout});
    try {
      const [port]=await once(lines,'line');
      const base=`http://127.0.0.1:${port}`;
      const allowed=wire==='responses'?['/v1/responses']:['/v1/messages','/v1/messages/count_tokens',
        '/v1/messages?beta=true','/v1/messages/count_tokens?beta=true'];
      for(const path of allowed) {
        const response=await fetch(base+path,{method:'POST',body:'{}',signal:AbortSignal.timeout(3000)});
        assert.equal(response.status,200);
        const reader=response.body.getReader();
        const first=await reader.read();
        assert.equal(new TextDecoder().decode(first.value),'data: first\n\n');
        assert.equal(upstreamPath,path);
        end();
        assert.equal(new TextDecoder().decode((await reader.read()).value),'data: last\n\n');
        assert.equal((await reader.read()).done,true);
      }
      const forbidden=wire==='responses'?'/v1/messages':'/v1/responses';
      assert.equal((await fetch(base+forbidden,{method:'POST',body:'{}'})).status,405);
      assert.equal((await fetch(base+forbidden+'?beta=true',{method:'POST',body:'{}'})).status,405);
    } finally {
      child.kill();await once(child,'exit');lines.close();
      upstream.closeAllConnections();await new Promise(resolve=>upstream.close(resolve));
    }
  });
}

for (const enabled of [false,true]) {
  test(`MCP bridge is ${enabled?'reachable on main':'blocked on worker'} relay`, async()=>{
    const upstream=http.createServer((req,res)=>{req.resume();res.end('fixture');}).listen(0,'127.0.0.1');
    await once(upstream,'listening');
    const code=`import http from 'node:http';const listen=http.Server.prototype.listen;
      http.Server.prototype.listen=function(){return listen.call(this,0,'127.0.0.1',()=>console.log(this.address().port));};
      await import(${JSON.stringify(new URL('./relay.mjs',import.meta.url).href)});`;
    const child=spawn(process.execPath,['--input-type=module','-e',code],{env:{...process.env,
      WFA_BROKER_SOCKET:'',WFA_BROKER_WIRE_API:'responses',WFA_WORKFLOW_BRIDGE:enabled?'1':'',
      WFA_BROKER_URL:`http://127.0.0.1:${upstream.address().port}`},stdio:['ignore','pipe','pipe']});
    const lines=readline.createInterface({input:child.stdout});
    try {
      const [port]=await once(lines,'line');
      const response=await fetch(`http://127.0.0.1:${port}/mcp`,{method:'POST',body:'{}'});
      assert.equal(response.status,enabled?200:405);
      assert.equal((await fetch(`http://127.0.0.1:${port}/mcp/${'a'.repeat(32)}`,{method:'POST',body:'{}'})).status,enabled?200:405);
      assert.equal((await fetch(`http://127.0.0.1:${port}/mcp/private`,{method:'POST',body:'{}'})).status,405);
    }finally{child.kill();await once(child,'exit');lines.close();upstream.closeAllConnections();await new Promise(r=>upstream.close(r));}
  });
}
