"""Transient, per-tab SSH connections. Only the authenticated transport survives login."""

import secrets
import socket
import threading
import time
from contextvars import ContextVar
from pathlib import Path

import paramiko

from .connections import addresses
from .settings import NODE, LabError, fields, ssh_options

IDLE = 15 * 60
current = ContextVar("ssh_transports", default={})


def inherit(fn):
    """Pass only SSH connections to a worker, never the HTTP request or its body."""
    clients = current.get()

    def run(*args, **kwargs):
        token = current.set(clients)
        try:
            return fn(*args, **kwargs)
        finally:
            current.reset(token)

    return run


def identity(node):
    return node["ip"], int(node.get("ssh_port") or 22), node["user"]


def client(node):
    return None if node.get("ssh_key") else current.get().get(identity(node))


def channel(node, command, timeout):
    transport = client(node)
    if transport is None:
        return None
    stream = None
    try:
        stream = transport.open_session(timeout=8)
        stream.settimeout(timeout)
        stream.exec_command(command)
        return stream
    except Exception:
        if stream is not None:
            stream.close()
        raise LabError(
            "SSH session unavailable. Enter the node password again."
        ) from None


def password(value):
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 1024
        or any(c in value for c in "\r\n\0")
    ):
        raise LabError("Enter a valid single-line password.")
    return value


def verify_key(ip, port, key, confirmed):
    name = ip if port == 22 else f"[{ip}]:{port}"
    known = paramiko.HostKeys()
    path = Path.home() / ".ssh" / "known_hosts"
    if path.exists():
        known.load(str(path))
    if known.lookup(name):
        if not known.check(name, key):
            raise LabError(
                "SSH host key mismatch. Verify the node and controller known_hosts file."
            )
        return True
    if not confirmed:
        return False
    if confirmed != key.fingerprint:
        raise LabError(
            "SSH fingerprint changed. Check the node identity before retrying."
        )
    return True


def authenticate(data):
    if set(data) - {"ip", "user", "ssh_port", "password", "fingerprint"}:
        raise LabError("Unexpected SSH login options.")
    ip = addresses([data.get("ip")])[0]
    user = fields({"user": NODE["user"]}, {"user": data.get("user")})["user"]
    port = int(ssh_options(data)["ssh_port"] or 22)
    secret = password(data.get("password"))
    sock = None
    transport = None
    keep = False
    try:
        sock = socket.create_connection((ip, port), timeout=7)
        transport = paramiko.Transport(sock)
        transport.start_client(timeout=10)
        key = transport.get_remote_server_key()
        if not verify_key(ip, port, key, data.get("fingerprint")):
            return key.fingerprint
        transport.auth_timeout = 12
        transport.auth_password(user, secret, fallback=False)
        if not transport.is_authenticated():
            raise LabError("Additional SSH authentication is required. Try an SSH key.")
        transport.set_keepalive(30)
        keep = True
        return (ip, port, user), transport
    except LabError:
        raise
    except paramiko.AuthenticationException:
        raise LabError(
            "SSH login failed. Check the username, password and server authentication policy."
        ) from None
    except Exception:
        raise LabError(
            "Could not verify or open the SSH connection. Check the IP, port and host key."
        ) from None
    finally:
        if transport is not None:
            handler = getattr(transport, "auth_handler", None)
            if handler is not None:
                handler.password = None
            if not keep:
                transport.close()
        elif sock is not None:
            sock.close()


class Sessions:
    """One opaque handle per tab. Keep active jobs connected across tab closes."""

    def __init__(self, busy):
        self.busy = busy
        self.lock = threading.Lock()
        self.tabs = {}

    def _expire(self, handle):
        with self.lock:
            if handle not in self.tabs:
                return
            clients, last = self.tabs[handle]
            if not self.busy() and time.monotonic() - last >= IDLE:
                self.tabs.pop(handle)
                for transport in clients.values():
                    transport.close()
                return
            self._schedule(handle)

    def _schedule(self, handle):
        timer = threading.Timer(30, self._expire, args=(handle,))
        timer.daemon = True
        timer.start()

    def resolve(self, handle):
        if not handle:
            return {}
        with self.lock:
            if handle not in self.tabs:
                raise LabError("SSH session expired. Enter the node password again.")
            clients, _ = self.tabs[handle]
            self.tabs[handle] = clients, time.monotonic()
            return clients.copy()

    def login(self, handle, data):
        result = authenticate(data)
        if isinstance(result, str):
            return dict(fingerprint=result)
        target, transport = result
        with self.lock:
            if handle not in self.tabs:
                handle = secrets.token_urlsafe(32)
                self.tabs[handle] = {}, time.monotonic()
                self._schedule(handle)
            clients, _ = self.tabs[handle]
            previous = clients.get(target)
            clients[target] = transport
            if previous:
                previous.close()
            return dict(session=handle)

    def logout(self, handle):
        with self.lock:
            clients, _ = self.tabs.pop(handle, ({}, 0))
            for transport in clients.values():
                transport.close()
