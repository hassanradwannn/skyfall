"""First-class Antigravity subscription provider (`antigravity:<model>`).

Spawns a persistent, warm `agy acp` (Agent Client Protocol) JSON-RPC stdio
process reusing the user's cached Google Antigravity sign-in (`agy login`) —
zero API keys required, zero cold-start latency after the first turn.

Mirrors Freefall's locked-down `chatgpt.py` (`codex app-server`) pattern:
- Auto-discovers `agy` in standard install paths or `SKYFALL_AGY_BIN`.
- Reuses one warm ACP subprocess per event loop.
- Streams `agent_message_chunk` deltas live as tokens arrive so Skyfall's
  cursor, speech bubble, and DSL executor react immediately.
- Sends screenshots inline via ACP `image` content blocks when advertised by
  `promptCapabilities.image`, and falls back gracefully to accessibility tree
  + temp frame path if image blocks are not advertised.
"""

from __future__ import annotations

import asyncio
import atexit
import json
import os
import shutil
import sys
import tempfile
import time
from collections import deque
from pathlib import Path
from weakref import WeakKeyDictionary
from typing import Any, AsyncIterator, Callable, Sequence

from .. import __version__
from ..types import Frame, Message, ToolSpec
from .base import ProviderError, StreamTiming

INSTALL_HINT = (
    "Skyfall could not find the Antigravity CLI (`agy`). Install it with "
    "`curl -fsSL https://antigravity.google/cli/install.sh | bash` (Linux/macOS) or "
    "`irm https://antigravity.google/cli/install.ps1 | iex` (Windows), then sign in with `agy`. "
    "You can also switch to Gemini API, OpenRouter, Ollama, or Offline Demo in Settings."
)

SIGN_IN_HINT = "Run `agy login` in your terminal to sign in with your Google Antigravity account."

MODEL_ALIASES: dict[str, str] = {
    "": "hydrogen",
    "default": "hydrogen",
    "fast": "hydrogen",
    "hydrogen": "Gemini 4 Hydrogen",
    "helium": "Gemini 4 Helium",
    "neon": "Gemini 4 Neon",
    "carbon": "Gemini 4 Carbon",
    "orchestrator": "Orchestrator",
}

_LIVE_PIDS: set[int] = set()


@atexit.register
def _cleanup_procs() -> None:
    for pid in list(_LIVE_PIDS):
        try:
            os.kill(pid, 15)
        except OSError:
            pass


def find_agy(explicit: str = "") -> str | None:
    """Locate the `agy` binary across explicit config, standard dirs, and PATH."""
    if explicit:
        p = Path(os.path.expanduser(explicit))
        if p.is_file():
            return str(p)
        return None

    home = Path.home()
    candidates: list[Path] = []
    if os.name == "nt":
        local_app = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
        candidates.extend([
            local_app / "agy" / "bin" / "agy.exe",
            local_app / "Programs" / "antigravity" / "agy.exe",
            local_app / "Antigravity" / "agy.exe",
            home / ".local" / "bin" / "agy.exe",
            home / ".gemini" / "antigravity-cli" / "bin" / "agy.exe",
        ])
    else:
        candidates.extend([
            home / ".local" / "bin" / "agy",
            Path("/opt/homebrew/bin/agy"),
            Path("/usr/local/bin/agy"),
            Path("/snap/bin/agy"),
            home / ".gemini" / "antigravity-cli" / "bin" / "agy",
        ])

    for c in candidates:
        if c.is_file():
            return str(c)

    found = shutil.which("agy")
    return found


# First-token (TTFT) stall watchdog per effort tier: if upstream `streamGenerateContent`
# produces ZERO tokens for this duration, cancel and retry once on a fresh ACP session
# instead of leaving Skyfall stuck on "Working" for a full minute.
_TTFT_TIMEOUT_BY_EFFORT: dict[str, float] = {
    "minimal": 22.0,
    "low": 22.0,
    "med": 35.0,
    "medium": 35.0,
    "high": 60.0,
    "xhigh": 90.0,
    "max": 90.0,
}
_RETRY_RESPONSE_SECONDS = 12.0
_STREAM_IDLE_SECONDS = 20.0


class _TTFTStallError(Exception):
    """Internal signal that `session/prompt` produced zero tokens before TTFT watchdog."""


