# POC — three products, one shared timestamp format

This branch's POC is three separately-useful products plus the shared
contract between them. Start here; each product also has its own
README with run instructions.

| Product | Dir | Stands alone as | Depends on |
|---|---|---|---|
| 1. Filter extension | [`filter-extension/`](filter-extension/README.md) | Chrome extension that blanks+mutes tagged segments from an **imported filter file** (Options page) **or hand-marked in its creator-mode panel** while scanning the title, on Peacock/Disney+/Hulu | nothing (any desktop Chrome) |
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

## Not products (kept, untouched)

- `gateway/` — deferred Blood+mitmproxy skip-segment scaffold
  (see `DECISION.md`). Not part of the three products.
- `windows-vm/vzrunner/`, `windows-vm/build_vz_bundle.py` —
  superseded VM path, reference only.
- `broadcast/restream.sh` — deprecated noVNC path, lockouts only.

## Decisions & history

- [`DECISION.md`](DECISION.md) — route/fail-policy decisions
  (2026-12-28, updated 2026-12-29 for the three-product split).
- [`../POC-NEXT-STEPS.md`](../POC-NEXT-STEPS.md) — session-by-session
  evidence log and reproduce steps (paths updated to the new layout;
  narrative is historical).

## Guardrails (all products)

- **Never record the movie.** Scanner frames live in RAM only;
  broadcast segments roll-delete; nothing captured is retained.
- Credentials via owner-only files, read in-process, never printed.
- Personal-use posture only (streaming terms prohibit insertion/
  capture/retransmission; Windows-on-ARM licensing likewise).
  Not legal advice.
