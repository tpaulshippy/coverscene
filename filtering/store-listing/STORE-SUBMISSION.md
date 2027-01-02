# CoverScene — Chrome Web Store submission pack

Everything needed to fill the Developer Dashboard for the first submission.
Copy-paste blocks are marked with fences. Items marked **[you]** can only be
done in the dashboard / your Google account.

## Package

- Build the upload zip (manifest at zip root, no tests/README):

  ```sh
  bash filtering/filter-extension/build-store-zip.sh
  # → coverscene-store.zip in the repo root (gitignored)
  ```

- Expected contents: `manifest.json`, `core.js`, `filterfile.js`,
  `intervals.js`, `content.js`, `options.html`, `options.js`,
  `icons/icon16.png`, `icons/icon32.png`, `icons/icon48.png`,
  `icons/icon128.png`
- Version: repo manifest is `0.5.5` — sideload releases already shipped
  0.5.0–0.5.4 via the release workflow's auto patch-bump, and the
  icon/store changes are new since 0.5.4, so the first store upload is
  0.5.5 (the next pushed release also ships as 0.5.5). Every later
  upload must be higher (bump `version` in
  `filtering/filter-extension/manifest.json`).
- Future releases also attach `coverscene-store.zip` to the GitHub release
  (`.github/workflows/release-extension.yml`), so later uploads can reuse
  that asset instead of rebuilding locally.

## Listing fields

| Field | Value |
|---|---|
| Visibility (recommended) | **Public** — matches the already-public coverscene.app. Alternative: *Unlisted* (anyone with the link; same review). Decide before first submit; either can be changed later. |
| Category | Entertainment |
| Language | English |
| Homepage URL | `https://coverscene.app/` |
| Support URL | `https://coverscene.app/install.html` |
| Privacy policy URL | `https://coverscene.app/privacy.html` (ships with the marketing deploy; verify it loads before submitting) |

### Summary (auto-filled from manifest `description`, 116/132 chars)

> Filters Peacock, Disney+, and Hulu scenes with blank, blur, mute, skip, or fast-forward actions and a creator panel.

### Detailed description (paste as-is)

```text
CoverScene applies per-scene actions during playback on Peacock, Disney+, and Hulu, using timestamp files that mark the moments you want covered.

How it works
- Each timestamped segment has its own action: blank (picture blacked out, audio continues — the default), blur, mute (audio only), skip (jump past the segment), or fast-forward.
- A small set of titles ships with bundled timestamps (Die Hard, Oppenheimer, Hamilton, Alien, and 24 Season 1 Episodes 1–3). For anything else, import a community timestamp file (.json, .skp, or .mcf) in Options, or mark your own segments while watching with creator mode (Ctrl/Cmd+Shift+M) and export them to share.
- Files you import and segments you create are stored only in your browser on your device.

Good to know
- CoverScene works inside the services' own players and needs your own subscription to those services; titles without bundled, imported, or self-created timestamps play normally, untouched.
- It makes no network requests, has no account, analytics, or tracking, and never downloads, copies, or modifies the video stream — it only changes what you see and hear during playback.
- Casting to a TV cannot be filtered, and picture-in-picture is blocked where the player honours that.

CoverScene is a free, open-source (MIT licensed) independent project. It is not affiliated with, endorsed by, or sponsored by Peacock, Disney+, Hulu, or their parent companies; those names are used only to identify the compatible services.
```

### Screenshots (upload in order, 1280×800)

Upload all three from `filtering/store-listing/screenshots/`:

1. `screenshot-1-scene-covered-1280x800.png` — a flagged scene blacked out during playback.
2. `screenshot-2-options-1280x800.png` — importing and managing filter files in Options.
3. `screenshot-3-creator-panel-1280x800.png` — creator mode panel for marking scenes while watching.

No streaming-service logos or film stills are used in any screenshot.

### Promo tile (optional)

`filtering/store-listing/promo-440x280.png` — upload if you want the small promo tile.

## Privacy tab (mandatory forms)

### Single purpose

```text
Applies user-supplied or bundled scene timestamps during playback on the supported streaming sites — blanking, blurring, muting, skipping or fast-forwarding those segments — and lets the user create their own timestamps for a title while watching.
```

### Permission justifications

- `storage`:
  ```text
  Stores user-imported filter files, creator-panel marks, and settings locally in chrome.storage.local on the user's device. Nothing is synced or sent to a server.
  ```
