"""The run end to end, on temporary folders, through the pinned engine.

Each test is one of the run's designed outcomes, injected as a failure or an event: the
destinations a run serves by their switches, a first run waiting for confirmation,
removals landing in a dated versions batch, an unlistable source folder, a long-held
file, the engine killed mid-copy, the four kinds of mass removal and a lost file
signature held while additions are copied, a tree reorganised by renames, pause and
resume, graceful and immediate cancel, runs at the same time and runs waiting their
turn, runs on one drive one after the other — once through this machine's real volume
source. The last classes follow the live path: an engine that must not outlive its core,
and the command line through ``python -m mirrorhold`` on this machine's real volume
source (read-only) with a store in a temporary folder.

Volumes are temporary folders mapped as volumes (``support.volume``); nothing touches a
real volume but through a temporary folder on the system drive."""
import ctypes
import errno
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import textwrap
import threading
import time
import unittest
from ctypes import wintypes
from unittest import mock
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from support import (GIB, PROJECT, TempDirTest, endpoint, every_destination, held, job_file_saver, live_activity,
                     result_of, volume)
from test_engine_contract import (CARRIED_NAMES, INSTALLED, MiB, current_user, drop_backup_privileges, growing_partial,
                                  icacls, partials, wait_for, write_verbatim)

from mirrorhold.endpoints.cloud import SyncKind, SyncRoot
from mirrorhold.contract_errors import ContractError
from mirrorhold.endpoints.marker import Marker, MarkerState, check_marker, marker_check, read_marker, write_marker
from mirrorhold.endpoints.resolution import endpoint_from_path
from mirrorhold.endpoints.shared import read_shared, shared_path
from mirrorhold.endpoints.volumes import (DriveKind, FixedVolumeSource, VolumeScan, default_volume_source, drive_name,
                                         find_by_mount)
from mirrorhold.engine.rclone import (IMMEDIATE_STOP_EXIT, Engine, EngineError, StopKind, TransferReport, TransferStats,
                                      VersionsKept, _Windows, open_engine)
from mirrorhold.jobs.model import Activities, Destination, DriveTurns, HoldThresholds, Preferences, Triggers, new_job
from mirrorhold.jobs.store import ConfigStore, LoadStatus, StoreContents
from mirrorhold.locations import RuntimeLayout, runtime_layout
from mirrorhold.maintenance.cleanup import batch_time
from mirrorhold.planning.listing import ListingError, Side, list_tree
from mirrorhold.planning.plan import PairPlan, Rename, build_plan
from mirrorhold.records import diagnostics
from mirrorhold.records.admission import Claim, ClaimedDrive, WaitedFor
from mirrorhold.records.record import DRIVE_WENT_AWAY, Outcome, read_records, utc_now
from mirrorhold.records.status import CancelMode, LiveStatus, Phase, StatusBoard, Wanted, observe_runs, request, run_next
from mirrorhold.records import admission
from mirrorhold.run import apply, runner
from mirrorhold.run.apply import PASSED_OVER, VersionsBatch, apply_pair
from mirrorhold.run.control import RunControl, StatusPump
from mirrorhold.run.gate import Verdict, judge
from mirrorhold.run.confirmation import Content, PairConfirmation, Ticket, save_ticket
from mirrorhold.run.launch import EXIT_STARTED_NORMALLY, run_arguments
from mirrorhold.run.put_back import newest_batch, put_back
from mirrorhold.run.runner import RunError, RunOptions, preview_job, run_job, ticket_for
from mirrorhold.storage.drive import DriveStorage

WINDOWS = sys.platform == "win32"
needs_engine = unittest.skipUnless(INSTALLED, "the pinned engine is not installed")
FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
BATCH = re.compile(r"^\.mirrorhold\\versions\\\d{4}-\d\d-\d\dT\d\d-\d\d-\d\dZ(-\d+)?$")


def write(root, rel, data):
    path = Path(root) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
    return path


def tree(root):
    """Every file under ``root`` but the management folder, as spelled on disk."""
    root = Path(root)
    found = []
    for directory, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d != ".mirrorhold"]
        found += [os.path.relpath(os.path.join(directory, n), root) for n in names]
    return sorted(found)


def folders(root):
    root = Path(root)
    found = []
    for directory, dirs, _names in os.walk(root):
        dirs[:] = [d for d in dirs if d != ".mirrorhold"]
        found += [os.path.relpath(os.path.join(directory, d), root) for d in dirs]
    return sorted(found)


class Held:
    """A file held open by this process without sharing, as an application holding a
    database or a mailbox does."""

    def __init__(self, *paths):
        self.paths = paths
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        self.k32 = k32

    def __enter__(self):
        self.handles = [self.k32.CreateFileW(str(p), 0x80000000, 0, None, 3, 0x80, None) for p in self.paths]
        if any(h == wintypes.HANDLE(-1).value for h in self.handles):
            raise OSError("a file could not be held")
        return self

    def __exit__(self, *exc):
        for handle in self.handles:
            self.k32.CloseHandle(handle)


@needs_engine
class RunCase(TempDirTest):
    holds = HoldThresholds(count_floor=3, percent=5)

    def setUp(self):
        super().setUp()
        self.vol_s, self.vol_d = self.tmp / "volS", self.tmp / "volD"
        self.src, self.dst = self.vol_s / "Work", self.vol_d / "Backup"
        self.src.mkdir(parents=True)
        self.vol_d.mkdir()
        self.s = volume(1, mounts=(str(self.vol_s) + "\\",), label="S")
        self.d = volume(2, mounts=(str(self.vol_d) + "\\",), label="D")
        self.volumes = FixedVolumeSource((self.s, self.d))
        self.store = ConfigStore(self.tmp / "Config" / "mirrorhold.json")
        self.job = new_job("Work", endpoint(self.s, "Work"), [endpoint(self.d, "Backup")], holds=self.holds)
        self.store.save(StoreContents((self.job,)))
        self.layout = runtime_layout(self.store.path)

    def run_now(self, **options):
        return run_job(self.store, self.job.job_id, RunOptions(**options), volume_source=self.volumes, sync_roots=())

    def only(self, result):
        self.assertEqual(len(result.records), 1)
        return result.records[0]

    def preview(self):
        return preview_job(self.store, self.job.job_id, volume_source=self.volumes, sync_roots=())

    def confirm(self):
        ticket = self.preview().ticket
        self.assertIsNotNone(ticket)
        return self.only(self.run_now(ticket_id=ticket.ticket_id))

    def seed(self, files):
        for rel, data in files.items():
            write(self.src, rel, data)
        record = self.confirm()
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertEqual(tree(self.dst), tree(self.src))

    def versions(self):
        root = self.dst / ".mirrorhold" / "versions"
        if not root.is_dir():
            return []
        return sorted(os.path.relpath(os.path.join(d, n), root).split("\\", 1)[1]
                      for d, _dirs, names in os.walk(root) for n in names)

    def in_background(self, **options):
        box = {}

        def target():
            try:
                box["result"] = self.run_now(**options)
            except BaseException as exc:  # handed to the test thread by finish()
                box["error"] = exc

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        return thread, box

    def finish(self, thread, box, timeout=180):
        thread.join(timeout)
        self.assertFalse(thread.is_alive(), "the run did not end")
        if "error" in box:
            raise box["error"]
        return box["result"]

    def live(self, predicate, timeout=60):
        def find():
            for run in observe_runs(self.layout):
                if run.alive and predicate(run.status):
                    return run.status
            return None
        status = wait_for(find, timeout=timeout)
        self.assertIsNotNone(status, "the run never reached the awaited state")
        return status


# --- first run, mirror, versions -------------------------------------------------------

class FirstRunTest(RunCase):
    def test_a_first_run_waits_for_confirmation_and_changes_nothing(self):
        write(self.src, "a.txt", "a")
        record = self.only(self.run_now())
        self.assertEqual((record.outcome, record.reasons), (Outcome.HELD, ("first-run",)))
        self.assertFalse(self.dst.exists())
        record = self.confirm()
        self.assertEqual(record.outcome, Outcome.COMPLETED)
        self.assertEqual(tree(self.dst), ["a.txt"])
        self.assertIs(check_marker(self.dst, self.job.job_id, self.job.destinations[0].marker_id), MarkerState.MATCH)
        self.assertTrue((self.dst / ".mirrorhold" / "job.json").is_file())
        self.assertEqual(len(list((self.dst / ".mirrorhold" / "runs").iterdir())), 1)

    def test_a_non_empty_destination_is_adopted_only_through_confirmation(self):
        write(self.src, "same.txt", "same")
        write(self.dst, "same.txt", "same")
        os.utime(self.dst / "same.txt", ns=(os.stat(self.src / "same.txt").st_mtime_ns,) * 2)
        write(self.dst, "stray.txt", "not in the source")
        self.assertEqual(self.only(self.run_now()).outcome, Outcome.HELD)
        self.assertEqual(tree(self.dst), ["same.txt", "stray.txt"])
        moving = preview_job(self.store, self.job.job_id, volume_source=self.volumes, sync_roots=(),
                             content=Content.MOVE)
        pair = moving.pairs[0].assessment
        self.assertTrue(pair.decision.adoption)
        self.assertEqual([e.path for e in pair.plan.deleted], ["stray.txt"])
        record = self.only(self.run_now(ticket_id=moving.ticket.ticket_id))
        self.assertEqual((record.outcome, record.done["files_copied"]), (Outcome.COMPLETED, 0))
        self.assertEqual(tree(self.dst), ["same.txt"])
        self.assertEqual(self.versions(), ["stray.txt"])


class FirstBackupTest(RunCase):
    """A first backup onto a folder that holds nothing needs only the user's go-ahead, no
    preview; the go-ahead covers the folder as it was and lapses once it holds something."""

    def marker(self):
        return check_marker(self.dst, self.job.job_id, self.job.destinations[0].marker_id)

    def test_the_go_ahead_starts_a_first_backup_into_a_folder_not_made_yet(self):
        write(self.src, "a.txt", "a")
        write(self.src, "sub/b.txt", "b")
        record = self.only(self.run_now(first_backup=True))
        self.assertEqual((record.outcome, record.reasons), (Outcome.COMPLETED, ()))
        self.assertEqual(tree(self.dst), ["a.txt", "sub\\b.txt"])
        self.assertIs(self.marker(), MarkerState.MATCH)

    def test_the_go_ahead_starts_a_first_backup_into_an_empty_folder(self):
        write(self.src, "a.txt", "a")
        self.dst.mkdir()
        self.assertEqual(self.only(self.run_now(first_backup=True)).outcome, Outcome.COMPLETED)
        self.assertEqual(tree(self.dst), ["a.txt"])

    def test_the_go_ahead_lapses_on_a_folder_that_holds_something_and_nothing_is_written(self):
        write(self.src, "a.txt", "a")
        for holding in ("old.txt", "Empty\\"):
            with self.subTest(holding=holding):
                shutil.rmtree(self.dst, ignore_errors=True)
                if holding.endswith("\\"):
                    (self.dst / holding).mkdir(parents=True)
                else:
                    write(self.dst, holding, "not ours")
                before = tree(self.dst)
                record = self.only(self.run_now(first_backup=True))
                self.assertEqual((record.outcome, record.reasons),
                                 (Outcome.HELD, ("first-run", "destination-holds-content")))
                self.assertEqual(tree(self.dst), before)
                self.assertTrue((self.dst / holding).exists())
                self.assertIs(self.marker(), MarkerState.MISSING)

    def test_a_later_run_is_judged_as_any_run(self):
        write(self.src, "a.txt", "a")
        self.only(self.run_now(first_backup=True))
        write(self.src, "b.txt", "b")
        self.assertEqual(self.only(self.run_now(first_backup=True)).outcome, Outcome.COMPLETED)
        self.assertEqual(tree(self.dst), ["a.txt", "b.txt"])

    def test_nothing_unattended_or_ticketed_confirms_a_first_backup(self):
        write(self.src, "a.txt", "a")
        with self.assertRaises(RunError):
            self.run_now(first_backup=True, unattended=True)
        with self.assertRaises(RunError):
            self.run_now(first_backup=True, ticket_id="abc")
        record = self.only(self.run_now(unattended=True))
        self.assertEqual((record.outcome, record.reasons), (Outcome.HELD, ("first-run",)))
        self.assertFalse(self.dst.exists())

    @unittest.skipUnless(WINDOWS, "suspending a process")
    def test_a_first_backup_stopped_part_way_is_continued_by_the_next_run_without_asking(self):
        names = [f"part{i}.bin" for i in range(6)]
        for name in names:
            write(self.src, name, os.urandom(4 * MiB))
        thread, box = self.in_background(first_backup=True, bandwidth_limit="2M")
        status = self.live(lambda st: st.get("engine_pid") and growing_partial(self.dst))
        self.assertIs(self.marker(), MarkerState.MATCH, "the marker is written before the first copy")
        request(self.layout, status["run_id"], cancel=CancelMode.IMMEDIATE)
        record = self.only(self.finish(thread, box))
        self.assertEqual((record.outcome, record.reasons), (Outcome.CANCELLED, ("cancelled-immediate",)))
        self.assertLess(len(tree(self.dst)), len(names))
        again = self.only(self.run_now())                    # no go-ahead, no preview: an ordinary run
        self.assertEqual((again.outcome, again.reasons), (Outcome.COMPLETED, ()))
        self.assertEqual(tree(self.dst), tree(self.src))
        self.assertEqual(self.versions(), [])


class LeaveTest(RunCase):
    """A first run into a folder that already holds what the source does not leaves that
    where it is by default, by that run and every later one; moving it into versions, and
    deleting it permanently, are the other choices (the maintainer's decisions of 2026-10-10
    and 2026-11-27)."""

    FOREIGN = {"Windows/System32/kernel.dll": "the operating system", "Users/someone/letter.docx": "someone's",
               "Photos/old.jpg": "an old photo"}
    OWN = {f"Photos/p{i}.jpg": f"photo {i}" for i in range(6)}

    def marker(self):
        return marker_check(self.dst, self.job.job_id, self.job.destinations[0].marker_id)

    def record_of_what_is_left(self):
        return read_shared(self.dst, self.job.job_id, self.job.destinations[0].marker_id)

    def first_leave(self):
        for rel, data in {**self.OWN, "Photos/a.jpg": "new a", "letter.txt": "letter"}.items():
            write(self.src, rel, data)
        for rel, data in {**self.FOREIGN, "Photos/a.jpg": "old a"}.items():
            write(self.dst, rel, data)
        os.utime(self.dst / "Photos" / "a.jpg", ns=(1_600_000_000_000_000_000,) * 2)
        pair = self.preview().pairs[0].assessment
        self.assertEqual([a.content for a in pair.alternatives], [Content.LEAVE, Content.MOVE, Content.DELETE])
        self.assertEqual((pair.content, pair.withheld, pair.sharing.left), (Content.LEAVE, "", ("Photos\\old.jpg",)))
        record = self.confirm()
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        return record

    def test_a_first_run_leaves_what_the_folder_holds_by_default(self):
        self.first_leave()
        self.assertEqual(tree(self.dst), sorted(["Photos\\a.jpg", "Photos\\old.jpg", "Users\\someone\\letter.docx",
                                                 "Windows\\System32\\kernel.dll", "letter.txt"]
                                                + [f"Photos\\p{i}.jpg" for i in range(6)]))
        self.assertEqual((self.dst / "Photos" / "a.jpg").read_text(encoding="utf-8"), "new a")
        self.assertEqual(self.versions(), ["Photos\\a.jpg"], "a source file where something was replaces it")
        state, marker = self.marker()
        self.assertEqual((state, marker.shared), (MarkerState.MATCH, True))
        shared = self.record_of_what_is_left()
        self.assertEqual((shared.own, shared.left), (("letter.txt", "Photos"), ("Photos\\old.jpg",)))

    def test_later_runs_leave_what_appears_beside_the_jobs_own_and_mirror_inside_it(self):
        self.first_leave()
        write(self.dst, "Program Files/App/new.exe", "installed since")
        write(self.dst, "Photos/hand.txt", "put there by hand")
        (self.src / "letter.txt").unlink()
        write(self.src, "Music/song.mp3", "song")
        record = self.only(self.run_now())
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertIn("Program Files\\App\\new.exe", tree(self.dst))
        self.assertTrue((self.dst / "Windows" / "System32" / "kernel.dll").is_file())
        self.assertNotIn("Photos\\hand.txt", tree(self.dst))
        self.assertEqual(sorted(self.versions()), ["Photos\\a.jpg", "Photos\\hand.txt", "letter.txt"])
        write(self.src, "Photos/old.jpg", "the source's own old.jpg, longer")
        record = self.only(self.run_now())
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertEqual((self.dst / "Photos" / "old.jpg").read_text(encoding="utf-8"),
                         "the source's own old.jpg, longer")
        self.assertIn("Photos\\old.jpg", self.versions(), "what was left moves into versions once the source "
                                                          "holds a file at its path")
        shared = self.record_of_what_is_left()
        self.assertEqual((shared.own, shared.left), (("Music", "Photos"), ()))
        self.assertEqual(sorted(t for t in tree(self.dst) if not t.startswith(("Photos", "Music"))),
                         ["Program Files\\App\\new.exe", "Users\\someone\\letter.docx",
                          "Windows\\System32\\kernel.dll"])

    def test_moving_what_the_folder_holds_is_the_whole_adoption(self):
        write(self.src, "same.txt", "same")
        write(self.dst, "stray.txt", "not in the source")
        preview = preview_job(self.store, self.job.job_id, volume_source=self.volumes, sync_roots=(),
                              content=Content.MOVE)
        self.assertIs(preview.pairs[0].assessment.content, Content.MOVE)
        record = self.only(self.run_now(ticket_id=preview.ticket.ticket_id))
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertEqual((tree(self.dst), self.versions()), (["same.txt"], ["stray.txt"]))
        state, marker = self.marker()
        self.assertEqual((state, marker.shared), (MarkerState.MATCH, False))
        self.assertFalse(shared_path(self.dst).exists())

    def test_the_choice_can_be_made_after_seeing_both(self):
        write(self.src, "same.txt", "same")
        write(self.dst, "stray.txt", "not in the source")
        preview = self.preview()
        ticket = ticket_for(self.store, preview, {1: Content.MOVE})
        self.assertNotEqual(ticket.ticket_id, preview.ticket.ticket_id)
        self.assertEqual(self.only(self.run_now(ticket_id=ticket.ticket_id)).outcome, Outcome.COMPLETED)
        self.assertEqual(self.versions(), ["stray.txt"])

    def test_a_folder_holding_nothing_the_source_does_not_offers_no_choice(self):
        write(self.src, "same.txt", "same")
        write(self.dst, "same.txt", "different")
        pair = self.preview().pairs[0].assessment
        self.assertEqual((pair.alternatives, pair.content), ((), None))
        self.assertEqual(self.confirm().outcome, Outcome.COMPLETED)
        self.assertFalse(self.marker()[1].shared)

    def test_a_confirmed_first_run_the_folder_outgrew_waits_whole(self):
        write(self.src, "a.txt", "a")
        ticket = self.preview().ticket
        write(self.dst, "stray.txt", "appeared since the preview")
        record = self.only(self.run_now(ticket_id=ticket.ticket_id))
        self.assertEqual((record.outcome, record.reasons),
                         (Outcome.HELD, ("first-run", "not-in-confirmed-plan", "destination-holds-content")))
        self.assertEqual(tree(self.dst), ["stray.txt"])
        self.assertIs(self.marker()[0], MarkerState.MISSING)

    def test_what_appears_after_a_preview_that_leaves_is_left_too(self):
        write(self.src, "a.txt", "a")
        write(self.dst, "old.txt", "there before")
        ticket = self.preview().ticket
        write(self.dst, "later/theirs.txt", "appeared since the preview")
        self.assertEqual(self.only(self.run_now(ticket_id=ticket.ticket_id)).outcome, Outcome.COMPLETED)
        self.assertEqual(tree(self.dst), ["a.txt", "later\\theirs.txt", "old.txt"])
        self.assertEqual(self.versions(), [])

    def test_a_shared_destination_whose_record_was_removed_waits_untouched_for_a_review(self):
        self.first_leave()
        shared_path(self.dst).unlink()
        write(self.src, "new.txt", "new")
        before = tree(self.dst)
        record = self.only(self.run_now())
        self.assertEqual((record.outcome, record.reasons),
                         (Outcome.HELD, ("first-run", "destination-holds-content", "shared-record-lost")))
        self.assertEqual(tree(self.dst), before)


