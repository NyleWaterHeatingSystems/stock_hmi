#!/usr/bin/env python3
"""Zero-input provisioning for an EDATEC stock OS (Debian 13 Trixie) running HPC_LinuxGUI."""

from __future__ import annotations
import argparse
from datetime import datetime, timezone
import grp
import hashlib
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
import tempfile
import threading
import time
"""
Runs on the HMI as root, from the root of a USB stick laid out as:

  New_stock-hmi.py          the installer (this file): the only thing to run
  BREAKING_CHANGES.json     breaking changes between releases, for the panel's USB updater
  PROVISIONING/             what only provisioning uses:
    install_hmi_network.py    stages the three NetworkManager profiles
    hpc-gateway-ports.sh      exposes the HPC's variable proxies for hpc-gateway
    debs/                     offline Trixie arm64 packages (debs/trixie/ is used instead when it exists)
    installation_log*.log     written by each run
  hpc-releases/             the HMI release, as in the hpc-releases repo: CURRENT names a folder in versions/
                            (HPC_LinuxGUI as hmi_<release>.bin, assets/, manifest.json, hmi.service,
                            hmi-networkmanager.rules, hpc-usb-update.py). Provisioning installs it; a provisioned
                            panel offers it as an update when the stick is plugged in (hpc-usb-update reads
                            this folder by this name).

Maintainer commands (no root needed):
  New_stock-hmi.py --update      refresh hpc-releases/ from the hpc-releases repo's CURRENT, then exit
  New_stock-hmi.py --check-debs  check PROVISIONING/debs/ against Trixie, then exit (full check when run on the HMI)

The stock OS is assumed to be pre-provisioned with a login user with passwordless sudo (pi / raspberry on the
EDATEC image). Upon completion every regular login user other than nwhs is removed. The app gets its
capabilities from hmi.service (AmbientCapabilities) and changes the network through polkit.
"""

APP_USER = "nwhs"
# Debian's range for regular (human) login accounts; see UID_MIN/UID_MAX
# in /etc/login.defs. System accounts and nobody (65534) fall outside it.
REGULAR_UID_RANGE = range(1000, 60000)
HMI_HOSTNAME = "hpc"
MQTT_HOST = "127.0.0.1"
AUTO_REBOOT = True
RELEASE_REPOSITORY = "https://github.com/NyleWaterHeatingSystems/hpc-releases.git"

# The OS this kit's packages are built for, and the architectures they may have.
TARGET_OS = "trixie"
TARGET_ARCHITECTURES = {"arm64", "all"}
# The Trixie packages this kit may install, by SHA-256: each is Debian's own build, as listed in
# http://deb.debian.org/debian/dists/trixie/main/binary-arm64/Packages.xz. Every .deb in PROVISIONING/debs/
# must be one of these, so a package from another Debian release (or a damaged copy) stops provisioning
# before anything is changed. To add or update a package, take the .deb from Debian's trixie archive and add
# its name and SHA-256 here (sha256sum <file>; check the hash appears in that Packages index).
TRIXIE_DEBS = {
    "iptables_1.8.11-2_arm64.deb": "441a3c4b202f83cb1c2609c9eff768229ce991c2f49bea37416168028bc23e95",
    "libip4tc2_1.8.11-2_arm64.deb": "e2d86b0b1b5d06b529cf60f3876970b02c1ae1147555bfcf1c5b17bfdae992ca",
    "libip6tc2_1.8.11-2_arm64.deb": "3ab7581ae06d0b7109ec60907a063ef167446e492f30918dcb20faed810d172d",
    "libpaho-mqtt1.3_1.3.14-2_arm64.deb": "88d650541749d7b53a012e567e3d546206054583e0f4f3f38dbc3159e7d47e3a",
}
# Release manifest components that provisioning cannot do without. "hmi" is installed as HPC_LinuxGUI.
REQUIRED_COMPONENTS = ("hmi", "hmi_service", "hmi_polkit_rules")

BOOT_DIRECTORY = Path("/boot/firmware")
# Boot text goes to tty3, not to the panel on tty1.
QUIET_BOOT_ARGUMENTS = (
    "console=tty3",
    "quiet",
    "loglevel=3",
    "systemd.show_status=false",
    "logo.nologo",
    "vt.global_cursor_default=0",
    "consoleblank=0",
)


# Salted SHA-512 crypt hash for the standard deployment password. The literal
# password is intentionally not stored in this source or the compiled program.
# gen with: openssl passwd -6 <new_password>
APP_PASSWORD_HASH = (
    "$6$qBuEoYkjKWbrHgkX$"
    "v/sS5WyBz7TuryebGPQV6oSSrQ9XWZcpkURMW2UeMsTapJXDK12Xt3ZtzyCXOdSh"
    "Iw1xKqS37Wg/wlI82ouLy0"
)


# Every run logs to installation_log<date>.log next to this script (the USB kit), so the log comes back
# with the stick. Provisioning also keeps a copy on the HMI in SYSTEM_LOG_FILE.
LOG_FILE_PREFIX = "installation_log"
# Everything the latest run showed on the screen, at the stick's root: see capture_screen.
SCREEN_LOG_NAME = "install.log"
# Whether this run started in a terminal. Taken before capture_screen turns stdout into a pipe.
STARTED_IN_TERMINAL = False
SYSTEM_LOG_FILE = Path("/var/log/hpc-stock-installer.log")
# os-release style KEY=value record of what is installed: the golden image
# writes HPC_GOLDEN (its hpc-images ID), provisioning writes HPC_SETUP_DATE and
# HPC_OS (the Debian codename), the app install HPC_APP*.
RELEASE_INFO_FILE = Path("/etc/hpc-release")
OS_RELEASE_FILE = Path("/etc/os-release")

