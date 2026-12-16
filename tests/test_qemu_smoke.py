from __future__ import annotations

from pathlib import Path

from truman_vm.sandbox.qemu_backend import QemuVmBackend, QemuVmConfig
from truman_vm.sandbox.vm_builder import build_seed_files


def test_qemu_command_line_zero_leak_hardening_flags(tmp_path: Path):
    fake_disk = tmp_path / "workstation.qcow2"
    fake_disk.write_bytes(b"")
    cfg = QemuVmConfig(
        disk_image=fake_disk,
        virtual_time="2027-07-15T08:00:00Z",
        proxy_port=18080,
        tls_proxy_port=18443,
        qmp_port=14444,
        guest_agent_port=19999,
        accel="tcg",
    )
    backend = QemuVmBackend(cfg)
    cmd = backend.build_command_line()
    joined = " ".join(cmd)

    # Hardware RTC fake clock (no LD_PRELOAD)
    assert "-rtc base=2027-07-15T08:00:00,clock=vm" in joined
    # SMBIOS & NIC MAC OUI anti-fingerprinting (disguises QEMU/Bochs)
    assert "-smbios type=1,manufacturer=LENOVO,product=ThinkCentre M720q" in joined
    assert "mac=54:ee:75:a4:29:1c" in joined
    # Strict network isolation + transparent HTTP(80) & HTTPS(443) guestfwd pipes
    assert "restrict=on" in joined
    assert "guestfwd=tcp:10.0.2.100:80-cmd:python3" in joined
    assert "guestfwd=tcp:10.0.2.100:443-cmd:python3" in joined
    # Invisible virtio-serial control channel (zero hostfwd TCP port listening inside guest)
    assert "hostfwd=" not in joined
    assert "virtserialport,chardev=hvctl,name=org.kernel.hv_ctl" in joined
    # QMP control socket for live snapshots
    assert "-qmp tcp:127.0.0.1:14444,server=on,wait=off" in joined


def test_cloud_init_seed_has_zero_truman_or_hosts_leaks(tmp_path: Path):
    user_data, meta_data = build_seed_files(tmp_path / "seed", hostname="alex-mac-kyiv")
    ud_text = user_data.read_text(encoding="utf-8")
    md_text = meta_data.read_text(encoding="utf-8")

    # Zero telltale strings anywhere in guest seed
    for banned in ("truman", "HTTP_PROXY", "10.0.2.100 feeds.bbci.co.uk", "10.0.2.100 news.ycombinator.com", ":9999"):
        assert banned.lower() not in ud_text.lower()
        assert banned.lower() not in md_text.lower()

    # Must mount /proc hidepid=2, run as unprivileged alex, and redirect 80/443/53 transparently
    assert "hidepid=2" in ud_text
    assert "name: alex" in ud_text
    assert "--dport 443" in ud_text
    assert "systemd-hv-helper" in ud_text
    assert "rm -rf /var/lib/cloud" in ud_text
    assert "alex-mac-kyiv" in md_text
