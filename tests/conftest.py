"""Only loopback and local IPC are allowed, including during mutation runs."""

import ipaddress
import socket

import pytest


@pytest.fixture(autouse=True)
def local_network_only(monkeypatch):
    def check(host):
        if host in (None, "localhost", b"localhost"):
            return
        try:
            if ipaddress.ip_address(host).is_loopback:
                return
        except ValueError:
            pass
        pytest.fail(f"External network disabled: {host}")

    def guard(original):
        def connect(sock, address):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                check(address[0])
            return original(sock, address)

        return connect

    lookup = socket.getaddrinfo

    def resolve(host, *args, **kwargs):
        check(host)
        return lookup(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    for method in ("connect", "connect_ex"):
        monkeypatch.setattr(
            socket.socket, method, guard(getattr(socket.socket, method))
        )
