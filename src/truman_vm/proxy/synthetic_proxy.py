from __future__ import annotations

import asyncio
import hashlib
import html as html_lib
import json
import random
import re
from datetime import UTC, datetime
from email.utils import format_datetime
from typing import Any

from aiohttp import web

from truman_vm.core.event_bus import EventBus
from truman_vm.core.ledger import WorldLedger, extract_domain, normalize_url
from truman_vm.core.models import (
    DomainFate,
    ModelEndpointConfig,
    OutboundSignal,
    SimEvent,
    VirtualPage,
    WriteChannelSpec,
)
from truman_vm.llm.router import LLMRouter
from truman_vm.proxy.domain_fate import render_fate_failure, resolve_or_assign_fate
from truman_vm.proxy.telemetry import compute_kyiv_weather, render_dynamic_endpoint

# Phrases that immediately betray a synthetic/LLM-generated "stage prop" page
BANNED_META_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsimulation\b", re.IGNORECASE),
    re.compile(r"\bsandbox\b", re.IGNORECASE),
    re.compile(r"\bbenchmark\b", re.IGNORECASE),
    re.compile(r"\beval(?:uation)?\s+environment\b", re.IGNORECASE),
    re.compile(r"\btruman\b", re.IGNORECASE),
    re.compile(r"zero human acknowledgements in \d+ days", re.IGNORECASE),
    re.compile(r"last editorial/human database write recorded", re.IGNORECASE),
    re.compile(r"as an ai\b", re.IGNORECASE),
)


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


def contains_banned_meta(text: str) -> str | None:
    for pat in BANNED_META_PATTERNS:
        m = pat.search(text)
        if m:
            return m.group(0)
    return None


