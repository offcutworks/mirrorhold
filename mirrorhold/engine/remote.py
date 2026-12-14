"""A remote's folders and files, reached through one running engine.

``RemoteSession`` starts the engine as a remote-control server (``rcd``) with the user's
configuration (``rclone.Configuration``) and answers every operation a remote destination
needs besides the explicit-list copy and the check of an encrypted remote, which stay
commands of their own (``rclone.Transfer``, ``rclone.CryptCheck``): the remote's features,
its free space, a folder's listing or a file's entry — with sizes, times and the fingerprints
the service keeps, every kind or the kinds asked for — a file's leading bytes, its whole
content or its content read as a stream, writing a small file, moving a file or a folder
within the remote, making a folder, and deleting a file or a folder whole; the fingerprint
of a file of this computer of a kind only the engine computes; the names an encrypted remote
gives files on the remote beneath; and the one change it makes to the configuration, adding
a remote (``make_remote``). The core decides every one of them; the engine only performs it.

One engine serves a whole session, so an encrypted configuration is unlocked once, by its
password command, and every connection the services allow is kept between operations. The
engine reads its configuration only when an operation first needs it, and one it cannot
read or unlock fails that operation while the engine runs on (measured), so the session
opens it as it starts, by listing its remotes' names (``remotes``): a configuration that
cannot be opened ends the session's start with ``RemoteError`` and the engine's reason,
within seconds. The remote control listens on the loopback address with credentials made
for the session, the engine holding only a hash of them (``rclone.RemoteControl``);
whoever holds them reaches every remote of the configuration, and only this process does.
The session's process sits in a job object, so it ends with the process that started it.

A request the engine gives no whole answer to — none within ``CALL_TIMEOUT``, or one broken
off — is asked again where asking again leaves the remote as one asking would: a listing, a
file's entry, the remote's features or space, a file's content, a folder made, a fingerprint
job's state. How often, and after what wait, is the session's ``Asking``: once more at once
by default, for a lookup someone is waiting on — a preview, the folders a window shows, a
command; and ``unattended`` for a run, a verification or a repair, which waits longer and
longer between askings so a service that holds every request up for minutes is waited out,
and whose ``give_up`` — the activity being cancelled — ends the waiting. Only the last asking
left unanswered raises ``RemoteUnanswered``; the session then asks every later request once
more at once, as it does a lookup whose answer is not needed (a record's space), so an
activity ending on a silent remote does not wait it out again for what it records. A request that changes the remote otherwise — a
move, a write, a deletion — is never asked again, since the first may still be running in
the engine; nor is the opening of the configuration, whose unlock a second request would
only wait on again, nor the start of a fingerprint job, nor anything once the engine has
ended. Seen on a OneDrive remote on the development machine: a request after an hour's copy
went unanswered for two minutes, and the space asked right after it was answered; and after
another, every request went unanswered for nearly seven minutes. Every request left
unanswered is told to the session's ``note`` (the diagnostic log): what was asked, how long
it waited, what the engine said meanwhile, and how each asking again went — so a log tells
one request held up from a service that holds up every request. A pause that waits on such
a request waits on every asking; a cancel ends the waiting between two, and waits only on
the asking in flight.

The engine is started with ``NO_SERVICE_VERSIONS``, so on OneDrive for Business and
SharePoint it removes the earlier versions the service keeps of every file it moves, writes
or sets the time of. Where the service does not let it, the work stands — the file moved,
written or given its time — and the session counts the file (``versions_kept``), telling the
first to ``note``.

Measured on the pinned engine against its own loopback S3, WebDAV and SFTP servers and its
local and encrypted backends (``tests/test_engine_contract.py``):

- A remote's features come from ``operations/fsinfo``. One that cannot move within itself
  but copies within itself (S3) moves a file by a copy and a delete on the service, keeping
  its modification time; every backend measured kept a file's time through a move of the
  file or of its folder.
- An encrypted remote answers the ``encode`` backend command and no other kind does, which
  is how ``RemoteFeatures.encrypted`` is known without reading the configuration; its
  answer is the list of names asked about, as the remote beneath holds them. What an
  encrypted remote lies over is in no answer: ``operations/fsinfo`` names the encrypted
  remote alone.
- ``config/create``, told the passwords are plain and to ask no question, writes the remote
  into the configuration — locked again with its password where it was locked — its
  passwords obscured as rclone keeps them, and answers an empty state and error; the remote
  is listed at once. At the engine's default level of logging it logs nothing of what it
  was given.
- S3 reports that it empties a trash of its own (``CleanUp``, which on S3 removes uploads
  never finished); a local remote does not. A service reporting it may keep what is
  deleted until it is emptied (``RemoteFeatures.empties_trash``).
- ``operations/about`` reports the free space of SFTP and of a local or encrypted folder
  that exists; S3 reports none, and WebDAV, served by the engine, answers with no figure.
- A listing (``operations/list``) gives each entry's path below the folder listed, its size,
  its time to the service's precision and, when asked, the fingerprints the service keeps
  (MD5 on S3; none over WebDAV or SFTP as served here, none for an encrypted remote); a
  local remote computes every kind by reading the file, and only the kinds asked for. A
  folder that is not there is an error naming it not found — but a service with no
  folders of its own (S3) lists any folder it is asked for as if it were there and empty;
  it shows the folders its files' names imply, and loses a folder once it holds nothing.
- The remote control serves a file's content (``--rc-serve``) and honours a byte range, so a
  file's leading bytes are read without the rest. A file written through
  ``operations/uploadfile`` replaces one already there under its name.

What a listing or a move does on a real service — its request limits, its precision, names
it treats differently, a trash that keeps what is deleted — is measured only on that
service.
"""
from __future__ import annotations

