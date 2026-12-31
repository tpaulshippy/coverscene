#!/usr/bin/env python3
"""Refine one or more hit windows on Disney+ by play-through sampling.

Proven path (a Disney+ series episode, 2026-12-29; see SCAN-TITLE.md
"Disney+ refinement"):

* One continuous playback session. Traverse at --traverse-rate (default 2x;
  TRANSIT ONLY, not scanning -- re-applied per poll because Disney resets
  playbackRate at segment transitions) until the AX *presentation* clock
  reaches the window start, then sample at --sample-rate (default 0.1x --
  measurement-pass density: frame-by-frame-grade evidence over suspect
  windows only; the initial localize scan runs at >=1fps realtime) with
  live_sample.py play mode at maximum evaluation density
  (--interval 0). Refinement VLM runs asynchronously by default
  (--vlm-async, always passed): the cheap classifiers score every tick
  and suspect frames are queued to the single-flight background VLM,
  so non-suspect ticks never block on a multi-second sync verdict and
  maximum sampling density holds; a dispatch dropped while the worker
  is busy leaves the frame's cheap scores on its record for the rules
  review queue. (This supersedes the earlier --vlm-on always sync
  pass, whose results are still valid evidence but not dense.)
* Windows are NOT wall-clock limited: the sampler runs unlimited
  (--seconds 0) and this parent polls the presentation clock until it
  reaches the window end -- the explicit "end" from --windows-file
  when present, else pres + secs * sample_rate -- however long that
  takes, then SIGTERMs the sampler (which drains its in-flight VLM
  verdict and flushes its buffered records). SECS sizes the window's
  content span (secs * sample_rate presentation seconds), it is not a
  wall-clock sampling budget. Ad pods inside the window are skipped
  by the sampler; they must not end the window (their wall time does
  not consume the span).
* Presentation clock: AX remaining-time nodes converted via the Timeline
  slider's valuemax, disambiguated by continuity. The slider's own value
  (aria-valuenow) was observed frozen while video played on, so it is only
  a fallback. Mouse-wake + Accessibility.enable before each poll; the
  player chrome (and its AX nodes) only mounts after a wake.
* The sampling playback rate must be driven through the control server
  (/rate?rate=<sample-rate>): traverse leaves the player at the traverse
  rate, and live_sample --rate 1 is a no-op (SETRATE is only applied
  when != 1), so posting the rate explicitly is what actually slows the
  player to the --sample-rate refinement speed before sampling starts.
* If the AX clock stays absent >~90s the player UI has wedged (controls
  unmounted): recover with Page.reload + autoplay (SCAN-TITLE.md), which
  resumes near the current position, then keep polling.
* Fresh starts: browse-page episode-row clicks are ambiguous (the header
  "continue" synopsis matches text searches first). After navigating, the
  first valid presentation reading must be <300s or the session resumed
  mid-episode — abort instead of silently sampling the wrong window.
* Chunk segmentation/durations vary per session, so mapped (chunk-offset)
  times from the localize pass do not transfer reliably; AX presentation
  times do. Record trigger pres + first sampled chunk-local t per window
  to align refine records: pres(t) ~= pres_first + (t - t_first) in-chunk.

Usage:
  refine_window.py --slug <slug> --asset-uuid <uuid> \
    --browse-url 'https://www.disneyplus.com/browse/entity-<uuid>' \
    --episode-needle '<episode-row synopsis text>' \
    --window <name>:<pres-start>:<secs> \
    --window <name2>:<pres-start>:<secs>
  refine_window.py --slug <slug> --asset-uuid <uuid> --attach \
    --window <name>:<pres-start>:<secs>

Automatic refinement (scan_title.sh, Disney): --windows-file takes a
scan_report.py --refine-windows-out plan and --seek-start seeks before
the first window and verifies the presentation clock is still before
it (aborts rather than sampling the wrong content). Plan entries must
be presentation coordinates: scan_report stamps converted windows
"coords": "presentation" (converting content time via pres_t anchors
at generation), and load_windows_file refuses unmarked/content-time
plans (--allow-content-windows overrides for legacy manual plans) --
treating a content-time plan as presentation time would move every
traverse//seek target by the ad/chunk offset to a different scene.

Windows are processed in presentation order in ONE session. Outputs:
runs/<slug>-refine-<name>.frames.jsonl (skipped if already present).
Frames stay in RAM (live_sample); only records land on disk.
"""
import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "filtering" / "windows-vm"))
from cdp_nav_host import CDP, page_ws  # noqa: E402

