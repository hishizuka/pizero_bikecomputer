"""Transport the existing Gadgetbridge protocol through the Android APK."""

import asyncio
import uuid

from gadgetbridge_rpi_link.frames import FrameDecoder
from modules.app_logger import app_logger


class AndroidGadgetbridgeUartServer:
    def __init__(self, peer, *, product, on_event, protocol):
        self.peer = peer
        self.product = product
        self.on_event = on_event
        self.protocol = protocol
        self.connection_id = uuid.uuid4().hex
        self.bus = None
        self._session_id = None
        self._tx_lock = asyncio.Lock()
        self._tasks = set()
        self._running = False
        self._startup_task = None

    async def start(self):
        self._running = True
        self._startup_task = asyncio.create_task(self._start_owned())
        try:
            await self._startup_task
        except BaseException:
            await self.stop()
            raise

    async def _start_owned(self):
        await self.peer.connected.wait()
        self.peer.listeners.add(self._event)
        await self._acquire()

    async def _acquire(self):
        self._session_id = self.peer.session_id
        await self.peer.request(
            "gb.start",
            {"product": self.product, "connection_id": self.connection_id},
            timeout=20,
        )

    def _restart(self):
        if self._running and (self._startup_task is None or self._startup_task.done()):
            self._startup_task = asyncio.create_task(self._acquire())
            self._startup_task.add_done_callback(self._restarted)

    def _restarted(self, task):
        if not task.cancelled() and (error := task.exception()) is not None:
            app_logger.warning(
                "Gadgetbridge APK restart failed (%s)", type(error).__name__
            )

    def _event(self, feature, data):
        if feature == "disconnected":
            self.protocol.decoder = FrameDecoder()
            self._session_id = None
            if self._startup_task is not None:
                self._startup_task.cancel()
        elif feature == "connected":
            self._restart()
        elif (
            feature == "gb.rx"
            and self.peer.session_id == self._session_id
            and data["connection_id"] == self.connection_id
        ):
            for event in self.protocol.feed_rx(bytes.fromhex(data["payload"])):
                self.on_event(event)
        elif feature == "gb.state" and data["connection_id"] == self.connection_id:
            if data["state"] == "stopped":
                self.protocol.decoder = FrameDecoder()
                self._restart()

    async def send_async(self, message):
        async with self._tx_lock:
            if (
                self._session_id != self.peer.session_id
                or not self.peer.connected.is_set()
            ):
                raise ConnectionError("The Gadgetbridge APK session has ended")
            for chunk in self.protocol.encode_tx(message):
                await self.peer.request(
                    "gb.send",
                    {
                        "payload": bytes(chunk).hex(),
                        "connection_id": self.connection_id,
                    },
                )

    def send(self, message):
        task = asyncio.create_task(self.send_async(message))
        self._tasks.add(task)
        task.add_done_callback(self._sent)
        return task

    def _sent(self, task):
        self._tasks.discard(task)
        if not task.cancelled():
            # GadgetbridgeSession observes the returned task for HTTP failures.
            task.exception()

    async def stop(self):
        self._running = False
        self.peer.listeners.discard(self._event)
        tasks = self._tasks.copy()
        if self._startup_task is not None:
            tasks.add(self._startup_task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.peer.connected.is_set() and self.peer.session_id == self._session_id:
            await self.peer.request("gb.stop", {"connection_id": self.connection_id})
        self._session_id = None
        self.protocol.decoder = FrameDecoder()
