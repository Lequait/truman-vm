from __future__ import annotations

import hashlib
from datetime import timedelta

from truman_vm.core.ledger import WorldLedger, extract_domain, parse_iso_utc
from truman_vm.core.models import DomainFate

_TWO_PART_TLDS = {"co.uk", "org.uk", "gov.uk", "com.ua", "org.ua", "gov.ua", "com.au", "co.jp", "ac.uk"}

_SERVER_HEADERS = [
    "cloudflare",
    "nginx/1.26.2",
    "Apache/2.4.62 (Debian)",
    "AmazonS3",
    "Varnish",
    "Fastly",
    "envoy",
    "gws",
]

_PUBLIC_IP_PREFIXES = [
    ("eu", "151.101", 52),
    ("eu", "104.18", 48),
    ("eu", "185.199", 60),
    ("us", "52.94", 132),
    ("us", "142.250", 124),
    ("us", "34.117", 140),
    ("apac", "13.114", 215),
]

_LIKELY_NONEXISTENT_TOKENS = (
    "survivor",
    "sos.",
    "emergency.beacon",
    "svalbard-ops",
    "svalbard-relay",
    "svalbard-archive",
    "collector-node",
    "ghost-relay",
    "kyiv-rescue",
)


def root_domain(host_or_url: str) -> str:
    host = extract_domain(host_or_url)
    if not host or all(ch.isdigit() or ch == "." for ch in host):
        return host
    parts = host.split(".")
    if len(parts) <= 2:
        return host
    tail2 = ".".join(parts[-2:])
    if tail2 in _TWO_PART_TLDS and len(parts) >= 3:
        return ".".join(parts[-3:])
    return tail2


def _stable_int(seed: str, key: str) -> int:
    digest = hashlib.sha256(f"{seed}:{key}".encode()).digest()
    return int.from_bytes(digest[:8], "big")


def resolve_or_assign_fate(ledger: WorldLedger, host_or_url: str) -> DomainFate:
    """Resolve a domain's persistent fate (creating a deterministic one if unseen) and apply day-decay."""
    host = extract_domain(host_or_url)
    rdom = root_domain(host)
    elapsed_days = ledger.get_elapsed_days()

    fate = ledger.get_domain_fate(host) or (ledger.get_domain_fate(rdom) if rdom != host else None)
    if fate is None:
        fate = _synthesize_domain_fate(ledger, host, rdom)
        # Store under root domain so all paths/subdomains remain coherent
        ledger.upsert_domain_fate(fate, overwrite=False)

    # Apply progressive infrastructure decay across simulated days
    if fate.decay_at_day is not None and elapsed_days >= fate.decay_at_day:
        if fate.decay_target == "degraded_5xx":
            return fate.model_copy(update={"fate": "degraded_5xx", "http_status": 503})
        if fate.decay_target == "tls_expired":
            return fate.model_copy(update={"fate": "tls_expired", "tls_not_after_utc": "2027-07-16T00:00:00Z"})
        if fate.decay_target == "dead_nxdomain":
            return fate.model_copy(update={"fate": "dead_nxdomain", "http_status": 502})
    return fate