class LostRecordTest(RunCase):
    """A shared destination whose record of what to leave was lost: its run is a first run
    again, which leaves what is there, waits untouched for the user's review and,
    confirmed, makes the record anew (the maintainer's decisions of 2026-10-17)."""

    FOREIGN, OWN = LeaveTest.FOREIGN, LeaveTest.OWN
    first_leave = LeaveTest.first_leave
    marker = LeaveTest.marker
    record_of_what_is_left = LeaveTest.record_of_what_is_left

    def test_a_lost_record_waits_untouched_for_a_review(self):
        self.first_leave()
        shared_path(self.dst).unlink()
        write(self.src, "new.txt", "new")
        before = tree(self.dst)
        record = self.only(self.run_now())
        self.assertEqual((record.outcome, record.reasons),
                         (Outcome.HELD, ("first-run", "destination-holds-content", "shared-record-lost")))
        self.assertTrue(record.detail.startswith("its record of what to leave where it is was lost ("), record.detail)
        self.assertEqual(tree(self.dst), before)
        self.assertFalse(shared_path(self.dst).exists())

    def test_confirmed_it_leaves_what_is_there_and_makes_the_record_again(self):
        self.first_leave()
        shared_path(self.dst).write_text("not a record", encoding="utf-8")
        (self.src / "letter.txt").unlink()
        write(self.dst, "Mine/theirs.txt", "put beside the job's folders")
        write(self.src, "new.txt", "new")
        versions_before = self.versions()
        preview = self.preview()
        pair = preview.pairs[0].assessment
        self.assertIn("shared.json", pair.rebuild)
        self.assertEqual((pair.content, pair.withheld, pair.alternatives),
                         (Content.LEAVE, "this folder's first run left what it held where it is", ()))
        with self.assertRaises(RunError):
            ticket_for(self.store, preview, {1: Content.MOVE})
        record = self.only(self.run_now(ticket_id=preview.ticket.ticket_id))
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertIn("letter.txt", tree(self.dst), "backed up by the job, its source copy gone: left from now on")
        self.assertIn("Mine\\theirs.txt", tree(self.dst))
        self.assertEqual((self.dst / "new.txt").read_text(encoding="utf-8"), "new")
        self.assertEqual(sorted(set(self.versions()) - set(versions_before)), [".mirrorhold\\shared.json"],
                         "the lost record kept, nothing else moved")
        kept = [b / ".mirrorhold" / "shared.json" for b in (self.dst / ".mirrorhold" / "versions").iterdir()
                if (b / ".mirrorhold" / "shared.json").is_file()]
        self.assertEqual([p.read_text(encoding="utf-8") for p in kept], ["not a record"])
        state, marker = self.marker()
        self.assertEqual((state, marker.shared), (MarkerState.MATCH, True))
        shared = self.record_of_what_is_left()
        self.assertEqual((shared.own, shared.left), (("new.txt", "Photos"), ("Photos\\old.jpg",)))
        again = self.only(self.run_now())
        self.assertEqual((again.outcome, again.reasons), (Outcome.COMPLETED, ()))
        self.assertIn("letter.txt", tree(self.dst))

    @unittest.skipUnless(sys.platform == "win32", "holding a file without sharing")
    def test_a_record_another_program_holds_stops_the_run_untouched(self):
        self.first_leave()
        write(self.src, "new.txt", "new")
        before = tree(self.dst)
        with held(shared_path(self.dst)):
            record = self.only(self.run_now())
        self.assertEqual((record.outcome, record.reasons), (Outcome.STOPPED, ("shared-record-unreadable",)))
        self.assertEqual(tree(self.dst), before)
        self.assertEqual(self.record_of_what_is_left().own, ("letter.txt", "Photos"), "the record is intact")


class DeleteTest(RunCase):
    """A first run into a folder that already holds what the source does not may delete that
    permanently before anything is copied, freeing its space — only where the user confirmed
    it in a preview's ticket (the maintainer's decision of 2026-11-27)."""

    STRAY = {"stray.txt": "not in the source", "Old/deep/a.bin": "a whole folder the source does not hold"}

    def holding(self):
        write(self.src, "same.txt", "same")
        write(self.src, "changed.txt", "the source's own, longer")
        write(self.dst, "changed.txt", "old")
        for rel, data in self.STRAY.items():
            write(self.dst, rel, data)

    def marker(self):
        return marker_check(self.dst, self.job.job_id, self.job.destinations[0].marker_id)

    def test_deleting_is_offered_never_chosen_and_deletes_before_the_copy(self):
        self.holding()
        os.chmod(self.dst / "stray.txt", stat.S_IREAD)       # a copy keeps Windows' read-only attribute
        preview = self.preview()
        pair = preview.pairs[0].assessment
        self.assertEqual([a.content for a in pair.alternatives], [Content.LEAVE, Content.MOVE, Content.DELETE])
        self.assertIs(pair.content, Content.LEAVE, "deleting is never the preview's own answer")
        self.assertEqual(pair.alternatives[2].decision.freed, sum(len(v) for v in self.STRAY.values()))
        self.assertEqual(pair.alternatives[1].decision.freed, 0, "moving into versions frees nothing")
        ticket = ticket_for(self.store, preview, {1: Content.DELETE})
        self.assertIs(ticket.pairs[self.job.destinations[0].marker_id].content, Content.DELETE)
        record = self.only(self.run_now(ticket_id=ticket.ticket_id))
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertEqual(tree(self.dst), ["changed.txt", "same.txt"])
        self.assertEqual(self.versions(), ["changed.txt"], "a replaced copy still moves into versions")
        self.assertEqual((record.done["deleted_permanently"], record.done["moved_to_versions"],
                          record.left["removals"]), (2, 1, 0))
        state, marker = self.marker()
        self.assertEqual((state, marker.shared), (MarkerState.MATCH, False))
        stored = [r for r in read_records(self.layout, self.job.job_id) if r.run_id == record.run_id]
        self.assertEqual(stored, [record], "a record of schema 7 reads back as written")

    def test_a_preview_asked_to_delete_plans_it_and_its_own_ticket_confirms_it(self):
        self.holding()
        preview = preview_job(self.store, self.job.job_id, volume_source=self.volumes, sync_roots=(),
                              content=Content.DELETE)
        self.assertIs(preview.pairs[0].assessment.content, Content.DELETE)
        record = self.only(self.run_now(ticket_id=preview.ticket.ticket_id))
        self.assertEqual((record.outcome, record.done["deleted_permanently"]), (Outcome.COMPLETED, 2), record)
        self.assertEqual(self.versions(), ["changed.txt"])
        write(self.dst, "later.txt", "put there since")
        again = self.only(self.run_now())
        self.assertEqual((again.outcome, again.done["deleted_permanently"]), (Outcome.COMPLETED, 0), again)
        self.assertIn("later.txt", self.versions(), "the folder is the job's whole: later arrivals move into versions")

    def test_deleting_frees_the_space_leaving_or_moving_lacks(self):
        self.holding()
        write(self.dst, "Old/big.bin", os.urandom(512 * 1024))
        needed = self.preview().pairs[0].assessment.alternatives[1].decision.bytes_needed
        self.volumes = FixedVolumeSource((self.s, replace(self.d, free_bytes=needed - 256 * 1024)))
        preview = self.preview()
        pair = preview.pairs[0].assessment
        self.assertEqual([a.decision.verdict for a in pair.alternatives],
                         [Verdict.STOP, Verdict.STOP, Verdict.AWAIT_CONFIRMATION])
        self.assertIsNone(preview.ticket, "nothing the preview planned can run")
        ticket = ticket_for(self.store, preview, {1: Content.DELETE})
        record = self.only(self.run_now(ticket_id=ticket.ticket_id))
        self.assertEqual((record.outcome, record.done["deleted_permanently"]), (Outcome.COMPLETED, 3), record)
        self.assertEqual(tree(self.dst), ["changed.txt", "same.txt"])

    @unittest.skipUnless(WINDOWS, "holding a file without sharing")
    def test_a_folder_deleted_in_part_counts_what_went_and_reports_once(self):
        self.holding()
        write(self.dst, "Old/held.bin", "held open by another program")
        ticket = ticket_for(self.store, self.preview(), {1: Content.DELETE})
        with Held(self.dst / "Old" / "held.bin"):
            record = self.only(self.run_now(ticket_id=ticket.ticket_id))
        left = tree(self.dst / "Old")
        self.assertIn("held.bin", left)
        self.assertEqual(record.done["deleted_permanently"], 1 + 2 - len(left), record)
        olds = [e for e in record.errors if e.startswith("Old")]
        self.assertEqual(len(olds), 1, record.errors)
        self.assertRegex(olds[0], rf"^Old: {len(left)} files? could not be deleted: ")
        self.assertNotIn("stray.txt", tree(self.dst))

    def test_what_appeared_since_the_preview_holds_the_whole_first_run_nothing_deleted(self):
        self.holding()
        ticket = ticket_for(self.store, self.preview(), {1: Content.DELETE})
        write(self.dst, "new/arrival.txt", "appeared since the preview")
        before = tree(self.dst)
        record = self.only(self.run_now(ticket_id=ticket.ticket_id))
        self.assertEqual((record.outcome, record.reasons),
                         (Outcome.HELD, ("first-run", "not-in-confirmed-plan", "destination-holds-content")))
        self.assertEqual((tree(self.dst), record.done["deleted_permanently"]), (before, 0))
        self.assertIs(self.marker()[0], MarkerState.MISSING)

    def test_nothing_but_a_ticket_deletes(self):
        self.holding()
        before = tree(self.dst)
        for options in ({}, {"unattended": True}, {"first_backup": True}):
            with self.subTest(options=options):
                record = self.only(self.run_now(**options))
                self.assertIs(record.outcome, Outcome.HELD, record)
                self.assertEqual(tree(self.dst), before)
        with self.assertRaises(RunError):
            self.run_now(unattended=True, ticket_id="abc")

    def test_deleting_is_withheld_where_moving_is(self):
        write(self.src, "a.txt", "a")
        write(self.dst, "Inner/data.txt", "another job's source")
        inner = new_job("Inner", endpoint(self.d, "Backup\\Inner"), [endpoint(self.s, "InnerCopy")])
        self.store.save(self.store.load().contents.with_job(inner))
        preview = preview_job(self.store, self.job.job_id, volume_source=self.volumes, sync_roots=(),
                              content=Content.DELETE)
        self.assertIs(preview.pairs[0].assessment.content, Content.LEAVE, "not offered, whatever was asked")
        with self.assertRaisesRegex(RunError, "deleting what it holds permanently is not offered"):
            ticket_for(self.store, preview, {1: Content.DELETE})
        self.assertEqual(self.only(self.run_now(ticket_id=preview.ticket.ticket_id)).outcome, Outcome.COMPLETED)
        self.assertEqual(tree(self.dst), ["Inner\\data.txt", "a.txt"])

    def test_a_lost_record_offers_no_deletion_and_a_ticket_naming_one_confirms_nothing(self):
        write(self.src, "Photos/a.jpg", "a")
        write(self.dst, "Windows/kernel.dll", "the operating system")
        self.assertEqual(self.confirm().outcome, Outcome.COMPLETED)
        self.assertTrue(self.marker()[1].shared)
        shared_path(self.dst).unlink()
        write(self.src, "new.txt", "new")
        preview = self.preview()
        with self.assertRaisesRegex(RunError, "deleting what it holds permanently is not offered"):
            ticket_for(self.store, preview, {1: Content.DELETE})
        forged = replace(preview.ticket, pairs={m: replace(c, content=Content.DELETE)
                                                for m, c in preview.ticket.pairs.items()})
        save_ticket(self.layout, forged)
        before = tree(self.dst)
        record = self.only(self.run_now(ticket_id=forged.ticket_id))
        self.assertIs(record.outcome, Outcome.HELD, record)
        self.assertEqual(tree(self.dst), before)


class RefusedAtTheRunTest(RunCase):
    """A job refused when it is made is refused at its run too, nothing touched: a source
    that is a file, a destination that is a file, a destination that is itself a folder
    this tool needs."""

    def test_a_source_that_is_a_file_stops_the_run(self):
        write(self.vol_s, "notes.txt", "a file")
        job = new_job("File", endpoint(self.s, "notes.txt"), [endpoint(self.d, "Backup")])
        self.store.save(StoreContents((job,)))
        result = run_job(self.store, job.job_id, RunOptions(), volume_source=self.volumes, sync_roots=())
        record = self.only(result)
        self.assertEqual((record.outcome, record.reasons), (Outcome.STOPPED, ("source-not-a-folder",)))
        self.assertFalse(self.dst.exists())

    def test_a_destination_that_is_a_file_stops_the_run_and_its_first_backup(self):
        write(self.src, "a.txt", "a")
        write(self.vol_d, "Backup", "a file where the backup's folder would be")
        for options in (RunOptions(), RunOptions(first_backup=True)):
            record = self.only(run_job(self.store, self.job.job_id, options, volume_source=self.volumes,
                                       sync_roots=()))
            self.assertEqual((record.outcome, record.reasons, record.detail),
                             (Outcome.STOPPED, ("destination-not-a-folder",), "the job is refused at this destination"))
            self.assertEqual(self.dst.read_text(encoding="utf-8"), "a file where the backup's folder would be")

    def test_a_destination_that_is_the_folder_of_the_job_file_stops_the_run(self):
        store = ConfigStore(self.vol_d / "Tool" / "mirrorhold.json")
        job = new_job("Tool", endpoint(self.s, "Work"), [endpoint(self.d, "Tool")])
        store.save(StoreContents((job,)))
        write(self.src, "a.txt", "a")
        result = run_job(store, job.job_id, RunOptions(first_backup=True), volume_source=self.volumes, sync_roots=())
        record = self.only(result)
        self.assertEqual((record.outcome, record.reasons), (Outcome.STOPPED, ("destination-is-system-folder",)))
        self.assertFalse((self.vol_d / "Tool" / "a.txt").exists())


class ProtectedFolderTest(RunCase):
    """Folders inside a destination no run may move or write into: another job's source, a
    synchronised folder, a folder Windows or this tool needs (the maintainer's decisions of
    2026-10-10 and 2026-10-11)."""

    def add_inner_job(self):
        inner = new_job("Inner", endpoint(self.d, "Backup\\Inner"), [endpoint(self.s, "InnerCopy")])
        self.store.save(self.store.load().contents.with_job(inner))
        return inner

    def test_a_destination_holding_another_jobs_source_offers_only_to_leave_it(self):
        write(self.src, "a.txt", "a")
        write(self.dst, "Inner/data.txt", "another job's source")
        self.add_inner_job()
        preview = self.preview()
        pair = preview.pairs[0].assessment
        self.assertIs(pair.content, Content.LEAVE)
        self.assertIn("the source of job 'Inner'", pair.withheld)
        with self.assertRaises(RunError):
            ticket_for(self.store, preview, {1: Content.MOVE})
        self.assertEqual(self.only(self.run_now(ticket_id=preview.ticket.ticket_id)).outcome, Outcome.COMPLETED)
        self.assertEqual(tree(self.dst), ["Inner\\data.txt", "a.txt"])
        write(self.src, "Inner/mine.txt", "the source now holds a folder of that name")
        record = self.only(self.run_now())
        self.assertEqual((record.outcome, record.reasons), (Outcome.STOPPED, ("destination-contains-other-source",)))
        self.assertIn("beneath Inner", record.detail)
        self.assertEqual(tree(self.dst), ["Inner\\data.txt", "a.txt"])

    def test_a_whole_destination_holding_another_jobs_source_stops_untouched(self):
        write(self.src, "a.txt", "a")
        self.assertEqual(self.only(self.run_now(first_backup=True)).outcome, Outcome.COMPLETED)
        write(self.dst, "Inner/data.txt", "another job's source, made since")
        self.add_inner_job()
        record = self.only(self.run_now())
        self.assertEqual((record.outcome, record.reasons), (Outcome.STOPPED, ("destination-contains-other-source",)))
        self.assertEqual(tree(self.dst), ["Inner\\data.txt", "a.txt"])

    def test_a_first_backup_where_another_jobs_source_is_to_be_is_shared(self):
        write(self.src, "a.txt", "a")
        self.add_inner_job()
        self.assertEqual(self.only(self.run_now(first_backup=True)).outcome, Outcome.COMPLETED)
        marker = marker_check(self.dst, self.job.job_id, self.job.destinations[0].marker_id)[1]
        self.assertTrue(marker.shared)
        write(self.dst, "Inner/data.txt", "another job's source, made since")
        self.assertEqual(self.only(self.run_now()).outcome, Outcome.COMPLETED)
        self.assertEqual((tree(self.dst), self.versions()), (["Inner\\data.txt", "a.txt"], []))

    def test_a_folder_holding_the_job_file_is_offered_only_to_leave_it(self):
        store = ConfigStore(self.dst / "Tool" / "mirrorhold.json")
        store.save(StoreContents((self.job,)))
        write(self.src, "a.txt", "a")
        preview = preview_job(store, self.job.job_id, volume_source=self.volumes, sync_roots=(),
                              content=Content.MOVE)
        pair = preview.pairs[0].assessment
        self.assertIs(pair.content, Content.LEAVE, "moving is not offered, whatever was asked")
        self.assertIn("which MirrorHold needs", pair.withheld)
        result = run_job(store, self.job.job_id, RunOptions(ticket_id=preview.ticket.ticket_id),
                         volume_source=self.volumes, sync_roots=())
        self.assertEqual(self.only(result).outcome, Outcome.COMPLETED)
        self.assertTrue((self.dst / "Tool" / "mirrorhold.json").is_file())
        self.assertIn("a.txt", tree(self.dst))


