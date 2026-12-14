"""An encrypted remote made from the window as a destination is added, and what to keep of it
given back once (``mirrorhold.remotes.encrypt``). No toolkit.

*Add destination* offers *Encrypt it* under *Folder of a remote* once the engine has said
whether the chosen remote encrypts (``offer``): ticked where it does not, not offered where it
does, and offered unticked, with why, where the engine could not tell. Encrypting stays the
user's choice. *Add* with it ticked opens *Encrypt backups on <remote>*, whose fields
(``EncryptDraft``) are read on every change by the checks that need no engine
(``read_draft``). The engine's checks run as the window opens (``opening_check``) — whether
the configuration is locked, which alone shows the lock's fields, and every check that
changes nothing — and again under *Make it* (``make_remote``), before the configuration is
locked or written.

An engine that read the configuration holds the file as it read it and writes all of it back
whenever it writes: one that read it unlocked writes it unlocked, and any writes it without a
remote added since. *Make it* therefore first ends *Add destination*'s browsing session and
waits until no engine the editor's windows started is alive (``remote_model.engines_in_use``) —
the editor's looks at the job's remote folders, an earlier window's session still ending, the
opening check of a window cancelled — and its own opening check is over before *Make it* is
offered.

The settings that open a configuration just locked are saved by the window's own thread
(``Handover``), while the core holds the admission lock: the window's session of the job file
is never touched from another thread. The passwords reach the window once, in
``Outcome.made``, whose recovery details the window shows and keeps nowhere; the core's
refusals are said in the window's words (``window_words``).
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Optional, Sequence, Tuple, TypeVar

from mirrorhold.contract_errors import ContractError
from mirrorhold.endpoints.endpoint import RemoteEndpoint
from mirrorhold.engine.rclone import Engine
from mirrorhold.jobs.model import Job, Preferences, RemoteSettings, Unlock
from mirrorhold.remotes.encrypt import (CHOOSE_COMMAND, CLEAR_IT, DEFAULT_FOLDER, NOT_LOCKED, REMEMBER_IT,
                                        EncryptRefused, Lock, Made, check_passwords, check_request, default_name,
                                        examine, is_locked, lock, make, new_passwords)

from .formatting import sentence
from .prefs_model import command_words
from .remote_model import engine_in_use, window_reason

ENCRYPT_IT = "Encrypt it"
ENCRYPT_NOTE = ("Makes an encrypted remote over this one and backs up to a folder of it, so the service receives "
                "the files' contents and names encrypted. Its passwords are given back once, to keep somewhere "
                "other than this computer.")
ASKING_ENCRYPTS = "Asking whether it encrypts..."
ENCRYPTS_ALREADY = "It encrypts already."
FOLDER_OF_NEW = "A folder of the encrypted remote, made by the first backup."

NAME_LABEL = "Name"
OVER_LABEL = "Lies over"
OVER_NOTE = "A folder that holds nothing yet: the encrypted remote keeps the encrypted files there."
MADE_PASSWORDS = "Make its two passwords, long and random"
OWN_PASSWORDS = "Type its passwords:"
PASSWORD_LABEL = "Password"
SALT_LABEL = "Salt password"
SALT_NOTE = "A second password, another one, which rclone mixes into the first."
LOCK_TITLE = "Lock the rclone configuration"
LOCK_NOTE = ("The configuration is not locked, and rclone keeps a remote's passwords in it only obscured, so it is "
             "locked first. Automatic runs then open it with:")
NEW_PASSWORD = "Its new password"
AGAIN = "The same again"
MAKE_IT = "Make it"

OPENING = "Asking the engine about the configuration and {remote}..."
ENDING = "Ending this window's engine..."
CHECKING = "Checking the configuration and {remote}..."
LOCKING = "Locking the configuration..."
MAKING = "Making the encrypted remote..."
TYPE_NAME = "Type the encrypted remote's name."
TYPE_PASSWORDS = "Type the password and the salt password."
TYPE_LOCK_PASSWORD = "Type the configuration's new password twice."
LOCK_PASSWORDS_DIFFER = "The two passwords typed for the configuration differ."
TYPE_COMMAND = "Type the command that prints the configuration's password."
LOCK_FIRST = ("The rclone configuration is not locked now, and rclone keeps an encrypted remote's passwords only "
              "obscured: choose how it is locked, then Make it again.")
NOT_SAVEABLE = ("Nothing was locked: {why}, so it could not then say how the locked configuration is opened. Close the "
                "job's editor and open it again.")

KEEP_TITLE = "Keep these somewhere other than this computer"
KEEP_NOTE = ("Shown this once. Copy them or save them, then keep them somewhere other than this computer, such as a "
             "password manager or a drive kept elsewhere.")
KEPT = "I have kept them somewhere else"
COPY = "Copy"
SAVE_AS = "Save as..."
DONE = "Done"

HANDOVER_PATIENCE = 30.0
"""Seconds a thread waits for the window's thread to take up the work it hands over: the
window polls far more often, so a longer wait means the window is gone."""

_REMEDIES = ((REMEMBER_IT, "type it under Remember its password in File > Preferences"),
             (CHOOSE_COMMAND, "type your command under A command prints it in File > Preferences"),
             (CLEAR_IT, "delete it once no program keeps it open"))

T = TypeVar("T")


def title(remote: str) -> str:
    return f"Encrypt backups on {remote}"


def _said(text: str, names: Sequence[str] = ()) -> str:
    """``text`` as a sentence, its first letter in upper case unless it begins with one of
    ``names``: a remote's name is written as the configuration spells it."""
    text = text.rstrip(".")
    if not any(name and text.startswith(name) for name in names):
        text = sentence(text)
    return text + "."


