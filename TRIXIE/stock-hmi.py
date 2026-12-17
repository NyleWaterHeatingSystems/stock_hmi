#!/usr/bin/env python3
"""Zero-input provisioning for an EDATEC stock OS running HPC_LinuxGUI."""

from __future__ import annotations
import argparse
import hashlib
import grp
import json
import logging
import os
import platform
from pathlib import Path
import pwd
import re
import shutil
import subprocess
import sys
import time
import tempfile 
import traceback
"""
This script assumes a stock OS is pre provissioned with: linux, 
v=Mon Oct 26 02:35:32 PM EDT 2026
1. check os version grep '^PRETTY_NAME=' /etc/os-release
print(platform.freedesktop_os_release()["PRETTY_NAME"]) #platfrom: py v3.10 
2. provide both bookworm, and trixie packages
if pretty_name=

user: pi
pass: raspberry
upon completion, pi user will not exist, replaced by nwhs
The HPC_LinuxGUI is set to run with sudo permissions via setcap
"""

APP_USER = "nwhs"
LEGACY_LOGIN_USERS = ("pi",)
HMI_HOSTNAME = "hpc"
MQTT_HOST = "127.0.0.1"
AUTO_REBOOT = True
RELEASE_REPOSITORY = ("https://github.com/NyleWaterHeatingSystems/hpc-releases.git")


# Salted SHA-512 crypt hash for the standard deployment password. The literal
# password is intentionally not stored in this source or the compiled program.
# gen with: openssl passwd -6 <new_password>
APP_PASSWORD_HASH = (
    "$6$qBuEoYkjKWbrHgkX$"
    "v/sS5WyBz7TuryebGPQV6oSSrQ9XWZcpkURMW2UeMsTapJXDK12Xt3ZtzyCXOdSh"
    "Iw1xKqS37Wg/wlI82ouLy0"
)


LOG_FILE = Path("/var/log/hpc-stock-installer.log")

