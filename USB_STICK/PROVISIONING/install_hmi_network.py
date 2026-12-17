#!/usr/bin/env python3
"""Stage the three HPC network profiles on the HMI. Preview by default."""
import argparse
import configparser
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

CONNECTIONS = Path("/etc/NetworkManager/system-connections")
USB = "platform-fd500000.pcie-pci-0000:01:00.0-usb-0:{}:1.0"
TARGETS = (
    ("eth0-hpc", "eth0", "192.168.0.3/24"),
    ("eth1-mcp", USB.format(2), "192.168.1.2/24"),
    ("eth2-bms", USB.format(3), "192.168.2.253/24"),
)
LEGACY = {"br0", "br0-port1", "br0-port2", "br0-static", "eth2-hpc"}


def parse(data):
    cfg = configparser.ConfigParser(interpolation=None, delimiters=("=",), strict=False)
    cfg.read_string(data.decode())
    return cfg


def hardware():
    paths = {}
    for nic in Path("/sys/class/net").iterdir():
        props = subprocess.run(["udevadm", "info", "--query=property", "--path", str(nic)],
                               text=True, stdout=subprocess.PIPE, check=True).stdout
        for line in props.splitlines():
            if line.startswith("ID_PATH="):
                paths.setdefault(line.partition("=")[2], []).append(nic.name)
    matched = []
    for name, selector, _ in TARGETS:
        if selector == "eth0":
            found = ["eth0"] if Path("/sys/class/net/eth0").exists() else []
        else:
            found = paths.get(selector, [])
        print(f"{name}: {selector} -> {', '.join(found) or 'missing'}")
        matched.extend(found if len(found) == 1 else [])
    return len(set(matched)) == len(TARGETS)


def plan(directory):
    profiles = {}
    for path in directory.iterdir():
        if not path.is_file() or path.name.startswith(".") or path.name.endswith(("~", ".bak")):
            continue
        data = path.read_bytes()
        cfg = parse(data)
        if cfg.has_section("connection"):
            profiles[path] = cfg, data
    bridges = {"br0"} | {cfg.get("connection", "uuid", fallback="")
                          for cfg, _ in profiles.values()
                          if cfg.get("connection", "id", fallback="") in {"br0", "br0-static"}}
    bridges.discard("")
    changes = {}
    for name, selector, default_address in TARGETS:
        matches = [p for p, (cfg, _) in profiles.items()
                   if cfg.get("connection", "id", fallback="") == name]
        if len(matches) > 1:
            raise ValueError(f"Duplicate profile name: {name} ({matches})")
        path = matches[0] if matches else directory / (name + ".nmconnection")
        if path.is_symlink() or (not matches and path.exists()):
            raise ValueError(f"Conflicting destination: {path}")
        old = None
        keep_address = False
        if matches:
            cfg, old = profiles[path]
            if cfg.get("connection", "type") not in {"ethernet", "802-3-ethernet"}:
                raise ValueError(f"{name} exists with a non-Ethernet type")
            keep_address = name == "eth1-mcp" and bool(cfg.get("ipv4", "address1", fallback=""))
        by_path = selector != "eth0"
        args = ["modify"] if matches else ["add", "type", "ethernet", "con-name", name]
        args += ["connection.interface-name", "" if by_path else selector,
                 "match.path", selector if by_path else "",
                 "connection.autoconnect", "yes", "connection.autoconnect-priority", "100",
                 "ipv4.method", "manual", "ipv4.gateway", "", "ipv4.dns", "",
                 "ipv4.ignore-auto-dns", "yes", "ipv4.never-default", "yes",
                 "ipv6.method", "disabled"]
        if not keep_address:
            args += ["ipv4.addresses", default_address]
        new = subprocess.run(["nmcli", "--offline", "connection", *args], input=old or b"",
                             stdout=subprocess.PIPE, check=True).stdout
        actual = parse(new).get("ipv4", "address1").split(",")[0]
        print(f"{name}: {actual}" + (" (existing MCP address)" if keep_address else ""))
        if new != old:
            changes[path] = new
    for path, (cfg, _) in profiles.items():
        con = cfg["connection"]
        if con.get("id") in LEGACY or con.get("controller", con.get("master")) in bridges:
            if path in changes or con.get("id") in {t[0] for t in TARGETS} or path.is_symlink():
                raise ValueError(f"Conflicting legacy profile: {path}")
            print(f"Retire legacy profile: {path.name}")
            changes[path] = None
    return changes


def replace(path, data):
    if data is None:
        path.unlink(missing_ok=True)
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".hpc-", delete=False) as tmp:
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def restore(directory, backup):
    for name, existed in json.loads((backup / "files.json").read_text()).items():
        if Path(name).name != name:
            raise ValueError("Invalid name in backup manifest")
        replace(directory / name, (backup / name).read_bytes() if existed else None)


def stage(directory, changes, backup_parent):
    backup = Path(tempfile.mkdtemp(prefix="hmi-network-", dir=backup_parent))
    manifest = {}
    for path in changes:
        manifest[path.name] = path.exists()
        if path.exists():
            shutil.copyfile(path, backup / path.name)
    (backup / "files.json").write_text(json.dumps(manifest, indent=2))
    print(f"Rollback command: sudo python3 {Path(__file__).name} --restore {backup}", flush=True)
    try:
        for path, data in changes.items():
            replace(path, data)
    except BaseException:
        restore(directory, backup)
        raise


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    action = cli.add_mutually_exclusive_group()
    action.add_argument("--install", action="store_true", help="stage files for next boot")
    action.add_argument("--restore", type=Path, metavar="BACKUP", help="restore files for next boot")
    args = cli.parse_args()
    if os.geteuid():
        cli.error("Run on the HMI with sudo so existing profiles can be read.")
    lock = os.open(CONNECTIONS, os.O_RDONLY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if args.restore:
            restore(CONNECTIONS, args.restore)
            print("Previous profile files restored. Reboot to activate them.")
            return
        matched = hardware()
        changes = plan(CONNECTIONS)
        if not args.install:
            print(f"Preview: {len(changes)} file changes. Hardware match: {matched}.")
        elif not matched:
            raise ValueError("The three selectors do not match three distinct interfaces. No files written.")
        elif changes:
            stage(CONNECTIONS, changes, "/root")
            print("Staged successfully. Reboot when ready to switch profiles.")
        else:
            print("The profile files already match.")
    finally:
        os.close(lock)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, configparser.Error, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))
