"""BLE discovery and GATT clients independent of the sensor profiles."""

import asyncio
import sys
import uuid
from contextlib import asynccontextmanager, nullcontext, suppress
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Protocol

from modules.app_logger import app_logger
from modules.board_config import BridgeType

GATT_CONNECT_TIMEOUT = 60.0


def format_ble_error(exc: Exception) -> str:
    """Keep the exception type when its message is empty."""
    return " ".join(repr(exc).splitlines())


@dataclass(frozen=True, slots=True)
class BleSensorCandidate:
    identifier: str
    name: str | None
    rssi: int | None
    profiles: tuple[str, ...] = ()


class BleTransportProtocol(Protocol):
    remote: bool
    supports_control: bool

    async def discover(self, **kwargs): ...

    async def find_device(self, identifier, *, timeout=10.0, adapter=None): ...

    def client(self, device, **kwargs): ...

    def connection_setup(self, adapter, device): ...


def create_transport(config) -> BleTransportProtocol:
    if config.board_preset.bridge != BridgeType.ANDROID:
        return BleakTransport()
    internal = config.G_BLE["USE_INTERNAL"]
    external = config.G_BLE["USE_EXTERNAL"]
    if external and config.bridge.external_ble_peer is not None:
        return BridgeTransport(config.bridge.external_ble_peer)
    if external and not internal:
        raise ValueError("External Bluetooth is not configured")
    return BridgeTransport(config.bridge, supports_control=True)


class BleakTransport:
    remote = False
    supports_control = True

    async def discover(self, **kwargs):
        from .discovery import discover_ble_devices

        return await discover_ble_devices(**kwargs)

    def client(
        self,
        device,
        *,
        adapter=None,
        timeout=GATT_CONNECT_TIMEOUT,
        disconnected_callback=None,
    ):
        from bleak import BleakClient

        kwargs = {"timeout": timeout}
        if adapter is not None and sys.platform.startswith("linux"):
            kwargs["bluez"] = {"adapter": adapter}
        if disconnected_callback is not None:
            kwargs["disconnected_callback"] = disconnected_callback
        return BleakClient(device, **kwargs)

    async def find_device(self, identifier, *, timeout=10.0, adapter=None):
        normalized_identifier = identifier.casefold()

        def matches_identifier(device, _advertisement):
            return device.address.casefold() == normalized_identifier

        devices = await self.discover(
            adapter=adapter,
            timeout=timeout,
            predicate=matches_identifier,
            stop_when=matches_identifier,
        )
        return devices[0][0] if devices else None

    @asynccontextmanager
    async def connection_setup(self, adapter, device):
        if adapter is not None and sys.platform.startswith("linux"):
            await self._load_initial_parameters(adapter, device)
        yield

    @staticmethod
    async def _load_initial_parameters(adapter, device):
        from .connection_parameters import load_initial_connection_parameters

        # The connection works without this, only with the stored slower parameters.
        try:
            loaded = await asyncio.to_thread(
                load_initial_connection_parameters,
                adapter,
                device.address,
                device.details["props"]["AddressType"],
            )
        except (AttributeError, OSError) as exc:
            app_logger.warning(f"[BLE-SENSOR] connection parameters not loaded: {exc}")
            return
        if not loaded:
            app_logger.debug(
                "[BLE-SENSOR] connection parameters need CAP_NET_ADMIN; "
                "using the values stored by BlueZ"
            )


class BridgeTransport:
    remote = True

    def __init__(self, peer, *, supports_control=False):
        self.peer = peer
        # Sessions start before the first IPC hello; use the known transport capability.
        self._supports_control = supports_control
        self._scan_lock = asyncio.Lock()

    @property
    def supports_control(self):
        return self.peer.capabilities.get("ble", {}).get(
            "uuid128", self._supports_control
        )

    async def _scan(self, timeout, **params):
        async with self._scan_lock:
            try:
                async with asyncio.timeout(self.peer.CONNECT_TIMEOUT):
                    await self.peer.connected.wait()
            except TimeoutError as error:
                raise ConnectionError("BLE bridge did not become ready") from error
            return await self.peer.request(
                "ble.scan", {"seconds": timeout, **params}, timeout=timeout + 5
            )

    async def discover(self, *, timeout=10, predicate, stop_when=None, adapter=None):
        devices = await self._scan(timeout)
        found = []
        for item in devices:
            device = SimpleNamespace(address=item["identifier"], name=item["name"])
            advertisement = SimpleNamespace(
                local_name=item["name"],
                rssi=item["rssi"],
                service_uuids=item["services"],
                manufacturer_data={
                    int(key): bytes.fromhex(value)
                    for key, value in item.get("manufacturer_data", {}).items()
                },
            )
            if predicate(device, advertisement):
                found.append((device, advertisement))
                if stop_when is not None and stop_when(device, advertisement):
                    break
        return found

    async def find_device(self, identifier, *, timeout=10.0, adapter=None):
        devices = await self._scan(timeout, identifier=identifier)
        for item in devices:
            if item["identifier"].casefold() == identifier.casefold():
                return SimpleNamespace(address=item["identifier"], name=item["name"])
        return None

    def client(
        self,
        device,
        *,
        adapter=None,
        timeout=GATT_CONNECT_TIMEOUT,
        disconnected_callback=None,
    ):
        return BridgeGattClient(
            self.peer,
            device.address,
            disconnected_callback=disconnected_callback,
        )

    def connection_setup(self, adapter, device):
        # The remote stack owns its radio scheduling and connection parameters.
        return nullcontext()


