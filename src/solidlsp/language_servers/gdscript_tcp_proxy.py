"""
TCP transport adapter for Godot's GDScript language server.

Godot exposes its language server via TCP (default: 127.0.0.1:6005), while SolidLSP
expects a stdio-speaking server process. This module bridges stdio <-> TCP.
"""

import argparse
import socket
import sys
import threading
from typing import BinaryIO

from solidlsp.lsp_protocol_handler.server import content_length

BUFFER_SIZE = 64 * 1024


def _read_exact(stream: BinaryIO, num_bytes: int) -> bytes | None:
    data = b""
    while len(data) < num_bytes:
        try:
            chunk = stream.read(num_bytes - len(data))
        except ValueError:
            return None
        if not chunk:
            return None
        data += chunk
    return data


def _read_lsp_message(stdin: BinaryIO) -> bytes | None:
    header_lines: list[bytes] = []
    expected_body_length: int | None = None

    # reading the LSP headers
    while True:
        try:
            line = stdin.readline()
        except ValueError:
            return None
        if not line:
            return None
        header_lines.append(line)
        parsed_length = content_length(line)
        if parsed_length is not None:
            expected_body_length = parsed_length
        if line in {b"\r\n", b"\n"}:
            break

    if expected_body_length is None:
        raise ValueError("Missing Content-Length header in message received from stdin")

    # reading the LSP body
    body = _read_exact(stdin, expected_body_length)
    if body is None:
        return None
    # Godot's built-in LSP accepts standard Content-Length framing, but it does
    # not reliably respond when additional headers like Content-Type are present.
    # Normalize messages to the minimal framing before forwarding over TCP.
    return f"Content-Length: {expected_body_length}\r\n\r\n".encode("ascii") + body


def _pipe_stdin_to_socket(sock: socket.socket) -> None:
    stdin = sys.stdin.buffer
    try:
        while True:
            data = _read_lsp_message(stdin)
            if not data:
                break
            sock.sendall(data)
    except (BrokenPipeError, OSError, ValueError):
        # The remote endpoint may close first; that's expected during shutdown.
        pass
    finally:
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _pipe_socket_to_stdout(sock: socket.socket) -> None:
    stdout = sys.stdout.buffer
    try:
        while True:
            data = sock.recv(BUFFER_SIZE)
            if not data:
                break
            stdout.write(data)
            stdout.flush()
    except OSError:
        pass


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Bridge stdio to Godot's TCP-based GDScript LSP endpoint.")
    parser.add_argument("--host", default="127.0.0.1", help="Godot LSP host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=6005, help="Godot LSP port (default: 6005)")
    parser.add_argument("--connect-timeout", type=float, default=10.0, help="TCP connect timeout in seconds (default: 10)")
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    try:
        sock = socket.create_connection((args.host, args.port), timeout=args.connect_timeout)
    except OSError as e:
        print(f"Failed to connect to Godot LSP at {args.host}:{args.port}: {e}", file=sys.stderr)
        return 2

    sock.settimeout(None)
    stdin_thread = threading.Thread(target=_pipe_stdin_to_socket, args=(sock,), name="gdscript-stdin-to-tcp")
    stdout_thread = threading.Thread(target=_pipe_socket_to_stdout, args=(sock,), name="gdscript-tcp-to-stdout")

    stdin_thread.start()
    stdout_thread.start()

    # Main thread follows server output lifecycle: once remote closes, we exit.
    stdout_thread.join()
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    sock.close()
    try:
        sys.stdin.close()
    except OSError:
        pass
    stdin_thread.join(timeout=1.0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
