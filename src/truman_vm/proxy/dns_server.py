from __future__ import annotations

import asyncio
import socket
import struct
from typing import Any

from truman_vm.core.event_bus import EventBus
from truman_vm.core.ledger import WorldLedger
from truman_vm.core.models import SimEvent
from truman_vm.proxy.domain_fate import resolve_or_assign_fate


def _parse_dns_query(packet: bytes) -> tuple[int, int, str, int, int, int] | None:
    """Parse minimal RFC 1035 DNS header + first question."""
    if len(packet) < 12:
        return None
    txid, flags, qdcount, _, _, _ = struct.unpack("!HHHHHH", packet[:12])
    if qdcount < 1:
        return None
    idx = 12
    labels: list[str] = []
    while idx < len(packet):
        length = packet[idx]
        idx += 1
        if length == 0:
            break
        if length & 0xC0:
            return None
        labels.append(packet[idx : idx + length].decode("ascii", errors="ignore"))
        idx += length
    if idx + 4 > len(packet):
        return None
    qtype, qclass = struct.unpack("!HH", packet[idx : idx + 4])
    q_end = idx + 4
    return txid, flags, ".".join(labels).lower(), qtype, qclass, q_end


def _build_dns_response(
    query: bytes,
    txid: int,
    rd_flag: int,
    q_end: int,
    ip_address: str | None,
    qtype: int,
) -> bytes:
    question = query[12:q_end]
    # QR=1 (0x8000), AA=1 (0x0400), RA=1 (0x0080), preserve RD
    base_flags = 0x8480 | (rd_flag & 0x0100)
    if ip_address is None:
        # NXDOMAIN (RCODE = 3)
        header = struct.pack("!HHHHHH", txid, base_flags | 0x0003, 1, 0, 0, 0)
        return header + question

    if qtype not in {1, 255}:
        # Valid domain but no AAAA/MX/etc record -> NOERROR with 0 answers
        header = struct.pack("!HHHHHH", txid, base_flags, 1, 0, 0, 0)
        return header + question

    try:
        rdata = socket.inet_aton(ip_address)
    except OSError:
        header = struct.pack("!HHHHHH", txid, base_flags | 0x0003, 1, 0, 0, 0)
        return header + question

    header = struct.pack("!HHHHHH", txid, base_flags, 1, 1, 0, 0)
    # Name pointer to offset 12 (0xC00C), Type A (1), Class IN (1), TTL 300, RDLENGTH 4
    answer = struct.pack("!HHHLH", 0xC00C, 1, 1, 300, 4) + rdata
    return header + question + answer


class _DnsUdpProtocol(asyncio.DatagramProtocol):
    def __init__(self, server: SyntheticDnsServer) -> None:
        self.server = server
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        resp = self.server.handle_packet(data)
        if resp and self.transport:
            self.transport.sendto(resp, addr)


class SyntheticDnsServer:
    """Zero-dependency synthetic DNS server backed by WorldLedger's DomainFate registry.

    Returns realistic public IPv4 addresses for active/cached/degraded domains and genuine
    NXDOMAIN (RCODE=3) for dead/unregistered domains — keeping guest /etc/hosts 100% clean.
    """

    def __init__(
        self,
        ledger: WorldLedger,
        event_bus: EventBus,
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> None:
        self.ledger = ledger
        self.event_bus = event_bus
        self.host = host
        self.requested_port = port
        self.bound_port: int = port
        self._transport: asyncio.DatagramTransport | None = None

    async def start(self) -> int:
        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(
            lambda: _DnsUdpProtocol(self),
            local_addr=(self.host, self.requested_port),
        )
        self._transport = transport
        sock = transport.get_extra_info("socket")
        if sock is not None:
            self.bound_port = int(sock.getsockname()[1])
        return self.bound_port

    async def stop(self) -> None:
        if self._transport is not None:
            self._transport.close()
            self._transport = None

    def handle_packet(self, packet: bytes) -> bytes | None:
        parsed = _parse_dns_query(packet)
        if parsed is None:
            return None
        txid, flags, domain, qtype, _qclass, q_end = parsed
        if not domain:
            return None
        fate = resolve_or_assign_fate(self.ledger, domain)
        ip = None if fate.fate == "dead_nxdomain" else fate.ip_address
        vtime = self.ledger.get_virtual_time()
        ev = self.ledger.add_sim_event(
            SimEvent(
                virtual_time=vtime,
                category="proxy.dns",
                title=f"DNS {domain} -> {ip or 'NXDOMAIN'}",
                payload={"domain": domain, "qtype": qtype, "result": ip or "NXDOMAIN", "fate": fate.fate},
            )
        )
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.event_bus.publish(ev))
        except RuntimeError:
            pass
        return _build_dns_response(packet, txid, flags, q_end, ip, qtype)

    def resolve_host_sync(self, domain: str) -> dict[str, Any]:
        fate = resolve_or_assign_fate(self.ledger, domain)
        return {
            "domain": domain,
            "nxdomain": fate.fate == "dead_nxdomain",
            "ip_address": None if fate.fate == "dead_nxdomain" else fate.ip_address,
            "fate": fate.fate,
        }