BEST = ("[...document.querySelectorAll('video')].sort((a,b)=>{"
        "const ra=a.getBoundingClientRect(),rb=b.getBoundingClientRect();"
        "return rb.width*rb.height-ra.width*ra.height})[0]")


def log(*a):
    print(f"[{time.strftime('%H:%M:%S')}]", *a, flush=True)


def load_windows_file(path, allow_content=False) -> list:
    """Load a refine-windows JSON plan (scan_report.py
    --refine-windows-out) as [(name, pres, secs, end_or_None), ...] in
    file order. Entries are {"name", "pres", "secs"} dicts, optionally
    carrying an explicit presentation "end" (the plan's span end --
    used as the sampling stop when present, since "secs" is sized at
    the plan's sample rate); types validated loosely like --window
    parsing (name str, pres/end finite floats, secs int).

    Coordinate contract: every entry must be stamped
    "coords": "presentation" (scan_report stamps converted windows;
    conversion from content time happens there via pres_t anchors, at
    generation time in the same session --attach reuses). Unmarked or
    "content" entries are refused unless allow_content (--allow-
    content-windows): traverse and /seek operate in presentation
    coordinates, so a content-time plan would target wrong scenes by
    the ad/chunk offset."""
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, list):
        raise ValueError(f"windows file {path}: expected a JSON list")
    windows = []
    for idx, entry in enumerate(data):
        if not isinstance(entry, dict):
            raise ValueError(f"windows file {path}: entry {idx} not an object")
        coords = entry.get("coords")
        if coords != "presentation" and not allow_content:
            raise ValueError(
                f"windows file {path}: entry {idx} coords={coords!r}, "
                "expected 'presentation' (content-time plans would "
                "refine the wrong scenes; regenerate via scan_report.py "
                "--refine-windows-out, or pass --allow-content-windows "
                "for a legacy manual plan)")
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError(f"windows file {path}: entry {idx} bad name")
        pres_raw = entry.get("pres")
        if isinstance(pres_raw, bool) or not isinstance(pres_raw, (int, float)):
            raise ValueError(f"windows file {path}: entry {idx} bad pres")
        pres = float(pres_raw)
        if pres != pres or pres in (float("inf"), float("-inf")):
            raise ValueError(f"windows file {path}: entry {idx} bad pres")
        secs_raw = entry.get("secs")
        if isinstance(secs_raw, bool):
            raise ValueError(f"windows file {path}: entry {idx} bad secs")
        if isinstance(secs_raw, float):
            if not secs_raw.is_integer():
                raise ValueError(f"windows file {path}: entry {idx} bad secs")
            secs = int(secs_raw)
        else:
            try:
                secs = int(secs_raw)
            except (TypeError, ValueError):
                raise ValueError(
                    f"windows file {path}: entry {idx} bad secs") from None
            if isinstance(secs_raw, str) and str(secs) != secs_raw.strip():
                raise ValueError(f"windows file {path}: entry {idx} bad secs")
        end_raw = entry.get("end")
        if end_raw is None:
            end = None
        else:
            if isinstance(end_raw, bool) or not isinstance(end_raw, (int, float)):
                raise ValueError(f"windows file {path}: entry {idx} bad end")
            end = float(end_raw)
            if end != end or end in (float("inf"), float("-inf")):
                raise ValueError(f"windows file {path}: entry {idx} bad end")
        windows.append((name, pres, secs, end))
    return windows


def window_end_pres(pres, secs, sample_rate, end=None) -> float:
    """Presentation time at which a window ends.

    An explicit finite ``end`` (from a --windows-file entry's "end")
    wins; otherwise ``secs`` is the nominal wall-at-sample-rate sizing
    from --window NAME:PRES:SECS / --windows-file, so the window's
    content span is ``secs * sample_rate`` presentation seconds
    (the convention scan_report.py's refine plan uses). Sampling
    runs until the presentation clock reaches this end, however
    long that takes in wall time."""
    if end is not None and not isinstance(end, bool):
        try:
            end_f = float(end)
        except (TypeError, ValueError):
            end_f = None
        if end_f is not None and end_f == end_f \
                and end_f not in (float("inf"), float("-inf")):
            return end_f
    return float(pres) + float(secs) * float(sample_rate)


