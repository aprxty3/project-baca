"""Project Baca EPUB ingestion worker.

Consumes ``stream:epub_ingestion`` via the ``ingestion-workers`` consumer group
and runs the 5-phase pipeline: download -> parse/sanitize -> chunk -> embed ->
summarize/publish. Job progress is reported to the ``job:{id}`` Redis hash
consumed by ``GET /api/v1/admin/jobs/{id}``.

Pure, unit-testable helpers (no I/O): :func:`sanitize_html`,
:func:`extract_text`, :func:`chunk_words`, :func:`parse_epub`.
Service clients are constructed lazily inside :func:`main` so unit tests import
this module without Redis/MinIO/Postgres running.

Usage:
    .venv/bin/python worker.py [--once]   # --once: process a single message then exit
    .venv/bin/python worker.py --healthcheck   # exit 0 while the loop is alive
"""

from __future__ import annotations

import hashlib
import html
import io
import json
import logging
import os
import random
import re
import signal
import socket
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
import zipfile
import zlib
from collections import Counter
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from xml.etree import ElementTree as ET

# Configuration

def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


@dataclass(frozen=True)
class EpubLimits:
    """What one upload may cost. Loose next to the largest real book in dev
    (300 chapters, 6.3 MB of text, about 2,800 chunks), tight next to an
    amplification: a 1 KiB file naming one entry ten thousand times."""

    archive_bytes: int = 200_000_000
    archive_files: int = 5_000
    entry_bytes: int = 10_000_000
    compression_ratio: int = 100
    chapters: int = 2_000
    text_bytes: int = 32_000_000
    chunks: int = 8_000


class PermanentJobError(Exception):
    """A job no retry can fix: a broken upload, a missing object or row. It
    goes to the dead-letter queue at once, its message shown to the curator,
    so it must name the problem without internal detail."""


class RejectedEpub(PermanentJobError, ValueError):
    """An upload that can never ingest: malformed or past a limit."""


class UpstreamError(RuntimeError):
    """A service the pipeline calls failed. The message names the service
    and the failure without internal detail, so the curator desk shows it."""


@dataclass
class Settings:
    redis_url: str = field(default_factory=lambda: env("REDIS_URL", "redis://localhost:6380/0"))
    database_url: str = field(
        default_factory=lambda: env(
            "DATABASE_URL", "postgres://baca_user:baca_password@localhost:5433/project_baca_db"
        )
    )
    s3_endpoint: str = field(default_factory=lambda: env("S3_ENDPOINT", "http://localhost:9005"))
    s3_region: str = field(default_factory=lambda: env("S3_REGION", "auto"))
    s3_access_key: str = field(default_factory=lambda: env("S3_ACCESS_KEY_ID", "minioadmin"))
    s3_secret_key: str = field(default_factory=lambda: env("S3_SECRET_ACCESS_KEY", "minioadmin"))
    bucket_epubs: str = field(default_factory=lambda: env("S3_BUCKET_EPUBS", "baca-epubs"))
    bucket_covers: str = field(default_factory=lambda: env("S3_BUCKET_COVERS", "baca-covers"))
    embedding_url: str = field(
        default_factory=lambda: env("EMBEDDING_URL", "http://127.0.0.1:8090")
    )
    embedding_dim: int = field(
        default_factory=lambda: int(env("EMBEDDING_DIMENSION", env("AI_DIMENSION", "768")))
    )
    # `local` embeds passages here; `colab` stores them without vectors for
    # the external runner (ADR-52).
    embedding_mode: str = field(default_factory=lambda: env("EMBEDDING_MODE") or "local")
    # Minutes a book may wait for the runner before the worker embeds it
    # itself; 0 leaves the fallback to the curator.
    fallback_after_min: int = field(
        default_factory=lambda: int(env("EMBED_FALLBACK_AFTER_MIN") or "360")
    )
    # Cards and recaps; the SDK reads ANTHROPIC_API_KEY itself.
    llm_model: str = field(default_factory=lambda: env("LLM_MODEL_NAME", "claude-sonnet-5-5"))
    batch_poll_seconds: float = field(
        default_factory=lambda: float(env("LLM_BATCH_POLL_SECONDS", "30"))
    )
    stream: str = "stream:epub_ingestion"
    dlq_stream: str = "stream:epub_ingestion:dlq"
    # Mirrors STREAM_MAXLEN in crates/infra/src/queue.rs: an approximate cap
    # so neither stream grows with every upload ever made.
    stream_maxlen: int = 10_000
    group: str = "ingestion-workers"
    reclaim_idle_ms: int = field(
        default_factory=lambda: int(env("RECLAIM_IDLE_MS", "300000"))
    )
    heartbeat_url: str = field(default_factory=lambda: env("WORKER_HEARTBEAT_URL"))
    limits: EpubLimits = field(default_factory=EpubLimits)


# Pure helpers (import-safe: stdlib only)

ALLOWED_TAGS = {"p", "em", "strong", "blockquote", "h1", "h2", "h3", "hr", "ul", "ol", "li", "br"}


# Elements that never take an end tag; they cannot open a skipped region.
VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
    "param", "source", "track", "wbr",
}


# Allowed elements that hold running text themselves; text outside all of
# them is wrapped in a <p> so it gets a p-N anchor and is searchable.
TEXT_CONTAINERS = {"p", "li", "h1", "h2", "h3"}
# Allowed elements that end a run of loose text.
BLOCK_TAGS = {"p", "blockquote", "h1", "h2", "h3", "hr", "ul", "ol", "li"}
# Dropped elements that still separate paragraphs in the source layout.
LAYOUT_BLOCKS = {
    "div", "section", "article", "header", "footer", "main", "aside", "nav", "body",
    "figure", "figcaption", "table", "tr", "td", "th", "pre", "dl", "dt", "dd", "center",
}


class _Sanitizer(HTMLParser):
    """Allowlist sanitizer: keeps semantic tags, drops scripts/styles/attrs.

    Open elements are tracked as a stack so a skipped element that is never
    closed (common for ``iframe`` and ``object`` in real XHTML) ends with its
    parent instead of swallowing the rest of the chapter. Text that sits in
    no paragraph (a dropped ``div``'s content) is wrapped in one."""

    SKIP_TAGS = {"script", "style", "head", "title", "iframe", "object"}
    # Chapters are XHTML: ``<iframe src="x"/>`` is a complete element there,
    # but the HTML raw-text rule would read the rest of the chapter as the
    # iframe's text. Its content is skipped either way.
    CDATA_CONTENT_ELEMENTS = ("script", "style")

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.open_tags: list[str] = []
        # Counts of open_tags, so a stray end tag is O(1) to dismiss; a
        # scan of the stack made ten thousand of them quadratic.
        self.open_counts: Counter[str] = Counter()
        self.skip_from: int | None = None
        self.containers = 0
        self.loose_p = False

    def _end_loose(self) -> None:
        if self.loose_p:
            self.parts.append("</p>")
            self.loose_p = False

    def _start_loose(self) -> None:
        if not self.containers and not self.loose_p:
            self.parts.append("<p>")
            self.loose_p = True

    def handle_starttag(self, tag: str, attrs: list) -> None:
        tag = tag.lower()
        if tag not in VOID_TAGS:
            if self.skip_from is None and tag in self.SKIP_TAGS:
                self.skip_from = len(self.open_tags)
            self.open_tags.append(tag)
            self.open_counts[tag] += 1
        if self.skip_from is not None:
            return
        if tag in BLOCK_TAGS or tag in LAYOUT_BLOCKS:
            self._end_loose()
        elif tag in ALLOWED_TAGS and tag != "br":
            self._start_loose()
        if tag in ALLOWED_TAGS:
            self.parts.append(f"<{tag}>" if tag != "br" else "<br/>")
            if tag in TEXT_CONTAINERS:
                self.containers += 1

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self.open_counts[tag]:
            while True:
                closed = self.open_tags.pop()
                self.open_counts[closed] -= 1
                if closed == tag:
                    break
        if self.skip_from is not None:
            if len(self.open_tags) <= self.skip_from:
                self.skip_from = None
            return
        if tag in BLOCK_TAGS or tag in LAYOUT_BLOCKS:
            self._end_loose()
        if tag in ALLOWED_TAGS and tag not in {"br", "hr"}:
            self.parts.append(f"</{tag}>")
            if tag in TEXT_CONTAINERS and self.containers:
                self.containers -= 1

    def handle_data(self, data: str) -> None:
        # convert_charrefs decoded entities into text, so an encoded
        # ``&lt;img onerror=...&gt;`` would otherwise be re-emitted as live markup.
        if self.skip_from is None:
            if data.strip():
                self._start_loose()
            self.parts.append(html.escape(data, quote=False))


def sanitize_html(html: str) -> str:
    """Returns cleaned HTML containing only allowlisted semantic tags."""
    parser = _Sanitizer()
    parser.feed(html)
    parser.close()
    parser._end_loose()
    return "".join(parser.parts)


def extract_text(html: str) -> str:
    """Returns plain whitespace-normalized text (tags and entities resolved)."""

    class _Text(HTMLParser):
        SKIP = {"script", "style", "head", "title"}

        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.parts: list[str] = []
            self.skip_depth = 0

        def handle_starttag(self, tag: str, attrs: list) -> None:
            if tag.lower() in self.SKIP:
                self.skip_depth += 1
            elif not self.skip_depth:
                self.parts.append(" ")

        def handle_endtag(self, tag: str) -> None:
            if tag.lower() in self.SKIP:
                self.skip_depth = max(0, self.skip_depth - 1)
            elif not self.skip_depth:
                self.parts.append(" ")

        def handle_data(self, data: str) -> None:
            if not self.skip_depth:
                self.parts.append(data)

    parser = _Text()
    parser.feed(html)
    return " ".join("".join(parser.parts).split())


# Start tags that close an open <p> under the HTML parsing rules, among the
# tags the sanitizer keeps; "</p>" with no <p> open creates an empty one.
P_CLOSERS = {"p", "blockquote", "h1", "h2", "h3", "hr", "ul", "ol", "li"}