class ACPTransport:
    """Line-delimited JSON-RPC 2.0 transport over stdio."""

    async def send(self, msg: dict[str, Any]) -> None:
        raise NotImplementedError

    async def recv(self) -> dict[str, Any] | None:
        raise NotImplementedError

    async def close(self) -> None:
        raise NotImplementedError

    def stderr_tail(self) -> str:
        return ""


class ProcessACPTransport(ACPTransport):
    def __init__(self, argv: list[str], cwd: str | None = None):
        self.argv = argv
        self.cwd = cwd or tempfile.gettempdir()
        self.proc: asyncio.subprocess.Process | None = None
        self._err: deque[str] = deque(maxlen=25)
        self._err_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        env = os.environ.copy()
        if sys.platform.startswith("linux"):
            # Keep AT-SPI IsEnabled active for CUA without ever flipping ScreenReaderEnabled/Orca.
            env["CUA_DRIVER_RS_A11Y_ADVERTISE_MODE"] = "is_enabled_only"
        if os.name != "nt":
            uid = os.getuid() if hasattr(os, "getuid") else 1000
            bus = f"/run/user/{uid}/bus"
            if not env.get("DBUS_SESSION_BUS_ADDRESS") and os.path.exists(bus):
                env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus}"
            # agy skips desktop GNOME Keyring whenever SSH_* env vars are present;
            # strip them when a local desktop keyring bus is available.
            if env.get("DBUS_SESSION_BUS_ADDRESS") or env.get("DISPLAY"):
                for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"):
                    env.pop(k, None)
        try:
            extra_kw: dict[str, Any] = {"creationflags": 0x08000000} if os.name == "nt" else {}
            self.proc = await asyncio.create_subprocess_exec(
                *self.argv,
                cwd=self.cwd,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=32 * 1024 * 1024,
                **extra_kw,
            )
        except OSError as exc:
            raise ProviderError(f"Could not start the ACP agent: {exc}") from exc
        _LIVE_PIDS.add(self.proc.pid)
        self._err_task = asyncio.create_task(self._drain_stderr())

    async def _drain_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        while line := await self.proc.stderr.readline():
            self._err.append(line.decode("utf-8", "replace").rstrip())

    def stderr_tail(self) -> str:
        return " | ".join(list(self._err)[-3:])[-400:]

    async def send(self, msg: dict[str, Any]) -> None:
        if not self.proc or not self.proc.stdin or self.proc.stdin.is_closing():
            raise ProviderError("The ACP agent is not running")
        data = (json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8")
        self.proc.stdin.write(data)
        try:
            async with asyncio.timeout(5.0):
                await self.proc.stdin.drain()
        except TimeoutError as exc:
            raise ProviderError("The ACP agent stdin pipe stalled") from exc
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise ProviderError("The ACP agent closed stdin") from exc

    async def recv(self) -> dict[str, Any] | None:
        assert self.proc and self.proc.stdout
        while True:
            line = await self.proc.stdout.readline()
            if not line:
                return None
            try:
                parsed = json.loads(line)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                return parsed

    async def close(self) -> None:
        p = self.proc
        if p is None:
            return
        if p.returncode is None:
            try:
                if p.stdin and not p.stdin.is_closing():
                    p.stdin.close()
                async with asyncio.timeout(2):
                    await p.wait()
            except (TimeoutError, OSError):
                try:
                    p.kill()
                    await p.wait()
                except OSError:
                    pass
        _LIVE_PIDS.discard(p.pid)
        if self._err_task:
            self._err_task.cancel()


class ACPClient:
    """Async JSON-RPC 2.0 client speaking Agent Client Protocol (ACP) to `agy acp`."""

    def __init__(self, transport: ACPTransport, *, antigravity: bool = True):
        self.t = transport
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._updates: dict[str, asyncio.Queue[dict[str, Any] | None]] = {}
        self._reader: asyncio.Task[None] | None = None
        self.closed = False
        self.antigravity = antigravity
        self.supports_images = False
        self.turn_lock = asyncio.Lock()
        self.loop = asyncio.get_running_loop()

    async def start(self) -> None:
        self._reader = asyncio.create_task(self._read_loop())
        res = await self.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "skyfall", "version": __version__},
            },
            timeout=30.0,
        )
        agent_caps = (res or {}).get("agentCapabilities") or {}
        prompt_caps = agent_caps.get("promptCapabilities") or {}
        if "image" in prompt_caps:
            self.supports_images = bool(prompt_caps["image"])

    async def _read_loop(self) -> None:
        try:
            while (msg := await self.t.recv()) is not None:
                # Response to our request
                if "id" in msg and ("result" in msg or "error" in msg):
                    fut = self._pending.pop(msg["id"], None)
                    if fut and not fut.done():
                        fut.set_result(msg)
                    continue

                # Server-initiated request (e.g. permission request -> fail closed in planner mode)
                if "id" in msg and "method" in msg:
                    reply = {
                        "jsonrpc": "2.0",
                        "id": msg["id"],
                        "error": {"code": -32601, "message": "Skyfall handles actions via its own safety gate"},
                    }
                    if msg["method"] == "session/request_permission":
                        reply.pop("error")
                        reply["result"] = {"outcome": {"outcome": "cancelled"}}
                    await self.t.send(reply)
                    continue

                # Streaming notification (`session/update`)
                if msg.get("method") == "session/update":
                    params = msg.get("params") or {}
                    sid = params.get("sessionId")
                    q = self._updates.get(str(sid)) if sid is not None else None
                    if q is not None:
                        q.put_nowait(params)
        finally:
            self.closed = True
            err = ProviderError(
                "The ACP agent exited" + (f": {self.t.stderr_tail()}" if self.t.stderr_tail() else "")
            )
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(err)
            self._pending.clear()
            for q in self._updates.values():
                q.put_nowait(None)

    async def request(self, method: str, params: dict[str, Any], timeout: float = 60.0) -> Any:
        if self.closed:
            raise ProviderError("The ACP connection is closed")
        self._next_id += 1
        rid = self._next_id
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            await self.t.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            async with asyncio.timeout(timeout):
                msg = await fut
        except TimeoutError as exc:
            raise ProviderError(f"The ACP agent timed out on {method}") from exc
        finally:
            self._pending.pop(rid, None)
        if "error" in msg:
            err_msg = str((msg["error"] or {}).get("message") or msg["error"])
            if self.antigravity and ("auth" in err_msg.lower() or "login" in err_msg.lower()):
                raise ProviderError(f"Antigravity authentication required. {SIGN_IN_HINT}")
            raise ProviderError(f"ACP error on {method}: {err_msg}")
        return msg.get("result")

    def subscribe(self, session_id: str) -> asyncio.Queue[dict[str, Any] | None]:
        q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._updates[session_id] = q
        return q

    def unsubscribe(self, session_id: str) -> None:
        self._updates.pop(session_id, None)

    async def close(self) -> None:
        self.closed = True
        await self.t.close()
        if self._reader:
            self._reader.cancel()


