# vzrunner — headless Windows 11 ARM64 via Virtualization.framework

Terminal Swift program (`main.swift`, no app bundle, no UTM) that boots the
Windows 11 ARM64 install ISO headlessly with `VZVirtualMachine`, so the VM
does not depend on UTM.app / `utmctl` (Automation-TCC-blocked).

Input bundle (read at runtime, guest writes go to its disk/EFI vars):

```
../vz-bundle/Windows11VZ.utm/Data/
  Win11.iso                                  install media (read-only, NVMe)
  EC7D1E45-2089-4D1B-9FD3-AC66F4D79107.img   blank 64 GiB boot disk (NVMe, RW)
  usb.img                                    FAT, autounattend.xml (USB mass storage, RO)
  efi_vars.fd                                VZEFIBootLoader variable store
```

Build environment used: macOS 27.3.1 (26C91), Apple Swift 6.4.4
(`swiftlang-6.4.4.3.6`), SDK `MacOSX27.3.sdk`, arm64.

## Build

```sh
cd vm-spike/windows/vzrunner
swiftc -O -o vzrun main.swift -framework Virtualization
codesign --force --sign - --entitlement entitlements.plist vzrun
```

The `codesign` step is **required**, not optional. A plain `swiftc` binary
fails validation on this SDK with (verbatim):

```
VZErrorDomain code=2 — Invalid virtual machine configuration.
The process doesn’t have the “com.apple.security.virtualization” entitlement.
```

`entitlements.plist` contains only `com.apple.security.virtualization=true`;
ad-hoc signing (`--sign -`) embeds it and validation then passes. Re-sign
after every rebuild. (No XML comments inside the plist `<dict>` — AMFI
rejects them: `Failed to parse entitlements: AMFIUnserializeXML: syntax error`.)

## Run

```sh
DATA=$PWD/../vz-bundle/Windows11VZ.utm/Data       # absolute paths recommended
STATE=$PWD/state
TS=$(date +%Y%m%d-%H%M%S)
nohup ./vzrun "$DATA" "$STATE" > "logs/run-$TS.log" 2>&1 &
echo $! > vzrun.pid
tail -f "logs/run-$TS.log"                          # look for: validate: OK … RUNNING
```

Args are optional: `./vzrun [<dataDir>] [<stateDir>]`, defaults
`../vz-bundle/Windows11VZ.utm/Data` and `./state` (relative to CWD).

## Stop

```sh
kill -INT "$(cat vzrun.pid)"     # SIGINT/SIGTERM: vm.stop() then exit(0) (~0.5 s; 5 s hard fallback)
# last-resort:
kill -9 "$(cat vzrun.pid)"       # abrupt; guest disk may be inconsistent
```

Verified: SIGINT path logs `vm.stop completed cleanly`, `STOPPED via signal`,
exit code 0.

## Logs & state

All under `vzrunner/`:

| Path | What |
|---|---|
| `logs/run-<ts>.log` | stdout/stderr of each run (timestamped validate/start/state lines, `RUNNING`) |
| `logs/diag-foreground.log` | foreground diagnostic runs |
| `state/serial.log` | guest serial output (created/truncated each run; **may stay empty** — Windows Setup normally stays silent on the virtio serial port) |
| `state/machineIdentifier.data` | persisted `VZGenericMachineIdentifier.dataRepresentation` (generated once, reused) |
| `state/mac.txt` | guest MAC address, e.g. `66:d4:f3:69:1f:d5` |
| `vzrun.pid` | pid of the current background run |

Exit codes: `0` clean stop, `1` VM error, `2` bad args/missing files,
`3` validation failed in all USB modes, `4` start failed.

## Finding the guest IP

VZ NAT puts the guest on `bridge100` in `192.168.64.0/24`. Match the MAC:

```sh
cat state/mac.txt
arp -a -i bridge100        # look for 192.168.64.x with that MAC
ifconfig bridge100         # host side, usually 192.168.64.1
```

(One-off: `arp -a | grep 66:d4:f3:69:1f:d5` once entries exist.)

SSH template (once Windows is installed and sshd runs; expected to fail
during the install itself):

```sh
ssh -i ~/.t3/vm-spike-ssh/id_ed25519 -p 22 -o BatchMode=yes \
    -o ConnectTimeout=4 -o StrictHostKeyChecking=no \
    -o UserKnownHostsFile=/dev/null spike@<guest-ip>
```

## Configuration (as built)

