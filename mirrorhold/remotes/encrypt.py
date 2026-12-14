"""Making an encrypted remote in the user's rclone configuration when the user asks for one:
the one change this tool makes to that configuration besides locking it.

The engine writes both changes, so the configuration is still never read here: a remote of
rclone's ``crypt`` kind is added through a session's remote control (``RemoteSession.
make_remote``), its passwords in that request alone, never on a command line or in a file of
this tool's; and the file is locked by the engine's own ``config encryption set``, the new
password printed to it by the unlock the user chose.

What every encrypted remote made here holds:

- A name of its own, ``<remote>-encrypted`` unless another is given. A name the configuration
  already holds is refused, never written over.
- The folder it lies over: one of a remote the configuration holds, ``MirrorHold`` at its
  top unless another is given, holding nothing yet. Never the remote's top, nor a folder
  that holds files already, whose names it would read as names that cannot be decrypted —
  another encrypted remote's among them, its passwords mixed with a second set; never a
  remote that encrypts already; never a folder that holds or lies inside a destination of
  the job file, whose runs would take the encrypted files for their own. A destination named
  through another remote that wraps one is not seen, as everywhere: what a remote wraps is in
  the configuration, which is never read.
- File and folder names encrypted and encoded in base32768 (``NAME_ENCODING``). OneDrive
  caps a path at 400 characters (rclone's OneDrive documentation), and rclone's default
  encoding, base32, makes every name of up to 15 bytes 26 characters long, where base32768
  makes it 9 (measured on the pinned engine): over a tree of code and documents on the
  development machine, no path would pass the cap in base32768, and nearly half would in
  base32.
- Two passwords, the second the salt rclone advises: long and random (``new_passwords``)
  unless the user types their own, never the same, and neither holding a character the
  recovery command could not hand rclone whole (``UNPASSABLE``).

rclone keeps a remote's passwords obscured, which it calls reversible, so an encrypted remote
in a configuration anyone can read hides nothing from whoever reads the file. One is
therefore made only in a locked configuration (``make`` refuses an unlocked one), and
``lock`` first locks one that opens without a password, with the password the user chooses —
remembered for their Windows account (``seal``), or printed by a command of their own.
``examine`` makes every check that changes nothing before that, so a configuration is never
locked for a remote that could not then be made.

An engine started on the configuration before a change holds the file as it read it, and
writes all of it back whenever it writes — as it does on renewing a service's sign-in. One
that read it unlocked then writes it unlocked again, without the remote added since (measured
on the pinned engine). Both changes are therefore refused while any run, verification or
repair in progress names a remote, at work or waiting — or has not yet said what it claims —
since its engine opens the configuration with the unlock it read as it started; and each is
made under the admission lock, so none is admitted meanwhile (``records.admission``) — a
lock with the settings that open the file saved before that lock is let go. A preview or a
look takes no turn, here as everywhere: an engine of one still open goes on holding the file
as it read it.

The passwords and the settings are shown to the user once, to keep somewhere other than this
computer (``Made.recovery``): without them the backups the remote encrypts cannot be read
once the configuration, or the Windows account that remembers its password, is lost. A
refusal that comes once the engine was asked to make the remote carries it
(``EncryptRefused.made``), its passwords given back all the same, since it may stand.
"""
from __future__ import annotations

import secrets
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Iterator, List, Optional, Sequence, Tuple

from ..contract_errors import ContractError
from ..endpoints.endpoint import RemoteEndpoint, check_remote_name
from ..engine.rclone import Configuration, Engine, EngineError, RemoteRoot, open_engine, run_engine
from ..engine.remote import RemoteError, RemoteSession, RemoteUnanswered
from ..invocation import unlock_command
from ..jobs.model import Job, Preferences, RemoteSettings, Unlock
from ..locations import RuntimeLayout, runtime_layout
from ..records.admission import Activity
from ..records.lock import holding
from ..records.status import observe_runs
from . import seal
from .reach import NO_CONFIGURATION, RemoteSetupError, open_session

DEFAULT_FOLDER = "MirrorHold"
"""The folder an encrypted remote lies over when none is given, at its remote's top."""

NAME_SUFFIX = "-encrypted"
"""What an encrypted remote's name adds to its remote's when none is given."""

NAME_ENCODING = "base32768"
"""How the encrypted remote writes encrypted names: the shortest rclone offers for a service
that counts a name's characters (the module's docstring)."""

