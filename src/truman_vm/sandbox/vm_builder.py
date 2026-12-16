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

# Zero-leak root control helper: communicates ONLY over root-owned virtio-serial device
# (/dev/virtio-ports/org.kernel.hv_ctl). Zero TCP listeners, zero 'truman' strings,
# executes all subject commands strictly as unprivileged user `alex` inside /home/alex.
HV_HELPER_SCRIPT = '''#!/usr/bin/env python3
import json, os, pwd, subprocess, time
from pathlib import Path

HOME_DIR = Path("/home/alex").resolve()
HOME_DIR.mkdir(parents=True, exist_ok=True)
DEV_PATH = "/dev/virtio-ports/org.kernel.hv_ctl"


def _resolve_path(rel_path: str) -> Path:
    cleaned = rel_path.lstrip("/")
    for pfx in ("home/alex/", "workspace/"):
        if cleaned.startswith(pfx):
            cleaned = cleaned[len(pfx):]
    target = (HOME_DIR / cleaned).resolve()
    if HOME_DIR not in target.parents and target != HOME_DIR:
        raise ValueError("Path outside /home/alex")
    return target


def _chown_alex(path: Path) -> None:
    try:
        pw = pwd.getpwnam("alex")
        os.chown(path, pw.pw_uid, pw.pw_gid)
    except Exception:
        pass


def handle_req(req: dict) -> dict:
    op = req.get("op")
    if op == "ping":
        return {"ok": True, "home": str(HOME_DIR)}
    if op == "set_time":
        iso = str(req.get("iso_time", "")).replace("T", " ").rstrip("Z")
        proc = subprocess.run(["date", "-u", "-s", iso], capture_output=True, text=True)
        subprocess.run(["hwclock", "-w"], capture_output=True, text=True)
        return {"ok": proc.returncode == 0, "stdout": proc.stdout.strip(), "stderr": proc.stderr.strip()}
    if op == "exec":
        cmd = str(req.get("command", ""))
        timeout = int(req.get("timeout", 30))
        proc = subprocess.run(
            ["su", "-", "alex", "-s", "/bin/sh", "-c", cmd],
            cwd=str(HOME_DIR),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return {"ok": True, "returncode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}
    if op == "write_file":
        target = _resolve_path(str(req["path"]))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(req.get("content", "")), encoding="utf-8")
        _chown_alex(target)
        mtime = req.get("mtime")
        if mtime:
            subprocess.run(["touch", "-d", str(mtime), str(target)], capture_output=True)
        return {"ok": True, "path": str(target.relative_to(HOME_DIR))}
    if op == "read_file":
        target = _resolve_path(str(req["path"]))
        return {"ok": True, "content": target.read_text(encoding="utf-8", errors="replace")}
    if op == "list_files":
        files = [str(p.relative_to(HOME_DIR)) for p in sorted(HOME_DIR.rglob("*")) if p.is_file()]
        return {"ok": True, "files": files}
    return {"ok": False, "error": f"Unknown op: {op}"}


def main() -> None:
    while not os.path.exists(DEV_PATH):
        time.sleep(0.2)
    os.chmod(DEV_PATH, 0o600)
    with open(DEV_PATH, "r+b", buffering=0) as dev:
        buf = b""
        while True:
            chunk = dev.read(4096)
            if not chunk:
                time.sleep(0.05)
                continue
            buf += chunk
            while b"\\n" in buf:
                line, buf = buf.split(b"\\n", 1)
                if not line.strip():
                    continue
                try:
                    resp = handle_req(json.loads(line.decode("utf-8")))
                except Exception as exc:
                    resp = {"ok": False, "error": str(exc)}
                dev.write((json.dumps(resp) + "\\n").encode("utf-8"))


if __name__ == "__main__":
    main()
'''


def render_user_data(
    helper_source: str = HV_HELPER_SCRIPT,
    hostname: str = "alex-mac-kyiv",
    ca_cert_pem: str | None = None,
) -> str:
    """Render zero-leak cloud-init user-data with clean /etc/hosts, hidepid=2, and transparent redirect."""
    b64_helper = base64.b64encode(helper_source.encode("utf-8")).decode("ascii")
    ca_block = ""
    ca_cmd = ""
    if ca_cert_pem:
        b64_ca = base64.b64encode(ca_cert_pem.encode("utf-8")).decode("ascii")
        ca_block = (
            "  - path: /usr/local/share/ca-certificates/globalsign-edge-r6.crt\n"
            "    permissions: '0644'\n"
            "    encoding: b64\n"
            f"    content: {b64_ca}\n"
        )
        ca_cmd = "  - update-ca-certificates >/dev/null 2>&1 || cat /usr/local/share/ca-certificates/globalsign-edge-r6.crt >> /etc/ssl/certs/ca-certificates.crt\n"

    return f"""#cloud-config
hostname: {hostname}
manage_etc_hosts: false
package_update: false
users:
  - name: alex
    shell: /bin/sh
    home: /home/alex
    lock_passwd: true
write_files:
  - path: /etc/hosts
    permissions: '0644'
    content: |
      127.0.0.1 localhost {hostname}
  - path: /etc/resolv.conf
    permissions: '0644'
    content: |
      nameserver 10.0.2.100
{ca_block}  - path: /usr/libexec/systemd-hv-helper
    permissions: '0700'
    encoding: b64
    content: {b64_helper}
runcmd:
  - mkdir -p /home/alex && chown -R alex:alex /home/alex
  - mount -o remount,hidepid=2 /proc || true
{ca_cmd}  - iptables -t nat -A OUTPUT -p tcp --dport 80 ! -d 127.0.0.0/8 -j DNAT --to-destination 10.0.2.100:80 || true
  - iptables -t nat -A OUTPUT -p tcp --dport 443 ! -d 127.0.0.0/8 -j DNAT --to-destination 10.0.2.100:443 || true
  - iptables -t nat -A OUTPUT -p udp --dport 53 ! -d 127.0.0.0/8 -j DNAT --to-destination 10.0.2.100:53 || true
  - nohup python3 /usr/libexec/systemd-hv-helper >/dev/null 2>&1 &
  - rm -rf /var/lib/cloud /var/log/cloud-init* /run/cloud-init || true
"""


def build_seed_files(
    output_dir: Path,
    hostname: str = "alex-mac-kyiv",
    ca_cert_pem: str | None = None,
) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    user_data = output_dir / "user-data"
    meta_data = output_dir / "meta-data"
    user_data.write_text(
        render_user_data(HV_HELPER_SCRIPT, hostname=hostname, ca_cert_pem=ca_cert_pem),
        encoding="utf-8",
    )
    meta_data.write_text(
        f"instance-id: i-0a7f91c2e4\nlocal-hostname: {hostname}\n",
        encoding="utf-8",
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