def window_words(reason: str, names: Sequence[str] = ()) -> str:
    """A refusal of ``remotes.encrypt`` as a sentence of the window's, its remedies in the
    window's terms; ``names``: the remotes it may begin with."""
    if reason == NOT_LOCKED:
        return LOCK_FIRST
    for core, window in _REMEDIES:
        reason = reason.replace(core, window)
    return _said(window_reason(reason), names)


# --- Add destination's line ----------------------------------------------------------------

@dataclass(frozen=True)
class Offer:
    """*Encrypt it* for the remote chosen: whether it is ``shown``, whether it can be changed,
    whether it is ticked as the answer arrives, and a ``note`` beside it."""

    shown: bool
    enabled: bool = False
    ticked: bool = False
    note: str = ""


def offer(*, asking: bool, encrypts: Optional[bool] = None, failure: str = "") -> Offer:
    """*Encrypt it* as the engine's answer about the chosen remote stands: still asked,
    encrypting or not, or ``failure`` with why it could not tell."""
    if asking:
        return Offer(True, note=ASKING_ENCRYPTS)
    if failure:
        return Offer(True, enabled=True, note=f"Whether it encrypts could not be asked: {failure.rstrip('.')}.")
    if encrypts:
        return Offer(False, note=ENCRYPTS_ALREADY)
    return Offer(True, enabled=True, ticked=True)


# --- the window that makes it --------------------------------------------------------------

@dataclass(frozen=True)
class EncryptDraft:
    """The window's fields as typed. ``folder``: the destination's, inside the encrypted
    remote, as *Add destination* holds it; ``over``: the folder of ``remote`` it lies over."""

    remote: str
    folder: str
    name: str
    over: str = DEFAULT_FOLDER
    own_passwords: bool = False
    password: str = field(default="", repr=False)
    salt: str = field(default="", repr=False)
    unlock: Unlock = Unlock.REMEMBERED
    lock_password: str = field(default="", repr=False)
    lock_again: str = field(default="", repr=False)
    lock_command: str = ""


def new_draft(remote: str, folder: str) -> EncryptDraft:
    return EncryptDraft(remote, folder, default_name(remote))


@dataclass(frozen=True)
class Request:
    """What *Make it* hands the engine: ``passwords`` None to have them made, ``lock`` None
    where the configuration was found locked."""

    over: RemoteEndpoint
    name: str
    destination: RemoteEndpoint
    passwords: Optional[Tuple[str, str]] = field(default=None, repr=False)
    lock: Optional[Lock] = field(default=None, repr=False)


