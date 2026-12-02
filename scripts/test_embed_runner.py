"""Tests for embed_runner.py against a fake `colab` CLI and a fake API;
stdlib only, no Colab, server or model needed.

python3 -m unittest scripts/test_embed_runner.py -v
"""
import datetime as dt
import fcntl
import hashlib
import io
import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import embed_runner as runner  # noqa: E402

MODEL = "onnx-community/embeddinggemma-300m-ONNX@rev/onnx/model_q4.onnx"
PREFIX = "title: none | text: "
USAGE = "Current balance: {balance} compute units\nUsage rate: {rate}/hr\nActive assignments: 0\n"

# Stands in for `colab` (and `uv` for the local backend). The scenario file
# says what each command answers; every call is appended to the log file.
FAKE_CLI = r'''
import json, os, shutil, sys
from pathlib import Path

scenario = json.loads(Path(os.environ["FAKE_SCENARIO"]).read_text())
log = Path(os.environ["FAKE_LOG"])
vm = Path(os.environ["FAKE_VM"])
argv = sys.argv[1:]
if Path(sys.argv[0]).name == "uv":
    with log.open("a") as f:
        f.write(json.dumps({"cmd": "uv", "args": argv, "workdir": os.environ.get("EMBED_WORKDIR"),
                            "provider": os.environ.get("EMBED_PROVIDER")}) + "\n")
    work = Path(os.environ["EMBED_WORKDIR"])
else:
    while argv and argv[0] in ("--auth", "--config"):
        argv = argv[2:]
    command, rest = argv[0], argv[1:]
    calls = [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []
    seen = sum(1 for c in calls if c["cmd"] == command)
    with log.open("a") as f:
        f.write(json.dumps({"cmd": command, "args": rest, "global": sys.argv[1:5],
                            "assign_retries": os.environ.get("COLAB_CLI_ASSIGN_RETRIES"),
                            "token_leaked": "EMBED_RUNNER_TOKEN" in os.environ}) + "\n")
    def remote(path):
        return vm / path.lstrip("/")
    if command == "usage":
        answers = scenario["usage"]
        print(answers[min(seen, len(answers) - 1)])
        sys.exit(0)
    if command == "sessions":
        print(scenario.get("sessions", "[colab] No active sessions found on server."))
        sys.exit(0)
    if command == "new":
        gpu = rest[rest.index("--gpu") + 1]
        tries = sum(1 for c in calls if c["cmd"] == "new" and gpu in c["args"])
        outcomes = scenario["new"].get(gpu, ["ok"])
        outcome = outcomes[min(tries, len(outcomes) - 1)]
        messages = {"unavailable": "requests.exceptions.HTTPError: 503 Server Error: Service Unavailable",
                    "rejected": "Backend rejected accelerator " + gpu,
                    "login": "google.auth.exceptions.DefaultCredentialsError: No valid default credentials"}
        if outcome != "ok":
            print(messages[outcome], file=sys.stderr)
            sys.exit(1)
        sys.exit(0)
    if command == "stop":
        sys.exit(0)
    if command == "upload":
        local, target = [a for a in rest if not a.startswith("-")][-2:]
        remote(target).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(local, remote(target))
        sys.exit(0)
    if command == "download":
        source, local = [a for a in rest if not a.startswith("-")][-2:]
        shutil.copy(remote(source), local)
        sys.exit(0)
    if command != "exec":
        sys.exit(f"unexpected command {command}")
    if "-f" not in rest:
        code = sys.stdin.read()
        if "pip install" in code and scenario.get("setup") == "fail":
            print("ERROR: sha256sum: WARNING: 1 computed checksum did NOT match")
            print("CalledProcessError: Command 'b'...'' returned non-zero exit status 1.")
        else:
            print("rotaria-ready")
        sys.exit(0)
    work = vm / "content/rotaria"

job = scenario.get("job", "ok")
if job == "stall":
    # What `colab exec --timeout N` prints when the job stays silent N seconds.
    print("TimeoutError: Timeout waiting for execute_reply: no message from the kernel for 600s. "
          "Use --timeout to allow longer silences.", file=sys.stderr)
    sys.exit(1)
if job == "lost":
    print("[colab] Session 'rotaria-embed-x' not found.", file=sys.stderr)
    sys.exit(1)
progress = scenario.get("progress")
if progress:
    import time
    for done in range(1, progress["lines"] + 1):
        print(json.dumps({"done": done, "total": progress["lines"]}), flush=True)
        time.sleep(progress["every"])
if scenario.get("silent"):
    import time
    time.sleep(scenario["silent"])
if job == "fail":
    print(json.dumps({"ok": False, "error": "line 2: text does not match its digest"}))
    print("Traceback (most recent call last):\nSystemExit: 3")
    sys.exit(0)
if job == "traceback":
    print("Traceback (most recent call last):\nFileNotFoundError: in.jsonl")
    sys.exit(0)
rows = [json.loads(l) for l in (work / "in.jsonl").read_text().splitlines() if l.strip()]
canaries = [json.loads(l) for l in (work / "canaries.jsonl").read_text().splitlines() if l.strip()]
unit = [1.0] + [0.0] * 767
with (work / "out.jsonl").open("w") as f:
    for row in rows[: len(rows) - scenario.get("drop", 0)]:
        f.write(json.dumps({"digest": row["digest"], "embedding": unit}) + "\n")
(work / "canaries_out.json").write_text(json.dumps([unit for _ in canaries]))
if not scenario.get("silent"):
    print(json.dumps({"done": len(rows) + len(canaries), "total": len(rows) + len(canaries)}))
print(json.dumps({"ok": True, "count": len(rows), "provider": "CUDAExecutionProvider", "seconds": 0.1}))
'''