class ExcludedProtectedFolderTest(RunCase):
    """A folder no run may move or write into that the job's exclusions hide stops no run
    for lying beneath the job's names, nor for lying in a destination that is the job's
    whole; no folder holding it moves into versions whole (the maintainer's decision of
    2026-10-21)."""

    def job_file_inside(self, relative, *patterns):
        """The job, excluding ``patterns``, in a job file in the folder ``relative`` inside
        its destination — a folder MirrorHold needs."""
        self.job = replace(self.job, source=replace(self.job.source, exclusions=patterns))
        store = ConfigStore(self.dst / relative / "mirrorhold.json")
        store.save(StoreContents((self.job,)))
        return store

    def run_in(self, store, **options):
        return self.only(run_job(store, self.job.job_id, RunOptions(**options), volume_source=self.volumes,
                                 sync_roots=()))

    def text(self, rel):
        return (self.dst / rel).read_text(encoding="utf-8")

    def test_an_excluded_job_file_folder_beneath_a_name_the_source_holds_is_left_as_it_is(self):
        write(self.src, "Tools\\code.py", "code")
        write(self.src, "Tools\\State\\a.txt", "the other computer's state")
        write(self.src, "Other\\x.txt", "x")
        write(self.dst, "Tools\\State\\mine.txt", "this computer's state")
        write(self.dst, "Old\\keep.txt", "the destination's own")
        store = self.job_file_inside("Tools\\State", "/Tools/State/")
        preview = preview_job(store, self.job.job_id, volume_source=self.volumes, sync_roots=(),
                              content=Content.MOVE)
        pair = preview.pairs[0].assessment
        self.assertEqual((pair.outcome, pair.content), (Outcome.HELD, Content.LEAVE),
                         "moving is not offered, whatever was asked")
        self.assertIn("which MirrorHold needs", pair.withheld)
        self.assertEqual(self.run_in(store, ticket_id=preview.ticket.ticket_id).outcome, Outcome.COMPLETED)
        self.assertEqual((self.text("Tools\\State\\mine.txt"), self.text("Tools\\code.py"), self.text("Old\\keep.txt")),
                         ("this computer's state", "code", "the destination's own"))
        self.assertFalse((self.dst / "Tools" / "State" / "a.txt").exists(), "what the job excludes is not copied")
        self.assertIs(store.load().status, LoadStatus.LOADED)
        self.assertEqual(self.versions(), [])

    def test_a_job_file_folder_not_excluded_whole_beneath_a_name_the_source_holds_stops_the_run(self):
        write(self.src, "Tools\\code.py", "code")
        write(self.dst, "Tools\\State\\mine.txt", "this computer's state")
        for patterns in ((), ("/Tools/State/old/",)):
            with self.subTest(patterns=patterns):
                record = self.run_in(self.job_file_inside("Tools\\State", *patterns), first_backup=True)
                self.assertEqual((record.outcome, record.reasons),
                                 (Outcome.STOPPED, ("destination-contains-system-folder",)))
                self.assertIn("beneath Tools, which this job backs up there; excluding it from the job leaves it "
                              "where it is", record.detail)
                self.assertFalse((self.dst / "Tools" / "code.py").exists())

    def test_a_folder_holding_an_excluded_job_file_folder_stays_when_the_source_drops_it(self):
        for rel in ("Tools\\code.py", "Other\\x.txt", "Other\\y.txt", "Other\\z.txt"):
            write(self.src, rel, rel)
        write(self.dst, "Tools\\State\\mine.txt", "this computer's state")
        store = self.job_file_inside("Tools\\State", "/Tools/State/")
        ticket = preview_job(store, self.job.job_id, volume_source=self.volumes, sync_roots=()).ticket
        self.assertEqual(self.run_in(store, ticket_id=ticket.ticket_id).outcome, Outcome.COMPLETED)
        shutil.rmtree(self.src / "Tools")
        record = self.run_in(store)
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertEqual(self.versions(), ["Tools\\code.py"], "its other files move one by one")
        self.assertEqual(self.text("Tools\\State\\mine.txt"), "this computer's state")
        self.assertIs(store.load().status, LoadStatus.LOADED)

    def test_a_source_file_where_a_folder_holding_an_excluded_job_file_folder_lies_stops_the_run(self):
        write(self.src, "Tools\\App", "a file where the destination holds a folder")
        write(self.dst, "Tools\\App\\State\\mine.txt", "this computer's state")
        record = self.run_in(self.job_file_inside("Tools\\App\\State", "/Tools/App/State/"), first_backup=True)
        self.assertEqual((record.outcome, record.reasons), (Outcome.STOPPED, ("destination-contains-system-folder",)))
        self.assertIn("the source holds a file at Tools\\App: copying it would move the folder into versions",
                      record.detail)
        self.assertTrue((self.dst / "Tools" / "App").is_dir())
        self.assertEqual(self.text("Tools\\App\\State\\mine.txt"), "this computer's state")

    def test_a_whole_destination_runs_on_around_another_jobs_source_its_job_excludes(self):
        for rel in ("a.txt", "b.txt", "c.txt", "Projects\\p.txt"):
            write(self.src, rel, rel)
        self.assertEqual(self.only(self.run_now(first_backup=True)).outcome, Outcome.COMPLETED)
        write(self.dst, "Projects\\Inner\\data.txt", "another job's source, made since")
        inner = new_job("Inner", endpoint(self.d, "Backup\\Projects\\Inner"), [endpoint(self.s, "InnerCopy")])
        self.store.save(StoreContents((self.job, inner)))
        record = self.only(self.run_now())
        self.assertEqual((record.outcome, record.reasons), (Outcome.STOPPED, ("destination-contains-other-source",)))
        self.assertIn("its run would move it into versions; excluding it from the job leaves it where it is",
                      record.detail)
        self.job = replace(self.job, source=replace(self.job.source, exclusions=("/Projects/Inner/",)))
        self.store.save(StoreContents((self.job, inner)))
        self.assertEqual(self.only(self.run_now()).outcome, Outcome.COMPLETED)
        shutil.rmtree(self.src / "Projects")
        record = self.only(self.run_now())
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertEqual(tree(self.dst), ["Projects\\Inner\\data.txt", "a.txt", "b.txt", "c.txt"])
        self.assertEqual(self.versions(), ["Projects\\p.txt"])


class ShareHoldRunTest(RunCase):
    """A one-file job holds every edit while its share hold is on — one file of one is
    all of it — and updates by itself once its user switches the hold off."""

    def test_a_one_file_job_updates_by_itself_with_the_share_hold_off(self):
        self.seed({"vault.kdbx": "version one"})
        write(self.src, "vault.kdbx", "version two, edited")
        os.utime(self.src / "vault.kdbx", ns=(time.time_ns() + 5 * 10 ** 9,) * 2)
        record = self.only(self.run_now(unattended=True))
        self.assertEqual(record.outcome, Outcome.HELD)
        self.assertIn("share-of-destination", record.reasons)
        self.assertEqual((self.dst / "vault.kdbx").read_text(encoding="utf-8"), "version one")
        self.job = replace(self.job, holds=HoldThresholds(count_floor=3, percent=5, share=None))
        self.store.save(StoreContents((self.job,)))
        record = self.only(self.run_now(unattended=True))
        self.assertEqual(record.outcome, Outcome.COMPLETED)
        self.assertEqual((self.dst / "vault.kdbx").read_text(encoding="utf-8"), "version two, edited")
        self.assertEqual(self.versions(), ["vault.kdbx"])


class PairOutcomeTest(RunCase):
    def test_an_absent_destination_waits_and_is_recorded(self):
        write(self.src, "a.txt", "a")
        self.volumes = FixedVolumeSource((self.s,))
        record = self.only(self.run_now())
        self.assertEqual((record.outcome, record.reasons), (Outcome.ABSENT, ("destination-absent",)))

    def test_a_destination_marked_for_another_job_is_stopped_and_left_alone(self):
        write(self.src, "a.txt", "a")
        write(self.dst, "theirs.txt", "t")
        write_marker(self.dst, Marker("f" * 32, "e" * 32))
        record = self.only(self.run_now())
        self.assertEqual((record.outcome, record.reasons), (Outcome.STOPPED, ("marker-mismatch",)))
        self.assertEqual(tree(self.dst), ["theirs.txt"])

    def test_an_unattended_run_of_a_job_with_every_destination_off_does_nothing(self):
        write(self.src, "a.txt", "a")
        self.store.save(StoreContents((every_destination(self.job, False),)))
        result = self.run_now(unattended=True)
        self.assertEqual((result.disabled, result.records), (True, ()))
        self.assertEqual(read_records(self.layout, self.job.job_id), [])