- `https://www.peacocktv.com/*`:
  ```text
  Injects the content script on Peacock playback pages to detect the playing title and apply the configured blank, blur, mute, skip, or fast-forward actions and the creator panel.
  ```
- `https://www.disneyplus.com/*`:
  ```text
  Injects the content script on Disney+ playback pages to detect the playing title and apply the configured blank, blur, mute, skip, or fast-forward actions and the creator panel.
  ```
- `https://www.hulu.com/*`:
  ```text
  Injects the content script on Hulu playback pages to detect the playing title and apply the configured blank, blur, mute, skip, or fast-forward actions and the creator panel.
  ```

### Data use disclosures

Declare consistently with the code and the privacy policy
([coverscene.app/privacy.html](https://coverscene.app/privacy.html)):

- Handles: website content / browsing activity *locally* (playback URL and
  title identifier, video position, caption elements) and user-provided
  content (imported filter files, creator marks).
- Does **not** collect or transmit personal data; no data sold or shared
  with third parties; no use for ads, analytics, or creditworthiness.
- Certify Limited Use as presented.

If a checkbox wording conflicts with "locally only, nothing transmitted,"
prefer the accurate checkbox and keep the policy text as the source of
truth — reviewers compare disclosures against code.

## Test instructions (paste as-is)

```text
CoverScene has no account or sign-up. To exercise it without a streaming subscription:

1. Install the extension, then right-click its toolbar icon → Options.
2. Under "Filter file", import this sample (public repo):
   https://raw.githubusercontent.com/tpaulshippy/syft-watching/main/filtering/filter-file/examples/die-hard-1988.json
   (download it first, or import any local .json/.skp/.mcf). The library should list it with its segment count, and it can be re-exported in all three formats.
3. Optional, with a Peacock, Disney+, or Hulu subscription: open a title with bundled timestamps (Die Hard, Oppenheimer, Hamilton, Alien, or 24 S1E1–E3) and play it — flagged scenes are blanked/blurred/muted/skipped per segment. Press Ctrl/Cmd+Shift+M during playback to open creator mode and mark a segment.
4. To verify the mechanism with no filter file and any playback on a supported site, append ?bloodclone-test=1 to the playback URL: the picture blacks out for 20 seconds starting 8 seconds in, once per page load.
5. Privacy check: the extension makes no network requests (see DevTools Network tab); imported filters persist in chrome.storage.local and can be removed from Options.
```

## Pre-submit checklist

- [ ] **[you]** Developer account registered, 2-Step Verification on, contact
      email set (it cannot be changed later), trader/non-trader declaration
      done (non-trader recommended for this free MIT project).
- [ ] `https://coverscene.app/privacy.html` loads (push `main` /
      `filtered-streaming` so the marketing workflow deploys it).
- [x] `bash filtering/filter-extension/build-store-zip.sh` succeeds;
      `unzip -l coverscene-store.zip` shows `manifest.json` at the root
      (verified 2026-12-31: 11 files, version 0.5.5).
- [x] Store zip contents load unpacked in Chrome (verified 2026-12-31 via
      CDP `Extensions.loadUnpacked`: extension registers, Options page
      renders). Still worth a human pass in your profile: icon in
      `chrome://extensions`, Options imports a sample filter, a bundled
      title plays filtered, creator panel opens.
- [ ] Upload zip + screenshots + text above; submit for review.
- [ ] Expected wait: a few days to a few weeks (new publisher + new
      extension). Contact support if pending > 3 weeks. Deferred
      publishing gives 30 days post-approval before reverting to draft.
- [ ] **[after approval]** Update
      `filtering/marketing/install.html` (and the index CTA) to link the
      Chrome Web Store listing instead of / alongside the sideload zip;
      keep the GitHub release zip as the source-archive path.

## If review pushes back

Most likely notes and ready answers:

- **Trademark/affiliation:** point to the detailed-description disclaimer
  and confirm no service logos/film stills in screenshots or promo tile;
  service names appear only to identify compatibility.
- **Single purpose:** creator panel and playback actions are one purpose —
  apply/create timestamped scene filters (see Single purpose text).
- **"Does it modify the stream?"** No — timestamps + labels only; picture/
  audio effects applied in the page during local playback; nothing
  downloaded, copied, or transmitted. Precedents in the same category:
  Clean Movie Night and VideoSkip, both live on the store.
- Appeal path: item page → Appeal button in the Developer Dashboard.
