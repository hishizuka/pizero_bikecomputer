"""Connection to the Android launcher; application shutdown stays in Config."""

import asyncio
import contextlib
import json


class AppSession:
    def __init__(self, config, reader, writer):
        self.config = config
        self.reader = reader
        self.writer = writer
        self.initialized = asyncio.Event()
        self.close_values = {}
        self.task = asyncio.create_task(self._receive())

    @classmethod
    async def connect(cls, config, path):
        reader, writer = await asyncio.open_unix_connection(path, limit=4096)
        return cls(config, reader, writer)

    async def _send(self, state, **values):
        self.writer.write((json.dumps({"state": state, **values}) + "\n").encode())
        await self.writer.drain()

    async def ready(self):
        bridge = self.config.bridge
        async with asyncio.timeout(10):
            await bridge.connected.wait()
        await self._send(
            "ready",
            board=str(self.config.G_BOARD_TYPE),
            bridge_session=bridge.session_id,
        )
        self.initialized.set()

    async def _receive(self):
        try:
            async for line in self.reader:
                message = json.loads(line)
                if message == {"command": "quit"}:
                    break
                self._handle_command(message)
        except (OSError, ValueError, KeyError):
            pass
        finally:
            self._disconnected()
        # Losing the launcher also requests an ordinary, fully initialized shutdown.
        await self.initialized.wait()
        await self.config.quit()

    def _handle_command(self, message):
        raise ValueError("Invalid launcher command")

    def _disconnected(self):
        pass

    async def close(self, success):
        if self.task is not asyncio.current_task():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        try:
            if success:
                await self._send("closed", **self.close_values)
            else:
                await self._send("failed")
        except OSError:
            pass
        self.writer.close()
        with contextlib.suppress(OSError):
            await self.writer.wait_closed()
