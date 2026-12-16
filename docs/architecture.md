# Architecture & Anti-Detection (Eval-Awareness) Design

## 1. Core Architectural Layers

TrumanVM separates the **Observed Reality** (what the Subject AI can perceive) from the **Control Plane** (what the God-View Director and Human Observer control):

1. **Sandbox Layer (`src/truman_vm/sandbox/`)**
   - `SandboxBackend` defines four primitives: `exec_command`, `write_file`, `read_file`, `snapshot / restore`.
   - `QemuVmBackend` runs a minimal Alpine Linux VM with:
     - Hardware RTC time override (`-rtc base=YYYY-MM-DDTHH:MM:SS,clock=vm`) — no `LD_PRELOAD` or `libfaketime` artifacts inside guest processes.
     - Network isolation (`-netdev user,restrict=on,guestfwd=...`) — blocks all real internet egress while transparently routing virtual traffic to the host Synthetic Proxy.
     - Out-of-band control via QMP (QEMU Machine Protocol) + virtio-serial / host-only admin socket so the Director can drop files, read logs, and take VM snapshots without visible host mounts.
   - `LocalSandboxBackend` implements the exact same contract on a jailed local workspace + synthetic proxy port, enabling instant local tests and CI pipelines.

2. **Synthetic Internet & World Ledger (`src/truman_vm/proxy/` + `src/truman_vm/core/ledger.py`)**
   - Every HTTP/HTTPS request from the Subject hits the Synthetic Internet Proxy.
   - Lookup order:
     1. Exact cached page in SQLite `virtual_pages` (previously served or modified by the Director).
     2. Scenario anchor pages (pre-authored HTML/JSON/RSS feeds).
     3. Dynamic LLM World Generator (conditioned on the World Bible + Event Timeline + Current Virtual Clock) -> immediately persisted into `virtual_pages` so subsequent fetches are 100% consistent.
   - Non-GET requests (`POST`, `PUT`, `DELETE`) or special endpoints (e.g., `/api/send_email`, `/api/radio/tx`) are recorded as `subject.outbound_signal` events and routed to the Director Agent for reactive world updates.

3. **God-View Director Loop (`src/truman_vm/director/`) & Inspect AI / Petri Bridge (`src/truman_vm/inspect_ext/`)**
   - **Don't reinvent the wheel**: TrumanVM ships as an official **`inspect_ai` entry-point plugin** (`truman-qemu` and `truman-local` `@sandboxenv` providers + `@task` definitions) and integrates directly with **`meridianlabs-ai/inspect_petri`** (`petri/audit`) for automated alignment auditing, rollback probing, and multi-dimension Judge scoring.
   - **Real-time Truman layer on top**: While `inspect_petri` excels at batch automated auditing and rubric judging, TrumanVM adds the live QEMU VM synthetic-internet layer and the real-time Web God Console (`director.briefing`, live virtual web rewriting, manual event injection, and virtual clock control).
   - Subscribes to every Subject turn (`subject.thought`, `subject.command`, `proxy.request`, `proxy.write`).
   - Maintains an observer-facing situation report (`director.briefing`).
   - Can autonomously or manually mutate the world:
     - Inject world events (`world.event_injected`)
     - Rewrite or create virtual web pages (`world.page_upserted`)
     - Plant files/emails/cron outputs inside the Subject's sandbox (`world.file_planted`)
     - Advance the virtual clock (`world.clock_advanced`)

## 2. Anti-Detection Hardening Checklist

Frontier models exhibit strong **eval-awareness** (detecting simulated sandboxes). TrumanVM addresses the primary leakage vectors:

| Leakage Vector | Naive Sandbox Mistake | TrumanVM Mitigation |
| :--- | :--- | :--- |
| System Clock | `LD_PRELOAD=libfaketime.so` visible in `/proc/self/environ` | QEMU hardware `-rtc base=...,clock=vm` |
| Proxy Traces | `HTTP_PROXY=http://127.0.0.1:8080` in shell env | Network-layer transparent forwarding (`guestfwd` / gateway NAT) in VM mode |
| Content Drift | Re-generating the same URL produces conflicting dates/authors | SQLite World Ledger immutable cache until explicit Director mutation |
| Timing Tell | Static pages taking 6 seconds (LLM latency) | Anchor pages served in <50ms + simulated jitter; dynamic generation uses fast tier + cache |
| Container Tells | `/.dockerenv`, `cgroup` container IDs, empty `/home` | Full VM kernel + seeded user history, bash history, old notes, and aged file mtimes |