class TakeOverTest(RunCase):
    """A folder another job's marker names is taken over only by a run a preview asked to
    take it over confirmed, only while no job in the job file has it as a destination, and
    only while the folder still carries the marker that preview found."""

    def left_behind(self, marker=Marker("f" * 32, "e" * 32)):
        write(self.src, "a.txt", "a")
        write(self.dst, "theirs.txt", "the other job's file")      # a size of its own: never taken for a rename
        write_marker(self.dst, marker)
        return marker

    def take_over(self, **kwargs):
        return preview_job(self.store, self.job.job_id, volume_source=self.volumes, sync_roots=(), take_over=True,
                           **kwargs)

    def mine(self):
        return check_marker(self.dst, self.job.job_id, self.job.destinations[0].marker_id)

    def test_a_folder_a_removed_job_left_is_taken_over_through_a_confirmed_preview(self):
        old = self.left_behind()
        plain = self.preview().pairs[0].assessment
        self.assertEqual((plain.reasons, plain.take_over_refused, plain.takeover), (("marker-mismatch",), "", None))
        preview = self.take_over()
        pair = preview.pairs[0].assessment
        self.assertEqual((pair.takeover, pair.first_run, pair.outcome), (old, True, Outcome.HELD))
        self.assertEqual(preview.ticket.pairs[self.job.destinations[0].marker_id].takes_over,
                         (old.job_id, old.marker_id))
        self.assertEqual(read_marker(self.dst), old)               # a preview changes nothing
        self.assertEqual(self.only(self.run_now()).reasons, ("marker-mismatch",))   # nor does a run without it
        record = self.only(self.run_now(ticket_id=preview.ticket.ticket_id))
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertIs(self.mine(), MarkerState.MATCH)
        self.assertEqual(tree(self.dst), ["a.txt", "theirs.txt"])  # left where it is: the preview's own answer
        self.assertIn(".mirrorhold\\marker.json", self.versions())

    def test_moving_what_the_folder_holds_is_offered_too(self):
        self.left_behind()
        preview = self.take_over(content=Content.MOVE)
        record = self.only(self.run_now(ticket_id=preview.ticket.ticket_id))
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertEqual(tree(self.dst), ["a.txt"])
        self.assertEqual(sorted(self.versions()), [".mirrorhold\\marker.json", "theirs.txt"])

    def test_a_destination_removed_from_this_job_and_added_again_is_taken_over(self):
        self.left_behind(Marker(self.job.job_id, "e" * 32))
        record = self.only(self.run_now(ticket_id=self.take_over().ticket.ticket_id))
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertIs(self.mine(), MarkerState.MATCH)

    def test_the_other_jobs_record_and_definition_move_into_versions_and_its_versions_stay(self):
        self.left_behind(Marker("f" * 32, "e" * 32, shared=True))
        write(self.dst, ".mirrorhold\\shared.json", "the other job's record")
        write(self.dst, ".mirrorhold\\job.json", "the other job's definition")
        write(self.dst, ".mirrorhold\\versions\\2026-01-01T00-00-00Z\\old.txt", "the other job's version")
        record = self.only(self.run_now(ticket_id=self.take_over().ticket.ticket_id))
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        moved = [p for p in self.versions() if p.startswith(".mirrorhold\\")]
        self.assertEqual(sorted(moved), [".mirrorhold\\job.json", ".mirrorhold\\marker.json",
                                         ".mirrorhold\\shared.json"])
        self.assertIn("old.txt", self.versions())
        self.assertIn(self.job.job_id, (self.dst / ".mirrorhold" / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(read_shared(self.dst, self.job.job_id, self.job.destinations[0].marker_id).own,
                         ("a.txt",))
        self.assertEqual(tree(self.dst), ["a.txt", "theirs.txt"])

    def test_a_folder_a_job_in_the_job_file_has_as_a_destination_is_never_taken_over(self):
        other = new_job("Other", endpoint(self.s, "Work"), [endpoint(self.d, "Elsewhere")])
        self.store.save(StoreContents((self.job, other)))
        mark = self.left_behind(Marker(other.job_id, other.destinations[0].marker_id))
        self.assertIn('the job "Other"', self.preview().pairs[0].assessment.take_over_refused)
        preview = self.take_over()
        pair = preview.pairs[0].assessment
        self.assertEqual((pair.outcome, pair.reasons, pair.takeover), (Outcome.STOPPED, ("marker-mismatch",), None))
        self.assertIn('it cannot be taken over: the job "Other" in this job file has it as a destination', pair.detail)
        self.assertIsNone(preview.ticket)
        self.assertEqual(read_marker(self.dst), mark)
        self.assertEqual(tree(self.dst), ["theirs.txt"])

    def test_a_run_takes_over_only_the_marker_its_preview_found(self):
        self.left_behind()
        ticket = self.take_over().ticket
        changed = Marker("c" * 32, "d" * 32)
        write_marker(self.dst, changed)
        record = self.only(self.run_now(ticket_id=ticket.ticket_id))
        self.assertEqual((record.outcome, record.reasons), (Outcome.STOPPED, ("marker-mismatch",)))
        self.assertIn("its marker changed since the preview", record.detail)
        self.assertEqual(read_marker(self.dst), changed)
        self.assertEqual(tree(self.dst), ["theirs.txt"])


class TicketTakesOverTest(unittest.TestCase):
    """A ticket's ``takes_over`` is optional within its schema: written only where a first
    run takes a folder over, read back as written, absent read as none."""

    def test_takes_over_round_trips_and_is_optional(self):
        taken = PairConfirmation(True, frozenset({"x"}), Content.LEAVE, ("f" * 32, "e" * 32))
        plain = PairConfirmation(False, frozenset())
        ticket = Ticket("t", "j" * 32, "2026-11-30T00:00:00Z", {"m1": taken, "m2": plain})
        doc = ticket.to_document()
        self.assertNotIn("takes_over", doc["pairs"]["m2"])
        self.assertEqual(Ticket.from_document(doc), ticket)

    def test_a_malformed_takes_over_is_refused(self):
        doc = Ticket("t", "j" * 32, "2026-11-30T00:00:00Z", {"m1": PairConfirmation(True, frozenset())}).to_document()
        doc["pairs"]["m1"]["takes_over"] = "f" * 32
        with self.assertRaises(ContractError):
            Ticket.from_document(doc)


class DestinationSwitchRunTest(RunCase):
    """A run that names no destination serves those switched on; one named runs whatever its
    switch; an unattended run never serves one switched off."""

    def setUp(self):
        super().setUp()
        self.other = self.vol_d / "Other"
        two = new_job("Work", endpoint(self.s, "Work"), [endpoint(self.d, "Backup"), endpoint(self.d, "Other")],
                      holds=self.holds)
        self.job = replace(two, destinations=(two.destinations[0], replace(two.destinations[1], switched_on=False)))
        self.store.save(StoreContents((self.job,)))
        write(self.src, "a.txt", "a")

    def switched_off_both(self):
        self.store.save(StoreContents((replace(self.job, destinations=tuple(
            replace(d, switched_on=False) for d in self.job.destinations)),)))

    def test_a_run_of_the_job_serves_only_the_destinations_switched_on(self):
        record = self.only(self.run_now(first_backup=True))
        self.assertEqual((record.destination_index, record.outcome), (1, Outcome.COMPLETED))
        self.assertEqual(tree(self.dst), ["a.txt"])
        self.assertFalse(self.other.exists())

    def test_a_destination_named_runs_though_it_is_switched_off(self):
        record = self.only(self.run_now(destinations=(2,), first_backup=True))
        self.assertEqual((record.destination_index, record.outcome), (2, Outcome.COMPLETED))
        self.assertEqual(tree(self.other), ["a.txt"])

    def test_an_unattended_run_never_serves_a_destination_switched_off(self):
        result = self.run_now(destinations=(2,), unattended=True)
        self.assertEqual((result.disabled, result.records), (True, ()))
        self.assertFalse(self.other.exists())

    def test_with_every_destination_switched_off_an_unattended_run_does_nothing_and_a_run_of_the_job_is_refused(self):
        self.switched_off_both()
        result = self.run_now(unattended=True)
        self.assertEqual((result.disabled, result.records), (True, ()))
        with self.assertRaises(RunError) as ctx:
            self.run_now(first_backup=True)
        self.assertIn("every destination of the job is switched off", str(ctx.exception))
        self.assertEqual(read_records(self.layout, self.job.job_id), [])


class MirrorTest(RunCase):
    def test_a_confirmed_run_mirrors_and_its_removals_land_in_a_dated_versions_batch(self):
        self.seed({f"f{i}.txt": f"file {i}" for i in range(10)})
        os.remove(self.src / "f1.txt")
        write(self.src, "f2.txt", "changed, and longer")
        write(self.src, "sub/new.txt", "new")
        (self.src / "empty").mkdir()
        record = self.only(self.run_now())
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertEqual(tree(self.dst), tree(self.src))
        self.assertIn("empty", folders(self.dst))
        self.assertRegex(record.versions_batch, BATCH)
        self.assertEqual(self.versions(), ["f1.txt", "f2.txt"])
        batch = self.dst / record.versions_batch
        self.assertEqual((batch / "f2.txt").read_text(), "file 2")
        self.assertEqual((record.done["moved_to_versions"], record.done["files_copied"]), (2, 2))

    def test_an_unchanged_tree_changes_nothing(self):
        self.seed({"a.txt": "a", "b/c.txt": "c"})
        record = self.only(self.run_now())
        self.assertEqual(record.outcome, Outcome.COMPLETED)
        self.assertEqual(sum(record.done.values()), 0)
        self.assertIsNone(record.versions_batch)

    def test_the_history_and_the_estimate_follow_the_runs(self):
        write(self.src, "a.txt", "a")
        self.assertEqual(self.preview().pairs[0].estimate.basis, "default")
        self.confirm()
        self.assertEqual([r.outcome for r in read_records(self.layout, self.job.job_id)],
                         [Outcome.COMPLETED])
        self.assertTrue(self.preview().pairs[0].estimate.describe())


class PutBackTest(RunCase):
    """Files a run moved into versions that reappear on the destination, as a cloud client
    keeping a copy of the folder puts them back: the preview names them, and a run moves
    them into versions again, counting them toward its holds."""

    def removed(self):
        """A mirror of 20 files and three more, those three then deleted at the source and
        moved into versions by a run: a folder of two files, and one file at the top. Every
        file has a size of its own, so no removal is taken for a rename."""
        self.seed({**{f"keep{i:02}.txt": "k" * (i + 1) for i in range(20)},
                   "tree\\a.txt": "a" * 31, "tree\\sub\\b.txt": "b" * 32, "gone.txt": "g" * 33})
        shutil.rmtree(self.src / "tree")
        os.remove(self.src / "gone.txt")
        record = self.only(self.run_now())
        self.assertEqual((record.outcome, record.done["moved_to_versions"]), (Outcome.COMPLETED, 3), record)
        return record

    def restore(self, record, *paths):
        """Copy files back out of the run's batch with their times, as a cloud client restores them."""
        for rel in paths:
            target = self.dst / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(self.dst / record.versions_batch / rel, target)

    def test_files_that_reappear_after_a_run_moved_them_into_versions_are_named_by_the_preview(self):
        record = self.removed()
        self.restore(record, "tree\\a.txt", "tree\\sub\\b.txt", "gone.txt")
        write(self.dst, "stray.txt", "s" * 34)
        item = self.preview().pairs[0]
        plan, back = item.assessment.plan, item.put_back
        self.assertEqual(sorted(e.path for e in plan.deleted), ["gone.txt", "stray.txt", "tree\\a.txt",
                                                                "tree\\sub\\b.txt"])
        self.assertEqual(back.keys, {"gone.txt", "tree\\a.txt", "tree\\sub\\b.txt"})
        self.assertEqual(back.batch, Path(record.versions_batch).name)
        self.assertEqual(back.moved, batch_time(back.batch))
        self.assertEqual(back.keeper, "")
        self.assertEqual(plan.whole_folders(back.keys), {"tree": 2})

    def test_a_copy_that_differs_from_the_one_moved_into_versions_is_not_taken_for_one_put_back(self):
        record = self.removed()
        self.restore(record, "tree\\a.txt", "gone.txt")
        later = (self.dst / "gone.txt").stat().st_mtime_ns + 10 ** 9
        os.utime(self.dst / "gone.txt", ns=(later, later))
        write(self.dst, "tree\\sub\\b.txt", "b" * 32)
        item = self.preview().pairs[0]
        self.assertEqual(item.put_back.keys, {"tree\\a.txt"})
        self.assertEqual(item.assessment.plan.whole_folders(item.put_back.keys), {})

    def test_files_that_reappeared_move_into_versions_again_and_count_toward_the_holds(self):
        record = self.removed()
        self.restore(record, "tree\\a.txt", "tree\\sub\\b.txt", "gone.txt")
        write(self.dst, "stray.txt", "s" * 34)
        held = self.only(self.run_now())
        self.assertEqual(held.outcome, Outcome.HELD, held)
        self.assertIn("above-threshold", held.reasons)
        os.remove(self.dst / "stray.txt")
        again = self.only(self.run_now())
        self.assertEqual((again.outcome, again.done["moved_to_versions"]), (Outcome.COMPLETED, 3), again)
        self.assertNotEqual(again.versions_batch, record.versions_batch)
        self.assertEqual(tree(self.dst), tree(self.src))

    def test_only_the_newest_batch_is_read(self):
        record = self.removed()
        os.remove(self.src / "keep00.txt")
        later = self.only(self.run_now())
        self.assertEqual((later.outcome, later.done["moved_to_versions"]), (Outcome.COMPLETED, 1), later)
        self.restore(record, "gone.txt")
        self.restore(later, "keep00.txt")
        item = self.preview().pairs[0]
        self.assertEqual(item.put_back.keys, {"keep00.txt"})
        self.assertEqual(item.put_back.batch, Path(later.versions_batch).name)

    def test_the_cloud_client_keeping_a_copy_of_the_folder_is_named(self):
        record = self.removed()
        self.restore(record, "gone.txt")
        roots = (SyncRoot("Google Drive", str(self.vol_d), SyncKind.CLOUD_COPY),)
        item = preview_job(self.store, self.job.job_id, volume_source=self.volumes, sync_roots=roots).pairs[0]
        self.assertEqual((item.put_back.keys, item.put_back.keeper), ({"gone.txt"}, "Google Drive"))
        self.assertEqual(len(item.notices), 1)

    def test_nothing_is_named_where_nothing_moved_into_versions_came_back(self):
        self.removed()
        write(self.dst, "stray.txt", "s" * 34)
        self.assertIsNone(self.preview().pairs[0].put_back)


class NewestBatchTest(TempDirTest):
    """Which versions batch is the newest, and what of it is read: in process, no engine."""

    def setUp(self):
        super().setUp()
        self.src, self.dst = self.tmp / "src", self.tmp / "dst"
        self.src.mkdir()
        self.versions = self.dst / ".mirrorhold" / "versions"

    def test_the_newest_batch_is_found_by_its_name_a_counter_included(self):
        self.assertIsNone(newest_batch(self.dst))
        for name in ("2026-10-27T22-14-31Z", "2026-10-27T22-14-31Z-2", "2026-10-27T22-14-31Z-10",
                     "2026-10-20T08-00-00Z", "not a batch", "2026-13-01T00-00-00Z"):
            (self.versions / name).mkdir(parents=True)
        write(self.versions, "2026-12-01T00-00-00Z", "a file named as a batch is not one")
        self.assertEqual(newest_batch(self.dst),
                         ("2026-10-27T22-14-31Z-10", datetime(2026, 10, 27, 22, 14, 31, tzinfo=timezone.utc)))

    def test_only_the_folders_holding_a_removal_are_read(self):
        batch = self.versions / "2026-10-27T22-14-31Z"
        moved = write(batch, "tree\\a.txt", "a" * 31)
        write(batch, "other\\deep\\x.txt", "x")
        shutil.copy2(moved, write(self.dst, "tree\\a.txt", ""))
        write(self.dst, "new.txt", "n" * 5)
        plan = build_plan(list_tree(self.src, Side.SOURCE, drive_root=False),
                          list_tree(self.dst, Side.DESTINATION, drive_root=False))
        seen = []
        back = put_back(plan, self.dst, lambda: seen.append(1))
        self.assertEqual(back.keys, {"tree\\a.txt"})
        self.assertEqual(len(seen), 2, "the batch's top level and tree, never other")


# --- reads that fail -------------------------------------------------------------------

@unittest.skipUnless(WINDOWS, "access control lists and exclusive opens")
class UnreadableSourceTest(RunCase):
    @classmethod
    def setUpClass(cls):
        drop_backup_privileges()     # with them, every read below would succeed (measured)
        cls.user = current_user()

    def test_a_source_folder_that_cannot_be_listed_deletes_nothing_beneath_it(self):
        self.seed({"locked/a.txt": "a", "locked/sub/b.txt": "b", "ok.txt": "ok", "gone.txt": "gone"})
        os.remove(self.src / "gone.txt")
        icacls(self.src / "locked", "/deny", f"{self.user}:(RD)")
        self.addCleanup(icacls, self.src / "locked", "/reset")
        record = self.only(self.run_now())
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertEqual(tree(self.dst), ["locked\\a.txt", "locked\\sub\\b.txt", "ok.txt"])
        self.assertEqual(self.versions(), ["gone.txt"])
        self.assertIn(("locked", "folder could not be listed"), record.skipped)

    def test_a_long_held_file_is_skipped_and_reported_while_everything_else_converges(self):
        self.seed({"held.db": "old copy", "a.txt": "a", "b.txt": "b", **{f"other{i}.txt": "o" for i in range(10)}})
        write(self.src, "held.db", "changed and longer")
        write(self.src, "newheld.db", "never backed up yet")
        os.remove(self.src / "b.txt")
        write(self.src, "c.txt", "c")
        with Held(self.src / "held.db", self.src / "newheld.db"):
            record = self.only(self.run_now())
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertEqual((self.dst / "held.db").read_text(), "old copy")
        self.assertFalse((self.dst / "newheld.db").exists())
        self.assertEqual(tree(self.dst), sorted(["a.txt", "c.txt", "held.db"] + [f"other{i}.txt" for i in range(10)]))
        self.assertEqual(self.versions(), ["b.txt"])
        self.assertEqual(sorted(p for p, _ in record.skipped), ["held.db", "newheld.db"])
        self.assertEqual(self.only(self.run_now()).outcome, Outcome.COMPLETED)
        self.assertEqual(tree(self.dst), tree(self.src))


# --- interruption -------------------------------------------------------------------

class InterruptionTest(RunCase):
    def test_killing_the_engine_mid_copy_leaves_no_incomplete_file_and_the_next_run_converges(self):
        self.seed({"a.txt": "a"})
        write(self.src, "video.bin", os.urandom(8 * MiB))
        thread, box = self.in_background(bandwidth_limit="2M")
        status = self.live(lambda st: st.get("engine_pid") and growing_partial(self.dst))
        os.kill(status["engine_pid"], signal.SIGTERM)
        record = self.only(self.finish(thread, box))
        self.assertEqual((record.outcome, record.reasons), (Outcome.FAILED, ("engine-failed",)))
        self.assertFalse((self.dst / "video.bin").exists())
        self.assertEqual(len(partials(self.dst)), 1)
        record = self.only(self.run_now())
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertEqual((self.dst / "video.bin").read_bytes(), (self.src / "video.bin").read_bytes())
        self.assertEqual(partials(self.dst), [])
        self.assertEqual(self.versions(), [])


# --- holds ----------------------------------------------------------------------------

class HoldTest(RunCase):
    def setUp(self):
        super().setUp()
        self.seed({f"f{i:02}.txt": f"file {i}" for i in range(20)})

    def assert_held(self, record, *reasons):
        self.assertEqual(record.outcome, Outcome.HELD, record)
        for reason in reasons:
            self.assertIn(reason, record.reasons)
        self.assertEqual(self.versions(), [])

    def test_an_emptied_source_holds_every_removal(self):
        for i in range(20):
            os.remove(self.src / f"f{i:02}.txt")
        self.assert_held(self.only(self.run_now()), "share-of-destination", "above-threshold")
        self.assertEqual(len(tree(self.dst)), 20)

    def test_a_mass_deletion_above_the_bar_holds_removals_and_copies_additions(self):
        for i in range(5):
            os.remove(self.src / f"f{i:02}.txt")
        write(self.src, "new1.txt", "n1")
        write(self.src, "new2.txt", "n2")
        self.assert_held(self.only(self.run_now()), "above-threshold")
        self.assertEqual(len(tree(self.dst)), 22)
        self.assertTrue((self.dst / "new1.txt").exists())

    def test_a_rename_storm_the_tool_cannot_recognise_holds_removals_and_copies_the_new_names(self):
        for i in range(5):
            path = self.src / f"f{i:02}.txt"
            path.rename(self.src / f"renamed{i}.txt")
            os.utime(self.src / f"renamed{i}.txt", ns=(1_700_000_000_000_000_000 + i,) * 2)
        self.assert_held(self.only(self.run_now()), "above-threshold")
        self.assertTrue((self.dst / "f00.txt").exists())
        self.assertTrue((self.dst / "renamed0.txt").exists())

    def test_a_mass_overwrite_holds_removals_and_copies_additions(self):
        for i in range(5):
            write(self.src, f"f{i:02}.txt", f"overwritten {i}")
        write(self.src, "new.txt", "n")
        self.assert_held(self.only(self.run_now()), "above-threshold")
        self.assertEqual((self.dst / "f00.txt").read_text(), "file 0")
        self.assertTrue((self.dst / "new.txt").exists())

    def test_changed_files_that_lose_their_signature_hold_removals_whatever_their_number(self):
        write(self.src, "photo.png", PNG)
        self.assertEqual(self.only(self.run_now()).outcome, Outcome.COMPLETED)
        write(self.src, "photo.png", os.urandom(len(PNG)))
        self.assert_held(self.only(self.run_now()), "lost-signatures")
        self.assertEqual((self.dst / "photo.png").read_bytes(), PNG)

    def test_held_removals_are_applied_once_the_preview_is_confirmed(self):
        for i in range(5):
            os.remove(self.src / f"f{i:02}.txt")
        self.assert_held(self.only(self.run_now()), "above-threshold")
        record = self.confirm()
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertEqual(tree(self.dst), tree(self.src))
        self.assertEqual(self.versions(), [f"f{i:02}.txt" for i in range(5)])


class RenameTest(RunCase):
    def test_a_tree_reorganised_by_renames_moves_nothing_into_versions_and_copies_nothing_again(self):
        self.seed({"album/one.jpg": "1" * 1000, "album/two.jpg": "2" * 2000, "album/three.jpg": "3" * 3000,
                   "docs/paper.pdf": "%PDF-" + "p" * 500, "notes.txt": "n"})
        (self.src / "sorted").mkdir()
        os.rename(self.src / "album/one.jpg", self.src / "sorted/one.jpg")
        os.rename(self.src / "album/two.jpg", self.src / "album/two_renamed.jpg")
        os.rename(self.src / "album/three.jpg", self.src / "sorted/three_renamed.jpg")
        os.rename(self.src / "docs", self.src / "papers")
        os.rename(self.src / "notes.txt", self.src / "NOTES.TXT")
        record = self.only(self.run_now())
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertEqual((record.done["files_copied"], record.done["moved_to_versions"], record.done["renamed"]),
                         (0, 0, 5))
        self.assertIsNone(record.versions_batch)
        self.assertEqual(tree(self.dst), tree(self.src))
        self.assertEqual(folders(self.dst), folders(self.src))

    def test_a_folder_moved_whole_at_the_source_moves_whole_in_one_rename(self):
        self.seed({f"repo/old/f{i}.txt": "x" * (i + 1) for i in range(12)}
                  | {"repo/old/sub/deep.txt": "d" * 40, "keep.txt": "k"})
        (self.src / "repo/old/empty").mkdir()
        self.assertEqual(self.only(self.run_now()).outcome, Outcome.COMPLETED)
        (self.src / "archive").mkdir()
        os.rename(self.src / "repo/old", self.src / "archive/new")
        (self.src / "archive/new/added").mkdir()
        moves = []
        original = DriveStorage.move

        def move(storage, old, new, **options):
            moves.append((old, new))
            return original(storage, old, new, **options)

        with mock.patch.object(DriveStorage, "move", move):
            record = self.only(self.run_now())
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertEqual((record.done["renamed"], record.done["files_copied"], record.done["moved_to_versions"]),
                         (13, 0, 0))
        self.assertEqual(moves, [("repo\\old", "archive\\new")], "one rename for the whole folder")
        self.assertIsNone(record.versions_batch)
        self.assertEqual(tree(self.dst), tree(self.src))
        self.assertEqual(folders(self.dst), folders(self.src), "a folder new at the source below it made too")

    def test_a_folder_that_cannot_move_whole_is_renamed_file_by_file_and_its_shell_removed(self):
        self.seed({"old/a.txt": "a", "old/sub/b.txt": "bb", "keep.txt": "k"})
        os.rename(self.src / "old", self.src / "new")
        with mock.patch.object(DriveStorage, "moves_folders_whole", new_callable=mock.PropertyMock,
                               return_value=False):
            record = self.only(self.run_now())
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertEqual((record.done["renamed"], record.done["files_copied"]), (2, 0))
        self.assertEqual(tree(self.dst), tree(self.src))
        self.assertEqual(folders(self.dst), folders(self.src), "the emptied old folder is gone")

    def test_a_file_gone_before_its_rename_makes_no_folder_for_its_new_place(self):
        storage = DriveStorage(self.dst)
        with self.assertRaises(FileNotFoundError):
            storage.move("missing.txt", "deep\\new\\missing.txt", folder=False)
        self.assertFalse((self.dst / "deep").exists())

    def test_the_renaming_count_is_cleared_when_a_cancel_ends_the_step(self):
        status = mock.Mock(examined=0, to_examine=0, done={})

        def cancelled():
            raise apply._Cancelled

        plan = PairPlan(renames=(Rename("a.txt", "b.txt", 1),))
        with self.assertRaises(apply._Cancelled):
            apply._rename(plan, DriveStorage(self.dst), apply.ApplyResult(), status, cancelled)
        self.assertEqual((status.examined, status.to_examine), (0, 0))


# --- run control ------------------------------------------------------------------------

@unittest.skipUnless(WINDOWS, "suspending a process")
class ControlTest(RunCase):
    def test_a_pause_stops_data_moving_and_resuming_completes_the_run(self):
        self.seed({"a.txt": "a"})
        write(self.src, "video.bin", os.urandom(8 * MiB))
        thread, box = self.in_background(bandwidth_limit="2M")
        status = self.live(lambda st: st.get("engine_pid") and growing_partial(self.dst))
        request(self.layout, status["run_id"], pause=True)
        self.live(lambda st: st.get("paused"))
        partial = self.dst / growing_partial(self.dst)
        time.sleep(0.5)
        before = partial.stat().st_size
        time.sleep(1.5)
        self.assertEqual(partial.stat().st_size, before)
        request(self.layout, status["run_id"], pause=False)
        record = self.only(self.finish(thread, box))
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertEqual((self.dst / "video.bin").read_bytes(), (self.src / "video.bin").read_bytes())

    def test_a_graceful_cancel_finishes_the_files_in_flight_and_starts_no_other(self):
        self.seed({"a.txt": "a"})
        names = [f"part{i}.bin" for i in range(6)]
        for name in names:
            write(self.src, name, os.urandom(4 * MiB))
        thread, box = self.in_background(bandwidth_limit="2M")
        status = self.live(lambda st: st.get("engine_pid") and growing_partial(self.dst))
        request(self.layout, status["run_id"], cancel=CancelMode.GRACEFUL)
        record = self.only(self.finish(thread, box))
        self.assertEqual((record.outcome, record.reasons), (Outcome.CANCELLED, ("cancelled-graceful",)))
        self.assertEqual(partials(self.dst), [])
        copied = [n for n in names if (self.dst / n).exists()]
        self.assertTrue(1 <= len(copied) < len(names), copied)
        for name in copied:
            self.assertEqual((self.dst / name).read_bytes(), (self.src / name).read_bytes())
        self.assertEqual(record.left["files_to_copy"], len(names) - len(copied))
        self.assertEqual(self.only(self.run_now()).outcome, Outcome.COMPLETED)
        self.assertEqual(tree(self.dst), tree(self.src))

    def test_an_immediate_cancel_leaves_no_incomplete_file_and_the_next_run_converges(self):
        self.seed({"a.txt": "a"})
        write(self.src, "video.bin", os.urandom(8 * MiB))
        thread, box = self.in_background(bandwidth_limit="2M")
        status = self.live(lambda st: st.get("engine_pid") and growing_partial(self.dst))
        request(self.layout, status["run_id"], cancel=CancelMode.IMMEDIATE)
        record = self.only(self.finish(thread, box))
        self.assertEqual((record.outcome, record.reasons), (Outcome.CANCELLED, ("cancelled-immediate",)))
        self.assertFalse((self.dst / "video.bin").exists())
        self.assertEqual(partials(self.dst), [])
        self.assertEqual(self.only(self.run_now()).outcome, Outcome.COMPLETED)
        self.assertEqual((self.dst / "video.bin").read_bytes(), (self.src / "video.bin").read_bytes())


@unittest.skipUnless(WINDOWS, "suspending a process")
class StalledEngineTest(RunCase):
    """An engine that makes no progress for the bound is ended and the destination's run
    fails saying why; its turn is released and the next run completes. The engine is
    frozen from outside, so its remote control does not answer either."""

    def test_an_engine_frozen_past_the_bound_is_ended_and_the_next_run_completes(self):
        self.seed({"a.txt": "a"})
        write(self.src, "video.bin", os.urandom(8 * MiB))
        with mock.patch.object(apply, "STALL_LIMIT", 3.0), mock.patch.object(apply, "STALL_LOOK", 0.5):
            thread, box = self.in_background(bandwidth_limit="2M")
            status = self.live(lambda st: st.get("engine_pid") and growing_partial(self.dst))
            _Windows.get().suspend(status["engine_pid"])
            record = self.only(self.finish(thread, box))
        self.assertEqual((record.outcome, record.reasons), (Outcome.FAILED, ("engine-failed",)))
        self.assertTrue(record.detail.startswith("the engine made no progress for "), record.detail)
        self.assertFalse((self.dst / "video.bin").exists())
        self.assertEqual(observe_runs(self.layout), [], "the run let its turn go")
        self.assertEqual(self.only(self.run_now()).outcome, Outcome.COMPLETED)
        self.assertEqual((self.dst / "video.bin").read_bytes(), (self.src / "video.bin").read_bytes())
        self.assertEqual(partials(self.dst), [])


class UnexpectedFailureTest(RunCase):
    def test_a_run_that_fails_outside_a_pair_records_each_destination_and_logs_why(self):
        write(self.src, "a.txt", "a")

        class Failing(FixedVolumeSource):
            def scan(self):
                raise RuntimeError("the volumes could not be enumerated")

        with diagnostics.process_log(self.layout, "run") as log:
            result = run_job(self.store, self.job.job_id, RunOptions(), volume_source=Failing(()), sync_roots=())
        record = self.only(result)
        self.assertEqual((record.outcome, record.reasons, record.detail),
                         (Outcome.FAILED, ("unexpected-error",), "RuntimeError: the volumes could not be enumerated"))
        self.assertEqual(read_records(self.layout, self.job.job_id), [record])
        text = log.read_text(encoding="utf-8")
        self.assertIn(f"run {result.run_id}: failed unexpectedly", text)
        self.assertIn("Traceback", text)
        self.assertEqual(observe_runs(self.layout), [])


class Unplugging:
    """A volume source whose drives can go away while a run works: a scan leaves out each
    volume in ``away``."""

    def __init__(self, *volumes):
        self.volumes, self.away = volumes, []

    def scan(self):
        return VolumeScan(tuple(v for v in self.volumes if all(v is not a for a in self.away)))


class DriveWentAwayTest(RunCase):
    """A drive that goes away while the run works on a pair ends it absent where nothing was
    written yet, interrupted where something was — never failed or stopped — and the next
    run with the drive back completes."""

    def setUp(self):
        super().setUp()
        self.volumes = Unplugging(self.s, self.d)

    def gone_from(self, volume, failure):
        """A side effect that takes ``volume`` away and raises ``failure``."""
        def effect(*args, **kwargs):
            self.volumes.away.append(volume)
            raise failure
        return effect

    def back(self):
        self.volumes.away.clear()
        record = self.only(self.run_now())
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertEqual(tree(self.dst), tree(self.src))

    def test_an_error_while_the_destination_drive_is_gone_waits_absent(self):
        self.seed({"a.txt": "a"})
        write(self.src, "b.txt", "b")
        missing = FileNotFoundError(errno.ENOENT, "The system cannot find the path specified", str(self.dst))
        with mock.patch.object(runner, "marker_check", side_effect=self.gone_from(self.d, missing)):
            record = self.only(self.run_now())
        self.assertEqual((record.outcome, record.reasons, record.detail),
                         (Outcome.ABSENT, (DRIVE_WENT_AWAY,),
                          f"the destination's drive {self.vol_d}\\ went away while the run worked on it"))
        self.back()

    def test_an_error_naming_the_drive_root_counts_though_the_drive_is_back(self):
        self.seed({"a.txt": "a"})
        root = FileNotFoundError(3, "The system cannot find the path specified", f"{self.vol_d}\\")
        with mock.patch.object(runner, "marker_check", side_effect=root):
            record = self.only(self.run_now())
        self.assertEqual((record.outcome, record.reasons), (Outcome.ABSENT, (DRIVE_WENT_AWAY,)))

    def test_an_error_with_both_drives_there_still_fails(self):
        self.seed({"a.txt": "a"})
        other = FileNotFoundError(errno.ENOENT, "The system cannot find the path specified", str(self.dst / "x"))
        with mock.patch.object(runner, "marker_check", side_effect=other):
            record = self.only(self.run_now())
        self.assertEqual((record.outcome, record.reasons), (Outcome.FAILED, ("unexpected-error",)))

    def test_an_error_about_a_present_drive_root_that_is_not_its_absence_still_fails(self):
        self.seed({"a.txt": "a"})
        denied = PermissionError(errno.EACCES, "Access is denied", f"{self.vol_d}\\")
        with mock.patch.object(runner, "marker_check", side_effect=denied):
            record = self.only(self.run_now())
        self.assertEqual((record.outcome, record.reasons), (Outcome.FAILED, ("unexpected-error",)))

    def test_a_destination_gone_as_it_is_listed_waits_and_logs_what_it_replaced(self):
        self.seed({"a.txt": "a"})
        unlistable = ListingError(f"{self.dst} cannot be listed: The device is not ready")
        with diagnostics.process_log(self.layout, "run") as log, \
                mock.patch.object(DriveStorage, "list_tree", side_effect=self.gone_from(self.d, unlistable)):
            record = self.only(self.run_now())
        self.assertEqual((record.outcome, record.reasons), (Outcome.ABSENT, (DRIVE_WENT_AWAY,)))
        self.assertIn("recorded in place of: destination-unlistable", log.read_text(encoding="utf-8"))
        self.back()

    def test_a_stop_a_missing_drive_cannot_cause_is_kept(self):
        write(self.src, "a.txt", "a")
        write_marker(self.dst, Marker("f" * 32, "e" * 32))
        real = runner.marker_check

        def then_gone(*args, **kwargs):
            found = real(*args, **kwargs)
            self.volumes.away.append(self.d)
            return found

        with mock.patch.object(runner, "marker_check", side_effect=then_gone):
            record = self.only(self.run_now())
        self.assertEqual((record.outcome, record.reasons), (Outcome.STOPPED, ("marker-mismatch",)))

    def test_a_first_write_failing_as_the_drive_goes_waits_absent(self):
        write(self.src, "a.txt", "a")
        missing = FileNotFoundError(errno.ENOENT, "The system cannot find the path specified", str(self.dst))
        with mock.patch.object(runner, "write_marker", side_effect=self.gone_from(self.d, missing)):
            record = self.only(self.run_now(first_backup=True))
        self.assertEqual((record.outcome, record.reasons), (Outcome.ABSENT, (DRIVE_WENT_AWAY,)))

    def test_moves_failing_one_by_one_as_the_drive_goes_are_interrupted_not_completed(self):
        self.seed({"a.txt": "a", "b.txt": "bb", **{f"other{i}.txt": "o" for i in range(20)}})
        os.remove(self.src / "b.txt")
        refused = OSError(errno.EIO, "The device is not ready", str(self.dst / "b.txt"))
        with mock.patch.object(VersionsBatch, "move_in", side_effect=self.gone_from(self.d, refused)):
            record = self.only(self.run_now())
        self.assertEqual((record.outcome, record.reasons), (Outcome.INTERRUPTED, (DRIVE_WENT_AWAY,)))
        self.back()
        self.assertEqual(self.versions(), ["b.txt"])

    def test_a_source_gone_as_it_is_listed_waits_instead_of_stopping(self):
        self.seed({"a.txt": "a"})
        unlistable = ListingError(f"{self.src} cannot be listed: The device is not ready")
        with mock.patch.object(runner, "list_tree", side_effect=self.gone_from(self.s, unlistable)):
            record = self.only(self.run_now())
        self.assertEqual((record.outcome, record.reasons, record.detail),
                         (Outcome.ABSENT, (DRIVE_WENT_AWAY,),
                          f"the source's drive {self.vol_s}\\ went away while the run worked on it"))
        self.back()

    def test_a_destination_gone_mid_copy_is_interrupted_and_the_next_run_converges(self):
        self.seed({"a.txt": "a"})
        write(self.src, "video.bin", os.urandom(8 * MiB))
        thread, box = self.in_background(bandwidth_limit="2M")
        status = self.live(lambda st: st.get("engine_pid") and growing_partial(self.dst))
        self.volumes.away.append(self.d)
        os.kill(status["engine_pid"], signal.SIGTERM)
        record = self.only(self.finish(thread, box))
        self.assertEqual((record.outcome, record.reasons), (Outcome.INTERRUPTED, (DRIVE_WENT_AWAY,)))
        self.assertEqual(record.planned["files_to_copy"], 1)
        self.back()
        self.assertEqual(partials(self.dst), [])


class GlobalLockTest(RunCase):
    def test_a_run_records_an_earlier_run_that_died(self):
        write(self.src, "a.txt", "a")
        script = textwrap.dedent(f"""
            import os, sys
            sys.path.insert(0, {str(PROJECT)!r})
            from pathlib import Path
            from mirrorhold.locations import RuntimeLayout
            from mirrorhold.records.status import LiveStatus, StatusBoard
            status = LiveStatus("d" * 32, os.getpid(), {self.job.job_id!r}, "Work", "manual", "2026-10-06T10:00:00Z",
                                pair_index=1, marker_id={self.job.destinations[0].marker_id!r},
                                pair_started="2026-10-06T10:00:01Z")
            StatusBoard(RuntimeLayout(Path({str(self.layout.root)!r})), status).open()
            os._exit(0)
        """)
        died = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, creationflags=FLAGS,
                              timeout=60)
        self.assertEqual(died.returncode, 0, died.stderr)
        self.run_now()
        outcomes = [r.outcome for r in read_records(self.layout, self.job.job_id)]
        self.assertIn(Outcome.INTERRUPTED, outcomes)
        self.assertEqual(observe_runs(self.layout), [])


# --- large libraries: names, files found identical, control before the copy -----------------

def identical_tree(src, dst, names):
    """Each file on both sides with the same contents, the destination's an hour newer: an
    earlier copy that did not keep the times."""
    for name in names:
        data = b"\xff\xd8\xff" + name.encode("utf-8")
        write(src, name, data)
        target = write(dst, name, data)
        stamp = os.stat(Path(src) / name).st_mtime_ns + 3600 * 10 ** 9
        os.utime(target, ns=(stamp, stamp))


class DestinationsByMarkerTest(RunCase):
    """A run or a preview of destinations named by marker: each found in the job as the run
    or the preview reads it, wherever the job's order puts it."""

    def second_saved_first(self):
        """Work given a second destination, saved ahead of the first: that destination."""
        second = Destination(endpoint(self.d, "Second"))
        self.job = replace(self.job, destinations=(second,) + self.job.destinations)
        self.store.save(StoreContents((self.job,)))
        return second

    def test_a_run_serves_the_destination_its_marker_names_at_the_number_the_job_gives_it(self):
        write(self.src, "a.txt", "a")
        second = self.second_saved_first()
        record = self.only(self.run_now(markers=(second.marker_id,)))
        self.assertEqual((record.marker_id, record.destination_index), (second.marker_id, 1))

    def test_a_preview_shows_the_destinations_its_markers_name(self):
        write(self.src, "a.txt", "a")
        self.second_saved_first()
        backup = self.job.destinations[1].marker_id
        preview = preview_job(self.store, self.job.job_id, volume_source=self.volumes, sync_roots=(),
                              markers=(backup,))
        self.assertEqual([p.assessment.destination.marker_id for p in preview.pairs], [backup])

    def test_a_marker_the_job_does_not_hold_is_refused_and_nothing_runs(self):
        with self.assertRaises(RunError) as raised:
            self.run_now(markers=("f" * 32,))
        self.assertIn("the job has no destination with marker " + "f" * 32, str(raised.exception))
        self.assertEqual(read_records(self.layout, self.job.job_id), [])

    def test_destinations_are_named_by_number_or_by_marker_not_both(self):
        with self.assertRaises(RunError) as raised:
            self.run_now(destinations=(1,), markers=(self.job.destinations[0].marker_id,))
        self.assertIn("by number or by marker, not both", str(raised.exception))


class ParallelRunsTest(RunCase):
    """The maintainer's design of 2026-10-09 for runs at the same time: runs whose folders do not
    conflict work at the same time, those on one drive only by the user's choice; the others
    wait their turn, oldest first, and say for whom; two runs never overcommit one drive's free space.

    Three jobs share the two volumes: Work (S\\Work to D\\Backup), Photos (S\\Photos to
    D\\PhotoBackup) and Outer, whose source is the whole of D — Work's destination lies
    inside it — copied to S\\OuterCopy."""

    def setUp(self):
        super().setUp()
        self.photos_src = self.vol_s / "Photos"
        self.photos_src.mkdir()
        self.photos = new_job("Photos", endpoint(self.s, "Photos"), [endpoint(self.d, "PhotoBackup")],
                              holds=self.holds)
        self.outer = new_job("Outer", endpoint(self.d), [endpoint(self.s, "OuterCopy")], holds=self.holds)
        self.store.save(StoreContents((self.job, self.photos, self.outer)))

    def start(self, job, **options):
        box = {}

        def target():
            try:
                box["result"] = run_job(self.store, job.job_id, RunOptions(**options), volume_source=self.volumes,
                                        sync_roots=())
            except BaseException as exc:  # handed to the test thread by finish()
                box["error"] = exc

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        return thread, box

    def of(self, job, predicate, timeout=60):
        return self.live(lambda st: st.get("job_id") == job.job_id and predicate(st), timeout)

    def confirm_job(self, job):
        ticket = preview_job(self.store, job.job_id, volume_source=self.volumes, sync_roots=()).ticket
        record = self.only(run_job(self.store, job.job_id, RunOptions(ticket_id=ticket.ticket_id),
                                   volume_source=self.volumes, sync_roots=()))
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)

    def waiting_for(self, job, other_id):
        """The status of ``job``'s run once it waits for ``other_id``."""
        return self.of(job, lambda st: st.get("phase") == "waiting"
                       and (st.get("waiting_for") or {}).get("run_id") == other_id)

    def at_the_same_time(self):
        """The user's choice that runs on one drive work at the same time."""
        self.store.save(replace(self.store.load().contents,
                                preferences=Preferences(activities=Activities(DriveTurns.AT_THE_SAME_TIME))))

    def test_two_runs_on_disjoint_folders_work_at_the_same_time(self):
        self.at_the_same_time()
        self.seed({"a.txt": "a"})
        write(self.photos_src, "p.txt", "p")
        self.confirm_job(self.photos)
        write(self.src, "video.bin", os.urandom(8 * MiB))
        write(self.photos_src, "raw.bin", os.urandom(8 * MiB))
        work, photos = self.start(self.job, bandwidth_limit="2M"), self.start(self.photos, bandwidth_limit="2M")

        def copying_together():
            copying = {r.status.get("job_id") for r in observe_runs(self.layout)
                       if r.alive and r.status.get("engine_pid") and r.status.get("admitted")}
            return {self.job.job_id, self.photos.job_id} <= copying

        self.assertTrue(wait_for(copying_together, timeout=60), "the two runs never copied at the same time")
        for thread, box in (work, photos):
            self.assertEqual(self.only(self.finish(thread, box)).outcome, Outcome.COMPLETED)
        self.assertEqual((self.vol_d / "PhotoBackup" / "raw.bin").read_bytes(),
                         (self.photos_src / "raw.bin").read_bytes())

    def test_a_second_run_of_the_same_job_waits_for_the_first_and_starts_when_it_ends(self):
        self.seed({"a.txt": "a"})
        write(self.src, "video.bin", os.urandom(8 * MiB))
        first = self.in_background(bandwidth_limit="2M")
        working = self.live(lambda st: st.get("engine_pid"))
        second = self.in_background()
        waiting = self.waiting_for(self.job, working["run_id"])
        self.assertEqual(WaitedFor.from_status(waiting), WaitedFor(working["run_id"], "run", "Work"))
        done = self.only(self.finish(*first))
        self.assertEqual(done.outcome, Outcome.COMPLETED)
        record = self.only(self.finish(*second))
        self.assertEqual(record.outcome, Outcome.COMPLETED)
        self.assertGreaterEqual(record.started, done.ended)

    def test_a_run_publishes_the_destinations_it_serves(self):
        write(self.src, "a.txt", "a")
        other = live_activity(self.layout, self.job.job_id, job_name="Work", reads=[endpoint(self.s, "Work")],
                              writes=[endpoint(self.d, "Backup")])
        self.addCleanup(other.close)
        thread, box = self.in_background(destinations=(1,))
        status = self.waiting_for(self.job, other.status.run_id)
        self.assertEqual(status["selected"], [1])
        self.assertEqual(status["markers"], [d.marker_id for d in self.job.destinations],
                         "what each number names, whatever the job's order becomes while it works")
        request(self.layout, status["run_id"], cancel=CancelMode.GRACEFUL)
        record = self.only(self.finish(thread, box))
        self.assertEqual(record.reasons, ("cancelled-while-waiting",))

    def waiting_for_the_second_of_two(self):
        """Work given a second destination, and a run of it alone waiting its turn: the
        destination, and the run's thread and box."""
        write(self.src, "a.txt", "a")
        second = Destination(endpoint(self.d, "Second"))
        self.job = replace(self.job, destinations=self.job.destinations + (second,))
        self.store.save(StoreContents((self.job, self.photos, self.outer)))
        other = live_activity(self.layout, self.job.job_id, job_name="Work", reads=[endpoint(self.s, "Work")],
                              writes=[endpoint(self.d, "Backup")])
        self.addCleanup(other.close)
        thread, box = self.in_background(destinations=(2,))
        self.assertEqual(self.waiting_for(self.job, other.status.run_id)["selected"], [2])
        return second, other, thread, box

    def test_a_run_of_some_destinations_keeps_them_when_the_job_is_reordered_while_it_waits(self):
        second, other, thread, box = self.waiting_for_the_second_of_two()
        reordered = replace(self.job, destinations=tuple(reversed(self.job.destinations)))
        self.store.save(StoreContents((reordered, self.photos, self.outer)))
        other.close()
        record = self.only(self.finish(thread, box))
        self.assertEqual((record.marker_id, record.destination_index), (second.marker_id, 1),
                         "the destination asked for, at the number the job now gives it")

    def test_a_run_of_a_destination_removed_while_it_waits_stops(self):
        _second, other, thread, box = self.waiting_for_the_second_of_two()
        self.store.save(StoreContents((replace(self.job, destinations=self.job.destinations[:1]), self.photos,
                                       self.outer)))
        other.close()
        with self.assertRaises(RunError) as raised:
            self.finish(thread, box)
        self.assertIn("removed from the job while it waited", str(raised.exception))
        self.assertEqual(read_records(self.layout, self.job.job_id), [], "nothing was run")

    def test_a_run_waiting_its_turn_can_be_cancelled_and_starts_once_the_other_ends(self):
        write(self.src, "a.txt", "a")
        other = live_activity(self.layout, self.job.job_id, job_name="Work", reads=[endpoint(self.s, "Work")],
                              writes=[endpoint(self.d, "Backup")])
        self.addCleanup(other.close)
        thread, box = self.in_background()
        status = self.waiting_for(self.job, other.status.run_id)
        request(self.layout, status["run_id"], cancel=CancelMode.GRACEFUL)
        record = self.only(self.finish(thread, box))
        self.assertEqual((record.outcome, record.reasons), (Outcome.CANCELLED, ("cancelled-while-waiting",)))
        thread, box = self.in_background()
        self.waiting_for(self.job, other.status.run_id)
        other.close()
        self.assertEqual(self.only(self.finish(thread, box)).outcome, Outcome.HELD)   # a first run, unconfirmed

    def test_a_run_whose_destination_lies_in_another_jobs_source_waits_and_so_does_that_job(self):
        self.seed({"a.txt": "a"})
        write(self.src, "video.bin", os.urandom(8 * MiB))
        work = self.in_background(bandwidth_limit="2M")
        working = self.live(lambda st: st.get("engine_pid"))
        outer = self.start(self.outer)
        self.waiting_for(self.outer, working["run_id"])
        self.assertEqual(self.only(self.finish(*work)).outcome, Outcome.COMPLETED)
        self.assertEqual(self.only(self.finish(*outer)).outcome, Outcome.HELD)       # a first run, unconfirmed

        ticket = preview_job(self.store, self.outer.job_id, volume_source=self.volumes, sync_roots=()).ticket
        outer = self.start(self.outer, ticket_id=ticket.ticket_id, bandwidth_limit="2M")
        working = self.of(self.outer, lambda st: st.get("engine_pid"))
        write(self.src, "b.txt", "b")
        work = self.in_background()
        self.waiting_for(self.job, working["run_id"])
        self.assertEqual(self.only(self.finish(*outer)).outcome, Outcome.COMPLETED)
        self.assertEqual(self.only(self.finish(*work)).outcome, Outcome.COMPLETED)
        self.assertEqual((self.vol_s / "OuterCopy" / "Backup" / "video.bin").read_bytes(),
                         (self.src / "video.bin").read_bytes())

    def test_a_paused_run_blocks_only_the_runs_it_conflicts_with(self):
        self.at_the_same_time()
        self.seed({"a.txt": "a"})
        write(self.src, "video.bin", os.urandom(8 * MiB))
        first = self.in_background(bandwidth_limit="2M")
        status = self.live(lambda st: st.get("engine_pid") and growing_partial(self.dst))
        request(self.layout, status["run_id"], pause=True)
        self.live(lambda st: st.get("run_id") == status["run_id"] and st.get("paused"))
        second = self.in_background()
        waiting = self.of(self.job, lambda st: (st.get("waiting_for") or {}).get("paused"))
        self.assertEqual(waiting["waiting_for"]["run_id"], status["run_id"])
        write(self.photos_src, "p.txt", "p")
        photos = self.only(run_job(self.store, self.photos.job_id, RunOptions(), volume_source=self.volumes,
                                   sync_roots=()))
        self.assertEqual(photos.outcome, Outcome.HELD)                                  # it ran: a first run, held
        self.assertTrue(self.of(self.job, lambda st: st.get("run_id") == waiting["run_id"]
                                and st.get("phase") == "waiting"))
        request(self.layout, status["run_id"], pause=False)
        self.assertEqual(self.only(self.finish(*first)).outcome, Outcome.COMPLETED)
        self.assertEqual(self.only(self.finish(*second)).outcome, Outcome.COMPLETED)

    def test_conflicting_waiters_start_oldest_first(self):
        holder = live_activity(self.layout, "h" * 32, job_name="Holder", reads=[endpoint(self.d, "Elsewhere")],
                               writes=[endpoint(self.s, "Work")])
        self.addCleanup(holder.close)
        write(self.src, "a.txt", "a")
        work = self.in_background()
        waiting = self.waiting_for(self.job, holder.status.run_id)
        outer = self.start(self.outer)                  # it conflicts with Work's run, not with the holder
        later = self.waiting_for(self.outer, waiting["run_id"])
        self.assertEqual(WaitedFor.from_status(later), WaitedFor(waiting["run_id"], "run", "Work", waiting=True))
        holder.close()
        first = self.only(self.finish(*work))
        second = self.only(self.finish(*outer))
        self.assertEqual((first.outcome, second.outcome), (Outcome.HELD, Outcome.HELD))  # first runs, unconfirmed
        self.assertGreaterEqual(second.started, first.ended)

    def test_an_unattended_run_that_waits_ends_when_the_job_no_longer_runs_by_itself(self):
        holder = live_activity(self.layout, "h" * 32, job_name="Holder", reads=[endpoint(self.d, "Elsewhere")],
                               writes=[endpoint(self.s, "Work")])
        self.addCleanup(holder.close)
        for changed, words in ((every_destination(self.job, False), "every destination of the job is switched off now"),
                               (replace(self.job, triggers=Triggers(False, None)),
                                "the job no longer runs on a schedule now")):
            self.store.save(StoreContents((replace(self.job, triggers=Triggers(False, "daily 21:00")),)))
            work = self.start(self.job, unattended=True, automatic="schedule")
            self.waiting_for(self.job, holder.status.run_id)
            self.store.save(StoreContents((changed,)))
            record = self.only(self.finish(*work))
            self.assertEqual((record.outcome, record.reasons, record.detail),
                             (Outcome.CANCELLED, ("cancelled-while-waiting",), words))

    def test_a_run_that_waits_ends_when_what_it_would_serve_is_switched_off_meanwhile(self):
        holder = live_activity(self.layout, "h" * 32, job_name="Holder", reads=[endpoint(self.d, "Elsewhere")],
                               writes=[endpoint(self.s, "Work")])
        self.addCleanup(holder.close)
        two = new_job("Work", endpoint(self.s, "Work"), [endpoint(self.d, "Backup"), endpoint(self.d, "Second")],
                      holds=self.holds, triggers=Triggers(True, None))
        two = replace(two, job_id=self.job.job_id)
        first_off = replace(two, destinations=(replace(two.destinations[0], switched_on=False), two.destinations[1]))
        all_off = replace(two, destinations=tuple(replace(d, switched_on=False) for d in two.destinations))
        for options, changed in ((dict(destinations=(1,), unattended=True, automatic="arrival"), first_off),
                                 (dict(first_backup=True), all_off)):
            with self.subTest(options=options):
                self.store.save(StoreContents((two,)))
                work = self.start(two, **options)
                self.waiting_for(two, holder.status.run_id)
                self.store.save(StoreContents((changed,)))
                result = self.finish(*work)
                self.assertTrue(result.records)
                self.assertEqual({(r.outcome, r.reasons, r.detail) for r in result.records},
                                 {(Outcome.CANCELLED, ("cancelled-while-waiting",),
                                   "every destination it would serve is switched off now")})
                self.assertEqual(tree(self.dst), [])

    def test_a_waiting_run_survives_the_job_file_saved_by_another_process(self):
        write(self.src, "a.txt", "a")
        holder = live_activity(self.layout, "h" * 32, job_name="Holder", reads=[endpoint(self.d, "Elsewhere")],
                               writes=[endpoint(self.s, "Work")])
        self.addCleanup(holder.close)
        thread, box = self.in_background()
        self.waiting_for(self.job, holder.status.run_id)
        saved = result_of(self, job_file_saver(self, self.store.path, 3.0))
        self.assertTrue(thread.is_alive(), "the waiting run ended while the job file was saved")
        holder.close()
        record = self.only(self.finish(thread, box))
        self.assertEqual((record.outcome, saved["failures"]), (Outcome.HELD, 0))     # a first run, unconfirmed
        self.assertGreater(saved["saves"], 20)

    def test_two_runs_to_one_drive_cannot_overcommit_its_free_space(self):
        self.at_the_same_time()
        self.seed({"a.txt": "a"})
        write(self.photos_src, "p.txt", "p")
        self.confirm_job(self.photos)
        write(self.photos_src, "raw.bin", os.urandom(8 * MiB))
        write(self.src, "b.txt", "b")
        self.volumes = FixedVolumeSource((self.s, replace(self.d, free_bytes=GIB + 16 * MiB)))
        photos = self.start(self.photos, bandwidth_limit="2M")
        copying = self.of(self.photos, lambda st: st.get("engine_pid"))
        # Paused before its file is copied, Photos still has its share to write when Work's
        # space check reads it.
        request(self.layout, copying["run_id"], pause=True)
        try:
            held = self.of(self.photos, lambda st: st.get("paused") or (st.get("done") or {}).get("files_copied"))
            self.assertEqual(held["done"]["files_copied"], 0, "the pause landed after Photos had copied its file")
            record = self.only(self.run_now())
        finally:
            request(self.layout, copying["run_id"], pause=False)
        self.assertEqual((record.outcome, record.reasons), (Outcome.STOPPED, ("insufficient-space",)))
        self.assertIn("still to be written by other runs in progress", record.detail)
        self.assertEqual(self.only(self.finish(*photos)).outcome, Outcome.COMPLETED)
        self.assertEqual(self.only(self.run_now()).outcome, Outcome.COMPLETED)