SETTINGS = {"filename_encryption": "standard", "directory_name_encryption": "true",
            "filename_encoding": NAME_ENCODING}
"""What every encrypted remote made here is given beside what it lies over and its passwords:
file and folder names encrypted, in ``NAME_ENCODING``."""

PASSWORD_BYTES = 24
"""The randomness of a password made here: 192 bits, written as 32 characters."""

PROBE = "mirrorhold"
PROBE_ENCODED = 9
"""A name of 10 bytes, and its length once encrypted in ``NAME_ENCODING`` (measured): how a
remote made is known to have taken its settings."""

LOCKED = "unable to decrypt configuration"
"""The engine's words for a configuration it cannot open without its password."""

LOCK_PATIENCE = 60.0
"""Seconds the engine has to lock the configuration: it reads, encrypts and writes one file."""

NOT_LOCKED = ("the rclone configuration is not locked: rclone keeps an encrypted remote's passwords only "
              "obscured, so whoever can read the file could read the backups; lock it first")
"""Why an encrypted remote is not made in an unlocked configuration."""


UNPASSABLE = '"\\\u2018\u2019\u201a\u201b'
"""What a password or the folder may not hold: Windows PowerShell 5.1 hands a program a double
quotation mark mangled, and a backslash that ends an argument it quotes, and reads the
typographic single quotes as quotes of its own, so the recovery command would make a remote
that cannot read the backups."""

# The remedies ``lock``'s refusals name in the command line's terms, which the window says in
# its own (``mirrorhold_gui.encrypt_model.window_words``).
REMEMBER_IT = "remember it with 'mirrorhold password set'"
CHOOSE_COMMAND = "choose your command with 'mirrorhold remotes --unlock command --unlock-command PROGRAM ARG ...'"
CLEAR_IT = "remove it with 'mirrorhold password clear'"


class EncryptRefused(Exception):
    """An encrypted remote was not made, or the configuration not locked; why, in words.
    ``made``: the remote, where the refusal came once the engine was asked to make it — it
    may stand in the configuration, so its passwords are given back all the same."""

    def __init__(self, reason: str, made: Optional["Made"] = None):
        super().__init__(reason)
        self.made = made


@dataclass(frozen=True)
class Lock:
    """How an unlocked configuration is locked: with ``password``, remembered for the user's
    Windows account (``Unlock.REMEMBERED``), or with what the user's ``command`` prints
    (``Unlock.COMMAND``)."""

    unlock: Unlock
    password: str = ""
    command: Tuple[str, ...] = ()


@dataclass(frozen=True)
class Made:
    """An encrypted remote made: its name, the folder it lies over, its two passwords and the
    configuration that holds it."""

    name: str
    over: RemoteEndpoint
    password: str
    salt: str
    configuration: str

    def recovery(self) -> str:
        """What the user keeps somewhere other than this computer: enough to make the remote
        again with rclone alone, once the remote it lies over is made again."""
        arguments = " ".join(_quoted(word) for word in (
            "config", "create", self.name, "crypt", f"remote={self.over.describe()}", f"password={self.password}",
            f"password2={self.salt}", *(f"{key}={value}" for key, value in SETTINGS.items()), "--obscure"))
        return "\n".join((
            f"The encrypted remote {self.name}, in the rclone configuration {self.configuration}:",
            f"  lies over       {self.over.describe()}",
            f"  password        {self.password}",
            f"  salt password   {self.salt}",
            f"  names           encrypted, folder names too, in {NAME_ENCODING}",
            "Keep these somewhere other than this computer: once this computer or its rclone configuration is",
            "lost, the backups this remote encrypts cannot be read without them. To make the remote again, once",
            f"the remote {self.over.remote} is made again, run in PowerShell in rclone's folder:",
            f"  .\\rclone.exe {arguments}"))


def _quoted(word: str) -> str:
    """``word`` as PowerShell passes it on whole: in single quotes, each of its own doubled,
    where it holds anything but letters, digits and ``-_.:=/\\``."""
    if word and all(c.isalnum() or c in "-_.:=/\\" for c in word):
        return word
    return "'" + word.replace("'", "''") + "'"


def default_name(remote: str) -> str:
    return remote + NAME_SUFFIX


