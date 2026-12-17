## Stock HMI Provisioner for the EDATEC ED-HMI2220-070C

This USB kit turns a stock EDATEC ED-HMI2220-070C (Debian 13 Trixie, arm64) into
an HPC HMI. It needs no input: copy the kit to a USB stick, plug it into the HMI,
and run `stock-hmi.py`.

## Usage

1. Copy the contents of `USB_STICK/` to the root of a USB stick.
2. Insert the stick into the HMI.
3. Run `stock-hmi.py` (double-click it on the HMI desktop).

The script opens its own terminal, re-runs itself as root through passwordless
`sudo`, installs everything, and reboots the HMI. After the reboot the HPC GUI
loads.

## Package structure

```text
USB_STICK/
├── BREAKING_CHANGES.json
├── HPC_HMI_Provissioning.pdf
├── hpc-releases
│   ├── CURRENT
│   └── versions
│       └── v2.0.22
├── PROVISIONING
│   ├── debs
│   │   ├── iptables_1.8.11-2_arm64.deb
│   │   ├── libip4tc2_1.8.11-2_arm64.deb
│   │   ├── libip6tc2_1.8.11-2_arm64.deb
│   │   └── libpaho-mqtt1.3_1.3.14-2_arm64.deb
│   ├── hpc-gateway-ports.sh
│   └── install_hmi_network.py
└── stock-hmi.py
```

| Path | Purpose |
| --- | --- |
| `stock-hmi.py` | The installer, and the only thing to run. |
| `BREAKING_CHANGES.json` | Changes that break things between releases. Installed on the HMI for the USB updater, which uses it to warn about them. |
| `HPC_HMI_Provissioning.pdf` | Provisioning instructions. |
| `hpc-releases/` | The HMI release, laid out as in the hpc-releases repo. `CURRENT` names the folder in `versions/` to install. Each version folder has the app (`hmi_<release>.bin`), `assets/`, `manifest.json`, `hmi.service`, `hmi-networkmanager.rules`, `hpc-usb-update.py`, and the control/iot firmware. Don't rename this folder: the HMI's USB updater looks for it by name. |
| `PROVISIONING/debs/` | Offline Trixie arm64 packages that get installed. |
| `PROVISIONING/install_hmi_network.py` | Sets up the three NetworkManager profiles. |
| `PROVISIONING/hpc-gateway-ports.sh` | Exposes the HPC's variable proxies for hpc-gateway. |

## What the installer does

Before it changes anything, the installer checks that:

- the HMI runs Trixie
- every `.deb` in `PROVISIONING/debs/` is a known Trixie build (SHA-256)
- the release files match the SHA-256 checksums in `manifest.json`

If a check fails, it stops and leaves the HMI as it was.

If the checks pass, it:

- installs the packages from `PROVISIONING/debs/`
- creates the `nwhs` user and installs the app in `/home/nwhs/hpc-hmi/bin/`
- sets the hostname to `hpc`
- configures the network profiles: `eth0-hpc` 192.168.0.3, `eth1-mcp` 192.168.1.2, `eth2-bms` 192.168.2.253
- configures the gateway ports, touchscreen udev rule, sudo and polkit access
- installs `hmi.service` and sets up a quiet boot
- installs the USB updater
- removes all other login users (for example `pi`) on the next boot
- reboots

## After provisioning

A provisioned HMI offers updates from any USB stick that has an `hpc-releases/`
folder. Some changes can only be applied with a full kit run of
`stock-hmi.py`; `BREAKING_CHANGES.json` lists them (`"kind": "full_kit"`).

## Logs

- Each run writes `PROVISIONING/installation_log<date>.log` on the stick.
- The output shown on screen during the latest run is saved to `install.log` at the stick's root.
- The HMI keeps a copy of the log in `/var/log/hpc-stock-installer.log`.

## Maintainer commands

These don't need root:

```bash
python3 stock-hmi.py --update
```

Replaces `hpc-releases/` with the release named in `CURRENT` in the
hpc-releases repo.

```bash
python3 stock-hmi.py --check-debs
```

Checks `PROVISIONING/debs/` against Trixie. When run on the HMI, it also checks
versions and dependencies against the installed system.

To add or update a package, download the `.deb` from Debian's trixie archive and
add its file name and SHA-256 to `TRIXIE_DEBS` in `stock-hmi.py`.

## Requirements and security

- A stock EDATEC image with a login user that has passwordless sudo (`pi` on the EDATEC image).
- The provisioning script stores no plain-text passwords: only a salted SHA-512 hash of the `nwhs` password.
