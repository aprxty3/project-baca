#!/usr/bin/env python3
"""Embedding runner: one tick leases waiting passages from the server,
embeds them on a Colab GPU (or this host's CPU), and imports the vectors
(ADR-52). A systemd timer starts one tick every 10 minutes.

usage: python3 scripts/embed_runner.py
Settings come from the environment; scripts/embed-runner.env.example lists
them. Standard library only, so the host needs no virtualenv.

The runner holds no database credential and never sends the runner token
to Colab: only the passages of a lease and the canary texts leave the host.

Exit codes: 0 nothing waits, another tick runs, or every slice went in;
1 the tick failed (balance, no GPU, a job, an import, the API); 2 a setting
is missing or not valid.
"""
import datetime as dt
import fcntl
import json
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
API_PREFIX = "/api/v1/internal/embedding"
SESSION_PREFIX = "rotaria-embed-"
REMOTE_DIR = "/content/rotaria"
REMOTE_MODEL_DIR = "/content/model"
READY = "rotaria-ready"

HTTP_TIMEOUT_S = 60
HTTP_ATTEMPTS = 4
RETRY_DELAY_S = 10
RETRY_AFTER_CAP_S = 60
RETRYABLE_HTTP = {429, 500, 502, 503, 504}
# `colab new` 503s now and then even for a T4 the account can have.
ASSIGN_ATTEMPTS = 3
ASSIGN_RETRY_DELAY_S = 30
ASSIGN_TIMEOUT_S = 120
SETUP_TIMEOUT_S = 900
# A job silent this long is stalled: well inside the 15-minute lease.
STALL_SECONDS = 600
# Heartbeats only follow progress, so a silent job lets its lease run out.
HEARTBEAT_SECONDS = 60
HEARTBEAT_JOIN_S = 5
COLAB_CMD_TIMEOUT_S = 300
COOLDOWN_UNAVAILABLE = dt.timedelta(hours=6)
COOLDOWN_REJECTED = dt.timedelta(days=7)
MIN_BUDGET_MIN = 10
PING_TIMEOUT_S = 10
IMPORT_MAX = 200
MISMATCH_CODES = {"CANARY_MISMATCH", "SPOT_CHECK_MISMATCH"}
SECRET_NAMES = {"EMBED_RUNNER_TOKEN", "CF_ACCESS_CLIENT_ID", "CF_ACCESS_CLIENT_SECRET"}
EXIT_OK, EXIT_FAILED, EXIT_SETTING = 0, 1, 2

LOG = logging.getLogger("embed_runner")


def pause(seconds: float) -> None:
    time.sleep(seconds)


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class SettingError(Exception):
    def __init__(self, name: str):
        super().__init__(f"{name} is not set or not valid")
        self.name = name


class TickFailed(Exception):
    """Ends the tick with exit 1."""


class BackendError(TickFailed):
    """The Colab session or the local job broke: no further slice this tick."""


class SliceError(Exception):
    """One slice failed for its own reason; the next slice may still go."""


class LeaseLost(SliceError):
    """The server took the lease back: the slice is another tick's now."""


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code = status, code