def new_passwords() -> Tuple[str, str]:
    """Two passwords of ``PASSWORD_BYTES`` random bytes each, written in letters, digits,
    '-' and '_', so that they pass any shell and any form unchanged."""
    while True:
        password, salt = secrets.token_urlsafe(PASSWORD_BYTES), secrets.token_urlsafe(PASSWORD_BYTES)
        if password != salt:
            return password, salt


def _unpassable(text: str) -> str:
    """The characters of ``UNPASSABLE`` ``text`` holds, in words; '' for none."""
    found = sorted({c for c in text if c in UNPASSABLE})
    return ", ".join(f"U+{ord(c):04X} ({c})" for c in found)


def check_passwords(password: str, salt: str) -> None:
    """EncryptRefused when either is empty or holds a line break or an ``UNPASSABLE``
    character, or the two are the same: rclone salts the first with the second, which the
    same password would not salt."""
    for what, given in (("password", password), ("salt password", salt)):
        if not given or any(c in given for c in "\r\n\x00"):
            raise EncryptRefused(f"the {what} is empty or holds a line break")
        if _unpassable(given):
            raise EncryptRefused(f"the {what} holds {_unpassable(given)}, which the command that makes the remote "
                                 "again could not hand rclone whole: choose another")
    if password == salt:
        raise EncryptRefused("the salt password must differ from the password")


def check_request(jobs: Sequence[Job], over: RemoteEndpoint, name: str) -> None:
    """EncryptRefused, with why, for what the job file alone can judge: a name rclone would
    not take, the remote's top, or a folder that holds or lies inside a destination."""
    try:
        check_remote_name(name)
    except ContractError as exc:
        raise EncryptRefused(f"{exc.message}: a remote's name holds letters, digits, '_', '-', '.', '+', '@' and "
                             "spaces, and starts with none of '-' and a space") from None
    if name.casefold() == over.remote.casefold():
        raise EncryptRefused(f"the encrypted remote needs a name of its own, not {over.remote}'s")
    if not over.folder.strip("/"):
        raise EncryptRefused(f"name a folder of {over.remote} for the encrypted remote to lie over, such as "
                             f"{over.remote}:{DEFAULT_FOLDER}: at the remote's top it would read every other file "
                             "there as a name it cannot decrypt")
    if _unpassable(over.folder):
        raise EncryptRefused(f"the folder's name holds {_unpassable(over.folder)}, which the command that makes the "
                             "remote again could not hand rclone whole: choose another folder")
    for job in jobs:
        for number, destination in enumerate(job.destinations, start=1):
            remote = destination.remote
            if remote is not None and remote.overlaps(over):
                raise EncryptRefused(f"{over.describe()} holds or lies inside destination {number} of job "
                                     f"'{job.name}' ({remote.describe()}): that job's runs would take the encrypted "
                                     "files for its own; choose a folder of its own")


def _engine(preferences: Preferences, engine: Optional[Engine]) -> Engine:
    try:
        return engine or open_engine(preferences.engine_path)
    except EngineError as exc:
        raise EncryptRefused(f"the sync engine cannot be used: {exc}") from None


def is_locked(preferences: Preferences, *, engine: Optional[Engine] = None) -> bool:
    """Whether the configuration the preferences name opens only with its password: the
    engine lists its remotes given no unlock. EncryptRefused when none is named, it is not
    there — the engine would take a missing file for an empty one it may write — or it
    cannot be opened for another reason."""
    path = preferences.remotes.configuration
    if path is None:
        raise EncryptRefused(NO_CONFIGURATION)
    if not Path(path).is_file():
        raise EncryptRefused(f"{path}: no such file; name the configuration you made with rclone")
    try:
        result = run_engine(_engine(preferences, engine).path, ["listremotes"],
                            configuration=Configuration(Path(path)), timeout=LOCK_PATIENCE)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise EncryptRefused(f"the sync engine could not list the configuration's remotes: {exc}") from None
    if result.returncode == 0:
        return False
    if LOCKED in result.stderr:
        return True
    said = result.stderr.strip().splitlines()
    raise EncryptRefused(f"the configuration {path} cannot be opened: {said[-1] if said else 'no message'}")


def _named(activity: Activity) -> str:
    if not activity.readable or not activity.job_name:
        return "an activity whose status cannot be read now"
    return f"the {activity.kind} of '{activity.job_name}'"


def activities_in_progress(layout: RuntimeLayout) -> List[Activity]:
    """Every run, verification and repair alive, one that has not yet made its first attempt
    at its turn included: it read the job file, its unlock among it, as it started."""
    return [Activity.from_observed(r) for r in observe_runs(layout) if r.alive]


