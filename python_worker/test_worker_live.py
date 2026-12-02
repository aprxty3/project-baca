"""Live worker tests: dead letters, claim refresh, and graceful shutdown.

Needs Redis, Postgres, and MinIO running (skipped without Redis). Every test
works on its own probe stream and group, so the shared dev backlog is never
consumed. Run: `.venv/bin/python -m unittest test_worker_live -v`
"""

import io
import os
import signal
import socket
import threading
import time
import unittest
import uuid
from unittest import mock

import redis

import worker
from test_worker import make_epub

STREAM = "stream:epub_ingestion"
DLQ = "stream:epub_ingestion:dlq"


def services_up() -> bool:
    try:
        redis.Redis.from_url(
            os.environ.get("REDIS_URL", "redis://localhost:6380/0"),
            socket_timeout=2,
        ).ping()
        return True
    except Exception:  # noqa: BLE001 - absence means "skip", not failure
        return False


def database_up() -> bool:
    try:
        worker.make_db(worker.Settings()).close()
        return True
    except Exception:  # noqa: BLE001 - absence means "skip", not failure
        return False


@unittest.skipUnless(services_up(), "live Redis required")
class DlqTest(unittest.TestCase):
    def test_poison_job_reaches_dlq(self):
        client = redis.Redis.from_url(
            os.environ.get("REDIS_URL", "redis://localhost:6380/0"),
            decode_responses=True,
        )
        settings = probe_settings(reclaim_idle_ms=0)
        job_id = f"dlq-probe-{uuid.uuid4()}"
        try:
            worker.ensure_group(client, settings)
            client.xadd(
                settings.stream,
                {
                    "book_id": str(uuid.uuid4()),
                    "storage_path": "raw-epubs/does-not-exist.epub",
                    "job_id": job_id,
                    "timestamp": "probe",
                },
            )
            # Two virtual attempts already recorded: the next failure is the
            # third, so one worker run must move the job to the DLQ.
            client.hset(f"job:{job_id}", mapping={"attempts": "2"})
            worker.run(once=True, settings=settings)
            dlq_entries = client.xrange(settings.dlq_stream, "-", "+", count=100)
            self.assertTrue(
                any(fields.get("job_id") == job_id for _, fields in dlq_entries),
                "poison job must land in the DLQ",
            )
            self.assertEqual(client.hget(f"job:{job_id}", "status"), "failed")
            self.assertEqual(client.xpending(settings.stream, settings.group)["pending"], 0)
        finally:
            client.delete(f"job:{job_id}", settings.stream, settings.dlq_stream)


def probe_settings(**overrides) -> worker.Settings:
    """Settings on a throwaway stream and group, so a probe never consumes
    the shared dev backlog or leaves entries in the real streams."""
    tag = uuid.uuid4().hex[:8]
    values = dict(
        stream=f"stream:probe:{tag}",
        dlq_stream=f"stream:probe:{tag}:dlq",
        group=f"probe-{tag}",
        # The sweep reads the whole database; only the fallback tests turn it on.
        fallback_after_min=0,
    )
    values.update(overrides)
    return worker.Settings(**values)


