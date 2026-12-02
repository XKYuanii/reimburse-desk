import json
import socket
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread
from uuid import uuid4

import pytest
import uvicorn

from backend.main import create_app


class FakeOCR:
    def recognize(self, path: Path) -> str:
        return path.read_bytes().decode("utf-8", errors="replace")


@dataclass
class Reply:
    status: int
    data: bytes
    headers: dict

    def json(self):
        return json.loads(self.data)


class Client:
    def __init__(self, port):
        self.port = port

    def request(self, method, path, *, body=None, raw=None, headers=None):
        headers = headers or {}
        if body is not None:
            raw = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=10)) as conn:
            conn.request(method, path, body=raw, headers=headers)
            res = conn.getresponse()
            return Reply(res.status, res.read(), dict(res.getheaders()))

    def upload(self, name, content, media_type=None):
        boundary = uuid4().hex
        mime = f"Content-Type: {media_type}\r\n" if media_type else ""
        header = f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n{mime}\r\n'
        raw = header.encode() + content + f"\r\n--{boundary}--\r\n".encode()
        return self.request("POST", "/api/files", raw=raw, headers={"Content-Type": "multipart/form-data; boundary=" + boundary})

    def add(self, name, content):
        result = self.upload(name, content)
        assert result.status == 201, result.data
        return result.json()["sha256"]

    def expense(self, title, amount, **extra):
        result = self.request("POST", "/api/expenses", body=dict(title=title, claim_amount_cents=amount, **extra))
        assert result.status == 201, result.data
        return "/api/expenses/" + result.json()["id"]

    def attach(self, item, digest, allocation=None):
        path = item + "/attachments/" + digest
        assert self.request("PUT", path, body={"allocation_cents": allocation}).status == 200
        return path


@pytest.fixture
def server(tmp_path):
    @contextmanager
    def run(**kwargs):
        app = create_app(tmp_path / "data", ocr=kwargs.pop("ocr", FakeOCR()), **kwargs)
        config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error", ws="none")
        server = uvicorn.Server(config)
        with closing(config.bind_socket()) as sock:
            thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started and thread.is_alive() and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert server.started
                yield Client(sock.getsockname()[1])
            finally:
                server.should_exit = True
                thread.join(10)
                assert not thread.is_alive()
    return run


@pytest.fixture
def api(server):
    with server() as client:
        yield client
