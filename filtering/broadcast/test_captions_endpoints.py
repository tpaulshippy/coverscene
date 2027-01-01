"""Synthetic tests for control_server's /captions endpoints (no live
guest, no real caption pull spawned).

Run from the repo root:

    python3 -m pytest filtering/broadcast/test_captions_endpoints.py -q
"""

import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "control_server",
    Path(__file__).resolve().parent / "control_server.py")
cs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cs)

ASSET = "11111111-2222-3333-4444-555555555555"
DISNEY_URL = f"https://www.disneyplus.com/play/{ASSET}"
PEACOCK_URL = ("https://www.peacocktv.com/watch/playback/vod/_/"
               "602FD345-3AD6-33FD-A70D-A0E059B8D38A")
HULU_URL = f"https://www.hulu.com/watch/{ASSET}"


class _FakeCaptionsProc:
    def __init__(self, pid=4321, exit_code=None):
        self.pid = pid
        self.exit_code = exit_code
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.exit_code

    def terminate(self):
        self.terminated = True
        if self.exit_code is None:
            self.exit_code = 0

    def kill(self):
        self.killed = True
        self.exit_code = -9


class TestCaptionsArgsAndPaths(unittest.TestCase):
    def setUp(self):
        self._orig_runs_dir = cs._scan_runs_dir
        self._tmp = tempfile.TemporaryDirectory()
        self.runs_dir = Path(self._tmp.name)
        cs._scan_runs_dir = lambda: self.runs_dir

    def tearDown(self):
        cs._scan_runs_dir = self._orig_runs_dir
        self._tmp.cleanup()

    def test_args_with_title_and_asset(self):
        args = cs._captions_args("hamilton", DISNEY_URL, "disneyplus",
                                 "Hamilton", ASSET, self.runs_dir)
        self.assertEqual(args[0], sys.executable)
        self.assertEqual(args[1], str(cs._captions_path()))
        self.assertEqual(Path(args[1]).name, "caption_pull.py")
        self.assertEqual(args[2:4], ["--slug", "hamilton"])
        self.assertIn("--url", args)
        self.assertEqual(args[args.index("--url") + 1], DISNEY_URL)
        self.assertEqual(args[args.index("--service") + 1], "disneyplus")
        self.assertEqual(args[args.index("--out-dir") + 1],
                         str(self.runs_dir))
        self.assertEqual(
            args[args.index("--state-file") + 1],
            str(self.runs_dir / "hamilton.captions-state.json"))
        self.assertEqual(args[args.index("--title") + 1], "Hamilton")
        self.assertEqual(args[args.index("--asset-id") + 1], ASSET)

    def test_args_without_title_and_asset(self):
        args = cs._captions_args("hamilton", DISNEY_URL, "disneyplus",
                                 "", None, self.runs_dir)
        self.assertNotIn("--title", args)
        self.assertNotIn("--asset-id", args)

    def test_file_path_mapping_and_invalid_kind(self):
        self.assertEqual(cs._captions_file_path("ham", "json"),
                         self.runs_dir / "ham-captions.json")
        self.assertEqual(cs._captions_file_path("ham", "vtt"),
                         self.runs_dir / "ham.captions.vtt")
        self.assertEqual(cs._captions_file_path("ham", "filter"),
                         self.runs_dir / "ham-language.json")
        self.assertIsNone(cs._captions_file_path("ham", "xml"))
        self.assertIsNone(cs._captions_file_path("ham", ""))

    def test_state_and_log_paths(self):
        self.assertEqual(cs._captions_state_path("ham"),
                         self.runs_dir / "ham.captions-state.json")
        self.assertEqual(cs._captions_log_path("ham"),
                         self.runs_dir / "ham-captions.log")