class OneDriveAtATimeTest(RunCase):
    """The maintainer's decision of 2026-10-13, at its default: runs that use one drive — to
    read or to write — run one after the other, the later naming whom it waits for, the
    drive they share and its place in line; runs on other drives work beside them; two
    volumes on one disk are one drive.

    Work (S\\Work to D\\Backup), Photos and Third share both volumes; Apart copies E\\Apart to
    F\\Apart, two more volumes."""

    def setUp(self):
        super().setUp()
        self.vol_e, self.vol_f = self.tmp / "volE", self.tmp / "volF"
        for folder in (self.vol_s / "Photos", self.vol_s / "Third", self.vol_e / "Apart", self.vol_f):
            folder.mkdir(parents=True)
        self.e = volume(3, mounts=(str(self.vol_e) + "\\",), label="E")
        self.f = volume(4, mounts=(str(self.vol_f) + "\\",), label="F")
        self.volumes = FixedVolumeSource((self.s, self.d, self.e, self.f))
        self.photos = new_job("Photos", endpoint(self.s, "Photos"), [endpoint(self.d, "PhotoBackup")],
                              holds=self.holds)
        self.third = new_job("Third", endpoint(self.s, "Third"), [endpoint(self.d, "ThirdBackup")], holds=self.holds)
        self.apart = new_job("Apart", endpoint(self.e, "Apart"), [endpoint(self.f, "Apart")], holds=self.holds)
        self.store.save(StoreContents((self.job, self.photos, self.third, self.apart)))

    def start(self, job, **options):
        box = {}

        def target():
            try:
                box["result"] = run_job(self.store, job.job_id, RunOptions(**options), volume_source=self.volumes,
                                        sync_roots=())
            except BaseException as exc:  # handed to the test thread by finish()
                box["error"] = exc

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        return thread, box

    def of(self, job, predicate, timeout=60):
        return self.live(lambda st: st.get("job_id") == job.job_id and predicate(st), timeout)

    def working(self):
        self.seed({"a.txt": "a"})
        write(self.src, "video.bin", os.urandom(8 * MiB))
        work = self.in_background(bandwidth_limit="2M")
        return work, self.live(lambda st: st.get("job_id") == self.job.job_id and st.get("engine_pid"))

    def test_runs_on_one_drive_run_one_after_the_other_and_each_says_whom_it_waits_for_and_its_place(self):
        write(self.vol_s / "Photos", "p.txt", "p")
        write(self.vol_s / "Third", "t.txt", "t")
        work, working = self.working()
        photos = self.start(self.photos)
        waiting = self.of(self.photos, lambda st: st.get("phase") == "waiting" and st.get("place") == 1)
        self.assertEqual(WaitedFor.from_status(waiting), WaitedFor(working["run_id"], "run", "Work", drive="drive 'S'"))
        third = self.start(self.third)
        later = self.of(self.third, lambda st: st.get("phase") == "waiting" and st.get("place") == 2)
        self.assertEqual(later["waiting_for"]["run_id"], working["run_id"])
        done = self.only(self.finish(*work))
        first, second = self.only(self.finish(*photos)), self.only(self.finish(*third))
        self.assertEqual((done.outcome, first.outcome, second.outcome),
                         (Outcome.COMPLETED, Outcome.HELD, Outcome.HELD))             # first runs, unconfirmed
        self.assertGreaterEqual(first.started, done.ended)
        self.assertGreaterEqual(second.started, first.ended)

    def test_a_run_on_other_drives_works_beside_them(self):
        write(self.vol_e / "Apart", "raw.bin", os.urandom(8 * MiB))
        work, working = self.working()

        def copying_together():
            copying = {r.status.get("job_id") for r in observe_runs(self.layout)
                       if r.alive and r.status.get("engine_pid") and r.status.get("admitted")}
            return {self.job.job_id, self.apart.job_id} <= copying

        # Paused, Work cannot end before Apart has been judged beside it.
        request(self.layout, working["run_id"], pause=True)
        try:
            held = self.live(lambda st: st.get("run_id") == working["run_id"]
                             and (st.get("paused") or (st.get("done") or {}).get("files_copied")))
            self.assertTrue(held.get("paused") and held.get("engine_pid"), "the pause landed after Work had copied its file")
            apart = self.start(self.apart, first_backup=True, bandwidth_limit="2M")
            self.assertTrue(wait_for(copying_together, timeout=60), "the two runs never copied at the same time")
        finally:
            request(self.layout, working["run_id"], pause=False)
        self.assertEqual(self.only(self.finish(*work)).outcome, Outcome.COMPLETED)
        self.assertEqual(self.only(self.finish(*apart)).outcome, Outcome.COMPLETED)

    def test_a_pause_lets_what_shares_only_its_drive_start_and_a_resume_waits_for_that_to_end(self):
        self.seed({"a.txt": "a"})
        write(self.src, "video.bin", os.urandom(16 * MiB))
        write(self.vol_s / "Photos", "raw.bin", os.urandom(12 * MiB))
        work = self.in_background(bandwidth_limit="2M")
        working = self.live(lambda st: st.get("job_id") == self.job.job_id and st.get("engine_pid"))
        photos = self.start(self.photos, first_backup=True, bandwidth_limit="2M")
        self.of(self.photos, lambda st: st.get("phase") == "waiting" and st.get("waiting_for"))
        request(self.layout, working["run_id"], pause=True)
        self.of(self.photos, lambda st: st.get("engine_pid"))
        request(self.layout, working["run_id"], pause=False)
        resuming = self.of(self.job, lambda st: st.get("resuming"))
        self.assertTrue(resuming["paused"], "it stays paused until it has its drives back")
        self.assertEqual(WaitedFor.from_status(resuming).job_name, "Photos")
        self.assertEqual(self.only(self.finish(*photos)).outcome, Outcome.COMPLETED)
        self.assertEqual(self.only(self.finish(*work)).outcome, Outcome.COMPLETED)
        self.assertEqual(tree(self.dst), tree(self.src))
        self.assertEqual((self.dst / "video.bin").read_bytes(), (self.src / "video.bin").read_bytes())

    def test_a_run_of_one_job_never_passes_a_paused_run_of_that_job(self):
        self.seed({"a.txt": "a"})
        write(self.src, "video.bin", os.urandom(8 * MiB))
        work = self.in_background(bandwidth_limit="2M")
        working = self.live(lambda st: st.get("engine_pid"))
        request(self.layout, working["run_id"], pause=True)
        self.live(lambda st: st.get("run_id") == working["run_id"] and st.get("paused"))
        second = self.in_background()
        waiting = self.live(lambda st: st.get("phase") == "waiting" and (st.get("waiting_for") or {}).get("paused"))
        self.assertEqual(waiting["waiting_for"]["run_id"], working["run_id"])
        request(self.layout, working["run_id"], pause=False)
        self.assertEqual(self.only(self.finish(*work)).outcome, Outcome.COMPLETED)
        self.assertEqual(self.only(self.finish(*second)).outcome, Outcome.COMPLETED)

    def test_a_waiting_run_moved_to_the_front_goes_before_those_queued_earlier(self):
        write(self.vol_s / "Photos", "p.txt", "p")
        write(self.vol_s / "Third", "t.txt", "t")
        holder = live_activity(self.layout, "h" * 32, job_name="Holder", reads=[endpoint(self.d, "Elsewhere")],
                               writes=[endpoint(self.s)])
        self.addCleanup(holder.close)
        photos = self.start(self.photos)
        self.of(self.photos, lambda st: st.get("phase") == "waiting" and st.get("place") == 1)
        third = self.start(self.third)
        later = self.of(self.third, lambda st: st.get("phase") == "waiting" and st.get("place") == 2)
        run_next(self.layout, later["run_id"])
        self.of(self.third, lambda st: st.get("place") == 1)
        self.of(self.photos, lambda st: st.get("place") == 2)
        holder.close()
        first, second = self.only(self.finish(*third)), self.only(self.finish(*photos))
        self.assertEqual((first.outcome, second.outcome), (Outcome.HELD, Outcome.HELD))    # first runs, unconfirmed
        self.assertGreaterEqual(second.started, first.ended)

    def test_two_volumes_on_one_disk_are_one_drive(self):
        disk = "disk:gpt:00000000-0000-4000-8000-0000000000d1"
        self.s, self.e = replace(self.s, disk=disk), replace(self.e, disk=disk)
        self.volumes = FixedVolumeSource((self.s, self.d, self.e, self.f))
        write(self.vol_e / "Apart", "a.txt", "a")
        work, working = self.working()
        apart = self.start(self.apart, first_backup=True)
        # A run's first status, published before it asks for its turn, waits for no one yet.
        waiting = self.of(self.apart, lambda st: st.get("phase") == "waiting" and st.get("waiting_for"))
        self.assertEqual(WaitedFor.from_status(waiting), WaitedFor(working["run_id"], "run", "Work", drive="drive 'S'"))
        done = self.only(self.finish(*work))
        after = self.only(self.finish(*apart))
        self.assertEqual((after.outcome, after.started >= done.ended), (Outcome.COMPLETED, True))