def lease(number: int, passages: int = 3) -> dict:
    book = f"00000000-0000-0000-0000-00000000000{number}"
    chunks = [{"digest": hashlib.sha256(f"{number}-{i}".encode()).hexdigest(), "text": f"passage {i}"}
              for i in range(passages)]
    return {"lease_id": f"10000000-0000-0000-0000-00000000000{number}", "book_id": book, "model": MODEL,
            "prefix": PREFIX, "leased_until": "2026-12-02T00:15:00Z", "chunks": chunks,
            "canaries": [{"text": "canary one"}, {"text": "canary two"}]}


class FakeApi:
    """Answers from per-route queues; the last answer of a queue repeats."""

    def __init__(self):
        self.requests = []
        self.answers = {"pending": [(200, {"pending_books": 1, "oldest_minutes": 3})],
                        "leases": [(200, lease(1)), (204, None)],
                        "vectors": [(200, {"updated": 3, "already": 0, "unknown": 0})],
                        "release": [(200, {"complete": True, "remaining": 0, "attempts": 0})],
                        "heartbeat": [(200, {"leased_until": "2026-12-02T00:30:00Z"})],
                        "check-1": [(200, None)], "fail": [(200, None)]}
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def answer(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw_body = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw_body) if raw_body else None
                except ValueError:
                    body = raw_body.decode()
                route = self.path.rstrip("/").split("/")[-1]
                api.requests.append({"method": self.command, "path": self.path, "body": body,
                                     "auth": self.headers.get("Authorization"), "route": route})
                queue = api.answers[route]
                status, data = queue.pop(0) if len(queue) > 1 else queue[0]
                if status == 204:
                    self.send_response(204)
                    self.end_headers()
                    return
                envelope = ({"success": True, "data": data} if status < 400 else
                            {"success": False, "error": {"code": data, "message": "refused"}})
                raw = json.dumps(envelope).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = answer

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def routes(self, method: str = "POST") -> list[str]:
        return [r["route"] for r in self.requests if r["method"] == method]

    def released(self) -> list[dict]:
        return [r["body"] for r in self.requests if r["route"] == "release"]


class RunnerTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="embed-runner-test-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        for name in ("colab", "uv"):
            script = bin_dir / name
            script.write_text(f"#!{sys.executable}\n{FAKE_CLI}")
            script.chmod(0o755)
        (self.tmp / "vm").mkdir()
        self.api = FakeApi()
        self.addCleanup(self.api.server.server_close)
        self.addCleanup(self.api.server.shutdown)
        self.scenario = {"usage": [USAGE.format(balance="100.00", rate="0.00"),
                                   USAGE.format(balance="100.00", rate="1.24")],
                         "new": {}}
        self.env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(self.tmp),
            "ROTARIA_API_URL": self.api.url,
            "EMBED_RUNNER_TOKEN": "secret-runner-token",
            "EMBED_RUNNER_NAME": "Runner_Host.1",
            "EMBED_STATE_DIR": str(self.tmp / "state"),
            "XDG_RUNTIME_DIR": str(self.tmp / "run"),
            "MODEL_DIR": str(self.tmp / "model"),
            "FAKE_SCENARIO": str(self.tmp / "scenario.json"),
            "FAKE_LOG": str(self.tmp / "calls.jsonl"),
            "FAKE_VM": str(self.tmp / "vm"),
        }
        for patched in ("pause",):
            patcher = mock.patch.object(runner, patched)
            self.addCleanup(patcher.stop)
            patcher.start()

    def tick(self) -> tuple[int, str]:
        (self.tmp / "scenario.json").write_text(json.dumps(self.scenario))
        stderr = io.StringIO()
        handler = logging.StreamHandler(stderr)
        runner.LOG.addHandler(handler)
        try:
            with redirect_stderr(io.StringIO()):
                code = runner.main(self.env)
        finally:
            runner.LOG.removeHandler(handler)
        return code, stderr.getvalue()

    def calls(self, command: str | None = None) -> list[dict]:
        log = self.tmp / "calls.jsonl"
        calls = [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []
        return [c for c in calls if command is None or c["cmd"] == command]

    def new_gpus(self) -> list[str]:
        return [c["args"][c["args"].index("--gpu") + 1] for c in self.calls("new")]

    def stopped(self) -> list[str]:
        return [c["args"][c["args"].index("-s") + 1] for c in self.calls("stop")]

    def cooldowns(self) -> dict:
        path = self.tmp / "state/gpu_cooldown.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def cooldown_hours(self, gpu: str) -> float:
        until = dt.datetime.fromisoformat(self.cooldowns()[gpu])
        return (until - dt.datetime.now(dt.timezone.utc)).total_seconds() / 3600


class WatcherAndSettingsTest(RunnerTestCase):
    def test_nothing_pending_ends_the_tick_without_colab(self):
        self.api.answers["pending"] = [(200, {"pending_books": 0, "oldest_minutes": None})]
        code, log = self.tick()
        self.assertEqual(code, 0)
        self.assertIn("0 books pending", log)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.api.requests[0]["auth"], "Bearer secret-runner-token")

    def test_a_second_tick_leaves_while_the_first_holds_the_lock(self):
        lock_path = self.tmp / "run/rotaria-embed-runner.lock"
        lock_path.parent.mkdir()
        with open(lock_path, "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            code, log = self.tick()
        self.assertEqual(code, 0)
        self.assertIn("another tick is running", log)
        self.assertEqual(self.api.requests, [])

    def test_a_missing_setting_exits_2_naming_it_without_secrets(self):
        saved = dict(self.env)
        for name in ("ROTARIA_API_URL", "EMBED_RUNNER_TOKEN"):
            with self.subTest(name):
                self.env = {**saved, name: " "}
                code, log = self.tick()
                self.assertEqual(code, 2)
                self.assertIn(name, log)
                self.assertNotIn("secret-runner-token", log)
        self.env = {**saved, "EMBED_SLICE": "500"}
        self.assertEqual(self.tick()[0], 2)

    def test_the_api_is_retried_on_503(self):
        self.api.answers["pending"] = [(503, "SERVICE_UNAVAILABLE"), (200, {"pending_books": 0})]
        self.assertEqual(self.tick()[0], 0)
        self.assertEqual(self.api.routes("GET"), ["pending", "pending"])

    def test_a_wrong_token_fails_the_tick_with_a_hint(self):
        self.api.answers["pending"] = [(401, "UNAUTHORIZED")]
        code, log = self.tick()
        self.assertEqual(code, 1)
        self.assertIn("EMBED_RUNNER_TOKEN_SHA256", log)
        self.assertEqual(len(self.api.requests), 1, "401 is not retried")


class SessionTest(RunnerTestCase):
    def test_low_balance_starts_no_session_and_takes_no_lease(self):
        self.scenario["usage"] = [USAGE.format(balance="4.20", rate="0.00")]
        code, log = self.tick()
        self.assertEqual(code, 1)
        self.assertIn("balance 4.20", log)
        self.assertEqual(self.calls("new"), [])
        self.assertNotIn("leases", self.api.routes())

    def test_orphans_with_the_runner_prefix_are_stopped_and_others_kept(self):
        self.scenario["sessions"] = (
            "[rotaria-embed-202612010900-t4] https://x | Hardware: T4 | Shape: STANDARD | Variant: GPU\n"
            "[pekerjaan-owner] https://y | Hardware: T4 | Shape: STANDARD | Variant: GPU\n"
            "[?] https://z | Hardware: L4 | Shape: STANDARD | Variant: GPU")
        self.assertEqual(self.tick()[0], 0)
        stopped = self.stopped()
        self.assertEqual(stopped[0], "rotaria-embed-202612010900-t4")
        self.assertNotIn("pekerjaan-owner", stopped)
        self.assertNotIn("?", stopped)

    def test_every_colab_call_carries_auth_and_config_and_no_runner_token(self):
        self.env["COLAB_AUTH"] = "adc"
        self.env["COLAB_CONFIG"] = str(self.tmp / "sessions.json")
        self.tick()
        for call in self.calls():
            self.assertEqual(call["global"], ["--auth", "adc", "--config", str(self.tmp / "sessions.json")])
            self.assertFalse(call["token_leaked"])

    def test_setup_failure_stops_the_session_without_a_lease(self):
        self.scenario["setup"] = "fail"
        code, log = self.tick()
        self.assertEqual(code, 1)
        self.assertIn("setup failed", log)
        self.assertEqual(len(self.stopped()), 1)
        self.assertNotIn("leases", self.api.routes())


class GpuChoiceTest(RunnerTestCase):
    def test_unavailable_gpus_fall_through_to_the_next_with_a_6_hour_cooldown(self):
        self.scenario["new"] = {"A100": ["unavailable"], "L4": ["unavailable"]}
        self.assertEqual(self.tick()[0], 0)
        attempts = runner.ASSIGN_ATTEMPTS
        self.assertEqual(self.new_gpus(), ["A100"] * attempts + ["L4"] * attempts + ["T4"])
        self.assertTrue(all(c["assign_retries"] == "0" for c in self.calls("new")))
        self.assertAlmostEqual(self.cooldown_hours("A100"), 6, delta=0.1)
        self.assertAlmostEqual(self.cooldown_hours("L4"), 6, delta=0.1)
        self.assertNotIn("T4", self.cooldowns())
        self.assertTrue(self.api.requests[1]["body"]["runner"].endswith("-t4"))

    def test_a_retry_that_gets_the_gpu_earns_no_cooldown(self):
        self.env["COLAB_GPUS"] = "T4"
        self.scenario["new"] = {"T4": ["unavailable", "ok"]}
        self.assertEqual(self.tick()[0], 0)
        self.assertEqual(self.new_gpus(), ["T4", "T4"])
        self.assertEqual(self.cooldowns(), {})

    def test_a_gpu_in_cooldown_is_skipped_and_an_expired_one_tried_again(self):
        now = dt.datetime.now(dt.timezone.utc)
        state = self.tmp / "state"
        state.mkdir()
        (state / "gpu_cooldown.json").write_text(json.dumps(
            {"A100": (now + dt.timedelta(hours=2)).isoformat(), "L4": (now - dt.timedelta(minutes=1)).isoformat()}))
        self.assertEqual(self.tick()[0], 0)
        self.assertEqual(self.new_gpus(), ["L4"])

    def test_empty_settings_from_the_env_file_take_their_defaults(self):
        for name in ("COLAB_GPUS", "EMBED_BACKEND", "COLAB_AUTH", "EMBED_SLICE", "EMBED_TICK_BUDGET_MIN"):
            self.env[name] = ""
        self.api.answers["leases"] = [(204, None)]
        self.assertEqual(self.tick()[0], 0)
        self.assertEqual(self.new_gpus(), ["A100"])
        self.assertEqual(self.calls()[0]["global"][:2], ["--auth", "adc"])

    def test_a_rejected_accelerator_cools_down_for_7_days(self):
        self.scenario["new"] = {"A100": ["rejected"]}
        self.assertEqual(self.tick()[0], 0)
        self.assertEqual(self.new_gpus(), ["A100", "L4"])
        self.assertAlmostEqual(self.cooldown_hours("A100"), 24 * 7, delta=0.1)

    def test_no_gpu_at_all_takes_no_lease(self):
        self.scenario["new"] = {gpu: ["unavailable"] for gpu in ("A100", "L4", "T4")}
        code, log = self.tick()
        self.assertEqual(code, 1)
        self.assertIn("no gpu available", log)
        self.assertNotIn("leases", self.api.routes())

    def test_a_login_failure_stops_before_any_other_gpu(self):
        self.scenario["new"] = {"A100": ["login"]}
        code, _ = self.tick()
        self.assertEqual(code, 1)
        self.assertEqual(self.new_gpus(), ["A100"])
        self.assertEqual(self.cooldowns(), {})
        self.assertNotIn("leases", self.api.routes())

    def test_a_gpu_the_balance_cannot_carry_10_minutes_is_stopped_for_the_next(self):
        # 5.10 units over a 5-unit floor at 1.24/h is under 5 minutes; T4 at 0.20/h is 30.
        self.scenario["usage"] = [USAGE.format(balance="5.10", rate="0.00"),
                                  USAGE.format(balance="5.10", rate="1.24"),
                                  USAGE.format(balance="5.10", rate="0.20")]
        self.env["COLAB_GPUS"] = "L4,T4"
        self.assertEqual(self.tick()[0], 0)
        self.assertEqual(self.new_gpus(), ["L4", "T4"])
        self.assertTrue(self.stopped()[0].endswith("-l4"))

    def test_a_broken_cooldown_file_counts_as_empty(self):
        state = self.tmp / "state"
        state.mkdir()
        for broken in ("{not json", '["A100"]', '{"A100": "yesterday"}'):
            with self.subTest(broken):
                (state / "gpu_cooldown.json").write_text(broken)
                (self.tmp / "calls.jsonl").unlink(missing_ok=True)
                self.api.answers["leases"] = [(204, None)]
                self.assertEqual(self.tick()[0], 0)
                self.assertEqual(self.new_gpus(), ["A100"])


class SliceTest(RunnerTestCase):
    def test_two_slices_lease_import_and_release_twice_then_stop(self):
        self.api.answers["leases"] = [(200, lease(1)), (200, lease(2)), (204, None)]
        code, log = self.tick()
        self.assertEqual(code, 0, log)
        self.assertEqual(self.api.routes(), ["leases", "vectors", "release"] * 2 + ["leases"])
        self.assertEqual(self.api.released(), [{}, {}])
        imports = [r["body"] for r in self.api.requests if r["route"] == "vectors"]
        self.assertEqual([len(b["vectors"]) for b in imports], [3, 3])
        self.assertTrue(all(len(b["canaries"]) == 2 and b["model"] == MODEL for b in imports))
        self.assertEqual(self.api.requests[1]["body"], {"runner": "runner-host-1-a100", "max_chunks": 200})
        execs = [c for c in self.calls("exec") if "-f" in c["args"]]
        self.assertEqual(len(execs), 2)
        self.assertIn("EMBED_PROVIDER=cuda", execs[0]["args"])
        self.assertIn(f"EMBED_PREFIX={PREFIX}", execs[0]["args"])
        self.assertEqual(self.calls()[-1]["cmd"], "stop")

    def test_a_failed_job_releases_with_its_error_and_stops_the_session(self):
        for job, expected in (("fail", "job failed: line 2"), ("traceback", "job gave no result")):
            with self.subTest(job):
                (self.tmp / "calls.jsonl").unlink(missing_ok=True)
                self.api.requests.clear()
                self.api.answers["leases"] = [(200, lease(1)), (204, None)]
                self.scenario["job"] = job
                code, _ = self.tick()
                self.assertEqual(code, 1)
                released = self.api.released()
                self.assertEqual(len(released), 1)
                self.assertTrue(released[0]["error"].startswith(expected), released[0])
                self.assertNotIn("passage", released[0]["error"], "no book text in the error")
                self.assertEqual(self.api.routes().count("leases"), 1)
                self.assertEqual(self.calls()[-1]["cmd"], "stop")

    def test_a_short_output_is_released_with_an_error_and_the_tick_goes_on(self):
        self.scenario["drop"] = 1
        self.api.answers["leases"] = [(200, lease(1)), (204, None)]
        code, _ = self.tick()
        self.assertEqual(code, 1)
        self.assertIn("2 vectors for 3 leased digests", self.api.released()[0]["error"])
        self.assertNotIn("vectors", self.api.routes())
        self.assertEqual(self.api.routes().count("leases"), 2, "the next slice is tried")

    def test_refused_vectors_cool_the_gpu_down_for_7_days_and_end_the_tick(self):
        for code_name in ("CANARY_MISMATCH", "SPOT_CHECK_MISMATCH"):
            with self.subTest(code_name):
                (self.tmp / "state/gpu_cooldown.json").unlink(missing_ok=True)
                self.api.requests.clear()
                self.api.answers["leases"] = [(200, lease(1)), (200, lease(2))]
                self.api.answers["vectors"] = [(422, code_name)]
                code, _ = self.tick()
                self.assertEqual(code, 1)
                self.assertIn(code_name, self.api.released()[0]["error"])
                self.assertEqual(self.api.routes().count("leases"), 1, "no slice after a refusal")
                self.assertAlmostEqual(self.cooldown_hours("A100"), 24 * 7, delta=0.1)

    def test_a_release_503_is_retried(self):
        self.api.answers["release"] = [(503, "SERVICE_UNAVAILABLE"),
                                       (200, {"complete": True, "remaining": 0, "attempts": 0})]
        self.assertEqual(self.tick()[0], 0)
        self.assertEqual(self.api.routes().count("release"), 2)

    def test_the_local_backend_runs_the_job_with_uv_on_the_cpu(self):
        (self.tmp / "model/onnx").mkdir(parents=True)
        (self.tmp / "model/onnx/model.onnx").write_text("")
        self.env["EMBED_BACKEND"] = "local"
        code, log = self.tick()
        self.assertEqual(code, 0, log)
        jobs = self.calls("uv")
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["provider"], "cpu")
        self.assertEqual(self.calls("new"), [])
        self.assertEqual(self.api.requests[1]["body"]["runner"], "runner-host-1-cpu")
        self.assertEqual(self.api.routes(), ["leases", "vectors", "release", "leases"])