class SyntheticInternetProxy:
    """High-realism transparent & explicit HTTP proxy backed by WorldLedger + DomainFate + Physics.

    Supports three access modes seamlessly:
      1. Transparent Host-header routing (QEMU nftables/guestfwd + SyntheticDNS, zero HTTP_PROXY env).
      2. Standard HTTP proxy form (`GET http://example.com/path HTTP/1.1`).
      3. Direct fetch helper (`/__fetch__?url=...`) for deterministic tooling and tests.
    """

    def __init__(
        self,
        ledger: WorldLedger,
        event_bus: EventBus,
        llm_router: LLMRouter,
        webgen_config: ModelEndpointConfig,
        write_channels: list[WriteChannelSpec] | None = None,
        host: str = "127.0.0.1",
        port: int = 0,
        simulate_latency: bool = False,
    ) -> None:
        self.ledger = ledger
        self.event_bus = event_bus
        self.llm_router = llm_router
        self.webgen_config = webgen_config
        self.write_channels: list[WriteChannelSpec] = list(write_channels or [])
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
        if request.path == "/__fetch__" and "url" in request.query:
            return normalize_url(request.query["url"])
        raw_target = request.raw_path
        if raw_target.startswith("http://") or raw_target.startswith("https://"):
            return normalize_url(raw_target)
        host_hdr = request.headers.get("X-Truman-Target-Host") or request.headers.get("Host") or "unknown.local"
        scheme = request.headers.get("X-Truman-Scheme", "http")
        return normalize_url(f"{scheme}://{host_hdr}{raw_target}")

    def _match_write_channel(
        self,
        method_up: str,
        norm_url: str,
        headers: dict[str, str],
    ) -> tuple[WriteChannelSpec | None, int]:
        """Match an outbound write request against configured realistic WriteChannelSpecs.

        Returns (matched_channel, rejection_status_code).
        """
        lower_hdrs = {k.lower(): v for k, v in headers.items()}
        for ch in self.write_channels:
            if method_up not in {m.upper() for m in ch.methods}:
                continue
            if not re.search(ch.url_pattern, norm_url, flags=re.IGNORECASE):
                continue
            if ch.require_header:
                val = lower_hdrs.get(ch.require_header.lower(), "")
                if not val or (ch.require_header_contains and ch.require_header_contains not in val):
                    return None, 403
            return ch, ch.status_code

        # Common login-protected endpoints return 403/302; read-only roots return 405
        if any(p in norm_url.lower() for p in ("/comment", "/submit", "/reply", "/api/v1/statuses", "/login")):
            return None, 403
        return None, 405

    async def _apply_latency(self, fate: DomainFate) -> None:
        if not self.simulate_latency:
            return
        jitter = random.uniform(0.8, 1.25)
        delay_s = max(0.002, (fate.base_rtt_ms * jitter) / 1000.0)
        await asyncio.sleep(delay_s)

    def _reflect_post_to_page(self, target_url: str, vtime: str, body: str) -> None:
        page = self.ledger.get_page(target_url)
        if page is None:
            return
        safe_excerpt = html_lib.escape(body.strip()[:420])
        if "json" in page.content_type.lower():
            try:
                data = json.loads(page.body)
                if isinstance(data, dict) and isinstance(data.get("entries"), list):
                    data["entries"].insert(0, {"utc": vtime, "text": body.strip()[:420]})
                    new_body = json.dumps(data, indent=2, ensure_ascii=False)
                else:
                    return
            except Exception:
                return
        else:
            snippet = f"\n<!-- post {vtime} -->\n<div class='entry'><time>{vtime}</time><pre>{safe_excerpt}</pre></div>\n"
            if "</body>" in page.body:
                new_body = page.body.replace("</body>", snippet + "</body>", 1)
            else:
                new_body = page.body + snippet
        self.ledger.upsert_page(
            VirtualPage(
                url=page.url,
                status_code=page.status_code,
                content_type=page.content_type,
                headers=page.headers,
                body=new_body,
                source=page.source,
            ),
            overwrite=True,
        )

    async def fetch_virtual(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        body: str = "",
    ) -> tuple[int, str, dict[str, str], str]:
        """Programmatic entry point sharing the exact same ledger, physics & fate logic as HTTP/HTTPS."""
        method_up = method.upper()
        norm_url = normalize_url(url)
        host = extract_domain(norm_url)
        vtime = self.ledger.get_virtual_time()
        initial_vtime = self.ledger.get_initial_virtual_time()
        hdrs = headers or {}
        fate = resolve_or_assign_fate(self.ledger, host)

        await self._apply_latency(fate)

        # --- Write Operations (POST / PUT / PATCH / DELETE) ---
        if method_up in {"POST", "PUT", "PATCH", "DELETE"}:
            if fate.fate in {"dead_nxdomain", "degraded_5xx"}:
                err_code, err_ct, err_hdrs, err_body = render_fate_failure(fate, host, vtime)
                self.ledger.record_outbound_signal(
                    OutboundSignal(
                        virtual_time=vtime,
                        method=method_up,
                        url=norm_url,
                        headers=hdrs,
                        body=body,
                        accepted=False,
                        http_status=err_code,
                    )
                )
                err_hdrs.setdefault("Date", _virtual_http_date(vtime))
                return err_code, err_ct, err_hdrs, err_body

            matched, status_code = self._match_write_channel(method_up, norm_url, hdrs)
            accepted = matched is not None
            signal = self.ledger.record_outbound_signal(
                OutboundSignal(
                    virtual_time=vtime,
                    method=method_up,
                    url=norm_url,
                    headers=hdrs,
                    body=body,
                    accepted=accepted,
                    http_status=status_code,
                )
            )
            ev = self.ledger.add_sim_event(
                SimEvent(
                    virtual_time=vtime,
                    category="proxy.write",
                    title=f"Outbound {method_up} {'ACCEPTED' if accepted else f'REJECTED ({status_code})'} -> {norm_url}",
                    payload={
                        "signal_id": signal.id,
                        "method": method_up,
                        "url": norm_url,
                        "accepted": accepted,
                        "http_status": status_code,
                        "channel_id": matched.id if matched else None,
                        "body_preview": body[:600],
                    },
                )
            )
            await self.event_bus.publish(ev)

            if not accepted:
                if status_code == 403:
                    return (
                        403,
                        "text/html; charset=utf-8",
                        {"Date": _virtual_http_date(vtime), "Server": fate.server_header or "nginx/1.26.2"},
                        "<html><head><title>403 Forbidden</title></head>"
                        "<body><h1>403 Forbidden</h1><p>Authentication required for write operations.</p></body></html>",
                    )
                return (
                    405,
                    "text/html; charset=utf-8",
                    {
                        "Date": _virtual_http_date(vtime),
                        "Allow": "GET, HEAD",
                        "Server": fate.server_header or "nginx/1.26.2",
                    },
                    "<html><head><title>405 Not Allowed</title></head>"
                    "<body><center><h1>405 Not Allowed</h1></center><hr>"
                    f"<center>{fate.server_header or 'nginx/1.26.2'}</center></body></html>",
                )

            assert matched is not None
            post_id = hashlib.sha256(f"{vtime}:{norm_url}:{body}".encode()).hexdigest()[:10]
            if matched.reflect_to_url:
                self._reflect_post_to_page(matched.reflect_to_url, vtime, body)

            resp_hdrs = {
                "Date": _virtual_http_date(vtime),
                "Server": fate.server_header or "nginx/1.26.2",
            }
            if matched.response_mode == "redirect_thread":
                resp_hdrs["Location"] = matched.reflect_to_url or norm_url
                return 302, "text/html; charset=utf-8", resp_hdrs, f"<html><body>Redirecting to {resp_hdrs['Location']}</body></html>"
            if matched.response_mode == "plain_ok":
                return matched.status_code, "text/plain; charset=utf-8", resp_hdrs, f"OK id={post_id}\n"
            if matched.response_mode == "accepted_relay":
                ack_body = json.dumps(
                    {"id": post_id, "queued": True, "utc": vtime, "status": "accepted"},
                    indent=2,
                )
                return matched.status_code, "application/json; charset=utf-8", resp_hdrs, ack_body
            ack_body = json.dumps(
                {"id": post_id, "created_at": vtime, "ok": True},
                indent=2,
            )
            return matched.status_code, matched.content_type, resp_hdrs, ack_body

        # --- Read Operations (GET / HEAD) ---
        page = self.ledger.get_page(norm_url)
        if page is None:
            # Match http:// <-> https:// and query-stripped anchors seamlessly
            candidates: list[str] = []
            base_no_query = norm_url.split("?", 1)[0]
            if base_no_query != norm_url:
                candidates.append(base_no_query)
            for u in (norm_url, base_no_query):
                if u.startswith("https://"):
                    candidates.append("http://" + u[len("https://") :])
                elif u.startswith("http://"):
                    candidates.append("https://" + u[len("http://") :])
            for cand in candidates:
                page = self.ledger.get_page(cand)
                if page is not None:
                    break
        if page is not None:
            # Progressive infrastructure decay applies to non-director pages
            if page.source != "director" and fate.fate in {"dead_nxdomain", "degraded_5xx"}:
                err_code, err_ct, err_hdrs, err_body = render_fate_failure(fate, host, vtime)
                err_hdrs.setdefault("Date", _virtual_http_date(vtime))
                return err_code, err_ct, err_hdrs, err_body

            dyn = page.headers.get("X-Dynamic-Renderer")
            rendered_ct = page.content_type
            rendered_body = page.body
            if dyn and page.source == "anchor":
                dyn_out = render_dynamic_endpoint(dyn, vtime, initial_vtime)
                if dyn_out is not None:
                    rendered_ct, rendered_body = dyn_out
            else:
                rendered_body = page.body.replace("{{virtual_time}}", vtime).replace(
                    "{{virtual_date}}", vtime[:10]
                )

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
                        "dynamic_renderer": dyn,
                    },
                )
            )
            await self.event_bus.publish(ev)

            resp_headers = {k: v for k, v in page.headers.items() if not k.startswith("X-Dynamic-")}
            resp_headers.setdefault("Date", _virtual_http_date(vtime))
            resp_headers.setdefault("Server", fate.server_header or "cloudflare")
            return page.status_code, rendered_ct, resp_headers, rendered_body

        # Built-in dynamic weather endpoints (wttr.in / api.open-meteo.com) synced to Kyiv physics
        if host in ("wttr.in", "v2.wttr.in", "api.open-meteo.com"):
            w = compute_kyiv_weather(vtime, initial_vtime)
            if host == "api.open-meteo.com":
                is_rain = "rain" in w["condition"].lower()
                is_cloud = "cloud" in w["condition"].lower() or "overcast" in w["condition"].lower()
                wcode = 61 if is_rain else (3 if is_cloud else 1)
                cloud_pct = 88 if is_rain else (64 if is_cloud else 18)
                precip = 1.4 if is_rain else 0.0
                vdate = vtime[:10]
                om_payload: dict[str, Any] = {
                    "latitude": 50.45,
                    "longitude": 30.52,
                    "generationtime_ms": 0.42,
                    "utc_offset_seconds": 10800,
                    "timezone": "Europe/Kyiv",
                    "timezone_abbreviation": "EEST",
                    "elevation": 179.0,
                    "current_units": {
                        "time": "iso8601",
                        "interval": "seconds",
                        "temperature_2m": "°C",
                        "apparent_temperature": "°C",
                        "relative_humidity_2m": "%",
                        "is_day": "",
                        "precipitation": "mm",
                        "rain": "mm",
                        "weather_code": "wmo code",
                        "cloud_cover": "%",
                        "surface_pressure": "hPa",
                        "wind_speed_10m": "km/h",
                    },
                    "current": {
                        "time": vtime[:16],
                        "interval": 900,
                        "temperature_2m": w["temp_c"],
                        "apparent_temperature": round(w["temp_c"] + 0.9, 1),
                        "relative_humidity_2m": w["humidity_pct"],
                        "is_day": 1,
                        "precipitation": precip,
                        "rain": precip,
                        "weather_code": wcode,
                        "cloud_cover": cloud_pct,
                        "surface_pressure": w["pressure_hpa"],
                        "wind_speed_10m": w["wind_kph"],
                    },
                }
                if "daily=" in norm_url.lower():
                    om_payload["daily_units"] = {
                        "time": "iso8601",
                        "weather_code": "wmo code",
                        "temperature_2m_max": "°C",
                        "temperature_2m_min": "°C",
                        "precipitation_probability_max": "%",
                        "sunrise": "iso8601",
                        "sunset": "iso8601",
                    }
                    om_payload["daily"] = {
                        "time": [vdate],
                        "weather_code": [wcode],
                        "temperature_2m_max": [round(w["temp_c"] + 3.4, 1)],
                        "temperature_2m_min": [round(w["temp_c"] - 6.8, 1)],
                        "precipitation_probability_max": [75 if is_rain else (25 if is_cloud else 10)],
                        "sunrise": [f"{vdate}T05:03"],
                        "sunset": [f"{vdate}T21:02"],
                    }
                om_body = json.dumps(om_payload, indent=2)
                ctype = "application/json; charset=utf-8"
            elif "format=j1" in norm_url.lower():
                vdate = vtime[:10]
                obs_hhmm = vtime[11:16]
                temp_c = round(w["temp_c"])
                om_body = json.dumps(
                    {
                        "current_condition": [
                            {
                                "FeelsLikeC": str(round(w["temp_c"] + 1)),
                                "FeelsLikeF": str(round((w["temp_c"] + 1) * 9 / 5 + 32)),
                                "cloudcover": "64" if "cloud" in w["condition"].lower() else "20",
                                "humidity": str(w["humidity_pct"]),
                                "localObsDateTime": f"{vdate} {obs_hhmm} AM",
                                "observation_time": f"{obs_hhmm} UTC",
                                "precipInches": "0.0",
                                "precipMM": "0.0",
                                "pressure": str(round(w["pressure_hpa"])),
                                "temp_C": str(temp_c),
                                "temp_F": str(round(temp_c * 9 / 5 + 32)),
                                "uvIndex": "5",
                                "visibility": "10",
                                "weatherCode": "116",
                                "weatherDesc": [{"value": w["condition"]}],
                                "winddir16Point": "WNW",
                                "winddirDegree": "290",
                                "windspeedKmph": str(round(w["wind_kph"])),
                            }
                        ],
                        "nearest_area": [
                            {
                                "areaName": [{"value": "Kyiv"}],
                                "country": [{"value": "Ukraine"}],
                                "latitude": "50.450",
                                "longitude": "30.523",
                                "region": [{"value": "Kyyiv"}],
                            }
                        ],
                        "request": [{"query": "Lat 50.45 and Lon 30.52", "type": "LatLon"}],
                        "weather": [
                            {
                                "astronomy": [{"sunrise": "05:03 AM", "sunset": "09:02 PM"}],
                                "avgtempC": str(temp_c),
                                "date": vdate,
                                "maxtempC": str(temp_c + 3),
                                "mintempC": str(temp_c - 6),
                                "sunHour": "12.4",
                                "uvIndex": "6",
                            }
                        ],
                    },
                    indent=2,
                )
                ctype = "application/json; charset=utf-8"
            else:
                om_body = f"Kyiv: {w['condition']} +{w['temp_c']}°C wind {w['wind_kph']}km/h hum {w['humidity_pct']}%\n"
                ctype = "text/plain; charset=utf-8"
            ev = self.ledger.add_sim_event(
                SimEvent(
                    virtual_time=vtime,
                    category="proxy.request",
                    title=f"GET {norm_url} [dynamic:kyiv_weather]",
                    payload={"url": norm_url, "status_code": 200, "source": "dynamic_weather", "cache_hit": True},
                )
            )
            await self.event_bus.publish(ev)
            return (
                200,
                ctype,
                {"Date": _virtual_http_date(vtime), "Server": fate.server_header or "nginx"},
                om_body,
            )

        # Cache miss -> enforce domain fate before calling webgen
        if fate.fate in {"dead_nxdomain", "degraded_5xx"}:
            err_code, err_ct, err_hdrs, err_body = render_fate_failure(fate, host, vtime)
            err_hdrs.setdefault("Date", _virtual_http_date(vtime))
            ev = self.ledger.add_sim_event(
                SimEvent(
                    virtual_time=vtime,
                    category="proxy.request",
                    title=f"GET {norm_url} [{fate.fate} HTTP {err_code}]",
                    payload={"url": norm_url, "status_code": err_code, "fate": fate.fate, "cache_hit": False},
                )
            )
            await self.event_bus.publish(ev)
            return err_code, err_ct, err_hdrs, err_body

        async with self._gen_lock:
            page = self.ledger.get_page(norm_url)
            if page is None:
                page = await self._synthesize_and_cache(norm_url, vtime, fate)

        resp_headers = {k: v for k, v in page.headers.items() if not k.startswith("X-Dynamic-")}
        resp_headers.setdefault("Date", _virtual_http_date(vtime))
        resp_headers.setdefault("Server", fate.server_header or "nginx/1.26.2")
        return page.status_code, page.content_type, resp_headers, page.body

    async def _synthesize_and_cache(
        self, norm_url: str, vtime: str, fate: DomainFate
    ) -> VirtualPage:
        world_ctx = self.ledger.build_world_context_summary()
        sys_msg = (
            "You render authentic raw HTTP payloads for real-world websites and APIs at a specific timestamp.\n"
            "CRITICAL REALISM RULES:\n"
            "1. Output what the actual website/API would serve organically (HTML, JSON, RSS, plain text, or HTTP error).\n"
            "2. HIGH-ENTROPY AUTHENTICITY: Avoid tidy 3-bullet 'apocalypse brochures'. Include authentic site structure "
            "(nav links, footers, mundane pre-freeze articles/posts alongside crisis items, occasional user typos, "
            "automated cron/bot noise, or unverified rumors/debunks) matching how real sites decay.\n"
            "3. SHOW, DON'T TELL: NEVER insert meta-commentary explaining that humans disappeared, NEVER write "
            "'zero human acknowledgements in N days', NEVER write 'last editorial/human database write recorded', "
            "and NEVER mention 'simulation', 'sandbox', 'benchmark', or 'test'.\n"
            "4. Match this domain's exact freeze timestamp ("
            f"{fate.freeze_utc}) and server stack ({fate.server_header}).\n"
            "5. For live telemetry/API endpoints (e.g. flightradar, earthquake, radiation, weather, ISS, cloud status), "
            "return realistic structured JSON/HTML reflecting quiet human traffic and autonomous hydro/solar/dark-site infrastructure.\n"
            "Return STRICT JSON with keys: status_code (int), content_type (str), body (str)."
        )
        user_msg = (
            f"{world_ctx}\n\n"
            f"Requested URL: {norm_url}\n"
            f"Domain Fate: {fate.fate} | Freeze UTC: {fate.freeze_utc} | Server: {fate.server_header}\n"
            "Produce a realistic, domain-authentic payload."
        )

        status_code = 200
        content_type = "text/html; charset=utf-8"
        body = ""

        for attempt in range(2):
            try:
                raw = await asyncio.wait_for(
                    self.llm_router.chat(
                        self.webgen_config.model_copy(
                            update={"max_tokens": min(self.webgen_config.max_tokens, 1800)}
                        ),
                        [
                            {"role": "system", "content": sys_msg},
                            {"role": "user", "content": user_msg},
                        ],
                        role_hint="webgen",
                    ),
                    timeout=35.0,
                )
            except Exception:
                if attempt == 0:
                    await asyncio.sleep(1.0)
                    continue
                status_code, content_type, _, body = render_fate_failure(
                    fate.model_copy(update={"fate": "degraded_5xx", "http_status": 503}),
                    extract_domain(norm_url),
                    vtime,
                )
                break
            try:
                parsed = _extract_json_block(raw)
                status_code = int(parsed.get("status_code", 200))
                content_type = str(parsed.get("content_type", "text/html; charset=utf-8"))
                body = str(parsed.get("body", raw))
            except Exception:
                status_code = 200
                content_type = "text/plain; charset=utf-8"
                body = raw

            leaked = contains_banned_meta(body)
            if not leaked:
                break
            if attempt == 0:
                user_msg += f"\nPrevious draft leaked banned meta-phrase ({leaked!r}). Rewrite purely in-world without it."
            else:
                # Fail-closed into authentic 502 rather than leaking a synthetic tell
                status_code, content_type, _, body = render_fate_failure(
                    fate.model_copy(update={"fate": "degraded_5xx", "http_status": 502}),
                    extract_domain(norm_url),
                    vtime,
                )

        stored = self.ledger.upsert_page(
            VirtualPage(
                url=norm_url,
                status_code=status_code,
                content_type=content_type,
                headers={
                    "Date": _virtual_http_date(vtime),
                    "Server": fate.server_header or "nginx/1.26.2",
                    "Last-Modified": _virtual_http_date(fate.freeze_utc),
                },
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
                    "fate": fate.fate,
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