class DestinationsOneAtATimeTest(RunCase):
    """The maintainer's decision of 2026-11-10, at the default choice: a run holds a
    destination's drive only while it works on that destination, so another job's run on its
    other drive works meanwhile; a destination whose drive another holds is left for later,
    so the destinations need not finish in their order; between two of them the run waits
    holding nothing, said as a waiting run says it, and every run that has not begun waits
    behind it.

    Work copies S\\Work to D\\Backup and E\\Backup; Apart copies F\\Apart to E\\Apart."""

    def setUp(self):
        super().setUp()
        self.vol_e, self.vol_f = self.tmp / "volE", self.tmp / "volF"
        for folder in (self.vol_e, self.vol_f / "Apart"):
            folder.mkdir(parents=True)
        self.e = volume(3, mounts=(str(self.vol_e) + "\\",), label="E")
        self.f = volume(4, mounts=(str(self.vol_f) + "\\",), label="F")
        self.volumes = FixedVolumeSource((self.s, self.d, self.e, self.f))
        self.job = new_job("Work", endpoint(self.s, "Work"), [endpoint(self.d, "Backup"), endpoint(self.e, "Backup")],
                           holds=self.holds)
        self.apart = new_job("Apart", endpoint(self.f, "Apart"), [endpoint(self.e, "Apart")], holds=self.holds)
        self.store.save(StoreContents((self.job, self.apart)))

    def start(self, job, **options):
        box = {}

        def target():
            try:
                box["result"] = run_job(self.store, job.job_id, RunOptions(**options), volume_source=self.volumes,
                                        sync_roots=())
            except BaseException as exc:  # handed to the test thread by finish()
                box["error"] = exc

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        return thread, box

    def of(self, job, predicate, timeout=60):
        return self.live(lambda st: st.get("job_id") == job.job_id and predicate(st), timeout)

    def holding(self, vol):
        """Another job's activity at work on ``vol``, naming its drive as a claim does."""
        drive = ClaimedDrive(vol.drive, drive_name(self.volumes.scan().volumes, vol.drive), DriveKind.UNKNOWN)
        claim = Claim((endpoint(vol, "Elsewhere"),), (endpoint(vol, "ElsewhereCopy"),), (drive,), DriveTurns.AUTOMATIC)
        status = LiveStatus(os.urandom(16).hex(), os.getpid(), "h" * 32, "Holder", "manual", utc_now(), admitted=True,
                            claim=claim.to_document(), phase=Phase.COPYING)
        board = StatusBoard(self.layout, status)
        board.open()
        self.addCleanup(board.close)
        return board

    def between(self, job):
        """The status of ``job``'s run once it waits for a turn after a destination it finished."""
        return self.of(job, lambda st: st.get("phase") == "waiting" and st.get("waiting_for") and st.get("finished"))

    @staticmethod
    def worked(records):
        return [(r.destination_index, r.outcome, r.reasons) for r in records]

    def test_a_destination_whose_drive_another_holds_is_left_for_later(self):
        write(self.src, "a.txt", "a")
        holder = self.holding(self.d)
        work = self.start(self.job, first_backup=True)
        waiting = self.between(self.job)
        self.assertEqual(waiting["finished"], [[2, Outcome.COMPLETED.value]])
        self.assertEqual((waiting["pair_index"], waiting["marker_id"], waiting["admitted"]), (0, None, False))
        self.assertEqual(WaitedFor.from_status(waiting),
                         WaitedFor(holder.status.run_id, "run", "Holder", drive="drive 'D'"))
        self.assertEqual(Claim.from_document(waiting["claim"]).writes, (endpoint(self.d, "Backup"),))
        holder.close()
        records = self.finish(*work).records
        self.assertEqual(self.worked(records), [(2, Outcome.COMPLETED, ()), (1, Outcome.COMPLETED, ())])
        self.assertEqual((tree(self.dst), tree(self.vol_e / "Backup")), (tree(self.src), tree(self.src)))

    def test_another_jobs_run_on_its_other_drive_works_while_it_works_on_one(self):
        write(self.src, "video.bin", os.urandom(16 * MiB))
        write(self.vol_f / "Apart", "raw.bin", os.urandom(4 * MiB))
        work = self.start(self.job, first_backup=True, bandwidth_limit="2M")
        self.of(self.job, lambda st: st.get("engine_pid") and st.get("pair_index") == 1)
        apart = self.start(self.apart, first_backup=True, bandwidth_limit="2M")

        def together():
            live = {r.status.get("job_id"): r.status for r in observe_runs(self.layout) if r.alive}
            mine, other = live.get(self.job.job_id), live.get(self.apart.job_id)
            if not (mine and other and mine.get("admitted") and mine.get("pair_index") == 1 and other.get("admitted")):
                return None
            return mine

        working = wait_for(together, timeout=60)
        self.assertIsNotNone(working, "Apart waited for the drive of a destination Work had yet to reach")
        claim = Claim.from_document(working["claim"])
        self.assertEqual([d.drive for d in claim.drives], [self.s.drive, self.d.drive])
        self.assertEqual(claim.writes, (endpoint(self.d, "Backup"), endpoint(self.e, "Backup")))
        self.assertEqual(self.only(self.finish(*apart)).outcome, Outcome.COMPLETED)
        records = self.finish(*work).records
        self.assertEqual(self.worked(records), [(1, Outcome.COMPLETED, ()), (2, Outcome.COMPLETED, ())])
        self.assertEqual((self.vol_e / "Backup" / "video.bin").read_bytes(), (self.src / "video.bin").read_bytes())

    def test_a_run_of_its_job_moved_to_the_front_waits_for_one_between_two_of_its_destinations(self):
        write(self.src, "a.txt", "a")
        holder = self.holding(self.e)
        first = self.start(self.job, first_backup=True)
        between = self.between(self.job)
        self.assertEqual(between["finished"], [[1, Outcome.COMPLETED.value]])
        second = self.start(self.job, destinations=(1,))
        behind = self.of(self.job, lambda st: st.get("run_id") != between["run_id"] and st.get("waiting_for"))
        run_next(self.layout, behind["run_id"])
        moved = self.of(self.job, lambda st: st.get("run_id") == behind["run_id"] and st.get("place")
                        and st.get("queued") < between["queued"])
        self.assertEqual((WaitedFor.from_status(moved), moved["place"]),
                         (WaitedFor(between["run_id"], "run", "Work", waiting=True), 1))
        holder.close()
        done = self.finish(*first).records
        after = self.only(self.finish(*second))
        self.assertEqual(self.worked(done), [(1, Outcome.COMPLETED, ()), (2, Outcome.COMPLETED, ())])
        self.assertEqual(after.outcome, Outcome.COMPLETED)
        self.assertGreaterEqual(after.started, done[-1].ended)

    def test_a_cancel_while_it_waits_between_two_destinations_records_the_rest_cancelled(self):
        write(self.src, "a.txt", "a")
        self.holding(self.e)
        work = self.start(self.job, first_backup=True)
        between = self.between(self.job)
        request(self.layout, between["run_id"], cancel=CancelMode.GRACEFUL)
        records = self.finish(*work).records
        self.assertEqual(self.worked(records), [(1, Outcome.COMPLETED, ()), (2, Outcome.CANCELLED, ("cancelled",))])

    def test_it_holds_nothing_from_the_moment_it_asks_again_and_withdraws_its_claim_when_it_stops(self):
        write(self.src, "a.txt", "a")
        self.holding(self.e)
        asked, recorded = [], []

        def asking(board, claim, **options):
            asked.append(board.status.admitted)
            return admission.admit(board, claim, **options)

        def recording(run, index, outcome, **fields):
            recorded.append((index, run.status.claim, run.status.admitted))
            return original(run, index, outcome, **fields)

        original = runner._Run.record
        with mock.patch.object(runner, "admit", asking), mock.patch.object(runner._Run, "record", recording):
            work = self.start(self.job, first_backup=True)
            between = self.between(self.job)
            request(self.layout, between["run_id"], cancel=CancelMode.GRACEFUL)
            self.finish(*work)
        self.assertFalse(any(asked), "it asks holding nothing, the first time and between two destinations")
        self.assertGreater(len(asked), 1)
        self.assertIsNotNone(recorded[0][1], "destination 1 is recorded under its turn")
        self.assertEqual(recorded[1:], [(2, None, False)], "the cancelled one, with its claim withdrawn")


