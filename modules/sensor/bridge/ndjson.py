"""Authenticated NDJSON transport shared by independent bridge peers."""

import asyncio
import json
import os
from pathlib import Path
import stat

from modules.app_logger import app_logger

from .bridge_core import Bridge


class BridgeProtocolError(RuntimeError):
    """The peer rejected a request or sent an incompatible message."""


class NDJSONBridge(Bridge):
    PROTOCOL_VERSION = 1
    MAX_MESSAGE_BYTES = 256 * 1024
    CONNECT_TIMEOUT = 5.0
    RECONNECT_INTERVAL = 1.0

    def __init__(self, *, port=None, auth_file=None, socket_path=None):
        super().__init__()
        self.port = port
        self.auth_file = Path(auth_file).expanduser() if auth_file else None
        self.socket_path = Path(socket_path).expanduser() if socket_path else None
        if (self.socket_path is None) == (self.port is None):
            raise ValueError("Specify exactly one bridge endpoint")
        if self.port is not None and self.auth_file is None:
            raise ValueError("Loopback bridges require an authentication file")
        self.connected = asyncio.Event()
        self.session_id = None
        self.capabilities = {}
        self._pending = {}
        self._request_id = 0
        self._writer = None
        self._task = None
        self.epoch = 0
        self._last_connection_error = None

    def _read_token(self):
        if os.name == "posix" and stat.S_IMODE(self.auth_file.stat().st_mode) & 0o077:
            raise PermissionError(
                "Bridge auth file must be accessible only to its owner"
            )
        token = self.auth_file.read_text().strip()
        if not token:
            raise ValueError("Bridge auth file is empty")
        return token

    def _check_socket(self):
        for path, socket_file in (
            (self.socket_path.parent, False),
            (self.socket_path, True),
        ):
            info = path.lstat()
            expected_type = stat.S_ISSOCK if socket_file else stat.S_ISDIR
            if (
                not expected_type(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077
            ):
                raise PermissionError(
                    "Bridge socket and directory must be private to this user"
                )

    async def _open(self):
        if self.socket_path is not None:
            if os.name != "posix":
                raise OSError("Unix bridge endpoints are unavailable on this platform")
            await asyncio.to_thread(self._check_socket)
            return await asyncio.open_unix_connection(
                self.socket_path, limit=self.MAX_MESSAGE_BYTES
            )
        return await asyncio.open_connection(
            "127.0.0.1", self.port, limit=self.MAX_MESSAGE_BYTES
        )

    def _start(self):
        self._task = asyncio.create_task(self._run())

    async def _read_message(self, reader):
        data = await reader.readline()
        if not data:
            raise ConnectionError("Bridge disconnected")
        message = json.loads(data)
        if not isinstance(message, dict) or not isinstance(message.get("type"), str):
            raise BridgeProtocolError("Invalid message envelope")
        return message

    async def _send(self, message):
        data = (
            json.dumps(message, separators=(",", ":"), allow_nan=False).encode() + b"\n"
        )
        if len(data) > self.MAX_MESSAGE_BYTES:
            raise ValueError("Bridge message is too large")
        writer = self._writer
        if writer is None:
            raise ConnectionError("Bridge is not connected")
        writer.write(data)
        await writer.drain()

    async def _run(self):
        while True:
            try:
                token = (
                    await asyncio.to_thread(self._read_token)
                    if self.auth_file is not None
                    else None
                )
                async with asyncio.timeout(self.CONNECT_TIMEOUT):
                    reader, self._writer = await self._open()
                    await self._send(
                        {
                            "type": "hello",
                            "protocol_version": self.PROTOCOL_VERSION,
                            "token": token,
                        }
                    )
                    hello = await self._read_message(reader)
                    if (
                        hello["type"] != "hello"
                        or hello.get("protocol_version") != self.PROTOCOL_VERSION
                        or not isinstance(hello.get("session_id"), str)
                        or not hello["session_id"]
                        or not isinstance(hello.get("capabilities"), dict)
                    ):
                        raise BridgeProtocolError("Incompatible Bridge hello")
                self.session_id = hello["session_id"]
                self.capabilities = hello["capabilities"]
                self.connected.set()
                self._last_connection_error = None
                self._on_connected()
                while True:
                    self._receive(await self._read_message(reader))
            except (OSError, ValueError, BridgeProtocolError, TimeoutError) as error:
                # Payloads and authentication material must not reach public logs.
                reason = type(error).__name__
                if reason != self._last_connection_error:
                    app_logger.warning(
                        "%s unavailable (%s)", type(self).__name__, reason
                    )
                    self._last_connection_error = reason
            finally:
                await self._disconnect()
            await asyncio.sleep(self.RECONNECT_INTERVAL)

    @staticmethod
    def _request_error(code):
        # Never forward arbitrary peer messages to application logs.
        if code == "operation_timeout":
            return TimeoutError("Bridge request timed out")
        return BridgeProtocolError("Bridge request rejected")

    def _receive(self, message):
        if message["type"] == "response":
            request_id = message.get("id")
            if not isinstance(request_id, int):
                raise BridgeProtocolError("Invalid response ID")
            future = self._pending.get(request_id)
            if future is None or future.done():
                return
            if "error" in message:
                error = message["error"]
                code = error.get("code") if isinstance(error, dict) else None
                failure = self._request_error(code)
                future.set_exception(failure)
            elif "result" in message:
                future.set_result(message["result"])
            else:
                raise BridgeProtocolError("Invalid response envelope")
        elif message["type"] == "event":
            if not isinstance(message.get("feature"), str) or "data" not in message:
                raise BridgeProtocolError("Invalid event envelope")
            if message["feature"] == "capabilities":
                if not isinstance(message["data"], dict):
                    raise BridgeProtocolError("Invalid capability update")
                self.capabilities = message["data"]
            self._receive_event(message)
        else:
            raise BridgeProtocolError("Unknown message type")

    def _on_connected(self):
        pass

    def _receive_event(self, message):
        pass

    async def _clear_state(self):
        pass

    async def request(self, operation, params=None, *, timeout=5.0):
        if not self.connected.is_set():
            raise ConnectionError("Bridge is not connected")
        self._request_id += 1
        request_id = self._request_id
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            async with asyncio.timeout(timeout):
                await self._send(
                    {
                        "type": "request",
                        "id": request_id,
                        "operation": operation,
                        "params": {} if params is None else params,
                    }
                )
                return await future
        finally:
            self._pending.pop(request_id)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()

    async def _disconnect(self):
        was_connected = self.connected.is_set()
        self.connected.clear()
        self.session_id = None
        self.capabilities = {}
        if was_connected:
            self.epoch += 1
        await self._clear_state()
        for future in self._pending.values():
            if not future.done():
                future.set_exception(ConnectionError("Bridge disconnected"))
        writer, self._writer = self._writer, None
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    async def _quit(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        await self._disconnect()