class Config:
    def __init__(self, env: dict):
        def need(name: str) -> str:
            value = env.get(name, "").strip()
            if not value:
                raise SettingError(name)
            return value

        def number(name: str, default: float) -> float:
            raw = env.get(name, "").strip()
            try:
                value = float(raw) if raw else default
            except ValueError:
                raise SettingError(name) from None
            if value <= 0:
                raise SettingError(name)
            return value

        home = Path(env.get("HOME") or Path.home())
        self.env = env
        self.api_url = need("ROTARIA_API_URL").rstrip("/")
        self.token = need("EMBED_RUNNER_TOKEN")
        self.cf_id = env.get("CF_ACCESS_CLIENT_ID", "").strip()
        self.cf_secret = env.get("CF_ACCESS_CLIENT_SECRET", "").strip()
        self.backend = env.get("EMBED_BACKEND", "").strip() or "colab"
        if self.backend not in ("colab", "local"):
            raise SettingError("EMBED_BACKEND")
        self.gpus = [g.strip().upper() for g in (env.get("COLAB_GPUS") or "A100,L4,T4").split(",") if g.strip()]
        if not self.gpus:
            raise SettingError("COLAB_GPUS")
        state_home = env.get("XDG_STATE_HOME") or str(home / ".local/state")
        self.state_dir = Path(env.get("EMBED_STATE_DIR") or Path(state_home) / "rotaria-embed-runner")
        self.colab_auth = env.get("COLAB_AUTH", "").strip() or "adc"
        self.colab_config = env.get("COLAB_CONFIG", "").strip() or str(home / ".config/colab-cli/sessions.json")
        self.min_units = number("EMBED_MIN_COMPUTE_UNITS", 5)
        self.slice = int(number("EMBED_SLICE", 200))
        if self.slice > IMPORT_MAX:
            raise SettingError("EMBED_SLICE")
        self.budget_min = number("EMBED_TICK_BUDGET_MIN", 45)
        name = env.get("EMBED_RUNNER_NAME", "").strip() or socket.gethostname()
        # The server takes 1-64 characters of a-z, 0-9 and -; the GPU is appended.
        self.name = re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-")[:56] or "runner"
        self.model_dir = Path(env.get("MODEL_DIR") or home / ".cache/rotaria/model")
        runtime = env.get("XDG_RUNTIME_DIR") or "/run/lock"
        self.lock_path = Path(runtime) / "rotaria-embed-runner.lock"
        self.heartbeat_url = env.get("EMBED_RUNNER_HEARTBEAT_URL", "").strip().rstrip("/")

    def child_env(self, extra: dict | None = None) -> dict:
        """Environment for colab and the local job, without the runner's secrets."""
        clean = {k: v for k, v in self.env.items() if k not in SECRET_NAMES}
        return {**clean, **(extra or {})}


class Api:
    def __init__(self, cfg: Config):
        self.base = cfg.api_url + API_PREFIX
        self.headers = {
            "Authorization": f"Bearer {cfg.token}",
            "Content-Type": "application/json",
            "User-Agent": "rotaria-embed-runner",
        }
        if cfg.cf_id and cfg.cf_secret:
            self.headers["CF-Access-Client-Id"] = cfg.cf_id
            self.headers["CF-Access-Client-Secret"] = cfg.cf_secret

    def call(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict | None]:
        """Returns the status and the envelope's `data`; retries 429, 5xx and
        network failures, raises ApiError for anything else."""
        data = None if body is None else json.dumps(body).encode("utf-8")
        for attempt in range(1, HTTP_ATTEMPTS + 1):
            request = urllib.request.Request(self.base + path, data=data, method=method, headers=self.headers)
            retry_after = None
            try:
                with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_S) as response:
                    raw = response.read()
                    return response.status, (json.loads(raw).get("data") if raw else None)
            except urllib.error.HTTPError as error:
                failure = api_error(method, path, error)
                if error.code not in RETRYABLE_HTTP:
                    raise failure from None
                retry_after = error.headers.get("Retry-After") if error.headers else None
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                failure = ApiError(0, "", f"{method} {path}: server unreachable")
            if attempt == HTTP_ATTEMPTS:
                raise failure
            delay = RETRY_DELAY_S
            if retry_after:
                try:
                    delay = min(RETRY_AFTER_CAP_S, max(0.0, float(retry_after)))
                except ValueError:
                    pass
            LOG.warning("%s (attempt %d/%d), retrying in %ss", failure, attempt, HTTP_ATTEMPTS, delay)
            pause(delay)
        raise AssertionError("unreachable")


def api_error(method: str, path: str, error: urllib.error.HTTPError) -> ApiError:
    code, message = "", ""
    try:
        payload = json.loads(error.read() or b"{}").get("error") or {}
        code, message = payload.get("code", ""), payload.get("message", "")
    except (ValueError, AttributeError, OSError):
        pass
    hint = " (runner token does not match EMBED_RUNNER_TOKEN_SHA256 on the server)" if error.code == 401 else ""
    return ApiError(error.code, code, f"{method} {path}: HTTP {error.code} {code} {message}{hint}".strip())


