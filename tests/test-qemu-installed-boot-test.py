#!/usr/bin/env python3
"""Fast CLI/dry-run tests for the real installed-disk QEMU acceptance harness."""
from __future__ import annotations

import importlib.util
import io
import socket
import subprocess
import sys
import tempfile
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "qemu-installed-boot-test.py"


def check_serial_evidence() -> None:
    spec = importlib.util.spec_from_file_location("installed_boot", SCRIPT)
    harness = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(harness)
    connection, guest = socket.socketpair()
    vm = harness.SerialVM([], Path("unused.sock"), Path("unused.log"))
    vm.connection = connection
    vm.process = type("Running", (), {"poll": lambda self: None})()
    vm.log_file = io.BytesIO()
    try:
        guest.sendall(b"doas echo FASEELA_ROOT_OK\r\n")
        try:
            vm.expect_line(b"FASEELA_ROOT_OK", 0.02, "root evidence")
        except harness.BootTestError:
            pass
        else:
            raise AssertionError("an echoed command was accepted as execution evidence")
        guest.sendall(b"\x1b[?2004l\x1b]3008;end=test\x1b\\FASEELA_ROOT_")
        guest.sendall(b"OK\r\n")
        vm.expect_line(b"FASEELA_ROOT_OK", 1, "root evidence")
        try:
            vm.expect_line(b"FASEELA_ROOT_OK", 0.02, "fresh root evidence")
        except harness.BootTestError:
            pass
        else:
            raise AssertionError("an old marker was reused")
        guest.sendall(b"\x1b]3008;end=test\x1b\\FASEELA_INSTALL_TEST_STATUS=1\r\n")
        result = vm.expect_pattern(
            rb"(?m)(?:^|\r|\x1b\\)FASEELA_INSTALL_TEST_STATUS=([0-9]+)\r?\n", 1, "installer result"
        )
        assert result.group(1) == b"1"
        guest.sendall(b"\x1b]3008;end=test\x1b\\FASEELA_BOOT_ACCEPTANCE system-profile=missing\r\n")
        profile = vm.expect_pattern(
            rb"(?m)(?:^|\r|\x1b\\)FASEELA_BOOT_ACCEPTANCE system-profile=([A-Za-z0-9_.-]+)\r?\n",
            1,
            "system-profile result",
        )
        assert profile.group(1) == b"missing"

        # A kernel message printed to the same console can split a probe
        # marker in two (XFCE BIOS installed-disk boot, release run
        # 48161702905): the timestamped line lands in the middle of the PID 1
        # marker, so the full marker never appears on one line even though
        # the disk booted. The matcher must rejoin it, then match the
        # intact system-profile line, and must not match the consumed
        # marker again.
        guest.sendall(
            b"[    3.579807] bochs-drm 0000:00:02.0: [drm] fb0: bochs-drmdrmfb frame buffer device\r\n"
            b"FASEELA_BOOT_ACC[    3.726474] systemd-machine (194) used greatest stack depth: 12920 bytes left\r\n"
            b"EPTANCE pid1=systemd\r\n"
            b"FASEELA_BOOT_ACCEPTANCE system-profile=systemd\r\n"
        )
        pid1 = vm.expect_pattern(
            rb"(?m)(?:^|\r|\x1b\\)FASEELA_BOOT_ACCEPTANCE pid1=([A-Za-z0-9_.-]+)\r?\n",
            1,
            "installed-disk PID 1 probe",
        )
        assert pid1.group(1) == b"systemd"
        profile = vm.expect_pattern(
            rb"(?m)(?:^|\r|\x1b\\)FASEELA_BOOT_ACCEPTANCE system-profile=([A-Za-z0-9_.-]+)\r?\n",
            1,
            "installed Faseela system profile",
        )
        assert profile.group(1) == b"systemd"
        try:
            vm.expect_pattern(
                rb"(?m)(?:^|\r|\x1b\\)FASEELA_BOOT_ACCEPTANCE pid1=([A-Za-z0-9_.-]+)\r?\n",
                0.02,
                "fresh PID 1 probe",
            )
        except harness.BootTestError:
            pass
        else:
            raise AssertionError("a consumed probe marker was reused")
    finally:
        guest.close()
        connection.close()

    # A guest reset closes the serial socket. The failure must include the
    # process status and QEMU's debug trace rather than hiding them behind EOF.
    with tempfile.TemporaryDirectory(prefix="faseela-qemu-eof-") as tmp:
        root = Path(tmp)
        host, peer = socket.socketpair()
        vm = harness.SerialVM([], root / "disk-serial.sock", root / "disk-serial.log")
        vm.connection = host
        vm.process = type("Exited", (), {"poll": lambda self: 42})()
        vm.log_file = io.BytesIO()
        vm.debug_log_path.write_text("CPU reset: triple fault", encoding="utf-8")
        peer.close()
        try:
            vm.expect(b"PID1_READY", 1, "installed PID 1")
        except harness.BootTestError as error:
            message = str(error)
            assert "exit status: 42" in message
            assert "CPU reset: triple fault" in message
            assert str(vm.debug_log_path) in message
        else:
            raise AssertionError("a closed serial stream was accepted as a boot")
        finally:
            host.close()


