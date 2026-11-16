"""TLS handshake in request threads, so a stalled client cannot block accept()."""
from http.server import ThreadingHTTPServer
import ssl


def server_class(context, *, handshake_timeout=10, request_timeout=7260, observer=None):
    class ThreadedTLSServer(ThreadingHTTPServer):
        daemon_threads = True
        request_queue_size = 128

        def process_request_thread(self, request, client_address):
            wrapped = None
            try:
                request.settimeout(handshake_timeout)
                wrapped = context.wrap_socket(request, server_side=True)
                wrapped.settimeout(request_timeout)
                super().process_request_thread(wrapped, client_address)
            except (OSError, ssl.SSLError) as error:
                if observer:
                    observer(kind='client_tls_error', error_type=type(error).__name__)
            finally:
                if wrapped is not None:
                    wrapped.close()
                request.close()
    return ThreadedTLSServer
