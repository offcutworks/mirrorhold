"""Applying a judged plan to one pair: the only code that changes a destination.

Order, each step a safe point for pause and cancel:

1. **The engine's leftovers** (``plan.temporaries``) are removed — the engine's own
   unfinished copies, and only on a destination the tool already owned before this run.
2. **Renames** — folders whose name differs in case, then folders renamed or moved whole at
   the source (``plan.folder_renames``), each moved in one operation where the destination
   moves folders so, then the other files (moved or renamed at the source, or differing in
   case alone) — are made on the destination, so nothing renamed is copied again. A rename
   whose new name is taken, or whose file is gone, is skipped and reported; nothing is
   overwritten. A folder that cannot be moved whole is renamed file by file, and the folders
   that arrived with one moved whole are not asked about in step 5. Phase *renaming* counts
   the renames made or passed over, *moving into versions* the files moved.
3. **Removals** — destination-only folders whole, then destination-only files — move
   into this run's versions batch, keeping their hierarchy. A destination-only folder
   that holds no file at all (no file, no link, nothing hidden), as a reorganisation
   by renames leaves the old folders, is removed instead: it carries no data, and a
   batch of empty folders would only clutter the versions. A first run the user confirmed
   to delete what its destination held and the source does not (``delete_removals``)
   deletes them permanently instead — folders whole, never entering a link, then files —
   before anything is copied, so the copies have their space; nothing of them reaches the
   batch, and what could not be deleted is reported and stays.
4. **Copies** — the engine copies the new files and, unless removals are held, the
   changed ones, moving each destination file it replaces into the same batch. A
   changed file the engine could not open would lose its destination copy (measured),
   so every changed file is first opened the engine's way and left out if that fails
   (phase *checking changed files*, counted and a safe point per file); should one
   still fail in the engine, its copy is moved back out of the batch. The same holds for
   every changed file the engine set aside and did not replace before it ended — a
   cancel, a failure, the bound on an engine making no progress — found from what the
   engine reports it moved, so the cost is the files to move back, never the changed
   files the engine did not reach (phase *finishing*, counted). A changed file
   whose contents the engine finds identical only has its time set: it counts as done
   and nothing moves into the batch. When the engine has gone through its whole list,
   every listed file it reported neither copied, nor identical, nor failed is recorded
   as skipped, so a run never reads as complete over a file the engine passed over.
5. **Folders** that exist only at the source are created — those a file the engine placed
   in step 4 lies in are there already and are not asked about: on a remote each question
   is a request to the service.

While removals are held, only 4 (new files) and 5 run. Steps 2 and 3 are single
renames on one volume, atomic each; the engine writes under a temporary name. So an
interruption anywhere leaves every file under its final name complete, and the next
run's plan converges with no repair step. Paths a run cannot carry under their own name
never reach any step: the plan leaves them out (``PairPlan.left_out``).

Where the destination keeps several operations in flight (``parallel_requests``: a remote,
each of whose requests waits mostly on the service's latency, unless it may keep two entries
of one name in a folder), the renames that share no path with another and the files moving
into versions on their own are made that many at once; a chain of renames, the folders and
everything on a drive go one at a time. A pause holds them and a cancel ends them between
two, the ones begun finishing and counted. A file's rename asks whether its new name is
taken and moves it, and a file moving into versions is only moved: two requests and one on
a remote, the kind of what moves being known from the listing.

Every step reaches the destination through the storage seam (``storage``): each rename, move,
removal and folder it asks for is the destination kind's to perform, and the engine is handed
the destination and the batch where that kind locates them. A folder of this computer given
as a path is a drive's. A remote that stops answering partway (``StorageError`` from a step
that does not handle the item alone) ends the steps there: what was done stays counted and
``ApplyResult.destination_failure`` says why, and the next run converges, as after an
interruption. On a drive the same steps fail item by item, as they always have.

On a remote the engine removes the earlier versions a service keeps of each file it moves or
gives a time — OneDrive for Business and SharePoint keep two for every file moved
(``engine.rclone.NO_SERVICE_VERSIONS``). Where the service keeps them all the same, the move or
the time stands, and one of the pair's errors says how many files and why
(``ApplyResult.versions_kept``).

A graceful cancel while the engine works starts no new file; once no file is in flight
the engine is ended (``Transfer.end_stop``), since its comparisons would otherwise run on
to the end of the list.

An engine that makes no progress at all — no byte copied, no file checked, nothing found
identical or failed, nothing read or written by its process — for ``STALL_LIMIT`` while not
paused is ended at once and the pair fails, saying why: a run holds its drives' turn and may
keep the computer awake while it follows its engine, and an engine was seen to stop
mid-comparison for hours, its remote control still answering. The next scheduled or arrival
run tries again. Its remote control not answering counts as no progress; time the computer
spent asleep does not count. Under a cancel already asked for, the engine is ended the same
way and the pair stays cancelled, the reason among its errors.
"""
from __future__ import annotations

