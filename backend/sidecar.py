"""Entry point for the desktop-owned Uvicorn process."""
import argparse
import ctypes
from contextlib import ExitStack
from ctypes import wintypes
import os
import socket
from threading import Thread

import uvicorn

from .main import create_app


def stop_on_event(server, name):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.OpenEventW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenEventW(0x00100000, False, name)  # SYNCHRONIZE
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())

    def wait():
        try:
            if kernel.WaitForSingleObject(handle, 0xFFFFFFFF) == 0:
                server.should_exit = True
        finally:
            kernel.CloseHandle(handle)
    Thread(target=wait, name="shell-shutdown", daemon=True).start()


def _listener(family, host, port):
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        if family == socket.AF_INET6:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        sock.bind((host, port))
        sock.listen(128)
        return sock
    except OSError:
        sock.close()
        raise


def listening_sockets(stack, listen_lan, port):
    ipv4 = stack.enter_context(_listener(socket.AF_INET, "0.0.0.0" if listen_lan else "127.0.0.1", port))
    sockets = [ipv4]
    if listen_lan:
        try:
            sockets.append(stack.enter_context(_listener(socket.AF_INET6, "::", ipv4.getsockname()[1])))
        except OSError:
            pass
    return sockets


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--listen-lan", action="store_true")
    args = parser.parse_args()
    token = os.environ["REIMBURSE_INSTANCE_TOKEN"]
    if not token:
        raise ValueError("缺少桌面服务实例标识")
    config = uvicorn.Config(create_app(listen_lan=args.listen_lan, instance_token=token), port=args.port,
                            host="0.0.0.0" if args.listen_lan else "127.0.0.1",
                            proxy_headers=False, access_log=False, ws="none",
                            log_config=None, timeout_graceful_shutdown=3)
    server = uvicorn.Server(config)
    with ExitStack() as stack:
        sockets = listening_sockets(stack, args.listen_lan, config.port)
        stop_on_event(server, os.environ["REIMBURSE_STOP_EVENT"])
        server.run(sockets=sockets)


if __name__ == "__main__":
    main()

