# POC — three products, one shared timestamp format

This branch's POC is three separately-useful products plus the shared
contract between them. Start here; each product also has its own
README with run instructions.

| Product | Dir | Stands alone as | Depends on |
|---|---|---|---|
| 1. Filter extension | [`filter-extension/`](filter-extension/README.md) | Chrome extension that applies per-segment actions to tagged segments from an **imported filter file** (Options page) **or hand-marked in its creator-mode panel** while scanning the title, on Peacock/Disney+/Hulu | nothing (any desktop Chrome) |
| 2. Broadcast | [`broadcast/`](broadcast/README.md) | Plays a streaming service in the guest VM and restreams the screen as playable HLS to phones/TVs on Tailscale | `windows-vm/` (guest), and product 1 loaded in the guest if you want it filtered |
| 3. Scanner | [`scanner/`](scanner/README.md) | Samples a playing title in the guest VM, classifies frames locally (NudeNet + Ollama VLM), emits **filter files** | `windows-vm/` (guest Chrome/CDP) |
| Shared VM infra | [`windows-vm/`](windows-vm/README.md) | Windows 11 ARM guest on this Mac (QEMU primary, tart to build the disk) + guest-Chrome CDP tooling | — |
| Shared format | [`filter-file/`](filter-file/SPEC.md) | Syft/CMN-compatible timestamp files (`.syft.json`, `.skp`, `.mcf`) + converters + examples | — |

## The contract between them

Products 1 and 3 meet at the **filter file**
([`filter-file/SPEC.md`](filter-file/SPEC.md)): scanner output =
extension input, in Clean Movie Night's native JSON shape
(`cleanstream-filter`) plus `.skp` (VideoSkip Exchange) and `.mcf`
(MovieContentFilter) exports, so files are interchangeable with
Clean Movie Night users. Converter implementations:
`filter-file/filterfile.py` (scanner/host side) and
`filter-extension/filterfile.js` (extension side), both tested
against `filter-file/examples/`.

Products 2 and 3 meet at `windows-vm/`: one guest image, one CDP
client (`cdp_nav_host.py`), one tab guard. The scanner also borrows
broadcast's `control_server.py` for episode/clock positioning during
scans (documented in both READMEs; internals unchanged).

## Decisions (condensed 2026-12-30; this file replaces the former
`DECISION.md` + `POC-NEXT-STEPS.md`, both deleted — see git history)

- **Extension is the primary route**; broadcast is a personal
  phone/TV bridge only (live, never recorded); scanner feeds it.
- **Gateway dropped.** The Blood+mitmproxy skip-segment scaffold
  (`gateway/`, incl. `proxy/addon.py`) was never run against real
  traffic — its Phase-0 gates stayed unrun and broadcast already
  covers phone viewing — so the whole tree was deleted. Recoverable
  from git history if a phone-native Safari route ever becomes a
  hard requirement.
- **Fail policy** (extension): known asset with segments + unknowable
  position → fail black; asset with no segments → fail open; paused
  inside a segment stays blacked out. Detail in
  [`filter-extension/README.md`](filter-extension/README.md).
- **Distribution:** canonical filter files are the normal path; the
  generated bundled `intervals.js` is the fallback/seed. Revisit a
  Pages-hosted JSON fetch only when asset/device count makes manual
  bundling the bottleneck — `chrome.storage` override is the seam.
- **VM:** QEMU/UTM is primary (Intel HDA audio works); tart/VZ
  virtio-sound wedges Chrome unmuted, so tart remains the muted
  fallback used to build the guest disk. The raw-VZ `vzrunner/` path
  was superseded and deleted with it.

## Still open (worth considering, from the former POC next-steps)

Everything else on that list shipped (interval pipeline, ad-pod
content-time mapper, extension hardening, broadcast HLS + audio).
What remains genuinely open:

1. **Labeled calibration set** — measure precision/recall incl.
   swimwear, statuary/art, medical, breastfeeding edge cases, then
   tune thresholds before trusting any auto tier
   (`scanner/README.md`).
2. **Live-verify Disney+ ad-pod mapping** — pods arrive as separate
   timeline segments with no light-DOM ad signals; the mapper's
   discontinuity path absorbs them but precise mapping across pods
   is unverified (`filter-extension/README.md`).
3. **Extension hardening checks** — confirm fullscreen re-parenting
   visually, and whether DOM-rendered captions leak inside a
   blackout (`filter-extension/README.md`).
4. **Legal/product review before any real distribution** — personal-
   use posture only; streaming terms prohibit insertion/capture/
   retransmission, and Windows-on-ARM is Parallels-authorized only.

## Guardrails (all products)

- **Never record the movie.** Scanner frames live in RAM only;
  broadcast segments roll-delete; nothing captured is retained.
- Credentials via owner-only files, read in-process, never printed.
- Personal-use posture only (streaming terms prohibit insertion/
  capture/retransmission; Windows-on-ARM licensing likewise).
  Not legal advice.
