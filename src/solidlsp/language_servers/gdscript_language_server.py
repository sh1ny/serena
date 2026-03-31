"""
GDScript language server support for Godot projects.

Godot's built-in LSP endpoint speaks TCP. This server launches Serena's bundled
stdio<->TCP adapter process and then communicates with it as a regular stdio LSP.
"""

import logging
import os
import pathlib
import socket
import sys
from dataclasses import dataclass
from typing import Any, cast

from solidlsp.ls import LanguageServerDependencyProvider, SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.lsp_protocol_handler.lsp_types import InitializeParams
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class GDScriptConnectionSettings:
    """Validated connection settings for the Godot GDScript LSP endpoint."""

    host: str
    port: int
    connect_timeout: float
    python_path: str

    @classmethod
    def from_custom_settings(cls, custom_settings: SolidLSPSettings.CustomLSSettings) -> "GDScriptConnectionSettings":
        """Create validated settings from the custom LS configuration."""
        host = str(custom_settings.get("host", "127.0.0.1"))
        port_raw = custom_settings.get("port", 6005)
        timeout_raw = custom_settings.get("connect_timeout", 10.0)
        python_path = str(custom_settings.get("python_path", sys.executable))

        try:
            port = int(port_raw)
        except (TypeError, ValueError) as e:
            raise ValueError(f"Invalid gdscript LSP port '{port_raw}': must be an integer.") from e
        if not 1 <= port <= 65535:
            raise ValueError(f"Invalid gdscript LSP port '{port}': must be in [1, 65535].")

        try:
            connect_timeout = float(timeout_raw)
        except (TypeError, ValueError) as e:
            raise ValueError(f"Invalid gdscript connect_timeout '{timeout_raw}': must be numeric.") from e
        if connect_timeout <= 0:
            raise ValueError(f"Invalid gdscript connect_timeout '{connect_timeout}': must be > 0.")

        return cls(host=host, port=port, connect_timeout=connect_timeout, python_path=python_path)

    def create_launch_command(self) -> list[str]:
        """Create the proxy process launch command."""
        return [
            self.python_path,
            "-m",
            "solidlsp.language_servers.gdscript_tcp_proxy",
            "--host",
            self.host,
            "--port",
            str(self.port),
            "--connect-timeout",
            str(self.connect_timeout),
        ]

    def endpoint(self) -> str:
        """Return a human-readable endpoint string."""
        return f"{self.host}:{self.port}"


class GDScriptLanguageServer(SolidLanguageServer):
    """GDScript language server adapter for Godot's TCP LSP endpoint."""

    INITIALIZE_TIMEOUT_SECONDS = 15.0

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings) -> None:
        super().__init__(config, repository_root_path, None, "gdscript", solidlsp_settings)

    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self.DependencyProvider(self._custom_settings, self._ls_resources_dir)

    def _get_connection_settings(self) -> GDScriptConnectionSettings:
        """Build validated connection settings for the configured Godot endpoint."""
        return GDScriptConnectionSettings.from_custom_settings(self._custom_settings)

    def _ensure_endpoint_is_reachable(self, connection_settings: GDScriptConnectionSettings) -> None:
        """Validate that the configured Godot endpoint can be reached before launching the proxy."""
        # probing the configured endpoint
        try:
            with socket.create_connection(
                (connection_settings.host, connection_settings.port),
                timeout=connection_settings.connect_timeout,
            ):
                return
        except OSError as e:
            raise RuntimeError(
                "Unable to connect to Godot's GDScript LSP endpoint at "
                f"{connection_settings.endpoint()}. Start the Godot editor for this project with LSP enabled, "
                "or update ls_specific_settings.gdscript.host / port."
            ) from e

    class DependencyProvider(LanguageServerDependencyProvider):
        def create_launch_command(self) -> list[str]:
            return GDScriptConnectionSettings.from_custom_settings(self._custom_settings).create_launch_command()

    @staticmethod
    def _get_initialize_params(repository_absolute_path: str) -> InitializeParams:
        root_uri = pathlib.Path(repository_absolute_path).as_uri()
        initialize_params = {
            "processId": os.getpid(),
            "rootPath": repository_absolute_path,
            "rootUri": root_uri,
            "locale": "en",
            "capabilities": {
                "textDocument": {
                    "synchronization": {"didSave": True, "dynamicRegistration": True},
                    "completion": {"dynamicRegistration": True, "completionItem": {"snippetSupport": True}},
                    "definition": {"dynamicRegistration": True},
                    "references": {"dynamicRegistration": True},
                    "hover": {"dynamicRegistration": True, "contentFormat": ["markdown", "plaintext"]},
                    "documentSymbol": {
                        "dynamicRegistration": True,
                        "hierarchicalDocumentSymbolSupport": True,
                        "symbolKind": {"valueSet": list(range(1, 27))},
                    },
                    "publishDiagnostics": {"relatedInformation": True},
                },
                "workspace": {
                    "workspaceFolders": True,
                    "didChangeConfiguration": {"dynamicRegistration": True},
                },
            },
            "workspaceFolders": [{"uri": root_uri, "name": os.path.basename(repository_absolute_path)}],
        }
        return cast(InitializeParams, initialize_params)

    def _start_server(self) -> None:
        connection_settings = self._get_connection_settings()

        def do_nothing(params: Any) -> None:
            return

        def on_log_message(params: Any) -> None:
            message = params.get("message", "") if isinstance(params, dict) else str(params)
            if message:
                log.info(f"godot-lsp: {message}")

        self.server.on_request("client/registerCapability", do_nothing)
        self.server.on_notification("$/progress", do_nothing)
        self.server.on_notification("gdscript/capabilities", do_nothing)
        self.server.on_notification("textDocument/publishDiagnostics", do_nothing)
        self.server.on_notification("window/logMessage", on_log_message)

        # verifying that Godot is already reachable
        self._ensure_endpoint_is_reachable(connection_settings)

        log.info(
            "Starting GDScript language server transport for Godot endpoint %s.",
            connection_settings.endpoint(),
        )
        self.server.start()
        self.server.set_request_timeout(self.INITIALIZE_TIMEOUT_SECONDS)
        log.info("Sending initialize request to Godot GDScript LSP and awaiting response")
        try:
            init_response = self.server.send.initialize(self._get_initialize_params(self.repository_root_path))
        except TimeoutError as e:
            raise RuntimeError(
                "Timed out while waiting for Godot's GDScript LSP to respond to initialize. "
                "The TCP port is reachable, but Godot did not complete the LSP handshake. "
                "Make sure the correct project is open in the Godot editor and that its language server is ready."
            ) from e
        capabilities = init_response.get("capabilities", {})
        if "textDocumentSync" not in capabilities:
            log.warning("GDScript server did not advertise textDocumentSync capability.")
        self.server.notify.initialized({})