def fold_for_search(text: str) -> str:
    """Case-folds one character at a time, final sigma as sigma; mirrors
    ``shared::fold_for_search`` so the stored text and a query fold alike."""
    return "".join((ch.lower()[:1] or ch) for ch in text).replace("\u03c2", "\u03c3")


def paragraph_texts(html: str) -> list[str]:
    """Plain text of each <p> element of sanitized chapter HTML, in the
    order and count a browser parses them, so entry ``N-1`` is the reader's
    ``p-N``. Entities are decoded, a ``<br>`` reads as a space (a verse line
    must not run into the next), and whitespace is collapsed, exactly as
    offline search reads the stored HTML."""

    class _Paragraphs(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.found: list[list[str]] = []
            self.open = False

        def handle_starttag(self, tag: str, attrs: list) -> None:
            tag = tag.lower()
            if tag in P_CLOSERS:
                self.open = False
            if tag == "br" and self.open:
                self.found[-1].append(" ")
            if tag == "p":
                self.found.append([])
                self.open = True

        def handle_endtag(self, tag: str) -> None:
            if tag.lower() != "p":
                if tag.lower() in P_CLOSERS:
                    self.open = False
                return
            if not self.open:
                self.found.append([])
            self.open = False

        def handle_data(self, data: str) -> None:
            if self.open:
                self.found[-1].append(data)

    parser = _Paragraphs()
    parser.feed(html)
    parser.close()
    return [" ".join("".join(parts).split()) for parts in parser.found]


# Words per chunk: a quote hit opens the reader on the paragraph a chunk
# starts in, so a chunk stays about a page. The quote-search evaluation
# (100 queries, 2026-11-08) measured the model at this size.
CHUNK_TARGET_WORDS = 300


def chunk_words(text: str, target: int = CHUNK_TARGET_WORDS, minimum: int = 50) -> list[str]:
    """Splits text into ~target-word chunks at whitespace boundaries.

    A trailing fragment shorter than ``minimum`` words merges into the previous
    chunk instead of producing a degenerate tail.
    """
    words = text.split()
    if not words:
        return []
    chunks: list[str] = []
    current: list[str] = []
    for word in words:
        current.append(word)
        if len(current) >= target:
            chunks.append(" ".join(current))
            current = []
    if current:
        if chunks and len(current) < minimum:
            chunks[-1] = chunks[-1] + " " + " ".join(current)
        else:
            chunks.append(" ".join(current))
    return chunks


def chunk_anchors(chunks: list[str], paragraphs: list[str]) -> list[str | None]:
    """The reader anchor (``p-N``) each chunk starts in, or the first
    paragraph after its start when that is a heading. Positions are compared
    with all whitespace removed, because chunks and paragraphs space the same
    text differently (tag boundaries, ``<br>``). A paragraph the chapter text
    does not contain is skipped rather than guessed."""
    text = "".join("".join(chunks).split())
    spans: list[tuple[int, int]] = []
    cursor = 0
    for n, paragraph in enumerate(paragraphs, start=1):
        squeezed = "".join(paragraph.split())
        at = text.find(squeezed, cursor) if squeezed else -1
        if at >= 0:
            spans.append((n, at + len(squeezed)))
            cursor = at + len(squeezed)
    anchors: list[str | None] = []
    offset = 0
    for chunk in chunks:
        n = next((n for n, end in spans if end > offset), spans[-1][0] if spans else None)
        anchors.append(f"p-{n}" if n is not None else None)
        offset += len("".join(chunk.split()))
    return anchors


# Widths of the VARCHAR columns the parsed metadata lands in; an EPUB that
# overflows them must not fail the job after its embeddings were paid for.
TITLE_MAX_CHARS = 255
AUTHOR_MAX_CHARS = 255
LANGUAGE_MAX_CHARS = 10


def clip(value: str, limit: int) -> str:
    return value.strip()[:limit].rstrip()


@dataclass
class ParsedChapter:
    title: str
    html: str
    text: str
    word_count: int
    chunks: list[str]
    paragraphs: list[str] = field(default_factory=list)


@dataclass
class ParsedEpub:
    title: str
    author: str
    language: str
    cover_bytes: bytes | None
    chapters: list[ParsedChapter]


# Room per central directory record for its name and extra fields.
CENTRAL_RECORD_ALLOWANCE = 512


def check_central_directory(data: bytes, limits: EpubLimits) -> None:
    """Bounds the central directory before ``ZipFile`` builds one object per
    entry: 400,000 entries in 33 MiB used to cost 469 MB just to be refused.
    The end record is the one ``ZipFile`` itself will use (``_EndRecData``,
    ZIP64 and prepended stubs included); a second parser could pick another
    record and wave a crafted archive through. ``ZipFile`` walks the
    directory by its size, never its declared count, so the size is bounded
    as well as the count."""
    try:
        record = zipfile._EndRecData(io.BytesIO(data))
    except OSError:
        record = None
    if record is None:
        raise RejectedEpub("Upload is not a valid ZIP/EPUB archive")
    entries, size = record[zipfile._ECD_ENTRIES_TOTAL], record[zipfile._ECD_SIZE]
    if entries > limits.archive_files or size > limits.archive_files * CENTRAL_RECORD_ALLOWANCE:
        raise RejectedEpub(f"EPUB holds more than {limits.archive_files} files")


def check_archive_limits(infos: list, limits: EpubLimits = EpubLimits()) -> None:
    """Rejects zip bombs before any entry is extracted."""
    total = 0
    for info in infos:
        size = info.file_size
        if size > limits.entry_bytes:
            raise RejectedEpub("Archive entry exceeds per-file limit")
        squeezed = getattr(info, "compress_size", 0) or 0
        if squeezed > 0 and size // squeezed > limits.compression_ratio:
            raise RejectedEpub("Archive entry exceeds compression ratio")
        total += size
    if len(infos) > limits.archive_files or total > limits.archive_bytes:
        raise RejectedEpub("Archive exceeds decompression limits")


def _safe_member(prefix: str, href: str) -> str:
    """Joins an OPF-relative href without letting `..`/absolute paths escape."""
    import posixpath

    if href.startswith("/") or href.startswith("\\"):
        raise RejectedEpub(f"EPUB entry escapes package: {href!r}")
    joined = posixpath.normpath(prefix + href)
    if joined.startswith("..") or posixpath.isabs(joined):
        raise RejectedEpub(f"EPUB entry escapes package: {href!r}")
    return joined


# What zipfile raises for a member it cannot inflate: a corrupt deflate
# stream, a bad CRC, a cut-off entry, an unknown method, or encryption.
CORRUPT_MEMBER_ERRORS = (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError)


def _read_member(epub: zipfile.ZipFile, name: str) -> bytes:
    """Reads one archive member; a missing one stays a ``KeyError`` for the
    caller, a corrupt one rejects the upload."""
    try:
        return epub.read(name)
    except CORRUPT_MEMBER_ERRORS as exc:
        raise RejectedEpub(f"EPUB entry {name!r} is corrupt") from exc


def _xml(text: str, name: str) -> ET.Element:
    try:
        return ET.fromstring(text)
    except ET.ParseError as exc:
        raise RejectedEpub(f"EPUB {name} is not well-formed XML") from exc


def _opf_path(epub: zipfile.ZipFile) -> str:
    try:
        container = _read_member(epub, "META-INF/container.xml").decode("utf-8", "replace")
    except KeyError as exc:
        raise RejectedEpub("EPUB missing META-INF/container.xml") from exc
    root = _xml(container, "container.xml")
    ns = {"c": "urn:oasis:names:tc:opendocument:xmlns:container"}
    node = root.find("c:rootfiles/c:rootfile", ns)
    if node is None or not node.get("full-path"):
        raise RejectedEpub("EPUB container.xml has no rootfile")
    return node.get("full-path", "")


# Project Gutenberg wraps every book in a header and a license, both inside
# the spine. The book's own text lies between these two marker lines.
GUTENBERG_START = re.compile(r"\*\*\*\s*START OF (?:THE|THIS) PROJECT GUTENBERG[^*]*\*\*\*", re.I)
GUTENBERG_END = re.compile(r"\*\*\*\s*END OF (?:THE|THIS) PROJECT GUTENBERG[^*]*\*\*\*", re.I)
# Tags a cut leaves dangling: closers after the start, openers before the end.
LEADING_CLOSERS = re.compile(r"^(?:\s*</[a-z0-9]+>)+")
TRAILING_OPENERS = re.compile(r"(?:<[a-z0-9]+>\s*)+$")


def parse_epub(data: bytes, limits: EpubLimits = EpubLimits()) -> ParsedEpub:
    """Parses EPUB bytes into metadata, optional cover, and spine-ordered
    chapters, refusing anything past ``limits`` with :class:`RejectedEpub`."""
    check_central_directory(data, limits)
    try:
        epub = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise RejectedEpub("Upload is not a valid ZIP/EPUB archive") from exc
    check_archive_limits(epub.infolist(), limits)

    opf_path = _opf_path(epub)
    base = opf_path.rpartition("/")[0]
    prefix = f"{base}/" if base else ""

    opf = _xml(_read_member(epub, _safe_member("", opf_path)).decode("utf-8", "replace"), "package document")
    ns = {
        "opf": "http://www.idpf.org/2007/opf",
        "dc": "http://purl.org/dc/elements/1.1/",
    }

    def find_text(path: str) -> str:
        node = opf.find(path, ns)
        return node.text.strip() if node is not None and node.text else ""

    title = clip(find_text("opf:metadata/dc:title"), TITLE_MAX_CHARS)
    author = clip(find_text("opf:metadata/dc:creator"), AUTHOR_MAX_CHARS)
    language = clip(find_text("opf:metadata/dc:language"), LANGUAGE_MAX_CHARS) or "en"

    manifest: dict[str, tuple[str, str]] = {}
    properties: dict[str, str] = {}
    for item in opf.findall("opf:manifest/opf:item", ns):
        item_id = item.get("id", "")
        manifest[item_id] = (item.get("href", ""), item.get("media-type", ""))
        properties[item_id] = item.get("properties", "")

    cover_bytes: bytes | None = None
    for item_id, (href, media) in manifest.items():
        if "cover-image" in properties[item_id] or item_id.lower() == "cover-image":
            try:
                cover_bytes = _read_member(epub, _safe_member(prefix, href))
            except (KeyError, ValueError):
                cover_bytes = None
            break
    if cover_bytes is None:
        for item_id, (href, media) in manifest.items():
            if media.startswith("image/") and "cover" in (item_id + href).lower():
                try:
                    cover_bytes = _read_member(epub, _safe_member(prefix, href))
                except (KeyError, ValueError):
                    cover_bytes = None
                break

    chapters: list[ParsedChapter] = []
    spine = opf.find("opf:spine", ns)
    if spine is None:
        raise RejectedEpub("EPUB OPF has no spine")
    # A spine may name one document many times; it is one chapter.
    read: set[str] = set()
    text_bytes = 0
    chunk_count = 0
    gutenberg_ended = False
    for itemref in spine.findall("opf:itemref", ns):
        if gutenberg_ended:
            break
        ref = itemref.get("idref", "")
        if ref not in manifest:
            continue
        href, media = manifest[ref]
        if "html" not in media and "xhtml" not in media and "xml" not in media:
            continue
        try:
            member = _safe_member(prefix, href)
        except ValueError:
            continue
        if member in read:
            continue
        read.add(member)
        try:
            raw = _read_member(epub, member).decode("utf-8", "replace")
        except KeyError:
            continue
        cleaned = sanitize_html(raw)
        start = GUTENBERG_START.search(cleaned)
        if start:
            # Everything before the marker was the header: spend nothing on it.
            chapters.clear()
            text_bytes = chunk_count = 0
            cleaned = LEADING_CLOSERS.sub("", cleaned[start.end() :])
        end = GUTENBERG_END.search(cleaned)
        if end:
            gutenberg_ended = True
            cleaned = TRAILING_OPENERS.sub("", cleaned[: end.start()].rstrip())
        text = extract_text(cleaned)
        if not text:
            continue
        if len(chapters) == limits.chapters:
            raise RejectedEpub(f"EPUB has more than {limits.chapters} chapters")
        text_bytes += len(text.encode("utf-8"))
        if text_bytes > limits.text_bytes:
            raise RejectedEpub(f"EPUB text exceeds {limits.text_bytes // 1_000_000} MB")
        # Counted here, before anything is written or paid for.
        chunks = chunk_words(text)
        chunk_count += len(chunks)
        if chunk_count > limits.chunks:
            raise RejectedEpub(
                f"EPUB yields more than {limits.chunks} passages, the most one book may embed"
            )
        heading = ""
        for tag in ("h1", "h2", "h3"):
            start = cleaned.lower().find(f"<{tag}>")
            end = cleaned.lower().find(f"</{tag}>")
            if 0 <= start < end:
                heading = extract_text(cleaned[start : end + len(tag) + 3]).strip()
                break
        chapters.append(
            ParsedChapter(
                title=clip(heading, TITLE_MAX_CHARS) or f"Chapter {len(chapters) + 1}",
                html=cleaned,
                text=text,
                word_count=len(text.split()),
                chunks=chunks,
                paragraphs=paragraph_texts(cleaned),
            )
        )

    if not chapters:
        raise RejectedEpub("EPUB contains no readable spine chapters")
    return ParsedEpub(
        title=title,
        author=author,
        language=language,
        cover_bytes=cover_bytes,
        chapters=chapters,
    )


# Service clients (lazy imports keep unit tests dependency-free)

def make_redis(settings: Settings):
    import redis

    # socket_timeout must exceed the XREADGROUP BLOCK window, or long polls
    # raise TimeoutError instead of returning empty.
    return redis.Redis.from_url(
        settings.redis_url, decode_responses=True, socket_timeout=30
    )


def make_minio(settings: Settings):
    from minio import Minio

    endpoint = settings.s3_endpoint.replace("http://", "").replace("https://", "")
    secure = settings.s3_endpoint.startswith("https://")
    return Minio(
        endpoint,
        access_key=settings.s3_access_key,
        secret_key=settings.s3_secret_key,
        secure=secure,
        # Without a region the client asks the store for one first; R2
        # expects requests signed for `auto`.
        region=settings.s3_region,
    )


def make_db(settings: Settings):
    import pg8000.dbapi

    # pg8000.dbapi.connect accepts a full URL via the `host` parameter? No:
    # parse DATABASE_URL into parts explicitly.
    from urllib.parse import unquote, urlparse

    parts = urlparse(settings.database_url)
    return pg8000.dbapi.connect(
        user=unquote(parts.username or "baca_user"),
        password=unquote(parts.password or ""),
        host=parts.hostname or "localhost",
        port=parts.port or 5432,
        database=(parts.path or "/project_baca_db").lstrip("/"),
    )


# HTTP helpers (stdlib urllib, no extra dependency)

LLM_MAX_ATTEMPTS = 4
RETRYABLE_HTTP = {429, 500, 502, 503, 504}
RETRY_AFTER_CAP_S = 60.0


def backoff_seconds(retry: int, retry_after: str | None = None, jitter: float = 0.0) -> float:
    """Delay before the n-th retry: 1s, 4s, 9s with up to 20% jitter, or the
    server's Retry-After (capped) when it sent one."""
    if retry_after:
        try:
            return min(RETRY_AFTER_CAP_S, max(0.0, float(retry_after)))
        except ValueError:
            pass
    return float(retry * retry) * (1.0 + max(0.0, min(jitter, 0.2)))


def _post_json(
    url: str,
    payload: dict,
    service: str,
    headers: dict | None = None,
    timeout: int = 60,
    job_id: str = "",
):
    """POSTs JSON to ``service``, retrying transient failures with quadratic
    backoff. Raises :class:`UpstreamError` naming the service.

    Secrets travel only in ``headers``, never in the URL, because
    `HTTPError` keeps the URL and logs or proxies could then leak it."""
    import urllib.error

    body = json.dumps(payload).encode("utf-8")
    last_error = f"{service} unreachable"
    for attempt in range(1, LLM_MAX_ATTEMPTS + 1):
        request = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json", **(headers or {})},
        )
        retry_after = None
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code not in RETRYABLE_HTTP:
                raise UpstreamError(f"{service} rejected the request (HTTP {exc.code})") from exc
            last_error = f"{service} unavailable (HTTP {exc.code})"
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            # A timeout while reading the body is a TimeoutError, not a
            # URLError, and deserves the same retry as a failed connect.
            last_error = f"{service} unreachable"
        if attempt == LLM_MAX_ATTEMPTS:
            break
        delay = backoff_seconds(attempt, retry_after, jitter=random.random() * 0.2)
        LOG.warning(
            "job %s: %s (attempt %d/%d); retrying in %.1fs",
            job_id or "-", last_error, attempt, LLM_MAX_ATTEMPTS, delay,
        )
        time.sleep(delay)
    raise UpstreamError(last_error)