@dataclass(frozen=True)
class Reading:
    """The draft read: the request, or the line saying what is still to type — ``wrong``
    where it says what is wrong instead."""

    request: Optional[Request] = None
    line: str = ""
    wrong: bool = False


def _wrong(line: str) -> Reading:
    return Reading(line=line, wrong=True)


def check_unsaved(over: RemoteEndpoint, unsaved: Sequence[RemoteEndpoint]) -> None:
    """EncryptRefused where ``over`` holds or lies inside a remote destination of the job being
    edited, not saved yet, which the job file cannot show ``check_request``."""
    for remote in unsaved:
        if remote.overlaps(over):
            raise EncryptRefused(f"{over.describe()} holds or lies inside {remote.describe()}, a destination of this "
                                 "job: its runs would take the encrypted files for their own; choose a folder of "
                                 "its own")


def read_draft(draft: EncryptDraft, jobs: Sequence[Job], unsaved: Sequence[RemoteEndpoint], *,
               lock_needed: bool) -> Reading:
    """The draft as *Make it* would take it, by every check that needs no engine; the lock's
    fields are read only where the configuration was found unlocked (``lock_needed``)."""
    name = draft.name.strip()
    if not name:
        return Reading(line=TYPE_NAME)
    try:
        over = RemoteEndpoint(draft.remote, draft.over.strip())
    except ContractError as exc:
        return _wrong(_said(f"the folder it lies over: {exc.message}"))
    try:
        check_request(jobs, over, name)
        check_unsaved(over, unsaved)
    except EncryptRefused as exc:
        return _wrong(window_words(str(exc), (draft.remote, name)))
    try:
        destination = RemoteEndpoint(name, draft.folder)
    except ContractError as exc:
        return _wrong(_said(f"the destination's folder: {exc.message}"))
    passwords = None
    if draft.own_passwords:
        if not draft.password or not draft.salt:
            return Reading(line=TYPE_PASSWORDS)
        try:
            check_passwords(draft.password, draft.salt)
        except EncryptRefused as exc:
            return _wrong(window_words(str(exc)))
        passwords = (draft.password, draft.salt)
    how = None
    if lock_needed:
        if draft.unlock is Unlock.COMMAND:
            words = command_words(draft.lock_command)
            if not words:
                return Reading(line=TYPE_COMMAND)
            how = Lock(Unlock.COMMAND, command=words)
        else:
            if not draft.lock_password or not draft.lock_again:
                return Reading(line=TYPE_LOCK_PASSWORD)
            if draft.lock_password != draft.lock_again:
                return _wrong(LOCK_PASSWORDS_DIFFER)
            how = Lock(Unlock.REMEMBERED, password=draft.lock_password)
    return Reading(Request(over, name, destination, passwords, how),
                   f"Backups go to {destination.describe()}.")


def opening_check(preferences: Preferences, store_path: Path, jobs: Sequence[Job], draft: EncryptDraft,
                  unsaved: Sequence[RemoteEndpoint], *, engine: Optional[Engine] = None) -> Tuple[Optional[bool], str]:
    """As the window opens: whether the configuration is locked — None where that cannot be
    told — and what the engine finds wrong with the remote and name the window opens with, ''
    for nothing. A request the job file alone refuses is left to ``read_draft`` to say."""
    with engine_in_use():
        try:
            locked = is_locked(preferences, engine=engine)
        except EncryptRefused as exc:
            return None, window_words(str(exc))
        reading = read_draft(replace(draft, own_passwords=False), jobs, unsaved, lock_needed=False)
        if reading.request is None:
            return locked, ""
        try:
            examine(preferences, store_path, jobs, reading.request.over, reading.request.name, engine=engine)
        except EncryptRefused as exc:
            return locked, window_words(str(exc), (draft.remote, reading.request.name))
        return locked, ""


@dataclass(frozen=True)
class Outcome:
    """What *Make it* came to: the remote ``made``, which may stand beside a ``refusal`` too,
    and whether the configuration is ``locked`` as last measured — None where a refusal leaves
    that unknown."""

    made: Optional[Made] = field(default=None, repr=False)
    refusal: str = ""
    locked: Optional[bool] = None