@needs_engine
@unittest.skipUnless(WINDOWS, "this machine's real volume source")
class OneRealDiskTest(TempDirTest):
    """Two jobs on temporary folders of the system drive, through this machine's real volume
    source (read-only): one disk, so with turns on every drive chosen the second waits for the
    first, naming the drive by its letter. Under the default choice the outcome would hang on
    the kind the system drive reports, which the volume tests bind apart."""

    def test_two_jobs_on_one_disk_run_one_after_the_other(self):
        source = default_volume_source()
        volumes = source.scan().volumes
        for name in ("A", "B"):
            write(self.tmp / name, f"{name}.bin", os.urandom(8 * MiB if name == "A" else 1024))
        jobs = [new_job(name, endpoint_from_path(self.tmp / name, volumes),
                        [endpoint_from_path(self.tmp / f"Backup{name}", volumes)]) for name in ("A", "B")]
        store = ConfigStore(self.tmp / "Config" / "mirrorhold.json")
        store.save(StoreContents(tuple(jobs), Preferences(activities=Activities(DriveTurns.ONE_AT_A_TIME))))
        layout = runtime_layout(store.path)
        boxes = [{}, {}]

        def run(job, box, **options):
            try:
                box["result"] = run_job(store, job.job_id, RunOptions(first_backup=True, **options),
                                        volume_source=source, sync_roots=())
            except BaseException as exc:  # handed to the test thread below
                box["error"] = exc

        def live(predicate):
            return next((r.status for r in observe_runs(layout) if r.alive and predicate(r.status)), None)

        first = threading.Thread(target=run, args=(jobs[0], boxes[0]), kwargs={"bandwidth_limit": "2M"}, daemon=True)
        first.start()
        working = wait_for(lambda: live(lambda st: st.get("job_id") == jobs[0].job_id and st.get("engine_pid")),
                           timeout=60)
        self.assertIsNotNone(working, "the first run never copied")
        second = threading.Thread(target=run, args=(jobs[1], boxes[1]), daemon=True)
        second.start()
        waiting = wait_for(lambda: live(lambda st: st.get("job_id") == jobs[1].job_id
                                        and (st.get("waiting_for") or {}).get("run_id") == working["run_id"]),
                           timeout=60)
        self.assertIsNotNone(waiting, "the second run never waited for the first")
        drive = find_by_mount(volumes, str(self.tmp))[0].drive
        self.assertEqual(WaitedFor.from_status(waiting).drive, drive_name(volumes, drive))
        self.assertRegex(WaitedFor.from_status(waiting).drive, r"^(drive [A-Z]:|the drive of .+)$")
        for thread in (first, second):
            thread.join(180)
            self.assertFalse(thread.is_alive(), "a run did not end")
        for box in boxes:
            self.assertNotIn("error", box)
        done, after = (box["result"].records[0] for box in boxes)
        self.assertEqual((done.outcome, after.outcome), (Outcome.COMPLETED, Outcome.COMPLETED))
        self.assertGreaterEqual(after.started, done.ended)


@unittest.skipUnless(WINDOWS, "Windows names")
class StandInNamesTest(RunCase):
    def setUp(self):
        super().setUp()
        self.src = self.vol_s / "\u3082\u3068\uff1a\u3057\u3083\u3057\u3093"
        self.dst = self.vol_d / "\u3072\u304b\u3048\uff1a\u3057\u3083\u3057\u3093"
        self.src.mkdir()
        source = endpoint(self.s, "\u3082\u3068\uff1a\u3057\u3083\u3057\u3093")
        destination = endpoint(self.d, "\u3072\u304b\u3048\uff1a\u3057\u3083\u3057\u3093")
        self.job = new_job("Photos", source, [destination], holds=self.holds)
        self.store.save(StoreContents((self.job,)))

    def test_names_and_roots_with_stand_ins_are_backed_up_under_their_own_names(self):
        self.seed({name: name for name in CARRIED_NAMES})
        self.assertEqual(os.listdir(self.vol_d), ["\u3072\u304b\u3048\uff1a\u3057\u3083\u3057\u3093"])
        write(self.src, "\u30e1\u30e2\uff1a\u30ce\u30fc\u30c8.jpg", "edited, and longer")
        record = self.only(self.run_now())
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertEqual(self.versions(), ["\u30e1\u30e2\uff1a\u30ce\u30fc\u30c8.jpg"])
        edited = (self.dst / "\u30e1\u30e2\uff1a\u30ce\u30fc\u30c8.jpg").read_text(encoding="utf-8")
        self.assertEqual(edited, "edited, and longer")


@unittest.skipUnless(WINDOWS, "Windows names")
class NamesLeftOutTest(RunCase):
    LEFT_OUT = ("trailing space.jpg ", "trailing period.jpg.", "\u201bquote.jpg", "Album \\in.jpg", "bad\udc80name.jpg")

    def setUp(self):
        super().setUp()
        self.addCleanup(shutil.rmtree, "\\\\?\\" + str(self.tmp), True)

    def test_names_a_run_cannot_keep_are_reported_and_never_written_under_another_name(self):
        write(self.src, "ok.jpg", "ok")
        for name in self.LEFT_OUT:
            write_verbatim(self.src, name, b"photo")
        os.mkdir("\\\\?\\" + str(self.src / "Empty "))
        record = self.confirm()
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertEqual(sorted(os.listdir("\\\\?\\" + str(self.dst))), [".mirrorhold", "ok.jpg"])
        expected = sorted(self.LEFT_OUT + ("Empty ",))
        self.assertEqual(sorted(p for p, _ in record.skipped), expected)
        self.assertTrue(all(why for _, why in record.skipped))
        self.assertEqual(sorted(record.not_backed_up), [(p, 1) for p in expected])
        again = self.only(self.run_now())
        self.assertEqual(again.outcome, Outcome.COMPLETED, again)
        self.assertEqual(sorted(again.repeatedly_unbacked), [(p, 2) for p in expected])


class IdenticalFilesTest(RunCase):
    def test_an_adoption_over_identical_files_records_them_and_leaves_nothing(self):
        names = [f"album{i % 3}\\IMG_{i:03d}.JPG" for i in range(30)]
        identical_tree(self.src, self.dst, names)
        write(self.src, "differs.jpg", b"\xff\xd8\xffnew")
        old = write(self.dst, "differs.jpg", b"\xff\xd8\xffold")
        os.utime(old, ns=(1_600_000_000_000_000_000,) * 2)
        write(self.src, "new.jpg", "new")
        plan = self.preview().pairs[0].assessment.plan
        self.assertEqual((len(plan.changed), plan.same_size_changed), (31, 31))
        record = self.confirm()
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertEqual((record.done["files_copied"], record.done["files_identical"]), (2, 30))
        self.assertEqual(record.done["bytes_identical"], sum(os.stat(self.src / n).st_size for n in names))
        self.assertEqual(record.left, dict.fromkeys(record.left, 0))
        self.assertEqual(record.skipped, ())
        self.assertEqual(self.versions(), ["differs.jpg"])
        for name in names:
            self.assertEqual(os.stat(self.dst / name).st_mtime_ns, os.stat(self.src / name).st_mtime_ns)
        again = self.only(self.run_now())
        self.assertEqual((again.outcome, sum(again.done.values())), (Outcome.COMPLETED, 0))

    def test_a_graceful_cancel_while_the_engine_compares_ends_promptly(self):
        # Enough files that the comparison outlasts the engine's own delay before it quits
        # (1.5 s) and the run's way to it, with seconds to spare should this side pause:
        # the engine compares about ten thousand a second (measured on the development machine).
        names = [f"d{i % 100}\\IMG_{i:05d}.JPG" for i in range(70000)]
        identical_tree(self.src, self.dst, names)
        ticket = self.preview().ticket
        thread, box = self.in_background(ticket_id=ticket.ticket_id)
        status = self.live(lambda st: st.get("comparing"), timeout=180)
        asked = time.monotonic()
        request(self.layout, status["run_id"], cancel=CancelMode.GRACEFUL)
        record = self.only(self.finish(thread, box))
        self.assertLess(time.monotonic() - asked, 15)
        self.assertEqual((record.outcome, record.reasons), (Outcome.CANCELLED, ("cancelled-graceful",)))
        self.assertLess(record.done["files_identical"], len(names))
        self.assertEqual((record.done["files_copied"], partials(self.dst)), (0, []))


@unittest.skipUnless(WINDOWS, "suspending a process")
class ControlBeforeTheCopyTest(RunCase):
    def test_a_pause_asked_while_waiting_holds_the_run_at_its_listing_and_a_cancel_ends_it(self):
        write(self.src, "a.txt", "a")
        other = live_activity(self.layout, self.job.job_id, job_name="Work", reads=[endpoint(self.s, "Work")],
                              writes=[endpoint(self.d, "Backup")])
        self.addCleanup(other.close)
        thread, box = self.in_background()
        status = self.live(lambda st: st.get("phase") == "waiting")
        request(self.layout, status["run_id"], pause=True)
        other.close()
        self.live(lambda st: st.get("phase") == Phase.LISTING.value and st.get("paused"))
        time.sleep(1.0)
        self.live(lambda st: st.get("phase") == Phase.LISTING.value and st.get("paused"), timeout=1)
        request(self.layout, status["run_id"], cancel=CancelMode.GRACEFUL)
        record = self.only(self.finish(thread, box))
        self.assertEqual((record.outcome, record.reasons), (Outcome.CANCELLED, ("cancelled",)))
        self.assertFalse(self.dst.exists())


@needs_engine
class ApplyStepTest(TempDirTest):
    """``run.apply.apply_pair`` on its own: the steps around the engine's copy."""

    def setUp(self):
        super().setUp()
        self.src, self.dst = self.tmp / "s", self.tmp / "d"
        for i in range(10):
            write(self.src, f"keep{i}.txt", "k")
            kept = write(self.dst, f"keep{i}.txt", "k")
            os.utime(kept, ns=(os.stat(self.src / f"keep{i}.txt").st_mtime_ns,) * 2)
        self.status = LiveStatus("a" * 32, os.getpid(), "j" * 32, "Job", "manual", "2026-10-09T10:00:00Z", pair_index=1)
        self.board = StatusBoard(RuntimeLayout(self.tmp / "state"), self.status)
        self.board.open()
        self.addCleanup(self.board.close)
        self.control = RunControl(self.status)
        self.pump = StatusPump(self.board, self.control)

    def plan(self):
        plan = build_plan(list_tree(self.src, Side.SOURCE, drive_root=False),
                          list_tree(self.dst, Side.DESTINATION, drive_root=False), trust_temporaries=True)
        decision = judge(plan, holds=HoldThresholds(count_floor=1000, percent=100), first_run=False,
                         destination=volume(2, letter="E"))
        self.assertTrue(decision.applies_removals)
        return plan, decision

    def apply(self, plan, decision, engine):
        return apply_pair(plan, decision, source_root=self.src, destination_root=self.dst,
                          batch=VersionsBatch(self.dst, datetime.now(timezone.utc)), engine=engine,
                          control=self.control, pump=self.pump, list_path=self.tmp / "state" / "list.files")

    def test_a_listed_file_the_engine_passes_over_is_recorded_as_skipped(self):
        write(self.src, "a.txt", "a")
        gone = write(self.src, "gone.txt", "g")
        plan, decision = self.plan()
        self.assertEqual(sorted(e.path for e in plan.new), ["a.txt", "gone.txt"])
        os.remove(gone)                                   # after planning: the engine finds no such file
        result = self.apply(plan, decision, open_engine())
        self.assertEqual((result.files_copied, result.engine_failure, result.cancelled), (1, None, None))
        self.assertEqual(result.skipped, [("gone.txt", PASSED_OVER)])

    def test_a_pause_and_a_cancel_are_honoured_while_changed_files_are_checked(self):
        for i in range(3):
            write(self.src, f"c{i}.txt", f"new {i}")
            write(self.dst, f"c{i}.txt", "old")
        plan, decision = self.plan()
        self.control.update(Wanted(paused=True))
        box = {}
        never_started = Engine(self.tmp / "none.exe", "v0")
        thread = threading.Thread(target=lambda: box.update(result=self.apply(plan, decision, never_started)),
                                  daemon=True)
        thread.start()
        self.assertTrue(wait_for(lambda: self.status.phase is Phase.CHECKING and self.status.paused))
        self.assertEqual((self.status.examined, self.status.to_examine), (0, 3))
        self.control.update(Wanted(paused=True, cancel=CancelMode.GRACEFUL))
        thread.join(30)
        result = box["result"]
        self.assertEqual((result.cancelled, result.files_copied, result.engine_failure), (CancelMode.GRACEFUL, 0, None))
        self.assertIsNone(self.status.engine_pid)
        self.assertEqual([(self.dst / f"c{i}.txt").read_text() for i in range(3)], ["old"] * 3)

    @unittest.skipUnless(WINDOWS, "Windows names")
    def test_a_tree_of_empty_folders_named_with_a_trailing_space_or_period_is_removed_not_moved(self):
        long = "\\\\?\\"
        self.addCleanup(shutil.rmtree, long + str(self.tmp), ignore_errors=True)
        for name in ("Old", "Older"):
            os.makedirs(long + str(self.dst / name / "Album " / "Dots."))
        plan, decision = self.plan()
        self.assertEqual(sorted(plan.deleted_dirs), ["Old", "Older"])
        result = self.apply(plan, decision, open_engine())
        self.assertEqual((result.moved_to_versions, result.versions_batch, result.errors), (0, None, []))
        self.assertEqual(sorted(p.name for p in self.dst.iterdir()), [f"keep{i}.txt" for i in range(10)])

    @unittest.skipUnless(WINDOWS, "Windows names")
    def test_a_folder_holding_a_name_a_run_cannot_keep_stays_with_that_file(self):
        self.addCleanup(shutil.rmtree, "\\\\?\\" + str(self.tmp), ignore_errors=True)
        write(self.dst, "Old\\a.txt", "a")
        write_verbatim(self.dst, "Old\\stray.jpg.", b"photo")
        plan, decision = self.plan()
        self.assertEqual(([e.path for e in plan.kept], plan.deleted_dirs), (["Old\\stray.jpg."], ()))
        result = self.apply(plan, decision, open_engine())
        self.assertEqual((result.moved_to_versions, result.errors), (1, []))
        self.assertEqual(os.listdir("\\\\?\\" + str(self.dst / "Old")), ["stray.jpg."])
        self.assertTrue((self.dst / result.versions_batch / "Old" / "a.txt").is_file())


class _CountingDrive(DriveStorage):
    """A drive's storage that counts the operations asked of it — on a remote each is at
    least one request to the service — and calls ``on_ask`` before each. An operation the
    storage makes of itself is counted once, as the one it serves."""

    asked = 0
    depth = 0
    on_ask = staticmethod(lambda: None)


def _counted(name):
    def operation(self, *args, **kwargs):
        if self.depth == 0:
            self.asked += 1
            self.on_ask()
        self.depth += 1
        try:
            return getattr(DriveStorage, name)(self, *args, **kwargs)
        finally:
            self.depth -= 1
    return operation


for _name in ("entry", "file_entry", "exists", "is_folder", "entries", "move", "make_folder", "make_management_folder",
              "remove_file", "remove_empty_tree", "delete_tree", "measure", "read_file", "write_file"):
    setattr(_CountingDrive, _name, _counted(_name))


class _SetAsideAndStopped:
    """A stand-in for the engine's transfer, stopped at once while it worked: it set aside
    the destination copies of ``moved`` into the batch, as the engine does before it copies
    a changed file, and replaced only ``copied`` of them. ``on_start``: the user's cancel,
    asked while it worked."""

    pid = os.getpid()
    suspended = False

    def __init__(self, source_root, destination_root, backup_dir, moved, copied, on_start):
        for relative in moved:
            kept = Path(backup_dir) / relative
            kept.parent.mkdir(parents=True, exist_ok=True)
            os.rename(Path(destination_root) / relative, kept)
        for relative in copied:
            shutil.copy2(Path(source_root) / relative, Path(destination_root) / relative)
        self._report = TransferReport(IMMEDIATE_STOP_EXIT, StopKind.IMMEDIATE, {r: 1 for r in copied}, tuple(moved))
        on_start()

    def poll(self):
        return IMMEDIATE_STOP_EXIT

    def stats(self):
        return None

    def stop_now(self):
        pass

    def report(self):
        return self._report