import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Set, Tuple, TypeVar

from ..endpoints.marker import MANAGEMENT_DIR
from ..engine.rclone import (Engine, EngineError, StopKind, Transfer, TransferStats, VersionsKept,
                             source_file_unreadable)
from ..planning.listing import parent_keys, path_key
from ..planning.plan import FolderRename, PairPlan, Rename
from ..records.admission import stay_paused
from ..records.status import CancelMode, LiveStatus, Phase
from ..storage.destination import StorageError, StorageUnanswered
from ..storage.drive import destination_storage
from ..wording import counted
from .control import RunControl, StatusPump
from .gate import GateDecision

_T = TypeVar("_T")
_R = TypeVar("_R")

VERSIONS_DIR = "versions"
RENAME_PASSES = 3
"""A rename may wait on another one moving a file out of its way; this many passes settle it."""
PASSED_OVER = "not copied: the copy engine passed over it without an error"
STALL_LIMIT = 30 * 60.0
"""Seconds an engine may make no progress at all before it is ended (the maintainer's
decision of 2026-10-21); a very slow destination — a network share, a disk that stalls for
long — would need an hour or more."""
STALL_LOOK = 10.0
"""Seconds between two readings of the engine's figures for progress."""
STALL_GAP = 60.0
"""The most one turn of the follow loop adds to the time without progress. A turn takes a
fraction of a second, or a few seconds while the engine is slow to answer; a longer gap is
the computer asleep, which the monotonic clock counts on Windows."""


class VersionsBatch:
    """The folder of everything a run's pair, or a repair, moves out of the mirror, named
    in UTC by ``started`` — when the pair began to be applied, or the repair its copies — so
    batches sort by time. Created by the first move into it. ``destination_root``: the
    destination, a storage (``storage``) or a folder of this computer; ``folder`` is the
    batch relative to the destination, ``relative`` the same as a ``Path`` (as records name
    it), and ``path`` the batch as the engine is handed it for the files a copy replaces."""

    def __init__(self, destination_root, started: datetime):
        base = started.strftime("%Y-%m-%dT%H-%M-%SZ")
        self.storage = destination_storage(destination_root)
        versions = f"{MANAGEMENT_DIR}\\{VERSIONS_DIR}"
        name, n = base, 1
        while self.storage.exists(f"{versions}\\{name}"):
            n += 1
            name = f"{base}-{n}"
        self.relative = Path(MANAGEMENT_DIR) / VERSIONS_DIR / name
        self.folder = f"{versions}\\{name}"
        self.path = self.storage.locate(self.folder)

    def inside(self, relative: str) -> str:
        """``relative``'s place in the batch, relative to the destination."""
        return f"{self.folder}\\{relative}"

    def move_in(self, relative: str, *, folder: Optional[bool] = None) -> None:
        """``folder``: what is at ``relative``, where the caller knows it (``storage.move``)."""
        self.storage.move(relative, self.inside(relative), folder=folder)

    def move_back(self, relative: str, *, folder: Optional[bool] = None) -> None:
        self.storage.move(self.inside(relative), relative, parents=False, folder=folder)

    def holds(self, relative: str) -> bool:
        """Whether anything is at ``relative``'s place in the batch."""
        return self.storage.exists(self.inside(relative))

    @property
    def exists(self) -> bool:
        return self.storage.is_folder(self.folder)