def acquire_lock(path: Path):
    """An open, locked file, or None when another tick holds it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle


def job_result(lines: list[str]) -> dict:
    """The last `{"ok": ...}` line of the job's output. `colab exec` exits 0
    even when the job fails, and a failed job's traceback follows its line."""
    for line in reversed(lines):
        try:
            result = json.loads(line)
        except ValueError:
            continue
        if isinstance(result, dict) and "ok" in result:
            if result["ok"] is not True:
                raise BackendError(f"job failed: {str(result.get('error', 'no error given'))[:200]}")
            return result
    raise BackendError("job gave no result line")


class Heartbeat:
    """Extends a lease every HEARTBEAT_SECONDS while the job prints a new
    `{"done": n}`, and kills the job once the server answers 409."""

    def __init__(self, api: "Api", lease_id: str):
        self.api, self.lease_id = api, lease_id
        self.done = self.sent = None
        self.lost = False
        self.proc = None
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.loop, daemon=True)

    def start(self, proc: subprocess.Popen) -> None:
        self.proc = proc
        self.thread.start()

    def stop(self) -> None:
        self.stopped.set()
        if self.thread.is_alive():
            self.thread.join(timeout=HEARTBEAT_JOIN_S)

    def line(self, line: str) -> None:
        try:
            progress = json.loads(line)
        except ValueError:
            return
        if isinstance(progress, dict) and isinstance(progress.get("done"), int):
            self.done = progress["done"]

    def loop(self) -> None:
        while not self.stopped.wait(HEARTBEAT_SECONDS):
            done = self.done
            if done is None or done == self.sent:
                continue
            try:
                self.api.call("POST", f"/leases/{self.lease_id}/heartbeat", {"done": done})
                self.sent = done
                LOG.info("lease %s heartbeat done=%d", self.lease_id, done)
            except ApiError as error:
                if error.status == 409:
                    LOG.error("lease %s lost, stopping the job", self.lease_id)
                    self.lost = True
                    self.proc.kill()
                    return
                LOG.warning("heartbeat failed: %s", error)


def stream(cmd: list[str], env: dict, timeout: float, stdin: str | None = None,
           beat: Heartbeat | None = None) -> tuple[int, list[str]]:
    """Runs cmd and reads its output line by line; kills it after timeout.
    With `beat`, the job's progress keeps its lease alive."""
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
    killed = threading.Event()

    def kill() -> None:
        killed.set()
        proc.kill()

    timer = threading.Timer(timeout, kill)
    timer.start()
    if beat:
        beat.start(proc)
    lines = []
    try:
        if stdin is not None:
            proc.stdin.write(stdin)
            proc.stdin.close()
        for line in proc.stdout:
            line = line.strip()
            if line:
                lines.append(line)
                LOG.debug("%s", line[:200])
                if beat:
                    beat.line(line)
        code = proc.wait()
    finally:
        timer.cancel()
        if beat:
            beat.stop()
    if beat and beat.lost:
        raise LeaseLost("lease lost")
    if killed.is_set():
        raise subprocess.TimeoutExpired(cmd, timeout)
    return code, lines


def write_inputs(workdir: Path, lease: dict) -> None:
    with open(workdir / "in.jsonl", "w", encoding="utf-8") as target:
        for chunk in lease["chunks"]:
            target.write(json.dumps({"digest": chunk["digest"], "text": chunk["text"]}) + "\n")
    with open(workdir / "canaries.jsonl", "w", encoding="utf-8") as target:
        for canary in lease["canaries"]:
            target.write(json.dumps({"text": canary["text"]}) + "\n")


def read_outputs(workdir: Path, lease: dict) -> tuple[list[dict], list[list[float]]]:
    """The job's vectors, refused unless there is one per leased digest."""
    try:
        with open(workdir / "out.jsonl", encoding="utf-8") as source:
            vectors = [json.loads(line) for line in source if line.strip()]
        with open(workdir / "canaries_out.json", encoding="utf-8") as source:
            canaries = json.load(source)
    except (OSError, ValueError) as error:
        raise SliceError(f"job output unreadable: {type(error).__name__}") from None
    leased = [chunk["digest"] for chunk in lease["chunks"]]
    if len(vectors) != len(leased) or {v.get("digest") for v in vectors} != set(leased):
        raise SliceError(f"job output has {len(vectors)} vectors for {len(leased)} leased digests")
    if len(canaries) != len(lease["canaries"]):
        raise SliceError("job output lacks the canary vectors")
    return vectors, canaries