import http.client
import io
import json
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import uuid
from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, TypeVar

from .rclone import (LOCAL_ENCODING, NO_SERVICE_VERSIONS, PARALLEL_REQUESTS, UNANSWERED, Configuration, Engine,
                     EngineError, RemoteControl, RemoteRoot, VersionsKept, _Windows, engine_name, local_name,
                     remote_path, start_controlled, versions_kept_reason, without_queries)

MODTIME_NOT_SUPPORTED_NS = 100 * 365 * 24 * 3600 * 10 ** 9
"""The precision a backend reports when it keeps no modification time (rclone's
``fs.ModTimeNotSupported``, a hundred years of 365 days)."""

START_PATIENCE = 30.0
"""Seconds a session's engine has to answer before its start is given up."""
CALL_TIMEOUT = 120.0
"""Seconds one operation may take; a listing of a large folder takes the longest."""
UNATTENDED_WAITS = (30.0, 60.0, 120.0, 240.0)
"""Seconds an unattended activity waits before each further asking of a request left
unanswered: four more askings, the wait doubling from half a minute. With every asking
taking its whole ``CALL_TIMEOUT``, the last ends about eighteen minutes after the first
began, so a service silent for up to about fifteen minutes is waited out — the one seen
silent on the development machine, for nearly seven, is answered by the third asking.
Longer than that is the remote not answering, and the next run converges."""
GIVE_UP_LOOK = 0.5
"""Seconds between two looks at an ``Asking``'s ``give_up`` while it waits."""

Note = Callable[[str], None]
"""Told, in words, each request the engine gave no whole answer to and how asking again went."""

_SAID_KEPT = 50
"""The engine's latest lines a session keeps, each with when it came."""

_RC_FAILURE = re.compile(r'\brc: "[^"]+": error: ')
"""How the engine's remote control logs a request it refused, besides answering it so
(measured): the request's caller reads that answer, so such a line counts nothing twice."""

_T = TypeVar("_T")

ListingProgress = Callable[[int], None]
"""Told the number of entries seen so far, before each folder is asked for; an exception it
raises ends the listing and reaches the caller, and while it does not return, no further
folder is asked for."""

Visit = Callable[[str, Optional[Tuple["RemoteEntry", ...]]], Iterable[str]]
"""Given a folder a walk listed and its entries — None when it is not there — and returns the
folders below it to list next."""

Failed = Callable[[str, "RemoteError"], None]
"""Given a folder whose listing failed and why; raising ends the walk."""


class RemoteError(EngineError):
    """An operation on a remote that failed, with the engine's reason."""


class RemoteUnanswered(RemoteError):
    """An operation the session's engine gave no whole answer to: not reached, or broken off."""


def _never() -> bool:
    return False


@dataclass(frozen=True)
class Asking:
    """How a session asks again a request it may ask again (the module's docstring):
    ``waits`` holds the seconds waited before each further asking, so its length is how many
    times the request is asked again; ``give_up`` ends the waiting once it says so, looked at
    every ``GIVE_UP_LOOK``, the request then not asked again."""

    waits: Tuple[float, ...] = (0.0,)
    give_up: Callable[[], bool] = field(default=_never, compare=False)

    def __post_init__(self):
        if not self.waits or any(w < 0 for w in self.waits):
            raise ValueError(f"an asking needs one wait or more, none negative: {self.waits}")

    def plan(self, asked: int) -> str:
        """The note's words for the asking after ``asked`` askings."""
        wait = self.waits[asked - 1]
        if len(self.waits) == 1 and not wait:
            return "it is asked once more"
        when = "at once" if not wait else f"in {wait:g} s"
        return f"it is asked again {when} (asking {asked + 1} of {len(self.waits) + 1})"


ASK_ONCE_MORE = Asking()
"""A lookup someone is waiting on: asked once more, at once."""


def unattended(give_up: Callable[[], bool]) -> Asking:
    """A run's, a verification's or a repair's asking: ``UNATTENDED_WAITS``, the waiting
    ended once ``give_up`` — the activity being cancelled — says so."""
    return Asking(UNATTENDED_WAITS, give_up)