@dataclass
class ApplyResult:
    renamed: int = 0
    moved_to_versions: int = 0
    temporaries_removed: int = 0
    files_copied: int = 0
    bytes_copied: int = 0
    files_identical: int = 0      # changed files the engine found identical and brought up to date
    bytes_identical: int = 0
    restored: int = 0
    directories_created: int = 0
    cancelled: Optional[CancelMode] = None
    skipped: List[Tuple[str, str]] = field(default_factory=list)   # (path, why it was not applied)
    errors: List[str] = field(default_factory=list)
    engine_failure: Optional[str] = None     # the engine ended without being asked to
    destination_failure: Optional[str] = None   # a remote stopped answering partway, with why
    transfer_seconds: float = 0.0
    versions_batch: Optional[str] = None
    removals_done: int = 0        # files moved into versions, by the core or the engine, or deleted permanently
    deleted_permanently: int = 0  # files a confirmed first run deleted instead of moving them into versions
    versions_kept: VersionsKept = VersionsKept()   # files changed whose earlier versions the service kept


class _Cancelled(Exception):
    pass


def _files_under(plan: PairPlan) -> Dict[str, int]:
    """How many of the plan's deleted files each deleted folder holds, by the folder as spelled."""
    return Counter(plan.moved_with_folders().values())


def apply_pair(plan: PairPlan, decision: GateDecision, *, source_root: Path, destination_root,
               batch: VersionsBatch, engine: Engine, control: RunControl, pump: StatusPump, list_path: Path,
               bandwidth_limit: Optional[str] = None, delete_removals: bool = False) -> ApplyResult:
    """``destination_root``: the destination, a storage (``storage``) or a folder of this
    computer, which every change reaches it through. ``delete_removals``: the plan's
    removals are deleted permanently rather than moved into versions — a first run's, as
    its ticket confirmed; a changed file's copy still moves into the batch."""
    result = ApplyResult()
    status: LiveStatus = pump.board.status
    source_root, destination = Path(source_root), destination_storage(destination_root)

    def step() -> None:
        cancel = control.checkpoint()
        if cancel is not None:
            result.cancelled = cancel
            raise _Cancelled

    moved_whole: Set[str] = set()
    versions_before = destination.versions_kept
    try:
        destination.make_folder()
        _remove_temporaries(plan, destination, result, status, step)
        if decision.applies_removals:
            moved_whole = _rename(plan, destination, result, status, step)
            if delete_removals:
                _delete(plan, destination, result, status, step)
            else:
                _remove(plan, destination, batch, result, status, step)
        placed = _copy(plan, decision, source_root, destination, batch, engine, control, pump, list_path,
                       bandwidth_limit, result, step)
        if result.cancelled is None:
            made = {parent for key in placed for parent in parent_keys(key)}
            for relative in plan.dirs_to_create:
                key = path_key(relative)
                if key in made:
                    continue                  # a file the engine placed lies in it
                if key in moved_whole:
                    continue                  # it arrived with a folder moved whole
                if not destination.is_folder(relative):
                    try:
                        destination.make_folder(relative)
                        result.directories_created += 1
                    except OSError as exc:
                        result.skipped.append((relative, f"folder could not be created: {exc.strerror or exc}"))
    except _Cancelled:
        pass
    except StorageError as exc:
        result.destination_failure = exc.strerror
    moves = destination.versions_kept.since(versions_before)
    if moves.files:
        result.versions_kept = VersionsKept(result.versions_kept.files + moves.files, moves.reason)
    if result.versions_kept.files:
        result.errors.append(f"the service would not remove the earlier versions it keeps of "
                             f"{counted(result.versions_kept.files, 'file')} the run moved or gave a time, which "
                             f"stay counted against its storage: {result.versions_kept.reason}")
    try:
        kept = batch.exists
    except StorageError:
        kept = result.moved_to_versions > 0       # the remote cannot say: anything moved there made it
    if kept:
        result.versions_batch = str(batch.relative)
    return result


def _remove_temporaries(plan, destination, result, status, step) -> None:
    for relative in plan.temporaries:
        step()
        try:
            destination.remove_file(relative)
        except FileNotFoundError:
            continue
        except OSError as exc:
            result.errors.append(f"{relative}: the engine's leftover could not be removed: {exc.strerror or exc}")
            continue
        result.temporaries_removed += 1
        status.done["temporaries_removed"] = result.temporaries_removed


_END = object()