def application_directory():
    """
    Directory containing stock-hmi.py, or the compiled stock-hmi executable.
    The external bin/ and debs/ directories live here.
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent

    return Path(__file__).resolve().parent


def calculate_sha256(filename):
    digest = hashlib.sha256()

    with filename.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)

    return digest.hexdigest()


def update_installer_payload():
    """
    Download the latest HMI release and update this installer's bin/ payload.

    This modifies the installer package on the maintainer's computer.
    It does not update an already-provisioned HMI.
    """
    installer_directory = application_directory()
    bin_directory = installer_directory / "bin"
    settings_file = bin_directory / "settings.txt"

    if not bin_directory.is_dir():
        raise RuntimeError(f"Missing installer payload directory: {bin_directory}")

    #if not settings_file.is_file():
        #raise RuntimeError(f"Missing settings file: {settings_file}")

    with tempfile.TemporaryDirectory(prefix="hpc-release-") as temp_name:
        temp_directory = Path(temp_name)
        repository_directory = temp_directory / "hpc-releases"

        print("Downloading latest HPC release")

        subprocess.run(
            [
                "git",
                "clone",
                "--depth",
                "1",
                "--filter=blob:none",
                "--sparse",
                "--branch",
                "main",
                "--no-tags",
                RELEASE_REPOSITORY,
                str(repository_directory),
            ],
            check=True,
        )

        current_file = repository_directory / "CURRENT"
        if not current_file.is_file():
            raise RuntimeError(f"Release repository is missing CURRENT: {current_file}")

        release_version = current_file.read_text(encoding="utf-8").strip()
        if not re.fullmatch(r"v[0-9][A-Za-z0-9._+-]*", release_version):
            raise RuntimeError(f"Invalid release label in CURRENT: {release_version!r}")

        subprocess.run(
            [
                "git", "-C", str(repository_directory),
                "sparse-checkout", "set", "--cone", f"versions/{release_version}",
            ],
            check=True,
        )

        latest_directory = repository_directory / "versions" / release_version
        manifest_file = latest_directory / "manifest.json"

        if not manifest_file.is_file():
            raise RuntimeError(
                f"Release does not contain a manifest: {manifest_file}"
            )

        with manifest_file.open("r", encoding="utf-8") as source:
            manifest = json.load(source)

        try:
            manifest_version = manifest["release_version"]
            hmi_component = manifest["components"]["hmi"]
            release_filename = hmi_component["file"]
            expected_sha256 = hmi_component["sha256"].lower()
        except (KeyError, TypeError) as error:
            raise RuntimeError(
                "The release manifest does not contain a valid HMI component"
            ) from error

        if manifest_version != release_version:
            raise RuntimeError(
                f"Manifest version {manifest_version!r} does not match CURRENT "
                f"{release_version!r}"
            )

        if release_filename != f"hmi_{release_version}.bin":
            raise RuntimeError(
                f"Invalid HMI filename in manifest: {release_filename}"
            )

        release_binary = latest_directory / release_filename
        release_assets = latest_directory / "assets"

        if not release_binary.is_file():
            raise RuntimeError(
                f"HMI release binary does not exist: {release_binary}"
            )

        if not release_assets.is_dir():
            raise RuntimeError(
                f"HMI release assets do not exist: {release_assets}"
            )

        actual_sha256 = calculate_sha256(release_binary)

        if actual_sha256.lower() != expected_sha256:
            raise RuntimeError(
                "HMI binary SHA-256 verification failed:\n"
                f"  Expected: {expected_sha256}\n"
                f"  Actual:   {actual_sha256}"
            )

        # Assemble the complete replacement before touching bin/.
        staged_bin = installer_directory / ".bin-update"

        if staged_bin.exists():
            shutil.rmtree(staged_bin)

        # Preserve settings.txt and any other installer-specific bin files.
        shutil.copytree(bin_directory, staged_bin)

        # Copy every release file, replacing complete directories so removed
        # assets do not survive an update. Keep the installer's local settings.
        for source in latest_directory.iterdir():
            if source.name == "settings.txt":
                continue
            destination = staged_bin / source.name
            if destination.is_symlink() or destination.is_file():
                destination.unlink()
            elif destination.exists():
                shutil.rmtree(destination)
            if source.is_dir():
                shutil.copytree(source, destination)
            else:
                shutil.copy2(source, destination)

        installed_binary = staged_bin / "HPC_LinuxGUI"
        os.replace(staged_bin / release_filename, installed_binary)
        installed_binary.chmod(0o755)

        # Record exactly which upstream release supplied this payload.
        shutil.copy2(
            manifest_file,
            staged_bin / "release-manifest.json",
        )

        previous_bin = installer_directory / ".bin-previous"

        if previous_bin.exists():
            shutil.rmtree(previous_bin)

        os.replace(bin_directory, previous_bin)

        try:
            os.replace(staged_bin, bin_directory)
        except Exception:
            os.replace(previous_bin, bin_directory)
            raise
        else:
            shutil.rmtree(previous_bin)

        print(f"Installer payload updated to {release_version}")
        print(f"HMI source file: {release_filename}")
        print(f"Installed as: {bin_directory / 'HPC_LinuxGUI'}")

def frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def launcher_command(*extra: str) -> list[str]:
    if frozen():
        return [str(Path(sys.executable).resolve()), *extra]
    return [sys.executable, str(Path(__file__).resolve()), *extra]


def bundle_directory() -> Path:
    if frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def show_notification(title: str, message: str, urgency: str = "normal") -> None:
    notifier = shutil.which("notify-send")
    if not notifier:
        return
    subprocess.run(
        [notifier, f"--urgency={urgency}", title, message],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def open_own_terminal() -> bool:
    terminal = shutil.which("x-terminal-emulator")
    if not terminal:
        return False
    subprocess.Popen(
        [terminal, "-e", *launcher_command("--terminal")],
        start_new_session=True,
    )
    return True


def elevate_without_prompt() -> int:
    sudo = shutil.which("sudo")
    if not sudo:
        show_notification(
            "HPC installer failed",
            "sudo is not installed on the stock image.",
            "critical",
        )
        return 1

    result = subprocess.run([sudo, "-n", *launcher_command("--as-root")])
    if result.returncode != 0:
        message = (
            "The stock login does not have passwordless sudo. "
            "Automatic provisioning cannot continue."
        )
        print(f"\nERROR: {message}", file=sys.stderr)
        show_notification("HPC installer failed", message, "critical")
        time.sleep(15)
    return result.returncode


def configure_logging() -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    try:
        handlers.append(logging.FileHandler(LOG_FILE, mode="a", encoding="utf-8"))
    except OSError:
        pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(message)s",
        handlers=handlers,
    )


def run(command: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    logging.info("Running: %s", " ".join(command))
    return subprocess.run(command, check=check, text=True)


def command_path(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise RuntimeError(f"Required command was not found after package install: {name}")
    return path


def ensure_user() -> None:
    try:
        pwd.getpwnam(APP_USER)
    except KeyError:
        run(
            [
                "useradd",
                "--create-home",
                "--user-group",
                "--shell",
                "/bin/bash",
                APP_USER,
            ]
        )

    supplementary = []
    for group_name in (
        "sudo",
        "video",
        "render",
        "input",
        "plugdev",
        "dialout",
        "netdev",
        "gpio",
        "i2c",
        "spi",
    ):
        try:
            grp.getgrnam(group_name)
        except KeyError:
            continue
        supplementary.append(group_name)

    if supplementary:
        run(["usermod", "--append", "--groups", ",".join(supplementary), APP_USER])

    run(["usermod", "--shell", "/bin/bash", APP_USER])

    # usermod receives the hash as an argument without invoking a shell.
    run(["usermod", "--password", APP_PASSWORD_HASH, APP_USER])


def install_application(source_dir: Path, app_dir: Path) -> None:
    executable = source_dir / "HPC_LinuxGUI"
    assets = source_dir / "assets"
    if not executable.is_file():
        raise RuntimeError(f"Missing application: {executable}")
    if not assets.is_dir():
        raise RuntimeError(f"Missing assets directory: {assets}")

    app_dir.mkdir(parents=True, exist_ok=True)
    if source_dir.resolve() != app_dir.resolve():
        run(
            [
                command_path("rsync"),
                "-a",
                "--delete",
                f"--chown={APP_USER}:{APP_USER}",
                f"{source_dir}/",
                f"{app_dir}/",
            ]
        )
    run(["chown", "-R", f"{APP_USER}:{APP_USER}", str(app_dir.parent)])
    run(["chmod", "0755", str(app_dir / "HPC_LinuxGUI")])

    dependency_check = subprocess.run(
        [command_path("ldd"), str(app_dir / "HPC_LinuxGUI")],
        check=False,
        capture_output=True,
        text=True,
    )
    logging.info("ldd output:\n%s", dependency_check.stdout.strip())
    combined_output = dependency_check.stdout + dependency_check.stderr
    if dependency_check.returncode != 0 or "not found" in combined_output:
        raise RuntimeError(f"HPC_LinuxGUI dependency check failed:\n{combined_output}")

    installed_executable = app_dir / "HPC_LinuxGUI"
    run(
        [
            command_path("setcap"),
            "cap_net_admin,cap_net_raw+ep",
            str(installed_executable),
        ]
    )

def configure_hostname() -> None:
    run(["hostnamectl", "set-hostname", HMI_HOSTNAME])

    hosts_path = Path("/etc/hosts")
    lines = hosts_path.read_text(encoding="utf-8").splitlines()
    replacement = f"127.0.1.1\t{HMI_HOSTNAME}"
    replaced = False
    updated = []
    for line in lines:
        if not replaced and re.match(r"^\s*127\.0\.1\.1(?:\s|$)", line):
            updated.append(replacement)
            replaced = True
        else:
            updated.append(line)
    if not replaced:
        updated.extend(("", replacement))
    hosts_path.write_text("\n".join(updated) + "\n", encoding="utf-8")


def configure_sudo_access() -> None:
    # Membership in sudo grants normal administrative access using the nwhs
    # password. HPC_LinuxGUI invokes nmcli without a terminal, so that one
    # command must remain passwordless.
    # Remove the filename used by earlier revisions of this installer.
    Path(f"/etc/sudoers.d/{APP_USER}-networkmanager").unlink(missing_ok=True)

    sudoers = Path(f"/etc/sudoers.d/{APP_USER}-hpc")
    sudoers.write_text(
        f"{APP_USER} ALL=(ALL:ALL) ALL\n"
        f"{APP_USER} ALL=(root) NOPASSWD: {command_path('nmcli')}\n"
        f"{APP_USER} ALL=(root) NOPASSWD: {command_path('ip')}\n",
        encoding="utf-8",
    )
    sudoers.chmod(0o440)
    run([command_path("visudo"), "--check", "--file", str(sudoers)])

def install_root_file(source: Path, destination: Path, mode: int) -> None:
    if not source.is_file():
        raise RuntimeError(f"Missing file in the installer: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    os.chown(destination, 0, 0)
    destination.chmod(mode)


def configure_network_access() -> None:
    """Let the app (nwhs) change NetworkManager profiles, e.g. eth1-mcp's address
    from the unit number, without sudo. The rule ships with the release in bin/."""
    rules_directory = Path("/etc/polkit-1/rules.d")
    if not rules_directory.is_dir():
        raise RuntimeError(f"polkitd is not installed (no {rules_directory})")
    # Must sort before 49-polkit-pkla-compat.rules, whose NetworkManager policy
    # refuses a service that has no login session. 50- was an earlier name.
    (rules_directory / "50-hpc-hmi-networkmanager.rules").unlink(missing_ok=True)
    install_root_file(
        bundle_directory() / "bin" / "hmi-networkmanager.rules",
        rules_directory / "40-hpc-hmi-networkmanager.rules",
        0o644,
    )


def configure_gateway_ports() -> None:
    """Forward UDP 5324/5325 on every HMI address to the HPC's 2324/2325, for
    hpc-gateway. Installs a boot service; see hpc-gateway-ports.sh."""
    script = bundle_directory() / "hpc-gateway-ports.sh"
    if not script.is_file():
        raise RuntimeError(f"Missing file in the installer: {script}")
    run(["sh", str(script), "install"])


def configure_usb_update() -> None:
    """Install HMI releases from USB drives (hpc-releases/ at the drive's root)."""
    updater = Path("/usr/local/sbin/hpc-usb-update")
    install_root_file(bundle_directory() / "bin" / "hpc-usb-update.py", updater, 0o755)
    # This installer has just replaced the app, so a release staged from a drive
    # before it is stale: left in place, the next boot would offer it again.
    shutil.rmtree("/var/lib/hpc-hmi/update/stage", ignore_errors=True)
    # The breaking changes between releases, which the updater warns about. Optional.
    changes = bundle_directory() / "BREAKING_CHANGES.json"
    if changes.is_file():
        install_root_file(changes, Path("/usr/local/share/hpc-hmi/breaking-changes.json"), 0o644)

    units = {
        # After the app: at boot a drive that is already plugged in is seen long
        # before the app starts, and the scan must wait for the app's mount rather
        # than mount the drive read-only itself (the app then can't log to it).
        "hpc-usb-update@.service": f"""[Unit]
Description=Check USB drive %I for an HMI release
After=hmi.service

[Service]
Type=oneshot
ExecStart={updater} --scan /dev/%I
""",
        # Started by the panel creating /run/hpc-update/install.
        "hpc-usb-update-apply.service": f"""[Unit]
Description=Install the HMI release copied from a USB drive

[Service]
Type=oneshot
ExecStart={updater} --apply
TimeoutStartSec=300
""",
        "hpc-usb-update-apply.path": """[Unit]
Description=Watch for the panel asking to install an HMI release

[Path]
PathExists=/run/hpc-update/install

[Install]
WantedBy=multi-user.target
""",
        # Ordered before the install service, not its .path: a path unit comes
        # before basic.target, and systemd would break that cycle by dropping the
        # .path. A request seen early waits for this instead.
        "hpc-usb-update-boot.service": f"""[Unit]
Description=Recover from an interrupted HMI update
After=local-fs.target
Before=hmi.service hpc-usb-update-apply.service

[Service]
Type=oneshot
ExecStart={updater} --boot

[Install]
WantedBy=multi-user.target
""",
    }
    for name, text in units.items():
        Path("/etc/systemd/system", name).write_text(text, encoding="utf-8")

    # vfat only: the app's log drive code mounts nothing else.
    Path("/etc/udev/rules.d/99-hpc-usb-update.rules").write_text(
        'ACTION=="add", SUBSYSTEM=="block", ENV{ID_BUS}=="usb", ENV{ID_FS_TYPE}=="vfat", '
        'TAG+="systemd", ENV{SYSTEMD_WANTS}+="hpc-usb-update@%k.service"\n',
        encoding="utf-8",
    )

    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", "hpc-usb-update-apply.path", "hpc-usb-update-boot.service"])
    run(["udevadm", "control", "--reload-rules"])


def configure_touchscreen_udev() -> None:
    rules_path = Path("/etc/udev/rules.d/99-touchscreen.rules")
    rules_path.write_text(
        'SUBSYSTEM=="input", KERNEL=="event*", '
        'ENV{ID_INPUT_TOUCHSCREEN}=="1", '
        'SYMLINK+="input/touchscreen", TAG+="systemd"\n',
        encoding="utf-8",
    )

    run(["udevadm", "control", "--reload-rules"])
    run(["udevadm", "trigger", "--subsystem-match=input"])

def configure_legacy_user_cleanup() -> None:
    """Lock old login users now and remove them safely during the reboot."""
    legacy_users = []
    for user_name in LEGACY_LOGIN_USERS:
        if user_name == APP_USER:
            continue
        try:
            pwd.getpwnam(user_name)
        except KeyError:
            continue
        legacy_users.append(user_name)
        run(["usermod", "--lock", user_name])

    cleanup_script = Path("/usr/local/sbin/hpc-remove-legacy-users")
    cleanup_unit = Path("/etc/systemd/system/hpc-remove-legacy-users.service")
    marker = Path("/var/lib/hpc-hmi/remove-legacy-users")

    if not legacy_users:
        marker.unlink(missing_ok=True)
        cleanup_script.unlink(missing_ok=True)
        cleanup_unit.unlink(missing_ok=True)
        run(
            ["systemctl", "disable", "hpc-remove-legacy-users.service"],
            check=False,
        )
        run(["systemctl", "daemon-reload"])
        return

    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("\n".join(legacy_users) + "\n", encoding="utf-8")

    cleanup_script.write_text(
        """#!/bin/sh
set -eu

while IFS= read -r user_name; do
    [ -n "$user_name" ] || continue
    if getent passwd "$user_name" >/dev/null; then
        loginctl disable-linger "$user_name" >/dev/null 2>&1 || true
        loginctl terminate-user "$user_name" >/dev/null 2>&1 || true
        pkill -KILL -u "$user_name" >/dev/null 2>&1 || true
        userdel --remove "$user_name"
    fi
done < /var/lib/hpc-hmi/remove-legacy-users

rm -f /var/lib/hpc-hmi/remove-legacy-users
systemctl disable hpc-remove-legacy-users.service >/dev/null 2>&1 || true
""",
        encoding="utf-8",
    )
    cleanup_script.chmod(0o755)

    cleanup_unit.write_text(
        """[Unit]
Description=Remove legacy HPC login users
ConditionPathExists=/var/lib/hpc-hmi/remove-legacy-users
After=local-fs.target systemd-logind.service systemd-user-sessions.service
Before=getty@tty1.service hmi.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/hpc-remove-legacy-users

[Install]
WantedBy=multi-user.target
""",
        encoding="utf-8",
    )

    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", "hpc-remove-legacy-users.service"])

def configure_logrotate() -> None:
    logrotate = command_path("logrotate")
    config = Path("/etc/logrotate.d/hpc")
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        """/var/log/hpc/data/*/*/*.csv {
    daily
    maxsize 100M
    rotate 7300
    compress
    nodelaycompress
    missingok
    notifempty
    copytruncate
}
""",
        encoding="utf-8",
    )
    os.chown(config, 0, 0)
    config.chmod(0o644)

    # Validate without rotating or changing the rotation state.
    #run([logrotate, "--debug", "/etc/logrotate.conf"])
    run(["systemctl", "enable", "--now", "logrotate.timer"])

