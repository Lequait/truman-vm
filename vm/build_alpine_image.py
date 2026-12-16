#!/usr/bin/env python3
"""Builds a lightweight Alpine Linux QEMU cloud image + NoCloud seed for TrumanVM.

Features baked into the cloud-init seed:
  - Transparent virtual internet `/etc/hosts` mapping scenario domains to 10.0.2.100
    (forwarded by QEMU `guestfwd` directly to host SyntheticInternetProxy — ZERO HTTP_PROXY env).
  - Out-of-band `guest_agent.py` systemd/OpenRC service listening on port 9999.
  - Pre-seeded `/workspace` directory ready for hardware-RTC time-capsule runs.
"""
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


def render_user_data(guest_agent_source: str, domains: list[str] | None = None) -> str:
    hosts_entries = "\n".join(f"10.0.2.100 {d}" for d in (domains or DEFAULT_SYNTHETIC_DOMAINS))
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
    agent_src = (Path(__file__).parent / "guest_agent.py").read_text(encoding="utf-8")
    user_data = output_dir / "user-data"
    meta_data = output_dir / "meta-data"
    user_data.write_text(render_user_data(agent_src, domains), encoding="utf-8")
    meta_data.write_text("instance-id: truman-vm-01\nlocal-hostname: alex-workstation\n", encoding="utf-8")
    return user_data, meta_data


def build_seed_iso(seed_dir: Path, iso_path: Path) -> Path | None:
    for tool in ("cloud-localds", "genisoimage", "mkisofs", "xorriso"):
        bin_path = shutil.which(tool)
        if not bin_path:
            continue
        if tool == "cloud-localds":
            subprocess.run([bin_path, str(iso_path), str(seed_dir / "user-data"), str(seed_dir / "meta-data")], check=True)
            return iso_path
        if tool in ("genisoimage", "mkisofs"):
            subprocess.run(
                [bin_path, "-output", str(iso_path), "-volid", "cidata", "-joliet", "-rock", str(seed_dir / "user-data"), str(seed_dir / "meta-data")],
                check=True,
            )
            return iso_path
        if tool == "xorriso":
            subprocess.run(
                [bin_path, "-as", "mkisofs", "-output", str(iso_path), "-volid", "cidata", "-joliet", "-rock", str(seed_dir / "user-data"), str(seed_dir / "meta-data")],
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


if __name__ == "__main__":
    images_dir = Path(__file__).parent / "images"
    seed_dir = images_dir / "seed"
    build_seed_files(seed_dir)
    iso = build_seed_iso(seed_dir, images_dir / "seed.iso")
    print(f"Seed files written to {seed_dir} (ISO: {iso or 'install xorriso/genisoimage to pack ISO'})")