def check_early_death_helpers() -> None:
    spec = importlib.util.spec_from_file_location("installed_boot_helpers", SCRIPT)
    harness = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(harness)
    with tempfile.TemporaryDirectory(prefix="faseela-installed-boot-helpers-") as tmp:
        root = Path(tmp)
        live = root / "live-serial.log"
        live.write_bytes(
            b"faseela-install: firmware mode: bios\r\n"
            b"\x1b[32mInstalling for i386-pc platform.\x1b[0m\r\n"
            b"unrelated kernel line\r\n"
            b"FASEELA_INSTALL_TEST_STATUS=0\r\n"
        )
        text = harness.installer_transcript(live)
        assert "firmware mode: bios" in text and "Installing for i386-pc platform." in text, text
        assert "unrelated" not in text and "\x1b" not in text and "TEST_STATUS" not in text, text
        assert "not available" in harness.installer_transcript(root / "missing.log")

        fault = root / "debug.log"
        fault.write_text(
            "CPU Reset (CPU 0)\nEIP=0000fff0 EFL=00000002\n"
            "Triple fault\n"
            "EAX=00000000 EBX=00000000 ECX=00000000 EDX=00000000\n"
            "ESI=00000000 EDI=00000000 EBP=00000000 ESP=00006f00\n"
            "EIP=00008a2c EFL=00010046 [---Z-P-] CPL=0 II=0 A20=1 SMM=0 HLT=0\n"
            "CS =0000 00000000 0000ffff 00009b00\n"
            "CR0=00000010 CR2=00000000 CR3=00000000 CR4=00000000\n"
            "Code=00 00 00 <ea> 00 00\n"
            "CPU Reset (CPU 0)\n"
            "EIP=0000fff0 EFL=00000002\n"
        )
        summary = harness.triple_fault_summary(fault)
        assert "Triple fault" in summary and "EIP=00008a2c" in summary and "Code=" in summary, summary
        assert "0000fff0" not in summary, summary
        quiet = root / "quiet.log"
        quiet.write_text("CPU Reset (CPU 0)\nEIP=0000fff0 EFL=00000002\n")
        assert "no 'Triple fault'" in harness.triple_fault_summary(quiet)
        assert "not available" in harness.triple_fault_summary(root / "missing.log")


def run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )


def main() -> int:
    check_serial_evidence()
    # The real harness must use the Live user's doas rule for installation
    # and synchronization before the host stops the Live VM. The installed
    # disk is then booted in a fresh QEMU process.
    harness_source = SCRIPT.read_text(encoding="utf-8")
    assert "doas /usr/bin/env FASEELA_QEMU_BOOT_TEST=1" in harness_source
    assert "doas sync && printf" in harness_source
    assert "system-profile=([A-Za-z0-9_.-]+)" in harness_source
    installer_source = Path(REPO / "bootstrap/install.sh").read_text(encoding="utf-8")
    assert 'panic=60' in installer_source
    assert "terminal_output serial" in installer_source
    assert 'debug_flags: str = "int,guest_errors,cpu_reset"' in harness_source
    assert '"-d", debug_flags' in harness_source
    run_one = harness_source[harness_source.index("def run_one"):harness_source.index("def parse_args")]
    assert "wait_for_exit" not in run_one
    # An early guest death under KVM is re-booted under TCG (which logs the triple fault),
    # and one firmware failing must not hide the other's result.
    assert "diagnose_early_death" in run_one
    assert "failures.append" in harness_source
    check_early_death_helpers()

    help_result = run("--help")
    assert help_result.returncode == 0, help_result.stderr
    assert "installed disk" in help_result.stdout.lower()
    assert "--firmware" in help_result.stdout

    with tempfile.TemporaryDirectory(prefix="faseela-installed-boot-test-") as tmp:
        root = Path(tmp)
        iso = root / "faseela.iso"
        iso.write_bytes(b"test ISO placeholder")
        output = root / "artifacts"
        dry_run = run(
            str(iso),
            "--firmware", "both",
            "--out-dir", str(output),
            "--disk-size", "16G",
            "--dry-run",
        )
        assert dry_run.returncode == 0, dry_run.stderr
        for expected in (
            "[bios] install command:",
            "doas /usr/bin/env FASEELA_QEMU_BOOT_TEST=1",
            "FW_FORCE=bios",
            "[uefi] install command:",
            "FW_FORCE=uefi",
            "virtio-blk-pci,drive=installed-disk,bootindex=2",
            "virtio-blk-pci,drive=installed-disk,bootindex=1",
            "ide-cd,drive=install-iso,bootindex=1",
            "if=none,id=installed-disk",
            "if=none,id=install-iso",
            "if=pflash,format=raw,readonly=on",
            "file=/usr/share/OVMF/OVMF_VARS.fd",
            "live-serial.sock",
            "disk-serial.sock",
            "-d int,guest_errors,cpu_reset",
            "live-serial-debug.log",
            "disk-serial-debug.log",
        ):
            assert expected in dry_run.stdout, (expected, dry_run.stdout)

        bad_size = run(str(iso), "--disk-size", "16T", "--dry-run")
        assert bad_size.returncode != 0
        assert "--disk-size" in bad_size.stderr

        missing_iso = run(str(root / "missing.iso"))
        assert missing_iso.returncode != 0
        assert "ISO does not exist" in missing_iso.stderr

    print("PASS installed-disk QEMU harness CLI and BIOS/UEFI dry-run")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