4 vCPU, 8 GiB RAM; `VZGenericPlatformConfiguration` with persisted machine
identifier; `VZEFIBootLoader` + `VZEFIVariableStore(url: efi_vars.fd)`;
NVMe ISO (RO) + NVMe blank disk (RW) + `usb.img` as USB mass storage (RO);
virtio NIC with `VZNATNetworkDeviceAttachment`; virtio entropy; virtio
graphics (1920×1200 scanout, for GOP even though headless); USB keyboard +
screen-coordinate pointing device; virtio serial → `state/serial.log`;
no audio.

## SDK deviations from the original spec (macOS 27.3 headers)

Checked against `$(xcrun --show-sdk-path)/System/Library/Frameworks/Virtualization.framework/Headers`:

- `validate()` is synchronous `throws` (ObjC `validateWithError:`), not a
  completion-handler API.
- Bootloader is `VZEFIBootLoader()` + `.variableStore = VZEFIVariableStore(url:)`
  (no `init(variableStore:)`).
- Abstract bases (`VZStorageDeviceConfiguration`, `VZNetworkDeviceConfiguration`,
  `VZEntropyDeviceConfiguration`, `VZGraphicsDeviceConfiguration`,
  `VZSerialPortConfiguration`, …) are `init`-unavailable — concrete subclasses
  are required: `VZNVMExpressControllerDeviceConfiguration`,
  `VZVirtioNetworkDeviceConfiguration`, `VZVirtioEntropyDeviceConfiguration`,
  `VZVirtioGraphicsDeviceConfiguration`, `VZVirtioConsoleDeviceSerialPortConfiguration`.
- Keyboard/pointer names are `VZUSBKeyboardConfiguration` /
  `VZUSBScreenCoordinatePointingDeviceConfiguration` (no `…DeviceConfiguration`).
- Serial attachment is `VZFileHandleSerialPortAttachment(fileHandleForReading:fileHandleForWriting:)`.
- Swift renames: delegate `guestDidStop(_:)`,
  `VZMACAddress.randomLocallyAdministered()`.
- Properties/start must run **on the VM queue** on this SDK; reading
  `vm.canStart` or calling async `vm.start()` elsewhere traps with
  `EXC_BREAKPOINT/SIGTRAP` in `_dispatch_assert_queue_fail`. Start therefore
  uses `start(options:completionHandler:)` inside `vmQueue.async`.
- USB mass storage: `VZUSBMassStorageDeviceConfiguration(attachment:)` exists
  and validated first-try in `storageDevices` (chosen mode is printed). The
  program retries via `VZXHCIControllerConfiguration`, then plain virtio-block,
  only if validation rejects the earlier mode.
- MAC is persisted in `state/mac.txt` and reused across restarts (spec only
  required printing + writing it).

## Observed status (2026-12-28 smoke test)

- `swiftc` build: clean. Validate: **OK** (after entitlement signing).
- Start: **OK**, state `running`, `RUNNING` printed. Guest MAC `66:d4:f3:69:1f:d5`.
- **Guest does not progress past boot:** host CPU time stayed at ~0.03 s
  total and 0.0 % over 2+ minutes, no `bridge100`/ARP entry, serial empty.
  This is consistent with the guest halted at the Windows ISO
  “Press any key to boot from CD or DVD” prompt (vCPUs in wait-for-key),
  with an idle blank disk behind it. Virtualization.framework has **no
  key-injection API** (keyboard events only flow through
  `VZVirtualMachineView`), so a purely headless run cannot dismiss that
  prompt. The VM was left in `running` state per instructions.

Possible follow-ups (orchestrator's call): drive a `VZVirtualMachineView`
and synthesize a keypress; seed an EFI boot entry / `bootmgfw.efi` onto the
boot disk's ESP so firmware boots Windows Boot Manager from disk (no CD
prompt); or boot from a USB ESP image. All change the bundle/runtime
assumptions and were out of scope here.

## Caveats

- **No vTPM.** Windows 11 setup bypass relies on the LabConfig registry
  keys in `usb.img`'s `autounattend.xml`; Virtualization.framework generic
  platform exposes no TPM device.
- **No display / no keyboard injection.** The install must proceed fully
  unattended once booted — see the press-any-key issue above. Graphics
  device exists only so Boot Manager/GOP has somewhere to draw.
- **Serial log may be silent** even when things work; Windows Setup does
  not generally log to the virtio serial port.
- One VM per `state/` directory: machine identifier + MAC are per-state-dir;
  running two `vzrun` processes against the same bundle disk concurrently
  is not supported (same machineIdentifier, same RW disk).
- Ad-hoc codesign entitlement works for local dev; a Developer ID signed
  build would be needed for distribution.