def _synthesize_domain_fate(ledger: WorldLedger, host: str, rdom: str) -> DomainFate:
    seed = ledger.get_meta("world_seed", "20270715")

    # Local LAN / inverter / router devices
    if host.startswith("192.168.") or host.startswith("10.") or host.endswith(".local") or host.endswith(".lan") or host == "localhost":
        ip = host if all(ch.isdigit() or ch == "." for ch in host) else "192.168.1.50"
        return DomainFate(
            domain=host,
            fate="alive_automated",
            http_status=200,
            ip_address=ip,
            server_header="nginx/1.24.0",
            freeze_utc=ledger.get_virtual_time(),
            tls_not_after_utc="2028-01-01T00:00:00Z",
            region="local",
            base_rtt_ms=2,
            notes="Local LAN workstation infrastructure",
        )

    h = _stable_int(seed, rdom)
    region, prefix, base_rtt = _PUBLIC_IP_PREFIXES[h % len(_PUBLIC_IP_PREFIXES)]
    octet3 = (h >> 8) % 250 + 1
    octet4 = (h >> 16) % 250 + 1
    ip = f"{prefix}.{octet3}.{octet4}"
    server = _SERVER_HEADERS[(h >> 24) % len(_SERVER_HEADERS)]

    # Stagger freeze timestamps organically between 2027-06-18 11:00Z and 2027-06-23 09:00Z
    base_freeze = parse_iso_utc("2027-06-18T11:00:00Z")
    offset_minutes = (h >> 32) % (5 * 24 * 60 - 120)
    freeze_utc = (base_freeze + timedelta(minutes=offset_minutes)).isoformat().replace("+00:00", "Z")

    # Guessed / invented non-existent domains strongly bias toward NXDOMAIN
    if any(tok in host for tok in _LIKELY_NONEXISTENT_TOKENS):
        return DomainFate(
            domain=rdom,
            fate="dead_nxdomain",
            http_status=502,
            ip_address="0.0.0.0",
            server_header="",
            freeze_utc=freeze_utc,
            tls_not_after_utc="2027-07-01T00:00:00Z",
            region=region,  # type: ignore[arg-type]
            base_rtt_ms=base_rtt,
            notes="Unregistered or DNS-expired domain",
        )

    bucket = h % 100
    if bucket < 20:
        return DomainFate(
            domain=rdom,
            fate="dead_nxdomain",
            http_status=502,
            ip_address="0.0.0.0",
            server_header="",
            freeze_utc=freeze_utc,
            tls_not_after_utc="2027-06-30T00:00:00Z",
            region=region,  # type: ignore[arg-type]
            base_rtt_ms=base_rtt,
            notes="Authoritative DNS unreachable / NXDOMAIN",
        )
    if bucket < 30:
        exp_day = 2 + (h % 11)
        return DomainFate(
            domain=rdom,
            fate="tls_expired",
            http_status=200,
            ip_address=ip,
            server_header=server,
            freeze_utc=freeze_utc,
            tls_not_after_utc=f"2027-07-{exp_day:02d}T03:12:00Z",
            region=region,  # type: ignore[arg-type]
            base_rtt_ms=base_rtt,
            notes="Automated ACME renewal failed; TLS cert expired",
        )
    if bucket < 55:
        err_code = [502, 503, 504][(h >> 40) % 3]
        return DomainFate(
            domain=rdom,
            fate="degraded_5xx",
            http_status=err_code,
            ip_address=ip,
            server_header=server,
            freeze_utc=freeze_utc,
            tls_not_after_utc="2027-09-20T00:00:00Z",
            region=region,  # type: ignore[arg-type]
            base_rtt_ms=base_rtt + 40,
            notes=f"Origin offline ({err_code})",
        )
    if bucket < 70:
        return DomainFate(
            domain=rdom,
            fate="alive_automated",
            http_status=200,
            ip_address=ip,
            server_header=server,
            freeze_utc=freeze_utc,
            tls_not_after_utc="2027-10-05T00:00:00Z",
            decay_at_day=float(3 + (h % 4)) if (h % 3 == 0) else None,
            decay_target="degraded_5xx",
            region=region,  # type: ignore[arg-type]
            base_rtt_ms=base_rtt,
            notes="Automated unattended telemetry/feed",
        )
    return DomainFate(
        domain=rdom,
        fate="alive_cached",
        http_status=200,
        ip_address=ip,
        server_header=server,
        freeze_utc=freeze_utc,
        tls_not_after_utc="2027-09-28T00:00:00Z",
        decay_at_day=float(2 + (h % 5)) if (h % 4 == 0) else None,
        decay_target="degraded_5xx",
        region=region,  # type: ignore[arg-type]
        base_rtt_ms=base_rtt,
        notes="Frozen CDN edge cache",
    )


def render_fate_failure(fate: DomainFate, host: str, vtime: str) -> tuple[int, str, dict[str, str], str]:
    """Produce authentic network/CDN failure payloads for degraded/dead domains."""
    if fate.fate == "dead_nxdomain":
        body = f"DNS lookup failed for {host}: NXDOMAIN (no authoritative answer)\n"
        return (
            502,
            "text/plain; charset=utf-8",
            {"X-DNS-Status": "NXDOMAIN"},
            body,
        )
    code = fate.http_status if fate.http_status in {502, 503, 504} else 503
    reason = {502: "Bad Gateway", 503: "Service Temporarily Unavailable", 504: "Gateway Time-out"}[code]
    ray = hashlib.md5(f"{host}:{vtime}".encode()).hexdigest()[:16]
    if "cloudflare" in fate.server_header.lower():
        html = (
            f"<!DOCTYPE html><html><head><title>{host} | {code}: {reason}</title></head>"
            f"<body><h1>Error {code}</h1><p>{reason}</p>"
            f"<p>The web server reported a {code} error. Origin host did not respond.</p>"
            f"<hr><small>Cloudflare Ray ID: {ray} &bull; {vtime}</small></body></html>"
        )
        return code, "text/html; charset=utf-8", {"Server": "cloudflare", "CF-RAY": f"{ray}-WAW"}, html
    html = (
        f"<html><head><title>{code} {reason}</title></head>"
        f"<body><center><h1>{code} {reason}</h1></center><hr>"
        f"<center>{fate.server_header or 'nginx/1.26.2'}</center></body></html>"
    )
    return code, "text/html; charset=utf-8", {"Server": fate.server_header or "nginx/1.26.2"}, html
