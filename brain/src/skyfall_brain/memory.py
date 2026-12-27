"""Typed local destinations and workflows. The fast path uses a name index in RAM."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit

from .config import default_config_path

_MAX_NAME_WORDS = 8
_MAX_PAYLOAD = 48_000
_RECENT_LIFETIME = 30 * 86400
_RECENT_LIMIT = 25
_WORDS = re.compile(r"[\w-]+", re.UNICODE)
_INVOKE = re.compile(r"^(?:please )?(?:(open|go to|run|use) )?(?:my )?(.+)$", re.I)
_TEACH = re.compile(r"^(?:please )?watch and learn(?: this(?: workflow)?| how (I .{1,175}))?$", re.I)
_SAVE_LESSON = re.compile(r"^save this(?: workflow)? as (.+)$", re.I)
_MARK = re.compile(r"^mark this step(?: as |: )(.+)$", re.I)


def name_key(name: str) -> str:
    return " ".join(_WORDS.findall(name.casefold()))


def validate_name(name: str) -> str:
    name = name.strip().strip('"“”')
    key = name_key(name)
    if not key or len(name) > 72 or len(key.split()) > _MAX_NAME_WORDS:
        raise ValueError("Use a short name for the shortcut or workflow.")
    if key in {"stop", "cancel", "escape", "again", "more", "done", "watch and learn"}:
        raise ValueError("Choose a name that is different from a built-in command.")
    return name


def clean_request(text: str) -> str:
    return " ".join(text.strip().rstrip(".!?").split())


def lesson_start(text: str) -> str | None:
    script = _TEACH.fullmatch(clean_request(text))
    return (script[1] or "") if script else None


def lesson_save(text: str) -> str | None:
    script = _SAVE_LESSON.fullmatch(clean_request(text))
    return script[1] if script else None


def lesson_mark(text: str) -> str | None:
    script = _MARK.fullmatch(clean_request(text))
    return script[1] if script else None


def web_url(text: str, *, allow_domain: bool = False) -> str | None:
    url = text.strip().strip('"“”')
    if allow_domain and "://" not in url and re.match(r"^[\w-]+(?:\.[\w-]+)+(?::\d+)?(?:[/?#]|$)", url):
        url = "https://" + url
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme in ("http", "https") and parts.hostname and not (parts.username or parts.password):
            return url
    except ValueError:
        pass
    return None


@dataclass(frozen=True, slots=True)
class SavedMemory:
    name: str
    kind: str
    value: dict[str, Any]
    revision: int = 1


_SCHEMA = """
CREATE TABLE IF NOT EXISTS destinations (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL,
    UNIQUE(kind, payload)
);
CREATE TABLE IF NOT EXISTS aliases (
    key TEXT PRIMARY KEY, name TEXT NOT NULL, destination INTEGER NOT NULL REFERENCES destinations(id),
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS revisions (
    key TEXT NOT NULL REFERENCES aliases(key) ON UPDATE CASCADE ON DELETE CASCADE,
    revision INTEGER NOT NULL, destination INTEGER NOT NULL REFERENCES destinations(id),
    PRIMARY KEY(key, revision)
);
CREATE TABLE IF NOT EXISTS preferences (name TEXT PRIMARY KEY, enabled INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS recents (
    destination INTEGER PRIMARY KEY REFERENCES destinations(id),
    scope TEXT NOT NULL, name TEXT NOT NULL, used REAL NOT NULL
);
"""


class LocalMemory:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_config_path().with_name("memory.sqlite3")
        self._index: dict[str, str] = {}
        self._ready = False
        self._prime_task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self.recents_enabled = False

    def prime(self) -> None:
        """Read the name index off the desktop event loop. A new install creates no file."""
        if not self._ready and self._prime_task is None:
            self._prime_task = asyncio.create_task(self._load())

    async def ready(self) -> None:
        self.prime()
        if self._prime_task is not None:
            await asyncio.shield(self._prime_task)

    async def _load(self) -> None:
        async with self._lock:
            try:
                self._index, self.recents_enabled = await asyncio.to_thread(self._read_index)
            except (OSError, sqlite3.Error) as exc:
                print(f"[skyfall-memory] could not load local shortcuts: {type(exc).__name__}", flush=True)
            finally:
                self._ready = True

    @contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        if write:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if not self.path.exists():
                try:
                    self.path.touch(mode=0o600, exist_ok=False)
                except FileExistsError:
                    pass
        db = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode={'rw' if write else 'ro'}", uri=True, timeout=0.6)
        try:
            db.execute("PRAGMA foreign_keys = ON")
            if write:
                db.executescript(_SCHEMA)
            with db:
                yield db
        finally:
            db.close()

    def _read_index(self) -> tuple[dict[str, str], bool]:
        if not self.path.is_file():
            return {}, False
        with self._connect() as db:
            aliases = dict(db.execute("SELECT key, name FROM aliases"))
            enabled = db.execute("SELECT enabled FROM preferences WHERE name = 'recents'").fetchone()
            return aliases, bool(enabled and enabled[0])

    async def invocation(self, text: str) -> tuple[SavedMemory | None, str]:
        """Exact phrases only. A longer request uses references() as planner data."""
        if not self._index:
            return None, ""
        request = clean_request(text)
        head, sep, argument = request.partition(" with ")
        match = _INVOKE.fullmatch(head)
        if match is None:
            return None, ""
        verb, spoken_name = match.groups()
        key = name_key(spoken_name)
        if not key or len(key.split()) > _MAX_NAME_WORDS:
            return None, ""
        if key not in self._index:
            return None, ""
        record = await self.get(key)
        if record is None or (verb and verb.casefold() == "run" and record.kind != "workflow"):
            return None, ""
        if sep and record.kind != "workflow":
            return None, ""
        return record, argument

    def reference_keys(self, text: str) -> list[str]:
        if not self._index:
            return []
        words = _WORDS.findall(text.casefold())
        keys: list[str] = []
        for i in range(len(words)):
            for n in range(min(_MAX_NAME_WORDS, len(words) - i), 0, -1):
                key = " ".join(words[i:i + n])
                if key in self._index and key not in keys:
                    keys.append(key)
                    if len(keys) == 3:
                        return keys
                    break
        return keys

    def _get_many(self, keys: list[str]) -> list[SavedMemory]:
        if not keys or not self.path.is_file():
            return []
        with self._connect() as db:
            return [SavedMemory(name, kind, json.loads(payload), version) for name, kind, payload, version in db.execute(
                f"SELECT a.name,d.kind,d.payload,a.revision FROM aliases a JOIN destinations d ON d.id=a.destination "
                f"WHERE a.key IN ({','.join('?' for _ in keys)})", keys,
            )]

    async def get(self, key: str) -> SavedMemory | None:
        rows = await asyncio.to_thread(self._get_many, [name_key(key)])
        return rows[0] if rows else None

    async def references(self, text: str) -> list[SavedMemory]:
        keys = self.reference_keys(text)
        return await asyncio.to_thread(self._get_many, keys) if keys else []

    def names(self) -> list[str]:
        return sorted(self._index.values(), key=str.casefold)

    @staticmethod
    def _destination(db: sqlite3.Connection, kind: str, value: dict[str, Any]) -> int:
        payload = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        if len(payload.encode("utf-8")) > _MAX_PAYLOAD:
            raise ValueError("The workflow is too large. Save it in smaller parts.")
        db.execute("INSERT OR IGNORE INTO destinations(kind, payload) VALUES (?, ?)", (kind, payload))
        return db.execute("SELECT id FROM destinations WHERE kind=? AND payload=?", (kind, payload)).fetchone()[0]

    @staticmethod
    def _prune_destinations(db: sqlite3.Connection) -> None:
        db.execute("DELETE FROM destinations WHERE id NOT IN (SELECT destination FROM aliases UNION "
                   "SELECT destination FROM revisions UNION SELECT destination FROM recents)")

    def _save(self, name: str, kind: str, value: dict[str, Any], replace: bool,
              expected_revision: int | None) -> SavedMemory:
        if kind not in {"url", "path", "chat", "app", "workflow"}:
            raise ValueError("Unsupported shortcut type.")
        key = name_key(name)
        with self._connect(write=True) as db:
            existing = db.execute("SELECT revision,destination FROM aliases WHERE key=?", (key,)).fetchone()
            if expected_revision is not None and (existing is None or existing[0] != expected_revision):
                raise ValueError("The saved workflow changed before the repair was approved. Run it again.")
            destination = self._destination(db, kind, value)
            revision = 1
            if existing:
                revision, old = existing
                if old == destination:
                    return SavedMemory(name, kind, value, revision)
                if not replace:
                    raise ValueError(f'“{name}” already exists. Say “update alias {name} to …” to replace it.')
                db.execute("INSERT INTO revisions VALUES (?,?,?)", (key, revision, old))
                revision += 1
                db.execute("UPDATE aliases SET name=?,destination=?,revision=? WHERE key=?",
                           (name, destination, revision, key))
                db.execute("DELETE FROM revisions WHERE key=? AND revision<=?", (key, revision - 5))
                self._prune_destinations(db)
            else:
                db.execute("INSERT INTO aliases VALUES (?,?,?,?)", (key, name, destination, revision))
        return SavedMemory(name, kind, value, revision)

    async def save(self, name: str, kind: str, value: dict[str, Any], *, replace: bool = False,
                   expected_revision: int | None = None) -> SavedMemory:
        name = validate_name(name)
        await self.ready()
        async with self._lock:
            result = await asyncio.to_thread(self._save, name, kind, value, replace, expected_revision)
            self._index[name_key(name)] = result.name
            return result

    def _rename_or_forget(self, key: str, name: str | None) -> bool:
        if not self.path.is_file():
            return False
        with self._connect(write=True) as db:
            if name is not None:
                try:
                    return bool(db.execute("UPDATE aliases SET key=?,name=? WHERE key=?",
                                           (name_key(name), name, key)).rowcount)
                except sqlite3.IntegrityError:
                    raise ValueError(f'“{name}” already exists.') from None
            deleted = bool(db.execute("DELETE FROM aliases WHERE key=?", (key,)).rowcount)
            self._prune_destinations(db)
            return deleted

    async def rename_or_forget(self, old_name: str, name: str | None = None) -> bool:
        if name is not None:
            name = validate_name(name)
        await self.ready()
        key = name_key(old_name)
        async with self._lock:
            changed = await asyncio.to_thread(self._rename_or_forget, key, name)
            if changed:
                self._index.pop(key, None)
                if name is not None:
                    self._index[name_key(name)] = name
            return changed

    def _undo(self, key: str) -> SavedMemory | None:
        if not self.path.is_file():
            return None
        with self._connect(write=True) as db:
            prior = db.execute("SELECT revision,destination FROM revisions WHERE key=? ORDER BY revision DESC LIMIT 1",
                               (key,)).fetchone()
            if prior is None:
                return None
            version, destination = prior
            db.execute("UPDATE aliases SET destination=?,revision=? WHERE key=?", (destination, version, key))
            db.execute("DELETE FROM revisions WHERE key=? AND revision=?", (key, version))
            self._prune_destinations(db)
        return next(iter(self._get_many([key])), None)

    async def undo(self, name: str) -> SavedMemory | None:
        await self.ready()
        async with self._lock:
            return await asyncio.to_thread(self._undo, name_key(name))

    def _recent_policy(self, enabled: bool | None) -> None:
        with self._connect(write=True) as db:
            if enabled is not None:
                db.execute("INSERT OR REPLACE INTO preferences VALUES ('recents',?)", (int(enabled),))
            if not enabled:
                db.execute("DELETE FROM recents")
                self._prune_destinations(db)

    async def recent_policy(self, enabled: bool | None) -> None:
        await self.ready()
        async with self._lock:
            await asyncio.to_thread(self._recent_policy, enabled)
            if enabled is not None:
                self.recents_enabled = enabled

    def _record_recent(self, record: SavedMemory) -> None:
        now = time.time()
        scope = str(record.value.get("app") or "desktop").casefold()
        with self._connect(write=True) as db:
            destination = self._destination(db, record.kind, record.value)
            db.execute("INSERT OR REPLACE INTO recents VALUES (?,?,?,?)", (destination, scope, record.name, now))
            db.execute("DELETE FROM recents WHERE used<?", (now - _RECENT_LIFETIME,))
            db.execute("DELETE FROM recents WHERE scope=? AND destination NOT IN "
                       "(SELECT destination FROM recents WHERE scope=? ORDER BY used DESC LIMIT ?)",
                       (scope, scope, _RECENT_LIMIT))
            self._prune_destinations(db)

    async def record_recent(self, record: SavedMemory) -> None:
        if not self.recents_enabled or record.kind not in {"path", "chat"}:
            return
        async with self._lock:
            if self.recents_enabled:
                await asyncio.to_thread(self._record_recent, record)

    def _recall(self, kind: str, days: tuple[int, int]) -> list[SavedMemory]:
        now = time.time()
        with self._connect() as db:
            return [SavedMemory(name, kind, json.loads(payload)) for name, payload in db.execute(
                "SELECT r.name,d.payload FROM recents r JOIN destinations d ON d.id=r.destination "
                "WHERE d.kind=? AND r.used BETWEEN ? AND ? ORDER BY r.used DESC LIMIT 5",
                (kind, now - days[1] * 86400, now - days[0] * 86400),
            )]

    async def recall(self, kind: str, days: tuple[int, int]) -> list[SavedMemory]:
        await self.ready()
        return await asyncio.to_thread(self._recall, kind, days) if self.recents_enabled else []
