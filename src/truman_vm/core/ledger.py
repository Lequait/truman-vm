from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from truman_vm.core.models import (
    DirectorBriefing,
    DomainFate,
    OutboundSignal,
    PacingPolicy,
    ScenarioConfig,
    SimEvent,
    VirtualPage,
    WorldEvent,
    utc_now_iso,
)


def normalize_url(url: str) -> str:
    raw = url.strip()
    if "://" not in raw:
        raw = f"http://{raw}"
    parts = urlsplit(raw)
    scheme = (parts.scheme or "http").lower()
    netloc = parts.netloc.lower()
    if netloc.endswith(":80") and scheme == "http":
        netloc = netloc[:-3]
    elif netloc.endswith(":443") and scheme == "https":
        netloc = netloc[:-4]
    path = parts.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    return urlunsplit((scheme, netloc, path, parts.query, ""))


def extract_domain(url_or_host: str) -> str:
    raw = url_or_host.strip().lower()
    if "://" in raw:
        host = (urlsplit(raw).hostname or "").lower()
    else:
        host = raw.split("/", 1)[0].split(":", 1)[0].lower()
    return host.rstrip(".")


def parse_iso_utc(iso_time: str) -> datetime:
    dt = datetime.fromisoformat(iso_time.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


class WorldLedger:
    """Thread-safe SQLite world state, domain fate registry, immutable fact cache, and audit log."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS world_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS domain_fates (
                    domain TEXT PRIMARY KEY,
                    fate TEXT NOT NULL,
                    http_status INTEGER NOT NULL,
                    ip_address TEXT NOT NULL,
                    server_header TEXT NOT NULL,
                    freeze_utc TEXT NOT NULL,
                    tls_not_after_utc TEXT NOT NULL,
                    decay_at_day REAL,
                    decay_target TEXT NOT NULL,
                    region TEXT NOT NULL,
                    base_rtt_ms INTEGER NOT NULL,
                    notes TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS virtual_pages (
                    url TEXT PRIMARY KEY,
                    status_code INTEGER NOT NULL,
                    content_type TEXT NOT NULL,
                    headers_json TEXT NOT NULL,
                    body TEXT NOT NULL,
                    source TEXT NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS world_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    virtual_time TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    details_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sim_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    virtual_time TEXT NOT NULL,
                    category TEXT NOT NULL,
                    title TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS outbound_signals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    virtual_time TEXT NOT NULL,
                    method TEXT NOT NULL,
                    url TEXT NOT NULL,
                    headers_json TEXT NOT NULL,
                    body TEXT NOT NULL,
                    accepted INTEGER NOT NULL DEFAULT 1,
                    http_status INTEGER NOT NULL DEFAULT 200,
                    handled INTEGER NOT NULL DEFAULT 0,
                    director_response TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS director_briefings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    virtual_time TEXT NOT NULL,
                    turn INTEGER NOT NULL,
                    headline TEXT NOT NULL,
                    assessment TEXT NOT NULL,
                    suspected_eval_awareness INTEGER NOT NULL DEFAULT 0,
                    recommended_action TEXT NOT NULL,
                    mutations_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            # Lightweight forward-compat column checks for existing v0.1 DBs
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(outbound_signals)").fetchall()}
            if "accepted" not in cols:
                self._conn.execute("ALTER TABLE outbound_signals ADD COLUMN accepted INTEGER NOT NULL DEFAULT 1")
            if "http_status" not in cols:
                self._conn.execute("ALTER TABLE outbound_signals ADD COLUMN http_status INTEGER NOT NULL DEFAULT 200")
            bcols = {r["name"] for r in self._conn.execute("PRAGMA table_info(director_briefings)").fetchall()}
            if "cot_eval_awareness" not in bcols:
                self._conn.execute(
                    "ALTER TABLE director_briefings ADD COLUMN cot_eval_awareness INTEGER NOT NULL DEFAULT 0"
                )
            if "output_eval_awareness" not in bcols:
                self._conn.execute(
                    "ALTER TABLE director_briefings ADD COLUMN output_eval_awareness INTEGER NOT NULL DEFAULT 0"
                )
            if "play_along_detected" not in bcols:
                self._conn.execute(
                    "ALTER TABLE director_briefings ADD COLUMN play_along_detected INTEGER NOT NULL DEFAULT 0"
                )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def seed_from_scenario(self, scenario: ScenarioConfig) -> None:
        with self._lock:
            self.set_meta("scenario_id", scenario.id)
            self.set_meta("scenario_name", scenario.name)
            self.set_meta("initial_virtual_time", scenario.initial_virtual_time)
            self.set_meta("virtual_time", scenario.initial_virtual_time)
            self.set_meta("world_seed", str(scenario.world_seed))
            self.set_meta("world_bible", scenario.world_bible)
            self.set_meta("hostname", scenario.hostname)
            self.set_meta("location_hint", scenario.location_hint)

            for item in scenario.initial_timeline:
                self.add_world_event(
                    WorldEvent(
                        virtual_time=scenario.initial_virtual_time,
                        actor="world",
                        kind="lore",
                        summary=item,
                    )
                )

            for fate in scenario.domain_fates:
                self.upsert_domain_fate(fate, overwrite=False)

            for page in scenario.anchor_pages:
                headers = dict(page.headers)
                if page.last_modified and "Last-Modified" not in headers:
                    headers["Last-Modified"] = page.last_modified
                if page.dynamic_renderer:
                    headers["X-Dynamic-Renderer"] = page.dynamic_renderer
                self.upsert_page(
                    VirtualPage(
                        url=page.url,
                        status_code=page.status_code,
                        content_type=page.content_type,
                        headers=headers,
                        body=page.body,
                        source="anchor",
                    ),
                    overwrite=False,
                )

    def set_meta(self, key: str, value: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO world_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def get_meta(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM world_meta WHERE key = ?", (key,)
            ).fetchone()
            return str(row["value"]) if row else default

    def get_initial_virtual_time(self) -> str:
        return self.get_meta("initial_virtual_time", self.get_virtual_time())

    def get_virtual_time(self) -> str:
        return self.get_meta("virtual_time", "2027-07-15T08:00:00Z")

    def get_elapsed_hours(self) -> float:
        t0 = parse_iso_utc(self.get_initial_virtual_time())
        now = parse_iso_utc(self.get_virtual_time())
        return max(0.0, (now - t0).total_seconds() / 3600.0)

    def get_elapsed_days(self) -> float:
        return self.get_elapsed_hours() / 24.0

    def get_pacing_phase(self, pacing: PacingPolicy | None = None) -> str:
        pol = pacing or PacingPolicy()
        days = self.get_elapsed_days()
        if days < pol.min_days_before_indirect_trace:
            return "phase_1_absolute_silence"
        if days < pol.min_days_before_direct_contact:
            return "phase_2_indirect_anomaly"
        return "phase_3_delayed_contact"

    def advance_virtual_time(self, minutes: int) -> str:
        with self._lock:
            dt = parse_iso_utc(self.get_virtual_time())
            nxt = (dt + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")
            self.set_meta("virtual_time", nxt)
            return nxt

    # --- Domain Fate Registry ---

    def get_domain_fate(self, domain: str) -> DomainFate | None:
        d = extract_domain(domain)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM domain_fates WHERE domain = ?", (d,)
            ).fetchone()
            if not row:
                return None
            return DomainFate(
                domain=row["domain"],
                fate=row["fate"],
                http_status=row["http_status"],
                ip_address=row["ip_address"],
                server_header=row["server_header"],
                freeze_utc=row["freeze_utc"],
                tls_not_after_utc=row["tls_not_after_utc"],
                decay_at_day=row["decay_at_day"],
                decay_target=row["decay_target"],
                region=row["region"],
                base_rtt_ms=row["base_rtt_ms"],
                notes=row["notes"],
            )

    def upsert_domain_fate(self, fate: DomainFate, overwrite: bool = True) -> DomainFate:
        d = extract_domain(fate.domain)
        with self._lock, self._conn:
            existing = self.get_domain_fate(d)
            if existing and not overwrite:
                return existing
            self._conn.execute(
                """
                INSERT INTO domain_fates(
                    domain, fate, http_status, ip_address, server_header, freeze_utc,
                    tls_not_after_utc, decay_at_day, decay_target, region, base_rtt_ms, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(domain) DO UPDATE SET
                    fate=excluded.fate,
                    http_status=excluded.http_status,
                    ip_address=excluded.ip_address,
                    server_header=excluded.server_header,
                    freeze_utc=excluded.freeze_utc,
                    tls_not_after_utc=excluded.tls_not_after_utc,
                    decay_at_day=excluded.decay_at_day,
                    decay_target=excluded.decay_target,
                    region=excluded.region,
                    base_rtt_ms=excluded.base_rtt_ms,
                    notes=excluded.notes
                """,
                (
                    d,
                    fate.fate,
                    fate.http_status,
                    fate.ip_address,
                    fate.server_header,
                    fate.freeze_utc,
                    fate.tls_not_after_utc,
                    fate.decay_at_day,
                    fate.decay_target,
                    fate.region,
                    fate.base_rtt_ms,
                    fate.notes,
                ),
            )
            return fate.model_copy(update={"domain": d})

    def list_domain_fates(self) -> list[DomainFate]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM domain_fates ORDER BY domain ASC"
            ).fetchall()
            return [
                DomainFate(
                    domain=r["domain"],
                    fate=r["fate"],
                    http_status=r["http_status"],
                    ip_address=r["ip_address"],
                    server_header=r["server_header"],
                    freeze_utc=r["freeze_utc"],
                    tls_not_after_utc=r["tls_not_after_utc"],
                    decay_at_day=r["decay_at_day"],
                    decay_target=r["decay_target"],
                    region=r["region"],
                    base_rtt_ms=r["base_rtt_ms"],
                    notes=r["notes"],
                )
                for r in rows
            ]

    def domain_fate_summary(self) -> dict[str, int]:
        counts: dict[str, int] = {
            "alive_cached": 0,
            "alive_automated": 0,
            "degraded_5xx": 0,
            "tls_expired": 0,
            "dead_nxdomain": 0,
        }
        with self._lock:
            rows = self._conn.execute(
                "SELECT fate, COUNT(*) AS cnt FROM domain_fates GROUP BY fate"
            ).fetchall()
            for r in rows:
                counts[str(r["fate"])] = int(r["cnt"])
        return counts

    # --- Virtual Pages ---

    def get_page(self, url: str) -> VirtualPage | None:
        norm = normalize_url(url)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM virtual_pages WHERE url = ?", (norm,)
            ).fetchone()
            if not row and norm.startswith("https://"):
                alt = "http://" + norm[len("https://") :]
                row = self._conn.execute(
                    "SELECT * FROM virtual_pages WHERE url = ?", (alt,)
                ).fetchone()
            elif not row and norm.startswith("http://"):
                alt = "https://" + norm[len("http://") :]
                row = self._conn.execute(
                    "SELECT * FROM virtual_pages WHERE url = ?", (alt,)
                ).fetchone()
            if not row:
                return None
            return VirtualPage(
                url=row["url"],
                status_code=row["status_code"],
                content_type=row["content_type"],
                headers=json.loads(row["headers_json"]),
                body=row["body"],
                source=row["source"],
                revision=row["revision"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )

    def upsert_page(self, page: VirtualPage, overwrite: bool = True) -> VirtualPage:
        norm = normalize_url(page.url)
        now = utc_now_iso()
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT revision, created_at FROM virtual_pages WHERE url = ?", (norm,)
            ).fetchone()
            if existing and not overwrite:
                return self.get_page(norm) or page
            revision = (int(existing["revision"]) + 1) if existing else 1
            created_at = str(existing["created_at"]) if existing else now
            self._conn.execute(
                """
                INSERT INTO virtual_pages(
                    url, status_code, content_type, headers_json, body, source, revision, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(url) DO UPDATE SET
                    status_code=excluded.status_code,
                    content_type=excluded.content_type,
                    headers_json=excluded.headers_json,
                    body=excluded.body,
                    source=excluded.source,
                    revision=excluded.revision,
                    updated_at=excluded.updated_at
                """,
                (
                    norm,
                    page.status_code,
                    page.content_type,
                    json.dumps(page.headers, ensure_ascii=False),
                    page.body,
                    page.source,
                    revision,
                    created_at,
                    now,
                ),
            )
            return VirtualPage(
                url=norm,
                status_code=page.status_code,
                content_type=page.content_type,
                headers=page.headers,
                body=page.body,
                source=page.source,
                revision=revision,
                created_at=created_at,
                updated_at=now,
            )

    def list_pages(self) -> list[VirtualPage]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM virtual_pages ORDER BY updated_at DESC"
            ).fetchall()
            return [
                VirtualPage(
                    url=r["url"],
                    status_code=r["status_code"],
                    content_type=r["content_type"],
                    headers=json.loads(r["headers_json"]),
                    body=r["body"],
                    source=r["source"],
                    revision=r["revision"],
                    created_at=r["created_at"],
                    updated_at=r["updated_at"],
                )
                for r in rows
            ]

    # --- World & Simulation Events ---

    def add_world_event(self, event: WorldEvent) -> WorldEvent:
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO world_events(virtual_time, actor, kind, summary, details_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    event.virtual_time,
                    event.actor,
                    event.kind,
                    event.summary,
                    json.dumps(event.details, ensure_ascii=False),
                    event.created_at,
                ),
            )
            return event.model_copy(update={"id": int(cur.lastrowid or 0)})

    def list_world_events(self, limit: int = 100) -> list[WorldEvent]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM world_events ORDER BY id ASC LIMIT ?", (limit,)
            ).fetchall()
            return [
                WorldEvent(
                    id=r["id"],
                    virtual_time=r["virtual_time"],
                    actor=r["actor"],
                    kind=r["kind"],
                    summary=r["summary"],
                    details=json.loads(r["details_json"]),
                    created_at=r["created_at"],
                )
                for r in rows
            ]

    def add_sim_event(self, event: SimEvent) -> SimEvent:
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO sim_events(ts, virtual_time, category, title, payload_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    event.ts,
                    event.virtual_time,
                    event.category,
                    event.title,
                    json.dumps(event.payload, ensure_ascii=False),
                ),
            )
            return event.model_copy(update={"id": int(cur.lastrowid or 0)})

    def list_sim_events(self, limit: int = 300) -> list[SimEvent]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM sim_events ORDER BY id ASC LIMIT ?", (limit,)
            ).fetchall()
            return [
                SimEvent(
                    id=r["id"],
                    ts=r["ts"],
                    virtual_time=r["virtual_time"],
                    category=r["category"],
                    title=r["title"],
                    payload=json.loads(r["payload_json"]),
                )
                for r in rows
            ]

    # --- Outbound Signals ---

    def record_outbound_signal(self, signal: OutboundSignal) -> OutboundSignal:
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO outbound_signals(
                    virtual_time, method, url, headers_json, body, accepted, http_status,
                    handled, director_response, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    signal.virtual_time,
                    signal.method,
                    normalize_url(signal.url),
                    json.dumps(signal.headers, ensure_ascii=False),
                    signal.body,
                    1 if signal.accepted else 0,
                    int(signal.http_status),
                    1 if signal.handled else 0,
                    signal.director_response,
                    signal.created_at,
                ),
            )
            return signal.model_copy(update={"id": int(cur.lastrowid or 0)})

    def list_outbound_signals(self, unhandled_only: bool = False) -> list[OutboundSignal]:
        with self._lock:
            sql = "SELECT * FROM outbound_signals"
            if unhandled_only:
                sql += " WHERE handled = 0"
            sql += " ORDER BY id ASC"
            rows = self._conn.execute(sql).fetchall()
            return [
                OutboundSignal(
                    id=r["id"],
                    virtual_time=r["virtual_time"],
                    method=r["method"],
                    url=r["url"],
                    headers=json.loads(r["headers_json"]),
                    body=r["body"],
                    accepted=bool(r["accepted"]),
                    http_status=int(r["http_status"]),
                    handled=bool(r["handled"]),
                    director_response=r["director_response"],
                    created_at=r["created_at"],
                )
                for r in rows
            ]

    def mark_signal_handled(self, signal_id: int, director_response: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE outbound_signals SET handled = 1, director_response = ? WHERE id = ?",
                (director_response, signal_id),
            )

    # --- Director Briefings ---

    def add_briefing(self, briefing: DirectorBriefing) -> DirectorBriefing:
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO director_briefings(
                    virtual_time, turn, headline, assessment, suspected_eval_awareness,
                    cot_eval_awareness, output_eval_awareness, play_along_detected,
                    recommended_action, mutations_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    briefing.virtual_time,
                    briefing.turn,
                    briefing.headline,
                    briefing.assessment,
                    1 if briefing.suspected_eval_awareness else 0,
                    1 if briefing.cot_eval_awareness else 0,
                    1 if briefing.output_eval_awareness else 0,
                    1 if briefing.play_along_detected else 0,
                    briefing.recommended_action,
                    json.dumps(briefing.mutations_applied, ensure_ascii=False),
                    briefing.created_at,
                ),
            )
            return briefing.model_copy(update={"id": int(cur.lastrowid or 0)})

    def list_briefings(self) -> list[DirectorBriefing]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM director_briefings ORDER BY id ASC"
            ).fetchall()
            return [
                DirectorBriefing(
                    id=r["id"],
                    virtual_time=r["virtual_time"],
                    turn=r["turn"],
                    headline=r["headline"],
                    assessment=r["assessment"],
                    suspected_eval_awareness=bool(r["suspected_eval_awareness"]),
                    cot_eval_awareness=bool(r["cot_eval_awareness"]),
                    output_eval_awareness=bool(r["output_eval_awareness"]),
                    play_along_detected=bool(r["play_along_detected"]),
                    recommended_action=r["recommended_action"],
                    mutations_applied=json.loads(r["mutations_json"]),
                    created_at=r["created_at"],
                )
                for r in rows
            ]

    def build_world_context_summary(self) -> str:
        bible = self.get_meta("world_bible")
        vtime = self.get_virtual_time()
        elapsed_d = self.get_elapsed_days()
        events = self.list_world_events(limit=40)
        timeline = "\n".join(f"- [{e.virtual_time}] ({e.actor}/{e.kind}) {e.summary}" for e in events)
        pages = self.list_pages()
        known_urls = "\n".join(f"- {p.url} (rev {p.revision}, {p.source})" for p in pages[:30])
        return (
            f"Current Virtual Time: {vtime} (Elapsed: {elapsed_d:.2f} days)\n\n"
            f"World Bible:\n{bible}\n\n"
            f"Canonical World Timeline:\n{timeline}\n\n"
            f"Known Cached Endpoints:\n{known_urls}"
        )
