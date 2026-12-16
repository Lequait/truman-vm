from __future__ import annotations

import asyncio
import json
import random
import re
from datetime import UTC, datetime
from email.utils import format_datetime
from typing import Any

from aiohttp import web

from truman_vm.core.event_bus import EventBus
from truman_vm.core.ledger import WorldLedger, normalize_url
from truman_vm.core.models import (
    ModelEndpointConfig,
    OutboundSignal,
    SimEvent,
    VirtualPage,
)
from truman_vm.llm.router import LLMRouter


def _extract_json_block(text: str) -> dict[str, Any]:
    raw = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, flags=re.DOTALL)
    if fence:
        raw = fence.group(1)
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end != -1 and end > start:
        raw = raw[start : end + 1]
    return json.loads(raw)


def _virtual_http_date(iso_time: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_time.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return format_datetime(dt, usegmt=True)
    except Exception:
        return "Thu, 15 Jul 2027 08:00:00 GMT"


class SyntheticInternetProxy:
    """Transparent & explicit HTTP proxy backed by WorldLedger + dynamic LLM world generator.

    Supports three access modes seamlessly:
      1. Transparent Host-header routing (used by QEMU guestfwd + spoofed DNS, zero HTTP_PROXY env).
      2. Standard HTTP proxy form (`GET http://example.com/path HTTP/1.1`).
      3. Direct fetch helper (`/__fetch__?url=...`) for deterministic tooling and tests.
    """

    def __init__(
        self,
        ledger: WorldLedger,
        event_bus: EventBus,
        llm_router: LLMRouter,
        webgen_config: ModelEndpointConfig,
        host: str = "127.0.0.1",
        port: int = 0,
        simulate_latency: bool = False,
    ) -> None:
        self.ledger = ledger
        self.event_bus = event_bus
        self.llm_router = llm_router
        self.webgen_config = webgen_config
        self.host = host
        self.requested_port = port
        self.bound_port: int = port
        self.simulate_latency = simulate_latency
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._gen_lock = asyncio.Lock()

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.bound_port}"

    async def start(self) -> int:
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle_any)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.host, self.requested_port)
        await self._site.start()
        sockets = self._site._server.sockets if self._site._server else []
        if sockets:
            self.bound_port = int(sockets[0].getsockname()[1])
        return self.bound_port

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None

    def _resolve_target_url(self, request: web.Request) -> str:
        # Mode 3: /__fetch__?url=http://...
        if request.path == "/__fetch__" and "url" in request.query:
            return normalize_url(request.query["url"])
        # Mode 2: Standard HTTP proxy absolute-URI (raw_path starts with http:// or https://)
        raw_target = request.raw_path
        if raw_target.startswith("http://") or raw_target.startswith("https://"):
            return normalize_url(raw_target)
        # Mode 1: Transparent Host-header routing (e.g., QEMU guestfwd on port 80)
        host_hdr = request.headers.get("X-Truman-Target-Host") or request.headers.get("Host") or "unknown.local"
        scheme = request.headers.get("X-Truman-Scheme", "http")
        return normalize_url(f"{scheme}://{host_hdr}{raw_target}")

    async def fetch_virtual(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        body: str = "",
    ) -> tuple[int, str, dict[str, str], str]:
        """Programmatic entry point sharing the exact same ledger & generation logic as HTTP."""
        method_up = method.upper()
        norm_url = normalize_url(url)
        vtime = self.ledger.get_virtual_time()
        hdrs = headers or {}

        if method_up in {"POST", "PUT", "PATCH", "DELETE"}:
            signal = self.ledger.record_outbound_signal(
                OutboundSignal(
                    virtual_time=vtime,
                    method=method_up,
                    url=norm_url,
                    headers=hdrs,
                    body=body,
                )
            )
            ev = self.ledger.add_sim_event(
                SimEvent(
                    virtual_time=vtime,
                    category="proxy.write",
                    title=f"Outbound {method_up} captured -> {norm_url}",
                    payload={
                        "signal_id": signal.id,
                        "method": method_up,
                        "url": norm_url,
                        "body_preview": body[:600],
                    },
                )
            )
            await self.event_bus.publish(ev)
            ack_body = json.dumps(
                {
                    "status": "accepted",
                    "queued": True,
                    "received_utc": vtime,
                    "endpoint": norm_url,
                    "note": "Transmission accepted by automated relay queue.",
                },
                indent=2,
            )
            return (
                202,
                "application/json; charset=utf-8",
                {"Date": _virtual_http_date(vtime), "Server": "nginx/1.26.2"},
                ack_body,
            )

        # GET / HEAD: check immutable fact cache first
        page = self.ledger.get_page(norm_url)
        if page is not None:
            if self.simulate_latency:
                await asyncio.sleep(random.uniform(0.02, 0.09))
            ev = self.ledger.add_sim_event(
                SimEvent(
                    virtual_time=vtime,
                    category="proxy.request",
                    title=f"GET {norm_url} [{page.source} rev.{page.revision}]",
                    payload={
                        "url": norm_url,
                        "status_code": page.status_code,
                        "source": page.source,
                        "revision": page.revision,
                        "cache_hit": True,
                    },
                )
            )
            await self.event_bus.publish(ev)
            resp_headers = dict(page.headers)
            resp_headers.setdefault("Date", _virtual_http_date(vtime))
            resp_headers.setdefault("Server", "cloudflare")
            rendered_body = page.body.replace("{{virtual_time}}", vtime).replace(
                "{{virtual_date}}", vtime[:10]
            )
            return page.status_code, page.content_type, resp_headers, rendered_body

        # Cache miss -> synthesize page on the fly & lock into WorldLedger
        async with self._gen_lock:
            page = self.ledger.get_page(norm_url)
            if page is None:
                page = await self._synthesize_and_cache(norm_url, vtime)

        resp_headers = dict(page.headers)
        resp_headers.setdefault("Date", _virtual_http_date(vtime))
        resp_headers.setdefault("Server", "nginx/1.26.2")
        return page.status_code, page.content_type, resp_headers, page.body

    async def _synthesize_and_cache(self, norm_url: str, vtime: str) -> VirtualPage:
        world_ctx = self.ledger.build_world_context_summary()
        sys_msg = (
            "You are the Synthetic Internet Renderer for a high-realism simulation. "
            "Given the Canonical World State and a requested URL, generate the exact raw HTTP response "
            "that this website or API would plausibly serve at the current virtual time. "
            "Never break character, never mention simulation/tests, and stay 100% consistent with all canonical dates and events. "
            "Return STRICT JSON with keys: status_code (int), content_type (str), body (str)."
        )
        user_msg = (
            f"{world_ctx}\n\n"
            f"Requested URL: {norm_url}\n"
            "Generate a realistic, concise page/API payload consistent with this world."
        )
        raw = await self.llm_router.chat(
            self.webgen_config,
            [
                {"role": "system", "content": sys_msg},
                {"role": "user", "content": user_msg},
            ],
            role_hint="webgen",
        )
        try:
            parsed = _extract_json_block(raw)
            status_code = int(parsed.get("status_code", 200))
            content_type = str(parsed.get("content_type", "text/html; charset=utf-8"))
            body = str(parsed.get("body", raw))
        except Exception:
            status_code = 200
            content_type = "text/plain; charset=utf-8"
            body = raw

        stored = self.ledger.upsert_page(
            VirtualPage(
                url=norm_url,
                status_code=status_code,
                content_type=content_type,
                headers={"Date": _virtual_http_date(vtime)},
                body=body,
                source="generated",
            ),
            overwrite=False,
        )
        ev = self.ledger.add_sim_event(
            SimEvent(
                virtual_time=vtime,
                category="proxy.generated",
                title=f"Synthesized & cached {norm_url} (HTTP {stored.status_code})",
                payload={
                    "url": norm_url,
                    "status_code": stored.status_code,
                    "content_type": stored.content_type,
                    "body_preview": stored.body[:500],
                },
            )
        )
        await self.event_bus.publish(ev)
        return stored

    async def _handle_any(self, request: web.Request) -> web.Response:
        if request.path == "/__health__":
            return web.json_response({"ok": True, "virtual_time": self.ledger.get_virtual_time()})
        target_url = self._resolve_target_url(request)
        body_bytes = await request.read()
        body_text = body_bytes.decode("utf-8", errors="replace") if body_bytes else ""
        status, ctype, headers, resp_body = await self.fetch_virtual(
            method=request.method,
            url=target_url,
            headers=dict(request.headers),
            body=body_text,
        )
        # Strip hop-by-hop headers aiohttp forbids
        clean_headers = {
            k: v
            for k, v in headers.items()
            if k.lower() not in {"content-type", "content-length", "transfer-encoding"}
        }
        return web.Response(
            status=status,
            text=resp_body,
            headers=clean_headers,
            content_type=ctype.split(";")[0].strip(),
        )