def configure_boot(app_dir: Path) -> None:
    existing_groups = []
    for group_name in ("video", "render", "input", "dialout", "netdev", "gpio", "i2c", "spi", "plugdev"):
        try:
            grp.getgrnam(group_name)
        except KeyError:
            continue
        existing_groups.append(group_name)
    groups_line = ""
    if existing_groups:
        groups_line = f"SupplementaryGroups={' '.join(existing_groups)}\n"

    console_service_text = f"""[Unit]
Description=Prepare tty1 for the HPC framebuffer HMI
After=getty@tty1.service
Before=hmi.service

[Service]
Type=oneshot
ExecStart=/bin/sh -c '{command_path('chvt')} 1; {command_path('setterm')} --cursor off --blank 0 < /dev/tty1 > /dev/tty1'
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
"""
    Path("/etc/systemd/system/hmi-console.service").write_text(
        console_service_text,
        encoding="utf-8",
    )

    service_text = f"""[Unit]
Description=HPC framebuffer HMI
Wants=NetworkManager.service 
After=NetworkManager.service systemd-user-sessions.service

[Service]
Type=simple
User=nwhs
Group=nwhs
SupplementaryGroups=video render input dialout netdev gpio i2c spi tty
WorkingDirectory=/home/nwhs/hpc-hmi/bin
Environment=HOME=/home/nwhs
Environment="QT_QPA_EVDEV_TOUCHSCREEN_PARAMETERS=/dev/input/touchscreen"
Environment="TSLIB_TSDEVICE=/dev/input/touchscreen"
Environment="SDL_MOUSEDEV=/dev/input/touchscreen"
# Turn off cursor, and disable blinks
ExecStartPre=+/bin/sh -c '/usr/bin/setterm --term linux --clear all --cursor off < /dev/tty1 > /dev/tty1'
ExecStartPre=+/bin/sh -c 'echo 0 > /sys/class/graphics/fbcon/cursor_blink'
ExecStart=/home/nwhs/hpc-hmi/bin/HPC_LinuxGUI 192.168.0.2
Restart=always
RestartSec=2
StandardInput=null
StandardOutput=journal
StandardError=journal


[Install]
WantedBy=multi-user.target
"""
    # The release's hmi.service is the one USB updates install, so use it when the
    # payload has one (it adds the log and USB-drive directories and capabilities).
    release_service = app_dir / "hmi.service"
    if release_service.is_file():
        service_text = release_service.read_text(encoding="utf-8")
        logging.info("Using the release's hmi.service: %s", release_service)
    Path("/etc/systemd/system/hmi.service").write_text(service_text, encoding="utf-8")

    autologin_dir = Path("/etc/systemd/system/getty@tty1.service.d")
    autologin_dir.mkdir(parents=True, exist_ok=True)
    agetty = shutil.which("agetty") or "/sbin/agetty"
    autologin_text = f"""[Service]
ExecStart=
ExecStart=-{agetty} --autologin {APP_USER} --noclear %I $TERM
"""
    (autologin_dir / "autologin.conf").write_text(autologin_text, encoding="utf-8")

    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", "--now", "ssh.service"])
    run(
        [
            "systemctl",
            "enable",
            "NetworkManager.service",
            "getty@tty1.service",
            "hmi-console.service",
            "hmi.service",
        ]
    )
    run(["systemctl", "disable", "NetworkManager-wait-online.service"], check=False)
    run(["systemctl", "mask", "NetworkManager-wait-online.service"], check=False)
    run(["systemctl", "set-default", "multi-user.target"])
    run(["systemctl", "disable", "display-manager.service"], check=False)


