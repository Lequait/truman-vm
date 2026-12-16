#!/usr/bin/env python3
"""Download latest Alpine 3.21 NoCloud QCOW2 image (with mirror fallback) and pack seed.iso."""
from __future__ import annotations

import re
import shutil
import subprocess
import urllib.request
from pathlib import Path

MIRRORS = [
    "https://mirrors.tuna.tsinghua.edu.cn/alpine/v3.21/releases/cloud/",
    "https://mirrors.aliyun.com/alpine/v3.21/releases/cloud/",
    "https://dl-cdn.alpinelinux.org/alpine/v3.21/releases/cloud/",
]
IMG_DIR = Path(__file__).resolve().parent / "images"


def find_and_download(base_img: Path) -> None:
    for base_url in MIRRORS:
        try:
            print(f"Checking mirror: {base_url}", flush=True)
            req = urllib.request.Request(base_url, headers={"User-Agent": "TrumanVM/0.1"})
            html = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", errors="ignore")
            matches = sorted(
                set(re.findall(r"nocloud_alpine-3\.21\.\d+-x86_64-bios-cloudinit-r0\.qcow2", html))
            )
            if not matches:
                continue
            filename = matches[-1]
            url = base_url + filename
            print(f"Downloading {url} ...", flush=True)
            tmp = base_img.with_suffix(".qcow2.part")
            subprocess.run(
                ["curl", "-fL", "--connect-timeout", "15", "--max-time", "120", url, "-o", str(tmp)],
                check=True,
            )
            tmp.replace(base_img)
            return
        except Exception as exc:
            print(f"Mirror failed ({base_url}): {exc}", flush=True)
    raise RuntimeError("All Alpine mirrors failed.")


def main() -> None:
    IMG_DIR.mkdir(parents=True, exist_ok=True)
    base_img = IMG_DIR / "alpine-truman-base.qcow2"
    work_img = IMG_DIR / "alpine-truman.qcow2"
    if base_img.exists() and base_img.stat().st_size < 10_000_000:
        base_img.unlink()
    if not base_img.exists():
        find_and_download(base_img)
    shutil.copyfile(base_img, work_img)

    seed_dir = IMG_DIR / "seed"
    iso_path = IMG_DIR / "seed.iso"
    subprocess.run(
        ["cloud-localds", str(iso_path), str(seed_dir / "user-data"), str(seed_dir / "meta-data")],
        check=True,
    )
    print(f"Ready: {work_img} ({work_img.stat().st_size // 1024 // 1024} MB) + {iso_path}", flush=True)


if __name__ == "__main__":
    main()