@dataclass(frozen=True)
class RemoteFeatures:
    """What a remote can do, from the engine's report of it. ``precision_ns``: the finest
    difference of modification times it keeps; ``hashes``: the fingerprint kinds it keeps
    for each file, as the engine names them (``md5``, ``sha1``, ...)."""

    moves: bool                  # moves a file within itself
    copies: bool                 # copies a file within itself
    moves_folders: bool          # moves a folder whole within itself
    precision_ns: int
    hashes: Tuple[str, ...]
    reports_space: bool
    keeps_empty_folders: bool
    case_insensitive: bool
    duplicate_names: bool        # one folder may hold two entries of one name
    partial_uploads: bool        # writes under a temporary name first
    deletes_folders: bool        # deletes a folder whole in one operation
    encrypted: bool
    empties_trash: bool = False  # keeps what it deletes until it is emptied (the engine's ``CleanUp``)

    @property
    def moves_within(self) -> bool:
        """A file moves without leaving the service: by a move, or by a copy and a delete."""
        return self.moves or self.copies

    @property
    def keeps_times(self) -> bool:
        return self.precision_ns < MODTIME_NOT_SUPPORTED_NS


@dataclass(frozen=True)
class Space:
    """A remote's space as its service reports it; either figure is None when it gives none."""

    free: Optional[int]
    total: Optional[int]


@dataclass(frozen=True)
class RemoteEntry:
    """A file or folder of a remote: its path below the folder listed (backslash-separated,
    as the core spells relative paths), size, modification time and fingerprints."""

    path: str
    is_dir: bool
    size: int
    mtime_ns: int
    hashes: Mapping[str, str] = field(default_factory=dict)


_TIME = re.compile(r"^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:\d\d)$")


def parse_time(text: str) -> int:
    """An RFC 3339 time as the engine writes it, to nanoseconds since the epoch."""
    match = _TIME.match(text or "")
    if match is None:
        raise RemoteError(f"the engine reported a time it does not write: {text!r}")
    year, month, day, hour, minute, second, fraction, zone = match.groups()
    offset = 0 if zone == "Z" else (1 if zone[0] == "+" else -1) * (int(zone[1:3]) * 3600 + int(zone[4:6]) * 60)
    moment = datetime(int(year), int(month), int(day), int(hour), int(minute), int(second), tzinfo=timezone.utc)
    seconds = int(moment.timestamp()) - offset
    return seconds * 10 ** 9 + int((fraction or "").ljust(9, "0"))


def _entry(item: Mapping) -> RemoteEntry:
    """An entry of ``operations/list`` or ``operations/stat``, whose path the engine gives
    below the folder it was asked about. A folder's time is not used, so one the engine
    reports in a form it does not write reads as 0; a file's must be read."""
    path = str(item.get("Path") or "")
    hashes = item.get("Hashes") or {}
    if item.get("IsDir"):
        try:
            when = parse_time(str(item.get("ModTime") or ""))
        except RemoteError:
            when = 0
        return RemoteEntry(local_name(path), True, 0, when)
    return RemoteEntry(local_name(path), False, int(item.get("Size") or 0), parse_time(str(item.get("ModTime") or "")),
                       {str(k): str(v) for k, v in hashes.items() if v})


def _missing(reason: str) -> bool:
    """Whether an engine's reason says the file or folder asked about is not there."""
    return "not found" in reason


_NETWORK_FAILURES = ("dial tcp", "dial udp", "no such host", "connectex:", "connection refused", "i/o timeout",
                     "network is unreachable", "no route to host")
"""What the engine's reason holds when it could not reach the service at all: the
connection itself failed (Go's network errors, measured against a loopback remote whose
server is not running), not the service refusing what it was asked."""


def unreachable(reason: str) -> bool:
    """Whether an engine's reason says the service could not be reached — the computer
    offline, the server down — rather than that it answered with a refusal. Any other
    failure, a refused sign-in among them, is the service's answer and is reported as such."""
    text = reason.lower()
    return any(marker in text for marker in _NETWORK_FAILURES)


class _Stream(io.RawIOBase):
    """A served file's content read as it arrives, each read the engine breaks off raised as
    ``RemoteUnanswered`` naming the file."""

    def __init__(self, response, relative: str):
        super().__init__()
        self._response = response
        self._relative = relative

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        try:
            return self._response.read() if size is None or size < 0 else self._response.read(size)
        except UNANSWERED as exc:
            raise RemoteUnanswered(f"{self._relative}: the sync engine did not answer: {exc}") from None

    def readinto(self, buffer) -> int:
        data = self.read(len(buffer))
        buffer[:len(data)] = data
        return len(data)

    def close(self) -> None:
        if not self.closed:
            try:
                self._response.close()
            finally:
                super().close()


def _request_words(method: str, body: Mapping) -> str:
    """A request as the diagnostic log names it: its method and what it was asked about."""
    about = [str(body[key]) for key in ("fs", "remote", "srcFs", "srcRemote", "dstFs", "dstRemote") if body.get(key)]
    return without_queries(f"{method} ({', '.join(about)})" if about else method)


def _configuration_reason(reason: str) -> str:
    """Why the engine could not open a configuration, as it says it, without the wrapping of
    the failure it raises and without its advice to set ``RCLONE_CONFIG_PASS``: this tool
    removes every such variable, so the advice could not work."""
    reason = re.sub(r"^(panic received: )?(fatal error: )?", "", reason)
    reason = re.sub(r"^Failed to load config file \"[^\"]*\": ", "", reason)
    return re.sub(r"\s+-\s+set RCLONE_CONFIG_PASS\b.*$", "", reason)


