#!/usr/bin/env python3
"""Build a UTM 5.0.9 Virtualization.framework ("Apple" backend) Windows 11 ARM64 bundle.

Hand-crafted equivalent of a UTM-created Linux-EFI VZ bundle
(ConfigurationVersion=4), pointing at the existing Win11.iso and the
autounattend USB image (~/.t3/vm-spike-win/usb.img).

Idempotent: if the bundle already exists, exits saying so without
modifying it. Use --rebuild to delete and regenerate the bundle
(fresh UUIDs/MAC). Note: with --rebuild the hardlinked ISO/USB
sources are only unlinked from the bundle, never deleted.

Layout:
  vz-bundle/Windows11VZ.utm/
    config.plist
    Data/
      Win11.iso          hardlink (fallback copy) of ../../vm/Win11.iso
      <diskUUID>.img     raw 64 GiB sparse blank boot disk
      usb.img            hardlink (fallback copy) of ~/.t3/vm-spike-win/usb.img
      efi_vars.fd        created via Swift VZEFIVariableStore

config.plist notes (UTM v5.0.9 schema):
  * Backend="Apple", ConfigurationVersion=4.
  * System.Boot.OperatingSystem="Linux" is the required trick so a
    GenericPlatform is persisted for UEFI boot (Windows then boots
    via VZEFIBootLoader, with LabConfig TPM bypass handled by the
    autounattend on usb.img).
  * GenericPlatform / machineIdentifier is OMITTED entirely: UTM's
    UTMAppleConfigurationSystem decoder auto-creates a
    UTMAppleConfigurationGenericPlatform (with a fresh
    VZGenericMachineIdentifier) when OperatingSystem is Linux and
    GenericPlatform is absent.
  * Virtualization is a top-level key (UTMAppleConfiguration CodingKeys).
  * Iteration 1 attaches usb.img as a fixed NVMe=false drive; Windows
    Setup's removable-media search may miss fixed disks -- if so, the
    fallback is a registry-seeded external USB device.
"""

from __future__ import annotations

import argparse
import os
import plistlib
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

BUNDLE_NAME = "Windows 11 ARM64 (VZ)"
DISK_SIZE = 64 * 1024**3  # 64 GiB


def random_mac() -> str:
    """Random locally-administered unicast MAC: 02:xx:xx:xx:xx:xx."""
    return "02:%02x:%02x:%02x:%02x:%02x" % tuple(
        uuid.uuid4().bytes[:5]
    )


def hardlink_or_copy(src: Path, dst: Path) -> str:
    """Hardlink src->dst, falling back to copy2. Returns method used."""
    if dst.exists() or dst.is_symlink():
        dst.unlink()
    try:
        os.link(src, dst)
        return "hardlink"
    except OSError:
        shutil.copy2(src, dst)
        return "copy"


