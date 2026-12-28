"""Broadcast one in-flight authenticated tracking read to a bounded set of HTTP peers.

No finished response is cached here. Each new group runs the regular workspace
route against a fresh snapshot. Only the owner holds a GET slot and a worker.
"""
from select import select
from threading import Lock
from time import monotonic

ROUTES = frozenset((
    "/api/v2/workspace/restriction-impacts",
    "/api/v2/workspace/stock-penetration/rule-tracking",
    "/api/v2/workspace/stock-penetration/rule-tracking/export",
))


class TrackingBroadcast:
    MAX_FOLLOWERS = 3  # per workspace, across all query keys
    MAX_JOIN_AGE = 22
    SEND_SECONDS = 2

    def __init__(self, slots):
        self.slots = slots
        self.lock = Lock()
        self.groups = {}
        self.detached = set()
        self.followers = 0

    def begin(self, key, connection):
        with self.lock:
            if key not in self.groups:
                if not self.slots.acquire(blocking=False):
                    return "busy"
                self.groups[key] = (monotonic(), [])
                return "owner"
            started, peers = self.groups[key]
            if self.followers >= self.MAX_FOLLOWERS or monotonic() - started >= self.MAX_JOIN_AGE:
                return "busy"
            # Transfer ownership before the request handler can close this socket.
            peers.append(connection)
            self.detached.add(connection)
            self.followers += 1
            return "joined"

    def handed_off(self, connection):
        with self.lock:
            if connection not in self.detached:
                return False
            self.detached.remove(connection)
            return True

    def finish(self, key, owner, response, close_peer):
        with self.lock:
            _, peers = self.groups.pop(key)
        try:
            if response:
                self._send([owner, *peers], response)
        finally:
            try:
                for peer in peers:
                    close_peer(peer)
            finally:
                with self.lock:
                    self.followers -= len(peers)
                self.slots.release()

    @classmethod
    def _send(cls, sockets, response):
        # One writer, one immutable WSGI response, one deadline for all peers.
        # Slow clients cannot block the other recipients or hold the owner indefinitely.
        deadline = monotonic() + cls.SEND_SECONDS
        pending = {}
        for peer in sockets:
            try:
                peer.setblocking(False)
                pending[peer] = response
            except OSError:
                continue
        while pending:
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            _, ready, _ = select([], list(pending), [], remaining)
            for peer in ready:
                try:
                    sent = peer.send(pending[peer])
                except BlockingIOError:
                    continue
                except OSError:
                    sent = 0
                if sent and sent < len(pending[peer]):
                    pending[peer] = pending[peer][sent:]
                else:
                    del pending[peer]