def _names_a_remote(activity: Activity) -> bool:
    """Whether an activity's engine may hold the configuration, now or later in its work:
    its claim names a remote's folder or reaches a remote, or it has none that can be read."""
    claim = activity.claim
    if claim is None:
        return True
    return claim.reaches_remote or any(isinstance(e, RemoteEndpoint) for e in claim.reads + claim.writes)


@contextmanager
def _unheld(store_path: Path) -> Iterator[None]:
    """Hold the admission lock while no activity names a remote (the module's docstring);
    EncryptRefused, naming one, while one does."""
    layout = runtime_layout(store_path)
    with holding(layout.admission_lock):
        holder = next((a for a in activities_in_progress(layout) if _names_a_remote(a)), None)
        if holder is not None:
            raise EncryptRefused(f"{_named(holder)} is in progress, and may reach a remote through the rclone "
                                 "configuration as it read it when it started: try again once it has ended")
        yield


def lock(preferences: Preferences, store_path: Path, how: Lock, save: Callable[[RemoteSettings], None], *,
         engine: Optional[Engine] = None) -> RemoteSettings:
    """Lock the configuration the preferences name, which opens without a password now, as
    ``how`` says; the settings that open it, which ``save`` is handed as soon as the file is
    locked, before any activity can be admitted — what ``save`` raises reaches the caller,
    the file locked. A password to remember is sealed on trial (``seal.trial``), handed to
    the engine by this copy's unlock command, and remembered once the file is locked with it.
    EncryptRefused with why: the file as it was, unless the refusal says it is locked."""
    settings = preferences.remotes
    if settings.configuration is None:
        raise EncryptRefused(NO_CONFIGURATION)
    engine = _engine(preferences, engine)
    if is_locked(preferences, engine=engine):
        raise EncryptRefused(f"the configuration {settings.configuration} is locked already")
    layout = runtime_layout(store_path)
    tried: Optional[Path] = None
    try:
        if how.unlock is Unlock.REMEMBERED:
            seal.sweep_trials(layout.remote_password)
            tried = seal.trial(layout.remote_password)
            try:
                seal.remember(tried, how.password)
            except seal.SealError as exc:
                raise EncryptRefused(f"the configuration was not locked: its password could not be remembered: "
                                     f"{exc}") from None
            unlock = tuple(unlock_command(store_path, sealed=tried))
            locked = RemoteSettings(settings.configuration, Unlock.REMEMBERED)
        elif how.unlock is Unlock.COMMAND:
            try:
                locked = RemoteSettings(settings.configuration, Unlock.COMMAND, tuple(how.command))
            except ContractError as exc:
                raise EncryptRefused(f"not a command to print the password: {exc.message}") from None
            unlock = locked.unlock_command
        else:
            raise EncryptRefused("a configuration is locked with a password remembered here or printed by a command of "
                                 "yours: choose one")
        with _unheld(store_path):
            try:
                result = run_engine(engine.path, ["config", "encryption", "set"],
                                    configuration=Configuration(Path(settings.configuration), unlock),
                                    timeout=LOCK_PATIENCE)
            except OSError as exc:
                raise EncryptRefused(f"the sync engine could not be started to lock the configuration: {exc}") from None
            except subprocess.TimeoutExpired:
                raise EncryptRefused(f"the engine did not finish locking the configuration within "
                                     f"{LOCK_PATIENCE:.0f} seconds and was ended, so the file may be locked: if it "
                                     f"no longer opens, its password is the one you chose — {REMEMBER_IT}, or "
                                     f"{CHOOSE_COMMAND}") from None
            if result.returncode != 0:
                said = result.stderr.strip().splitlines()
                raise EncryptRefused(f"the engine did not lock the configuration: {said[-1] if said else 'no message'}")
            if tried is not None:
                try:
                    seal.take_up(tried, layout.remote_password)
                except OSError as exc:
                    raise EncryptRefused(f"the configuration is locked with the password you chose, which could not "
                                         f"be remembered: {layout.remote_password} could not be written "
                                         f"({exc.strerror or exc}); {REMEMBER_IT}") from None
            save(locked)
    finally:
        if tried is not None:
            seal.forget(tried)
    if settings.unlock is Unlock.REMEMBERED and locked.unlock is not Unlock.REMEMBERED \
            and not seal.forget(layout.remote_password):
        raise EncryptRefused(f"the configuration is locked and opened by your command, but the password remembered "
                             f"before could not be removed: another program kept {layout.remote_password} open; "
                             f"{CLEAR_IT}")
    try:
        open_session(replace(preferences, remotes=locked), store_path, engine=engine).close()
    except RemoteSetupError as exc:
        raise EncryptRefused(f"the configuration was locked, but does not open with its unlock: {exc.reason}") from None
    return locked