def provision() -> None:
    source_dir = bundle_directory() / "bin"
    app_dir = Path(f"/home/{APP_USER}/hpc-hmi/bin")

    logging.info("Starting stock EDATEC application-layer provisioning")
    logging.info("Application source: %s", source_dir)

    env = os.environ.copy()
    env["DEBIAN_FRONTEND"] = "noninteractive"
    logging.info("Installing runtime packages")
    deb_dir = bundle_directory() / "debs"
    deb_files = sorted(deb_dir.glob("*.deb"))

    if not deb_files:
        raise RuntimeError(f"No offline packages found in: {deb_dir}")

    subprocess.run(
        [
            "dpkg",
            "--install",
            *map(str, deb_files),
        ],
        check=True,
        env=env,
    )

    ensure_user()
    configure_logrotate()
    install_application(source_dir, app_dir)
    configure_hostname()
    configure_sudo_access()
    configure_touchscreen_udev()
    configure_boot(app_dir)
    run([command_path("python3"), str(bundle_directory() / "install_hmi_network.py"), "--install"])
    configure_network_access()
    configure_gateway_ports()
    configure_usb_update()
    configure_legacy_user_cleanup()

    marker_dir = Path("/var/lib/hpc-hmi")
    marker_dir.mkdir(parents=True, exist_ok=True)
    (marker_dir / "stock-os-provisioned").write_text(
        "EDATEC driver configuration preserved; application layer installed.\n",
        encoding="utf-8",
    )

    logging.info("Provisioning completed successfully")
    logging.info("The system will reboot in five seconds")
    show_notification("HPC installer", "Installation complete; rebooting.")
    time.sleep(5)
    if AUTO_REBOOT:
        run(["systemctl", "reboot", "--no-block"])


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Provision a stock EDATEC HMI"
    )

    parser.add_argument(
        "--update",
        action="store_true",
        help=(
            "refresh bin/ from the release selected by "
            "hpc-releases/CURRENT (versions/<label>/), then exit"
        ),
    )

    # Internal arguments used when relaunching from the desktop or through sudo.
    parser.add_argument(
        "--terminal",
        action="store_true",
        help=argparse.SUPPRESS,
    )

    parser.add_argument(
        "--as-root",
        action="store_true",
        help=argparse.SUPPRESS,
    )

    args = parser.parse_args()

    # Maintainer operation. It must never fall through into provisioning.
    if args.update:
        update_installer_payload()
        return 0

    # Everything below this point is the stock-HMI installation operation.
    if os.geteuid() != 0:
        if not sys.stdout.isatty() and not args.terminal:
            if open_own_terminal():
                return 0

        return elevate_without_prompt()

    configure_logging()

    try:
        provision()
    except Exception as exc:
        logging.error("Provisioning failed: %s", exc)
        logging.error("%s", traceback.format_exc())
        show_notification("HPC installer failed", str(exc), "critical")
        time.sleep(20)
        return 1

    return 0


if __name__ == "__main__":
    try:
        exit_status = main()
    except (
        OSError,
        RuntimeError,
        json.JSONDecodeError,
        subprocess.CalledProcessError,
    ) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        exit_status = 1

    raise SystemExit(exit_status)
