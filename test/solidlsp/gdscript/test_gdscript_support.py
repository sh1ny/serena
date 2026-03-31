import json
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from solidlsp import SolidLanguageServer
from solidlsp.language_servers.gdscript_language_server import GDScriptLanguageServer
from solidlsp.ls_config import Language, LanguageServerConfig
from solidlsp.lsp_protocol_handler.server import create_message
from solidlsp.settings import SolidLSPSettings

pytestmark = pytest.mark.gdscript


class FakeGDScriptLspServer:
    """Minimal TCP LSP server used to test the GDScript proxy integration."""

    def __init__(self) -> None:
        self.received_methods: list[str] = []
        self._server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server_socket.bind(("127.0.0.1", 0))
        self._server_socket.listen()
        self._server_socket.settimeout(0.2)
        self.port = self._server_socket.getsockname()[1]
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._server_socket.close()
        self._thread.join(timeout=2)

    def _serve(self) -> None:
        while not self._stop_event.is_set():
            try:
                conn, _ = self._server_socket.accept()
            except (OSError, TimeoutError):
                continue

            with conn:
                conn.settimeout(0.2)
                self._handle_connection(conn)

    def _handle_connection(self, conn: socket.socket) -> None:
        while not self._stop_event.is_set():
            message = self._read_message(conn)
            if message is None:
                return

            method = message.get("method")
            if method is not None:
                self.received_methods.append(method)

            # replying to LSP requests
            if method == "initialize":
                self._write_message(
                    conn,
                    {
                        "jsonrpc": "2.0",
                        "id": message["id"],
                        "result": {
                            "capabilities": {
                                "textDocumentSync": 1,
                                "documentSymbolProvider": True,
                            }
                        },
                    },
                )
            elif method == "textDocument/documentSymbol":
                self._write_message(
                    conn,
                    {
                        "jsonrpc": "2.0",
                        "id": message["id"],
                        "result": [
                            {
                                "name": "Player",
                                "kind": 5,
                                "range": {
                                    "start": {"line": 0, "character": 0},
                                    "end": {"line": 1, "character": 0},
                                },
                                "selectionRange": {
                                    "start": {"line": 0, "character": 6},
                                    "end": {"line": 0, "character": 12},
                                },
                                "children": [],
                            }
                        ],
                    },
                )
            elif method == "shutdown":
                self._write_message(conn, {"jsonrpc": "2.0", "id": message["id"], "result": None})
            elif method == "exit":
                return

    def _read_message(self, conn: socket.socket) -> dict | None:
        # reading the LSP headers
        header_buffer = b""
        while b"\r\n\r\n" not in header_buffer:
            try:
                chunk = conn.recv(1)
            except TimeoutError:
                continue
            if not chunk:
                return None
            header_buffer += chunk

        raw_headers, body_start = header_buffer.split(b"\r\n\r\n", maxsplit=1)
        headers = raw_headers.decode("ascii").split("\r\n")
        content_length = 0
        for header in headers:
            if header.lower().startswith("content-length:"):
                content_length = int(header.split(":", maxsplit=1)[1].strip())
                break
        if content_length == 0:
            raise AssertionError("Missing Content-Length header in LSP message")

        # reading the LSP payload
        body = body_start
        while len(body) < content_length:
            try:
                chunk = conn.recv(content_length - len(body))
            except TimeoutError:
                continue
            if not chunk:
                return None
            body += chunk
        return json.loads(body.decode("utf-8"))

    def _write_message(self, conn: socket.socket, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        conn.sendall(header + body)


class NonResponsiveTcpServer:
    """TCP server that accepts connections but never replies with LSP messages."""

    def __init__(self) -> None:
        self._server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server_socket.bind(("127.0.0.1", 0))
        self._server_socket.listen()
        self._server_socket.settimeout(0.2)
        self.port = self._server_socket.getsockname()[1]
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._server_socket.close()
        self._thread.join(timeout=2)

    def _serve(self) -> None:
        while not self._stop_event.is_set():
            try:
                conn, _ = self._server_socket.accept()
            except (OSError, TimeoutError):
                continue

            with conn:
                conn.settimeout(0.2)
                while not self._stop_event.is_set():
                    try:
                        if not conn.recv(4096):
                            break
                    except TimeoutError:
                        continue
                    except OSError:
                        break


def _create_gdscript_language_server(repo_path: Path, port: int) -> SolidLanguageServer:
    config = LanguageServerConfig(code_language=Language.GDSCRIPT, ignored_paths=[])
    return SolidLanguageServer.create(
        config,
        str(repo_path),
        solidlsp_settings=SolidLSPSettings(
            solidlsp_dir=str(repo_path / ".solidlsp"),
            project_data_path=str(repo_path / ".serena"),
            ls_specific_settings={Language.GDSCRIPT: {"host": "127.0.0.1", "port": port, "connect_timeout": 1.0}},
        ),
    )


def test_gdscript_language_registration() -> None:
    assert Language.GDSCRIPT.value == "gdscript"
    matcher = Language.GDSCRIPT.get_source_fn_matcher()
    assert matcher.is_relevant_filename("player.gd")
    assert not matcher.is_relevant_filename("player.py")
    assert Language.GDSCRIPT.get_ls_class() is GDScriptLanguageServer
    assert Language.GDSCRIPT.is_experimental()


def test_gdscript_dependency_provider_default_command(tmp_path: Path) -> None:
    provider = GDScriptLanguageServer.DependencyProvider(SolidLSPSettings.CustomLSSettings({}), str(tmp_path))
    cmd = provider.create_launch_command()
    assert cmd[0] == sys.executable
    assert cmd[1:3] == ["-m", "solidlsp.language_servers.gdscript_tcp_proxy"]
    assert cmd[cmd.index("--host") + 1] == "127.0.0.1"
    assert cmd[cmd.index("--port") + 1] == "6005"
    assert cmd[cmd.index("--connect-timeout") + 1] == "10.0"


def test_gdscript_dependency_provider_custom_values(tmp_path: Path) -> None:
    settings = {
        "host": "192.168.1.10",
        "port": 7001,
        "connect_timeout": 2.5,
        "python_path": "python-custom",
    }
    provider = GDScriptLanguageServer.DependencyProvider(SolidLSPSettings.CustomLSSettings(settings), str(tmp_path))
    cmd = provider.create_launch_command()
    assert cmd[0] == "python-custom"
    assert cmd[cmd.index("--host") + 1] == "192.168.1.10"
    assert cmd[cmd.index("--port") + 1] == "7001"
    assert cmd[cmd.index("--connect-timeout") + 1] == "2.5"


@pytest.mark.parametrize("bad_port", ["abc", 0, 70000, -1])
def test_gdscript_dependency_provider_rejects_bad_port(tmp_path: Path, bad_port: object) -> None:
    provider = GDScriptLanguageServer.DependencyProvider(
        SolidLSPSettings.CustomLSSettings({"port": bad_port}),
        str(tmp_path),
    )
    with pytest.raises(ValueError):
        provider.create_launch_command()


def test_gdscript_start_fails_with_clear_error_on_unreachable_endpoint(tmp_path: Path) -> None:
    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    (repo_path / "player.gd").write_text("class_name Player\n", encoding="utf-8")

    language_server = _create_gdscript_language_server(repo_path, port=6553)

    with pytest.raises(RuntimeError, match="Unable to connect to Godot's GDScript LSP endpoint"):
        language_server.start()


def test_gdscript_end_to_end_document_symbols_via_tcp_proxy(tmp_path: Path) -> None:
    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    (repo_path / "player.gd").write_text("class_name Player\nfunc move():\n    pass\n", encoding="utf-8")

    fake_server = FakeGDScriptLspServer()
    fake_server.start()

    language_server = _create_gdscript_language_server(repo_path, port=fake_server.port)
    language_server.start()
    try:
        _all_symbols, root_symbols = language_server.request_document_symbols("player.gd").get_all_symbols_and_roots()

        assert [symbol["name"] for symbol in root_symbols] == ["Player"]
        assert "initialize" in fake_server.received_methods
        assert "textDocument/documentSymbol" in fake_server.received_methods
    finally:
        language_server.stop()
        fake_server.stop()


def test_gdscript_start_fails_when_endpoint_accepts_tcp_but_never_initializes(tmp_path: Path) -> None:
    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    (repo_path / "player.gd").write_text("class_name Player\n", encoding="utf-8")

    fake_server = NonResponsiveTcpServer()
    fake_server.start()

    language_server = _create_gdscript_language_server(repo_path, port=fake_server.port)
    try:
        with pytest.raises(RuntimeError, match="Timed out while waiting for Godot's GDScript LSP"):
            language_server.start()
    finally:
        language_server.stop()
        fake_server.stop()


def test_gdscript_tcp_proxy_roundtrip() -> None:
    recv_data: list[bytes] = []
    client_payload = b"".join(create_message({"jsonrpc": "2.0", "method": "initialized", "params": {}}))
    server_payload = b"".join(create_message({"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}))

    srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv_sock.bind(("127.0.0.1", 0))
    srv_sock.listen(1)
    port = srv_sock.getsockname()[1]

    def server_thread() -> None:
        conn, _ = srv_sock.accept()
        try:
            payload = b""
            while True:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                payload += chunk
            recv_data.append(payload)
            conn.sendall(server_payload)
            conn.shutdown(socket.SHUT_WR)
        finally:
            conn.close()
            srv_sock.close()

    t = threading.Thread(target=server_thread, daemon=True)
    t.start()

    cmd = [
        sys.executable,
        "-m",
        "solidlsp.language_servers.gdscript_tcp_proxy",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--connect-timeout",
        "2",
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    stdout, stderr = proc.communicate(input=client_payload, timeout=5)
    t.join(timeout=2)

    assert proc.returncode == 0, stderr.decode("utf-8", errors="replace")
    assert recv_data == [b'Content-Length: 52\r\n\r\n{"jsonrpc":"2.0","method":"initialized","params":{}}']
    assert stdout == server_payload