def _each(items: Iterable[_T], work: Callable[[_T], _R], step: Callable[[], None],
          workers: int) -> Iterator[Tuple[_T, _R]]:
    """``work`` done for each of ``items``, ``workers`` at once — one at a time and in order
    where it is one — each item given back with what ``work`` returned, in the calling thread,
    as it ends. ``step`` is taken before each item is begun, so a pause holds the items — those
    begun meanwhile finish — and a cancel ends them. Whatever ``step`` or ``work`` raises is
    raised once the items begun have ended, each of those that ended well given back first, so
    what was done is counted."""
    if workers <= 1:
        for item in items:
            step()
            yield item, work(item)
        return
    queue = iter(items)
    running: Dict[Future, _T] = {}
    failure: Optional[BaseException] = None
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="apply") as pool:
        while True:
            while failure is None and len(running) < workers:
                item = next(queue, _END)
                if item is _END:
                    break
                try:
                    step()
                except Exception as exc:
                    failure = exc
                    break
                running[pool.submit(work, item)] = item
            if not running:
                break
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in done:
                item = running.pop(future)
                try:
                    outcome = future.result()
                except Exception as exc:
                    failure = failure or exc
                    continue
                yield item, outcome
    if failure is not None:
        raise failure


def _independent(renames: Sequence[Rename]) -> Tuple[List[Rename], List[Rename]]:
    """The renames no other one names a path of — made at once — and the rest, each sharing
    a path with another, made one at a time in the plan's order, as a chain of renames needs."""
    names = Counter(key for rename in renames for key in {path_key(rename.old), path_key(rename.new)})
    free: List[Rename] = []
    chained: List[Rename] = []
    for rename in renames:
        alone = names[path_key(rename.old)] == 1 and names[path_key(rename.new)] == 1
        (free if alone else chained).append(rename)
    return free, chained


def _rename(plan, destination, result, status, step) -> Set[str]:
    """Folders differing in case alone one at a time — one may lie in another — then the
    folders renamed or moved whole at the source, one move each, then the other files'
    renames, those sharing no path with another several at once; the count of renames made
    or passed over is published as it goes. A folder that could not be moved whole is
    removed once its files' renames have emptied it. Returns the keys of the folders a whole
    move brought to their places."""
    status.phase = Phase.RENAMING
    status.examined, status.to_examine = 0, len(plan.renames)
    try:
        return _renamed(plan, destination, result, status, step)
    finally:
        status.examined, status.to_examine = 0, 0


def _renamed(plan, destination, result, status, step) -> Set[str]:
    for old, new in plan.dir_case_renames:
        step()
        try:
            destination.move(old, new, parents=False, folder=True)
        except OSError as exc:
            result.skipped.append((new, f"folder could not be renamed: {exc.strerror or exc}"))
    moved_whole, covered, left = _move_folders(plan, destination, result, status, step)

    def attempt(rename: Rename):
        """None once renamed; else why not: a reason it is skipped for, or the move's OSError.
        Two requests on a remote: whether the new name is taken, and the move, which says
        when the file is gone."""
        if not rename.case_only and destination.exists(rename.new):
            return "a file already holds the new name; nothing was overwritten"
        try:
            destination.move(rename.old, rename.new, folder=False)
        except FileNotFoundError:
            return "the file to rename is no longer on the destination"
        except OSError as exc:
            return exc
        return None

    pending = [r for r in plan.renames if path_key(r.old) not in covered]
    failures = []
    for _ in range(RENAME_PASSES):
        waiting = []
        free, chained = _independent(pending)
        for workers, renames in ((destination.parallel_requests, free), (1, chained)):
            for rename, outcome in _each(renames, attempt, step, workers):
                if isinstance(outcome, str):
                    result.skipped.append((rename.new, outcome))
                    status.examined += 1
                elif outcome is not None:
                    waiting.append((rename, outcome))
                else:
                    result.renamed += 1
                    status.done["renamed"] = result.renamed
                    status.examined += 1
        progress = len(waiting) < len(pending)
        pending, failures = [r for r, _ in waiting], waiting
        if not pending or not progress:
            break
    for rename, exc in failures:
        result.skipped.append((rename.new, f"could not be renamed: {exc.strerror or exc}"))
    for folder in left:
        step()
        try:
            destination.remove_empty_tree(folder.old)
        except FileNotFoundError:
            pass
    return moved_whole


