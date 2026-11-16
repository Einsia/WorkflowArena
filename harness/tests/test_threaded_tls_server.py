from http.server import BaseHTTPRequestHandler
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from threaded_tls_server import server_class


class TLSTests(unittest.TestCase):
    def test_stalled_handshake_does_not_block_healthy_requests(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); cert=root/'cert.pem'; key=root/'key.pem'
            subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes',
                '-subj','/CN=localhost','-days','1','-keyout',str(key),'-out',str(cert)],
                check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);context.load_cert_chain(cert,key)
            class Handler(BaseHTTPRequestHandler):
                def log_message(self,*args): pass
                def do_GET(self):
                    self.send_response(200);self.end_headers();self.wfile.write(b'healthy')
            server=server_class(context,handshake_timeout=5)(('127.0.0.1',0),Handler)
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            stalled=socket.create_connection(server.server_address)
            try:
                # No ClientHello on stalled; a listener-level handshake would block here.
                with urllib.request.urlopen(f'https://127.0.0.1:{server.server_port}/health',
                        context=ssl._create_unverified_context(),timeout=1) as response:
                    self.assertEqual(response.read(),b'healthy')
            finally:
                stalled.close();server.shutdown();server.server_close();thread.join(timeout=2)


if __name__=='__main__':unittest.main()