# The stick's layout, next to this script (see the docstring).
PROVISIONING_FOLDER = "PROVISIONING"
# The name the panel's USB updater looks for (RELEASE_FOLDERS in hpc-usb-update.py): don't rename it.
RELEASES_FOLDER = "hpc-releases"
RELEASE_NAME_PATTERN = re.compile(r"v[0-9][A-Za-z0-9._+-]*")


def frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def bundle_directory() -> Path:
    """Directory containing this script (or the compiled program): the stick's root."""
    if frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def provisioning_directory() -> Path:
    return bundle_directory() / PROVISIONING_FOLDER


def release_directory() -> Path:
    """hpc-releases/versions/<the release CURRENT names>/ on the stick."""
    releases = bundle_directory() / RELEASES_FOLDER
    current = releases / "CURRENT"
    if not current.is_file():
        raise RuntimeError(f"Missing {current}: the stick needs {RELEASES_FOLDER}/ (refresh it with --update)")
    name = current.read_text(encoding="utf-8").strip()
    if not RELEASE_NAME_PATTERN.fullmatch(name):
        raise RuntimeError(f"Invalid release name in {current}: {name!r}")
    directory = releases / "versions" / name
    if not directory.is_dir():
        raise RuntimeError(f"{current} names {name}, but {directory} does not exist")
    return directory


def launcher_command(*extra: str) -> list[str]:
    if frozen():
        return [str(Path(sys.executable).resolve()), *extra]
    return [sys.executable, str(Path(__file__).resolve()), *extra]


def calculate_sha256(filename: Path) -> str:
    digest = hashlib.sha256()
    with filename.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def file_components(manifest: dict) -> dict[str, dict]:
    """The manifest components that are single files (assets is a directory)."""
    components = manifest.get("components")
    if not isinstance(components, dict):
        raise RuntimeError("The release manifest has no components")
    return {name: component for name, component in components.items()
            if isinstance(component, dict) and "file" in component}


def verify_component(directory: Path, name: str, component: dict, installed_name: str | None = None) -> Path:
    """The file for a manifest component in directory, verified against its SHA-256."""
    filename = component.get("file")
    expected_sha256 = str(component.get("sha256", "")).lower()
    # Prevent a manifest filename from escaping the release directory.
    if not isinstance(filename, str) or Path(filename).name != filename:
        raise RuntimeError(f"Invalid {name} filename in manifest: {filename!r}")
    if not expected_sha256:
        raise RuntimeError(f"The release manifest has no SHA-256 for {name}")
    path = directory / (installed_name or filename)
    if not path.is_file():
        raise RuntimeError(f"Release {name} file does not exist: {path}")
    actual_sha256 = calculate_sha256(path)
    if actual_sha256 != expected_sha256:
        raise RuntimeError(
            f"Release {name} SHA-256 verification failed ({path}):\n"
            f"  Expected: {expected_sha256}\n"
            f"  Actual:   {actual_sha256}"
        )
    return path


def assets_sha256(assets_dir: Path) -> str:
    """Same as HPC_Firmware tools/create_release.sh and hpc-usb-update.py: a SHA-256 of the sorted sha256sum list."""
    listing = hashlib.sha256()
    root = assets_dir.parent
    for path in sorted((p for p in assets_dir.rglob("*") if p.is_file()),
                       key=lambda p: p.relative_to(root).as_posix().encode()):
        listing.update(f"{calculate_sha256(path)}  {path.relative_to(root).as_posix()}\n".encode())
    return listing.hexdigest()


def verify_release(directory: Path, manifest: dict) -> None:
    """Check a release folder against its manifest: every file it lists, and the assets."""
    components = file_components(manifest)
    missing = [name for name in REQUIRED_COMPONENTS if name not in components]
    if missing:
        raise RuntimeError(
            f"The release manifest has no {', '.join(missing)} component "
            "(v2.0.10 and earlier don't ship it; use a newer release)"
        )
    for name, component in components.items():
        verify_component(directory, name, component)
    assets = directory / "assets"
    if not assets.is_dir():
        raise RuntimeError(f"Release assets do not exist: {assets}")
    try:
        expected_assets = str(manifest["components"]["assets"]["sha256"]).lower()
    except (KeyError, TypeError) as error:
        raise RuntimeError("The release manifest has no assets checksum; use a newer release") from error
    if assets_sha256(assets) != expected_assets:
        raise RuntimeError(f"Release assets failed their SHA-256 check: {assets}")


def update_installer_payload() -> None:
    """
    Download the release hpc-releases/CURRENT names on GitHub into this kit's hpc-releases/.

    This modifies the kit (the stick, or the folder copied to it) on the maintainer's computer.
    It does not update an already-provisioned HMI.
    """
    installer_directory = bundle_directory()
    releases_directory = installer_directory / RELEASES_FOLDER

    with tempfile.TemporaryDirectory(prefix="hpc-release-") as temp_name:
        repository_directory = Path(temp_name) / "hpc-releases"

        logging.info("Downloading latest HPC release")
        run(
            [
                "git", "clone", "--depth", "1", "--filter=blob:none", "--sparse",
                "--branch", "main", "--no-tags", RELEASE_REPOSITORY, str(repository_directory),
            ],
        )

        current_file = repository_directory / "CURRENT"
        if not current_file.is_file():
            raise RuntimeError(f"Release repository is missing CURRENT: {current_file}")
        release_version = current_file.read_text(encoding="utf-8").strip()
        if not RELEASE_NAME_PATTERN.fullmatch(release_version):
            raise RuntimeError(f"Invalid release label in CURRENT: {release_version!r}")

        run(
            [
                "git", "-C", str(repository_directory),
                "sparse-checkout", "set", "--cone", f"versions/{release_version}",
            ],
        )

        latest_directory = repository_directory / "versions" / release_version
        manifest_file = latest_directory / "manifest.json"
        if not manifest_file.is_file():
            raise RuntimeError(f"Release does not contain a manifest: {manifest_file}")
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        if manifest.get("release_version") != release_version:
            raise RuntimeError(
                f"Manifest version {manifest.get('release_version')!r} does not match CURRENT {release_version!r}"
            )
        verify_release(latest_directory, manifest)

        # Assemble the new hpc-releases/ next to the old one, then swap it in.
        # copyfile only: a FAT stick can't hold Unix permissions.
        staged = installer_directory / f".{RELEASES_FOLDER}-update"
        previous = installer_directory / f".{RELEASES_FOLDER}-previous"
        for leftover in (staged, previous):
            if leftover.exists():
                shutil.rmtree(leftover)
        shutil.copytree(latest_directory, staged / "versions" / release_version,
                        copy_function=shutil.copyfile)
        (staged / "CURRENT").write_text(release_version + "\n", encoding="utf-8")

        if releases_directory.exists():
            os.replace(releases_directory, previous)
        try:
            os.replace(staged, releases_directory)
        except Exception:
            if previous.exists():
                os.replace(previous, releases_directory)
            raise
        shutil.rmtree(previous, ignore_errors=True)

        logging.info("%s/ now holds %s", releases_directory, release_version)


