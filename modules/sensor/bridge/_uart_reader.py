"""Receive bounded UART batches on the asyncio/Qt event loop."""

import asyncio
import os

class UARTReader:
    G_READ_SIZE = 256
    G_COALESCE_SECONDS = 0.020
    G_MAX_BUFFER_SIZE = 1024
    G_MAX_LINE_SIZE = 512

    def __init__(self, port, handle_line):
        self._port = port
        self._handle_line = handle_line
        self._loop = asyncio.get_running_loop()
        self._done = self._loop.create_future()
        self._buffer = bytearray()
        self._fd = None
        self._timer = None
        self._watching = False
        self._stopped = False
        # Windows serial handles cannot be watched with add_reader().
        self._polling = os.name == "nt"

    def stop(self, error=None):
        self._stopped = True
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._watching:
            self._loop.remove_reader(self._fd)
            self._watching = False
        if not self._done.done():
            self._done.set_result(error)

    def _arm(self):
        if self._stopped:
            return
        if self._polling:
            self._timer = self._loop.call_later(self.G_COALESCE_SECONDS, self._read)
        else:
            self._loop.add_reader(self._fd, self._ready)
            self._watching = True

    def _ready(self):
        if self._stopped or self._timer is not None:
            return
        # Pause readiness notifications while bytes accumulate in the UART buffer.
        self._loop.remove_reader(self._fd)
        self._watching = False
        self._timer = self._loop.call_later(self.G_COALESCE_SECONDS, self._read)

    def _read(self):
        self._timer = None
        if self._stopped:
            return
        try:
            chunk = self._port.read(self.G_READ_SIZE)
            self._buffer.extend(chunk)
            if len(self._buffer) > self.G_MAX_BUFFER_SIZE:
                self._buffer.clear()
            else:
                while b"\n" in self._buffer and not self._stopped:
                    raw, _, remainder = self._buffer.partition(b"\n")
                    self._buffer = bytearray(remainder)
                    if len(raw) <= self.G_MAX_LINE_SIZE:
                        self._handle_line(
                            raw.rstrip(b"\r").decode("ascii", errors="replace")
                        )
            self._arm()
        except Exception as exc:
            self.stop(exc)

    async def run(self):
        try:
            # The connection owner closes the port after this reader stops.
            self._port.timeout = 0
            if not self._polling:
                self._fd = self._port.fileno()
            self._arm()
            error = await self._done
            if error is not None:
                raise error
        finally:
            self.stop()
