// The trusted relay exposes one host socket, no credentials or public network route.
import http from 'node:http';
const target = process.env.WFA_BROKER_SOCKET ? {socketPath:process.env.WFA_BROKER_SOCKET}
  : (() => { const url = new URL(process.env.WFA_BROKER_URL); return {hostname:url.hostname,port:url.port}; })();
const wireAPI = process.env.WFA_BROKER_WIRE_API ?? 'responses';
if (!['responses', 'messages'].includes(wireAPI)) throw new Error('Unsupported broker wire API');
const paths = wireAPI === 'messages' ? ['/v1/messages', '/v1/messages/count_tokens'] : ['/v1/responses'];
http.createServer((req, res) => {
  const pathname = new URL(req.url, 'http://workflowarena-broker').pathname;
  if (req.method !== 'POST' || !(paths.includes(pathname) ||
      (process.env.WFA_WORKFLOW_BRIDGE === '1' && /^\/mcp(?:\/[a-f0-9]{32})?$/.test(pathname)))) {
    res.writeHead(405); res.end(); return;
  }
  const upstream = http.request({...target,
    path:req.url,method:'POST',headers:{...req.headers,host:'workflowarena-broker'}}, reply => {
    res.writeHead(reply.statusCode,reply.headers);
    reply.pipe(res);
  });
  upstream.on('error',(error)=>{console.error('broker transport failed:', error?.code || error?.message || error); if(!res.headersSent)res.writeHead(502);res.end();});
  res.on('close',()=>upstream.destroy());
  req.pipe(upstream);
}).listen(8080,'0.0.0.0');