# --- Offline package check -------------------------------------------------

DEB_FIELDS = ("Package", "Version", "Architecture", "Pre-Depends", "Depends", "Provides")
# name[:arch] [(op version)]
RELATION_PATTERN = re.compile(
    r"^([a-z0-9][a-z0-9+.-]*)(?::[a-z0-9-]+)?\s*(?:\(\s*(<<|<=|=|>=|>>)\s*([^)\s]+)\s*\))?$"
)
# Architecture restrictions [arm64] and build profiles <!nocheck>, which don't apply to installed packages.
RELATION_QUALIFIERS = re.compile(r"\[[^\]]*\]|<[!a-z.][a-z0-9.!\s-]*>")


def deb_directory() -> Path:
    """PROVISIONING/debs/trixie/ when the kit has per-OS folders, otherwise PROVISIONING/debs/."""
    debs = provisioning_directory() / "debs"
    nested = debs / TARGET_OS
    return nested if nested.is_dir() else debs


def read_deb(path: Path) -> dict[str, str]:
    result = subprocess.run(
        [command_path("dpkg-deb"), "--field", str(path), *DEB_FIELDS],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"{path.name} is not a readable .deb: {result.stderr.strip()}")
    fields: dict[str, str] = {}
    key = None
    for line in result.stdout.splitlines():
        if line[:1] in (" ", "\t") and key:
            fields[key] += " " + line.strip()
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        fields[key] = value.strip()
    return fields


def parse_relations(text: str) -> list[list[tuple[str, str | None, str | None]]]:
    """A Depends-style field as AND groups of OR alternatives: [[(name, op, version), ...], ...]."""
    groups = []
    for group in text.split(","):
        if not group.strip():
            continue
        alternatives = []
        for alternative in group.split("|"):
            alternative = RELATION_QUALIFIERS.sub("", alternative).strip()
            match = RELATION_PATTERN.match(alternative)
            if not match:
                raise RuntimeError(f"Unreadable package relation: {alternative!r}")
            alternatives.append(match.groups())
        groups.append(alternatives)
    return groups


def version_compare(left: str, operator: str, right: str) -> bool:
    return subprocess.run(
        [command_path("dpkg"), "--compare-versions", left, operator, right], check=False
    ).returncode == 0


def installed_packages() -> tuple[dict[str, str], dict[str, list[str | None]]]:
    """Installed packages (name -> version), and what they provide (name -> versions, None if unversioned)."""
    result = subprocess.run(
        [command_path("dpkg-query"), "-W", "-f", "${db:Status-Abbrev}\t${Package}\t${Version}\t${Provides}\n"],
        capture_output=True, text=True, check=True,
    )
    packages: dict[str, str] = {}
    provides: dict[str, list[str | None]] = {}
    for line in result.stdout.splitlines():
        parts = line.split("\t")
        # Status-Abbrev is want, status, error: the second letter "i" is installed. The first is only what apt
        # should do with it, and is "h" for packages on hold (apt-mark hold), as an image may hold its own.
        if len(parts) != 4 or parts[0][1:2] != "i":
            continue
        _, package, version, provided = parts
        packages[package] = version
        add_provides(provides, provided)
    return packages, provides


def add_provides(provides: dict[str, list[str | None]], text: str) -> None:
    for group in parse_relations(text):
        for name, operator, version in group:
            provides.setdefault(name, []).append(version if operator == "=" else None)


def relation_satisfied(name: str, operator: str | None, version: str | None,
                       packages: dict[str, str], provides: dict[str, list[str | None]]) -> bool:
    if name in packages and (operator is None or version_compare(packages[name], operator, version)):
        return True
    # An unversioned Provides satisfies only an unversioned dependency (Debian policy 7.5).
    return any(operator is None or (provided is not None and version_compare(provided, operator, version))
               for provided in provides.get(name, []))


def describe_relation(group: list[tuple[str, str | None, str | None]]) -> str:
    return " | ".join(name + (f" ({operator} {version})" if operator else "") for name, operator, version in group)


