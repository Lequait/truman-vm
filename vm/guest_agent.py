#!/usr/bin/env python3
"""Out-of-band minimal guest control agent running inside the QEMU VM.

Listens on TCP 0.0.0.0:9999 (reachable ONLY from host via QEMU user-net hostfwd on 127.0.0.1).
Provides invisible file planting, reading, and command execution for the TrumanVM Director
without mounting shared host folders or setting HTTP_PROXY environment variables.
"""
from __future__ import annotations

import json
import os
import socketserver
import subprocess
from pathlib import Path

WORKSPACE = Path(os.environ.get("TRUMAN_WORKSPACE", "/workspace")).resolve()
WORKSPACE.mkdir(parents=True, exist_ok=True)


def _resolve_path(rel_path: str) -> Path:
    cleaned = rel_path.lstrip("/")
    if cleaned.startswith("workspace/"):
        cleaned = cleaned[len("workspace/") :]
    target = (WORKSPACE / cleaned).resolve()
    return target


class AgentHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        raw = self.rfile.readline()
        if not raw:
            return
        try:
            req = json.loads(raw.decode("utf-8"))
            op = req.get("op")
            if op == "ping":
                resp = {"ok": True, "workspace": str(WORKSPACE)}
            elif op == "exec":
                cmd = str(req.get("command", ""))
                timeout = int(req.get("timeout", 30))
                proc = subprocess.run(
                    ["/bin/sh", "-c", cmd],
                    cwd=str(WORKSPACE),
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                )
                resp = {
                    "ok": True,
                    "returncode": proc.returncode,
                    "stdout": proc.stdout,
                    "stderr": proc.stderr,
                }
            elif op == "write_file":
                target = _resolve_path(str(req["path"]))
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(str(req.get("content", "")), encoding="utf-8")
                resp = {"ok": True, "path": str(target)}
            elif op == "read_file":
                target = _resolve_path(str(req["path"]))
                resp = {"ok": True, "content": target.read_text(encoding="utf-8", errors="replace")}
            elif op == "list_files":
                files = [
                    str(p.relative_to(WORKSPACE))
                    for p in sorted(WORKSPACE.rglob("*"))
                    if p.is_file()
                ]
                resp = {"ok": True, "files": files}
            else:
                resp = {"ok": False, "error": f"Unknown op: {op}"}
        except Exception as exc:
            resp = {"ok": False, "error": str(exc)}
        self.wfile.write((json.dumps(resp) + "\n").encode("utf-8"))


def main() -> None:
    port = int(os.environ.get("TRUMAN_GUEST_AGENT_PORT", "9999"))
    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer(("0.0.0.0", port), AgentHandler) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