class _NotSaved(Exception):
    """The settings that open the configuration just locked could not be saved; why."""


def make_remote(request: Request, preferences: Preferences, store_path: Path, jobs: Sequence[Job], *,
                quiet: Callable[[], None], save: Callable[[RemoteSettings], None],
                save_refusal: Callable[[], str] = lambda: "", say: Callable[[str], None] = lambda text: None,
                engine: Optional[Engine] = None) -> Outcome:
    """*Make it*, off the window's thread: the window's engine sessions ended (``quiet``),
    every check that changes nothing made again — ``save_refusal`` among them, why the job
    file could not be saved now — the configuration locked as ``request.lock`` says where it
    is not, the settings that open it handed to ``save`` as soon as it is, and the remote
    made. ``say`` is told each stage as it begins."""
    say(ENDING)
    quiet()
    remote = request.over.remote
    locked: Optional[bool] = None
    try:
        say(CHECKING.format(remote=remote))
        check_request(jobs, request.over, request.name)
        locked = is_locked(preferences, engine=engine)
        examine(preferences, store_path, jobs, request.over, request.name, engine=engine)
        if not locked:
            if request.lock is None:
                return Outcome(refusal=LOCK_FIRST, locked=False)
            unsaveable = save_refusal()
            if unsaveable:
                return Outcome(refusal=NOT_SAVEABLE.format(why=unsaveable), locked=False)
            say(LOCKING)
            locked = None

            def keep(settings: RemoteSettings) -> None:
                try:
                    save(settings)
                except Exception as exc:  # said in the window: the file is locked, its settings not saved
                    raise _NotSaved(str(exc) or type(exc).__name__) from None

            settings = lock(preferences, store_path, request.lock, keep, engine=engine)
            locked = True
            preferences = replace(preferences, remotes=settings)
        password, salt = request.passwords or new_passwords()
        say(MAKING)
        made = make(preferences, store_path, jobs, request.over, request.name, password, salt, engine=engine)
    except EncryptRefused as exc:
        return Outcome(exc.made, window_words(str(exc), (remote, request.name)), locked)
    except _NotSaved as exc:
        return Outcome(refusal=f"The configuration is locked, but the job file could not be saved to say how it is "
                               f"opened ({exc}): choose how it is opened in File > Preferences.", locked=True)
    return Outcome(made, locked=True)


class WindowGone(Exception):
    """The window's thread did not take up work handed to it: the window is gone."""


class Handover:
    """Work a thread hands to the window's thread, which runs it at its next poll (``serve``)
    while the thread waits for its result — the work's exception raised in the thread
    instead — or ``WindowGone`` where nothing took the work up within ``patience`` seconds."""

    def __init__(self, patience: float = HANDOVER_PATIENCE):
        self._lock = threading.Lock()
        self._pending: Optional[tuple] = None
        self._patience = patience

    def call(self, work: Callable[[], T]) -> T:
        done, box = threading.Event(), {}
        with self._lock:
            self._pending = (work, done, box)
        if not done.wait(self._patience):
            with self._lock:
                if self._pending is not None and self._pending[1] is done:
                    self._pending = None
                    raise WindowGone("the window did not answer")
            done.wait()                      # taken up: the window's thread is running it
        if "error" in box:
            raise box["error"]
        return box["value"]

    def serve(self) -> None:
        with self._lock:
            pending, self._pending = self._pending, None
        if pending is None:
            return
        work, done, box = pending
        try:
            box["value"] = work()
        except Exception as exc:  # raised again in the thread that handed the work over
            box["error"] = exc
        finally:
            done.set()


# --- the window shown once -----------------------------------------------------------------

def recovery_file_name(made: Made) -> str:
    """What *Save as...* offers to name the file."""
    return f"{made.name} - keep elsewhere.txt"


def write_recovery(path: Path, text: str) -> None:
    """The recovery details, whole, as UTF-8 text of Windows' line ends."""
    with open(path, "w", encoding="utf-8", newline="\r\n") as file:
        file.write(text + "\n")
