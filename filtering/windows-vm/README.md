# Windows VM (shared infra for products 2 + 3)

Everything needed to host a DRM-capable Windows 11 ARM guest on this
Mac and drive its Chrome over CDP. Shared by broadcast
(`../broadcast/`) and scanner (`../scanner/`); neither product
duplicates it. Product 1 (filter extension) does **not** need this —
it runs in any desktop Chrome.

Why Windows ARM on Apple silicon: Linux guest Chrome fails Widevine
licensing (HTTP 400 on second license request, every title); Windows
passes. Primary hypervisor is now **QEMU/UTM** (`qemu-run.sh`, boots
a copy of the tart-installed disk: virtio-gpu + Intel HDA inbox
audio — tart/VZ virtio-sound has only a community test-signed driver
that wedges Chrome unmuted). Tart remains the muted fallback.

## Pieces

| File | Role |
|---|---|
| `qemu-run.sh` | Primary VM launcher (QEMU/HVF, passworded VNC for broadcast, SSH + CDP hostfwds) |
| `build-tart.sh`, `entitlements.plist` | Builds the patched tart fork (pinned commit, codesigned) used to install the guest disk |
| `get_iso.py` | Downloads the Windows 11 ARM64 ISO via Microsoft's connector API (tokenized URL never printed) |
| `build_vz_bundle.py`, `vzrunner/` | Superseded raw Virtualization.framework path — reference only (halts at ISO press-any-key) |
| `run-chrome-ext.bat` | Guest Chrome launcher: remote debugging on 9222, unsafe-extension-debugging, dedicated profile (run in the interactive session, e.g. scheduled task `/IT`) |
| `cdp_login_host.py` | Guest sign-in (Peacock/Google, Disney+/Hulu via `SPIKE_START_URL`); credentials via owner-only files, read in-process, never printed |
| `cdp_nav_host.py` | Guest navigation/profile/state over CDP; its `CDP`/`page_ws` are the shared CDP client imported by broadcast + scanner code |
| `cdp_load_ext.py` | `Extensions.loadUnpacked` — loads `../filter-extension/` into guest Chrome |
| `cdp_probe_host.py` | DOM/state-only probe of the extension (never captures frames) |
| `tab_guard.py` (+ test) | Keeps the player tab foreground in the guest window and closes spare blank tabs — shared by broadcast (phone sees foreground tab) and scanner (covered tab silently corrupts samples) |
| `update_intervals.py` | Pushes intervals into the *live* guest extension's storage without restarting Chrome: `--filter <file>` (.syft.json/.skp/.mcf) or legacy `--intervals intervals.js` |
| `vnc_key.py` | Raw RFB keystroke injection (lockout recovery) |
| `evidence/` | Proof frames from the original spike (re-capture fresh when sharing) |

## Guest setup (once)

1. Build tart fork: `sh filtering/windows-vm/build-tart.sh`
2. ISO: `python3 filtering/windows-vm/get_iso.py ~/Win11.iso`
3. Create + run guest (unattended DISM install, ~12 min):
   `TART_HOME=$PWD/filtering/windows-vm/tart-home` (gitignored), then
   `tart create win11 --from-iso ~/Win11.iso --disk-size 64`,
   `tart run win11 --vnc-experimental`, guest IP from `tart ip win11`.
4. Harden in order: install your SSH pubkey first
   (`C:\ProgramData\ssh\administrators_authorized_keys`, restricted
   ACLs), verify key login; **then** rotate the default password to
   an alphanumeric-only generated one and verify both logins.
5. Install Chrome ARM64 via winget (see `POC-NEXT-STEPS.md`).
6. Daily driver afterwards is QEMU: `sh filtering/windows-vm/qemu-run.sh`
   boots a copy of the tart disk.

Credentials never enter this repo: use one-use owner-only secret
files passed by path via env vars (`SPIKE_EMAIL_FILE`,
`SPIKE_PASS_FILE`); scripts read values in-process and never print
them. 2FA/CAPTCHA steps are the account owner's, done manually in
the guest.

## Tests

```sh
python3 filtering/windows-vm/test_tab_guard.py
python3 filtering/windows-vm/update_intervals.py --filter filtering/filter-file/examples/oppenheimer-2023.syft.json --dry-run
```

## Licensing note

Windows on Apple silicon is Microsoft-restricted (Parallels-
authorized only); this is a personal-use proof/bridge, not a
distributable appliance.