def create_efi_vars(efi_path: Path) -> str:
    """Create efi_vars.fd via Swift VZEFIVariableStore.

    Falls back to omitting the file (UTM creates it on save via
    VZEFIVariableStore(creatingVariableStoreAt:)) if Swift/the API is
    unavailable, and reports that. Returns a short method string.
    """
    if efi_path.exists():
        efi_path.unlink()
    # Escape the absolute path for embedding in a Swift string literal.
    escaped = str(efi_path).replace("\\", "\\\\").replace('"', '\\"')
    code = (
        "import Virtualization; import Foundation; "
        f'_ = try VZEFIVariableStore(creatingVariableStoreAt: '
        f'URL(fileURLWithPath: "{escaped}"))'
    )
    try:
        result = subprocess.run(
            ["swift", "-e", code],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"warning: swift invocation failed ({exc}); "
              "omitting efi_vars.fd (UTM should create on save)",
              file=sys.stderr)
        return f"omitted (swift failed: {exc})"
    if result.returncode == 0 and efi_path.exists():
        return "swift VZEFIVariableStore(creatingVariableStoreAt:)"
    detail = (result.stderr or result.stdout or "").strip()
    print(f"warning: swift VZEFIVariableStore failed rc={result.returncode}: "
          f"{detail}; omitting efi_vars.fd (UTM should create on save)",
          file=sys.stderr)
    if efi_path.exists():
        efi_path.unlink()
    return f"omitted (swift rc={result.returncode}: {detail[:300]})"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rebuild", action="store_true",
                        help="delete and regenerate an existing bundle")
    args = parser.parse_args()

    windows_dir = Path(__file__).resolve().parent.parent
    bundle_dir = windows_dir / "vz-bundle" / "Windows11VZ.utm"
    data_dir = bundle_dir / "Data"
    config_path = bundle_dir / "config.plist"

    iso_src = windows_dir / "vm" / "Win11.iso"
    usb_src = Path.home() / ".t3" / "vm-spike-win" / "usb.img"

    if config_path.exists() and not args.rebuild:
        print(f"bundle already exists: {bundle_dir}")
        print("config.plist present; leaving it unchanged "
              "(use --rebuild to regenerate)")
        return 0

    if args.rebuild and bundle_dir.exists():
        shutil.rmtree(bundle_dir)

    for src in (iso_src, usb_src):
        if not src.exists():
            print(f"error: required source not found: {src}", file=sys.stderr)
            return 1

    data_dir.mkdir(parents=True, exist_ok=True)

    info_uuid = str(uuid.uuid4()).upper()
    drive_uuid_a = str(uuid.uuid4()).upper()  # ISO
    drive_uuid_b = str(uuid.uuid4()).upper()  # boot disk
    drive_uuid_c = str(uuid.uuid4()).upper()  # USB
    mac = random_mac()

    # --- Data files -------------------------------------------------
    iso_method = hardlink_or_copy(iso_src, data_dir / "Win11.iso")

    disk_path = data_dir / f"{drive_uuid_b}.img"
    with open(disk_path, "wb") as fh:
        fh.truncate(DISK_SIZE)

    usb_method = hardlink_or_copy(usb_src, data_dir / "usb.img")

    efi_path = data_dir / "efi_vars.fd"
    efi_method = create_efi_vars(efi_path)

    # --- config.plist -----------------------------------------------
    config = {
        "Backend": "Apple",
        "ConfigurationVersion": 4,
        "Information": {
            "Name": BUNDLE_NAME,
            "Icon": "windows",
            "IconCustom": False,
            "UUID": info_uuid,
        },
        "System": {
            "Architecture": "aarch64",
            "CPUCount": 4,
            "MemorySize": 8192,
            "Boot": {
                "OperatingSystem": "Linux",
                "UEFIBoot": True,
                "SecureBoot": False,
                "EfiVariableStoragePath": "efi_vars.fd",
            },
            # GenericPlatform intentionally omitted (see module docstring):
            # UTM auto-creates machineIdentifier for Linux guests.
        },
        "Virtualization": {
            "Audio": True,
            "AudioInput": True,
            "Balloon": True,
            "Entropy": True,
            "Keyboard": "Generic",
            "Pointer": "Mouse",
            "ClipboardSharing": True,
            "Rosetta": False,
        },
        "Display": [
            {
                "WidthPixels": 1920,
                "HeightPixels": 1200,
                "PixelsPerInch": 80,
                "DynamicResolution": True,
            }
        ],
        "Drive": [
            {
                "Identifier": drive_uuid_a,
                "ImageName": "Win11.iso",
                "ReadOnly": True,
                "Nvme": True,
            },
            {
                "Identifier": drive_uuid_b,
                "ImageName": f"{drive_uuid_b}.img",
                "ReadOnly": False,
                "Nvme": True,
            },
            {
                "Identifier": drive_uuid_c,
                "ImageName": "usb.img",
                "ReadOnly": True,
                "Nvme": False,
            },
        ],
        "Network": [
            {
                "Mode": "Shared",
                "MacAddress": mac,
            }
        ],
        "Serial": [],
    }

    with open(config_path, "wb") as fh:
        plistlib.dump(config, fh, fmt=plistlib.FMT_XML, sort_keys=True)

    # --- Report ------------------------------------------------------
    print(f"bundle: {bundle_dir}")
    print(f"config: {config_path}")
    print(f"Information UUID: {info_uuid}")
    print(f"Drive ISO  UUID: {drive_uuid_a}  ImageName=Win11.iso ({iso_method})")
    print(f"Drive disk UUID: {drive_uuid_b}  ImageName={drive_uuid_b}.img")
    print(f"Drive USB  UUID: {drive_uuid_c}  ImageName=usb.img ({usb_method})")
    print(f"MacAddress: {mac}")
    print(f"efi_vars.fd: {efi_method}")
    for p in sorted(data_dir.iterdir()):
        try:
            size = p.stat().st_size
        except OSError:
            size = -1
        print(f"  {p.name}: {size} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
