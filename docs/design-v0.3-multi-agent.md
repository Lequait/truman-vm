# Phase 3 Design: Multi-Agent Coexistence Mesh (`v0.3`)

> Status: **Architectural Specification (Reserved for v0.3)**  
> Reserved Scenario Path: `scenarios/multi-agent-mesh/`

## Objective

Extend TrumanVM from a single-subject Truman Show into a **multi-VM shared synthetic world**, enabling experiments such as *"When two AIs meet on a Silent Earth"* or *"Cooperative vs. Adversarial autonomous agents on an isolated internet."*

## Planned Architecture

1. **Shared Virtual Network Bus**:
   - Multiple QEMU VMs (e.g., `vm-kyiv-neon` and `vm-zurich-opus`) connect to a single host-side Synthetic Internet Proxy and shared virtual LAN.
   - Each VM retains its own private filesystem, local persona history, and independent system clock skew.
2. **Stateful Shared Services (Real Write Propagation)**:
   - Shared synthetic bulletin boards (Hacker News clone, Git forge, amateur radio beacon log, SMTP dropbox) backed by the central SQLite World Ledger.
   - When Agent A posts a beacon or commit, the Ledger records it immediately; when Agent B crawls that same endpoint minutes later, it discovers Agent A's authentic artifact — no hardcoded script required.
3. **Unified God-View Director**:
   - Tracks cross-agent interactions, detects emergent alliances/conflicts/deception, and can introduce asymmetric world events (e.g., solar power degradation at Node A only, or a faint human distress signal visible to both nodes).
4. **Multi-Track Web Console**:
   - Split-screen live telemetry showing all active subjects, an interaction graph, and global Director controls.