_CLIENTS: dict[tuple[str, ...], ACPClient] = {}
_CLIENT_START_LOCKS: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()
# Persistent warm ACP sessions keyed by (argv, raw_model, effort) so follow-up
# turns skip `session/new` + `session/set_model` and keep the ~30K prompt cache hot!
# Rotate cleanly after MAX_WARM_ACP_TURNS *active* turns (pure `wait` sleep turns do NOT
# consume active turns!) with background pre-warming of the next session so rotation has
# 0ms critical-path stall. MAX_WARM_ACP_TOTAL_PROMPTS is a generous safety cap against
# unbounded frame accumulation during very long idle waits.
MAX_WARM_ACP_TURNS = 10
MAX_WARM_ACP_TOTAL_PROMPTS = 40
_WARM_SESSIONS: dict[tuple[tuple[str, ...], str, str], str] = {}
_PREWARMED_SESSIONS: dict[tuple[tuple[str, ...], str, str], str] = {}
_PREWARM_TASKS: dict[tuple[tuple[str, ...], str, str], asyncio.Task[None]] = {}
_WARM_PROMPTED: set[tuple[tuple[str, ...], str]] = set()
_WARM_TURN_COUNT: dict[tuple[tuple[str, ...], str], int] = {}
_WARM_TOTAL_PROMPTS: dict[tuple[tuple[str, ...], str], int] = {}
_WARM_EPOCH: int = 0