def silent_listener() -> tuple[int, socket.socket]:
    """Accepts connections and never answers, like a wedged object store."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    held = []

    def accept_forever():
        while True:
            try:
                held.append(server.accept()[0])
            except OSError:
                return

    threading.Thread(target=accept_forever, daemon=True).start()
    return server.getsockname()[1], server


@unittest.skipUnless(services_up(), "live Redis required")
class ClaimAndShutdownLiveTest(unittest.TestCase):
    def setUp(self):
        self.client = redis.Redis.from_url(
            os.environ.get("REDIS_URL", "redis://localhost:6380/0"),
            decode_responses=True,
        )

    def cleanup(self, settings, *keys):
        self.client.delete(settings.stream, settings.dlq_stream, *keys)

    def test_a_job_longer_than_the_reclaim_window_is_not_taken(self):
        settings = probe_settings(reclaim_idle_ms=1500)
        try:
            worker.ensure_group(self.client, settings)
            msg_id = self.client.xadd(settings.stream, {"job_id": "probe"})
            self.client.xreadgroup(settings.group, "replica-a", {settings.stream: ">"}, count=1)
            with worker.keep_claimed(self.client, settings, "replica-a", msg_id):
                time.sleep(3.5)
                _, stolen, *_ = self.client.xautoclaim(
                    settings.stream, settings.group, "replica-b", min_idle_time=1500, start_id="0-0"
                )
            self.assertEqual(stolen, [], "a live job must stay with its worker")
            time.sleep(1.8)
            reclaimed, _ = worker.reclaim_idle(self.client, settings, "replica-b")
            self.assertEqual([entry[0] for entry in reclaimed], [msg_id], "a dead worker's job is reclaimed")
        finally:
            self.cleanup(settings)

    def test_sigterm_mid_job_releases_it_within_ten_seconds(self):
        port, listener = silent_listener()
        settings = probe_settings(s3_endpoint=f"http://127.0.0.1:{port}")
        job_id = f"shutdown-probe-{uuid.uuid4()}"
        previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
        try:
            worker.ensure_group(self.client, settings)
            self.client.xadd(
                settings.stream,
                {"book_id": str(uuid.uuid4()), "storage_path": "raw-epubs/x.epub", "job_id": job_id},
            )
            threading.Timer(1.5, os.kill, (os.getpid(), signal.SIGTERM)).start()
            started = time.monotonic()
            with self.assertRaises(worker.WorkerShutdown):
                worker.run(once=True, settings=settings)
            self.assertLess(time.monotonic() - started, 10)
            job = self.client.hgetall(f"job:{job_id}")
            self.assertEqual(job["status"], "queued")
            self.assertEqual(job["attempts"], "0", "an interrupted run is not an attempt")
            pending = self.client.xpending(settings.stream, settings.group)
            self.assertEqual(pending["pending"], 1, "the entry stays for another worker")
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
            listener.close()
            self.cleanup(settings, f"job:{job_id}")


@unittest.skipUnless(services_up() and database_up(), "live Redis and Postgres required")
class ArchiveMidIngestionLiveTest(unittest.TestCase):
    """A curator archives a book while its ingestion is summarizing (the
    batch slowed to seconds): the archive answers at once, and the job
    leaves the book archived instead of publishing it."""

    def test_archiving_mid_ingestion_answers_within_three_seconds(self):
        settings = probe_settings()
        client = redis.Redis.from_url(settings.redis_url, decode_responses=True)
        book_id, job_id = str(uuid.uuid4()), f"archive-probe-{uuid.uuid4()}"
        conn = worker.make_db(settings)
        cur = conn.cursor()
        # "Unknown" makes the job write the title back, as a real upload
        # does; that write used to hold the row until the job committed.
        cur.execute(
            """INSERT INTO books (id, title, author, language, primary_theme, description,
                                  cover_url, epub_storage_path, source_name, status)
               VALUES (%s, 'Unknown', 'Unknown', 'en', 'Probe', 'probe', '', 'p', 'probe', 'draft')""",
            (book_id,),
        )
        conn.commit()
        summarizing = threading.Event()

        def slow_summary(_client, _redis, _job, texts, _settings):
            summarizing.set()
            time.sleep(4)
            return [{}] * len(texts), {}

        minio = mock.Mock()
        minio.get_object.return_value = io.BytesIO(make_epub([("One", "Some words."), ("Two", "More words.")]))
        minio.get_object.return_value.release_conn = lambda: None
        vector = [1.0] + [0.0] * (settings.embedding_dim - 1)
        try:
            with mock.patch.object(worker, "make_minio", return_value=minio), \
                 mock.patch.object(worker, "count_tokens", side_effect=lambda texts, *_: [10] * len(texts)), \
                 mock.patch.object(worker, "embed_batch", side_effect=lambda texts, *_: [vector] * len(texts)), \
                 mock.patch.object(worker, "make_llm"), \
                 mock.patch.object(worker, "summarize_chapters", side_effect=slow_summary):
                job = threading.Thread(
                    target=worker.process_message,
                    args=("1-0", {"book_id": book_id, "storage_path": "p", "job_id": job_id}, settings),
                )
                job.start()
                self.assertTrue(summarizing.wait(30), "the job reaches its summaries")
                admin = worker.make_db(settings)
                started = time.monotonic()
                admin_cur = admin.cursor()
                admin_cur.execute("SET lock_timeout = '2s'")
                admin_cur.execute(
                    "UPDATE books SET status = 'archived', updated_at = NOW() WHERE id = %s", (book_id,)
                )
                admin.commit()
                waited = time.monotonic() - started
                admin.close()
                job.join(60)
            self.assertLess(waited, 3, f"archiving waited {waited:.1f} s on the job")
            cur.execute("SELECT status, title FROM books WHERE id = %s", (book_id,))
            self.assertEqual(cur.fetchone(), ["archived", "Test Book"])
            conn.commit()
            self.assertEqual(client.hget(f"job:{job_id}", "status"), "failed")
            self.assertEqual(client.hget(f"job:{job_id}", "error"), worker.ARCHIVED_ERROR)
        finally:
            cur.execute("DELETE FROM books WHERE id = %s", (book_id,))
            conn.commit()
            conn.close()
            client.delete(f"job:{job_id}")


class IngestionProbe:
    """One probe book and its jobs on a probe stream, run through
    `worker.run` with storage, the tokenizer, and Claude stood in. The
    chapter text is unique per probe, so no other book shares its digests."""

    def __init__(self, settings: worker.Settings):
        self.settings = settings
        self.client = redis.Redis.from_url(settings.redis_url, decode_responses=True)
        worker.ensure_group(self.client, settings)
        tag = uuid.uuid4().hex
        self.chapters = [("One", f"Kabut {tag} turun di pelabuhan."), ("Two", f"Kapal {tag} berlabuh pagi.")]
        self.book_id = str(uuid.uuid4())
        self.jobs: list[str] = []
        self.conn = worker.make_db(settings)
        self.cur = self.conn.cursor()
        self.cur.execute(
            """INSERT INTO books (id, title, author, language, primary_theme, description,
                                  cover_url, epub_storage_path, source_name, status)
               VALUES (%s, 'Probe', 'Probe', 'id', 'Probe', 'probe', '', 'p', 'probe', 'draft')""",
            (self.book_id,),
        )
        self.conn.commit()

    def query(self, sql: str, *params) -> list:
        self.cur.execute(sql, params or (self.book_id,))
        rows = self.cur.fetchall()
        self.conn.commit()
        return [list(row) for row in rows]

    def run_job(self, embed=None, **fields) -> str:
        """Queues one job for the book and lets the worker take it."""
        job_id = f"ingest-probe-{uuid.uuid4()}"
        self.jobs.append(job_id)
        self.client.xadd(
            self.settings.stream,
            {"book_id": self.book_id, "storage_path": "p", "job_id": job_id, **fields},
        )
        self.work(embed)
        return job_id

    def work(self, embed=None) -> None:
        """Lets the worker take the next entry of the probe stream."""
        minio = mock.Mock()
        minio.get_object.return_value = io.BytesIO(make_epub(self.chapters))
        minio.get_object.return_value.release_conn = lambda: None
        vector = [1.0] + [0.0] * (self.settings.embedding_dim - 1)
        embed = embed or mock.Mock(side_effect=lambda texts, *_: [vector] * len(texts))
        with mock.patch.object(worker, "make_minio", return_value=minio), \
             mock.patch.object(worker, "count_tokens", side_effect=lambda texts, *_: [10] * len(texts)), \
             mock.patch.object(worker, "embed_batch", embed), \
             mock.patch.object(worker, "make_llm"), \
             mock.patch.object(worker, "summarize_chapters", side_effect=lambda *a: ([{}] * len(a[3]), {})):
            worker.run(once=True, settings=self.settings)

    def close(self) -> None:
        self.cur.execute("DELETE FROM books WHERE id = %s", (self.book_id,))
        self.conn.commit()
        self.conn.close()
        self.client.delete(
            self.settings.stream, self.settings.dlq_stream, *[f"job:{j}" for j in self.jobs]
        )


@unittest.skipUnless(services_up() and database_up(), "live Redis and Postgres required")
class ColabModeLiveTest(unittest.TestCase):
    """EMBEDDING_MODE=colab: the worker stores the passages without vectors,
    queues the book for the runner, and lets the job go."""

    def setUp(self):
        self.probe = IngestionProbe(probe_settings(embedding_mode="colab"))

    def tearDown(self):
        self.probe.close()

    def test_colab_mode_leaves_the_vectors_to_the_runner(self):
        embed = mock.Mock()
        job_id = self.probe.run_job(embed)

        embed.assert_not_called()
        self.assertEqual(self.probe.query("SELECT status FROM books WHERE id = %s"), [["processing"]])
        chunks = self.probe.query(
            "SELECT chunk_text, text_digest, embedding IS NULL FROM book_chunks WHERE book_id = %s"
        )
        self.assertEqual(len(chunks), 2)
        for text, digest, waiting in chunks:
            self.assertEqual(digest, worker.text_digest(text))
            self.assertTrue(waiting, "no vector until the runner brings it")
        self.assertEqual(
            self.probe.query("SELECT state, total_chunks, job_id, model FROM embedding_jobs WHERE book_id = %s"),
            [["pending", 2, job_id, worker.EMBEDDING_MODEL]],
        )
        self.assertEqual(self.probe.client.hget(f"job:{job_id}", "status"), "awaiting_embedding")
        pending = self.probe.client.xpending(self.probe.settings.stream, self.probe.settings.group)
        self.assertEqual(pending["pending"], 0, "the entry is acknowledged; no worker waits on it")

    def test_a_job_before_the_vectors_keeps_the_chunks_and_queues_the_book_again(self):
        self.probe.run_job()
        ids = self.probe.query("SELECT id::text FROM book_chunks WHERE book_id = %s ORDER BY id")
        second = self.probe.run_job()
        self.assertEqual(self.probe.query("SELECT id::text FROM book_chunks WHERE book_id = %s ORDER BY id"), ids)
        self.assertEqual(
            self.probe.query("SELECT state, job_id FROM embedding_jobs WHERE book_id = %s"), [["pending", second]]
        )

    def test_the_book_publishes_once_every_vector_has_arrived(self):
        self.probe.run_job()
        # What the runner's import leaves behind.
        self.probe.query(
            "UPDATE book_chunks SET embedding = array_fill(0.036, ARRAY[768])::vector WHERE book_id = %s RETURNING id"
        )
        embed = mock.Mock()
        with self.assertLogs("ingestion", "INFO") as logs:
            job_id = self.probe.run_job(embed)

        embed.assert_not_called()
        self.assertTrue(any("2 chunks already embedded" in line for line in logs.output), logs.output)
        self.assertEqual(self.probe.query("SELECT status FROM books WHERE id = %s"), [["published"]])
        self.assertEqual(self.probe.client.hget(f"job:{job_id}", "status"), "published")


@unittest.skipUnless(services_up() and database_up(), "live Redis and Postgres required")
class FallbackLiveTest(unittest.TestCase):
    """A book the runner never brought its vectors for is embedded by the
    worker itself: past the deadline, or after three failed leases, but
    never while a lease holds."""

    def setUp(self):
        self.probe = IngestionProbe(probe_settings(embedding_mode="colab", fallback_after_min=360))
        self.probe.run_job(mock.Mock())
        self.assertEqual(self.probe.query("SELECT state FROM embedding_jobs WHERE book_id = %s"), [["pending"]])

    def tearDown(self):
        self.probe.close()

    def entries(self) -> list[dict]:
        return [fields for _, fields in self.probe.client.xrange(self.probe.settings.stream, "-", "+")
                if fields.get("book_id") == self.probe.book_id and fields.get("embed") == "local"]

    def sweep(self) -> None:
        with self.assertLogs("ingestion", "INFO"):
            worker.sweep_embedding_fallback(self.probe.client, self.probe.settings)

    def test_a_book_past_the_deadline_publishes_through_the_local_embedder(self):
        self.probe.query(
            "UPDATE embedding_jobs SET created_at = NOW() - interval '7 hours' WHERE book_id = %s RETURNING 1"
        )
        self.sweep()
        self.assertEqual(self.probe.query("SELECT state, lease_id FROM embedding_jobs WHERE book_id = %s"),
                         [["fallback", None]])
        [entry] = self.entries()
        self.probe.jobs.append(entry["job_id"])
        self.assertEqual(self.probe.client.hget(f"job:{entry['job_id']}", "status"), "queued")
        self.assertEqual(self.probe.client.hget(f"job:{entry['job_id']}", "book_id"), self.probe.book_id)

        embed = mock.Mock(side_effect=lambda texts, *_: [[1.0] + [0.0] * 767] * len(texts))
        self.probe.work(embed)

        embed.assert_called()
        self.assertEqual(self.probe.query("SELECT status FROM books WHERE id = %s"), [["published"]])
        self.assertEqual(
            self.probe.query("SELECT count(*), count(embedding) FROM book_chunks WHERE book_id = %s"), [[2, 2]]
        )
        self.assertEqual(self.probe.query("SELECT state FROM embedding_jobs WHERE book_id = %s"), [["fallback"]])
        self.assertEqual(self.probe.client.hget(f"job:{entry['job_id']}", "status"), "published")

    def test_three_failed_leases_fall_back_before_the_deadline(self):
        self.probe.query("UPDATE embedding_jobs SET attempts = 3 WHERE book_id = %s RETURNING 1")
        self.sweep()
        self.assertEqual(self.probe.query("SELECT state FROM embedding_jobs WHERE book_id = %s"), [["fallback"]])
        self.assertEqual(len(self.entries()), 1)
        self.probe.jobs.append(self.entries()[0]["job_id"])

    def test_a_live_lease_keeps_the_book_with_the_runner(self):
        self.probe.query(
            """UPDATE embedding_jobs SET attempts = 3, created_at = NOW() - interval '7 hours',
                   lease_id = gen_random_uuid(), leased_until = NOW() + interval '10 minutes'
               WHERE book_id = %s RETURNING 1"""
        )
        worker.sweep_embedding_fallback(self.probe.client, self.probe.settings)
        self.assertEqual(self.probe.query("SELECT state FROM embedding_jobs WHERE book_id = %s"), [["pending"]])
        self.assertEqual(self.entries(), [])

    def test_a_lease_that_ran_out_does_not_hold_the_book(self):
        self.probe.query(
            """UPDATE embedding_jobs SET created_at = NOW() - interval '7 hours',
                   lease_id = gen_random_uuid(), leased_until = NOW() - interval '1 minute'
               WHERE book_id = %s RETURNING 1"""
        )
        self.sweep()
        self.assertEqual(self.probe.query("SELECT state FROM embedding_jobs WHERE book_id = %s"), [["fallback"]])
        self.probe.jobs.append(self.entries()[0]["job_id"])


@unittest.skipUnless(services_up() and database_up(), "live Redis and Postgres required")
class DigestDedupLiveTest(unittest.TestCase):
    """A text with a vector anywhere is not sent to the model again: not for
    another book with the same text, not on a replay of the same book."""

    def setUp(self):
        settings = probe_settings()
        self.first, self.second = IngestionProbe(settings), IngestionProbe(settings)
        self.second.chapters = self.first.chapters
        self.embedded: list[str] = []

    def tearDown(self):
        self.first.close()
        self.second.close()

    def model_service(self, url, payload, *_args, **_kwargs):
        self.assertTrue(url.endswith("/embed"), url)
        self.embedded.extend(payload["inputs"])
        return [[1.0] + [0.0] * 767]

    def ingest(self, probe: IngestionProbe) -> None:
        with mock.patch.object(worker, "_post_json", self.model_service):
            probe.run_job(embed=worker.embed_batch)
        self.assertEqual(probe.query("SELECT status FROM books WHERE id = %s"), [["published"]])

    def test_a_stored_vector_is_reused_by_its_digest(self):
        self.ingest(self.first)
        self.assertEqual(len(self.embedded), 2, "the first book embeds both passages")

        with self.assertLogs("ingestion", "INFO") as logs:
            self.ingest(self.second)
        self.assertEqual(len(self.embedded), 2, "the same text in another book costs nothing")
        self.assertTrue(any("0 passages to embed" in line for line in logs.output), logs.output)
        self.assertEqual(
            self.second.query("SELECT count(*) FROM book_chunks WHERE book_id = %s AND embedding IS NOT NULL"),
            [[2]],
        )

        self.first.query("UPDATE books SET status = 'processing' WHERE id = %s RETURNING id")
        self.ingest(self.first)
        self.assertEqual(len(self.embedded), 2, "a replay costs nothing either")

    def test_a_vector_without_a_digest_is_never_reused(self):
        forget = "UPDATE book_chunks SET text_digest = NULL WHERE book_id = %s RETURNING id"
        self.ingest(self.first)
        # What a chunk stored before digests existed looks like: another model's vector.
        self.first.query(forget)

        self.first.query("UPDATE books SET status = 'processing' WHERE id = %s RETURNING id")
        self.ingest(self.first)
        self.assertEqual(len(self.embedded), 4, "a replay of the same book embeds again")

        self.first.query(forget)
        self.ingest(self.second)
        self.assertEqual(len(self.embedded), 6, "another book with the same text embeds again")


@unittest.skipUnless(services_up(), "live Redis required")
class JobTtlLiveTest(unittest.TestCase):
    def test_every_job_hash_the_worker_writes_expires(self):
        client = redis.Redis.from_url(
            os.environ.get("REDIS_URL", "redis://localhost:6380/0"), decode_responses=True
        )
        job_id = f"ttl-probe-{uuid.uuid4()}"
        key = f"job:{job_id}"
        try:
            # A hash the server let expire comes back with a TTL from every path.
            for write in (
                lambda: worker.set_job(client, job_id, "parsing", 5),
                lambda: worker.release_job(client, job_id),
                lambda: worker.write_job(client, job_id, lambda pipe, k: pipe.hincrby(k, "attempts", 1)),
            ):
                client.delete(key)
                write()
                self.assertGreater(client.ttl(key), worker.JOB_TTL_SECONDS - 60)
        finally:
            client.delete(key)


@unittest.skipUnless(services_up() and database_up(), "live Redis and Postgres required")
class FailureRecoveryLiveTest(unittest.TestCase):
    def setUp(self):
        self.client = redis.Redis.from_url(
            os.environ.get("REDIS_URL", "redis://localhost:6380/0"), decode_responses=True
        )
        self.settings = probe_settings(reclaim_idle_ms=500)
        worker.ensure_group(self.client, self.settings)
        self.jobs: list[str] = []

    def tearDown(self):
        self.client.delete(
            self.settings.stream, self.settings.dlq_stream, *[f"job:{j}" for j in self.jobs]
        )

    def pending_under_a_dead_replica(self, count: int) -> list[str]:
        """Entries delivered to a consumer that then died, as after a crash."""
        jobs = [f"probe-{uuid.uuid4()}" for _ in range(count)]
        for job_id in jobs:
            self.client.xadd(
                self.settings.stream,
                {"book_id": str(uuid.uuid4()), "storage_path": f"raw-epubs/{job_id}.epub", "job_id": job_id},
            )
        self.client.xreadgroup(self.settings.group, "dead-replica", {self.settings.stream: ">"}, count=count)
        self.jobs += jobs
        return jobs

    def test_a_released_job_is_not_starved_by_an_old_backlog(self):
        self.pending_under_a_dead_replica(100)
        (released,) = self.pending_under_a_dead_replica(1)
        time.sleep(self.settings.reclaim_idle_ms / 1000)
        started = time.monotonic()
        while self.client.hget(f"job:{released}", "status") != "failed" and time.monotonic() - started < 15:
            worker.run(once=True, settings=self.settings)
        self.assertLess(time.monotonic() - started, 10)
        self.assertIn("gone from storage", self.client.hget(f"job:{released}", "error"))
        self.assertEqual(self.client.xlen(self.settings.dlq_stream), 101, "each missing upload fails at once")
        self.assertEqual(self.client.xpending(self.settings.stream, self.settings.group)["pending"], 0)

    def test_a_job_that_killed_the_worker_three_times_is_not_run_again(self):
        (job_id,) = self.pending_under_a_dead_replica(1)
        self.client.hset(f"job:{job_id}", mapping={"attempts": str(worker.MAX_ATTEMPTS)})
        time.sleep(self.settings.reclaim_idle_ms / 1000)
        with mock.patch.object(worker, "process_message") as run_job:
            worker.run(once=True, settings=self.settings)
        run_job.assert_not_called()
        (_, letter), = self.client.xrange(self.settings.dlq_stream)
        self.assertEqual(letter["job_id"], job_id)
        self.assertIn("stopped 3 times", letter["error"])
        self.assertEqual(self.client.hget(f"job:{job_id}", "status"), "failed")
        self.assertEqual(self.client.xpending(self.settings.stream, self.settings.group)["pending"], 0)


@unittest.skipUnless(
    os.environ.get("ANTHROPIC_API_KEY") and services_up(), "ANTHROPIC_API_KEY and live Redis required"
)
class ClaudeBatchLiveTest(unittest.TestCase):
    """Two short chapters through the real Message Batches API: cards, then a
    recap, each held to its schema. Paid, and a batch may take minutes (at
    most 24 h), so it runs only with a key in the environment."""

    def test_cards_and_recap_come_back_in_their_schema(self):
        settings = worker.Settings(batch_poll_seconds=10)
        client = redis.Redis.from_url(settings.redis_url, decode_responses=True)
        job_id = f"claude-probe-{uuid.uuid4()}"
        chapters = [
            "Budi menemukan sepucuk surat tua di loteng rumah neneknya. Surat itu ditulis pada tahun 1928 "
            "oleh seorang guru di Batavia yang menceritakan Sumpah Pemuda.",
            "Budi membawa surat itu ke perpustakaan kota. Pustakawan membantunya membaca tulisan tangan "
            "yang pudar dan menemukan nama kakek buyutnya di dalamnya.",
        ]
        try:
            cards, recaps = worker.summarize_chapters(worker.make_llm(), client, job_id, chapters, settings)
        finally:
            client.delete(f"job:{job_id}")
        self.assertEqual(len(cards), 2)
        for card in cards:
            self.assertEqual(set(card), {"key_concepts", "notable_quotes", "historical_context"})
        self.assertEqual(list(recaps), [2])
        self.assertEqual(set(recaps[2]), {"summary", "key_characters", "spoiler_free_note"})


if __name__ == "__main__":
    unittest.main()