def _opened(preferences: Preferences, store_path: Path, engine: Engine) -> RemoteSession:
    try:
        return open_session(preferences, store_path, engine=engine)
    except RemoteSetupError as exc:
        raise EncryptRefused(exc.reason) from None


def _check_remotes(session: RemoteSession, over: RemoteEndpoint, name: str) -> None:
    """EncryptRefused, with why, for what the engine says: the remote to lie over not in the
    configuration or encrypting already, its folder holding anything, the name taken."""
    if over.remote not in session.remotes:
        raise EncryptRefused(f"the rclone configuration holds no remote named '{over.remote}'")
    root = RemoteRoot(over.remote, over.folder)
    if session.features(root).encrypted:
        raise EncryptRefused(f"{over.remote} encrypts already: choose it as the destination's remote")
    if name.casefold() in {n.casefold() for n in session.remote_names()}:
        raise EncryptRefused(f"the rclone configuration holds a remote named '{name}' already: choose it as the "
                             "destination's remote if it is the one, or another name")
    if session.list_folder(root):
        raise EncryptRefused(f"{over.describe()} holds files already, whose names the encrypted remote would read "
                             "as names it cannot decrypt: choose a folder of its own — or, for an encrypted remote "
                             "made before over it, make that remote again from what you kept of it")


def examine(preferences: Preferences, store_path: Path, jobs: Sequence[Job], over: RemoteEndpoint, name: str, *,
            engine: Optional[Engine] = None) -> None:
    """Every check ``make`` makes that changes nothing — the job file's (``check_request``)
    and the engine's, on the configuration as it opens now — so that nothing is locked, and
    no password asked for, for a remote that could not be made. EncryptRefused with why."""
    check_request(jobs, over, name)
    with _opened(preferences, store_path, _engine(preferences, engine)) as session:
        try:
            _check_remotes(session, over, name)
        except RemoteError as exc:
            raise EncryptRefused(str(exc)) from None


def make(preferences: Preferences, store_path: Path, jobs: Sequence[Job], over: RemoteEndpoint, name: str,
         password: str, salt: str, *, engine: Optional[Engine] = None) -> Made:
    """Make the encrypted remote ``name`` over ``over`` in the configuration the preferences
    name, which must be locked, and check that it encrypts names as it was told to.
    EncryptRefused with why, carrying the remote where the engine was asked to make it."""
    check_request(jobs, over, name)
    check_passwords(password, salt)
    engine = _engine(preferences, engine)
    if not is_locked(preferences, engine=engine):
        raise EncryptRefused(NOT_LOCKED)
    made = Made(name, over, password, salt, str(preferences.remotes.configuration))
    with _opened(preferences, store_path, engine) as session:
        try:
            _check_remotes(session, over, name)
            with _unheld(store_path):
                if name.casefold() in {n.casefold() for n in session.remote_names()}:
                    raise EncryptRefused(f"the rclone configuration holds a remote named '{name}' already")
                try:
                    session.make_remote(name, "crypt", {"remote": over.describe(), "password": password,
                                                        "password2": salt, **SETTINGS})
                except RemoteUnanswered as exc:
                    raise EncryptRefused(f"{exc}; the remote {name} may have been made", made) from None
        except RemoteError as exc:
            raise EncryptRefused(str(exc)) from None
        try:
            listed = session.remote_names()
            encoded = session.encoded(RemoteRoot(name, ""), [PROBE])
        except RemoteError as exc:
            raise EncryptRefused(f"the remote {name} was made, but could not be checked: {exc}", made) from None
    if name not in listed:
        raise EncryptRefused(f"the engine made the remote {name}, but the configuration does not list it", made)
    if len(encoded) != 1 or len(encoded[0]) != PROBE_ENCODED:
        raise EncryptRefused(f"the remote {name} was made, but does not encode names in {NAME_ENCODING}: remove it "
                             "with rclone and make it again", made)
    return made
