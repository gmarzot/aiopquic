"""Several picoquic contexts (workers) serving one port."""
import asyncio
import ctypes
import logging
import os
import socket
import struct
import sys

from aiopquic._binding._transport import _bind_addresses, _ipv6_bind_error

_log = logging.getLogger("aiopquic")

_SO_ATTACH_REUSEPORT_CBPF = 51
_BIND_TIMEOUT = 5.0


def worker_count(workers: int, port: int) -> int:
    """Validated worker count: more than one needs Linux and a fixed port."""
    if workers < 1:
        raise ValueError("workers must be at least 1")
    if workers > 1 and not sys.platform.startswith("linux"):
        _log.warning("workers=%d needs Linux SO_REUSEPORT load balancing; "
                     "using 1", workers)
        return 1
    if workers > 1 and port == 0:
        raise ValueError("workers > 1 needs a fixed port")
    return workers


class _SockFilter(ctypes.Structure):
    _fields_ = [("code", ctypes.c_uint16), ("jt", ctypes.c_uint8),
                ("jf", ctypes.c_uint8), ("k", ctypes.c_uint32)]


class _SockFprog(ctypes.Structure):
    _fields_ = [("len", ctypes.c_uint16),
                ("filter", ctypes.POINTER(_SockFilter))]


def _steering_filter(workers: int, key: tuple) -> list:
    """Classic BPF over a UDP payload: the socket to deliver it to.

    A short header starts with its 8-byte connection ID at offset 1; its hash
    is aiopquic_cid_worker() of cid_steer.h. A long header returns a number no
    socket has, which leaves the choice to the kernel's address hash: the
    client picks the first ID, and a handshake keeps its address.
    """
    return [
        (0x30, 0, 0, 0),            # A = payload[0]
        (0x45, 0, 1, 0x80),         # long header?
        (0x06, 0, 0, 0xffffffff),   # return no socket
        (0x20, 0, 0, 1),            # A = ID bytes 0-3
        (0xa4, 0, 0, key[0]),       # A ^= key[0]
        (0x24, 0, 0, key[1]),       # A *= key[1]
        (0x07, 0, 0, 0),            # X = A
        (0x20, 0, 0, 5),            # A = ID bytes 4-7
        (0xac, 0, 0, 0),            # A ^= X
        (0x24, 0, 0, key[2]),       # A *= key[2]
        (0x07, 0, 0, 0),            # X = A
        (0x74, 0, 0, 16),           # A >>= 16
        (0xac, 0, 0, 0),            # A ^= X
        (0x94, 0, 0, workers),      # A %= workers
        (0x16, 0, 0, 0),            # return A
    ]


def _attach_filter(family: int, address: tuple, program: list) -> None:
    """Attach `program` to the SO_REUSEPORT group bound to `address`."""
    code = (_SockFilter * len(program))(*program)
    fprog = _SockFprog(len(program), code)
    # Any member sets the group's filter. This one joins last, so its leaving
    # renumbers none of the workers' sockets.
    with socket.socket(family, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        if family == socket.AF_INET6:
            s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        s.bind(address)
        s.setsockopt(socket.SOL_SOCKET, _SO_ATTACH_REUSEPORT_CBPF, bytes(fprog))


class SharedPort:
    """The port `workers` picoquic contexts share.

    The kernel gives a new connection to a worker by address hash. After that
    a socket filter delivers by connection ID, so the connection stays on its
    worker when the client's address changes. Without the filter it may reach
    another worker, whose stateless reset closes it.

    Start the workers in order: start(**start_args(i)), then await bound();
    steer() once all are up. With one worker all three do nothing.
    """

    def __init__(self, workers: int, host, port: int, ip_family=None):
        self._workers = workers
        self._bind = host, port, -1 if ip_family is None else ip_family
        self._ordered = True
        if workers > 1:
            a, b, c = struct.unpack("3I", os.urandom(12))
            self._key = a, b | 1, c | 1
            self._shared = dict(is_port_shared=True, reset_seed=os.urandom(16),
                                ticket_key=os.urandom(32))

    def start_args(self, worker: int) -> dict:
        """TransportContext.start() arguments for worker number `worker`."""
        if self._workers == 1:
            return {}
        return dict(self._shared,
                    cid_steer=(worker, self._workers, self._key))

    async def bound(self, transport) -> None:
        """Wait for `transport` to bind: the kernel numbers a port's sockets
        in bind order, and the filter returns that number."""
        if self._workers == 1:
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _BIND_TIMEOUT
        while not transport.thread_ready:
            if loop.time() > deadline:
                self._ordered = False
                return
            await asyncio.sleep(0.001)

    def steer(self) -> None:
        """Deliver by connection ID from now on, where the kernel allows it."""
        if self._workers == 1:
            return
        if not self._ordered:
            self._not_steered("a worker was slow to bind")
            return
        program = _steering_filter(self._workers, self._key)
        for family, address in self._addresses():
            try:
                _attach_filter(family, address, program)
            except OSError as exc:
                self._not_steered(exc)

    def _addresses(self) -> list:
        host, port, ip_family = self._bind
        family, addresses = _bind_addresses(host, ip_family)
        if addresses:
            return [(af, (address, port, 0, scope_id)
                     if af == socket.AF_INET6 else (address, port))
                    for af, address, scope_id in addresses]
        v4 = socket.AF_INET, ("0.0.0.0", port)
        v6 = socket.AF_INET6, ("::", port)
        if family == socket.AF_INET:
            return [v4]
        if family == socket.AF_INET6:
            return [v6]
        return [v4, v6] if _ipv6_bind_error(port, True) is None else [v4]

    def _not_steered(self, why) -> None:
        _log.warning("workers=%d: port %d is shared by address only (%s); a "
                     "client whose address changes may be disconnected",
                     self._workers, self._bind[1], why)