class Cooldowns:
    """Per GPU, when it may be tried again; a missing or broken file is empty."""

    def __init__(self, state_dir: Path):
        self.path = state_dir / "gpu_cooldown.json"
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            self.until = {gpu: dt.datetime.fromisoformat(at) for gpu, at in raw.items()}
        except FileNotFoundError:
            self.until = {}
        except (OSError, ValueError, AttributeError, TypeError):
            LOG.warning("gpu cooldown file unreadable, starting empty")
            self.until = {}

    def active(self, gpu: str) -> dt.datetime | None:
        until = self.until.get(gpu)
        return until if until and until > utcnow() else None

    def start(self, gpu: str, length: dt.timedelta) -> None:
        self.until[gpu] = utcnow() + length
        LOG.warning("gpu=%s cooldown until %s", gpu, self.until[gpu].isoformat(timespec="minutes"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        partial = self.path.with_suffix(".partial")
        partial.write_text(json.dumps({g: at.isoformat() for g, at in self.until.items()}), encoding="utf-8")
        os.replace(partial, self.path)


class ColabError(BackendError):
    def __init__(self, message: str, output: str = "", timed_out: bool = False):
        super().__init__(message)
        self.output, self.timed_out = output, timed_out


def colab_failure(command: str, status: int, output: str) -> ColabError:
    """A failed colab call, named for how the runner treats it: `stalled`
    when the job printed nothing for STALL_SECONDS, `session lost` when the
    VM was reclaimed or the session vanished."""
    last = output.strip().splitlines()[-1][:200] if output.strip() else ""
    if "no message from the kernel" in output:
        reason = "stalled"
    elif re.search(r"Session '[^']*' not found", output) or "Connection was lost" in output:
        reason = "session lost"
    else:
        reason = f"colab {command} exit {status}"
    return ColabError(f"{reason}: {last}" if last else reason, output)


class Colab:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    def cmd(self, *args: str) -> list[str]:
        return ["colab", "--auth", self.cfg.colab_auth, "--config", self.cfg.colab_config, *args]

    def run(self, *args: str, timeout: float = COLAB_CMD_TIMEOUT_S, env: dict | None = None) -> str:
        try:
            done = subprocess.run(self.cmd(*args), capture_output=True, text=True, timeout=timeout,
                                  env=self.cfg.child_env(env), stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            raise ColabError(f"colab {args[0]} timed out after {timeout:.0f}s", timed_out=True) from None
        if done.returncode:
            raise colab_failure(args[0], done.returncode, done.stdout + done.stderr)
        return done.stdout

    def execute(self, session: str, timeout: float, *args: str, code: str | None = None,
                beat: Heartbeat | None = None) -> list[str]:
        silence = str(int(min(timeout, STALL_SECONDS)))
        try:
            status, lines = stream(self.cmd("exec", "-s", session, "--timeout", silence, *args),
                                   self.cfg.child_env(), timeout, stdin=code, beat=beat)
        except subprocess.TimeoutExpired:
            raise ColabError(f"colab exec timed out after {timeout:.0f}s", timed_out=True) from None
        if status:
            raise colab_failure("exec", status, "\n".join(lines[-5:]))
        return lines

    def usage(self) -> tuple[float, float]:
        """Balance in compute units and the hourly usage rate."""
        text = self.run("usage")
        balance = re.search(r"Current balance:\s*([\d.]+)", text)
        rate = re.search(r"Usage rate:\s*([\d.]+)", text)
        if not balance or not rate:
            raise TickFailed("colab usage printed no balance")
        return float(balance.group(1)), float(rate.group(1))

    def stop_orphans(self) -> None:
        """Stops sessions an earlier tick left; other sessions of the account stay."""
        for name in re.findall(r"^\[([^\]]+)\]", self.run("sessions"), flags=re.MULTILINE):
            if name.startswith(SESSION_PREFIX):
                LOG.warning("stopping orphan session %s", name)
                self.stop(name)

    def stop(self, session: str) -> None:
        try:
            self.run("stop", "-s", session)
            LOG.info("session %s stopped", session)
        except BackendError as error:
            LOG.error("session %s not stopped: %s", session, error)

    def assign(self, session: str, gpu: str) -> dt.timedelta | None:
        """None once the session runs, else the cooldown the GPU earns."""
        for attempt in range(1, ASSIGN_ATTEMPTS + 1):
            try:
                self.run("new", "-s", session, "--gpu", gpu, timeout=ASSIGN_TIMEOUT_S,
                         env={"COLAB_CLI_ASSIGN_RETRIES": "0"})
                return None
            except ColabError as error:
                if error.timed_out:
                    self.stop(session)
                elif "Backend rejected accelerator" in error.output:
                    LOG.warning("gpu=%s rejected by the backend", gpu)
                    return COOLDOWN_REJECTED
                elif "Service Unavailable" not in error.output and "ReadTimeout" not in error.output:
                    raise TickFailed(f"colab new --gpu {gpu}: {error}") from None
                LOG.warning("gpu=%s unavailable (attempt %d/%d)", gpu, attempt, ASSIGN_ATTEMPTS)
            if attempt < ASSIGN_ATTEMPTS:
                pause(ASSIGN_RETRY_DELAY_S)
        return COOLDOWN_UNAVAILABLE

    def open_session(self, cooldowns: Cooldowns) -> tuple[str, str, float]:
        """A running session in the first GPU of COLAB_GPUS that is free and
        affordable, with the tick budget in minutes."""
        for gpu in self.cfg.gpus:
            until = cooldowns.active(gpu)
            if until:
                LOG.info("gpu=%s skipped, cooldown until %s", gpu, until.isoformat(timespec="minutes"))
                continue
            session = f"{SESSION_PREFIX}{utcnow():%Y%m%d%H%M}-{gpu.lower()}"
            cooldown = self.assign(session, gpu)
            if cooldown:
                cooldowns.start(gpu, cooldown)
                continue
            try:
                balance, rate = self.usage()
            except BaseException:
                self.stop(session)
                raise
            spare = balance - self.cfg.min_units
            budget = min(self.cfg.budget_min, spare / rate * 60 if rate > 0 else self.cfg.budget_min)
            LOG.info("gpu=%s rate=%.2f/h budget=%.0fmin", gpu, rate, budget)
            if budget < MIN_BUDGET_MIN:
                LOG.warning("gpu=%s leaves under %d minutes of balance", gpu, MIN_BUDGET_MIN)
                self.stop(session)
                continue
            return session, gpu, budget
        waits = ", ".join(f"{g} until {u.isoformat(timespec='minutes')}"
                          for g in self.cfg.gpus if (u := cooldowns.active(g))) or "none"
        raise TickFailed(f"no gpu available (cooldowns: {waits})")

    def prepare(self, session: str) -> None:
        """Installs the job's packages and the pinned model on the VM."""
        lines = self.execute(session, 120, code=f"!mkdir -p {REMOTE_DIR} && echo {READY}")
        if READY not in lines:
            raise ColabError("could not create the remote directory", "\n".join(lines[-5:]))
        for name in ("fetch_embedding_model.sh", "colab_requirements.txt"):
            self.run("upload", "-s", session, str(SCRIPTS / name), f"{REMOTE_DIR}/{name}")
        setup = (f"%%bash\npip install -q -r {REMOTE_DIR}/colab_requirements.txt"
                 f" && MODEL_DIR={REMOTE_MODEL_DIR} bash {REMOTE_DIR}/fetch_embedding_model.sh && echo {READY}\n")
        lines = self.execute(session, SETUP_TIMEOUT_S, code=setup)
        if READY not in lines:
            LOG.error("setup output: %s", " | ".join(lines[-5:])[:500])
            raise ColabError("setup failed: packages or model not installed")


class ColabBackend:
    gpu_cooldown = True

    def __init__(self, colab: Colab, session: str):
        self.colab, self.session = colab, session

    def embed(self, lease: dict, workdir: Path, timeout: float, beat: Heartbeat) -> dict:
        write_inputs(workdir, lease)
        for name in ("in.jsonl", "canaries.jsonl"):
            self.colab.run("upload", "-s", self.session, str(workdir / name), f"{REMOTE_DIR}/{name}")
        lines = self.colab.execute(self.session, timeout,
                                   "--env", f"EMBED_MODEL={lease['model']}",
                                   "--env", f"EMBED_PREFIX={lease['prefix']}",
                                   "--env", "EMBED_PROVIDER=cuda",
                                   "-f", str(SCRIPTS / "colab_embed_job.py"), beat=beat)
        result = job_result(lines)
        for name in ("out.jsonl", "canaries_out.json"):
            self.colab.run("download", "-s", self.session, f"{REMOTE_DIR}/{name}", str(workdir / name))
        return result


class LocalBackend:
    """The same job on this host's CPU, whose vectors equal TEI's."""
    gpu_cooldown = False

    def __init__(self, cfg: Config):
        self.cfg = cfg
        if not (cfg.model_dir / "onnx/model.onnx").exists():
            LOG.info("fetching the embedding model into %s", cfg.model_dir)
            done = subprocess.run(["bash", str(SCRIPTS / "fetch_embedding_model.sh")],
                                  env=cfg.child_env({"MODEL_DIR": str(cfg.model_dir)}),
                                  stdin=subprocess.DEVNULL, timeout=SETUP_TIMEOUT_S)
            if done.returncode:
                raise BackendError(f"model fetch exit {done.returncode}")

    def embed(self, lease: dict, workdir: Path, timeout: float, beat: Heartbeat) -> dict:
        write_inputs(workdir, lease)
        # 3.13, as on Colab; onnxruntime 1.22.0 has no wheel for newer Pythons.
        cmd = ["uv", "run", "--no-project", "--python", "3.13", "--with-requirements", str(SCRIPTS / "colab_requirements_cpu.txt"),
               "python", str(SCRIPTS / "colab_embed_job.py")]
        env = self.cfg.child_env({"EMBED_WORKDIR": str(workdir), "MODEL_DIR": str(self.cfg.model_dir),
                                  "EMBED_MODEL": lease["model"], "EMBED_PREFIX": lease["prefix"],
                                  "EMBED_PROVIDER": "cpu"})
        try:
            _, lines = stream(cmd, env, timeout, beat=beat)
        except subprocess.TimeoutExpired:
            raise BackendError(f"local job timed out after {timeout:.0f}s") from None
        return job_result(lines)


class Runner:
    def __init__(self, cfg: Config):
        self.cfg, self.api = cfg, Api(cfg)
        self.cooldowns = Cooldowns(cfg.state_dir)
        self.failure = None

    def tick(self) -> int:
        _, pending = self.api.call("GET", "/pending")
        if not pending or not pending.get("pending_books"):
            LOG.info("0 books pending")
            return EXIT_OK
        LOG.info("%d books pending, oldest %s min", pending["pending_books"], pending.get("oldest_minutes"))
        started = time.monotonic()
        if self.cfg.backend == "local":
            deadline = started + self.cfg.budget_min * 60
            return self.work(LocalBackend(self.cfg), f"{self.cfg.name}-cpu", None, deadline)
        colab = Colab(self.cfg)
        colab.stop_orphans()
        balance, _ = colab.usage()
        if balance < self.cfg.min_units:
            raise TickFailed(f"balance {balance:.2f} under EMBED_MIN_COMPUTE_UNITS {self.cfg.min_units:g}")
        session, gpu, budget = colab.open_session(self.cooldowns)
        try:
            colab.prepare(session)
            deadline = started + budget * 60
            return self.work(ColabBackend(colab, session), f"{self.cfg.name}-{gpu.lower()}", gpu, deadline)
        finally:
            colab.stop(session)

    def work(self, backend, runner: str, gpu: str | None, deadline: float) -> int:
        """Slice after slice until nothing waits or the budget is spent."""
        failed = False
        while time.monotonic() < deadline:
            status, lease = self.api.call("POST", "/leases", {"runner": runner, "max_chunks": self.cfg.slice})
            if status == 204 or not lease:
                LOG.info("nothing left to lease")
                break
            LOG.info("lease %s book %s passages=%d", lease["lease_id"], lease["book_id"], len(lease["chunks"]))
            try:
                self.slice(backend, lease, gpu, deadline)
            except (SliceError, ApiError) as error:
                LOG.error("slice failed: %s", error)
                self.release(lease, str(error))
                self.failure = f"slice failed: {error}"
                failed = True
                continue
            except BaseException as error:
                self.release(lease, str(error) or type(error).__name__)
                raise
            self.release(lease, None)
        return EXIT_FAILED if failed else EXIT_OK

    def slice(self, backend, lease: dict, gpu: str | None, deadline: float) -> None:
        with tempfile.TemporaryDirectory(prefix="rotaria-embed-") as tmp:
            workdir = Path(tmp)
            beat = Heartbeat(self.api, lease["lease_id"])
            result = backend.embed(lease, workdir, max(60.0, deadline - time.monotonic()), beat)
            vectors, canaries = read_outputs(workdir, lease)
        LOG.info("embedded %d passages on %s in %ss", result.get("count", 0), result.get("provider"), result.get("seconds"))
        for start in range(0, len(vectors), IMPORT_MAX):
            body = {"model": lease["model"], "vectors": vectors[start:start + IMPORT_MAX], "canaries": canaries}
            try:
                _, imported = self.api.call("POST", f"/books/{lease['book_id']}/vectors", body)
            except ApiError as error:
                if error.code in MISMATCH_CODES:
                    if gpu and backend.gpu_cooldown:
                        self.cooldowns.start(gpu, COOLDOWN_REJECTED)
                    raise TickFailed(f"vectors refused: {error}") from None
                raise
            LOG.info("imported updated=%s already=%s unknown=%s",
                     imported.get("updated"), imported.get("already"), imported.get("unknown"))

    def release(self, lease: dict, error: str | None) -> None:
        body = {"error": error[:500]} if error else {}
        try:
            _, released = self.api.call("POST", f"/leases/{lease['lease_id']}/release", body)
        except ApiError as failure:
            if failure.status == 404 and error == "lease lost":
                LOG.warning("lease %s already taken again, nothing to release", lease["lease_id"])
                return
            raise TickFailed(f"release of lease {lease['lease_id']} failed: {failure}") from None
        LOG.info("lease %s released complete=%s remaining=%s", lease["lease_id"],
                 released.get("complete"), released.get("remaining"))


def ping(cfg: Config, failure: str | None) -> None:
    """Reports the tick to the dead-man check: the URL itself on success,
    `/fail` with a one-line reason otherwise. A failed ping is only logged;
    the URL is never, since it is the check's credential."""
    if not cfg.heartbeat_url:
        return
    url, body = cfg.heartbeat_url, None
    if failure:
        url, body = url + "/fail", " ".join(failure.split())[:200].encode("utf-8")
    request = urllib.request.Request(url, data=body, method="POST" if body else "GET",
                                     headers={"User-Agent": "rotaria-embed-runner"})
    try:
        with urllib.request.urlopen(request, timeout=PING_TIMEOUT_S):
            pass
    except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError) as error:
        LOG.warning("dead-man ping failed: %s", error)


def main(env: dict | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    try:
        cfg = Config(dict(os.environ if env is None else env))
    except SettingError as error:
        LOG.error("%s", error)
        return EXIT_SETTING
    lock = acquire_lock(cfg.lock_path)
    if lock is None:
        LOG.info("another tick is running")
        return EXIT_OK
    tick = Runner(cfg)
    try:
        code = tick.tick()
        failure = tick.failure or ("tick failed" if code else None)
    except (TickFailed, ApiError) as error:
        LOG.error("tick failed: %s", error)
        code, failure = EXIT_FAILED, str(error)
    finally:
        lock.close()
    ping(cfg, failure)
    return code


if __name__ == "__main__":
    # systemd stops a tick that overruns with SIGTERM: unwind so `colab stop` runs.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(EXIT_FAILED))
    sys.exit(main())