def _move_folders(plan, destination, result, status, step) -> Tuple[Set[str], Set[str], List[FolderRename]]:
    """Each folder renamed or moved whole at the source (``plan.folder_renames``) moved whole
    in one operation, where the destination moves folders so; its files' renames are then
    done. One whose new place is taken, or that the destination refuses to move, is left to
    its files' renames; a folder gone is left to them too, which say so file by file. Returns
    the keys of the folders a move brought to their places, those of the files renamed with
    them, and the folders left to their files' renames."""
    moved_whole: Set[str] = set()
    covered: Set[str] = set()
    if not destination.moves_folders_whole:
        return moved_whole, covered, list(plan.folder_renames)
    left: List[FolderRename] = []
    for folder in plan.folder_renames:
        step()
        if destination.exists(folder.new):
            left.append(folder)
            continue
        try:
            destination.move(folder.old, folder.new, folder=True)
        except StorageUnanswered:
            raise
        except OSError:
            left.append(folder)
            continue
        moved_whole.update(path_key(f) for f in folder.arriving)
        covered.update(path_key(r.old) for r in folder.renames)
        result.renamed += len(folder.renames)
        status.done["renamed"] = result.renamed
        status.examined += len(folder.renames)
    return moved_whole, covered, left


def _remove(plan, destination, batch, result, status, step) -> None:
    """The destination-only folders one at a time — a remote lists each with requests at once
    of its own — then the files outside them, several at once on a remote; the count of files
    moved or passed over is published as it goes."""
    status.phase = Phase.MOVING
    status.examined, status.to_examine = 0, len(plan.deleted)
    try:
        _removed(plan, destination, batch, result, status, step)
    finally:
        status.examined, status.to_examine = 0, 0


def _removed(plan, destination, batch, result, status, step) -> None:
    counts = _files_under(plan)
    moved: Set[str] = set()
    for folder in plan.deleted_dirs:
        step()
        status.examined += counts.get(folder, 0)
        if destination.remove_empty_tree(folder):
            moved.add(path_key(folder))
            continue
        try:
            batch.move_in(folder, folder=True)
        except FileNotFoundError:
            continue
        except OSError as exc:
            result.errors.append(f"{folder}: could not be moved into versions: {exc.strerror or exc}")
            continue
        moved.add(path_key(folder))
        result.moved_to_versions += counts.get(folder, 0)
        result.removals_done += counts.get(folder, 0)
        status.done["moved_to_versions"] = result.moved_to_versions

    def move_in(entry) -> Optional[OSError]:
        """None once moved; the OSError it failed with otherwise, a file gone meanwhile's
        ``FileNotFoundError`` among them. One request on a remote: the move."""
        try:
            batch.move_in(entry.path, folder=False)
        except OSError as exc:
            return exc
        return None

    alone = [e for e in plan.deleted if not any(p in moved for p in parent_keys(e.key))]
    for entry, failure in _each(alone, move_in, step, destination.parallel_requests):
        status.examined += 1
        if isinstance(failure, FileNotFoundError):
            continue
        if failure is not None:
            result.errors.append(f"{entry.path}: could not be moved into versions: {failure.strerror or failure}")
            continue
        result.moved_to_versions += 1
        result.removals_done += 1
        status.done["moved_to_versions"] = result.moved_to_versions


