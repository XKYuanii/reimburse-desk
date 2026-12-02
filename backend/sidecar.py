"""Entry point for the desktop-owned Uvicorn process."""
import argparse
import ctypes
from ctypes import wintypes
import os
import socket
from threading import Thread

import uvicorn

from desktop.paths import data_directory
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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--listen-lan", action="store_true")
    args = parser.parse_args()
    token = os.environ["REIMBURSE_INSTANCE_TOKEN"]
    if not token:
        raise ValueError("缺少桌面服务实例标识")
    config = uvicorn.Config(create_app(data_directory(), listen_lan=args.listen_lan, instance_token=token), port=args.port,
                            host="0.0.0.0" if args.listen_lan else "127.0.0.1",
                            proxy_headers=False, access_log=False, ws="none",
                            log_config=None, timeout_graceful_shutdown=3)
    server = uvicorn.Server(config)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((config.host, config.port))
        stop_on_event(server, os.environ["REIMBURSE_STOP_EVENT"])
        server.run(sockets=[sock])


if __name__ == "__main__":
    main()