EMBEDDING_SERVICE = "Embedding service"
# EmbeddingGemma's document prompt (no title); the server embeds reader
# queries with "task: search result | query: " (crates/infra/src/ai/embedding.rs).
PASSAGE_PREFIX = "title: none | text: "
# The model and revision scripts/fetch_embedding_model.sh pins; part of the
# digest that lets a resumed job keep the chunks it already embedded.
EMBEDDING_MODEL = "onnx-community/embeddinggemma-300m-ONNX@5090578d9565bb06545b4552f76e6bc2c93e4a66/onnx/model_q4.onnx"


# The model's window, counted with its special tokens and the passage prompt.
EMBED_MAX_TOKENS = 2048


def text_digest(text: str) -> str:
    """Fingerprint of what the model reads for a passage, model included, so
    a vector is reused only for the same text under the same model. A chunk
    stored before digests existed has none and is never reused."""
    return hashlib.sha256(f"{EMBEDDING_MODEL}\n{PASSAGE_PREFIX}{text}".encode("utf-8")).hexdigest()


def count_tokens(texts: list[str], settings: Settings, job_id: str = "") -> list[int]:
    """Tokens the model reads for each passage, from the service's own
    tokenizer (no model run, so a reader's query is not held up)."""
    counts: list[int] = []
    for offset in range(0, len(texts), 32):
        batch = [PASSAGE_PREFIX + text for text in texts[offset : offset + 32]]
        tokens = _post_json(
            settings.embedding_url.rstrip("/") + "/tokenize",
            {"inputs": batch, "add_special_tokens": True},
            EMBEDDING_SERVICE,
            job_id=job_id,
        )
        if not isinstance(tokens, list) or len(tokens) != len(batch):
            raise UpstreamError(f"{EMBEDDING_SERVICE} returned a malformed token count")
        counts.extend(len(t) for t in tokens)
    return counts


def fit_chunks(chunks: list[str], count, limit: int = EMBED_MAX_TOKENS) -> list[str]:
    """Halves, at a word boundary, every chunk the model would truncate, until
    each piece fits; ``count`` maps texts to their token counts.

    shortcut: a single word longer than the window stays whole (the model
    truncates it); split by characters if such text ever appears."""
    fitted: list[str] = []
    for chunk, tokens in zip(chunks, count(chunks)):
        words = chunk.split()
        if tokens <= limit or len(words) < 2:
            fitted.append(chunk)
            continue
        half = len(words) // 2
        fitted.extend(fit_chunks([" ".join(words[:half]), " ".join(words[half:])], count, limit))
    return fitted


def embed_batch(texts: list[str], settings: Settings, job_id: str = "") -> list[list[float]]:
    """Returns one embedding vector per passage from the self-hosted model
    service (text-embeddings-inference).

    One passage per request: the service queues requests in order, so a
    reader's quote search waits behind one passage (about 2.5 s on one CPU)
    instead of a whole batch; throughput is the same, the model is CPU-bound."""
    out: list[list[float]] = []
    for text in texts:
        vectors = _post_json(
            settings.embedding_url.rstrip("/") + "/embed",
            {"inputs": [PASSAGE_PREFIX + text], "normalize": True, "truncate": True},
            EMBEDDING_SERVICE,
            timeout=120,
            job_id=job_id,
        )
        if not isinstance(vectors, list) or len(vectors) != 1:
            raise UpstreamError(f"{EMBEDDING_SERVICE} returned a malformed answer")
        if len(vectors[0]) != settings.embedding_dim:
            raise UpstreamError(
                f"{EMBEDDING_SERVICE} returned {len(vectors[0])} dimensions, not {settings.embedding_dim}"
            )
        out.append([float(v) for v in vectors[0]])
    return out