class BridgeGattClient:
    """Provide the GATT operations consumed by the shared cycling session."""

    def __init__(self, peer, identifier, *, disconnected_callback=None):
        self.peer, self.identifier = peer, identifier
        self.disconnected_callback = disconnected_callback or (lambda _client: None)
        self._session_id = None
        self.connection_id = uuid.uuid4().hex
        self.is_connected = False
        self._callbacks = {}
        self._services = {}
        self.services = self

    def get_service(self, service_uuid):
        return self._services.get(str(service_uuid).lower())

    async def connect(self):
        await self.peer.connected.wait()
        self._session_id = self.peer.session_id
        self.peer.listeners.add(self._event)
        try:
            result = await self.peer.request(
                "ble.connect",
                {
                    "identifier": self.identifier,
                    "connection_id": self.connection_id,
                },
                timeout=30,
            )
            self._services = {
                service["uuid"].lower(): SimpleNamespace(**service)
                for service in result["services"]
            }
            self.is_connected = True
        except BaseException:
            # Preserve the original connect failure if remote cleanup also fails.
            with suppress(BaseException):
                await self.disconnect()
            raise

    async def disconnect(self):
        self.peer.listeners.discard(self._event)
        self.is_connected = False
        self._callbacks.clear()
        if self.peer.connected.is_set() and self.peer.session_id == self._session_id:
            await self.peer.request(
                "ble.disconnect", {"connection_id": self.connection_id}
            )

    def _event(self, feature, data):
        if feature == "disconnected" or (
            feature == "ble.state" and data["connection_id"] == self.connection_id
        ):
            self.is_connected = False
            self.peer.listeners.discard(self._event)
            self._callbacks.clear()
            self.disconnected_callback(self)
        elif (
            feature == "ble.notification"
            and data["connection_id"] == self.connection_id
        ):
            callback = self._callbacks.get(data["characteristic"].lower())
            if callback is not None:
                callback(data["characteristic"], bytearray.fromhex(data["payload"]))

    async def _request(self, operation, characteristic, **params):
        if not self.is_connected or self._session_id != self.peer.session_id:
            raise ConnectionError("GATT connection is closed")
        if (
            operation == "ble.read"
            and self.peer.capabilities["ble"].get("read") is False
        ):
            raise NotImplementedError("GATT reads are unavailable on this BLE backend")
        if (
            operation == "ble.write"
            and params["response"]
            and self.peer.capabilities["ble"].get("write_response") is False
        ):
            raise NotImplementedError("GATT writes with response are unavailable")
        return await self.peer.request(
            operation,
            {
                "connection_id": self.connection_id,
                "characteristic": str(characteristic).lower(),
                **params,
            },
            timeout=12,
        )

    async def start_notify(self, characteristic, callback):
        characteristic = str(characteristic).lower()
        self._callbacks[characteristic] = callback
        try:
            await self._request("ble.notify", characteristic, enabled=True)
        except BaseException:
            self._callbacks.pop(characteristic, None)
            raise

    async def stop_notify(self, characteristic):
        characteristic = str(characteristic).lower()
        self._callbacks.pop(characteristic, None)
        if self.is_connected:
            await self._request("ble.notify", characteristic, enabled=False)

    async def read_gatt_char(self, characteristic):
        result = await self._request("ble.read", characteristic)
        return bytearray.fromhex(result["payload"])

    async def write_gatt_char(self, characteristic, data, response=False):
        await self._request(
            "ble.write", characteristic, payload=bytes(data).hex(), response=response
        )