def _delete(plan, destination, result, status, step) -> None:
    """The removals deleted permanently: destination-only folders whole, then the files
    outside them. A folder or file gone meanwhile is passed over; one that could not be
    deleted, whole or in part, is reported once — a folder's files counted as deleted but for
    those still in it — and what is left of it the next run moves into versions like anything
    else the source does not hold."""
    status.phase = Phase.DELETING
    counts = _files_under(plan)
    gone: Set[str] = set()
    for folder in plan.deleted_dirs:
        step()
        if destination.remove_empty_tree(folder):
            gone.add(path_key(folder))
            continue
        gone.add(path_key(folder))                    # its files are counted here, never one by one
        planned = counts.get(folder, 0)
        problem = destination.delete_tree(folder)
        left = destination.measure(folder)[0] if problem is not None and destination.exists(folder) else 0
        if left:
            result.errors.append(f"{folder}: {counted(left, 'file')} could not be deleted: {problem}")
        result.deleted_permanently += max(0, planned - left)
        result.removals_done += max(0, planned - left)
        status.done["deleted_permanently"] = result.deleted_permanently
    for entry in plan.deleted:
        if any(p in gone for p in parent_keys(entry.key)):
            continue
        step()
        try:
            destination.remove_file(entry.path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            result.errors.append(f"{entry.path}: could not be deleted: {exc.strerror or exc}")
            continue
        result.deleted_permanently += 1
        result.removals_done += 1
        status.done["deleted_permanently"] = result.deleted_permanently


def _copy(plan, decision, source_root, destination, batch, engine, control, pump, list_path,
          bandwidth_limit, result, step) -> Set[str]:
    """Copy the plan's new and changed files; returns the keys of those the engine copied or
    found identical, each now on the destination under its name."""
    status = pump.board.status
    sizes = {e.path: e.size for e in plan.new}
    changed = []
    if decision.applies_removals and plan.changed:
        status.phase, status.examined, status.to_examine = Phase.CHECKING, 0, len(plan.changed)
        for n, change in enumerate(plan.changed):
            status.examined = n
            step()
            reason = source_file_unreadable(source_root / change.source.path)
            if reason is not None:
                result.skipped.append((change.source.path, f"could not be read now ({reason}); "
                                                           "its previous copy stays on the destination"))
            else:
                changed.append(change)
        status.examined, status.to_examine = 0, 0
    sizes.update((c.source.path, c.source.size) for c in changed)
    files = [e.path for e in plan.new] + [c.source.path for c in changed]
    if not files:
        return set()
    step()
    status.phase = Phase.COPYING
    try:
        transfer = Transfer(engine, source_root, destination.locate(), files, backup_dir=batch.path,
                            list_path=list_path, bandwidth_limit=bandwidth_limit, sizes=sizes,
                            configuration=destination.configuration)
    except EngineError as exc:
        result.engine_failure = str(exc)
        return set()
    pump.watch(transfer, len(files), sum(sizes.values()))
    followed = False
    stalled: Optional[str] = None
    try:
        stalled = _follow(transfer, control, status, result)
        followed = True
    finally:
        if not followed:
            try:
                transfer.stop_now()
            except EngineError:
                pass
        report = transfer.report()
        pump.watch(None)
    result.files_copied = len(report.copied)
    result.bytes_copied = report.bytes_copied
    result.files_identical = len(report.identical)
    result.bytes_identical = report.bytes_identical
    status.done.update(files_copied=result.files_copied, bytes_copied=result.bytes_copied,
                       files_identical=result.files_identical, bytes_identical=result.bytes_identical)
    result.transfer_seconds = report.seconds
    result.moved_to_versions += len(report.moved_to_backup)
    result.removals_done += len(report.moved_to_backup)
    result.errors.extend(report.errors)
    if report.versions_kept.files:
        result.versions_kept = VersionsKept(result.versions_kept.files + report.versions_kept.files,
                                            report.versions_kept.reason)
    copied = {path_key(p) for p in report.copied}
    identical = {path_key(p) for p in report.identical}
    for path, message in report.failed.items():
        result.skipped.append((path, message))
    if report.stop is StopKind.NONE and report.ended_as_expected:
        accounted = copied | identical | {path_key(p) for p in report.failed}
        result.skipped.extend((path, PASSED_OVER) for path in files if path_key(path) not in accounted)
    _move_back(changed, copied | identical, report.moved_to_backup, destination, batch, result, status)
    status.done["moved_to_versions"] = result.moved_to_versions
    if stalled is not None:
        result.engine_failure = stalled
    elif report.stop is not StopKind.NONE:
        result.cancelled = CancelMode.IMMEDIATE if report.stop is StopKind.IMMEDIATE else CancelMode.GRACEFUL
    elif not report.ended_as_expected:
        detail = "; ".join(report.errors[:3]) or "no message"
        result.engine_failure = f"the engine ended with status {report.exit_code}: {detail}"
    return copied | identical


def _move_back(changed, done: Set[str], moved: Sequence[str], destination, batch, result, status) -> None:
    """Move the previous copy of each changed file the engine moved into the batch and did
    not replace (``done``: the keys it copied or found identical) back to its place.

    The files are taken from the engine's report of what it moved (``moved``), never by
    asking the destination about every changed file: on a remote each question is a request
    to the service — about 1.4 s apiece, measured on the development machine on a OneDrive
    remote — and an engine ended early leaves most changed files untouched, so asking about
    each would hold a cancelled run for hours. Each file found here costs one look at its
    place, a copy already there never replaced, and its move back. A move the engine made
    and never reported — its process ended between the two — leaves that file's place empty
    and its previous copy in the batch until the next run copies it again; the engine was
    measured to report every move on each backend tested. The step counts what it examined,
    so a stopping run shows how far it is; it is the cancel's own cleanup and does not stop
    for one."""
    moved_keys = {path_key(p) for p in moved}
    pending = [c for c in changed if c.source.key not in done and c.source.key in moved_keys]
    if not pending:
        return
    phase = status.phase
    status.phase, status.examined, status.to_examine = Phase.FINISHING, 0, len(pending)
    try:
        for n, change in enumerate(pending):
            status.examined = n
            relative = change.destination.path
            if destination.exists(relative):
                continue
            try:
                batch.move_back(relative, folder=False)
            except OSError as exc:
                if isinstance(exc, FileNotFoundError) and not batch.holds(relative):
                    continue                  # nothing of it in the batch to move back
                result.errors.append(f"{relative}: its previous copy could not be moved back out of versions: "
                                     f"{exc.strerror or exc}")
                continue
            result.restored += 1
            result.moved_to_versions -= 1
            result.removals_done -= 1
    finally:
        status.phase, status.examined, status.to_examine = phase, 0, 0


def _progress(stats: Optional[TransferStats]) -> Optional[Tuple[int, ...]]:
    """What changes whenever the engine moves on; None when it could not be read."""
    if stats is None:
        return None
    return stats.bytes, stats.transfers, stats.checks, stats.errors, stats.identical, stats.io_bytes


def _follow(transfer: Transfer, control: RunControl, status: LiveStatus, result: ApplyResult, *,
            clock: Callable[[], float] = time.monotonic) -> Optional[str]:
    """Reconcile the running engine with what callers want until it ends. A graceful
    cancel ends the engine as soon as no file is in flight. Returns why the engine was
    ended for making no progress; None when it was not, or when a cancel had been asked for
    (the reason then among ``result.errors``)."""
    applied_pause = False
    applied_cancel: Optional[CancelMode] = None
    ending = False
    seen: Optional[Tuple[int, ...]] = None
    still = 0.0                       # seconds followed without progress
    last = looked = clock()
    while transfer.poll() is None:
        now = clock()
        still, last = still + min(now - last, STALL_GAP), now
        if transfer.suspended:
            still = 0.0
        elif now - looked >= STALL_LOOK:
            looked = now
            progress = _progress(transfer.stats())
            if progress is not None and progress != seen:
                seen, still = progress, 0.0
            elif still >= STALL_LIMIT:
                transfer.stop_now()
                why = (f"the engine made no progress for {round(STALL_LIMIT / 60)} minutes (no byte copied, "
                       "no file checked) and was ended; the next run tries again")
                if applied_cancel is None:
                    return why
                result.errors.append(why)
                return None
        wanted = control.wanted
        if wanted.cancel is not None and wanted.cancel is not applied_cancel:
            status.cancelling, status.paused = wanted.cancel, False
            stay_paused(status)
            applied_cancel, applied_pause = wanted.cancel, False
            try:
                if wanted.cancel is CancelMode.IMMEDIATE:
                    transfer.stop_now()
                else:
                    transfer.stop_gracefully()
            except EngineError as exc:
                result.errors.append(f"{exc}; stopping at once instead")
                transfer.stop_now()
        elif wanted.cancel is None and (wanted.paused or applied_pause):
            pause = control.pause_wanted()
            if pause != applied_pause:
                applied_pause = pause
                try:
                    transfer.suspend() if pause else transfer.resume()
                    status.paused = pause
                except EngineError as exc:
                    status.paused = transfer.suspended
                    result.errors.append(f"the engine could not be {'paused' if pause else 'resumed'}: {exc}")
        if applied_cancel is CancelMode.GRACEFUL and not ending:
            stats = transfer.stats()
            if stats is not None and not stats.in_flight:
                ending = True
                try:
                    transfer.end_stop()
                except EngineError as exc:
                    result.errors.append(f"{exc}; stopping at once instead")
                    transfer.stop_now()
        control.wait_change(0.2)