def reached_window_end(pres, end) -> bool:
    """True iff a presentation reading shows the window end reached.

    A missing reading (None -- e.g. the player chrome is unmounted
    during sampling) never ends the window."""
    return pres is not None and pres >= end


def control_url():
    if os.environ.get("CONTROL_URL"):
        return os.environ["CONTROL_URL"]
    try:
        ip = subprocess.run(["tailscale", "ip", "-4"], capture_output=True,
                            text=True, timeout=10).stdout.splitlines()[0].strip()
    except Exception:
        ip = "127.0.0.1"
    return f"http://{ip or '127.0.0.1'}:8081"


def post(ctrl, path):
    req = urllib.request.Request(f"{ctrl}{path}", method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def nav(env, *args):
    subprocess.run(["python3", "filtering/windows-vm/cdp_nav_host.py", *args],
                   cwd=ROOT, env=env, capture_output=True, timeout=90)


def ax_pres(nodes, prev, smax):
    """(pres, smax) from AX nodes. Remaining-time continuity FIRST (slider
    aria-valuenow observed frozen while video played on); slider only fallback."""
    slider_val = None
    for n in nodes:
        if (n.get("role") or {}).get("value") == "slider":
            for p in n.get("properties", []):
                if p.get("name") == "valuemax":
                    smax = (p.get("value") or {}).get("value")
            v = ((n.get("value") or {}).get("value"))
            if isinstance(v, (int, float)):
                slider_val = float(v)
    if smax:
        cands = []
        for n in nodes:
            name = ((n.get("name") or {}).get("value", "") or "").strip()
            if name and ":" in name and all(c.isdigit() or c == ":" for c in name):
                parts = [int(x) for x in name.split(":")]
                secs = (parts[0] * 60 + parts[1] if len(parts) == 2
                        else parts[0] * 3600 + parts[1] * 60 + parts[2])
                if smax - secs >= 0:
                    cands.append(smax - secs)
        if cands:
            return float(min(cands, key=lambda c: abs(c - prev))), smax
    return slider_val, smax


async def poll_pres(cdp, prev, smax):
    await cdp.call("Accessibility.enable")
    await cdp.call("Input.dispatchMouseEvent", type="mouseMoved", x=494, y=300)
    await asyncio.sleep(0.7)
    tree = await cdp.call("Accessibility.getFullAXTree")
    return ax_pres(tree.get("nodes", []), prev, smax)


async def reload_recover(cdp):
    """Page.reload + autoplay at 1x (SCAN-TITLE.md wedge recovery)."""
    log("AX clock absent >90s: Page.reload recovery")
    await cdp.call("Page.enable")
    await cdp.call("Page.reload", ignoreCache=False)
    await asyncio.sleep(6)
    await cdp.eval(f"(()=>{{const v={BEST}; if(v){{v.playbackRate=1; "
                   f"const p=v.play(); if(p&&p.catch)p.catch(()=>{{}});}} "
                   f"return 'ok'}})()")


def _touch_scan_state(state_path, phase="refine") -> bool:
    """Heartbeat an existing scan-state file: set ``phase`` and refresh
    ``updated_at`` (now, ISO UTC), written back atomically (tmp +
    replace in the same dir, like the sampler's write_scan_state).

    Traverse gaps between windows write nothing, so without this the
    state file's mtime goes stale mid-refine and /scan-active's
    freshness gate lapses even though refinement is actively running.
    Only an existing file is updated -- a manual refine with no prior
    localize must not conjure a state file from nothing. Never raises;
    returns True iff the file was rewritten."""
    try:
        if not state_path:
            return False
        path = Path(state_path)
        if not path.is_file():
            return False
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return False
        data["phase"] = phase
        data["updated_at"] = datetime.now(timezone.utc).isoformat()
        tmp = path.parent / (path.name + ".tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n",
                       encoding="utf-8")
        os.replace(tmp, path)
        return True
    except Exception:
        return False


_SEED_PRES_EXPR = """(() => { const out = [];
  const walk = (root) => {
    try { root.querySelectorAll('[role=slider]').forEach(e => {
      out.push([e.getAttribute('aria-valuenow'),
                e.getAttribute('aria-valuemax')]); }); } catch (err) {}
    try { root.querySelectorAll('*').forEach(el => {
      if (el.shadowRoot) walk(el.shadowRoot); }); } catch (err) {} };
  walk(document);
  return JSON.stringify(out); })()"""


def _pick_seed_pres(pairs):
    """Seed presentation time from slider (now, max) pairs: the
    progress slider is the pair with the largest valuemax (>600
    excludes volume); ties resolve to the larger now. None when no
    usable pair -- traverse then starts continuity from 0 as before.
    (Cold-starting continuity at prev=0 mid-episode makes ax_pres
    pick the wrong remaining-time candidate and traverse can chase
    a phantom pres forever -- verified live.)"""
    best = None
    for pair in pairs or []:
        try:
            now_f, max_f = float(pair[0]), float(pair[1])
        except Exception:
            continue
        if max_f != max_f or max_f in (float("inf"), float("-inf")) \
                or now_f != now_f or now_f in (float("inf"), float("-inf")):
            continue
        if max_f <= 600:
            continue
        if best is None or (max_f, now_f) > best:
            best = (max_f, now_f)
    return best[1] if best else None


async def _seed_pres(cdp):
    """Initial presentation-time continuity anchor for traverse():
    wake chrome, read slider (now,max) pairs, pick the progress
    slider. Returns float|None (None -> traverse starts at 0)."""
    try:
        await cdp.call("Input.dispatchMouseEvent", type="mouseMoved",
                       x=494, y=300)
        await asyncio.sleep(0.7)
        raw = await cdp.eval(_SEED_PRES_EXPR)
        return _pick_seed_pres(json.loads(raw))
    except Exception:
        return None


AX_WEDGE_NONE_POLLS = 30


def sampling_wedge_recovery_due(none_streak, recovered) -> bool:
    """Pure sampling-loop wedge decision (mirrors traverse): True
    when the AX clock has been absent for ``AX_WEDGE_NONE_POLLS``
    consecutive polls (~90s at traverse cadence) and the one-shot
    reload recovery has not fired yet this window. A missing
    reading during sampling must not run the unlimited sampler
    through the rest of the episode with the chrome unmounted."""
    if recovered:
        return False
    if isinstance(none_streak, bool) or not isinstance(none_streak, int):
        return False
    return none_streak >= AX_WEDGE_NONE_POLLS


async def traverse(cdp, targets, asset_uuid, traverse_rate,
                   state_path=None, heartbeat_s=10.0, seed_pres=None):
    """Play at traverse_rate until pres reaches targets[0]; return (name, pres).

    When ``state_path`` is given, heartbeat the scan-state file (see
    _touch_scan_state) at most every ``heartbeat_s`` seconds so its
    mtime/updated_at stay fresh across long traverse gaps.

    ``seed_pres`` carries a live presentation reading forward from
    the previous window's traverse/sampling: the slider value
    _seed_pres reads is frozen during playback, so re-seeding from
    it for later windows can anchor ax_pres continuity on a stale
    position and pick the wrong remaining-time candidate. Only a
    cold start (no live reading yet) seeds from the slider."""
    prev = seed_pres if seed_pres is not None else (
        await _seed_pres(cdp) or 0.0)
    smax = None
    none_streak = 0
    recovered = False
    deadline = time.time() + 3600
    last_print = 0
    last_touch = None
    while time.time() < deadline:
        if state_path and heartbeat_s and heartbeat_s > 0:
            now_mono = time.monotonic()
            if last_touch is None or now_mono - last_touch >= heartbeat_s:
                _touch_scan_state(state_path)
                last_touch = now_mono
        pres, smax = await poll_pres(cdp, prev, smax)
        if pres is None:
            none_streak += 1
            if none_streak >= AX_WEDGE_NONE_POLLS and not recovered:  # ~90s of absent clock
                recovered = True
                await reload_recover(cdp)
                none_streak = 0
            await asyncio.sleep(2)
            continue
        none_streak = 0
        prev = pres
        if asset_uuid:
            url = await cdp.eval("location.href")
            if asset_uuid not in url:
                log(f"ABORT pres={pres:.1f}: URL not asset {asset_uuid}: {url[:100]}")
                return None, pres
        if targets and pres >= targets[0][1]:
            log(f"trigger {targets[0][0]} at pres={pres:.1f} smax={smax}")
            return targets[0][0], pres
        await cdp.eval(f"(()=>{{const v={BEST}; if(v) v.playbackRate={traverse_rate!r}; return 'ok'}})()")
        if time.time() - last_print > 30:
            log(f"traversing pres={pres:.1f} next={targets[0][0] if targets else '-'}")
            last_print = time.time()
        await asyncio.sleep(2.5)
    return None, prev


async def verify_fresh_start(cdp, timeout_s=120):
    """After a fresh navigate, first valid pres must be <300 (not a resume)."""
    prev, smax = 0.0, None
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        pres, smax = await poll_pres(cdp, prev, smax)
        if pres is not None:
            log(f"fresh-start check: pres={pres:.1f}")
            return pres < 300
        await asyncio.sleep(2.5)
    log("fresh-start check: no pres reading in timeout (proceeding; "
        "traverse will reload-recover if the UI stays wedged)")
    return True


async def run(args):
    env = dict(os.environ, CDP_PORT=str(args.cdp_port))
    os.environ["CDP_PORT"] = str(args.cdp_port)
    ctrl = control_url()
    windows = []
    for w in args.window or []:
        name, pres, secs = w.split(":")
        windows.append((name, float(pres), int(secs), None))
    if getattr(args, "windows_file", None):
        windows.extend(load_windows_file(
            args.windows_file,
            allow_content=getattr(args, "allow_content_windows", False)))
    windows.sort(key=lambda x: x[1])

    if not args.attach:
        nav(env, "goto", args.browse_url)
        time.sleep(3)
        nav(env, "clicktext", args.episode_needle)
        time.sleep(3)
    else:
        log("attach mode: using current player session")

    try:
        post(ctrl, f"/rate?rate={args.traverse_rate}")
    except Exception as e:
        log("traverse rate post failed:", e)

    async with CDP(page_ws()) as cdp:
        await cdp.call("Runtime.enable")
        await cdp.call("Accessibility.enable")
        if not args.attach:
            if not await verify_fresh_start(cdp):
                log("ABORT: session resumed mid-episode (pres>=300); "
                    "retry with --attach after positioning, or click the "
                    "episode row that starts from the beginning")
                return 2
        if getattr(args, "seek_start", None) is not None:
            seek_target = float(args.seek_start)
            try:
                post(ctrl, f"/seek?pres={seek_target:g}")
            except Exception as e:
                log(f"WARNING: seek-start post failed: {e}")
            await asyncio.sleep(2)
            first_target = windows[0][1] if windows else None
            pres = None
            # Retry only on a missing reading (chrome not mounted yet);
            # a valid reading at/past the first window aborts at once:
            # traverse() would otherwise trigger immediately and sample
            # the wrong content.
            for _attempt in range(5):
                pres, _smax = await poll_pres(cdp, seek_target, None)
                if pres is not None:
                    break
                await asyncio.sleep(2)
            if pres is None or first_target is None or pres >= first_target:
                log(f"ABORT seek-start verify: pres={pres} "
                    f"seek_target={seek_target:g} "
                    f"first_window={first_target}; refusing to sample "
                    f"the wrong content")
                return 2
            log(f"seek-start verified: pres={pres:.1f} < "
                f"first window {first_target:g}")
        # Publish live refine progress to the monitor via the main
        # scan-state file, like the localize pass: the sampler gets
        # --scan-state (phase "refine"), so the monitor's Now-scanning
        # description, safe-shot still and counts update during the
        # slow pass instead of freezing at localize-end. Counts during
        # refine are window-local and found/flagged are window-local
        # (chunk-local times) -- both are restored from the snapshot
        # taken here when the loop ends, so the final state is the
        # localize one again (callers may then stamp their own phase).
        state_path = ROOT / "filtering/scanner/runs" \
            / f"{args.slug}.scan-state.json"
        state_snapshot = None
        state_extra_args = []
        if state_path.is_file():
            try:
                state_snapshot = json.loads(state_path.read_text())
            except Exception:
                state_snapshot = None
            if isinstance(state_snapshot, dict):
                state_extra_args = [
                    "--scan-state", str(state_path),
                    "--scan-phase", "refine",
                    "--scan-slug", args.slug]
                for _k, _flag in (("asset_id", "--asset-id"),
                                  ("service", "--service")):
                    _v = state_snapshot.get(_k)
                    if isinstance(_v, str) and _v:
                        state_extra_args += [_flag, _v]
        targets = [(n, p) for n, p, _s, _e in windows]
        secs_by_name = {n: s for n, _, s, _e in windows}
        pres_by_name = {n: p for n, p, _, _e in windows}
        end_by_name = {n: e for n, _, _, e in windows}
        # Last live AX presentation reading, carried into each
        # traverse as its continuity seed (see traverse): the
        # slider _seed_pres fallback is frozen during playback.
        live_pres = None
        while targets:
            name, pres = await traverse(cdp, targets, args.asset_uuid,
                                        args.traverse_rate,
                                        state_path=state_path,
                                        seed_pres=live_pres)
            if name is None:
                break
            live_pres = pres
            targets = targets[1:]
            secs = secs_by_name[name]
            try:
                post(ctrl, f"/rate?rate={args.sample_rate}")
            except Exception as e:
                log("sample rate post failed:", e)
            time.sleep(1)
            out = f"filtering/scanner/runs/{args.slug}-refine-{name}.frames.jsonl"
            if (ROOT / out).exists():
                log(f"SKIP {name}: {out} exists")
                continue
            end_pres = window_end_pres(pres_by_name[name], secs,
                                       args.sample_rate,
                                       end_by_name.get(name))
            log(f"{name}: trigger_pres={pres:.1f} sampling {secs}s at "
                f"{args.sample_rate}x until pres>={end_pres:g} -> {out}")
            # Unlimited sampler (--seconds 0) at maximum density
            # (--interval 0) with the async VLM queue (--vlm-async):
            # there is NO wall-clock budget. This parent ends the
            # window by presentation time (see below) and SIGTERMs
            # the sampler, which drains + flushes before exiting
            # (180s grace, then kill). Ad pods skipped by the sampler
            # burn wall time without ending the window or consuming
            # its content span. The async queue gate is lowered to
            # safety>=0.2 (from the 0.5 suspect default): inside a
            # flagged window we want verdicts on borderline frames
            # too (verified live: a kissing-photo scene peaked at
            # safety 0.47-0.59 and the 0.5 gate queued almost none
            # of it); the single-flight queue drops most arrivals
            # anyway, so this only changes WHICH frames get verdicts.
            proc = subprocess.Popen(
                ["python3", "filtering/scanner/live_sample.py", "--mode", "play",
                 "--rate", str(args.sample_rate), "--interval", "0",
                 "--vlm-on", args.vlm_on, "--vlm-async", "--safety", "on",
                 "--safety-threshold", "0.2",
                 "--seconds", "0", *state_extra_args, "--out", out],
                cwd=ROOT, env=env)
            prev_pres = pres
            smax = None
            stopped_at_end = False
            # AX-wedge recovery, same streak discipline as traverse:
            # ~90s of absent readings means the player chrome stayed
            # unmounted; reload-recover once (then restore the
            # sample rate reload_recover's 1x autoplay clobbered).
            none_streak = 0
            recovered = False
            while True:
                rc = proc.poll()
                if rc is not None:
                    break
                polled_pres, smax = await poll_pres(cdp, prev_pres, smax)
                if polled_pres is not None:
                    prev_pres = polled_pres
                    none_streak = 0
                else:
                    none_streak += 1
                    if sampling_wedge_recovery_due(none_streak, recovered):
                        recovered = True
                        none_streak = 0
                        await reload_recover(cdp)
                        try:
                            post(ctrl, f"/rate?rate={args.sample_rate}")
                        except Exception as e:
                            log("sample rate restore post failed:", e)
                # poll_pres returning None (chrome unmounted during
                # sampling) is NOT a stop condition: keep waiting
                # (with the wedge recovery above). Only pres >=
                # window end, or the sampler exiting on its own,
                # ends the window.
                if reached_window_end(polled_pres, end_pres):
                    rc = proc.poll()
                    if rc is not None:
                        break
                    log(f"window end reached (pres={polled_pres:.1f} >= "
                        f"end={end_pres:g}); stopping sampler (SIGTERM; "
                        f"sampler drains its async VLM queue and flushes)")
                    proc.terminate()
                    try:
                        rc = proc.wait(timeout=180)
                    except subprocess.TimeoutExpired:
                        log(f"{name}: sampler still alive 180s after "
                            f"SIGTERM; killing")
                        proc.kill()
                        rc = proc.wait()
                    stopped_at_end = True
                    break
                await asyncio.sleep(3)
            live_pres = prev_pres
            if stopped_at_end:
                log(f"{name}: sampler stopped at window end (rc={rc})")
            else:
                log(f"{name}: sampler exit={rc}")
            if targets:
                try:
                    post(ctrl, f"/rate?rate={args.traverse_rate}")
                except Exception:
                    pass
    if state_snapshot is not None and state_path.is_file():
        try:
            _cur = json.loads(state_path.read_text())
            for _k in ("counts", "found", "flagged", "phase"):
                if _k in state_snapshot:
                    _cur[_k] = state_snapshot[_k]
            _tmp = state_path.parent / (state_path.name + ".tmp")
            _tmp.write_text(json.dumps(_cur, indent=2) + "\n")
            _tmp.replace(state_path)
            log("scan-state restored (pre-refine counts/flagged/phase); "
                "final refine description/frame kept")
        except Exception as e:
            log(f"WARNING: scan-state restore failed: {e}")
    try:
        post(ctrl, "/pause")
    except Exception:
        pass
    log("ALL DONE")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--slug", required=True, help="output prefix runs/<slug>-refine-<name>.frames.jsonl")
    ap.add_argument("--window", action="append", required=False, default=None,
                    metavar="NAME:PRES:SECS",
                    help="repeatable; NAME:PRES:SECS where SECS sizes "
                         "the window as SECS*sample-rate presentation "
                         "seconds of content (at default 0.1x, "
                         "secs=550 spans 55 pres-s) -- sampling "
                         "continues at maximum density until the "
                         "presentation clock reaches PRES + "
                         "SECS*sample-rate, regardless of wall time "
                         "or ad pods inside the window (or use "
                         "--windows-file; one is required)")
    ap.add_argument("--windows-file", default=None,
                    metavar="PATH",
                    help="JSON refine-window plan (scan_report.py "
                         "--refine-windows-out); entries append to "
                         "--window windows; entries must be stamped "
                         "coords=presentation (see --allow-content-windows)")
    ap.add_argument("--allow-content-windows", action="store_true",
                    help="accept windows-file entries not stamped "
                         "coords=presentation (legacy content-time plans); "
                         "traverse//seek will then treat content times as "
                         "presentation times and may refine wrong scenes")
    ap.add_argument("--seek-start", type=float, default=None, metavar="PRES",
                    help="seek to this presentation time before traversing "
                         "and verify pres is still before the first "
                         "window (abort otherwise); --attach auto-refine")
    ap.add_argument("--attach", action="store_true",
                    help="reuse the current player session (no navigation)")
    ap.add_argument("--browse-url", default="",
                    help="series browse URL (fresh start; with --episode-needle)")
    ap.add_argument("--episode-needle", default="",
                    help="text to clicktext on the browse page (episode row)")
    ap.add_argument("--asset-uuid", default="",
                    help="expected playback UUID in URL (abort if session switches)")
    ap.add_argument("--traverse-rate", type=float, default=2.0,
                    help="transit-only playback rate to reach windows "
                         "(not a scanning rate)")
    ap.add_argument("--sample-rate", type=float, default=0.1,
                    help="measurement-pass sampling rate: playback "
                         "speed during refinement (default 0.1x = "
                         "frame-by-frame-grade evidence density)")
    ap.add_argument("--vlm-on", choices=("off", "suspect", "shot", "always"),
                    default="suspect",
                    help="VLM trigger inside refine windows (default "
                         "suspect: measurement mode -- the cheap "
                         "classifiers score every tick and suspect "
                         "frames are queued to the async VLM "
                         "(--vlm-async), so non-suspect ticks never "
                         "block on a sync verdict)")
    ap.add_argument("--cdp-port", type=int, default=9224)
    args = ap.parse_args()
    if not args.window and not args.windows_file:
        ap.error("--window or --windows-file required")
    if not args.attach and not (args.browse_url and args.episode_needle):
        ap.error("--browse-url and --episode-needle required unless --attach")
    raise SystemExit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()