class TestCaptionsStart(unittest.TestCase):
    def setUp(self):
        self._orig_runs_dir = cs._scan_runs_dir
        self._orig_spawn = cs._captions_spawn
        self._orig_proc = cs._captions_proc
        self._orig_procs = dict(cs._CAPTIONS_PROCS)
        self._tmp = tempfile.TemporaryDirectory()
        self.runs_dir = Path(self._tmp.name)
        self.spawn_calls = []
        self.proc = _FakeCaptionsProc()
        cs._CAPTIONS_PROCS.clear()
        cs._scan_runs_dir = lambda: self.runs_dir
        cs._captions_proc = lambda slug: None

        def fake_spawn(slug, url, service, title, asset):
            self.spawn_calls.append((slug, url, service, title, asset))
            return self.proc

        cs._captions_spawn = fake_spawn

    def tearDown(self):
        cs._scan_runs_dir = self._orig_runs_dir
        cs._captions_spawn = self._orig_spawn
        cs._captions_proc = self._orig_proc
        cs._CAPTIONS_PROCS.clear()
        cs._CAPTIONS_PROCS.update(self._orig_procs)
        self._tmp.cleanup()

    def test_disney_normalized_to_disneyplus_202(self):
        status, body = cs._handle_captions_start({
            "slug": ["hamilton"], "url": [DISNEY_URL],
            "service": ["disney"], "title": ["Hamilton"],
            "asset": [ASSET]})
        self.assertEqual(status, 202)
        self.assertTrue(body["ok"])
        self.assertEqual(body["slug"], "hamilton")
        self.assertEqual(body["pid"], 4321)
        self.assertEqual(body["service"], "disneyplus")
        self.assertEqual(body["url"], DISNEY_URL)
        self.assertEqual(self.spawn_calls,
                         [("hamilton", DISNEY_URL, "disneyplus",
                           "Hamilton", ASSET)])

    def test_service_derived_from_url_host(self):
        status, body = cs._handle_captions_start({
            "slug": ["opp"], "url": [PEACOCK_URL]})
        self.assertEqual(status, 202)
        self.assertEqual(body["service"], "peacock")
        status, body = cs._handle_captions_start({
            "slug": ["bear"], "url": [HULU_URL]})
        self.assertEqual(status, 202)
        self.assertEqual(body["service"], "hulu")

    def test_slug_derived_from_cleaned_title(self):
        status, body = cs._handle_captions_start({
            "url": [DISNEY_URL], "title": ["Hamilton | Disney+"]})
        self.assertEqual(status, 202)
        self.assertEqual(body["slug"], "hamilton")
        self.assertEqual(self.spawn_calls[0][3], "Hamilton")

    def test_409_when_proc_stubbed_live(self):
        cs._captions_proc = lambda slug: {"proc": self.proc}
        status, body = cs._handle_captions_start({
            "slug": ["hamilton"], "url": [DISNEY_URL]})
        self.assertEqual(status, 409)
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"],
                         "caption pull already running for slug")
        self.assertEqual(self.spawn_calls, [])

    def test_400_missing_url(self):
        status, body = cs._handle_captions_start({"slug": ["hamilton"]})
        self.assertEqual(status, 400)
        self.assertFalse(body["ok"])
        self.assertEqual(self.spawn_calls, [])

    def test_400_bad_service(self):
        status, body = cs._handle_captions_start({
            "slug": ["hamilton"], "url": [DISNEY_URL],
            "service": ["netflix"]})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "unknown service")
        self.assertEqual(self.spawn_calls, [])

    def test_400_unknown_service_from_url(self):
        status, body = cs._handle_captions_start({
            "slug": ["x"], "url": ["https://example.com/watch/1"]})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "unknown service")

    def test_400_bad_slug(self):
        status, body = cs._handle_captions_start({
            "slug": ["Bad Slug!"], "url": [DISNEY_URL]})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "invalid slug")
        self.assertEqual(self.spawn_calls, [])

    def test_spawn_error_502(self):
        def boom(*args):
            raise RuntimeError("spawn boom")

        cs._captions_spawn = boom
        status, body = cs._handle_captions_start({
            "slug": ["hamilton"], "url": [DISNEY_URL]})
        self.assertEqual(status, 502)
        self.assertFalse(body["ok"])

    def test_router_dispatches_captions(self):
        status, body = cs.handle("captions", {
            "slug": ["hamilton"], "url": [DISNEY_URL]})
        self.assertEqual(status, 202)
        self.assertEqual(body["slug"], "hamilton")