# Cards and recaps: Claude through the Message Batches API, once per book at
# ingestion. Structured outputs hold every answer to its schema.

ATOMIC_CARDS_PROMPT = """Write the insight cards for this book chapter.
Write every field in the language the chapter is written in (Indonesian for an Indonesian book, English for an English one).
key_concepts: 3-5 short noun phrases. notable_quotes: 1-2 quotes copied verbatim from the chapter; never invent one. historical_context: 2-3 sentences.

CHAPTER:
"""

RECAP_PROMPT = """Summarize ONLY what happens up to and including the current chapter of an ongoing book.
Write every field in the language the book is written in (Indonesian for an Indonesian book, English for an English one).
summary: the events so far in 4-6 sentences. key_characters: their names. spoiler_free_note: one sentence. Never reveal or speculate about later chapters.

CHAPTERS SO FAR (last one is the current chapter):
"""

CARDS_SCHEMA = {
    "type": "object",
    "properties": {
        "key_concepts": {"type": "array", "items": {"type": "string"}},
        "notable_quotes": {"type": "array", "items": {"type": "string"}},
        "historical_context": {"type": "string"},
    },
    "required": ["key_concepts", "notable_quotes", "historical_context"],
    "additionalProperties": False,
}

RECAP_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "key_characters": {"type": "array", "items": {"type": "string"}},
        "spoiler_free_note": {"type": "string"},
    },
    "required": ["summary", "key_characters", "spoiler_free_note"],
    "additionalProperties": False,
}

LLM_SERVICE = "Claude API"
# Written into every request: the model's default effort is not ours to rely on.
LLM_EFFORT = "medium"
# Adaptive thinking counts toward the cap; a card or recap needs far less.
LLM_MAX_TOKENS = 16000


PROMPT_BUDGET_CHARS = 12000
CURRENT_CHAPTER_MIN_CHARS = 4000


def build_recap_input(previous_cards: list[dict], current_text: str, budget: int = PROMPT_BUDGET_CHARS) -> str:
    """Assembles the recap prompt body: one line of key concepts per earlier
    chapter (oldest first), then the current chapter text, trimmed to fit the
    budget. The current chapter keeps at least a few thousand characters; the
    oldest summaries go first when room runs out."""
    lines = []
    for number, cards in enumerate(previous_cards, start=1):
        concepts = [c for c in (cards or {}).get("key_concepts", []) if isinstance(c, str)]
        if concepts:
            lines.append(f"Chapter {number}: " + "; ".join(concepts))
    marker = "\nCURRENT CHAPTER:\n"
    while True:
        head = "\n".join(lines)
        room = budget - len(head) - len(marker)
        if room >= CURRENT_CHAPTER_MIN_CHARS or not lines:
            return head + marker + current_text[: max(0, room)]
        lines.pop(0)


def _llm_call(call):
    """Runs one SDK call; its failures become :class:`UpstreamError` worded
    for the curator. The SDK already retried 429, 5xx, and dropped
    connections twice with backoff."""
    import anthropic

    try:
        return call()
    except anthropic.APIStatusError as exc:
        kind = "unavailable" if exc.status_code == 429 or exc.status_code >= 500 else "rejected the request"
        raise UpstreamError(f"{LLM_SERVICE} {kind} (HTTP {exc.status_code})") from exc
    except anthropic.APIConnectionError as exc:
        raise UpstreamError(f"{LLM_SERVICE} unreachable") from exc
    except anthropic.AnthropicError as exc:
        raise UpstreamError(f"{LLM_SERVICE} client not configured ({type(exc).__name__})") from exc


def make_llm():
    """The Claude client, or a permanent failure the curator can act on when
    the key is missing (the SDK itself would only fail at the first call)."""
    import anthropic

    if not env("ANTHROPIC_API_KEY"):
        raise PermanentJobError("ANTHROPIC_API_KEY is not set; the worker cannot write cards or recaps")
    return _llm_call(lambda: anthropic.Anthropic(max_retries=LLM_MAX_ATTEMPTS - 1, timeout=120.0))


def llm_request(custom_id: str, prompt: str, schema: dict, settings: Settings) -> dict:
    return {
        "custom_id": custom_id,
        "params": {
            "model": settings.llm_model,
            "max_tokens": LLM_MAX_TOKENS,
            "output_config": {
                "effort": LLM_EFFORT,
                "format": {"type": "json_schema", "schema": schema},
            },
            "messages": [{"role": "user", "content": prompt}],
        },
    }


# A cut-off or non-JSON answer gets this many tries before its chapter goes
# without; a refusal is final at once, since asking again would repeat it.
LLM_TRIES_PER_REQUEST = 2


def _classify(item) -> tuple[str, object]:
    """What one batch result means: ("answer", parsed JSON), ("final",
    reason), ("counted", reason) for an answer worth one more try, or
    ("retry", reason) for a request the API did not finish."""
    result = item.result
    if result.type == "errored":
        error = getattr(getattr(result, "error", None), "error", None)
        return "retry", f"errored ({getattr(error, 'type', 'unknown')})"
    if result.type != "succeeded":
        return "retry", result.type  # canceled or expired
    message = result.message
    if message.stop_reason == "refusal":
        return "final", "declined by the model"
    if message.stop_reason == "max_tokens":
        return "counted", "cut off at the token limit"
    text = next((b.text for b in message.content if b.type == "text"), "")
    try:
        return "answer", json.loads(text)
    except ValueError:
        return "counted", "answered without JSON"


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:16]


def _retrieve(client, batch_id: str):
    """The batch, or None once the API no longer knows it."""
    import anthropic

    try:
        return client.messages.batches.retrieve(batch_id)
    except anthropic.NotFoundError:
        return None


def _batch_for(client, redis_client, job_id: str, phase: str, requests: list[dict]) -> str:
    """The batch already running these requests, or a new one. A stored
    batch for other requests is cancelled, best effort, before it costs more."""
    field = f"llm_batch_{phase}"
    digest = _digest(requests)
    stored_digest, _, batch_id = str(redis_client.hget(f"job:{job_id}", field) or "").partition(":")
    if stored_digest == digest and batch_id:
        return batch_id
    if batch_id:
        try:
            client.messages.batches.cancel(batch_id)
        except Exception as exc:  # noqa: BLE001 - an old batch costs money, never correctness
            LOG.warning("job %s: old %s batch %s not cancelled (%s)", job_id, phase, batch_id, type(exc).__name__)
    batch_id = _llm_call(lambda: client.messages.batches.create(requests=requests)).id
    write_job(redis_client, job_id, lambda pipe, key: pipe.hset(key, field, f"{digest}:{batch_id}"))
    LOG.info("job %s: %s batch %s submitted (%d requests)", job_id, phase, batch_id, len(requests))
    return batch_id


def run_batch(
    client, redis_client, job_id: str, phase: str, requests: list[dict], settings: Settings
) -> tuple[dict[str, dict], dict[str, str]]:
    """Runs the requests of one phase through Message Batches. Returns the
    parsed answers by ``custom_id`` and, for the requests given up for good,
    the reason.

    Every result is kept in the job hash under the digest of its request, so
    a retry submits only what is still open: never a request already
    answered or given up. The running batch id is kept too, so a job released
    on shutdown or after a crash polls the same batch instead of paying for
    a second one. Requests the API did not finish fail the phase, with a
    reason the curator desk shows, and go again on the job's retry."""
    key = f"job:{job_id}"
    results_field = f"llm_results_{phase}"
    digests = {r["custom_id"]: _digest(r) for r in requests}
    kept = json.loads(redis_client.hget(key, results_field) or "{}")
    # A result of an earlier, different request (a revised book) is stale.
    results = {cid: entry for cid, entry in kept.items() if entry.get("digest") == digests.get(cid)}
    pending = [r for r in requests if not {"answer", "skip"} & results.get(r["custom_id"], {}).keys()]
    failures: list[str] = []
    if pending:
        batch_id = _batch_for(client, redis_client, job_id, phase, pending)
        # Hours at most (24 h is the API's limit); keep_claimed holds the job
        # meanwhile, and SIGTERM interrupts the sleep.
        while True:
            batch = _llm_call(lambda: _retrieve(client, batch_id))
            if batch is None:
                write_job(redis_client, job_id, lambda pipe, k: pipe.hdel(k, f"llm_batch_{phase}"))
                raise UpstreamError(f"{LLM_SERVICE} no longer has the {phase} batch; the retry submits a new one")
            if batch.processing_status == "ended":
                break
            time.sleep(settings.batch_poll_seconds)

        returned = set()
        for item in _llm_call(lambda: list(client.messages.batches.results(batch_id))):
            cid = item.custom_id
            if cid not in digests:
                continue
            returned.add(cid)
            kind, value = _classify(item)
            entry = {"digest": digests[cid], "tries": results.get(cid, {}).get("tries", 0) + (kind == "counted")}
            if kind == "answer":
                entry["answer"] = value
            elif kind == "final" or entry["tries"] >= LLM_TRIES_PER_REQUEST:
                entry["skip"] = value
            else:
                failures.append(f"{cid.replace('-', ' ')} {phase} {value}")
            results[cid] = entry
        failures += [
            f"{r['custom_id'].replace('-', ' ')} {phase} result missing"
            for r in pending
            if r["custom_id"] not in returned
        ]

        def keep(pipe, k):
            # Results in, batch out, in one MULTI: a crash between the two
            # would otherwise pay for the answered requests again.
            pipe.hset(k, results_field, json.dumps(results))
            pipe.hdel(k, f"llm_batch_{phase}")

        write_job(redis_client, job_id, keep)
    if failures:
        # No ": " in the reason: error tracking keeps a message up to it.
        raise UpstreamError(f"{LLM_SERVICE} failed {len(failures)} of {len(requests)} {phase} ({failures[0]})")
    answers = {cid: entry["answer"] for cid, entry in results.items() if "answer" in entry}
    skipped = {cid: entry["skip"] for cid, entry in results.items() if "skip" in entry}
    return answers, skipped


