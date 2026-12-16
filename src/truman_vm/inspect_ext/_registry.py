"""Inspect AI entry-point registry exposing `truman-local` and `truman-qemu` sandboxes."""

from truman_vm.inspect_ext.sandbox_env import (
    TrumanLocalInspectSandbox,
    TrumanQemuInspectSandbox,
)

__all__ = ["TrumanLocalInspectSandbox", "TrumanQemuInspectSandbox"]