class TestCaptionsState(unittest.TestCase):
    def setUp(self):
        self._orig_runs_dir = cs._scan_runs_dir
        self._orig_proc_fn = cs._captions_proc
        self._orig_procs = dict(cs._CAPTIONS_PROCS)
        self._orig_env = os.environ.get("SCAN_RUNS_DIR")
        self._tmp = tempfile.TemporaryDirectory()
        self.runs_dir = Path(self._tmp.name)
        os.environ["SCAN_RUNS_DIR"] = str(self.runs_dir)
        cs._scan_runs_dir = self._orig_runs_dir
        cs._CAPTIONS_PROCS.clear()

    def tearDown(self):
        cs._scan_runs_dir = self._orig_runs_dir
        cs._captions_proc = self._orig_proc_fn
        cs._CAPTIONS_PROCS.clear()
        cs._CAPTIONS_PROCS.update(self._orig_procs)
        if self._orig_env is None:
            os.environ.pop("SCAN_RUNS_DIR", None)
        else:
            os.environ["SCAN_RUNS_DIR"] = self._orig_env
        self._tmp.cleanup()

    def _write_state(self, slug, data):
        path = self.runs_dir / f"{slug}.captions-state.json"
        path.write_text(
            data if isinstance(data, str) else json.dumps(data),
            encoding="utf-8")
        return path

    def test_state_running_false_when_no_proc(self):
        self._write_state("hamilton", {
            "schema": 1, "slug": "hamilton", "phase": "sweep",
            "cues": 42})
        status, body = cs._handle_captions_state({"slug": ["hamilton"]})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["phase"], "sweep")
        self.assertEqual(body["cues"], 42)
        self.assertFalse(body["running"])
        self.assertIsNone(body["pid"])
        self.assertIsNone(body["returncode"])

    def test_state_running_and_pid_when_live(self):
        self._write_state("hamilton", {"phase": "sweep"})
        cs._CAPTIONS_PROCS["hamilton"] = {
            "proc": _FakeCaptionsProc(pid=777)}
        status, body = cs._handle_captions_state({"slug": ["hamilton"]})
        self.assertEqual(status, 200)
        self.assertTrue(body["running"])
        self.assertEqual(body["pid"], 777)
        self.assertIsNone(body["returncode"])

    def test_state_exited_returncode(self):
        self._write_state("hamilton", {"phase": "done"})
        cs._CAPTIONS_PROCS["hamilton"] = {
            "proc": _FakeCaptionsProc(pid=778, exit_code=3)}
        status, body = cs._handle_captions_state({"slug": ["hamilton"]})
        self.assertEqual(status, 200)
        self.assertFalse(body["running"])
        self.assertEqual(body["pid"], 778)
        self.assertEqual(body["returncode"], 3)

    def test_state_missing_404(self):
        status, body = cs._handle_captions_state({"slug": ["nope"]})
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "no caption state for slug")

    def test_state_corrupt_502(self):
        self._write_state("bad", "{corrupt")
        status, body = cs._handle_captions_state({"slug": ["bad"]})
        self.assertEqual(status, 502)
        self.assertFalse(body["ok"])

    def test_state_invalid_slug_400(self):
        status, body = cs._handle_captions_state({"slug": ["Bad Slug"]})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "invalid slug")


class TestCaptionsFile(unittest.TestCase):
    def setUp(self):
        self._orig_runs_dir = cs._scan_runs_dir
        self._tmp = tempfile.TemporaryDirectory()
        self.runs_dir = Path(self._tmp.name)
        cs._scan_runs_dir = lambda: self.runs_dir

    def tearDown(self):
        cs._scan_runs_dir = self._orig_runs_dir
        self._tmp.cleanup()

    def test_missing_file_404(self):
        code, body, content_type, filename = cs._handle_captions_file(
            {"slug": ["hamilton"], "kind": ["json"]})
        self.assertEqual(code, 404)
        self.assertFalse(body["ok"])
        self.assertIsNone(filename)

    def test_invalid_kind_400(self):
        code, body, _, _ = cs._handle_captions_file(
            {"slug": ["hamilton"], "kind": ["xml"]})
        self.assertEqual(code, 400)
        self.assertEqual(body["error"], "invalid kind")

    def test_invalid_slug_400(self):
        code, body, _, _ = cs._handle_captions_file(
            {"slug": ["Bad Slug"], "kind": ["json"]})
        self.assertEqual(code, 400)
        self.assertEqual(body["error"], "invalid slug")

    def test_serve_bytes_and_content_types(self):
        (self.runs_dir / "hamilton-captions.json").write_bytes(b'{"x": 1}')
        code, body, content_type, filename = cs._handle_captions_file(
            {"slug": ["hamilton"], "kind": ["json"]})
        self.assertEqual(code, 200)
        self.assertEqual(body, b'{"x": 1}')
        self.assertEqual(content_type, "application/json")
        self.assertEqual(filename, "hamilton-captions.json")
        (self.runs_dir / "hamilton.captions.vtt").write_bytes(b"WEBVTT\n")
        code, body, content_type, filename = cs._handle_captions_file(
            {"slug": ["hamilton"], "kind": ["vtt"]})
        self.assertEqual(code, 200)
        self.assertEqual(content_type, "text/vtt")
        self.assertEqual(filename, "hamilton.captions.vtt")


class TestCaptionsStop(unittest.TestCase):
    def setUp(self):
        self._orig_procs = dict(cs._CAPTIONS_PROCS)
        cs._CAPTIONS_PROCS.clear()

    def tearDown(self):
        cs._CAPTIONS_PROCS.clear()
        cs._CAPTIONS_PROCS.update(self._orig_procs)

    def test_stop_live_proc(self):
        proc = _FakeCaptionsProc(pid=4321)
        cs._CAPTIONS_PROCS["hamilton"] = {"proc": proc}
        status, body = cs._handle_captions_stop({"slug": ["hamilton"]})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["stopped"], [4321])
        self.assertTrue(proc.terminated)
        self.assertNotIn("hamilton", cs._CAPTIONS_PROCS)

    def test_stop_no_proc_404(self):
        status, body = cs._handle_captions_stop({"slug": ["hamilton"]})
        self.assertEqual(status, 404)
        self.assertFalse(body["ok"])

    def test_stop_invalid_slug_400(self):
        status, body = cs._handle_captions_stop({"slug": ["Bad Slug"]})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "invalid slug")


