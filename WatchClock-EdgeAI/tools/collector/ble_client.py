"""Async Bleak BLE client for watch_clock protocol v2."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import time
from typing import Any, Callable, Dict, List, Optional

from bleak import BleakClient, BleakScanner

from .protocol import (
    CTRL_UUID,
    SERVICE_UUID,
    STATUS_UUID,
    STREAM_UUID,
    CtrlAckPacket,
    CtrlOpcode,
    ImuBatchPacket,
    SessionMetaPacket,
    StopSummaryPacket,
    StreamReassembler,
    decode_batch_packet,
    decode_ctrl_response,
    encode_ctrl_cmd,
)


@dataclass
class GattDiscoveryResult:
    device_name: str
    address: str
    mtu_size: Optional[int]
    char_uuids: List[str]
    has_stream: bool
    has_ctrl: bool
    has_status: bool
    stream_has_ccc: bool
    ctrl_has_ccc: bool


class WatchClockBleClient:
    """Manages BLE discovery, CCC subscriptions, CTRL commands, and STREAM decoding."""

    def __init__(
        self,
        device_name: str = "watch_clock_bringup",
        address: Optional[str] = None,
    ) -> None:
        self.device_name = device_name
        self.target_address = address
        self.client: Optional[BleakClient] = None
        self.reassembler = StreamReassembler()

        self._ctrl_queue: asyncio.Queue = asyncio.Queue()
        self._on_batch: Optional[Callable[[bytes, ImuBatchPacket], None]] = None
        self._on_disconnect: Optional[Callable[[], None]] = None
        self.last_session_meta: Optional[SessionMetaPacket] = None
        self.last_stop_summary: Optional[StopSummaryPacket] = None
        self.ctrl_decode_errors: int = 0
        self.stream_decode_errors: int = 0
        self._subscribed_client: Optional[BleakClient] = None

    @property
    def is_connected(self) -> bool:
        return bool(self.client is not None and self.client.is_connected)

    @staticmethod
    async def scan_devices(
        timeout_s: float = 4.0,
        name_filter: str = "watch_clock",
    ) -> List[Dict[str, Any]]:
        discovered = await BleakScanner.discover(timeout=timeout_s, return_adv=True)
        items: List[Dict[str, Any]] = []
        for dev, adv in discovered.values():
            name = dev.name or adv.local_name or ""
            rssi = getattr(adv, "rssi", None)
            items.append(
                {
                    "name": name or "(unknown)",
                    "address": dev.address,
                    "rssi": rssi,
                    "is_watch_clock": name_filter.lower() in name.lower(),
                }
            )
        items.sort(
            key=lambda x: (
                not x["is_watch_clock"],
                -(x["rssi"] if isinstance(x["rssi"], int) else -999),
                x["name"],
            )
        )
        return items

    async def read_status_text(self) -> Optional[str]:
        if not self.is_connected:
            return None
        assert self.client is not None
        raw = await self.client.read_gatt_char(STATUS_UUID)
        return bytes(raw).decode("utf-8", errors="replace")

    async def scan_and_connect(
        self,
        timeout_s: float = 12.0,
        on_disconnect: Optional[Callable[[], None]] = None,
    ) -> GattDiscoveryResult:
        self._on_disconnect = on_disconnect
        device = None
        if self.target_address:
            device = await BleakScanner.find_device_by_address(
                self.target_address, timeout=timeout_s
            )
        if device is None:
            devices = await BleakScanner.discover(timeout=timeout_s)
            for d in devices:
                if (d.name and d.name == self.device_name) or (
                    self.target_address and d.address.upper() == self.target_address.upper()
                ):
                    device = d
                    break
        if device is None:
            raise RuntimeError(
                f"BLE device '{self.device_name}' ({self.target_address or 'any'}) not found"
            )

        self.target_address = device.address
        self.client = BleakClient(
            device,
            disconnected_callback=lambda _c: self._handle_disconnect(),
            timeout=timeout_s,
            winrt={"use_cached_services": False},
        )
        await self.client.connect()
        self._subscribed_client = None
        # Allow a brief moment for peripheral-initiated MTU exchange to settle.
        await asyncio.sleep(0.4)
        return self.inspect_gatt()

    def _handle_disconnect(self) -> None:
        self._subscribed_client = None
        if self._on_disconnect is not None:
            self._on_disconnect()

    def inspect_gatt(self) -> GattDiscoveryResult:
        assert self.client is not None
        services = self.client.services
        svc = services.get_service(SERVICE_UUID)
        if svc is None:
            raise RuntimeError(f"Primary service {SERVICE_UUID} not found")
        char_uuids = [c.uuid.lower() for c in svc.characteristics]
        stream_c = svc.get_characteristic(STREAM_UUID)
        ctrl_c = svc.get_characteristic(CTRL_UUID)
        status_c = svc.get_characteristic(STATUS_UUID)
        stream_ccc = bool(stream_c and any("2902" in d.uuid.lower() for d in stream_c.descriptors))
        ctrl_ccc = bool(ctrl_c and any("2902" in d.uuid.lower() for d in ctrl_c.descriptors))
        mtu = getattr(self.client, "mtu_size", None)
        return GattDiscoveryResult(
            device_name=self.device_name,
            address=self.client.address,
            mtu_size=mtu,
            char_uuids=char_uuids,
            has_stream=stream_c is not None,
            has_ctrl=ctrl_c is not None,
            has_status=status_c is not None,
            stream_has_ccc=stream_ccc,
            ctrl_has_ccc=ctrl_ccc,
        )

    async def subscribe_stream_and_ctrl(
        self,
        on_batch: Callable[[bytes, ImuBatchPacket], None],
    ) -> None:
        assert self.client is not None
        self._on_batch = on_batch
        self.reassembler.reset()
        self.last_session_meta = None
        self.last_stop_summary = None
        while not self._ctrl_queue.empty():
            self._ctrl_queue.get_nowait()

        if self._subscribed_client is self.client:
            return
        await self.client.start_notify(CTRL_UUID, self._handle_ctrl_notify)
        await self.client.start_notify(STREAM_UUID, self._handle_stream_notify)
        self._subscribed_client = self.client

    def set_batch_callback(
        self,
        on_batch: Callable[[bytes, ImuBatchPacket], None],
    ) -> None:
        self._on_batch = on_batch
        self.reassembler.reset()
        self.last_session_meta = None
        self.last_stop_summary = None
        while not self._ctrl_queue.empty():
            self._ctrl_queue.get_nowait()

    def _handle_ctrl_notify(self, _sender, data: bytearray) -> None:
        try:
            rsp = decode_ctrl_response(bytes(data))
            if isinstance(rsp, SessionMetaPacket):
                self.last_session_meta = rsp
            elif isinstance(rsp, StopSummaryPacket):
                self.last_stop_summary = rsp
            self._ctrl_queue.put_nowait(rsp)
        except Exception:
            self.ctrl_decode_errors += 1

    def _handle_stream_notify(self, _sender, data: bytearray) -> None:
        try:
            raw = self.reassembler.feed(bytes(data))
            if raw is None:
                return
            pkt = decode_batch_packet(raw)
            if self._on_batch is not None:
                self._on_batch(raw, pkt)
        except Exception:
            self.stream_decode_errors += 1

    async def _wait_for_ctrl_matching(self, predicate, timeout_s: float = 5.0):
        deadline = time.monotonic() + timeout_s
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("Timed out waiting for CTRL notification")
            item = await asyncio.wait_for(self._ctrl_queue.get(), timeout=rem)
            if predicate(item):
                return item

    async def send_cmd_wait_ack(
        self,
        opcode: CtrlOpcode,
        arg_u8: int = 0,
        session_id: int = 0,
        arg_u32_a: int = 0,
        arg_u32_b: int = 0,
        timeout_s: float = 5.0,
    ) -> CtrlAckPacket:
        assert self.client is not None
        payload = encode_ctrl_cmd(opcode, arg_u8, session_id, arg_u32_a, arg_u32_b)
        await self.client.write_gatt_char(CTRL_UUID, payload, response=True)
        ack: CtrlAckPacket = await self._wait_for_ctrl_matching(
            lambda m: isinstance(m, CtrlAckPacket) and m.cmd_opcode == int(opcode),
            timeout_s=timeout_s,
        )
        return ack

    async def start_session(
        self,
        session_id: int,
        label_id: int,
        timeout_s: float = 5.0,
    ) -> tuple[CtrlAckPacket, SessionMetaPacket]:
        self.last_session_meta = None
        self.last_stop_summary = None
        ack = await self.send_cmd_wait_ack(
            CtrlOpcode.START_SESSION, arg_u8=label_id, session_id=session_id, timeout_s=timeout_s
        )
        if ack.status != 0:
            raise RuntimeError(f"START_SESSION rejected with status={ack.status}")
        if (
            self.last_session_meta is not None
            and self.last_session_meta.session_id == session_id
        ):
            meta = self.last_session_meta
        else:
            meta = await self._wait_for_ctrl_matching(
                lambda m: isinstance(m, SessionMetaPacket) and m.session_id == session_id,
                timeout_s=timeout_s,
            )
        return ack, meta

    async def get_info(self, timeout_s: float = 5.0) -> SessionMetaPacket:
        ack = await self.send_cmd_wait_ack(CtrlOpcode.GET_INFO, timeout_s=timeout_s)
        if ack.status != 0:
            raise RuntimeError(f"GET_INFO failed status={ack.status}")
        if self.last_session_meta is not None:
            return self.last_session_meta
        return await self._wait_for_ctrl_matching(
            lambda m: isinstance(m, SessionMetaPacket),
            timeout_s=timeout_s,
        )

    async def set_label(self, session_id: int, label_id: int) -> CtrlAckPacket:
        return await self.send_cmd_wait_ack(
            CtrlOpcode.SET_LABEL, arg_u8=label_id, session_id=session_id
        )

    async def mark_event(self, session_id: int) -> CtrlAckPacket:
        return await self.send_cmd_wait_ack(
            CtrlOpcode.MARK_EVENT, session_id=session_id
        )

    async def stop_session(
        self, session_id: int, timeout_s: float = 8.0
    ) -> tuple[CtrlAckPacket, StopSummaryPacket]:
        self.last_stop_summary = None
        ack = await self.send_cmd_wait_ack(
            CtrlOpcode.STOP_SESSION, session_id=session_id, timeout_s=timeout_s
        )
        if ack.status != 0:
            raise RuntimeError(f"STOP_SESSION failed status={ack.status}")
        if (
            self.last_stop_summary is not None
            and self.last_stop_summary.session_id == session_id
        ):
            summary = self.last_stop_summary
        else:
            summary = await self._wait_for_ctrl_matching(
                lambda m: isinstance(m, StopSummaryPacket) and m.session_id == session_id,
                timeout_s=timeout_s,
            )
        return ack, summary

    async def disconnect(self) -> None:
        self._subscribed_client = None
        if self.client is not None and self.client.is_connected:
            await self.client.disconnect()
        self.client = None