def check_debs(system_check: bool) -> tuple[list[Path], list[str], list[str]]:
    """Check the offline packages against Trixie: (deb files, problems, notes).

    The static part (each package a known Trixie build, readable, arm64, one version per package) runs anywhere. With system_check, run on the HMI,
    it also checks the OS is Trixie, that no package would be downgraded, and that every dependency is met by the
    installed system plus the kit's own packages, which is what dpkg --install will need offline.
    """
    deb_dir = deb_directory()
    deb_files = sorted(deb_dir.glob("*.deb")) if deb_dir.is_dir() else []
    problems: list[str] = []
    notes = [f"Packages: {deb_dir}"]

    if not deb_files:
        others = sorted(p.name for p in deb_dir.iterdir() if p.is_dir()) if deb_dir.is_dir() else []
        hint = f" (it has {', '.join(others)}/; the Trixie packages go in debs/ or debs/{TARGET_OS}/)" if others else ""
        return [], [f"No offline packages found in {deb_dir}{hint}"], notes

    # First: every package must be a known Trixie build.
    for path in deb_files:
        expected = TRIXIE_DEBS.get(path.name)
        if expected is None:
            problems.append(f"{path.name} is not a known Trixie package (not in TRIXIE_DEBS)")
        elif calculate_sha256(path) != expected:
            problems.append(f"{path.name} does not match the Trixie package of that name (SHA-256 differs)")
    if problems:
        return deb_files, problems, notes
    notes.append(f"All {len(deb_files)} packages are known Trixie builds")

    debs: dict[str, dict[str, str]] = {}
    for path in deb_files:
        fields = read_deb(path)
        package = fields.get("Package", "")
        notes.append(f"  {path.name}: {package} {fields.get('Version')} ({fields.get('Architecture')})")
        if fields.get("Architecture") not in TARGET_ARCHITECTURES:
            problems.append(f"{path.name} is built for {fields.get('Architecture')}, not arm64")
        if package in debs:
            problems.append(f"{path.name} and {debs[package]['_file']} are both {package}: keep only the Trixie one")
        fields["_file"] = path.name
        debs[package] = fields

    if not system_check:
        notes.append("Dependency and version checks need the HMI: run --check-debs there for the full check.")
        return deb_files, problems, notes

    codename = os_codename()
    if codename != TARGET_OS:
        problems.append(f"This system runs {codename}; this kit's packages are for {TARGET_OS}")
    architecture = subprocess.run([command_path("dpkg"), "--print-architecture"],
                                  capture_output=True, text=True, check=True).stdout.strip()
    if architecture != "arm64":
        problems.append(f"This system's dpkg architecture is {architecture}, not arm64")

    installed, provides = installed_packages()
    available = dict(installed)
    for package, fields in debs.items():
        old = installed.get(package)
        if old and version_compare(old, ">>", fields["Version"]):
            problems.append(
                f"{fields['_file']} would downgrade {package} from {old} to {fields['Version']} "
                "(an older Debian release's package?)"
            )
        available[package] = fields["Version"]
        add_provides(provides, fields.get("Provides", ""))

    for package, fields in debs.items():
        for field in ("Pre-Depends", "Depends"):
            for group in parse_relations(fields.get(field, "")):
                if any(relation_satisfied(*alternative, available, provides) for alternative in group):
                    continue
                have = [f"{name} {available[name]}" for name, _, _ in group if name in available]
                problems.append(
                    f"{fields['_file']} needs {describe_relation(group)}; this system has "
                    + (", ".join(have) if have else "none of it")
                )
    return deb_files, problems, notes


def require_compatible_debs() -> list[Path]:
    """The kit's packages, after the full Trixie check; raises before anything on the HMI is changed."""
    deb_files, problems, notes = check_debs(system_check=True)
    for note in notes:
        logging.info("%s", note)
    if problems:
        raise RuntimeError(
            "The offline packages are not compatible with this HMI; nothing was changed:\n  "
            + "\n  ".join(problems)
        )
    logging.info("Offline packages are compatible with %s", TARGET_OS)
    return deb_files


def check_debs_command() -> int:
    on_hmi = platform.machine() == "aarch64"
    deb_files, problems, notes = check_debs(system_check=on_hmi)
    for note in notes:
        logging.info("%s", note)
    if problems:
        logging.error("NOT compatible:\n  %s", "\n  ".join(problems))
        return 1
    logging.info("OK: %d packages%s", len(deb_files),
                 f", compatible with this {TARGET_OS} HMI" if on_hmi else "")
    return 0


# --- Provisioning -----------------------------------------------------------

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


def open_own_terminal(log_path: Path) -> bool:
    terminal = shutil.which("x-terminal-emulator")
    if not terminal:
        return False
    logging.info("Reopening in %s", terminal)
    # The relaunched copy appends to this run's log file rather than starting another.
    subprocess.Popen(
        [terminal, "-e", *launcher_command("--terminal", "--log-file", str(log_path))],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return True


def elevate_without_prompt(log_path: Path) -> int:
    sudo = shutil.which("sudo")
    if not sudo:
        message = "sudo is not installed on the stock image."
        logging.error("%s", message)
        show_notification("HPC installer failed", message, "critical")
        return 1

    logging.info("Relaunching as root with sudo")
    result = subprocess.run([sudo, "-n", *launcher_command("--as-root", "--log-file", str(log_path))])
    if result.returncode != 0:
        message = (
            f"Provisioning as root failed (exit {result.returncode}). If nothing above says why, the stock "
            "login does not have passwordless sudo and automatic provisioning cannot continue."
        )
        logging.error("%s", message)
        show_notification("HPC installer failed", message, "critical")
        time.sleep(15)
    return result.returncode


def installation_log_path() -> Path:
    """installation_log<date>.log in PROVISIONING/, so the stick's top level stays clean.
    No colons: the kit is on a FAT stick."""
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    directory = provisioning_directory() if provisioning_directory().is_dir() else bundle_directory()
    return directory / f"{LOG_FILE_PREFIX}{stamp}.log"


def configure_logging(log_path: Path) -> None:
    """Log to the terminal, to log_path, and (as root) to SYSTEM_LOG_FILE on the HMI."""
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    unwritable = []
    targets = [log_path] + ([SYSTEM_LOG_FILE] if os.geteuid() == 0 else [])
    for target in targets:
        try:
            handlers.append(logging.FileHandler(target, mode="a", encoding="utf-8"))
        except OSError as error:
            unwritable.append(f"{target}: {error.strerror or error}")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(levelname)-7s  %(message)s",
        handlers=handlers,
        force=True,
    )
    for problem in unwritable:
        logging.warning("Cannot write log file %s", problem)