class HeartbeatTest(RunnerTestCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(runner, "HEARTBEAT_SECONDS", 0.1)
        self.addCleanup(patcher.stop)
        patcher.start()

    def heartbeats(self) -> list[dict]:
        return [r["body"] for r in self.api.requests if r["route"] == "heartbeat"]

    def test_a_job_that_makes_progress_keeps_its_lease(self):
        self.scenario["progress"] = {"lines": 10, "every": 0.05}
        code, log = self.tick()
        self.assertEqual(code, 0, log)
        beats = self.heartbeats()
        self.assertGreaterEqual(len(beats), 2, log)
        done = [b["done"] for b in beats]
        self.assertEqual(done, sorted(set(done)), "only new progress is sent")
        heartbeat_path = next(r["path"] for r in self.api.requests if r["route"] == "heartbeat")
        self.assertIn("/leases/10000000-0000-0000-0000-000000000001/heartbeat", heartbeat_path)

    def test_a_silent_job_sends_no_heartbeat(self):
        self.scenario["silent"] = 0.6
        code, log = self.tick()
        self.assertEqual(code, 0, log)
        self.assertEqual(self.heartbeats(), [])

    def test_a_lost_lease_stops_the_job_and_imports_nothing(self):
        self.scenario["progress"] = {"lines": 200, "every": 0.05}
        self.api.answers["heartbeat"] = [(409, "CONFLICT")]
        started = time.monotonic()
        code, log = self.tick()
        self.assertLess(time.monotonic() - started, 8, "the job was killed, not waited for")
        self.assertEqual(code, 1)
        self.assertIn("lost", log)
        self.assertNotIn("vectors", self.api.routes())
        self.assertEqual(self.api.released(), [{"error": "lease lost"}])
        self.assertEqual(self.calls()[-1]["cmd"], "stop")

    def test_a_lost_lease_taken_again_needs_no_release(self):
        self.scenario["progress"] = {"lines": 200, "every": 0.05}
        self.api.answers["heartbeat"] = [(409, "CONFLICT")]
        self.api.answers["release"] = [(404, "NOT_FOUND")]
        code, log = self.tick()
        self.assertEqual(code, 1)
        self.assertIn("nothing to release", log)
        self.assertEqual(self.api.routes().count("leases"), 2, "the tick goes on to the next slice")


class StallTest(RunnerTestCase):
    def test_a_stalled_job_releases_with_stalled_and_stops_the_session(self):
        self.scenario["job"] = "stall"
        code, log = self.tick()
        self.assertEqual(code, 1)
        self.assertTrue(self.api.released()[0]["error"].startswith("stalled"), self.api.released())
        job = next(c for c in self.calls("exec") if "-f" in c["args"])
        self.assertEqual(job["args"][job["args"].index("--timeout") + 1], str(runner.STALL_SECONDS))
        self.assertEqual(self.api.routes().count("leases"), 1, "no retry inside the tick")
        self.assertEqual(self.calls()[-1]["cmd"], "stop")

    def test_a_lost_session_releases_with_session_lost_and_ends_the_tick(self):
        self.scenario["job"] = "lost"
        code, _ = self.tick()
        self.assertEqual(code, 1)
        self.assertTrue(self.api.released()[0]["error"].startswith("session lost"), self.api.released())
        self.assertEqual(self.api.routes().count("leases"), 1)
        self.assertEqual(self.calls()[-1]["cmd"], "stop")

    def test_a_missing_file_is_not_a_lost_session(self):
        failure = runner.colab_failure("download", 1, "FileNotFoundError: File or directory not found: x")
        self.assertTrue(str(failure).startswith("colab download exit 1"), failure)


class DeadManTest(RunnerTestCase):
    def setUp(self):
        super().setUp()
        self.env["EMBED_RUNNER_HEARTBEAT_URL"] = self.api.url + "/ping/check-1/"

    def pings(self) -> list[dict]:
        return [r for r in self.api.requests if r["path"].startswith("/ping/")]

    def test_a_tick_with_nothing_pending_pings_the_check(self):
        self.api.answers["pending"] = [(200, {"pending_books": 0})]
        self.assertEqual(self.tick()[0], 0)
        self.assertEqual([(p["method"], p["path"]) for p in self.pings()], [("GET", "/ping/check-1")])

    def test_a_tick_that_embedded_pings_the_check(self):
        self.assertEqual(self.tick()[0], 0)
        self.assertEqual([p["path"] for p in self.pings()], ["/ping/check-1"])

    def test_a_low_balance_reports_failure_with_a_reason(self):
        self.scenario["usage"] = [USAGE.format(balance="4.20", rate="0.00")]
        self.assertEqual(self.tick()[0], 1)
        [ping] = self.pings()
        self.assertEqual((ping["method"], ping["path"]), ("POST", "/ping/check-1/fail"))
        self.assertIn("balance 4.20", ping["body"])
        self.assertNotIn("secret-runner-token", ping["body"])

    def test_a_failed_slice_reports_failure_without_book_text(self):
        self.scenario["job"] = "fail"
        self.assertEqual(self.tick()[0], 1)
        [ping] = self.pings()
        self.assertTrue(ping["path"].endswith("/fail"))
        self.assertNotIn("passage", ping["body"])
        self.assertNotIn("\n", ping["body"])

    def test_an_unreachable_check_leaves_the_exit_code_alone(self):
        self.api.answers["pending"] = [(200, {"pending_books": 0})]
        self.env["EMBED_RUNNER_HEARTBEAT_URL"] = "http://127.0.0.1:9/ping"
        code, log = self.tick()
        self.assertEqual(code, 0)
        self.assertIn("dead-man ping failed", log)
        self.assertNotIn("127.0.0.1:9", log)

    def test_a_tick_that_finds_the_lock_held_does_not_ping(self):
        lock_path = self.tmp / "run/rotaria-embed-runner.lock"
        lock_path.parent.mkdir()
        with open(lock_path, "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.tick()[0], 0)
        self.assertEqual(self.pings(), [])


class KilledRunnerTest(RunnerTestCase):
    def test_a_runner_killed_mid_job_leaves_the_book_for_the_next_tick(self):
        self.scenario["progress"] = {"lines": 600, "every": 0.05}
        (self.tmp / "scenario.json").write_text(json.dumps(self.scenario))
        proc = subprocess.Popen([sys.executable, str(Path(runner.__file__))], env=self.env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(lambda: proc.poll() is None and os.killpg(proc.pid, signal.SIGKILL))
        deadline = time.monotonic() + 30
        while not any("-f" in c["args"] for c in self.calls("exec")):
            self.assertLess(time.monotonic(), deadline, "the job never started")
            time.sleep(0.1)
        # The host dies: the runner and its colab child go at once, nothing unwinds.
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)
        self.assertEqual(self.api.released(), [], "a killed runner releases nothing")
        orphan = self.calls("new")[0]["args"][1]

        # Once the lease runs out the server hands the same book to the next tick.
        del self.scenario["progress"]
        self.scenario["sessions"] = f"[{orphan}] https://x | Hardware: A100 | Shape: STANDARD | Variant: GPU"
        self.api.answers["leases"] = [(200, lease(1)), (204, None)]
        code, log = self.tick()
        self.assertEqual(code, 0, log)
        leased = [r for r in self.api.requests if r["route"] == "leases"]
        self.assertEqual(len(leased), 3)
        self.assertEqual(self.api.released(), [{}])
        self.assertIn(orphan, self.stopped(), "the dead tick's session is stopped")


class JobResultTest(unittest.TestCase):
    def test_the_last_ok_line_wins_over_a_traceback_after_it(self):
        ok = runner.job_result(['{"done": 1, "total": 1}', '{"ok": true, "count": 1}'])
        self.assertEqual(ok["count"], 1)
        with self.assertRaisesRegex(runner.BackendError, "job failed: bad"):
            runner.job_result(['{"ok": false, "error": "bad"}', "Traceback", "SystemExit: 3"])
        with self.assertRaisesRegex(runner.BackendError, "no result"):
            runner.job_result(['{"done": 1, "total": 2}', "Traceback", "KeyError"])


if __name__ == "__main__":
    unittest.main()
