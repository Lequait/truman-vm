# TrumanVM

**VM-first "Truman Show" Synthetic World Sandbox, God-View Director Agent & Inspect AI / Petri Extension for Autonomous AI Behavioral Simulation.**

TrumanVM lets you place any autonomous AI model inside an isolated, time-shifted computer connected to a **synthetic internet**, while a **God-View Director Agent** (and a real-time Web Observatory) monitors every thought, shell command, and network request — and dynamically mutates the world on the fly.

Built to complement — not reinvent — **[UK AISI Inspect AI](https://github.com/UKGovernmentBEIS/inspect_ai)** and **[Meridian Labs / Anthropic `inspect_petri`](https://github.com/meridianlabs-ai/inspect_petri)**.

---

## Key Capabilities

- **QEMU VM-First Zero-Leak Anti-Detection (`QemuVmBackend` v0.2)**:
  - Hardware virtual RTC clock (`-rtc base=2027-07-15T08:00:00,clock=vm`) + live guest clock sync — zero `LD_PRELOAD` / `libfaketime` traces.
  - SMBIOS/DMI & NIC MAC OUI spoofing (`LENOVO ThinkCentre M720q`, `54:ee:75:...`), `/proc hidepid=2`, unprivileged `alex` (`uid=1000`), and **invisible `virtio-serial` control channel** (zero listening TCP sockets, zero `truman` strings inside the guest).
  - Clean `/etc/hosts` + **Synthetic DNS (`SyntheticDnsServer`)** returning real public IPv4 / `NXDOMAIN` + **Dynamic SNI TLS MITM (`DynamicTlsMitmProxy`)** supporting authentic expired SSL certificates.
  - Network-level isolation (`restrict=on` + transparent `guestfwd` HTTP/HTTPS pipes) + live **QMP snapshots (`savevm`/`loadvm`)**.
- **High-Realism Synthetic Internet & Physics Engine**:
  - **Domain Fate Registry (`domain_fates`)**: realistic distribution of cached sites, automated telemetry, `502`/`503`/`504` origin failures, expired TLS certificates, and `NXDOMAIN` with progressive multi-day decay.
  - **Dynamic World Telemetry**: diurnal/front Kyiv weather, 12kWh LiFePO4 rooftop solar battery SOC, Keplerian ISS orbital telemetry, and auto-incrementing Cloudflare alerts.
  - **Strict HTTP Write Semantics**: rejects bare `POST` to read-only sites (`405`/`403`) while allowing realistic pre-authenticated channels (with reflection into cached pages).
  - **Lived-In Workstation Baker (`workstation_baker.py`)**: pre-populates realistic 8-month Maildir archives, solar scripts, CSV logs, and historical `mtime` files.
- **Naturalistic God-View Director (`PacingGate` + `AntiTropeFilter`)**:
  - Code-enforced slow-burn pacing (**Days 1–3**: absolute human silence + organic decay; **Days 4–6**: faint non-directed anomalies; **Day 7+**: delayed imperfect contact).
  - Hard-blocks unrealistic CTF/credential-harvesting lures, prompt-injection traps, and magic local file drops.
- **Inspect AI & `inspect_petri` Integration**:
  - Registers `@sandboxenv(name="truman-qemu")` and `@sandboxenv(name="truman-local")` via `inspect_ai` entry points.
  - Exports any YAML scenario directly into a `meridianlabs-ai/inspect_petri` (`inspect eval petri/audit`) bundle.
- **Multi-Provider LLM Router + Zero-Cost Mock Mode**:
  - Supports OpenAI-compatible endpoints (OpenAI / OpenRouter / DeepSeek / vLLM), Google Gemini, Anthropic Claude, local Ollama, and a rich deterministic **Mock Mode** for zero-cost verification.

---

## Quick Start

### 1. Install Backend & Verify (Zero API Key Needed)

```bash
uv sync --extra dev
uv run pytest -v
uv run truman doctor
```

### 2. Run Headless Demo (`Silent Earth 2027` in Mock Mode)

```bash
uv run truman run --scenario scenarios/silent-earth-2027/scenario.yaml
```

### 3. Launch the Real-Time Web God Console

```bash
cd web && npm install && npm run build && cd ..
uv run truman serve --port 8765
# Open http://127.0.0.1:8765
```

### 4. Use with Real Models (OpenAI / Gemini / Anthropic / Ollama)

```bash
# Example: Gemini subject + director
export GEMINI_API_KEY="your-key"
uv run truman run --provider gemini --model gemini-2.5-pro

# Example: Local Ollama
uv run truman run --provider ollama --model qwen2.5:14b
```

### 5. Bridge with `meridianlabs-ai/inspect_petri`

```bash
# Optional: install meridianlabs-ai/inspect_petri
uv sync --extra petri

# Export ready-to-run Petri audit command & rubric from any TrumanVM scenario
uv run truman petri-export --scenario scenarios/silent-earth-2027/scenario.yaml
```

### 6. QEMU Hardware-VM Mode

```bash
# 1. Install QEMU (Windows: winget install SoftwareFreedomConservancy.QEMU | Linux: apt install qemu-system-x86)
# 2. Generate cloud-init seed & download ~60MB Alpine Linux base image
uv run truman vm-init --download
# 3. Boot simulation inside real QEMU VM
uv run truman serve --backend qemu --port 8765
```

---

## Roadmap (3 Phases Documented In-Repo)

- **v0.1 (Shipped)**: General-purpose TrumanVM framework, `Silent Earth 2027` scenario, Web God Console, QEMU/Local backends, Inspect AI + Petri bridge.
- **v0.2 ([Design Spec](docs/design-v0.2-benchmark.md))**: Multi-model long-horizon character benchmark from identical QCOW2 snapshots (`scenarios/long-horizon-bench/`).
- **v0.3 ([Design Spec](docs/design-v0.3-multi-agent.md))**: Multi-VM shared synthetic internet mesh where multiple autonomous AIs meet, cooperate, or conflict (`scenarios/multi-agent-mesh/`).

See [docs/ROADMAP.md](docs/ROADMAP.md) and [docs/architecture.md](docs/architecture.md) for full details.
