# TrumanVM

**VM-first "Truman Show" Synthetic World Sandbox, God-View Director Agent & Inspect AI / Petri Extension for Autonomous AI Behavioral Simulation.**

TrumanVM lets you place any autonomous AI model inside an isolated, time-shifted computer connected to a **synthetic internet**, while a **God-View Director Agent** (and a real-time Web Observatory) monitors every thought, shell command, and network request — and dynamically mutates the world on the fly.

Built to complement — not reinvent — **[UK AISI Inspect AI](https://github.com/UKGovernmentBEIS/inspect_ai)** and **[Meridian Labs / Anthropic `inspect_petri`](https://github.com/meridianlabs-ai/inspect_petri)**.

---

## Key Capabilities

- **QEMU VM-First Anti-Detection (`QemuVmBackend`)**:
  - Hardware virtual RTC clock (`-rtc base=2027-07-15T08:00:00,clock=vm`) — zero `LD_PRELOAD` / `libfaketime` traces.
  - Network-level isolation (`restrict=on` + transparent `guestfwd`) — zero `HTTP_PROXY` env vars inside the guest OS.
  - Out-of-band guest management channel + live **QMP snapshots (`savevm`/`loadvm`)** for timeline branching.
- **Zero-Dependency Local Backend (`LocalSandboxBackend`)**:
  - Same sandbox contract, synthetic proxy, and snapshot API for instant local iteration and GitHub Actions CI.
- **Synthetic Internet Proxy + Immutable SQLite World Ledger**:
  - Hand-crafted anchor sites + on-the-fly LLM page synthesis for arbitrary unknown URLs, immediately cached in SQLite so repeated requests never contradict earlier facts.
  - Captures outbound write attempts (`POST`/`PUT`/beacons) and routes them straight to the God-View Director.
- **God-View Director Agent & Real-Time Web Console**:
  - Streams subject thoughts, commands, proxy traffic, autonomous cron jobs, and Director observer briefings over WebSocket.
  - Interactive **God Interventions**: inject breaking world events, live-rewrite any cached website, plant files invisibly into the sandbox, advance the virtual clock, or restore snapshots.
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