def _is_sleep_only_turn(text: str) -> bool:
    """Return True when a turn only emitted `wait` / `wait <ms>` sleep line(s) and took no real action."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False
    return all(ln.lower() == "wait" or ln.lower().startswith("wait ") for ln in lines)


async def _shared_client(
    argv: list[str],
    transport_factory: Callable[[list[str]], ACPTransport] | None = None,
) -> ACPClient:
    loop = asyncio.get_running_loop()
    key = tuple(argv)
    async with _CLIENT_START_LOCKS.setdefault(loop, asyncio.Lock()):
        existing = _CLIENTS.get(key)
        if existing and not existing.closed and existing.loop is loop:
            return existing
        if existing:
            await _evict_client(argv)
        transport = transport_factory(argv) if transport_factory else ProcessACPTransport(argv)
        if hasattr(transport, "start"):
            await transport.start()
        client = ACPClient(transport, antigravity=Path(argv[0]).stem.lower() == "agy")
        try:
            await client.start()
        except BaseException:
            await client.close()
            raise
        _CLIENTS[key] = client
        return client


def reset_warm_sessions() -> None:
    """Drop all cached warm ACP session IDs (e.g. on double-Esc) while keeping the fast
    warm subprocess alive so the next command starts a clean new session immediately."""
    global _WARM_EPOCH
    _WARM_EPOCH += 1
    _WARM_SESSIONS.clear()
    _PREWARMED_SESSIONS.clear()
    for t in list(_PREWARM_TASKS.values()):
        if not t.done():
            t.cancel()
    _PREWARM_TASKS.clear()
    _WARM_PROMPTED.clear()
    _WARM_TURN_COUNT.clear()
    _WARM_TOTAL_PROMPTS.clear()


async def _evict_client(argv: list[str]) -> None:
    key = tuple(argv)
    for sk in [k for k in _WARM_SESSIONS if k[0] == key]:
        sid = _WARM_SESSIONS.pop(sk, None)
        if sid:
            _WARM_PROMPTED.discard((key, sid))
            _WARM_TURN_COUNT.pop((key, sid), None)
            _WARM_TOTAL_PROMPTS.pop((key, sid), None)
    for sk in [k for k in _PREWARMED_SESSIONS if k[0] == key]:
        _PREWARMED_SESSIONS.pop(sk, None)
    for sk in [k for k in _PREWARM_TASKS if k[0] == key]:
        t = _PREWARM_TASKS.pop(sk, None)
        if t and not t.done():
            t.cancel()
    existing = _CLIENTS.pop(key, None)
    if existing:
        try:
            await existing.close()
        except Exception:
            pass


def _extract_chunk_text(update_params: dict[str, Any]) -> str:
    """Extract streaming text delta from an ACP `session/update` payload."""
    upd = update_params.get("update") or update_params
    if not isinstance(upd, dict):
        return ""
    kind = upd.get("sessionUpdate") or upd.get("type") or ""
    if kind in ("agent_message_chunk", "message_chunk", "text_delta"):
        content = upd.get("content")
        if isinstance(content, dict) and content.get("type") == "text":
            return str(content.get("text") or "")
        if isinstance(content, str):
            return content
        if "text" in upd:
            return str(upd["text"] or "")
    return ""


class AntigravityProvider:
    """Streams desktop-agent command lines through your Antigravity subscription (`agy acp`)."""

    supports_images = True
    supports_audio_in = False

    def __init__(
        self,
        model: str = "hydrogen",
        *,
        agy_bin: str | None = None,
        effort: str = "low",
        transport_factory: Callable[[list[str]], ACPTransport] | None = None,
    ) -> None:
        self.raw_model = model or "hydrogen"
        self.resolved_model = MODEL_ALIASES.get(self.raw_model.lower(), self.raw_model)
        self.name = f"antigravity:{self.raw_model}"
        self.agy_bin = agy_bin
        self.effort = effort or "low"
        self._transport_factory = transport_factory
        self.timing = StreamTiming()

    def _build_argv(self) -> list[str]:
        if self._transport_factory is not None:
            return ["agy", "acp", "--stdio", "--include-default-customizations=false", "--disable-telemetry"]
        exe = find_agy(self.agy_bin or "")
        if not exe:
            raise ProviderError(INSTALL_HINT)
        return [exe, "acp", "--stdio", "--include-default-customizations=false", "--disable-telemetry"]

    async def _apply_session_preferences(
        self,
        client: ACPClient,
        session_id: str,
        sess_result: Any,
    ) -> None:
        """Select requested model & reasoning effort via ACP RPC after `session/new`."""
        wanted = self.raw_model.lower().strip()
        effort_suffix = "xhigh" if self.effort == "max" else (self.effort or "low").lower()
        # Strip any previously saved effort suffix so the Reasoning Effort control always wins
        base_wanted = wanted
        for sfx in ("-xhigh", "-high", "-medium", "-med", "-low", "-max", "-minimal"):
            if base_wanted.endswith(sfx):
                base_wanted = base_wanted[: -len(sfx)]
                break
        target_model_id: str | None = None
        if isinstance(sess_result, dict):
            models_obj = sess_result.get("models") or {}
            avail = models_obj.get("availableModels") or []
            if isinstance(avail, list):
                # 1. Exact base + effort match (e.g. `gemini-4-carbon` + `low` -> `gemini-4-carbon-low`)
                if base_wanted:
                    for m in avail:
                        if isinstance(m, dict):
                            mid = str(m.get("modelId") or m.get("id") or "")
                            if mid.lower() == f"{base_wanted}-{effort_suffix}":
                                target_model_id = mid
                                break
                # 2. Family + effort match (e.g. `hydrogen` + `low` -> `gemini-4-hydrogen-low`)
                if not target_model_id and base_wanted:
                    for m in avail:
                        if not isinstance(m, dict):
                            continue
                        mid = str(m.get("modelId") or m.get("id") or "")
                        name = str(m.get("name") or "").lower()
                        if (base_wanted in mid.lower() or base_wanted in name) and (
                            mid.lower().endswith(f"-{effort_suffix}") or f"({effort_suffix})" in name
                        ):
                            target_model_id = mid
                            break
                # 3. Exact modelId match (models without effort tiers, e.g. `orchestrator-neon`)
                if not target_model_id and wanted:
                    for m in avail:
                        if isinstance(m, dict):
                            mid = str(m.get("modelId") or m.get("id") or "")
                            if mid.lower() in (wanted, base_wanted):
                                target_model_id = mid
                                break
                # 4. Any substring family match
                if not target_model_id and base_wanted:
                    for m in avail:
                        if not isinstance(m, dict):
                            continue
                        mid = str(m.get("modelId") or m.get("id") or "")
                        name = str(m.get("name") or "").lower()
                        if base_wanted in mid.lower() or base_wanted in name or self.resolved_model.lower() in name:
                            target_model_id = mid
                            break

        if target_model_id:
            try:
                await client.request(
                    "session/set_model",
                    {"sessionId": session_id, "modelId": target_model_id},
                    timeout=5.0,
                )
            except ProviderError:
                pass

        # Only set thought/effort config option separately if the chosen modelId doesn't already
        # bake the effort tier into its ID (e.g. `gemini-4-hydrogen-low`).
        model_has_effort = bool(
            target_model_id
            and any(target_model_id.lower().endswith(f"-{s}") for s in ("low", "medium", "high", "xhigh"))
        )
        if self.effort and not model_has_effort and isinstance(sess_result, dict):
            opts = sess_result.get("configOptions") or []
            if isinstance(opts, list):
                for opt in opts:
                    if not isinstance(opt, dict):
                        continue
                    cid = str(opt.get("id") or "")
                    if any(k in cid.lower() for k in ("effort", "thought", "thinking")):
                        try:
                            await client.request(
                                "session/set_config_option",
                                {"sessionId": session_id, "configId": cid, "value": effort_suffix},
                                timeout=5.0,
                            )
                        except ProviderError:
                            pass
                        break

    async def _create_configured_session(
        self,
        client: ACPClient,
        argv: list[str],
    ) -> str:
        try:
            sess = await client.request(
                "session/new",
                {"cwd": tempfile.gettempdir(), "mcpServers": []},
                timeout=10.0,
            )
        except ProviderError as exc:
            msg_low = str(exc).lower()
            if self._transport_factory is None and (
                (client.antigravity and "auth" in msg_low) or "timed out" in msg_low or "stalled" in msg_low
            ):
                await _evict_client(argv)
                client = await _shared_client(argv, self._transport_factory)
                sess = await client.request(
                    "session/new",
                    {"cwd": tempfile.gettempdir(), "mcpServers": []},
                    timeout=10.0,
                )
            else:
                raise

        session_id = str((sess or {}).get("sessionId") or "")
        if not session_id:
            raise ProviderError("The ACP agent did not return a session ID")

        await self._apply_session_preferences(client, session_id, sess)
        return session_id

    def _schedule_prewarm_next(
        self,
        client: ACPClient,
        argv: list[str],
        sess_key: tuple[tuple[str, ...], str, str],
    ) -> None:
        """Asynchronously pre-create the next ACP session (`session/new` + `session/set_model`)
        while Skyfall executes clicks/settle so the 6-turn rotation swap takes 0ms."""
        if self._transport_factory is not None or client.closed:
            return
        if sess_key in _PREWARMED_SESSIONS:
            return
        existing_task = _PREWARM_TASKS.get(sess_key)
        if existing_task is not None and not existing_task.done():
            return

        async def _bg() -> None:
            epoch = _WARM_EPOCH
            try:
                if client.closed:
                    return
                sid = await self._create_configured_session(client, argv)
                if not client.closed and _WARM_EPOCH == epoch:
                    _PREWARMED_SESSIONS[sess_key] = sid
            except Exception:
                pass
            finally:
                _PREWARM_TASKS.pop(sess_key, None)

        _PREWARM_TASKS[sess_key] = asyncio.create_task(_bg())

    async def _get_or_create_session(
        self,
        client: ACPClient,
        argv: list[str],
    ) -> tuple[str, bool]:
        """Return `(session_id, is_new_session)`, reusing one warm ACP session across turns
        and cleanly rotating every MAX_WARM_ACP_TURNS prompts using a background-prewarmed
        standby session so rotation has 0ms critical-path stall."""
        sess_key = (tuple(argv), self.raw_model, self.effort)
        existing_sid = _WARM_SESSIONS.get(sess_key)
        if existing_sid and not client.closed:
            turns = _WARM_TURN_COUNT.get((tuple(argv), existing_sid), 0)
            total = _WARM_TOTAL_PROMPTS.get((tuple(argv), existing_sid), 0)
            if turns < MAX_WARM_ACP_TURNS and total < MAX_WARM_ACP_TOTAL_PROMPTS:
                return existing_sid, False
            # Rotate cleanly to a fresh session on the same warm subprocess (drops old base64 frames)
            _WARM_SESSIONS.pop(sess_key, None)
            _WARM_PROMPTED.discard((tuple(argv), existing_sid))
            _WARM_TURN_COUNT.pop((tuple(argv), existing_sid), None)
            _WARM_TOTAL_PROMPTS.pop((tuple(argv), existing_sid), None)

        # If a background pre-warm task is already in flight or finished, consume it immediately!
        pre_task = _PREWARM_TASKS.get(sess_key)
        if pre_task is not None and not pre_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(pre_task), timeout=5.0)
            except Exception:
                pass
        standby = _PREWARMED_SESSIONS.pop(sess_key, None)
        if standby and not client.closed:
            if self._transport_factory is None:
                _WARM_SESSIONS[sess_key] = standby
            return standby, True

        epoch = _WARM_EPOCH
        session_id = await self._create_configured_session(client, argv)
        if self._transport_factory is None and _WARM_EPOCH == epoch:
            _WARM_SESSIONS[sess_key] = session_id
        return session_id, True

    async def _acquire_turn_lock(
        self,
        client: ACPClient,
        argv: list[str],
        *,
        timeout: float = 8.0,
    ) -> ACPClient:
        """Acquire `client.turn_lock` with a bounded timeout; if a wedged/orphaned turn or
        stalled pipe holds the lock longer than `timeout`, automatically evict & respawn a
        fresh ACP client instead of deadlocking future requests forever."""
        try:
            await asyncio.wait_for(client.turn_lock.acquire(), timeout=timeout)
            return client
        except TimeoutError:
            await _evict_client(argv)
            fresh = await _shared_client(argv, self._transport_factory)
            await asyncio.wait_for(fresh.turn_lock.acquire(), timeout=timeout)
            return fresh

    async def prewarm(self) -> bool:
        """Pre-boot the warm `agy acp` subprocess + session in the background so Turn 1 is instant."""
        try:
            argv = self._build_argv()
            client = await _shared_client(argv, self._transport_factory)
            client = await self._acquire_turn_lock(client, argv, timeout=8.0)
            try:
                await self._get_or_create_session(client, argv)
            finally:
                client.turn_lock.release()
            return True
        except Exception:
            return False

    async def stream(
        self,
        messages: Sequence[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        self.timing = StreamTiming()
        first_response_limit = float(_TTFT_TIMEOUT_BY_EFFORT.get(self.effort.lower().strip(), 25.0))
        deadline = time.monotonic() + first_response_limit + _RETRY_RESPONSE_SECONDS
        argv = self._build_argv()
        try:
            async with asyncio.timeout_at(deadline):
                client = await _shared_client(argv, self._transport_factory)
                client = await self._acquire_turn_lock(client, argv, timeout=8.0)
        except TimeoutError as exc:
            raise ProviderError("Antigravity did not become ready before the deadline.") from exc
        self.timing.mark_headers()

        try:
            for attempt in range(2):
                attempt_limit = first_response_limit if attempt == 0 else _RETRY_RESPONSE_SECONDS
                attempt_deadline = min(deadline, time.monotonic() + attempt_limit)
                try:
                    async for chunk in self._stream_turn(
                        client,
                        argv,
                        messages,
                        images,
                        first_response_deadline=attempt_deadline,
                    ):
                        yield chunk
                    return
                except _TTFTStallError:
                    if attempt == 0 and self.timing.first_token_at is None and time.monotonic() < deadline:
                        continue
                    raise ProviderError("Antigravity timed out before returning a response. Please try again.")
        finally:
            client.turn_lock.release()

    async def _stream_turn(
        self,
        client: ACPClient,
        argv: list[str],
        messages: Sequence[Message],
        images: Sequence[Frame],
        *,
        first_response_deadline: float | None = None,
    ) -> AsyncIterator[str]:
        if first_response_deadline is None:
            first_response_deadline = time.monotonic() + _TTFT_TIMEOUT_BY_EFFORT.get(self.effort.lower().strip(), 25.0)
        sess_key = (tuple(argv), self.raw_model, self.effort)
        try:
            async with asyncio.timeout_at(first_response_deadline):
                session_id, _created = await self._get_or_create_session(client, argv)
                # Re-fetch client in case auth retry swapped it.
                client = await _shared_client(argv, self._transport_factory)
        except TimeoutError as exc:
            raise _TTFTStallError("Antigravity session setup exceeded its deadline.") from exc

        if images and not client.supports_images:
            raise ProviderError("This ACP agent does not support image input.")
        q = client.subscribe(session_id)
        system = "\n\n".join(m.content for m in messages if m.role == "system" and m.content)
        non_sys = [m for m in messages if m.role != "system" and m.content]
        # Always include system prompt + full history on the first prompt of a fresh ACP session
        # (including after double-Esc reset or mid-session model switch). Once the warm ACP session
        # already holds prior turns server-side, send ONLY the newest user turn so history is never duplicated!
        prompt_key = (tuple(argv), session_id)
        needs_system = prompt_key not in _WARM_PROMPTED
        if needs_system:
            convo = "\n\n".join(f"[{m.role}]\n{m.content}" for m in non_sys)
            prompt_text = f"{system}\n\n{convo}".strip()
        else:
            latest_user = next((m.content for m in reversed(non_sys) if m.role == "user"), "")
            prompt_text = latest_user.strip() or "\n\n".join(m.content for m in non_sys).strip()
        if self._transport_factory is None:
            _WARM_PROMPTED.add(prompt_key)

        prompt_blocks: list[dict[str, Any]] = []
        if images:
            for frame in images:
                prompt_blocks.append({
                    "type": "image",
                    "mimeType": "image/jpeg",
                    "data": frame.b64(),
                })
        prompt_blocks.append({"type": "text", "text": prompt_text})

        prompt_task = asyncio.create_task(
            client.request(
                "session/prompt",
                {"sessionId": session_id, "prompt": prompt_blocks},
                timeout=300.0,
            )
        )

        get_task: asyncio.Task[dict[str, Any] | None] | None = None
        emitted_chunks: list[str] = []
        turn_completed = False
        stalled_ttft = False
        idle_deadline = first_response_deadline
        try:
            while True:
                get_task = asyncio.create_task(q.get())
                done, pending = await asyncio.wait(
                    {prompt_task, get_task},
                    timeout=max(0.0, idle_deadline - time.monotonic()),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    get_task.cancel()
                    stalled_ttft = self.timing.first_token_at is None
                    if stalled_ttft:
                        raise _TTFTStallError("No first response before the deadline.")
                    raise ProviderError("Antigravity stopped streaming. Check completed actions before retrying.")
                if get_task in done:
                    evt = get_task.result()
                    if evt is None:
                        await prompt_task
                        turn_completed = True
                        break
                    chunk = _extract_chunk_text(evt)
                    if chunk:
                        self.timing.mark_token()
                        emitted_chunks.append(chunk)
                        yield chunk
                        idle_deadline = time.monotonic() + _STREAM_IDLE_SECONDS
                else:
                    get_task.cancel()

                if prompt_task in done:
                    while not q.empty():
                        evt = q.get_nowait()
                        if evt is None:
                            break
                        chunk = _extract_chunk_text(evt)
                        if chunk:
                            self.timing.mark_token()
                            emitted_chunks.append(chunk)
                            yield chunk
                    try:
                        res = prompt_task.result()
                    except ProviderError:
                        # Drop stale session so next turn creates a fresh one cleanly
                        _WARM_SESSIONS.pop(sess_key, None)
                        _WARM_PROMPTED.discard(prompt_key)
                        _WARM_TURN_COUNT.pop(prompt_key, None)
                        _WARM_TOTAL_PROMPTS.pop(prompt_key, None)
                        raise
                    if self.timing.first_token_at is None and isinstance(res, dict):
                        fallback = res.get("text") or res.get("response")
                        if isinstance(fallback, str) and fallback:
                            self.timing.mark_token()
                            emitted_chunks.append(fallback)
                            yield fallback
                    turn_completed = True
                    break
        finally:
            if get_task is not None and not get_task.done():
                get_task.cancel()
            if not prompt_task.done():
                # Fast graceful cancel: send `session/cancel` and await ~20ms ack so we KEEP
                # the warm session + cached prompt tokens alive for instant (~2.5s) steering!
                kept_warm = False
                try:
                    await client.t.send({
                        "jsonrpc": "2.0",
                        "method": "session/cancel",
                        "params": {"sessionId": session_id},
                    })
                    await asyncio.wait_for(asyncio.shield(prompt_task), timeout=1.5)
                    kept_warm = True
                except Exception:
                    if not prompt_task.done():
                        prompt_task.cancel()
                if not kept_warm or stalled_ttft:
                    _WARM_SESSIONS.pop(sess_key, None)
                    _WARM_PROMPTED.discard(prompt_key)
                    _WARM_TURN_COUNT.pop(prompt_key, None)
                    _WARM_TOTAL_PROMPTS.pop(prompt_key, None)
                while not q.empty():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        break
            elif stalled_ttft:
                _WARM_SESSIONS.pop(sess_key, None)
                _WARM_PROMPTED.discard(prompt_key)
                _WARM_TURN_COUNT.pop(prompt_key, None)
                _WARM_TOTAL_PROMPTS.pop(prompt_key, None)
            client.unsubscribe(session_id)
            self.timing.mark_done()
            # Count ONLY active non-sleep turns toward MAX_WARM_ACP_TURNS (10) so pure `wait`
            # turns never burn through the rotation budget or bust the ~30K prompt cache.
            if self._transport_factory is None and turn_completed:
                turn_text = "".join(emitted_chunks)
                _WARM_TOTAL_PROMPTS[prompt_key] = _WARM_TOTAL_PROMPTS.get(prompt_key, 0) + 1
                if not _is_sleep_only_turn(turn_text):
                    _WARM_TURN_COUNT[prompt_key] = _WARM_TURN_COUNT.get(prompt_key, 0) + 1
                if (
                    not client.closed
                    and (
                        _WARM_TURN_COUNT.get(prompt_key, 0) >= MAX_WARM_ACP_TURNS
                        or _WARM_TOTAL_PROMPTS.get(prompt_key, 0) >= MAX_WARM_ACP_TOTAL_PROMPTS
                    )
                ):
                    self._schedule_prewarm_next(client, argv, sess_key)


def create(model: str, config: Any) -> AntigravityProvider:
    return AntigravityProvider(
        model=model or "hydrogen",
        agy_bin=getattr(config, "agy_bin", ""),
        effort=getattr(config, "effort", "low"),
    )