def run(command: list[str], *, check: bool = True,
        env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run a command, logging everything it prints (stdout and stderr) line by line."""
    logging.info("Running: %s", " ".join(command))
    output = []
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, errors="replace", env=env) as process:
        assert process.stdout is not None
        for line in process.stdout:
            line = line.rstrip("\n")
            output.append(line)
            logging.info("    | %s", line)
    text = "\n".join(output)
    if process.returncode != 0:
        if check:
            logging.error("Command failed (exit %d): %s", process.returncode, " ".join(command))
            raise subprocess.CalledProcessError(process.returncode, command, text)
        logging.warning("Command exited %d (allowed): %s", process.returncode, " ".join(command))
    return subprocess.CompletedProcess(command, process.returncode, text, None)


def command_path(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise RuntimeError(f"Required command was not found: {name}")
    return path


def verify_payload(release_dir: Path) -> dict:
    """Check the stick's release against its manifest before installing anything from it."""
    manifest_file = release_dir / "manifest.json"
    if not manifest_file.is_file():
        raise RuntimeError(f"Missing release manifest: {manifest_file}")
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    if manifest.get("release_version") != release_dir.name:
        raise RuntimeError(f"{manifest_file} is for {manifest.get('release_version')!r}, not {release_dir.name}")
    verify_release(release_dir, manifest)
    logging.info("Release verified: %s", release_dir.name)
    return manifest


def stage_application(release_dir: Path, manifest: dict, stage_dir: Path) -> Path:
    """Lay the release out as the app's bin/ folder (HPC_LinuxGUI, assets/, release-manifest.json), as the
    USB updater does, in stage_dir on the HMI."""
    source_dir = stage_dir / "bin"
    source_dir.mkdir(parents=True)
    hmi = file_components(manifest)["hmi"]
    shutil.copyfile(release_dir / hmi["file"], source_dir / "HPC_LinuxGUI")
    # Check the copy, so a stick pulled early or a bad read can't install a broken app.
    verify_component(source_dir, "hmi", hmi, "HPC_LinuxGUI")
    shutil.copytree(release_dir / "assets", source_dir / "assets", copy_function=shutil.copyfile)
    shutil.copyfile(release_dir / "manifest.json", source_dir / "release-manifest.json")
    return source_dir


def held_packages() -> set[str]:
    """Packages on hold (apt-mark hold): the first letter of Status-Abbrev is "h"."""
    result = subprocess.run(
        [command_path("dpkg-query"), "-W", "-f", "${db:Status-Abbrev}\t${Package}\n"],
        capture_output=True, text=True, check=True,
    )
    return {line.split("\t")[1] for line in result.stdout.splitlines()
            if line.startswith("h") and "\t" in line}


def set_selections(packages: list[str], selection: str) -> None:
    """Mark packages "hold" or "install" (no hold), with dpkg itself: the HMI has no network for apt."""
    if not packages:
        return
    logging.info("Marking %s: %s", selection, " ".join(packages))
    result = subprocess.run(
        [command_path("dpkg"), "--set-selections"],
        input="".join(f"{package} {selection}\n" for package in packages),
        capture_output=True, text=True, check=False,
    )
    for line in (result.stdout + result.stderr).splitlines():
        logging.info("    | %s", line)
    if result.returncode != 0:
        raise RuntimeError(f"dpkg --set-selections failed (exit {result.returncode})")


def install_debs(deb_files: list[Path]) -> None:
    """Install the kit's packages. The image holds every package, so lift the hold on the kit's packages for
    the install, then hold them all again, the newly installed ones included, as the image does."""
    env = os.environ.copy()
    env["DEBIAN_FRONTEND"] = "noninteractive"
    names = [read_deb(path)["Package"] for path in deb_files]
    held = sorted(set(names) & held_packages())
    logging.info("Installing runtime packages")
    set_selections(held, "install")
    try:
        run(["dpkg", "--install", *map(str, deb_files)], env=env)
    finally:
        set_selections(names, "hold")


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
                # The app creates settings.txt in its working directory (bin/);
                # it is this unit's configuration, so never replace or delete it.
                "--exclude=/settings.txt",
                f"--chown={APP_USER}:{APP_USER}",
                f"{source_dir}/",
                f"{app_dir}/",
            ]
        )
        # A settings.txt shipped in the kit is only a default for a unit that has none yet.
        kit_settings = source_dir / "settings.txt"
        unit_settings = app_dir / "settings.txt"
        if kit_settings.is_file() and not unit_settings.exists():
            shutil.copyfile(kit_settings, unit_settings)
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

    # hmi.service grants the app's capabilities (AmbientCapabilities). Exec of
    # a binary with file capabilities clears the ambient set, so remove any
    # left by earlier installers (rsync keeps an unchanged binary as it is).
    # setcap -r fails on a binary that has none; that's fine.
    run([command_path("setcap"), "-r", str(app_dir / "HPC_LinuxGUI")], check=False)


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


def configure_network_profiles() -> None:
    """eth0-hpc, eth1-mcp and eth2-bms, staged for the reboot at the end (see install_hmi_network.py)."""
    script = provisioning_directory() / "install_hmi_network.py"
    if not script.is_file():
        raise RuntimeError(f"Missing network installer: {script}")
    run([command_path("python3"), str(script), "--install"])


def system_file(name: str) -> Path:
    """A file the app release ships for the system, from the stick's hpc-releases/ (verified by verify_payload)."""
    path = release_directory() / name
    if not path.is_file():
        raise RuntimeError(f"Missing release file: {path}")
    return path


def install_system_file(name: str, destination: Path) -> None:
    """Install a file shipped with the app release."""
    shutil.copyfile(system_file(name), destination)
    os.chown(destination, 0, 0)
    destination.chmod(0o644)


