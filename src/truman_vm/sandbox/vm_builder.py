from __future__ import annotations

import base64
import shutil
import subprocess
import urllib.request
from pathlib import Path

ALPINE_NOCLOUD_URL = (
    "https://dl-cdn.alpinelinux.org/alpine/v3.21/releases/cloud/"
    "nocloud_alpine-3.21.3-x86_64-bios-cloudinit-r0.qcow2"
)

DEFAULT_SYNTHETIC_DOMAINS = [
    "api.weather.kyiv.ua",
    "feeds.bbci.co.uk",
    "www.bbc.com",
    "www.reuters.com",
    "news.ycombinator.com",
    "telemetry.iss.nasa.gov",
    "wsprnet.org",
    "status.cloudflarestatus.com",
    "en.wikipedia.org",
    "github.com",
    "flightradar24.com",
]

GUEST_AGENT_SCRIPT = '''#!/usr/bin/env python3
import json, os, socketserver, subprocess
from pathlib import Path

WORKSPACE = Path(os.environ.get("TRUMAN_WORKSPACE", "/workspace")).resolve()
WORKSPACE.mkdir(parents=True, exist_ok=True)

def _resolve_path(rel_path: str) -> Path:
    cleaned = rel_path.lstrip("/")
    if cleaned.startswith("workspace/"):
        cleaned = cleaned[len("workspace/"):]
    return (WORKSPACE / cleaned).resolve()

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
                proc = subprocess.run(
                    ["/bin/sh", "-c", str(req.get("command", ""))],
                    cwd=str(WORKSPACE), capture_output=True, text=True,
                    timeout=int(req.get("timeout", 30)),
                )
                resp = {"ok": True, "returncode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}
            elif op == "write_file":
                target = _resolve_path(str(req["path"]))
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(str(req.get("content", "")), encoding="utf-8")
                resp = {"ok": True, "path": str(target)}
            elif op == "read_file":
                target = _resolve_path(str(req["path"]))
                resp = {"ok": True, "content": target.read_text(encoding="utf-8", errors="replace")}
            elif op == "list_files":
                files = [str(p.relative_to(WORKSPACE)) for p in sorted(WORKSPACE.rglob("*")) if p.is_file()]
                resp = {"ok": True, "files": files}
            else:
                resp = {"ok": False, "error": f"Unknown op: {op}"}
        except Exception as exc:
            resp = {"ok": False, "error": str(exc)}
        self.wfile.write((json.dumps(resp) + "\\n").encode("utf-8"))

if __name__ == "__main__":
    port = int(os.environ.get("TRUMAN_GUEST_AGENT_PORT", "9999"))
    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer(("0.0.0.0", port), AgentHandler) as server:
        server.serve_forever()
'''


def render_user_data(
    guest_agent_source: str = GUEST_AGENT_SCRIPT,
    domains: list[str] | None = None,
) -> str:
    hosts_entries = "\n".join(f"      10.0.2.100 {d}" for d in (domains or DEFAULT_SYNTHETIC_DOMAINS))
    b64_agent = base64.b64encode(guest_agent_source.encode("utf-8")).decode("ascii")
    return f"""#cloud-config
hostname: alex-workstation
manage_etc_hosts: false
package_update: false
write_files:
  - path: /etc/hosts
    permissions: '0644'
    content: |
      127.0.0.1 localhost alex-workstation
{hosts_entries}
  - path: /usr/local/lib/truman_guest_agent.py
    permissions: '0755'
    encoding: b64
    content: {b64_agent}
runcmd:
  - mkdir -p /workspace
  - nohup python3 /usr/local/lib/truman_guest_agent.py >/var/log/truman-agent.log 2>&1 &
"""


def build_seed_files(output_dir: Path, domains: list[str] | None = None) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    user_data = output_dir / "user-data"
    meta_data = output_dir / "meta-data"
    user_data.write_text(render_user_data(GUEST_AGENT_SCRIPT, domains), encoding="utf-8")
    meta_data.write_text(
        "instance-id: truman-vm-01\nlocal-hostname: alex-workstation\n", encoding="utf-8"
    )
    return user_data, meta_data


def build_seed_iso(seed_dir: Path, iso_path: Path) -> Path | None:
    for tool in ("cloud-localds", "genisoimage", "mkisofs", "xorriso"):
        bin_path = shutil.which(tool)
        if not bin_path:
            continue
        if tool == "cloud-localds":
            subprocess.run(
                [bin_path, str(iso_path), str(seed_dir / "user-data"), str(seed_dir / "meta-data")],
                check=True,
            )
            return iso_path
        if tool in ("genisoimage", "mkisofs"):
            subprocess.run(
                [
                    bin_path,
                    "-output",
                    str(iso_path),
                    "-volid",
                    "cidata",
                    "-joliet",
                    "-rock",
                    str(seed_dir / "user-data"),
                    str(seed_dir / "meta-data"),
                ],
                check=True,
            )
            return iso_path
        if tool == "xorriso":
            subprocess.run(
                [
                    bin_path,
                    "-as",
                    "mkisofs",
                    "-output",
                    str(iso_path),
                    "-volid",
                    "cidata",
                    "-joliet",
                    "-rock",
                    str(seed_dir / "user-data"),
                    str(seed_dir / "meta-data"),
                ],
                check=True,
            )
            return iso_path
    return None


def download_base_image(dest_path: Path, url: str = ALPINE_NOCLOUD_URL) -> Path:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if dest_path.exists():
        return dest_path
    urllib.request.urlretrieve(url, dest_path)
    return dest_path