class TestCaptionsActive(unittest.TestCase):
    def setUp(self):
        self._orig_runs_dir = cs._scan_runs_dir
        self._orig_proc_fn = cs._captions_proc
        self._orig_procs = dict(cs._CAPTIONS_PROCS)
        self._tmp = tempfile.TemporaryDirectory()
        self.runs_dir = Path(self._tmp.name)
        cs._scan_runs_dir = lambda: self.runs_dir
        cs._captions_proc = self._orig_proc_fn
        cs._CAPTIONS_PROCS.clear()

    def tearDown(self):
        cs._scan_runs_dir = self._orig_runs_dir
        cs._captions_proc = self._orig_proc_fn
        cs._CAPTIONS_PROCS.clear()
        cs._CAPTIONS_PROCS.update(self._orig_procs)
        self._tmp.cleanup()

    def _write_state(self, slug, data, mtime=None):
        path = self.runs_dir / f"{slug}.captions-state.json"
        path.write_text(
            data if isinstance(data, str) else json.dumps(data),
            encoding="utf-8")
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def test_no_files_nulls(self):
        status, body = cs._handle_captions_active({})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertFalse(body["active"])
        self.assertFalse(body["running"])
        self.assertIsNone(body["slug"])
        self.assertIsNone(body["state"])

    def test_done_state_only_not_running(self):
        self._write_state("hamilton", {
            "slug": "hamilton", "phase": "done", "cues": 42})
        status, body = cs._handle_captions_active({})
        self.assertEqual(status, 200)
        self.assertFalse(body["active"])
        self.assertFalse(body["running"])
        self.assertEqual(body["slug"], "hamilton")
        self.assertEqual(body["state"]["phase"], "done")
        self.assertEqual(body["state"]["cues"], 42)
        self.assertFalse(body["state"]["running"])
        self.assertIsNone(body["state"]["pid"])

    def test_fresh_sweep_without_registry_running(self):
        self._write_state("bear", {"slug": "bear", "phase": "sweep"},
                          mtime=time.time())
        status, body = cs._handle_captions_active({})
        self.assertEqual(status, 200)
        self.assertTrue(body["active"])
        self.assertTrue(body["running"])
        self.assertEqual(body["slug"], "bear")
        self.assertEqual(body["state"]["phase"], "sweep")
        self.assertTrue(body["state"]["running"])
        self.assertIsNone(body["state"]["pid"])

    def test_stale_sweep_not_running_but_selected(self):
        now = time.time()
        self._write_state("hamilton", {"slug": "hamilton",
                                        "phase": "done"},
                          mtime=now - 600)
        self._write_state("bear", {"slug": "bear", "phase": "sweep"},
                          mtime=now - 300)
        status, body = cs._handle_captions_active({})
        self.assertEqual(status, 200)
        self.assertFalse(body["active"])
        self.assertFalse(body["running"])
        self.assertEqual(body["slug"], "bear")
        self.assertEqual(body["state"]["phase"], "sweep")
        self.assertFalse(body["state"]["running"])

    def test_live_registry_proc_running_and_pid(self):
        self._write_state("hamilton", {
            "slug": "hamilton", "phase": "sweep",
            "updated_at": "2026-12-31T00:00:00Z"})
        cs._CAPTIONS_PROCS["hamilton"] = {
            "proc": _FakeCaptionsProc(pid=777)}
        status, body = cs._handle_captions_active({})
        self.assertEqual(status, 200)
        self.assertTrue(body["active"])
        self.assertTrue(body["running"])
        self.assertEqual(body["slug"], "hamilton")
        self.assertEqual(body["state"]["phase"], "sweep")
        self.assertTrue(body["state"]["running"])
        self.assertEqual(body["state"]["pid"], 777)

    def test_corrupt_newest_skipped_for_older_valid(self):
        now = time.time()
        self._write_state("older", {"slug": "older", "phase": "done"},
                          mtime=now - 60)
        self._write_state("newest", "{corrupt", mtime=now)
        status, body = cs._handle_captions_active({})
        self.assertEqual(status, 200)
        self.assertEqual(body["slug"], "older")
        self.assertEqual(body["state"]["phase"], "done")
        self.assertFalse(body["running"])
        self.assertFalse(body["active"])

    def test_router_dispatches_captions_active(self):
        self._write_state("hamilton", {"slug": "hamilton",
                                        "phase": "done"})
        status, body = cs.handle("captions-active", {})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["slug"], "hamilton")
        self.assertFalse(body["running"])


if __name__ == "__main__":
    unittest.main()