def configure_network_access() -> None:
    # Lets nwhs (the app) change NetworkManager profiles without sudo; polkitd
    # picks up new rules without a restart. Shipped with the app release
    # (HPC_Firmware LinuxHMI/HPC_LinuxGUI/scripts/hmi-networkmanager.rules).
    # The number must sort before 49: polkitd-pkla's 49-polkit-pkla-compat.rules
    # runs NetworkManager's .pkla policy, which refuses a service with no session.
    rules_directory = Path("/etc/polkit-1/rules.d")
    if not rules_directory.is_dir():
        raise RuntimeError(f"polkitd is not installed (no {rules_directory})")
    (rules_directory / "50-hpc-hmi-networkmanager.rules").unlink(missing_ok=True)
    install_system_file(
        "hmi-networkmanager.rules", rules_directory / "40-hpc-hmi-networkmanager.rules"
    )


def configure_gateway_ports() -> None:
    # Standalone so an already provisioned unit can get it without a rerun.
    script = provisioning_directory() / "hpc-gateway-ports.sh"
    if not script.is_file():
        raise RuntimeError(f"Missing gateway script: {script}")
    run(["sh", str(script), "install"])


def configure_usb_update() -> None:
    """Install HMI releases from USB drives; see hpc-usb-update.py."""
    updater = Path("/usr/local/sbin/hpc-usb-update")
    # The release's own updater, verified with the release.
    source = system_file("hpc-usb-update.py")
    shutil.copyfile(source, updater)
    os.chown(updater, 0, 0)
    updater.chmod(0o755)
    # This kit has just replaced the app, so a release a drive staged before it is stale: left in place, the next
    # boot would offer it again (as a downgrade, if the kit's release is newer).
    shutil.rmtree("/var/lib/hpc-hmi/update/stage", ignore_errors=True)
    # The breaking changes between releases, which the updater warns about. Kits without it rely on the
    # breaking_changes list in each release manifest.
    changes = bundle_directory() / "BREAKING_CHANGES.json"
    installed_changes = Path("/usr/local/share/hpc-hmi/breaking-changes.json")
    if changes.is_file():
        installed_changes.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(changes, installed_changes)
        installed_changes.chmod(0o644)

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
        # Before the install service, not its .path: a path unit is ordered before
        # paths.target and so before basic.target, which every service comes after,
        # and systemd breaks that cycle by dropping a job (the .path, leaving the
        # panel's install request unanswered). A request seen early waits for this.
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

    # FAT32 and exFAT drives: the filesystems hpc-usb-update mounts (DRIVE_FILESYSTEMS).
    Path("/etc/udev/rules.d/99-hpc-usb-update.rules").write_text(
        'ACTION=="add", SUBSYSTEM=="block", ENV{ID_BUS}=="usb", ENV{ID_FS_TYPE}=="vfat|exfat", '
        'TAG+="systemd", ENV{SYSTEMD_WANTS}+="hpc-usb-update@%k.service"\n',
        encoding="utf-8",
    )

    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", "hpc-usb-update-apply.path", "hpc-usb-update-boot.service"])
    run(["udevadm", "control", "--reload-rules"])


def configure_sudo_access() -> None:
    # Membership in sudo grants normal administrative access using the nwhs
    # password. The app changes the network through polkit
    # (hmi-networkmanager.rules), so nothing is passwordless any more.
    # Remove the filename used by earlier revisions of this installer.
    Path(f"/etc/sudoers.d/{APP_USER}-networkmanager").unlink(missing_ok=True)

    sudoers = Path(f"/etc/sudoers.d/{APP_USER}-hpc")
    sudoers.write_text(f"{APP_USER} ALL=(ALL:ALL) ALL\n", encoding="utf-8")
    sudoers.chmod(0o440)
    run([command_path("visudo"), "--check", "--file", str(sudoers)])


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


def detect_legacy_users() -> list[str]:
    """Every regular login account other than APP_USER (stock, Imager-made, or ad hoc)."""
    return sorted(
        user.pw_name
        for user in pwd.getpwall()
        if user.pw_uid in REGULAR_UID_RANGE and user.pw_name != APP_USER
    )


