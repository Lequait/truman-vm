from __future__ import annotations

from pathlib import Path

from truman_vm.sandbox.qemu_backend import QemuVmBackend, QemuVmConfig
from truman_vm.sandbox.vm_builder import build_seed_files

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_qemu_command_line_anti_detection_flags(tmp_path: Path):
    fake_disk = tmp_path / "alpine-truman.qcow2"
    fake_disk.write_bytes(b"")
    cfg = QemuVmConfig(
        disk_image=fake_disk,
        virtual_time="2027-07-15T08:00:00Z",
        proxy_port=18080,
        qmp_port=14444,
        guest_agent_port=19999,
        accel="tcg",
    )
    backend = QemuVmBackend(cfg)
    cmd = backend.build_command_line()
    joined = " ".join(cmd)

    # Hardware RTC fake clock (no LD_PRELOAD)
    assert "-rtc base=2027-07-15T08:00:00,clock=vm" in joined
    # Strict network isolation + transparent guestfwd pipe (libslirp 4.7+ compatible)
    assert "restrict=on" in joined
    assert "guestfwd=tcp:10.0.2.100:80-cmd:python3" in joined
    assert ".truman_guestfwd_18080.py" in joined
    # QMP control socket for live snapshots
    assert "-qmp tcp:127.0.0.1:14444,server=on,wait=off" in joined


def test_alpine_cloud_init_seed_has_no_http_proxy_leak(tmp_path: Path):
    user_data, meta_data = build_seed_files(tmp_path / "seed")
    ud_text = user_data.read_text(encoding="utf-8")
    md_text = meta_data.read_text(encoding="utf-8")

    assert "10.0.2.100 feeds.bbci.co.uk" in ud_text
    assert "10.0.2.100 news.ycombinator.com" in ud_text
    assert "HTTP_PROXY" not in ud_text
    assert "truman_guest_agent.py" in ud_text
    assert "alex-workstation" in md_text
