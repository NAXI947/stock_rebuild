"""Bound synchronous HTTP handlers and join them before releasing application resources."""
from socketserver import ThreadingMixIn
from threading import BoundedSemaphore

from .manual_api import LocalServer


class BoundedHTTPServer(ThreadingMixIn, LocalServer):
    max_requests = 8
    request_queue_size = 16
    daemon_threads = False
    block_on_close = True

    def __init__(self, *args, **kwargs):
        self.request_slots = BoundedSemaphore(self.max_requests)
        super().__init__(*args, **kwargs)

    @staticmethod
    def send_busy(request):
        body = b'{"error":"HTTP_BUSY"}'
        try:
            request.settimeout(0.1)
            request.sendall(b"HTTP/1.0 503 Service Unavailable\r\nRetry-After: 2\r\n"
                            b"Cache-Control: no-store\r\nConnection: close\r\nContent-Type: application/json\r\n"
                            + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
        except OSError:
            pass

    def process_request(self, request, client_address):
        if not self.request_slots.acquire(blocking=False):
            try:
                self.send_busy(request)
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.request_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.request_slots.release()