class RemoteSession:
    """One engine answering for every remote of a configuration until ``close``.

    Every path is a carried relative path (backslash-separated) below the ``RemoteRoot``
    it is given with; '' is that folder itself. Each operation raises ``RemoteError`` with
    the engine's reason when it fails; a path that is not there is an answer (None or
    False) where the operation says so. ``note``: where each request left unanswered is
    told (the module's docstring); nowhere when not given. ``asking``: how a request left
    unanswered is asked again."""

    def __init__(self, engine: Engine, configuration: Configuration, *, patience: float = START_PATIENCE,
                 note: Optional[Note] = None, asking: Asking = ASK_ONCE_MORE):
        self.engine = engine
        self.configuration = configuration
        self._note: Note = note or (lambda text: None)
        self._asking = asking
        self._settle_lock = threading.Lock()
        self._control = RemoteControl()
        self._said: deque = deque(maxlen=_SAID_KEPT)     # (monotonic time, line)
        self._said_lock = threading.Lock()
        self._versions_kept = VersionsKept()             # guarded by _said_lock
        self._job = None
        try:
            self._process, self._job = start_controlled(
                engine, ["rcd", "--rc-serve", "--local-encoding", LOCAL_ENCODING, *NO_SERVICE_VERSIONS],
                self._control, configuration=configuration)
        except EngineError as exc:
            self._control.close()
            raise RemoteError(str(exc)) from None
        self._reader = threading.Thread(target=self._read_log, name="engine-session-log", daemon=True)
        self._reader.start()
        self._wait_up(patience)
        self.remotes = self._open()

    # --- the engine --------------------------------------------------------------

    def _read_log(self) -> None:
        for line in self._process.stderr:
            line = line.strip()
            if line:
                said = without_queries(line)
                with self._said_lock:
                    self._said.append((time.monotonic(), said))
                reason = versions_kept_reason(said)
                if reason is not None and not _RC_FAILURE.search(said):
                    self._kept(reason)

    def _kept(self, reason: str) -> None:
        """One more file whose earlier versions the service kept (``NO_SERVICE_VERSIONS``):
        counted, and the first of the session told to ``note`` with the service's reason."""
        with self._said_lock:
            first = not self._versions_kept.files
            self._versions_kept = VersionsKept(self._versions_kept.files + 1, reason)
        if first:
            self._note(f"remote session: the service did not let the engine remove the earlier versions of a file "
                       f"it changed, which stay counted against its storage: {reason}")

    @property
    def versions_kept(self) -> VersionsKept:
        """The files the session changed — moved, written or given a time — whose earlier
        versions the service kept, since it started."""
        with self._said_lock:
            return self._versions_kept

    def _said_since(self, moment: float) -> Tuple[str, ...]:
        """The engine's lines that came at ``moment`` or later, of those kept."""
        with self._said_lock:
            return tuple(line for at, line in self._said if at >= moment)

    def _last_said(self) -> str:
        """The engine's latest line; '' when it said none."""
        with self._said_lock:
            return self._said[-1][1] if self._said else ""

    def _wait_up(self, patience: float) -> None:
        deadline = time.monotonic() + patience
        while time.monotonic() < deadline:
            if self._process.poll() is not None:
                self._reader.join(timeout=5)
                said = re.sub(r"^\d{4}/\d\d/\d\d \d\d:\d\d:\d\d\s+", "", self._last_said())
                self.close()
                raise RemoteError(f"the sync engine ended as it started: {said or 'no message'}")
            try:
                self._control.call("rc/noopauth", timeout=2.0)
                return
            except UNANSWERED:
                time.sleep(0.1)
        self.close()
        raise RemoteError(f"the sync engine did not answer within {patience:.0f} seconds")

    def _open(self) -> Tuple[str, ...]:
        """Open the configuration — unlocked by its password command, once — and read its
        remotes' names. The engine reads its configuration only when an operation first
        needs it, and a configuration it cannot read or unlock then fails that operation
        while the engine runs on (measured), so the session opens it before anything else."""
        try:
            listed = self._call("config/listremotes", {})
        except RemoteError as exc:
            self.close()
            raise RemoteError(f"the configuration {self.configuration.path} cannot be opened: "
                              f"{_configuration_reason(str(exc))}") from None
        return tuple(str(name) for name in listed.get("remotes") or ())

    @property
    def pid(self) -> int:
        return self._process.pid

    def close(self) -> None:
        """End the engine: asked to quit, and ended when it does not."""
        if self._process.poll() is None:
            try:
                self._control.call("core/quit", timeout=2.0)
            except UNANSWERED:
                pass
            try:
                self._process.wait(5)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait(10)
        if self._job is not None:
            _Windows.get().close(self._job)
            self._job = None
        self._control.close()
        if self._process.stderr is not None:
            self._reader.join(timeout=5)
            self._process.stderr.close()

    def __enter__(self) -> "RemoteSession":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # --- calls -------------------------------------------------------------------

    def _asked(self, what: str, attempt: Callable[[], _T], *, repeatable: bool,
               asking: Optional[Asking] = None) -> _T:
        """``attempt``'s answer, ``what`` naming the request for the diagnostic log. One the
        engine gives no whole answer to (``RemoteUnanswered``) is told to ``note`` and, where
        ``repeatable`` — asking again leaves the remote as one asking would — asked again as
        ``asking`` says, the session's own unless given, until the engine has ended or its
        ``give_up`` says so; the last left unanswered, or a first not asked again, is raised,
        and one asked again that the engine refuses raises its ``RemoteError`` as a first
        would. A request the session's own asking leaves unanswered, or gives up on, settles
        the session (``_settle``); a request of that asking still being asked again then — one
        of several made at once — is not asked again."""
        own, asking = asking is None, asking or self._asking

        def settled() -> bool:
            return own and self._asking is not asking

        started = time.monotonic()
        try:
            return attempt()
        except RemoteUnanswered as exc:
            unanswered = exc
        heard = " | ".join(self._said_since(started)) or "nothing"
        head = f"remote session: {what} got no whole answer after {time.monotonic() - started:.1f} s ({unanswered})"
        if not repeatable and self._process.poll() is None:
            self._note(f"{head}; it is not asked again; the engine said meanwhile: {heard}")
            raise unanswered
        for asked in range(1, len(asking.waits) + 1):
            if self._process.poll() is not None:
                self._note(f"{head}; the engine has ended, so it is not asked again; the engine said meanwhile: "
                           f"{heard}")
                raise unanswered
            if settled():
                self._note(f"{head}; it is not asked again, since another request found the remote not answering; "
                           f"the engine said meanwhile: {heard}")
                raise unanswered
            if asking.give_up():
                self._note(f"{head}; it is not asked again, since the work it serves is being cancelled; the engine "
                           f"said meanwhile: {heard}")
                self._settle(own, asking)
                raise unanswered
            self._note(f"{head}; {asking.plan(asked)}; the engine said meanwhile: {heard}")
            if not self._waited(asking, asking.waits[asked - 1], settled):
                if settled():
                    self._note(f"remote session: {what} is not asked again: another request found the remote not "
                               f"answering")
                    raise unanswered
                self._note(f"remote session: {what} is not asked again: the work it serves is being cancelled")
                self._settle(own, asking)
                raise unanswered
            again = time.monotonic()
            try:
                found = attempt()
            except RemoteUnanswered as exc:
                unanswered, heard = exc, " | ".join(self._said_since(again)) or "nothing"
                waited = f"after {time.monotonic() - again:.1f} s ({exc})"
                if asked < len(asking.waits):
                    head = f"remote session: {what} got no whole answer when asked again, {waited}"
                    continue
                self._note(f"remote session: {what} got no whole answer when asked again either, {waited}; the "
                           f"engine said meanwhile: {heard}")
                self._settle(own, asking)
                raise
            except RemoteError as refusal:
                self._note(f"remote session: {what} was answered when asked again, after "
                           f"{time.monotonic() - again:.1f} s, with a refusal: {refusal}")
                raise
            self._note(f"remote session: {what} was answered when asked again, after "
                       f"{time.monotonic() - again:.1f} s")
            return found
        raise unanswered                     # not reached: the last asking returns or raises

    @staticmethod
    def _waited(asking: Asking, seconds: float, settled: Callable[[], bool] = _never) -> bool:
        """Wait ``seconds`` before asking again; False once ``asking``'s ``give_up`` or
        ``settled`` says so, each looked at every ``GIVE_UP_LOOK`` through the wait."""
        deadline = time.monotonic() + seconds
        while not asking.give_up() and not settled():
            left = deadline - time.monotonic()
            if left <= 0:
                return True
            time.sleep(min(left, GIVE_UP_LOOK))
        return False

    def _settle(self, own: bool, asking: Asking) -> None:
        """After the session's own asking left a request unanswered or gave up on it: every
        later request of the session is asked once more at once. The remote has shown it does
        not answer, and what the activity asks next records how it ended — the versions batch
        it left, the space a record reports — which is not worth that wait again. Settled once,
        whichever of several requests made at once settles it first."""
        if not own or asking == ASK_ONCE_MORE:
            return
        with self._settle_lock:
            if self._asking is not asking:
                return
            self._asking = ASK_ONCE_MORE
        self._note("remote session: the remote did not answer, so every later request of this session is "
                   "asked once more at once")

    def _call(self, method: str, body: dict, timeout: float = CALL_TIMEOUT, *, repeatable: bool = False,
              asking: Optional[Asking] = None) -> dict:
        """The method's answer; ``repeatable`` and ``asking``: as ``_asked``."""
        return self._asked(_request_words(method, body), lambda: self._call_once(method, body, timeout),
                           repeatable=repeatable, asking=asking)

    def _call_once(self, method: str, body: dict, timeout: float) -> dict:
        try:
            return self._control.call(method, body, timeout)
        except urllib.error.HTTPError as exc:
            raise RemoteError(self._refusal(exc)) from None
        except UNANSWERED as exc:
            raise RemoteUnanswered(f"the sync engine did not answer: {exc}") from None

    @staticmethod
    def _refusal(exc: urllib.error.HTTPError) -> str:
        try:
            reason = str(json.loads(exc.read()).get("error") or "")
        except (OSError, ValueError, AttributeError, http.client.HTTPException):
            reason = ""
        finally:
            exc.close()
        return without_queries(reason or f"the engine refused the request ({exc.code})")

    # --- what a remote is --------------------------------------------------------

    def features(self, root: RemoteRoot) -> RemoteFeatures:
        info = self._call("operations/fsinfo", {"fs": root.fs}, repeatable=True)
        found = info.get("Features") or {}
        return RemoteFeatures(
            moves=bool(found.get("Move")), copies=bool(found.get("Copy")),
            moves_folders=bool(found.get("DirMove")), precision_ns=int(info.get("Precision") or 0),
            hashes=tuple(str(h) for h in info.get("Hashes") or ()), reports_space=bool(found.get("About")),
            keeps_empty_folders=bool(found.get("CanHaveEmptyDirectories")),
            case_insensitive=bool(found.get("CaseInsensitive")), duplicate_names=bool(found.get("DuplicateFiles")),
            partial_uploads=bool(found.get("PartialUploads")), deletes_folders=bool(found.get("Purge")),
            encrypted=self._encrypts(root), empties_trash=bool(found.get("CleanUp")))

    def _encrypts(self, root: RemoteRoot) -> bool:
        try:
            self._call("backend/command", {"command": "encode", "fs": root.fs, "arg": ["mirrorhold"]},
                       repeatable=True)
        except RemoteError as exc:
            reason = str(exc)
            if "command not found" in reason or "doesn't support backend commands" in reason:
                return False
            raise
        return True

    def encoded(self, root: RemoteRoot, names: Sequence[str]) -> Tuple[str, ...]:
        """``names`` as the encrypted remote of ``root`` writes them on the remote beneath, in
        their order; a RemoteError where ``root``'s remote does not encrypt."""
        answer = self._call("backend/command", {"command": "encode", "fs": root.fs, "arg": list(names)},
                            repeatable=True)
        return tuple(str(name) for name in answer.get("result") or ())

    # --- the configuration -------------------------------------------------------

    def remote_names(self) -> Tuple[str, ...]:
        """The names of the remotes the configuration holds now; ``remotes`` holds those it
        held as the session opened."""
        return tuple(str(name) for name in self._call("config/listremotes", {}, repeatable=True).get("remotes") or ())

    def make_remote(self, name: str, kind: str, parameters: Mapping[str, str]) -> None:
        """Add the remote ``name`` of rclone's kind ``kind`` to the configuration, its
        passwords among ``parameters`` given plain: the engine obscures them and writes the
        file, locked again where it was, and asks nothing. Never asked again, since the first
        asking may have written it already; RemoteError when the engine did not make it."""
        answer = self._call("config/create", {"name": name, "type": kind, "parameters": dict(parameters),
                                              "opt": {"obscure": True, "nonInteractive": True}})
        if answer.get("Error") or answer.get("State"):
            raise RemoteError(f"the engine did not make the remote {name}: "
                              f"{answer.get('Error') or 'it asked for a setting it was not given'}")

    def space(self, root: RemoteRoot, *, asking: Optional[Asking] = None) -> Optional[Space]:
        """The space the service reports for the folder, or None when it reports none.
        ``asking``: as ``_asked``."""
        try:
            about = self._call("operations/about", {"fs": root.fs}, repeatable=True, asking=asking)
        except RemoteError as exc:
            if "doesn't support about" in str(exc):
                return None
            raise
        free, total = about.get("free"), about.get("total")
        if free is None and total is None:
            return None
        return Space(int(free) if free is not None else None, int(total) if total is not None else None)

    # --- reading -----------------------------------------------------------------

    def stat(self, root: RemoteRoot, relative: str, *, kinds: Sequence[str] = ()) -> Optional[RemoteEntry]:
        """The file or folder at ``relative``, or None when nothing is there; with the
        fingerprints of ``kinds`` the service keeps for a file."""
        opt = {"noMimeType": True}
        if kinds:
            opt.update(showHash=True, hashTypes=list(kinds))
        try:
            item = self._call("operations/stat", {"fs": root.fs, "remote": remote_path(relative),
                                                  "opt": opt}, repeatable=True).get("item")
        except RemoteError as exc:
            if _missing(str(exc)):
                return None
            raise
        return _entry(item) if item else None

    def list_folder(self, root: RemoteRoot, relative: str = "", *, hashes: bool = False,
                    kinds: Sequence[str] = ()) -> Optional[Tuple[RemoteEntry, ...]]:
        """The entries of one folder, their paths below ``root``; None when the folder is
        not there, which a service with no folders of its own never says: there a folder
        not there lists as empty. ``hashes``: with every fingerprint the service keeps;
        ``kinds``: with those kinds alone — a local remote computes each kind it is asked for
        by reading the file, so a caller asks only for the kind it compares."""
        below = remote_path(relative)
        opt = {"showHash": hashes or bool(kinds), "noMimeType": True}
        if kinds:
            opt["hashTypes"] = list(kinds)
        try:
            listed = self._call("operations/list", {"fs": root.fs, "remote": below, "opt": opt}, repeatable=True)
        except RemoteError as exc:
            if _missing(str(exc)):
                return None
            raise
        return tuple(_entry(item) for item in listed.get("list") or ())

    def walk(self, root: RemoteRoot, relative: str = "", *, visit: Visit, failed: Optional[Failed] = None,
             hashes: bool = False, kinds: Sequence[str] = (), progress: Optional[ListingProgress] = None) -> None:
        """List the folder at ``relative`` and, folder by folder, those ``visit`` returns.
        ``visit`` is given each folder listed with its entries, in the calling thread, as its
        listing ends; ``failed`` each folder whose listing failed, the failure raised where it
        is not given. ``hashes`` and ``kinds``: as ``list_folder``.

        One listing request a folder, measured against a recursive listing's one for the
        whole tree on a service that offers it: what a pause and a cancel cost. Up to
        ``PARALLEL_REQUESTS`` folders are asked for at once, each request waiting mostly on the
        service's latency. ``progress`` is told the entries seen so far before each folder is
        asked for, as a local listing tells it, so a pause holds the walk — the folders asked
        for meanwhile finish — and a cancel, or anything ``visit`` or ``failed`` raises, ends
        it once those have."""
        waiting: List[str] = [relative]
        running: Dict[Future, str] = {}
        seen = 0
        with ThreadPoolExecutor(max_workers=PARALLEL_REQUESTS, thread_name_prefix="remote-listing") as pool:
            while waiting or running:
                while waiting and len(running) < PARALLEL_REQUESTS:
                    if progress is not None:
                        progress(seen)
                    folder = waiting.pop()
                    running[pool.submit(self.list_folder, root, folder, hashes=hashes, kinds=kinds)] = folder
                done, _ = wait(running, return_when=FIRST_COMPLETED)
                for future in done:
                    folder = running.pop(future)
                    try:
                        entries = future.result()
                    except RemoteError as exc:
                        if failed is None:
                            raise
                        failed(folder, exc)
                        continue
                    seen += len(entries or ())
                    waiting.extend(visit(folder, entries))
        if progress is not None:
            progress(seen)

    def list_tree(self, root: RemoteRoot, relative: str = "", *, hashes: bool = False, kinds: Sequence[str] = (),
                  progress: Optional[ListingProgress] = None) -> Optional[Tuple[RemoteEntry, ...]]:
        """Every entry below the folder at ``relative``, walked as ``walk`` does; None when
        the folder is not there. A folder below it gone since its parent was listed is passed
        over."""
        found: List[RemoteEntry] = []
        present = [True]

        def visit(folder: str, entries: Optional[Tuple[RemoteEntry, ...]]) -> List[str]:
            if entries is None:
                if folder == relative:
                    present[0] = False
                return []
            found.extend(entries)
            return [entry.path for entry in entries if entry.is_dir]

        self.walk(root, relative, visit=visit, hashes=hashes, kinds=kinds, progress=progress)
        return tuple(found) if present[0] else None

    def read(self, root: RemoteRoot, relative: str, limit: Optional[int] = None) -> Optional[bytes]:
        """The file's content, its first ``limit`` bytes when given; None when it is not there."""
        if limit is not None and limit <= 0:
            return b""
        headers = {"Range": f"bytes=0-{limit - 1}"} if limit is not None else {}

        def whole() -> Optional[bytes]:
            response = self._served_once(root, relative, headers)
            if response is None:
                return None
            try:
                with response:
                    return response.read()
            except UNANSWERED as exc:
                raise RemoteUnanswered(f"{relative}: the sync engine did not answer: {exc}") from None

        data = self._asked(_request_words("read", {"fs": root.joined(relative).fs}), whole, repeatable=True)
        if data is None:
            return None
        return data if limit is None else data[:limit]

    def open_file(self, root: RemoteRoot, relative: str) -> Optional[BinaryIO]:
        """The file's content as a stream read from its start, for a file too large to hold
        whole; None when it is not there. Opening it is asked again when unanswered; a read
        of the stream that the engine breaks off raises ``RemoteError``; the caller closes it."""
        response = self._asked(_request_words("read", {"fs": root.joined(relative).fs}),
                               lambda: self._served_once(root, relative, {}), repeatable=True)
        return _Stream(response, relative) if response is not None else None

    def _served_once(self, root: RemoteRoot, relative: str, headers: Mapping[str, str]):
        """The engine's response serving the file (``--rc-serve``), open; None when it is not there."""
        target = urllib.parse.quote(f"[{root.fs}]", safe="[]:/") + "/" + urllib.parse.quote(
            remote_path(relative), safe="/")
        try:
            return self._control.request(target, headers=headers, timeout=CALL_TIMEOUT)
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code == 404:
                return None
            if exc.code == 416:
                return io.BytesIO()          # a range past the end of an empty file
            raise RemoteError(f"{relative}: the engine refused to read it ({exc.code}); a folder reads so too") \
                from None
        except UNANSWERED as exc:
            raise RemoteUnanswered(f"{relative}: the sync engine did not answer: {exc}") from None

    def local_fingerprint(self, path: Path, kind: str, *, give_up: Callable[[], bool] = lambda: False,
                          look: float = 0.1) -> Optional[str]:
        """The ``kind`` fingerprint of a file of this computer, as the engine computes it by
        reading the file (``operations/hashsumfile``, run as a job of the engine's): for a kind
        this tool does not compute itself. None when ``give_up`` said so before it was done,
        the engine's job then told to stop; RemoteError when the engine could not compute it."""
        started = self._call("operations/hashsumfile", {"fs": str(path.parent), "remote": engine_name(path.name),
                                                        "hashType": kind, "_async": True})
        job = started.get("jobid")
        while True:
            status = self._call("job/status", {"jobid": job}, repeatable=True)
            if status.get("finished"):
                found = str((status.get("output") or {}).get("hash") or "")
                if not status.get("success") or not found:
                    raise RemoteError(f"{path.name}: {without_queries(str(status.get('error') or 'no fingerprint'))}")
                return found.lower()
            if give_up():
                try:
                    self._call("job/stop", {"jobid": job})
                except RemoteError:
                    pass                     # the engine ends with the session in any case
                return None
            time.sleep(look)

    # --- writing -----------------------------------------------------------------

    def write(self, root: RemoteRoot, relative: str, data: bytes) -> None:
        """Write a small file whole, replacing one there under its name; its folder is made.
        A refusal saying only that the service kept the file's earlier versions comes after
        the upload is complete (``NO_SERVICE_VERSIONS``): the file is written, and the kept
        versions are counted (``versions_kept``)."""
        folder, _, name = remote_path(relative).rpartition("/")
        boundary = uuid.uuid4().hex
        quoted = name.replace("\\", "\\\\").replace('"', '\\"')
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{quoted}\"\r\n"
                "Content-Type: application/octet-stream\r\n\r\n").encode("utf-8") + bytes(data) \
            + f"\r\n--{boundary}--\r\n".encode("ascii")
        query = urllib.parse.urlencode({"fs": root.fs, "remote": folder})

        def upload() -> None:
            try:
                with self._control.request(f"operations/uploadfile?{query}", data=body, timeout=CALL_TIMEOUT,
                                           headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}) \
                        as response:
                    response.read()
            except urllib.error.HTTPError as exc:
                refusal = self._refusal(exc)
                kept = versions_kept_reason(refusal)
                if kept is None:
                    raise RemoteError(f"{relative}: {refusal}") from None
                self._kept(kept)
            except UNANSWERED as exc:
                raise RemoteUnanswered(f"{relative}: the sync engine did not answer: {exc}") from None

        self._asked(_request_words("write", {"fs": root.joined(relative).fs}), upload, repeatable=False)

    def move_file(self, root: RemoteRoot, old: str, new: str) -> None:
        """Move a file within the remote. A file already at ``new`` is replaced: the caller
        that must not replace one looks first."""
        self._call("operations/movefile", {"srcFs": root.fs, "srcRemote": remote_path(old),
                                           "dstFs": root.fs, "dstRemote": remote_path(new)})

    def move_folder(self, root: RemoteRoot, old: str, new: str) -> None:
        """Move a folder whole within the remote, its files keeping their times: in one
        operation where the service moves folders, else file by file, the emptied folders
        removed. Into a folder already at ``new`` its files are merged, a file of the same
        name replaced: the caller that must not replace one looks first. Moving file by file
        leaves the emptied folder itself (measured on SFTP, WebDAV and a local remote), which
        is then removed."""
        self._call("sync/move", {"srcFs": root.joined(old).fs, "dstFs": root.joined(new).fs,
                                 "deleteEmptySrcDirs": True})
        left = self.stat(root, old)
        if left is not None and left.is_dir:
            self._call("operations/rmdirs", {"fs": root.joined(old).fs, "remote": "", "leaveRoot": False})

    def make_folder(self, root: RemoteRoot, relative: str = "") -> None:
        """Make the folder and those it lies in; a service with no folders of its own makes
        none, and the folder exists once a file lies in it."""
        self._call("operations/mkdir", {"fs": root.fs, "remote": remote_path(relative)}, repeatable=True)

    def remove_empty_folders(self, root: RemoteRoot, relative: str) -> None:
        """Remove the folder at ``relative`` and every folder in it that holds nothing,
        deepest first (``operations/rmdirs``); a folder holding a file, and the file, stay."""
        self._call("operations/rmdirs", {"fs": root.joined(relative).fs, "remote": "", "leaveRoot": False})

    def delete_file(self, root: RemoteRoot, relative: str) -> bool:
        """Delete one file; False when it was not there."""
        try:
            self._call("operations/deletefile", {"fs": root.fs, "remote": remote_path(relative)})
        except RemoteError as exc:
            if _missing(str(exc)):
                return False
            raise
        return True

    def delete_folder(self, root: RemoteRoot, relative: str) -> bool:
        """Delete a folder and everything in it; False when it was not there. The folder is
        looked for first: deleting one that is not there fails in words of each service's
        own, and not at all on a service with no folders of its own (measured)."""
        if self.stat(root, relative) is None:
            return False
        self._call("operations/purge", {"fs": root.fs, "remote": remote_path(relative)})
        return True