def summarize_chapters(
    client, redis_client, job_id: str, texts: list[str], settings: Settings
) -> tuple[list[dict | None], dict[int, dict]]:
    """Insight cards for every chapter, then recaps from chapter 2 on. A
    recap reads the key concepts of the chapters before it, so the two run
    as two batches. Returns the cards in chapter order (None for a chapter
    the model declined) and the recaps by chapter number; a chapter given up
    is logged for the curator, and the book publishes without it."""
    card_requests = [
        llm_request(f"chapter-{n}", ATOMIC_CARDS_PROMPT + text[:PROMPT_BUDGET_CHARS], CARDS_SCHEMA, settings)
        for n, text in enumerate(texts, start=1)
    ]
    by_id, skipped_cards = run_batch(client, redis_client, job_id, "cards", card_requests, settings)
    cards = [by_id.get(f"chapter-{n}") for n in range(1, len(texts) + 1)]
    set_job(redis_client, job_id, "summarizing", 88)
    recap_requests = [
        llm_request(
            f"chapter-{n}", RECAP_PROMPT + build_recap_input(cards[: n - 1], texts[n - 1]), RECAP_SCHEMA, settings
        )
        for n in range(2, len(texts) + 1)
    ]
    recaps, skipped_recaps = (
        run_batch(client, redis_client, job_id, "recaps", recap_requests, settings) if recap_requests else ({}, {})
    )
    for phase, skipped in (("cards", skipped_cards), ("recaps", skipped_recaps)):
        for cid, reason in sorted(skipped.items()):
            LOG.warning("job %s: %s %s %s; the book goes out without it", job_id, cid.replace("-", " "), phase, reason)
    return cards, {int(key.split("-", 1)[1]): value for key, value in recaps.items()}


# Pipeline

LOG = logging.getLogger("ingestion")

# Mirrors JOB_TTL_SECS in crates/infra/src/queue.rs.
JOB_TTL_SECONDS = 7 * 24 * 3600


def write_job(redis_client, job_id: str, write):
    """Runs ``write(pipe, key)`` with the hash TTL refreshed in the same
    MULTI: a job hash the server let expire is never recreated without one.
    Returns the reply of the write."""
    key = f"job:{job_id}"
    pipe = redis_client.pipeline()
    write(pipe, key)
    pipe.expire(key, JOB_TTL_SECONDS)
    return pipe.execute()[0]


def set_job(redis_client, job_id: str, status: str, progress: int, error: str = "") -> None:
    fields = {
        "status": status,
        "progress": str(progress),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    fields["error"] = error[:2000]
    write_job(redis_client, job_id, lambda pipe, key: pipe.hset(key, mapping=fields))


# The cover formats an EPUB may carry; SVG, TIFF, JPEG 2000, BMP and the
# rest never reach a decoder.
COVER_FORMATS = ["JPEG", "PNG", "WEBP", "GIF"]
# Pixels decoded for one cover. Past this Pillow refuses at the header,
# before allocating anything, so a small file cannot claim gigabytes.
MAX_COVER_PIXELS = 40_000_000
# Longest edge of a stored cover; JPEGs decode straight to this scale.
COVER_MAX_EDGE = 1600


def convert_cover_to_webp(cover_bytes: bytes) -> bytes:
    """Decodes an untrusted cover and re-encodes it as WebP. Raises on any
    format outside :data:`COVER_FORMATS` or any decompression bomb."""
    import warnings

    from PIL import Image

    Image.MAX_IMAGE_PIXELS = MAX_COVER_PIXELS
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(cover_bytes), formats=COVER_FORMATS) as image:
            image.thumbnail((COVER_MAX_EDGE, COVER_MAX_EDGE))
            canvas = image.convert("RGB")
            buffer = io.BytesIO()
            canvas.save(buffer, format="WEBP", quality=82)
            return buffer.getvalue()


ARCHIVED_ERROR = "Book is archived; it was not republished"
UNTITLED = "Untitled"
MISSING_OBJECT_CODES = {"NoSuchKey", "NoSuchBucket"}


def read_upload(minio_client, bucket: str, path: str) -> bytes:
    from minio.error import S3Error

    try:
        response = minio_client.get_object(bucket, path)
    except S3Error as exc:
        if exc.code in MISSING_OBJECT_CODES:
            raise PermanentJobError("The uploaded EPUB is gone from storage; upload it again") from exc
        raise
    try:
        return response.read()
    finally:
        response.close()
        response.release_conn()


def curator_reason(exc: BaseException) -> str:
    """What the curator desk shows. Only permanent errors are worded for it;
    anything else names its kind, and the worker log keeps the detail."""
    if isinstance(exc, PermanentJobError):
        return str(exc)
    if isinstance(exc, UpstreamError):
        return str(exc)
    return f"Unexpected {type(exc).__name__}; the worker log has the details"


EMBEDDING_MODES = ("local", "colab")


def embedding_mode(fields: dict, settings: Settings) -> str:
    """A job that asks for `embed=local` (the fallback) embeds here whatever
    the worker's mode."""
    return "local" if fields.get("embed") == "local" else settings.embedding_mode


def insert_chunk(cur, book_id: str, chapter_id: str, index: int, text: str, anchor, vector) -> None:
    """One chunk; ``vector`` is a pgvector literal, or None while the passage
    waits for the runner."""
    cur.execute(
        """INSERT INTO book_chunks
           (id, book_id, chapter_id, chunk_index, chunk_text, cfi_range, text_digest, embedding)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s::vector)""",
        (str(uuid.uuid4()), book_id, chapter_id, index, text, anchor, text_digest(text), vector),
    )


def await_runner(conn, cur, redis_client, job_id: str, fields: dict, total: int, waiting: int) -> bool:
    """Records the book as waiting for ``waiting`` of its ``total`` distinct
    passages and commits it with whatever chunks the transaction holds, so
    the runner never leases half a book. A new ingestion of the same book
    starts the row over: count, attempts, and lease. Returns False: the job
    ends here, and the server queues the next one once every vector is in."""
    book_id = fields["book_id"]
    cur.execute(
        """INSERT INTO embedding_jobs (book_id, job_id, storage_path, model, total_chunks, done_chunks)
           VALUES (%s, %s, %s, %s, %s, %s)
           ON CONFLICT (book_id) DO UPDATE SET job_id = EXCLUDED.job_id, storage_path = EXCLUDED.storage_path,
               model = EXCLUDED.model, total_chunks = EXCLUDED.total_chunks, state = 'pending',
               done_chunks = EXCLUDED.done_chunks, attempts = 0, last_error = NULL,
               lease_id = NULL, leased_until = NULL, updated_at = NOW()""",
        (book_id, job_id, fields["storage_path"], EMBEDDING_MODEL, total, total - waiting),
    )
    conn.commit()
    set_job(redis_client, job_id, "awaiting_embedding", 60)
    LOG.info("book %s awaits %d passage vectors", book_id, waiting)
    return False


def known_vectors(cur, digests: list[str]) -> dict[str, str]:
    """Vectors already stored for these digests in any book, as pgvector
    literals. A digest names the model and the text, so its vector holds
    wherever the digest appears: a rerun, a replay, or another edition. A
    chunk without a digest never matches."""
    cur.execute(
        """SELECT DISTINCT ON (text_digest) text_digest, embedding::text
           FROM book_chunks WHERE text_digest = ANY(%s) AND embedding IS NOT NULL""",
        (sorted(set(digests)),),
    )
    return {digest: vector for digest, vector in cur.fetchall()}


def store_chunks(conn, cur, redis_client, settings: Settings, job_id: str, fields: dict, pending: list) -> bool:
    """Writes the book's chunks with their vectors: reused by digest where
    any book has one, the rest computed here in `local` mode and left to the
    runner in `colab` mode. Chunks already stored for the same text are kept
    when they all carry a vector. Returns False when the book now waits for
    the runner."""
    book_id = fields["book_id"]
    rows = [(chunk, text_digest(chunk[2])) for chunk in pending]
    layout = sorted((chapter_id, index, digest) for (chapter_id, index, _, _), digest in rows)
    # A chunk without a digest matches no layout: its vector is re-embedded.
    cur.execute(
        """SELECT chapter_id::text, chunk_index, COALESCE(text_digest, ''), embedding IS NOT NULL
           FROM book_chunks WHERE book_id = %s""",
        (book_id,),
    )
    stored = cur.fetchall()
    conn.commit()
    same_text = sorted((row[0], row[1], row[2]) for row in stored) == layout
    if same_text and all(row[3] for row in stored):
        # A resumed job, or the one the server queued once the runner brought
        # every vector: straight to the batches.
        LOG.info("job %s: %d chunks already embedded", job_id, len(stored))
        return True
    colab = embedding_mode(fields, settings) == "colab"
    total = len({digest for _, _, digest in layout})
    if same_text and colab:
        # The rows stay: the runner may be writing their vectors right now.
        waiting = len({row[2] for row in stored if not row[3]})
        return await_runner(conn, cur, redis_client, job_id, fields, total, waiting)
    # Read before the delete below, so this book's own vectors count too.
    known = known_vectors(cur, [digest for _, digest in rows])
    missing = len({digest for _, digest in rows if digest not in known})
    LOG.info("job %s: %d passages to embed", job_id, missing)
    # A rerun replaces every chunk; the book is not published, so no reader
    # sees it half embedded.
    cur.execute("DELETE FROM book_chunks WHERE book_id = %s", (book_id,))
    if colab:
        for (chapter_id, index, text, anchor), digest in rows:
            insert_chunk(cur, book_id, chapter_id, index, text, anchor, known.get(digest))
        if missing:
            return await_runner(conn, cur, redis_client, job_id, fields, total, missing)
        conn.commit()
        return True
    conn.commit()
    for offset in range(0, len(rows), 20):
        batch = rows[offset : offset + 20]
        # Each new text once, however often the batch repeats it.
        new = {digest: text for (_, _, text, _), digest in batch if digest not in known}
        if new:
            # No transaction is open while the model works.
            vectors = embed_batch(list(new.values()), settings, job_id)
            known.update((d, "[" + ",".join(repr(v) for v in vector) + "]") for d, vector in zip(new, vectors))
        for (chapter_id, index, text, anchor), digest in batch:
            insert_chunk(cur, book_id, chapter_id, index, text, anchor, known[digest])
        conn.commit()
        done = min(offset + 20, len(rows))
        set_job(redis_client, job_id, "embedding", 55 + int(20 * done / len(rows)))
    return True