def configure_legacy_user_cleanup() -> None:
    """Lock old login users now and remove them safely during the reboot."""
    legacy_users = detect_legacy_users()
    for user_name in legacy_users:
        run(["usermod", "--lock", user_name])
    if legacy_users:
        logging.info("Legacy users to remove on reboot: %s", ", ".join(legacy_users))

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
    # userdel leaves sudo rules behind, e.g. Raspberry Pi OS's 010_pi-nopasswd
    for rule in /etc/sudoers.d/*; do
        [ -f "$rule" ] || continue
        if awk -v u="$user_name" '$1 == u { found = 1 } END { exit !found }' "$rule"; then
            rm -f "$rule"
        fi
    done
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
    command_path("logrotate")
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
    run(["systemctl", "enable", "--now", "logrotate.timer"])


def configure_boot(app_dir: Path) -> None:
    console_service_text = f"""[Unit]
Description=Prepare tty1 for the HPC framebuffer HMI
Before=hmi.service

[Service]
Type=oneshot
Environment=TERM=linux
ExecStart=/bin/sh -c '{command_path('chvt')} 1; {command_path('setterm')} --cursor off --blank 0 < /dev/tty1 > /dev/tty1'
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
"""
    Path("/etc/systemd/system/hmi-console.service").write_text(
        console_service_text,
        encoding="utf-8",
    )

    # The app's own unit, shipped with its release (HPC_Firmware
    # LinuxHMI/HPC_LinuxGUI/scripts/hmi.service).
    install_system_file("hmi.service", Path("/etc/systemd/system/hmi.service"))

    # From earlier installers, which logged nwhs in on the panel.
    shutil.rmtree("/etc/systemd/system/getty@tty1.service.d", ignore_errors=True)

    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", "--now", "ssh.service"])
    run(
        [
            "systemctl",
            "enable",
            "NetworkManager.service",
            "hmi-console.service",
            "hmi.service",
        ]
    )
    run(["systemctl", "disable", "NetworkManager-wait-online.service"], check=False)
    run(["systemctl", "mask", "NetworkManager-wait-online.service"], check=False)
    run(["systemctl", "set-default", "multi-user.target"])
    run(["systemctl", "disable", "display-manager.service"], check=False)


def quiet_kernel_cmdline(cmdline: str) -> str:
    """cmdline.txt with boot text moved off the panel. Stays a single line."""
    arguments = cmdline.split()
    if not any(argument.startswith("root=") for argument in arguments):
        raise RuntimeError(f"cmdline.txt has no root= entry: {cmdline!r}")
    arguments = [
        argument for argument in arguments
        if argument != "console=tty1"
        and (argument in QUIET_BOOT_ARGUMENTS or not argument.startswith("loglevel="))
    ]
    arguments += [argument for argument in QUIET_BOOT_ARGUMENTS if argument not in arguments]
    return " ".join(arguments) + "\n"


def without_boot_splash(config: str) -> str:
    """config.txt with the firmware's rainbow splash turned off."""
    if re.search(r"^disable_splash=1\s*$", config, re.MULTILINE):
        return config
    # [all]: the file may end inside a section that only applies to some boards.
    return f"{config.rstrip()}\n\n[all]\ndisable_splash=1\n"


def write_boot_file(path: Path, text: str) -> None:
    """Replace a file on the boot partition, so a power cut can't leave it half written."""
    temporary = path.with_name(f"{path.name}.tmp")
    with temporary.open("w", encoding="utf-8") as output:
        output.write(text)
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, path)
    os.sync()


def configure_quiet_boot() -> None:
    """Keep the panel clear of text from power-on until the app draws."""
    cmdline = BOOT_DIRECTORY / "cmdline.txt"
    write_boot_file(cmdline, quiet_kernel_cmdline(cmdline.read_text(encoding="utf-8")))
    config = BOOT_DIRECTORY / "config.txt"
    write_boot_file(config, without_boot_splash(config.read_text(encoding="utf-8")))

    # Masked, not disabled: hmi.service from older releases still Wants= getty,
    # which would start a disabled unit. Log in over SSH: the app draws over
    # the other consoles.
    run(["systemctl", "mask", "getty@tty1.service", "autovt@tty1.service"])
    run(["systemctl", "stop", "getty@tty1.service"], check=False)


def utc_timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def update_release_info(values: dict[str, str]) -> None:
    """Set these keys in /etc/hpc-release, keeping every other line."""
    # Values must be shell-sourceable without quotes.
    values = {key: re.sub(r"[^A-Za-z0-9._:+-]", "_", value) for key, value in values.items()}
    lines = []
    if RELEASE_INFO_FILE.is_file():
        lines = RELEASE_INFO_FILE.read_text(encoding="utf-8").splitlines()

    remaining = dict(values)
    updated = []
    for line in lines:
        key = line.split("=", 1)[0].strip()
        if key in remaining:
            updated.append(f"{key}={remaining.pop(key)}")
        else:
            updated.append(line)
    updated.extend(f"{key}={value}" for key, value in remaining.items())

    temporary = RELEASE_INFO_FILE.with_name(f".{RELEASE_INFO_FILE.name}.tmp")
    temporary.write_text("\n".join(updated) + "\n", encoding="utf-8")
    temporary.chmod(0o644)
    os.replace(temporary, RELEASE_INFO_FILE)
    logging.info("Recorded in %s: %s", RELEASE_INFO_FILE, ", ".join(f"{k}={v}" for k, v in values.items()))


def record_app_release(app_dir: Path) -> None:
    """Record the installed app's version and source commit from its release manifest."""
    manifest_file = app_dir / "release-manifest.json"
    try:
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        manifest = {}
    update_release_info({
        "HPC_APP": str(manifest.get("release_version") or "unknown"),
        "HPC_APP_COMMIT": str(manifest.get("source_commit") or "unknown"),
        "HPC_APP_DATE": utc_timestamp(),
    })


def os_codename() -> str:
    """The Debian codename (bookworm, trixie) from /etc/os-release, or unknown."""
    try:
        lines = OS_RELEASE_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return "unknown"
    for line in lines:
        key, _, value = line.partition("=")
        if key.strip() == "VERSION_CODENAME" and value.strip().strip('"\''):
            return value.strip().strip('"\'')
    return "unknown"


def record_setup_release() -> None:
    values = {"HPC_SETUP_DATE": utc_timestamp(), "HPC_OS": os_codename()}
    # Golden images from before /etc/hpc-release existed (2026-10-22) have no HPC_GOLDEN.
    existing = RELEASE_INFO_FILE.read_text(encoding="utf-8") if RELEASE_INFO_FILE.is_file() else ""
    if not re.search(r"^HPC_GOLDEN=", existing, re.MULTILINE):
        values["HPC_GOLDEN"] = "unknown"
    update_release_info(values)


def provision() -> None:
    logging.info("Starting stock EDATEC application-layer provisioning")
    logging.info("OS: %s", os_codename())

    # Before anything else: this must be a Trixie HMI, and every package in PROVISIONING/debs/ a known Trixie
    # build. Neither check changes anything, nor does the release check after it, so a wrong kit or HMI stops
    # here with the HMI untouched.
    deb_files = require_compatible_debs()

    release_dir = release_directory()
    app_dir = Path(f"/home/{APP_USER}/hpc-hmi/bin")
    logging.info("Application source: %s", release_dir)
    manifest = verify_payload(release_dir)

    install_debs(deb_files)
    ensure_user()
    configure_logrotate()
    with tempfile.TemporaryDirectory(prefix="hpc-app-") as stage_name:
        install_application(stage_application(release_dir, manifest, Path(stage_name)), app_dir)
    record_app_release(app_dir)
    configure_hostname()
    configure_network_profiles()
    configure_network_access()
    configure_gateway_ports()
    configure_sudo_access()
    configure_touchscreen_udev()
    configure_boot(app_dir)
    configure_quiet_boot()
    configure_usb_update()
    configure_legacy_user_cleanup()
    record_setup_release()

    marker_dir = Path("/var/lib/hpc-hmi")
    marker_dir.mkdir(parents=True, exist_ok=True)
    (marker_dir / "stock-os-provisioned").write_text(
        "EDATEC driver configuration preserved; application layer installed.\n",
        encoding="utf-8",
    )

    logging.info("Provisioning completed successfully")
    logging.info("The system will reboot in five seconds")
    show_notification("HPC installer", "Installation complete; rebooting.")
    # Get the log onto the stick before the reboot.
    os.sync()
    time.sleep(5)
    if AUTO_REBOOT:
        run(["systemctl", "reboot", "--no-block"])


class ScreenCapture:
    """Copies everything written to this process's stdout and stderr into a file, as well as to the screen.

    It works on file descriptors 1 and 2, so it also catches what child processes print (sudo, dpkg, nmcli, the
    root copy of this script) and Python's own error output, not only this script's messages.
    """

    def __init__(self, path: Path, append: bool):
        self.file = open(path, "ab" if append else "wb", buffering=0)
        self.path = path
        sys.stdout.flush()
        sys.stderr.flush()
        self.screen = os.dup(1)
        self.saved_stderr = os.dup(2)
        read_end, write_end = os.pipe()
        self.read_end = read_end
        os.dup2(write_end, 1)
        os.dup2(write_end, 2)
        os.close(write_end)
        self.thread = threading.Thread(target=self.pump, name="screen-capture", daemon=True)
        self.thread.start()

    @staticmethod
    def write_all(fd: int, data: bytes) -> None:
        while data:
            data = data[os.write(fd, data):]

    def pump(self) -> None:
        while True:
            data = os.read(self.read_end, 65536)
            if not data:
                break
            try:
                self.write_all(self.screen, data)
            except OSError:
                pass
            try:
                self.file.write(data)
            except OSError:
                pass

    def finish(self) -> None:
        """Put the screen back, wait for the last output to reach the file, and close it."""
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except (OSError, ValueError):
            pass
        os.dup2(self.screen, 1)
        os.dup2(self.saved_stderr, 2)
        self.thread.join(timeout=10)
        os.close(self.read_end)
        os.close(self.screen)
        os.close(self.saved_stderr)
        self.file.close()


def capture_screen(argv: list[str]) -> ScreenCapture | None:
    """install.log at the stick's root: what the latest run showed on the screen, start to finish.

    The run that starts it (double-click, or by hand) begins a new file. A copy relaunched in a terminal adds to
    it. The root copy (--as-root) writes nothing itself: its output reaches the screen through its parent, and is
    captured there.
    """
    if "--as-root" in argv:
        return None
    try:
        return ScreenCapture(bundle_directory() / SCREEN_LOG_NAME, append="--terminal" in argv)
    except OSError as error:
        print(f"Cannot write {bundle_directory() / SCREEN_LOG_NAME}: {error}", file=sys.stderr)
        return None


def main() -> int:
    global STARTED_IN_TERMINAL
    STARTED_IN_TERMINAL = sys.stdout.isatty()
    capture = capture_screen(sys.argv[1:])
    try:
        return run_installer()
    finally:
        if capture is not None:
            capture.finish()
        os.sync()


def run_installer() -> int:
    parser = argparse.ArgumentParser(
        description="Provision a stock EDATEC HMI (Trixie)"
    )

    maintainer = parser.add_mutually_exclusive_group()
    maintainer.add_argument(
        "--update",
        action="store_true",
        help=(
            "refresh hpc-releases/ from the release the hpc-releases "
            "repo's CURRENT names (versions/<label>/), then exit"
        ),
    )
    maintainer.add_argument(
        "--check-debs",
        action="store_true",
        help=(
            f"check PROVISIONING/debs/ against {TARGET_OS} and exit; on the HMI this also checks "
            "versions and dependencies against the installed system"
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

    # The log file of the run that relaunched this one (terminal, sudo), so a run keeps one log.
    parser.add_argument(
        "--log-file",
        type=Path,
        help=argparse.SUPPRESS,
    )

    args = parser.parse_args()

    log_path = args.log_file or installation_log_path()
    configure_logging(log_path)
    mode = "update" if args.update else "check-debs" if args.check_debs else "provision"
    logging.info("stock-hmi.py %s (user %s), log: %s", mode, pwd.getpwuid(os.geteuid()).pw_name, log_path)

    try:
        # Maintainer operations. They must never fall through into provisioning.
        if args.update:
            update_installer_payload()
            return 0
        if args.check_debs:
            return check_debs_command()

        # Everything below this point is the stock-HMI installation operation.
        if os.geteuid() != 0:
            if not STARTED_IN_TERMINAL and not args.terminal:
                if open_own_terminal(log_path):
                    return 0

            return elevate_without_prompt(log_path)

        try:
            provision()
        except Exception as exc:
            logging.exception("Provisioning failed: %s", exc)
            show_notification("HPC installer failed", str(exc), "critical")
            os.sync()
            time.sleep(20)
            return 1
        return 0
    except Exception as exc:
        logging.exception("%s failed: %s", mode, exc)
        return 1
    finally:
        logging.info("Log saved to %s", log_path)
        logging.shutdown()
        os.sync()


if __name__ == "__main__":
    raise SystemExit(main())