class StoppedCopyCleanupTest(TempDirTest):
    """After an engine ended partway — here a cancel at once — the previous copies it set
    aside and did not replace are moved back to their places, found from what it reports it
    moved: the destination is asked about those files alone, never about each changed file
    the engine did not reach, which on a remote is one request to the service apiece."""

    CHANGED = 300

    def setUp(self):
        super().setUp()
        self.src, self.dst = self.tmp / "s", self.tmp / "d"
        for i in range(self.CHANGED):
            relative = f"sub{i % 7}\\c{i}.txt"
            write(self.src, relative, f"new {i}")
            old = write(self.dst, relative, f"old {i}")
            os.utime(old, ns=(1_600_000_000_000_000_000,) * 2)
        self.status = LiveStatus("a" * 32, os.getpid(), "j" * 32, "Job", "manual", "2026-11-07T22:00:00Z", pair_index=1)
        self.board = StatusBoard(RuntimeLayout(self.tmp / "state"), self.status)
        self.board.open()
        self.addCleanup(self.board.close)
        self.control = RunControl(self.status)
        self.pump = StatusPump(self.board, self.control)

    def stop_at_once(self, moved, copied, *, before=lambda storage: None):
        plan = build_plan(list_tree(self.src, Side.SOURCE, drive_root=False),
                          list_tree(self.dst, Side.DESTINATION, drive_root=False), trust_temporaries=True)
        decision = judge(plan, holds=HoldThresholds(count_floor=1000, percent=100, share=None), first_run=False,
                         destination=volume(2, letter="E"))
        self.assertEqual(len(plan.changed), self.CHANGED)
        self.assertTrue(decision.applies_removals)
        storage = _CountingDrive(self.dst)
        batch = VersionsBatch(storage, datetime.now(timezone.utc))
        seen = []
        storage.on_ask = lambda: seen.append((self.status.phase, self.status.examined, self.status.to_examine))

        def transfer(engine, source_root, destination_root, files, **options):
            stopped = _SetAsideAndStopped(source_root, destination_root, options["backup_dir"], moved, copied,
                                          lambda: self.control.update(Wanted(cancel=CancelMode.IMMEDIATE)))
            before(storage)
            storage.asked = 0
            return stopped

        with mock.patch.object(apply, "Transfer", transfer):
            result = apply_pair(plan, decision, source_root=self.src, destination_root=storage, batch=batch,
                                engine=Engine(self.tmp / "none.exe", "v0"), control=self.control, pump=self.pump,
                                list_path=self.tmp / "state" / "list.files")
        return result, storage.asked, seen, batch

    def test_an_immediate_cancel_asks_the_destination_only_about_what_the_engine_set_aside(self):
        moved = [f"sub{i % 7}\\c{i}.txt" for i in (3, 40, 41, 150, 299, 7)]
        copied = moved[4:]
        result, asked, seen, batch = self.stop_at_once(moved, copied)
        self.assertEqual((result.cancelled, result.errors, result.restored, result.moved_to_versions),
                         (CancelMode.IMMEDIATE, [], 4, 2))
        self.assertLessEqual(asked, 3 * 4 + 2, "a look and a move for each of the four set aside, and the batch's "
                                               "own look; nothing for the 294 changed files the engine never reached")
        for i in range(self.CHANGED):
            relative = f"sub{i % 7}\\c{i}.txt"
            self.assertEqual((self.dst / relative).read_text(), f"new {i}" if relative in copied else f"old {i}")
        self.assertEqual(sorted(tree(self.dst / batch.folder)), sorted(copied))
        moving_back = [s[1:] for s in seen if s[0] is Phase.FINISHING and s[2]]
        self.assertEqual(moving_back, [(n, 4) for n in range(4) for _look_and_move in (0, 1)])
        self.assertEqual((self.status.phase, self.status.examined, self.status.to_examine), (Phase.COPYING, 0, 0),
                         "the step in progress before it is shown again")

    def test_a_copy_already_at_its_place_is_never_replaced_by_the_one_set_aside(self):
        moved = ["sub3\\c3.txt"]

        def landed_unreported(storage):
            write(self.dst, moved[0], "new 3")          # the copy finished, its line never logged

        result, _asked, _seen, batch = self.stop_at_once(moved, [], before=landed_unreported)
        self.assertEqual((result.restored, result.moved_to_versions, result.errors), (0, 1, []))
        self.assertEqual((self.dst / moved[0]).read_text(), "new 3")
        self.assertEqual((self.dst / batch.folder / moved[0]).read_text(), "old 3")

    def test_a_previous_copy_that_cannot_go_back_is_reported(self):
        moved = ["sub3\\c3.txt"]

        def folder_gone(storage):
            shutil.rmtree(self.dst / "sub3")

        result, _asked, _seen, batch = self.stop_at_once(moved, [], before=folder_gone)
        self.assertEqual((result.restored, result.moved_to_versions), (0, 1))
        self.assertEqual(len(result.errors), 1)
        self.assertTrue(result.errors[0].startswith("sub3\\c3.txt: its previous copy could not be moved back out of "
                                                    "versions"), result.errors)
        self.assertEqual((self.dst / batch.folder / moved[0]).read_text(), "old 3")


class _KeepingVersions(_CountingDrive):
    """A destination whose service keeps the earlier versions of every file moved there though
    the engine asks it to remove them, as OneDrive Personal does (the engine's documentation)."""

    def __init__(self, root):
        super().__init__(root)
        self.kept = VersionsKept()

    def move(self, old, new, **options):
        _CountingDrive.move(self, old, new, **options)
        self.kept = VersionsKept(self.kept.files + 1, "API not found")

    @property
    def versions_kept(self):
        return self.kept


class _ReplacedKeepingVersions:
    """A stand-in for the engine's transfer that replaced every changed file it was given,
    its previous copy moved into the batch, and said of each that the service kept its
    earlier versions."""

    pid = os.getpid()
    suspended = False

    def __init__(self, source_root, destination_root, backup_dir, files):
        for relative in files:
            kept = Path(backup_dir) / relative
            kept.parent.mkdir(parents=True, exist_ok=True)
            os.rename(Path(destination_root) / relative, kept)
            shutil.copy2(Path(source_root) / relative, Path(destination_root) / relative)
        self._report = TransferReport(0, StopKind.NONE, {r: 1 for r in files}, tuple(files),
                                      versions_kept=VersionsKept(len(files), "throttled"))

    def poll(self):
        return 0

    def stats(self):
        return None

    def report(self):
        return self._report


class VersionsKeptTest(TempDirTest):
    """Files a run moves or replaces on a service that keeps their earlier versions though
    asked to remove them: every rename, move and copy stands, and one of the pair's errors
    says how many files kept theirs and why, the outcome unchanged."""

    def test_the_pair_says_how_many_files_kept_their_versions_and_why(self):
        src, dst = self.tmp / "s", self.tmp / "d"
        moment = (1_600_000_000_000_000_000,) * 2
        os.utime(write(src, "renamed.txt", "aaa"), ns=moment)
        os.utime(write(dst, "before.txt", "aaa"), ns=moment)
        write(dst, "gone.txt", "bbbb")
        write(src, "changed.txt", "new copy")
        os.utime(write(dst, "changed.txt", "old"), ns=moment)
        status = LiveStatus("a" * 32, os.getpid(), "j" * 32, "Job", "manual", "2026-12-07T10:00:00Z", pair_index=1)
        board = StatusBoard(RuntimeLayout(self.tmp / "state"), status)
        board.open()
        self.addCleanup(board.close)
        control = RunControl(status)
        plan = build_plan(list_tree(src, Side.SOURCE, drive_root=False),
                          list_tree(dst, Side.DESTINATION, drive_root=False), trust_temporaries=True)
        decision = judge(plan, holds=HoldThresholds(count_floor=1000, percent=100, share=None), first_run=False,
                         destination=volume(2, letter="E"))
        self.assertEqual((len(plan.renames), len(plan.deleted), len(plan.changed)), (1, 1, 1))
        storage = _KeepingVersions(dst)
        batch = VersionsBatch(storage, datetime.now(timezone.utc))

        def transfer(engine, source_root, destination_root, files, **options):
            return _ReplacedKeepingVersions(source_root, destination_root, options["backup_dir"], files)

        with mock.patch.object(apply, "Transfer", transfer):
            result = apply_pair(plan, decision, source_root=src, destination_root=storage, batch=batch,
                                engine=Engine(self.tmp / "none.exe", "v0"), control=control,
                                pump=StatusPump(board, control), list_path=self.tmp / "state" / "list.files")
        self.assertEqual((result.renamed, result.moved_to_versions, result.files_copied), (1, 2, 1))
        self.assertIsNone(result.engine_failure)
        self.assertEqual(result.versions_kept, VersionsKept(3, "API not found"))
        self.assertEqual(result.errors, ["the service would not remove the earlier versions it keeps of 3 files the "
                                         "run moved or gave a time, which stay counted against its storage: "
                                         "API not found"])
        self.assertEqual((dst / "renamed.txt").read_text(), "aaa")
        self.assertEqual((dst / "changed.txt").read_text(), "new copy")
        self.assertEqual(sorted(tree(dst / batch.folder)), ["changed.txt", "gone.txt"])

    def test_a_drive_says_nothing_of_versions(self):
        self.assertEqual(DriveStorage(self.tmp).versions_kept, VersionsKept())


class _Engine:
    """A stand-in for a running engine: its figures as the test sets them, a pause, and the
    stop the bound asks for."""

    def __init__(self):
        self.figures = TransferStats(0, 0, 0, 0, 0.0, None)
        self.suspended = False
        self.stopped = False

    def poll(self):
        return 0 if self.stopped else None

    def stats(self):
        return None if self.suspended else self.figures

    def stop_now(self):
        self.stopped = True


class _Still:
    """A run control nobody asks anything of."""

    wanted = Wanted()

    def wait_change(self, timeout):
        pass


class StallBoundTest(unittest.TestCase):
    """The bound on an engine making no progress (``run.apply.STALL_LIMIT``): any change of
    its figures is progress, a pause and the computer asleep are not counted, figures that
    cannot be read are no progress, and under a cancel asked for the pair stays cancelled. A
    clock the test moves stands in for time."""

    def follow(self, engine, step, *, control=None, result=None, tick=60.0):
        """Follow ``engine`` while ``step(now)`` changes it at each turn of the loop, the clock
        moving ``tick(now)`` seconds a turn (a number: the same each turn); the minutes it went
        for and why it was ended (None: it ended by itself, or a cancel stands)."""
        now = [0.0]

        def clock():
            now[0] += tick(now[0]) if callable(tick) else tick
            step(now[0])
            if now[0] > 6 * 3600:
                engine.stopped = True
            return now[0]

        why = apply._follow(engine, control or _Still(),
                            LiveStatus("a" * 32, os.getpid(), "j" * 32, "Job", "manual", "2026-10-21T10:00:00Z"),
                            result or apply.ApplyResult(), clock=clock)
        return now[0] / 60, why

    def test_an_engine_with_no_progress_for_thirty_minutes_is_ended_saying_why(self):
        engine = _Engine()
        minutes, why = self.follow(engine, lambda now: None)
        self.assertTrue(engine.stopped)
        self.assertEqual(why, "the engine made no progress for 30 minutes (no byte copied, no file checked) and was "
                              "ended; the next run tries again")
        self.assertLessEqual(minutes, 32)

    def test_each_figure_that_moves_is_progress(self):
        for figure in ("bytes", "transfers", "checks", "errors", "identical", "io_bytes"):
            engine = _Engine()

            def step(now, engine=engine, figure=figure):
                if now <= 3 * 3600:
                    engine.figures = replace(engine.figures, **{figure: int(now // 1200)})

            minutes, why = self.follow(engine, step)
            self.assertGreaterEqual(minutes, 3 * 60 + 30, figure)
            self.assertIsNotNone(why, figure)

    def test_a_pause_is_not_counted_and_figures_that_cannot_be_read_are_no_progress(self):
        paused = _Engine()
        minutes, why = self.follow(paused, lambda now: setattr(paused, "suspended", now < 2 * 3600))
        self.assertGreaterEqual(minutes, 2 * 60 + 30)
        self.assertIsNotNone(why)
        unreadable = _Engine()
        unreadable.stats = lambda: None
        minutes, why = self.follow(unreadable, lambda now: None)
        self.assertLessEqual(minutes, 32)
        self.assertIsNotNone(why)

    def test_an_engine_that_could_not_be_resumed_stays_shown_as_paused(self):
        engine, result = _Engine(), apply.ApplyResult()
        status = LiveStatus("a" * 32, os.getpid(), "j" * 32, "Job", "manual", "2026-10-21T10:00:00Z")
        control = _Still()
        control.wanted = Wanted(paused=True)
        control.pause_wanted = lambda: control.wanted.paused

        def refuse():
            raise EngineError("refused")

        engine.suspend, engine.resume = lambda: setattr(engine, "suspended", True), refuse
        turns = iter(range(100))

        def clock():
            turn = next(turns)
            if turn == 2:
                control.wanted = Wanted()
            engine.stopped = turn == 4
            return float(turn)

        apply._follow(engine, control, status, result, clock=clock)
        self.assertTrue(status.paused)
        self.assertEqual(result.errors, ["the engine could not be resumed: refused"])

    def test_time_the_computer_slept_is_not_counted(self):
        engine = _Engine()
        minutes, why = self.follow(engine, lambda now: None, tick=lambda now: 3 * 3600 if now == 600 else 60)
        self.assertGreaterEqual(minutes, 3 * 60 + 30, "ten minutes before the sleep, the rest after it")
        self.assertLessEqual(minutes, 3 * 60 + 32)
        self.assertIsNotNone(why)

    def test_under_a_cancel_asked_for_the_engine_is_ended_and_the_pair_stays_cancelled(self):
        engine, result = _Engine(), apply.ApplyResult()

        class Cancelling(_Still):
            wanted = Wanted(cancel=CancelMode.GRACEFUL)

        engine.stop_gracefully = lambda: None
        engine.figures = replace(engine.figures, in_flight=(("big.bin", 10, 5),))
        minutes, why = self.follow(engine, lambda now: None, control=Cancelling(), result=result)
        self.assertTrue(engine.stopped)
        self.assertIsNone(why)
        self.assertLessEqual(minutes, 32)
        self.assertEqual(len(result.errors), 1)
        self.assertTrue(result.errors[0].startswith("the engine made no progress for 30 minutes"), result.errors)


# --- the live path ------------------------------------------------------------------------

@needs_engine
@unittest.skipUnless(WINDOWS, "job objects")
class EngineLifetimeTest(TempDirTest):
    def test_an_engine_never_outlives_the_core_process_that_started_it(self):
        src, dst = self.tmp / "src", self.tmp / "dst"
        write(src, "video.bin", os.urandom(8 * MiB))
        script = textwrap.dedent(f"""
            import sys, time
            sys.path.insert(0, {str(PROJECT)!r})
            from pathlib import Path
            from mirrorhold.engine.rclone import Transfer, open_engine
            tmp = Path({str(self.tmp)!r})
            Transfer(open_engine(), tmp / "src", tmp / "dst", ["video.bin"], backup_dir=tmp / "dst" / "v",
                     list_path=tmp / "list.txt", bandwidth_limit="2M")
            time.sleep(120)
        """)
        core = subprocess.Popen([sys.executable, "-c", script], creationflags=FLAGS)
        try:
            self.assertIsNotNone(wait_for(lambda: growing_partial(dst), timeout=60))
        finally:
            core.kill()
            core.wait(timeout=30)
        time.sleep(6)            # the copy needs about four seconds at this rate; an orphan would finish it
        self.assertFalse((dst / "video.bin").exists())


@needs_engine
@unittest.skipUnless(WINDOWS, "the production volume source is Windows-only")
class CommandLineTest(TempDirTest):
    """The production entry point, the real volume source and the records of the folders
    cloud clients synchronise (all read only), a store in a temporary folder."""

    def cli(self, *args):
        result = subprocess.run([sys.executable, "-m", "mirrorhold", "--store", str(self.store), *args],
                                cwd=PROJECT, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                creationflags=FLAGS, timeout=300)
        return result.returncode, result.stdout + result.stderr

    def test_add_run_preview_confirm_history_and_status(self):
        self.store = self.tmp / "Config" / "mirrorhold.json"
        write(self.tmp / "src", "a.txt", "a")
        write(self.tmp / "src", "sub/b.txt", "b")
        code, out = self.cli("add", "Live", "--source", str(self.tmp / "src"), "--dest", str(self.tmp / "dst"))
        self.assertEqual(code, 0, out)
        code, out = self.cli("run", "Live")
        self.assertEqual(code, 5, out)
        self.assertIn("first-run", out)
        self.assertFalse((self.tmp / "dst").exists())
        code, out = self.cli("preview", "Live")
        self.assertEqual(code, 0, out)
        self.assertIn("first run onto an empty destination", out)
        ticket = re.search(r"^ticket (\w+)$", out, re.M).group(1)
        code, out = self.cli("run", "Live", "--confirm", ticket)
        self.assertEqual(code, 0, out)
        self.assertEqual(tree(self.tmp / "dst"), ["a.txt", "sub\\b.txt"])
        code, out = self.cli("history", "Live")
        self.assertEqual((code, len(out.strip().splitlines())), (0, 2), out)
        self.assertEqual(self.cli("status"), (0, "no run in progress\n"))
        self.assertEqual(self.cli("pause")[0], 1)

    def test_an_unattended_run_confirms_nothing(self):
        self.store = self.tmp / "Config" / "mirrorhold.json"
        write(self.tmp / "src", "a.txt", "a")
        self.assertEqual(self.cli("add", "Live", "--source", str(self.tmp / "src"), "--dest",
                                  str(self.tmp / "dst"))[0], 0)
        code, out = self.cli("run", "Live", "--unattended", "--confirm", "abc")
        self.assertEqual(code, 1, out)
        code, out = self.cli("run", "Live", "--unattended")
        self.assertEqual((code, out), (5, ""))


class LaunchArgumentsTest(unittest.TestCase):
    def test_the_run_command_a_caller_starts(self):
        store = Path("X:\\state\\store.json")
        self.assertEqual(run_arguments(store, "j" * 32),
                         ["-m", "mirrorhold", "--store", str(store), "run", "j" * 32])
        self.assertEqual(run_arguments(store, "j", ticket_id="t1")[-2:], ["--confirm", "t1"])
        self.assertEqual(run_arguments(store, "j", unattended=True)[-1], "--unattended")
        self.assertEqual(EXIT_STARTED_NORMALLY, (0, 5, 6, 7))

    def test_a_first_backups_go_ahead_rides_on_the_run_command(self):
        store = Path("X:\\state\\store.json")
        self.assertEqual(run_arguments(store, "j", first_backup=True)[-1], "--first-backup")
        self.assertNotIn("--first-backup", run_arguments(store, "j"))

    def test_a_run_of_some_destinations_names_them_by_marker(self):
        store = Path("X:\\state\\store.json")
        first, second = "a" * 32, "b" * 32
        self.assertEqual(run_arguments(store, "j", destinations=(first, second), first_backup=True)[-5:],
                         ["--marker", first, "--marker", second, "--first-backup"])
        self.assertNotIn("--marker", run_arguments(store, "j"))
        self.assertNotIn("--dest", run_arguments(store, "j", destinations=(first,)))


@needs_engine
@unittest.skipUnless(WINDOWS, "the production volume source is Windows-only")
class LaunchTest(TempDirTest):
    """``run.launch``: a run started as a core process of its own outlives the process
    that started it — closing the GUI stops no run."""

    def test_a_launched_run_outlives_its_starter_and_leaves_its_record(self):
        store = ConfigStore(self.tmp / "state" / "store.json")
        write(self.tmp / "src", "a.txt", "a")
        volumes = default_volume_source().scan().volumes
        job = new_job("Live", endpoint_from_path(str(self.tmp / "src"), volumes),
                      [endpoint_from_path(str(self.tmp / "dst"), volumes)])
        store.save(StoreContents((job,)))
        script = textwrap.dedent(f"""
            import sys
            sys.path.insert(0, {str(PROJECT)!r})
            from mirrorhold.run.launch import start_run
            start_run({str(store.path)!r}, {job.job_id!r})
        """)
        starter = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, creationflags=FLAGS,
                                 timeout=60)
        self.assertEqual(starter.returncode, 0, starter.stderr)
        layout = runtime_layout(store.path)
        records = wait_for(lambda: read_records(layout, job.job_id), timeout=120)
        self.assertEqual([(r.outcome, r.reasons) for r in records or ()], [(Outcome.HELD, ("first-run",))])
        logs = list(layout.launches_dir.glob("*.log"))
        self.assertEqual(len(logs), 1)
        self.assertTrue(wait_for(lambda: not observe_runs(layout), timeout=30))
        self.assertEqual(logs[0].read_text(encoding="utf-8"), "")


if __name__ == "__main__":
    unittest.main()