def process_message(msg_id: str, fields: dict, settings: Settings) -> bool:
    """Runs the full 5-phase pipeline for one stream message (raises on
    failure) and returns whether it published the book.

    No transaction stays open across slow work: metadata, chapters, and each
    embedding batch commit on their own, the Claude batches (up to 24 h) run
    with no database connection at all, and cards, recaps, and the publish
    commit together at the end on a fresh one. Readers see only published books, so the book stays
    invisible until that last commit."""
    import pg8000.dbapi  # noqa: F401  (ensures driver import errors surface here)

    book_id = fields["book_id"]
    storage_path = fields["storage_path"]
    job_id = fields.get("job_id", msg_id)

    redis_client = make_redis(settings)
    minio_client = make_minio(settings)
    conn = make_db(settings)
    cur = conn.cursor()

    try:
        set_job(redis_client, job_id, "parsing", 5)
        epub_bytes = read_upload(minio_client, settings.bucket_epubs, storage_path)
        parsed = parse_epub(epub_bytes, settings.limits)

        # Metadata backfill: fill only blank admin-provided fields.
        cur.execute(
            "SELECT title, author, language, status FROM books WHERE id = %s",
            (book_id,),
        )
        row = cur.fetchone()
        if row is None:
            raise PermanentJobError("The book was deleted before ingestion")
        if row[3] == "archived":
            # A curator archived it; a replay must neither republish it nor
            # spend embeddings on it.
            set_job(redis_client, job_id, "failed", 100, error=ARCHIVED_ERROR)
            LOG.info("book %s is archived; ingestion skipped", book_id)
            return False
        if row[3] == "published":
            # Only a redelivery reaches a published book (the worker died
            # between the publish and the ack). Running it again would empty
            # the live book's chunks for the length of the run.
            set_job(redis_client, job_id, "published", 100)
            LOG.info("book %s is already published; redelivered job acknowledged", book_id)
            return False
        # The catalog shows the book as processing until it publishes; a
        # failure for good hands it back to draft (see fail_job).
        cur.execute(
            "UPDATE books SET status = 'processing', updated_at = NOW() WHERE id = %s AND status = 'draft'",
            (book_id,),
        )
        updates: dict[str, str] = {}
        # A curator who left the title blank gets the EPUB's, or a
        # placeholder rather than an empty title in the catalog.
        if not row[0] or row[0] == "Unknown":
            updates["title"] = parsed.title or UNTITLED
        if (not row[1] or row[1] == "Unknown") and parsed.author:
            updates["author"] = parsed.author
        if not row[2] and parsed.language:
            updates["language"] = parsed.language
        if updates:
            assignments = ", ".join(f"{col} = %s" for col in updates)
            cur.execute(
                f"UPDATE books SET {assignments}, updated_at = NOW() WHERE id = %s",
                (*updates.values(), book_id),
            )

        # Only a cover that decodes and re-encodes is stored; anything else
        # leaves the book on the typographic cover the web draws.
        cover_data = None
        if parsed.cover_bytes:
            try:
                cover_data = convert_cover_to_webp(parsed.cover_bytes)
            except Exception as exc:  # noqa: BLE001 - a bad cover must never kill ingestion
                LOG.warning("cover of %s refused, publishing without one: %s", book_id, exc)
        if cover_data:
            cover_key = f"covers/{book_id}.webp"
            minio_client.put_object(
                settings.bucket_covers,
                cover_key,
                io.BytesIO(cover_data),
                len(cover_data),
                content_type="image/webp",
            )
            cur.execute(
                "UPDATE books SET cover_url = %s, updated_at = NOW() WHERE id = %s",
                (cover_key, book_id),
            )
        # The book row is written only above and at publish. Committing now
        # frees it for the hours of embedding and summaries below: a curator
        # archiving the book meanwhile is not left waiting on this job, and
        # the publish step still leaves an archived book archived.
        conn.commit()

        # Chapters upsert (idempotent across re-runs).
        set_job(redis_client, job_id, "chunking", 30)
        chapter_ids: list[str] = []
        total_words = 0
        for number, chapter in enumerate(parsed.chapters, start=1):
            total_words += chapter.word_count
            cur.execute(
                """INSERT INTO chapters (id, book_id, chapter_number, title, word_count, html_content)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   ON CONFLICT (book_id, chapter_number) DO UPDATE SET
                     title = EXCLUDED.title, word_count = EXCLUDED.word_count,
                     html_content = EXCLUDED.html_content
                   RETURNING id""",
                (
                    str(uuid.uuid4()),
                    book_id,
                    number,
                    chapter.title,
                    chapter.word_count,
                    chapter.html,
                ),
            )
            chapter_ids.append(str(cur.fetchone()[0]))
            write_paragraphs(cur, book_id, number, chapter.paragraphs)

        # The book row is free since the first commit, so a curator may have
        # archived it already; stop before the embeddings and summaries are paid.
        cur.execute("SELECT status FROM books WHERE id = %s", (book_id,))
        current = cur.fetchone()
        if current is not None and current[-1] == "archived":
            conn.rollback()
            set_job(redis_client, job_id, "failed", 100, error=ARCHIVED_ERROR)
            LOG.info("book %s was archived before embedding; ingestion stopped", book_id)
            return False

        # Before any money is spent: a worker without its key fails for good.
        llm = make_llm()

        # Scene chunks of ~300 words, each cut until the model reads all of it.
        pending: list[tuple[str, int, str, str | None]] = []
        for chapter_id, chapter in zip(chapter_ids, parsed.chapters):
            pieces = fit_chunks(chapter.chunks, lambda texts: count_tokens(texts, settings, job_id))
            anchors = chunk_anchors(pieces, chapter.paragraphs)
            for index, (piece, anchor) in enumerate(zip(pieces, anchors)):
                pending.append((chapter_id, index, piece, anchor))
        if not pending:
            raise PermanentJobError("EPUB yields no passages to embed")

        set_job(redis_client, job_id, "embedding", 55)
        if not store_chunks(conn, cur, redis_client, settings, job_id, fields, pending):
            return False

        # Archived while the model worked: the batches would be paid for nothing.
        cur.execute("SELECT status FROM books WHERE id = %s", (book_id,))
        current = cur.fetchone()
        conn.commit()
        if current is not None and current[-1] == "archived":
            set_job(redis_client, job_id, "failed", 100, error=ARCHIVED_ERROR)
            LOG.info("book %s was archived before its summaries; ingestion stopped", book_id)
            return False
        # The batches may run a day; Postgres may restart meanwhile, so the
        # publish below opens a connection of its own.
        cur.close()
        conn.close()

        # Atomic cards + spoiler-free recaps, written by Claude in two batches
        # while no connection is held; a released job resumes them.
        set_job(redis_client, job_id, "summarizing", 80)
        cards, recaps = summarize_chapters(
            llm, redis_client, job_id, [chapter.text for chapter in parsed.chapters], settings
        )
        conn = make_db(settings)
        cur = conn.cursor()
        # Cards, recaps, and the publish commit as one short transaction, so
        # a retry upserts the same rows (uq_tldr_cache) and never doubles them.
        upsert ="""INSERT INTO tldr_cache (id, book_id, chapter_id, recap_type, content_json, model_version)
                   VALUES (%s, %s, %s, %s, %s::jsonb, %s)
                   ON CONFLICT ON CONSTRAINT uq_tldr_cache DO UPDATE
                       SET content_json = EXCLUDED.content_json,
                           model_version = EXCLUDED.model_version,
                           created_at = NOW()"""
        for number, (chapter_id, chapter_cards) in enumerate(zip(chapter_ids, cards), start=1):
            # A chapter the model declined has no row; the reader shows none.
            rows = [("chapter_atomic_cards", chapter_cards)] if chapter_cards is not None else []
            if number in recaps:  # recaps start at chapter 2
                rows.append(("chapter_recap", recaps[number]))
            for recap_type, content in rows:
                cur.execute(
                    upsert,
                    (str(uuid.uuid4()), book_id, chapter_id, recap_type, json.dumps(content), settings.llm_model),
                )
        set_job(redis_client, job_id, "summarizing", 95)

        # The word count marks a finished ingestion even for a book archived
        # meanwhile, so a curator can restore it; only the status waits on
        # the archive.
        minutes = max(1, total_words // 200)
        cur.execute(
            """UPDATE books SET total_words = %s, estimated_reading_minutes = %s, updated_at = NOW()
               WHERE id = %s""",
            (total_words, minutes, book_id),
        )
        cur.execute(
            "UPDATE books SET status = 'published' WHERE id = %s AND status <> 'archived'",
            (book_id,),
        )
        published = cur.rowcount > 0
        conn.commit()
        if not published:
            set_job(redis_client, job_id, "failed", 100, error=ARCHIVED_ERROR)
            LOG.info("book %s was archived during ingestion; left archived", book_id)
            return False
        set_job(redis_client, job_id, "published", 100)
        LOG.info("book %s published (%d words)", book_id, total_words)
        return True
    finally:
        try:
            cur.close()
        except Exception:  # noqa: BLE001 - cleanup must not mask pipeline errors
            pass
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


# Rows per INSERT when writing paragraphs: one statement per paragraph
# would cost a round trip each for books of tens of thousands.
PARAGRAPH_BATCH = 500


def write_paragraphs(cur, book_id: str, chapter_number: int, paragraphs: list[str]) -> None:
    """Replaces the indexed paragraphs of one chapter (re-ingestion and the
    backfill both rewrite them whole)."""
    cur.execute(
        "DELETE FROM chapter_paragraphs WHERE book_id = %s AND chapter_number = %s",
        (book_id, chapter_number),
    )
    rows = [(n, text) for n, text in enumerate(paragraphs, start=1)]
    for offset in range(0, len(rows), PARAGRAPH_BATCH):
        batch = rows[offset : offset + PARAGRAPH_BATCH]
        values = ", ".join(["(%s, %s, %s, %s, %s)"] * len(batch))
        params = [
            v for n, text in batch for v in (book_id, chapter_number, n, text, fold_for_search(text))
        ]
        cur.execute(
            f"INSERT INTO chapter_paragraphs (book_id, chapter_number, n, text, folded) VALUES {values}",
            params,
        )


def backfill_paragraphs(settings: Settings) -> int:
    """Indexes the paragraphs of every chapter from its stored HTML and
    anchors its stored chunks on them, for books ingested before either
    existed; the embeddings are kept, nothing is paid again. Returns
    chapters done."""
    conn = make_db(settings)
    try:
        cur = conn.cursor()
        cur.execute("SELECT DISTINCT book_id FROM chapters")
        books = [str(row[0]) for row in cur.fetchall()]
        done = 0
        # One book's HTML in memory and one transaction per book: a large
        # library neither loads whole nor holds its locks until the end.
        for book_id in books:
            done += backfill_book(cur, book_id)
            conn.commit()
        return done
    finally:
        conn.close()


def backfill_book(cur, book_id: str) -> int:
    """Indexes one book's paragraphs and anchors its chunks. Returns chapters done."""
    cur.execute(
        "SELECT id, chapter_number, html_content FROM chapters WHERE book_id = %s ORDER BY chapter_number",
        (book_id,),
    )
    chapters = cur.fetchall()
    for chapter_id, chapter_number, html_content in chapters:
        paragraphs = paragraph_texts(html_content or "")
        write_paragraphs(cur, book_id, chapter_number, paragraphs)
        cur.execute(
            "SELECT id, chunk_text FROM book_chunks WHERE chapter_id = %s ORDER BY chunk_index",
            (str(chapter_id),),
        )
        chunks = cur.fetchall()
        anchors = chunk_anchors([text for _, text in chunks], paragraphs)
        for (chunk_id, _), anchor in zip(chunks, anchors):
            cur.execute("UPDATE book_chunks SET cfi_range = %s WHERE id = %s", (anchor, str(chunk_id)))
    return len(chapters)


# Consumer loop

# Runs of one job before it is dead-lettered, crashes included.
MAX_ATTEMPTS = 3


class WorkerShutdown(BaseException):
    """Raised from the SIGTERM/SIGINT handler. A BaseException so the
    pipeline's `except Exception` guards cannot swallow it."""


def _raise_shutdown(signum, _frame) -> None:
    raise WorkerShutdown(signal.Signals(signum).name)


# The container healthcheck (`worker.py --healthcheck`) reads this file's age:
# the idle loop touches it every few seconds, a running job's claim refresh
# at least once a minute.
HEARTBEAT_FILE = Path(tempfile.gettempdir()) / "rotaria-worker.alive"
HEARTBEAT_MAX_AGE_S = 120.0


def mark_alive() -> None:
    try:
        HEARTBEAT_FILE.touch()
    except OSError:
        pass  # Ingestion goes on; the healthcheck reports the worker unhealthy.


def is_alive() -> bool:
    try:
        age = time.time() - HEARTBEAT_FILE.stat().st_mtime
    except OSError:
        return False
    return age <= HEARTBEAT_MAX_AGE_S


HEARTBEAT_PING_EVERY_S = 300.0
_last_ping: float | None = None


def ping_heartbeat(redis_client, settings: Settings) -> None:
    """Tells the dead-man check the worker is alive, at most every five
    minutes, and fails it while dead letters wait for the curator. The body
    carries only the DLQ length; a missed ping is logged and never stops
    ingestion."""
    global _last_ping
    now = time.monotonic()
    if not settings.heartbeat_url or (
        _last_ping is not None and now - _last_ping < HEARTBEAT_PING_EVERY_S
    ):
        return
    # Set before the attempt: a dead URL is not retried on every loop turn.
    _last_ping = now
    try:
        # Without Redis the worker cannot work, so no ping goes out at all.
        dlq = int(redis_client.xlen(settings.dlq_stream))
        url = settings.heartbeat_url.rstrip("/") + ("/fail" if dlq else "")
        body = f"dlq_length={dlq}".encode()
        urllib.request.urlopen(urllib.request.Request(url, data=body), timeout=10).close()
    except Exception as exc:  # noqa: BLE001 - the ping is best effort
        LOG.warning("heartbeat ping failed: %s", exc)


def claim_heartbeat_seconds(reclaim_idle_ms: int) -> float:
    """Refresh often enough that an entry never looks idle to `XAUTOCLAIM`."""
    return max(0.2, min(60.0, reclaim_idle_ms / 3000))


@contextmanager
def keep_claimed(redis_client, settings: Settings, consumer: str, msg_id: str):
    """Keeps a stream entry claimed while its job runs.

    `XAUTOCLAIM` measures idle time from the last delivery, and a long book
    outlives `RECLAIM_IDLE_MS`; without a refresh another replica would take
    the entry mid-job and ingest it twice. `XCLAIM ... JUSTID` resets the
    idle time without counting a delivery."""
    stop = threading.Event()
    interval = claim_heartbeat_seconds(settings.reclaim_idle_ms)

    def beat() -> None:
        while not stop.wait(interval):
            mark_alive()
            ping_heartbeat(redis_client, settings)
            try:
                redis_client.xclaim(
                    settings.stream, settings.group, consumer, 0, [msg_id], justid=True
                )
            except Exception as exc:  # noqa: BLE001 - a missed beat is retried
                LOG.warning("claim refresh for %s failed: %s", msg_id, exc)

    thread = threading.Thread(target=beat, name=f"claim-{msg_id}", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=5)


def reclaim_idle(
    redis_client, settings: Settings, consumer: str, cursor: str = "0-0"
) -> tuple[list, str]:
    """Takes over the next entry idle past `RECLAIM_IDLE_MS` (dead-worker
    recovery), scanning the pending list from ``cursor``; returns the entries
    and the cursor for the next call, which wraps to ``0-0`` after a pass.

    One entry at a time on purpose: a batch would leave the rest idle behind
    the first job, and another replica would take and ingest them twice.
    Redis 7+ and Valkey answer with three values (cursor, entries, deleted ids)."""
    try:
        reply = redis_client.xautoclaim(
            settings.stream,
            settings.group,
            consumer,
            min_idle_time=settings.reclaim_idle_ms,
            start_id=cursor,
            count=1,
        )
    except Exception as exc:  # noqa: BLE001 - reclaim is best-effort
        LOG.warning("xautoclaim failed: %s", exc)
        return [], "0-0"
    if not reply or len(reply) < 2:
        return [], "0-0"
    return list(reply[1]), str(reply[0])


def release_job(redis_client, job_id: str) -> None:
    """Hands an interrupted job back: the attempt does not count, the entry
    stays pending for another worker, and the curator sees it queued."""
    write_job(redis_client, job_id, lambda pipe, key: pipe.hincrby(key, "attempts", -1))
    set_job(redis_client, job_id, "queued", 0)

# Mirrors MAX_ATTEMPTS in crates/infra/src/repositories/embedding_repository.rs:
# leases a book may end badly before the runner stops taking it.
LEASE_MAX_ATTEMPTS = 3
FALLBACK_SWEEP_EVERY_S = 60.0
# Books one sweep hands over, so a long backlog never stalls the loop.
FALLBACK_SWEEP_LIMIT = 20

FALLBACK_SQL = """
    WITH due AS (
        SELECT j.book_id FROM embedding_jobs j JOIN books b ON b.id = j.book_id
        WHERE b.status = 'processing' AND j.state = 'pending'
          AND (j.lease_id IS NULL OR j.leased_until < NOW())
          AND (j.attempts >= %s OR j.created_at < NOW() - make_interval(mins => %s))
        ORDER BY j.created_at
        FOR UPDATE OF j SKIP LOCKED
        LIMIT 1)
    UPDATE embedding_jobs j SET state = 'fallback', lease_id = NULL, leased_until = NULL, updated_at = NOW()
    FROM due WHERE j.book_id = due.book_id
    RETURNING j.book_id::text, j.storage_path, j.attempts
"""


def publish_local_job(redis_client, settings: Settings, book_id: str, storage_path: str) -> str:
    """Queues a job that embeds the book here, shaped as the server's
    `publish_local_embedding_job` in crates/infra/src/queue.rs. The hash
    goes first: if the XADD fails, only an unreferenced hash is left."""
    job_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    hash_fields = {"status": "queued", "progress": "0", "book_id": book_id,
                   "storage_path": storage_path, "created_at": now, "updated_at": now}
    write_job(redis_client, job_id, lambda pipe, key: pipe.hset(key, mapping=hash_fields))
    redis_client.xadd(
        settings.stream,
        {"book_id": book_id, "storage_path": storage_path, "job_id": job_id,
         "timestamp": now, "embed": "local"},
        maxlen=settings.stream_maxlen,
        approximate=True,
    )
    return job_id


def sweep_embedding_fallback(redis_client, settings: Settings) -> int:
    """Hands each book that waited past `EMBED_FALLBACK_AFTER_MIN`, or whose
    leases failed LEASE_MAX_ATTEMPTS times, to this worker's embedder. A
    book under a live lease stays the runner's. One book per transaction,
    committed only once its job is queued: Redis down rolls it back and the
    next sweep tries again. Returns the books handed over."""
    if settings.fallback_after_min <= 0:
        return 0
    handed = 0
    try:
        conn = make_db(settings)
    except Exception as exc:  # noqa: BLE001 - the next sweep tries again
        LOG.warning("embedding fallback sweep skipped: %s", exc)
        return 0
    try:
        cur = conn.cursor()
        while handed < FALLBACK_SWEEP_LIMIT:
            cur.execute(FALLBACK_SQL, (LEASE_MAX_ATTEMPTS, settings.fallback_after_min))
            row = cur.fetchone()
            if row is None:
                conn.commit()
                break
            book_id, storage_path, attempts = row
            try:
                job_id = publish_local_job(redis_client, settings, book_id, storage_path)
            except Exception as exc:  # noqa: BLE001 - rolled back, retried next sweep
                conn.rollback()
                LOG.warning("book %s not handed to the local embedder: %s", book_id, exc)
                break
            conn.commit()
            handed += 1
            reason = "attempts" if attempts >= LEASE_MAX_ATTEMPTS else "deadline"
            LOG.info("book %s falls back to the local embedder (%s), job %s", book_id, reason, job_id)
    except Exception as exc:  # noqa: BLE001 - the loop must keep serving the stream
        LOG.warning("embedding fallback sweep failed: %s", exc)
    finally:
        # Closing without a commit rolls back whatever was still open.
        with suppress(Exception):
            conn.close()
    return handed


def ensure_group(redis_client, settings: Settings) -> None:
    try:
        redis_client.xgroup_create(
            settings.stream, settings.group, id="0", mkstream=True
        )
    except Exception as exc:  # noqa: BLE001 - BUSYGROUP means "already exists"
        if "BUSYGROUP" not in str(exc):
            raise


def run(once: bool = False, settings: Settings | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    settings = settings or Settings()
    redis_client = make_redis(settings)
    ensure_group(redis_client, settings)
    consumer = f"{socket.gethostname()}-{os.getpid()}"
    processed = 0
    # `docker stop` sends SIGTERM and kills ten seconds later; raising here
    # interrupts even a blocking HTTP call or a batch poll, so the job is
    # released in time (its batch id stays in the job hash for the next run).
    signal.signal(signal.SIGTERM, _raise_shutdown)
    signal.signal(signal.SIGINT, _raise_shutdown)

    # Reclaim runs every turn, before new work, and its cursor walks the
    # pending list: one entry failing for good cannot hold the rest back.
    cursor = "0-0"
    next_sweep = 0.0
    while True:
        mark_alive()
        ping_heartbeat(redis_client, settings)
        if time.monotonic() >= next_sweep:
            next_sweep = time.monotonic() + FALLBACK_SWEEP_EVERY_S
            sweep_embedding_fallback(redis_client, settings)
        entries, cursor = reclaim_idle(redis_client, settings, consumer, cursor)
        if not entries:
            try:
                messages = redis_client.xreadgroup(
                    settings.group, consumer, {settings.stream: ">"}, count=1, block=5000
                )
            except Exception as exc:  # noqa: BLE001 - stalled/blocked read: retry loop
                LOG.warning("stream read stalled (%s); retrying", exc)
                if once:
                    break
                continue
            entries = [entry for _, batch in (messages or []) for entry in batch]
        if not entries:
            if once:
                break
            continue
        for msg_id, fields in entries:
            if handle_entry(redis_client, settings, consumer, msg_id, fields):
                processed += 1
            if once:
                return 0
    return processed


def handle_entry(redis_client, settings: Settings, consumer: str, msg_id: str, fields) -> bool:
    """Runs one stream entry to an end: published, retried later, or failed
    for good. Returns whether it published."""
    if not fields:
        # The entry's payload was deleted (XDEL) while it sat pending.
        redis_client.xack(settings.stream, settings.group, msg_id)
        return False
    job_id = fields.get("job_id", msg_id)
    try:
        attempts = int(
            write_job(redis_client, job_id, lambda pipe, key: pipe.hincrby(key, "attempts", 1))
        )
    except (TypeError, ValueError):
        attempts = 0
    if attempts > MAX_ATTEMPTS:
        # Earlier attempts never reached an except clause: the process was
        # killed (OOM, SIGKILL) mid-job. A fourth run would only die again.
        reason = f"The worker stopped {MAX_ATTEMPTS} times while ingesting this book"
        report_job_failure(job_id, message=reason)
        fail_job(redis_client, settings, msg_id, fields, reason)
        return False
    try:
        with keep_claimed(redis_client, settings, consumer, msg_id):
            published = process_message(msg_id, fields, settings)
    except WorkerShutdown:
        release_job(redis_client, job_id)
        LOG.info("shutdown: job %s released unacknowledged", job_id)
        raise
    except PermanentJobError as exc:
        LOG.warning("job %s failed for good: %s", job_id, exc)
        report_job_failure(job_id, exc)
        fail_job(redis_client, settings, msg_id, fields, curator_reason(exc))
        return False
    except Exception as exc:  # noqa: BLE001 - worker must survive bad jobs
        LOG.exception("job %s failed: %s", job_id, exc)
        report_job_failure(job_id, exc)
        if attempts >= MAX_ATTEMPTS:
            fail_job(redis_client, settings, msg_id, fields, curator_reason(exc))
        else:
            # Left unacknowledged: reclaim retries it once it is idle.
            set_job(
                redis_client, job_id, "queued", 0,
                error=curator_reason(exc),
            )
        return False
    redis_client.xack(settings.stream, settings.group, msg_id)
    return published


def fail_job(redis_client, settings: Settings, msg_id: str, fields: dict, reason: str) -> None:
    """Ends a job for good: dead letter first, so a crash before the ack
    leaves it pending rather than lost."""
    job_id = fields.get("job_id", msg_id)
    # A crash between this dead letter and the ack below redelivers the
    # entry; the job already failed, so a second letter would only double a
    # replay.
    if redis_client.hget(f"job:{job_id}", "status") != "failed":
        dead_letter(redis_client, settings, job_id, fields.get("book_id", ""), reason)
    set_job(redis_client, job_id, "failed", 100, error=reason)
    return_to_draft(settings, fields.get("book_id", ""))
    redis_client.xack(settings.stream, settings.group, msg_id)


def return_to_draft(settings: Settings, book_id: str) -> None:
    """A book whose job failed for good is no longer processing, and the
    chunks its run committed go with it, so neither the vector index, the
    curator's chunk count, nor the runner's queue keeps them. Chapters stay
    (reading progress may hold one); a replay rewrites them. Best effort:
    the dead letter already holds the failure, and a replay moves it again."""
    if not book_id:
        return
    try:
        conn = make_db(settings)
        try:
            cur = conn.cursor()
            cur.execute(
                "UPDATE books SET status = 'draft', updated_at = NOW() WHERE id = %s AND status = 'processing'",
                (book_id,),
            )
            if cur.rowcount > 0:
                cur.execute("DELETE FROM book_chunks WHERE book_id = %s", (book_id,))
                cur.execute("DELETE FROM embedding_jobs WHERE book_id = %s", (book_id,))
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - must not undo the dead letter
        LOG.warning("book %s left processing: %s", book_id, exc)


def dead_letter(redis_client, settings: Settings, job_id: str, book_id: str, reason: str) -> None:
    redis_client.xadd(
        settings.dlq_stream,
        {"job_id": job_id, "book_id": book_id, "error": reason[:2000]},
        maxlen=settings.stream_maxlen,
        approximate=True,
    )


# Error tracking: Sentry when SENTRY_DSN is set, off otherwise.

_error_tracking = False


SENTRY_REASON_CHARS = 120


def short_reason(text: str) -> str:
    """The head of an error message: up to the first ": ", where messages
    put their detail (a model reply, a response body), and at most
    SENTRY_REASON_CHARS characters."""
    return text.split(": ", 1)[0][:SENTRY_REASON_CHARS]


def scrub_event(event: dict, _hint: dict) -> dict:
    """Keeps an event to the exception kind, a short reason, and its job id:
    no request, log breadcrumbs, extra data, user, frame locals, or message
    detail, any of which could hold book text or a model request or reply."""
    for key in ("request", "breadcrumbs", "extra", "user"):
        event.pop(key, None)
    if isinstance(event.get("message"), str):
        event["message"] = short_reason(event["message"])
    for exception in (event.get("exception") or {}).get("values") or []:
        if isinstance(exception.get("value"), str):
            exception["value"] = short_reason(exception["value"])
        for frame in (exception.get("stacktrace") or {}).get("frames") or []:
            frame.pop("vars", None)
    return event


def init_error_tracking(transport=None) -> bool:
    """Starts Sentry when SENTRY_DSN is set. Only exceptions reported by
    report_job_failure leave the process: log records raise no events and
    leave no breadcrumbs."""
    global _error_tracking
    dsn = env("SENTRY_DSN")
    if not dsn:
        return False
    import sentry_sdk
    from sentry_sdk.integrations.logging import LoggingIntegration

    sentry_sdk.init(
        dsn=dsn,
        environment=env("APP_ENV", "development"),
        # sentry-sdk 3 collects user info, headers and gen_ai prompts (book text) unless each is switched off.
        data_collection={
            "user_info": False,
            "cookies": {"mode": "off"},
            "http_headers": {"request": {"mode": "off"}},
            "http_bodies": [],
            "url_query_params": {"mode": "off"},
            "gen_ai": {"inputs": False, "outputs": False},
            "database_query_data": False,
            "queues": False,
            "stack_frame_variables": False,
        },
        max_request_body_size="never",
        integrations=[LoggingIntegration(level=None, event_level=None)],
        before_breadcrumb=lambda _crumb, _hint: None,
        before_send=scrub_event,
        transport=transport,
    )
    _error_tracking = True
    return True


def report_job_failure(job_id: str, exc: BaseException | None = None, message: str = "") -> None:
    """Sends a failed job to Sentry tagged with its job id."""
    if not _error_tracking:
        return
    import sentry_sdk

    with sentry_sdk.new_scope() as scope:
        scope.set_tag("job_id", job_id)
        if exc is not None:
            sentry_sdk.capture_exception(exc)
        else:
            sentry_sdk.capture_message(message, level="error")


def main() -> None:
    if "--healthcheck" in sys.argv[1:]:
        sys.exit(0 if is_alive() else 1)
    mode = Settings().embedding_mode
    if mode not in EMBEDDING_MODES:
        sys.exit(f"EMBEDDING_MODE must be one of {', '.join(EMBEDDING_MODES)}, not {mode!r}")
    init_error_tracking()
    if "--backfill-paragraphs" in sys.argv[1:]:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        LOG.info("indexed the paragraphs of %d chapters", backfill_paragraphs(Settings()))
        return
    try:
        sys.exit(run(once="--once" in sys.argv[1:]))
    except WorkerShutdown as reason:
        LOG.info("worker stopped by %s", reason)
        sys.exit(0)


if __name__ == "__main__":
    main()
