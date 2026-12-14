"""Runs and previews onto a remote destination, end to end on the pinned engine.

Remotes are the engine's own S3, WebDAV and SFTP servers on the loopback address, a local
folder named as a remote and an encrypted remote over another, named in a throwaway
configuration whose secrets are invented (``test_engine_contract.Loopback``); a remote
whose server does not run and an encrypted configuration of the test's own complete the
set. Nothing reaches the internet and the user's configuration is never named: every run
names a store in the test's folder, whose preferences name the throwaway file.

Covered: a first backup and the next run on every backend, nothing planned again (each
backend's times kept within its precision); renames, removals and replacements moving
into the versions batch on the remote; a held run and its confirmation; the command
line's words; an unreachable remote waiting, a locked configuration refused with its
reason and unlocked by the user's command; a name the remote cannot keep failing alone;
names the remote holds that the plan cannot tell apart; a remote that stops answering mid
run, or as its marker, its record of what to leave or its changed files' leading bytes are
read, told from a file it will not serve while it answers; a run and a preview of a remote
whose space cannot be asked; the engine's leftovers; the version cleanup and what a service may keep of it; what
reappeared after a move into versions; a shared destination; a scheduled run; an upload
outlasting the bound on an engine making no progress; a run asking a request left
unanswered again as an unattended activity does, its waiting ended by a cancel, and a
preview once more; a listing, renames and moves into versions keeping several requests in
flight, a cancel ending a listing and a chain of renames ending as one request at a time does;
and that no file the runs write holds a secret of the configuration. Without the engine: the
items of a step made several at once, a cancel and a failure ending them once those begun have
ended; which
destinations an arrival runs, the gate on a destination whose free space is unknown, what a
record says the service may keep, and the run's notice for a remote."""
import io
import json
import os
import re
import shutil
import socket
import sys
import threading
import time
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from support import GIB, endpoint, remove_temporary_folder, temporary_folder, volume
from test_engine_contract import BACKENDS, ENGINE, Loopback, MiB, needs_engine, wait_for

from mirrorhold.automation.arrival import arrival_selection, destination_key, source_key
from mirrorhold.automation.automatic import run_scheduled
from mirrorhold.cli import EXIT_OK, main
from mirrorhold.endpoints.endpoint import RemoteEndpoint
from mirrorhold.endpoints.volumes import FixedVolumeSource
from mirrorhold.engine.rclone import PARALLEL_REQUESTS, Configuration, RemoteRoot, open_engine, run_engine
from mirrorhold.engine.remote import ASK_ONCE_MORE, UNATTENDED_WAITS, RemoteEntry, RemoteFeatures, RemoteSession
from mirrorhold.jobs.model import (HoldThresholds, Notifications, Preferences, RemoteSettings, Triggers, Unlock,
                                   VersionCleanup, new_job)
from mirrorhold.jobs.store import ConfigStore, StoreContents
from mirrorhold.locations import runtime_layout
from mirrorhold.notifications.message import notice_for
from mirrorhold.planning.listing import Entry, Side, TreeListing
from mirrorhold.planning.plan import Rename, build_plan
from mirrorhold.contract_errors import ContractError
from mirrorhold.engine.remote import RemoteError, Space as ServiceSpace
from mirrorhold.maintenance.cleanup import CleanupReport, ExpiredBatch
from mirrorhold.records.record import (DONE_KEYS, LEFT_KEYS, PLANNED_KEYS, RECORD_SCHEMA, Outcome, RunRecord,
                                       VersionsCleaned, read_records, write_record)
from mirrorhold.records.admission import CONFIGURATION, Claim, WaitedFor
from mirrorhold.records.status import CancelMode, LiveStatus, Phase, StatusBoard, observe_runs
from mirrorhold.remotes.reach import reach
from mirrorhold.run import apply
from mirrorhold.run.control import RunControl
from mirrorhold.run.gate import Space, Stop, Verdict, judge
from mirrorhold.endpoints.shared import SHARED_RELATIVE
from mirrorhold.run.confirmation import Content
from mirrorhold.run.runner import RunOptions, _remote_space, preview_job, run_job, ticket_for
from mirrorhold.storage.destination import StorageError
from mirrorhold.storage.remote import RemoteStorage

MANAGEMENT = ".mirrorhold"


def closed_port() -> int:
    """A loopback port nothing listens on."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def write(root: Path, relative: str, data: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data, encoding="utf-8")
    return path


def unanswered_at(relative: str, original):
    """``original``, a storage's operation, failing as an engine that stopped answering for the
    file at ``relative`` alone."""
    def call(storage, at, *args, **options):
        if at == relative:
            raise StorageError("the sync engine did not answer: invented")
        return original(storage, at, *args, **options)
    return call


def spied_reach(target: str):
    """A patch of ``reach`` where ``target`` names it, and the list of the ``asking`` each
    session it opens was given, ``ASK_ONCE_MORE`` where none was."""
    seen = []

    def spy(*args, **options):
        seen.append(options.get("asking", ASK_ONCE_MORE))
        return reach(*args, **options)

    return mock.patch(target, spy), seen


@needs_engine
class RemoteRunCase(unittest.TestCase):
    """One set of loopback servers for the class; each test makes its source volume, its
    store and its remote folders of its own."""

    @classmethod
    def setUpClass(cls):
        cls.tmp, cls.lock = temporary_folder()
        try:
            cls.loopback = Loopback(cls.tmp / "loopback")
            cls.session = RemoteSession(open_engine(), cls.loopback.configuration)
        except BaseException:
            remove_temporary_folder(cls.tmp, cls.lock)
            raise

    @classmethod
    def tearDownClass(cls):
        cls.session.close()
        cls.loopback.close()
        remove_temporary_folder(cls.tmp, cls.lock)

    def setUp(self):
        self.case = uuid.uuid4().hex[:8]
        self.base = self.tmp / "cases" / self.case
        self.vol_s = self.base / "volS"
        self.vol_s.mkdir(parents=True)
        self.s = volume(1, mounts=(str(self.vol_s) + "\\",), label="S")
        self.volumes = FixedVolumeSource((self.s,))
        self.store = ConfigStore(self.base / "Config" / "mirrorhold.json")
        self.layout = runtime_layout(self.store.path)
        self.settings = RemoteSettings(str(self.loopback.path))

    # --- set-up -----------------------------------------------------------------

    def job_onto(self, backend: str, folder: str = "Work", **settings):
        """A job backing up the source folder ``folder`` onto a folder of its own on
        ``backend``'s remote, saved alone in the store; the job and the remote folder."""
        (self.vol_s / folder).mkdir(exist_ok=True)
        root = self.loopback.root_of(backend, f"{self.case}-{folder}")
        settings.setdefault("holds", HoldThresholds(count_floor=3, percent=5))
        job = new_job(folder, endpoint(self.s, folder), [RemoteEndpoint(root.remote, root.folder)], **settings)
        self.save(job)
        return job, root

    def save(self, *jobs, settings=None):
        self.store.save(StoreContents(tuple(jobs), Preferences(remotes=settings or self.settings)))

    def run_now(self, job, **options):
        return run_job(self.store, job.job_id, RunOptions(**options), volume_source=self.volumes, sync_roots=())

    def only(self, result):
        self.assertEqual(len(result.records), 1, result.records)
        return result.records[0]

    def preview(self, job):
        return preview_job(self.store, job.job_id, volume_source=self.volumes, sync_roots=())

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        code = main(["--store", str(self.store.path), *args], volume_source=self.volumes, sync_roots=(), out=out,
                    err=err)
        return code, out.getvalue(), err.getvalue()

    # --- the remote as it is --------------------------------------------------------

    def files(self, root: RemoteRoot, below: str = ""):
        """The remote folder's files outside the management folder (or below ``below``):
        each relative path to its size."""
        found = self.session.list_tree(root, below) or ()
        prefix = f"{below}\\" if below else ""
        return {e.path[len(prefix):]: e.size for e in found if not e.is_dir
                and (below or not e.path.casefold().startswith(MANAGEMENT))}

    def managed(self, root: RemoteRoot, relative: str) -> bool:
        return self.session.stat(root, f"{MANAGEMENT}\\{relative}") is not None

    def seed(self, job, files):
        src = self.vol_s / job.name
        for relative, data in files.items():
            write(src, relative, data)
        record = self.only(self.run_now(job, first_backup=True))
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        return record

    def assert_unattended(self, asking):
        """``asking`` is an unattended activity's: its waits, and its waiting ended once the
        activity's control holds a cancel."""
        self.assertEqual(asking.waits, UNATTENDED_WAITS)
        self.assertFalse(asking.give_up())
        with mock.patch.object(RunControl, "cancel", new_callable=mock.PropertyMock,
                               return_value=CancelMode.GRACEFUL):
            self.assertTrue(asking.give_up())


class AskingAgainTest(RemoteRunCase):
    def test_a_run_asks_again_unattended_and_a_preview_once_more(self):
        job, _ = self.job_onto("local", "Wask")
        write(self.vol_s / "Wask", "a.txt", "a")
        patched, seen = spied_reach("mirrorhold.run.runner.reach")
        with patched:
            self.assertEqual(self.only(self.run_now(job, first_backup=True)).outcome, Outcome.COMPLETED)
            self.assertEqual(len(seen), 1, seen)
            self.assert_unattended(seen[0])
            self.preview(job)
        self.assertEqual(len(seen), 2, seen)
        self.assertEqual(seen[1], ASK_ONCE_MORE)


class FirstAndNextRunTest(RemoteRunCase):
    def test_a_first_backup_and_the_next_run_on_every_backend(self):
        """MEASURED: on every backend a first backup copies the source, writes the marker,
        the job's definition and the record on the remote, and the next run finds every file
        unchanged — each service keeps the times it was given within its own precision."""
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                job, root = self.job_onto(backend, f"W{backend}")
                record = self.seed(job, {"a.txt": "a", "sub\\b.txt": "bb", "c d.txt": "ccc"})
                self.assertEqual(record.done["files_copied"], 3)
                self.assertEqual(self.files(root), {"a.txt": 1, "sub\\b.txt": 2, "c d.txt": 3})
                for relative in ("marker.json", "job.json", f"runs\\{record.file_name()}"):
                    self.assertTrue(self.managed(root, relative), relative)
                pair = self.preview(job).pairs[0].assessment
                self.assertTrue(pair.plan.nothing_to_do, pair.plan)
                self.assertEqual(pair.plan.unchanged, 3)
                again = self.only(self.run_now(job))
                self.assertEqual((again.outcome, again.done["files_copied"], again.done["files_identical"]),
                                 (Outcome.COMPLETED, 0, 0))

    def test_renames_removals_and_replacements_move_within_the_remote(self):
        """MEASURED: a file moved at the source is moved on the remote, not copied again; a
        file deleted at the source and one replaced move into the run's versions batch on the
        remote, S3's by a copy and a delete on the service."""
        for backend in ("s3", "webdav", "crypt"):
            with self.subTest(backend=backend):
                job, root = self.job_onto(backend, f"R{backend}", holds=HoldThresholds(count_floor=3, percent=5,
                                                                                       share=None))
                self.seed(job, {"a.txt": "a", "sub\\b.txt": "bb", "c d.txt": "ccc"})
                src = self.vol_s / job.name
                write(src, "a.txt", "aaaa")
                (src / "moved").mkdir()
                os.replace(src / "sub" / "b.txt", src / "moved" / "b.txt")
                (src / "c d.txt").unlink()
                record = self.only(self.run_now(job))
                self.assertEqual(record.outcome, Outcome.COMPLETED, record)
                self.assertEqual((record.done["renamed"], record.done["files_copied"],
                                  record.done["moved_to_versions"]), (1, 1, 2))
                self.assertEqual(self.files(root), {"a.txt": 4, "moved\\b.txt": 2})
                self.assertEqual(self.files(root, record.versions_batch.replace("/", "\\")),
                                 {"a.txt": 1, "c d.txt": 3})

    def test_a_drive_destination_beside_a_remote_one_is_backed_up_as_before(self):
        vol_d = self.base / "volD"
        vol_d.mkdir()
        d = volume(2, mounts=(str(vol_d) + "\\",), label="D")
        self.volumes = FixedVolumeSource((self.s, d))
        (self.vol_s / "Work").mkdir()
        write(self.vol_s / "Work", "a.txt", "a")
        root = self.loopback.root_of("local", f"{self.case}-both")
        job = new_job("Work", endpoint(self.s, "Work"), [endpoint(d, "Backup"), RemoteEndpoint(root.remote, root.folder)])
        self.save(job)
        records = self.run_now(job, first_backup=True).records
        self.assertEqual([r.outcome for r in records], [Outcome.COMPLETED, Outcome.COMPLETED], records)
        self.assertEqual(sorted(p.name for p in (vol_d / "Backup").iterdir()), [MANAGEMENT, "a.txt"])
        self.assertEqual(self.files(root), {"a.txt": 1})


class RemoteTurnTest(RemoteRunCase):
    """A run reaches the remotes only while it works on a remote destination (the maintainer's
    decision of 2026-11-10): while another activity reaches one, the run backs up its drive
    destination first and waits for the configuration's turn for its remote one, which it then
    reaches through a session of its own."""

    def test_a_remote_destination_waits_for_the_configuration_while_the_drive_one_is_backed_up(self):
        vol_d = self.base / "volD"
        vol_d.mkdir()
        d = volume(2, mounts=(str(vol_d) + "\\",), label="D")
        self.volumes = FixedVolumeSource((self.s, d))
        write(self.vol_s / "Work", "a.txt", "a")
        root = self.loopback.root_of("local", f"{self.case}-turn")
        job = new_job("Work", endpoint(self.s, "Work"), [RemoteEndpoint(root.remote, root.folder), endpoint(d, "Backup")])
        self.save(job)
        claim = Claim((endpoint(self.s, "Other"),), (RemoteEndpoint(root.remote, f"{root.folder}-other"),))
        other = StatusBoard(self.layout, LiveStatus(uuid.uuid4().hex, os.getpid(), "o" * 32, "Other", "manual",
                                                    "2026-11-10T10:00:00Z", admitted=True, claim=claim.to_document(),
                                                    phase=Phase.COPYING))
        other.open()
        self.addCleanup(other.close)
        box = {}

        def target():
            try:
                box["result"] = self.run_now(job, first_backup=True)
            except BaseException as exc:  # handed to the test thread below
                box["error"] = exc

        thread = threading.Thread(target=target, daemon=True)
        thread.start()

        def between():
            return next((r.status for r in observe_runs(self.layout) if r.alive and r.status.get("job_id") == job.job_id
                         and r.status.get("waiting_for") and r.status.get("finished")), None)

        waiting = wait_for(between, timeout=60)
        self.assertIsNotNone(waiting, "the run never waited for its remote destination's turn")
        self.assertEqual(waiting["finished"], [[2, Outcome.COMPLETED.value]])
        self.assertEqual(WaitedFor.from_status(waiting), WaitedFor(other.status.run_id, "run", "Other",
                                                                   drive=CONFIGURATION))
        other.close()
        thread.join(180)
        self.assertFalse(thread.is_alive(), "the run did not end")
        if "error" in box:
            raise box["error"]
        records = box["result"].records
        self.assertEqual([(r.destination_index, r.outcome) for r in records],
                         [(2, Outcome.COMPLETED), (1, Outcome.COMPLETED)], records)
        self.assertEqual(self.files(root), {"a.txt": 1})


class HeldRunTest(RemoteRunCase):
    def test_removals_above_the_threshold_are_held_and_a_confirmed_preview_applies_them(self):
        for backend in ("s3", "local"):
            with self.subTest(backend=backend):
                job, root = self.job_onto(backend, f"H{backend}", holds=HoldThresholds(count_floor=1, percent=5))
                self.seed(job, {"a.txt": "a", "b.txt": "bb", "c.txt": "ccc", "d.txt": "dddd"})
                src = self.vol_s / job.name
                for name in ("a.txt", "b.txt", "c.txt"):
                    (src / name).unlink()
                write(src, "new.txt", "new file")
                record = self.only(self.run_now(job))
                self.assertEqual(record.outcome, Outcome.HELD, record)
                self.assertEqual(self.files(root), {"a.txt": 1, "b.txt": 2, "c.txt": 3, "d.txt": 4, "new.txt": 8})
                ticket = self.preview(job).ticket
                confirmed = self.only(self.run_now(job, ticket_id=ticket.ticket_id))
                self.assertEqual(confirmed.outcome, Outcome.COMPLETED, confirmed)
                self.assertEqual(self.files(root), {"d.txt": 4, "new.txt": 8})
                self.assertEqual(self.files(root, confirmed.versions_batch.replace("/", "\\")),
                                 {"a.txt": 1, "b.txt": 2, "c.txt": 3})


class CommandLineTest(RemoteRunCase):
    def test_a_preview_names_the_remote_and_its_unknown_free_space_and_a_first_backup_runs(self):
        job, root = self.job_onto("s3")
        write(self.vol_s / "Work", "a.txt", "a")
        code, out, err = self.cli("preview", "Work")
        self.assertEqual(code, EXIT_OK, out + err)
        self.assertIn(f"destination 1 at {root.fs}: first run onto an empty destination", out)
        self.assertIn("    notice: this remote does not encrypt", out)
        self.assertIn("    free space: the service reports none, so it is not checked; a copy that does not fit fails "
                      "file by file", out)
        self.assertNotIn("does not back up yet", out)
        code, out, err = self.cli("run", "Work", "--first-backup")
        self.assertEqual(code, EXIT_OK, out + err)
        self.assertEqual(self.files(root), {"a.txt": 1})

    def test_a_confirmed_preview_runs_onto_a_remote(self):
        job, root = self.job_onto("local")
        write(self.vol_s / "Work", "a.txt", "a")
        code, out, _ = self.cli("preview", "Work")
        ticket = re.search(r"^ticket (\w+)$", out, re.M).group(1)
        code, out, err = self.cli("run", "Work", "--confirm", ticket)
        self.assertEqual(code, EXIT_OK, out + err)
        self.assertEqual(self.files(root), {"a.txt": 1})


class ReachTest(RemoteRunCase):
    def test_a_remote_whose_server_does_not_answer_is_recorded_absent_and_waits(self):
        configuration = self.base / "gone.conf"
        configuration.write_text(f"[gone]\ntype = webdav\nurl = http://127.0.0.1:{closed_port()}/\nvendor = rclone\n",
                                 encoding="utf-8")
        (self.vol_s / "Work").mkdir()
        write(self.vol_s / "Work", "a.txt", "a")
        job = new_job("Work", endpoint(self.s, "Work"), [RemoteEndpoint("gone", "Work")])
        self.save(job, settings=RemoteSettings(str(configuration)))
        record = self.only(self.run_now(job, first_backup=True))
        self.assertEqual((record.outcome, record.reasons), (Outcome.ABSENT, ("remote-unreachable",)))
        self.assertTrue(record.detail.startswith("gone:Work cannot be reached: "), record.detail)
        self.assertTrue(record.detail.endswith("; the next run tries again"), record.detail)

    def test_a_locked_configuration_is_refused_with_why_and_the_users_command_unlocks_it(self):
        configuration = self.base / "locked.conf"
        folder = (self.base / "remote" / "Work").as_posix()
        configuration.write_text("[loc]\ntype = local\n", encoding="utf-8")
        script = self.base / "pass word" / "unlock.py"
        script.parent.mkdir()
        script.write_text("import sys\nsys.stdout.write('invented-locked-pass\\n')\n", encoding="utf-8")
        command = (sys.executable, str(script))
        result = run_engine(ENGINE, ["config", "encryption", "set"], configuration=Configuration(configuration, command),
                            timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        (self.vol_s / "Work").mkdir()
        write(self.vol_s / "Work", "a.txt", "a")
        job = new_job("Work", endpoint(self.s, "Work"), [RemoteEndpoint("loc", folder)])
        self.save(job, settings=RemoteSettings(str(configuration)))
        record = self.only(self.run_now(job, first_backup=True))
        self.assertEqual((record.outcome, record.reasons), (Outcome.STOPPED, ("remote-configuration-unusable",)))
        self.assertIn(f"the configuration {configuration} cannot be opened", record.detail)
        self.save(job, settings=RemoteSettings(str(configuration), Unlock.COMMAND, command))
        record = self.only(self.run_now(job, first_backup=True))
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertEqual(sorted(p.name for p in Path(folder).iterdir()), [MANAGEMENT, "a.txt"])

    def test_a_remote_below_the_floor_or_unknown_is_refused_with_why(self):
        job, _ = self.job_onto("local")
        write(self.vol_s / "Work", "a.txt", "a")
        unknown = new_job("Work", endpoint(self.s, "Work"), [RemoteEndpoint("elsewhere", "Work")])
        self.save(unknown)
        record = self.only(self.run_now(unknown, first_backup=True))
        self.assertEqual((record.outcome, record.reasons), (Outcome.STOPPED, ("remote-unknown",)))
        self.assertEqual(record.detail, "the rclone configuration holds no remote named 'elsewhere'")


class FilesTest(RemoteRunCase):
    def test_a_name_the_remote_cannot_keep_fails_alone(self):
        """MEASURED: an encrypted remote's name grows past what the folder beneath keeps for
        a long name, so its copy fails in the engine and the other files are copied."""
        job, root = self.job_onto("crypt")
        long_name = "n" * 200 + ".txt"
        record = self.seed(job, {"a.txt": "a", long_name: "long"})
        self.assertEqual(self.files(root), {"a.txt": 1})
        self.assertIn(long_name, [path for path, _why in record.skipped])

    def test_names_the_remote_holds_that_the_plan_cannot_tell_apart_stop_the_pair(self):
        """A service that tells names apart by case alone, or keeps two of one name in a
        folder, lists what the plan would read as one file: the pair stops, nothing moved."""
        job, root = self.job_onto("local")
        self.seed(job, {"a.txt": "a"})
        listed = RemoteSession.list_folder

        def twin(session, at, relative="", **options):
            found = listed(session, at, relative, **options)
            if at == root and relative == "" and found:
                found += (RemoteEntry("A.TXT", False, 5, found[0].mtime_ns),)
            return found

        with mock.patch.object(RemoteSession, "list_folder", autospec=True, side_effect=twin):
            record = self.only(self.run_now(job))
        self.assertEqual((record.outcome, record.reasons), (Outcome.STOPPED, ("destination-names-ambiguous",)))
        self.assertEqual(record.detail, "the remote holds names this tool cannot tell apart: a.txt and A.TXT; rename "
                                        "or remove one of them on the service")
        self.assertEqual(self.files(root), {"a.txt": 1})

    def test_a_remote_that_stops_answering_mid_run_fails_the_pair_with_what_was_done(self):
        job, root = self.job_onto("local")
        self.seed(job, {"a.txt": "a"})
        write(self.vol_s / "Work", "b.txt", "bb")
        written = RemoteStorage.write_file

        def failing(storage, relative, data, **options):
            if relative.endswith("job.json"):
                raise StorageError("the sync engine did not answer: invented failure")
            return written(storage, relative, data, **options)

        with mock.patch.object(RemoteStorage, "write_file", autospec=True, side_effect=failing):
            record = self.only(self.run_now(job))
        self.assertEqual((record.outcome, record.reasons), (Outcome.FAILED, ("remote-failed",)))
        self.assertEqual(record.detail, "the remote stopped answering while the run worked: the sync engine did not "
                                        "answer: invented failure; what was done is recorded and the next run "
                                        "converges")
        self.assertEqual(self.only(self.run_now(job)).outcome, Outcome.COMPLETED)
        self.assertEqual(self.files(root), {"a.txt": 1, "b.txt": 2})

    def test_after_the_copy_only_the_folders_no_placed_file_lies_in_are_asked_about(self):
        """A folder a file the engine copied lies in is there once the copy ends, so the
        folder step asks the remote about the empty folders alone; each question is a request
        to the service."""
        job, root = self.job_onto("local")
        self.seed(job, {"a.txt": "a"})
        write(self.vol_s / "Work", "full/deeper/b.txt", "bb")
        (self.vol_s / "Work" / "empty" / "inner").mkdir(parents=True)
        asked = []
        is_folder = RemoteStorage.is_folder

        def watched(storage, relative=""):
            asked.append(relative)
            return is_folder(storage, relative)

        with mock.patch.object(RemoteStorage, "is_folder", autospec=True, side_effect=watched):
            record = self.only(self.run_now(job))
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertEqual(self.files(root), {"a.txt": 1, "full\\deeper\\b.txt": 2})
        self.assertNotIn("full", asked)
        self.assertNotIn("full\\deeper", asked)
        self.assertIn("empty", asked)
        self.assertIn("empty\\inner", asked)
        self.assertIsNotNone(self.session.stat(root, "empty\\inner"))

    def test_a_free_space_the_service_reports_without_a_total_is_judged(self):
        job, root = self.job_onto("local")
        write(self.vol_s / "Work", "a.txt", "a")
        with mock.patch.object(RemoteSession, "space", autospec=True, return_value=ServiceSpace(1000, None)):
            record = self.only(self.run_now(job, first_backup=True))
        self.assertEqual((record.outcome, record.reasons), (Outcome.STOPPED, (Stop.INSUFFICIENT_SPACE.value,)))
        self.assertEqual(self.files(root), {})

    def test_a_remote_whose_space_cannot_be_asked_fails_the_pair_rather_than_pass_the_check(self):
        job, root = self.job_onto("local")
        write(self.vol_s / "Work", "a.txt", "a")
        with mock.patch.object(RemoteSession, "space", autospec=True,
                               side_effect=RemoteError("dial tcp 127.0.0.1:9: connectex: invented refusal")):
            record = self.only(self.run_now(job, first_backup=True))
        self.assertEqual((record.outcome, record.reasons), (Outcome.FAILED, ("remote-failed",)))
        self.assertEqual(self.files(root), {})

    def test_a_preview_of_a_remote_whose_space_cannot_be_asked_says_the_remote_failed(self):
        job, root = self.job_onto("local")
        self.seed(job, {"a.txt": "a"})
        write(self.vol_s / "Work", "b.txt", "bb")
        with mock.patch.object(RemoteSession, "space", autospec=True,
                               side_effect=RemoteError("dial tcp 127.0.0.1:9: connectex: invented refusal")):
            preview = self.preview(job)
            code, out, _ = self.cli("preview", "Work")
        previewed = preview.pairs[0].assessment
        self.assertEqual((previewed.outcome, previewed.reasons), (Outcome.FAILED, ("remote-failed",)))
        self.assertIsNone(preview.ticket)
        self.assertEqual(code, EXIT_OK)
        self.assertIn(f"failed (remote-failed) - {previewed.detail}", out)
        self.assertEqual(self.files(root), {"a.txt": 1})

    def test_a_remote_that_stops_answering_at_its_marker_fails_the_pair_rather_than_stop_it_as_unreadable(self):
        job, root = self.job_onto("local")
        self.seed(job, {"a.txt": "a"})

        def failing(storage, *args, **options):
            raise StorageError("the sync engine did not answer: invented")

        with mock.patch.object(RemoteStorage, "read_file", autospec=True, side_effect=failing), \
                mock.patch.object(RemoteStorage, "entry", autospec=True, side_effect=failing):
            record = self.only(self.run_now(job))
        self.assertEqual((record.outcome, record.reasons), (Outcome.FAILED, ("remote-failed",)))

    def changed_picture(self):
        """A job seeded with a picture whose source copy then lost its signature, as
        encryption leaves it; the job, its remote folder and the picture's size there."""
        job, root = self.job_onto("local", holds=HoldThresholds(count_floor=3, percent=5, share=None))
        picture = self.vol_s / "Work" / "photo.png"
        picture.write_bytes(b"\x89PNG\r\n\x1a\n" + b"pixels")
        self.seed(job, {"a.txt": "a"})
        picture.write_bytes(b"bytes that match no format at all")
        return job, root, 14

    def test_a_remote_that_stops_answering_as_its_changed_files_are_read_fails_the_pair_before_applying(self):
        job, root, size = self.changed_picture()
        before = "the remote stopped answering before any of the plan was applied: "
        with mock.patch.multiple(RemoteStorage, read_head=unanswered_at("photo.png", RemoteStorage.read_head),
                                 entry=unanswered_at("photo.png", RemoteStorage.entry)):
            record = self.only(self.run_now(job))
            previewed = self.preview(job).pairs[0].assessment
        self.assertEqual((record.outcome, record.reasons), (Outcome.FAILED, ("remote-failed",)))
        self.assertEqual(record.detail, f"{before}the sync engine did not answer: invented; the next run tries again")
        self.assertEqual((previewed.reasons, previewed.detail), (record.reasons, record.detail))
        self.assertEqual(self.files(root), {"a.txt": 1, "photo.png": size})

    def test_a_changed_file_a_remote_will_not_serve_while_it_answers_is_not_judged(self):
        job, root, _size = self.changed_picture()
        self.assertIn("lost-signatures", self.preview(job).pairs[0].assessment.decision.reasons)
        with mock.patch.multiple(RemoteStorage, read_head=unanswered_at("photo.png", RemoteStorage.read_head)):
            previewed = self.preview(job).pairs[0].assessment
            record = self.only(self.run_now(job))
        self.assertIsNone(previewed.outcome)
        self.assertNotIn("lost-signatures", previewed.decision.reasons)
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertEqual(self.files(root), {"a.txt": 1, "photo.png": 33})

    def shared_destination(self):
        """A job whose first run left what its remote folder held there; the job and the
        remote folder."""
        job, root = self.job_onto("local")
        self.session.write(root, "theirs.txt", b"not the job's")
        write(self.vol_s / "Work", "a.txt", "a")
        ticket = self.preview(job).ticket
        self.assertEqual(self.only(self.run_now(job, ticket_id=ticket.ticket_id)).outcome, Outcome.COMPLETED)
        write(self.vol_s / "Work", "b.txt", "bb")
        return job, root

    def test_a_remote_that_stops_answering_as_its_shared_record_is_read_fails_the_pair(self):
        job, root = self.shared_destination()
        before = "the remote stopped answering before any of the plan was applied: "
        with mock.patch.multiple(RemoteStorage, read_file=unanswered_at(SHARED_RELATIVE, RemoteStorage.read_file),
                                 entry=unanswered_at(SHARED_RELATIVE, RemoteStorage.entry)):
            record = self.only(self.run_now(job))
            previewed = self.preview(job).pairs[0].assessment
        self.assertEqual((record.outcome, record.reasons), (Outcome.FAILED, ("remote-failed",)))
        self.assertEqual(record.detail, f"{before}the sync engine did not answer: invented; the next run tries again")
        self.assertEqual((previewed.reasons, previewed.detail), (record.reasons, record.detail))
        self.assertEqual(self.files(root), {"a.txt": 1, "theirs.txt": 13})

    def test_a_shared_record_a_remote_will_not_serve_while_it_answers_stops_the_pair_untouched(self):
        job, root = self.shared_destination()
        with mock.patch.multiple(RemoteStorage, read_file=unanswered_at(SHARED_RELATIVE, RemoteStorage.read_file)):
            record = self.only(self.run_now(job))
        self.assertEqual((record.outcome, record.reasons), (Outcome.STOPPED, ("shared-record-unreadable",)))
        self.assertTrue(record.detail.startswith("its record of what to leave where it is cannot be used: "),
                        record.detail)
        self.assertEqual(self.files(root), {"a.txt": 1, "theirs.txt": 13})

    def test_a_remote_that_stops_answering_before_the_plan_is_applied_says_so_and_nothing_of_work_done(self):
        job, root = self.job_onto("local")
        self.seed(job, {"a.txt": "a"})
        write(self.vol_s / "Work", "b.txt", "bb")

        def failing(storage, *args, **options):
            raise StorageError("the sync engine did not answer: invented")

        before = "the remote stopped answering before any of the plan was applied: "
        with mock.patch.object(RemoteStorage, "read_file", autospec=True, side_effect=failing), \
                mock.patch.object(RemoteStorage, "entry", autospec=True, side_effect=failing):
            record = self.only(self.run_now(job))
            previewed = self.preview(job).pairs[0].assessment
        self.assertEqual((record.outcome, record.reasons), (Outcome.FAILED, ("remote-failed",)))
        self.assertEqual(record.detail, f"{before}the sync engine did not answer: invented; the next run tries again")
        self.assertEqual((previewed.reasons, previewed.detail), (record.reasons, record.detail))
        self.assertEqual(self.files(root), {"a.txt": 1})

        with mock.patch.object(RemoteSession, "space", autospec=True,
                               side_effect=RemoteError("dial tcp 127.0.0.1:9: connectex: invented refusal")):
            record = self.only(self.run_now(job))
        self.assertEqual((record.outcome, record.reasons), (Outcome.FAILED, ("remote-failed",)))
        self.assertTrue(record.detail.startswith(before), record.detail)
        self.assertIn("invented refusal", record.detail)
        self.assertNotIn("recorded", record.detail)
        self.assertEqual(self.files(root), {"a.txt": 1})

    def test_a_remote_that_stops_answering_as_the_plan_is_applied_says_what_was_done_is_recorded(self):
        job, root = self.job_onto("local")
        self.seed(job, {"a.txt": "a"})
        write(self.vol_s / "Work", "b.txt", "bb")
        made = RemoteStorage.make_folder

        def failing(storage, relative=""):
            if relative == "":
                raise StorageError("the sync engine did not answer: invented failure")
            return made(storage, relative)

        with mock.patch.object(RemoteStorage, "make_folder", autospec=True, side_effect=failing):
            record = self.only(self.run_now(job))
        self.assertEqual((record.outcome, record.reasons), (Outcome.FAILED, ("remote-failed",)))
        self.assertEqual(record.detail, "the remote stopped answering while the run worked: the sync engine did not "
                                        "answer: invented failure; what was done is recorded and the next run "
                                        "converges")
        self.assertEqual(self.only(self.run_now(job)).outcome, Outcome.COMPLETED)
        self.assertEqual(self.files(root), {"a.txt": 1, "b.txt": 2})

    def test_the_engines_leftovers_on_the_remote_are_removed(self):
        for backend in ("local", "sftp"):
            with self.subTest(backend=backend):
                job, root = self.job_onto(backend, f"T{backend}")
                self.seed(job, {"a.txt": "a"})
                self.session.write(root, "a.txt.0123abcd.partial", b"half")
                record = self.only(self.run_now(job))
                self.assertEqual((record.outcome, record.done["temporaries_removed"]), (Outcome.COMPLETED, 1))
                self.assertEqual(self.files(root), {"a.txt": 1})

    def test_what_reappeared_after_a_move_into_versions_is_named_by_the_preview(self):
        job, root = self.job_onto("local", holds=HoldThresholds(count_floor=3, percent=5, share=None))
        self.seed(job, {"a.txt": "a", "gone.txt": "gone"})
        (self.vol_s / "Work" / "gone.txt").unlink()
        record = self.only(self.run_now(job))
        batch = Path(root.folder) / record.versions_batch
        shutil.copy2(batch / "gone.txt", Path(root.folder) / "gone.txt")
        item = self.preview(job).pairs[0]
        self.assertIsNotNone(item.put_back)
        self.assertEqual(item.put_back.keys, frozenset({"gone.txt"}))

    def test_a_first_run_onto_a_remote_folder_holding_files_leaves_them_and_shares_it(self):
        job, root = self.job_onto("local")
        self.session.write(root, "theirs.txt", b"not the job's")
        write(self.vol_s / "Work", "a.txt", "a")
        ticket = self.preview(job).ticket
        record = self.only(self.run_now(job, ticket_id=ticket.ticket_id))
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertEqual(self.files(root), {"a.txt": 1, "theirs.txt": 13})
        self.assertTrue(self.managed(root, "shared.json"))


class CleanupTest(RemoteRunCase):
    def test_expired_batches_are_deleted_on_the_remote_and_what_the_service_may_keep_is_said(self):
        """MEASURED: S3 reports that it empties a trash of its own (``CleanUp``); a local
        remote does not."""
        for backend, trash in (("s3", True), ("local", False)):
            with self.subTest(backend=backend):
                job, root = self.job_onto(backend, f"C{backend}", version_cleanup=VersionCleanup(keep_days=1))
                self.seed(job, {"a.txt": "a"})
                old = f"{MANAGEMENT}\\versions\\2020-01-01T00-00-00Z"
                self.session.write(root, f"{old}\\old.txt", b"old")
                write(self.vol_s / job.name, "b.txt", "bb")
                pair = self.preview(job).pairs[0].assessment
                self.assertEqual((len(pair.cleanup.batches), pair.cleanup.trash), (1, trash))
                record = self.only(self.run_now(job))
                self.assertEqual(record.outcome, Outcome.COMPLETED, record)
                self.assertEqual((record.versions_cleaned.batch_total, record.versions_cleaned.trash), (1, trash))
                stored = [r for r in read_records(self.layout, job.job_id) if r.run_id == record.run_id]
                self.assertEqual(stored, [record])
                self.assertIsNone(self.session.stat(root, old))
                code, out, _ = self.cli("preview", job.name)
                self.assertEqual(code, EXIT_OK)


class DeleteTest(RemoteRunCase):
    def test_a_first_run_confirmed_to_delete_deletes_on_the_remote(self):
        """A first run into a remote folder holding what the source does not, confirmed to
        delete that, deletes it on the service before the copy, nothing moving into versions;
        a service that may keep what is deleted frees nothing the gate counts (MEASURED: S3
        reports a trash it empties, a local remote none)."""
        stray = {"stray.txt": b"not in the source", "Old\\deep\\b.bin": b"a folder the source does not hold"}
        for backend, trash in (("local", False), ("s3", True)):
            with self.subTest(backend=backend):
                job, root = self.job_onto(backend, f"X{backend}")
                write(self.vol_s / job.name, "a.txt", "a")
                for relative, data in stray.items():
                    self.session.write(root, relative, data)
                preview = self.preview(job)
                pair = preview.pairs[0].assessment
                self.assertEqual([a.content for a in pair.alternatives], [Content.LEAVE, Content.MOVE, Content.DELETE])
                self.assertEqual(pair.alternatives[2].decision.freed, 0 if trash else sum(map(len, stray.values())))
                ticket = ticket_for(self.store, preview, {1: Content.DELETE})
                record = self.only(self.run_now(job, ticket_id=ticket.ticket_id))
                self.assertEqual(record.outcome, Outcome.COMPLETED, record)
                self.assertEqual((record.done["deleted_permanently"], record.done["moved_to_versions"]), (2, 0))
                self.assertEqual(self.files(root), {"a.txt": 1})
                self.assertIsNone(record.versions_batch)
                self.assertTrue(self.managed(root, "marker.json"))


class UnattendedTest(RemoteRunCase):
    def test_a_scheduled_run_backs_up_onto_the_remote(self):
        job, root = self.job_onto("webdav", triggers=Triggers(schedule="daily 03:00"))
        self.seed(job, {"a.txt": "a"})
        write(self.vol_s / "Work", "b.txt", "bb")
        result = run_scheduled(self.store, job.job_id, volume_source=self.volumes, sync_roots=())
        self.assertEqual([r.outcome for run in result.runs for r in run.records], [Outcome.COMPLETED])
        self.assertEqual(self.files(root), {"a.txt": 1, "b.txt": 2})


class ProgressBoundTest(RemoteRunCase):
    def test_an_upload_slower_than_the_bound_is_progress_and_the_run_completes(self):
        """MEASURED: while the engine uploads onto a WebDAV remote at the bandwidth limit, its
        copied bytes move at every reading of its figures, so the bound on an engine making no
        progress (``run.apply.STALL_LIMIT``, made a few seconds here) never strikes an upload
        that outlasts it twice over."""
        job, root = self.job_onto("webdav")
        (self.vol_s / job.name / "big.bin").write_bytes(os.urandom(8 * MiB))
        limit, progress, readings = 3.0, apply._progress, []

        def reading(stats):
            figures = progress(stats)
            readings.append((time.monotonic(), figures))
            return figures

        with mock.patch.object(apply, "STALL_LIMIT", limit), mock.patch.object(apply, "STALL_LOOK", 0.5), \
                mock.patch.object(apply, "_progress", side_effect=reading):
            record = self.only(self.run_now(job, first_backup=True, bandwidth_limit="1M"))
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertEqual(self.files(root), {"big.bin": 8 * MiB})
        moves, seen = [], None
        for at, figures in readings:
            if figures is not None and figures != seen:
                if seen is not None:
                    self.assertGreater(figures[0], seen[0], "the copied bytes carry the progress")
                moves.append(at)
                seen = figures
        self.assertGreaterEqual(moves[-1] - moves[0], 2 * limit, "the upload outlasts the bound")
        self.assertLess(max(b - a for a, b in zip(moves, moves[1:])), limit, readings)


class SecretsTest(RemoteRunCase):
    def test_no_file_the_runs_write_holds_a_secret_of_the_configuration(self):
        text = self.loopback.path.read_text(encoding="utf-8")
        secrets = set(re.findall(r"^(?:pass|password|secret_access_key) = (\S+)$", text, re.M))
        secrets |= {"loopbacksecret", "loopback-dav-pass", "loopback-sftp-pass", "loopback-crypt-pass"}
        roots = []
        for backend in BACKENDS:
            job, root = self.job_onto(backend, f"S{backend}")
            self.seed(job, {"a.txt": "a"})
            write(self.vol_s / job.name, "a.txt", "changed")
            self.run_now(job)
            roots.append(root)
        written = [p for p in self.base.rglob("*") if p.is_file() and not p.is_relative_to(self.vol_s)]
        for root in roots:
            for entry in self.session.list_tree(root, MANAGEMENT) or ():
                if not entry.is_dir:
                    written.append((root, entry.path))
        self.assertTrue(written)
        for item in written:
            data = item.read_bytes() if isinstance(item, Path) else self.session.read(*item)
            for secret in secrets:
                self.assertNotIn(secret.encode("utf-8"), data, item)


class InFlight:
    """A wrapper of ``original`` counting the calls in flight at once, each held ``hold``
    seconds so calls made at once overlap; ``most`` is the most seen."""

    def __init__(self, original, hold: float = 0.05):
        self.original, self.hold = original, hold
        self.now = self.most = self.calls = 0
        self.lock = threading.Lock()

    def __call__(self, *args, **options):
        with self.lock:
            self.now += 1
            self.calls += 1
            self.most = max(self.most, self.now)
        try:
            time.sleep(self.hold)
            return self.original(*args, **options)
        finally:
            with self.lock:
                self.now -= 1


class ParallelRequestsTest(RemoteRunCase):
    """A remote's listing, renames and moves into versions keep several requests in flight,
    and end as one request at a time would."""

    def test_a_tree_is_listed_whole_with_folders_asked_for_at_once(self):
        job, root = self.job_onto("local", "Wtree")
        files = {f"d{i}\\e{j}\\f.txt": "x" * (i + 1) for i in range(6) for j in range(3)}
        self.seed(job, {**files, "top.txt": "t"})
        spy = InFlight(self.session.list_folder)
        with mock.patch.object(self.session, "list_folder", spy):
            listing = RemoteStorage(self.session, root).list_tree(drive_root=False)
            found = self.session.list_tree(root)
        self.assertEqual(sorted(e.path for e in listing.files.values()), sorted([*files, "top.txt"]))
        self.assertEqual(len(listing.dirs), 6 + 6 * 3)
        self.assertEqual({e.path for e in found if not e.is_dir and not e.path.startswith(MANAGEMENT)},
                         {*files, "top.txt"})
        self.assertGreater(spy.most, 1, "folders asked for at once")
        self.assertLessEqual(spy.most, PARALLEL_REQUESTS)

    def test_a_cancel_ends_the_listing_between_two_folders(self):
        job, root = self.job_onto("local", "Wstop")
        self.seed(job, {f"d{i}\\f.txt": "x" for i in range(12)})
        told = []

        def progress(seen):
            told.append(seen)
            if len(told) == 3:
                raise RuntimeError("cancelled")

        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            self.session.list_tree(root, progress=progress)

    def test_renames_and_moves_into_versions_are_made_at_once_and_counted(self):
        job, root = self.job_onto("local", "Wmove", holds=HoldThresholds(count_floor=100, percent=100, share=None))
        files = {f"r{i}.txt": "r" * (i + 1) for i in range(10)}
        files.update({f"gone{i}.txt": "g" * (20 + i) for i in range(10)})
        self.seed(job, files)
        src = self.vol_s / job.name
        (src / "moved").mkdir()
        for i in range(10):
            os.replace(src / f"r{i}.txt", src / "moved" / f"r{i}.txt")
            (src / f"gone{i}.txt").unlink()
        spy = InFlight(RemoteStorage.move)
        with mock.patch.object(RemoteStorage, "move", lambda storage, *a, **o: spy(storage, *a, **o)):
            record = self.only(self.run_now(job))
        self.assertEqual(record.outcome, Outcome.COMPLETED, record)
        self.assertEqual((record.done["renamed"], record.done["moved_to_versions"]), (10, 10))
        self.assertEqual(self.files(root), {f"moved\\r{i}.txt": i + 1 for i in range(10)})
        self.assertEqual(self.files(root, record.versions_batch.replace("/", "\\")),
                         {f"gone{i}.txt": 20 + i for i in range(10)})
        self.assertGreater(spy.most, 1, "moves made at once")

    def test_a_chain_of_renames_ends_as_one_rename_at_a_time_does(self):
        """b.txt became c.txt and a.txt became b.txt: the two renames name b.txt both, so they
        are made one at a time in the plan's order, as on a destination taking one request at
        a time, beside renames made at once."""
        def chain(folder: str):
            job, root = self.job_onto("local", folder, holds=HoldThresholds(count_floor=100, percent=100,
                                                                             share=None))
            self.seed(job, {"a.txt": "a", "b.txt": "bb", **{f"s{i}.txt": "s" * (10 + i) for i in range(6)}})
            src = self.vol_s / job.name
            os.replace(src / "b.txt", src / "c.txt")
            os.replace(src / "a.txt", src / "b.txt")
            for i in range(6):
                os.replace(src / f"s{i}.txt", src / f"t{i}.txt")
            record = self.only(self.run_now(job))
            return record.outcome, record.done["renamed"], record.skipped_total, self.files(root)

        with mock.patch.object(RemoteStorage, "parallel_requests", new_callable=mock.PropertyMock, return_value=1):
            one_at_a_time = chain("Wchain1")
        at_once = chain("Wchain8")
        self.assertEqual(at_once, one_at_a_time)
        self.assertEqual({k: v for k, v in at_once[3].items() if k.startswith("t")},
                         {f"t{i}.txt": 10 + i for i in range(6)})


class FolderMoveTest(RemoteRunCase):
    """A folder moved whole at the source: one move on a service that moves folders in one
    operation of its own, file by file on one that does not; the same files either way."""

    def test_a_folder_moved_whole_is_one_move_where_the_service_moves_folders(self):
        for backend in ("local", "s3"):
            with self.subTest(backend=backend):
                job, root = self.job_onto(backend, f"F{backend}",
                                          holds=HoldThresholds(count_floor=100, percent=100, share=None))
                self.seed(job, {**{f"old\\f{i}.txt": "x" * (i + 1) for i in range(6)}, "old\\sub\\deep.txt": "d" * 20,
                                "keep.txt": "k"})
                src = self.vol_s / job.name
                (src / "archive").mkdir()
                os.replace(src / "old", src / "archive" / "new")
                spy = InFlight(RemoteStorage.move, hold=0.0)
                calls = []

                def move(storage, old, new, **options):
                    calls.append((old, new, options.get("folder")))
                    return spy(storage, old, new, **options)

                with mock.patch.object(RemoteStorage, "move", move):
                    record = self.only(self.run_now(job))
                self.assertEqual(record.outcome, Outcome.COMPLETED, record)
                self.assertEqual((record.done["renamed"], record.done["files_copied"]), (7, 0))
                self.assertEqual(self.files(root), {**{f"archive\\new\\f{i}.txt": i + 1 for i in range(6)},
                                                    "archive\\new\\sub\\deep.txt": 20, "keep.txt": 1})
                moves_folders = RemoteStorage(self.session, root).features.moves_folders
                if moves_folders:
                    self.assertEqual(calls, [("old", "archive\\new", True)])
                else:
                    self.assertEqual(len(calls), 7, calls)
                    self.assertTrue(all(folder is False for _, _, folder in calls), calls)


class EachTest(unittest.TestCase):
    """``apply._each``: one at a time and in order on a drive; on a remote several at once,
    a cancel and a failure ending them once those begun have ended, counted."""

    def test_one_worker_goes_one_at_a_time_in_order(self):
        steps = []
        done = list(apply._each([1, 2, 3], lambda n: n * 10, lambda: steps.append(1), 1))
        self.assertEqual(done, [(1, 10), (2, 20), (3, 30)])
        self.assertEqual(len(steps), 3)

    def test_several_workers_keep_that_many_in_flight(self):
        """Each call waits for two others to be in flight, so it ends only if three are."""
        together = threading.Barrier(3, timeout=10.0)

        def work(n):
            together.wait()
            return n * 10

        spy = InFlight(work, hold=0.0)
        done = dict(apply._each(range(9), spy, lambda: None, 3))
        self.assertEqual(done, {n: n * 10 for n in range(9)})
        self.assertEqual(spy.most, 3)

    def test_a_cancel_ends_them_once_those_begun_have_ended(self):
        begun = []

        def step():
            if len(begun) == 4:
                raise RuntimeError("cancelled")
            begun.append(1)

        given = []
        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            for item, _ in apply._each(range(10), InFlight(lambda n: n), step, 3):
                given.append(item)
        self.assertEqual(sorted(given), [0, 1, 2, 3], "every item begun is given back")

    def test_a_failure_is_raised_once_the_others_begun_have_ended(self):
        def work(n):
            if n == 1:
                raise StorageError("the sync engine did not answer: invented")
            time.sleep(0.2)
            return n

        given = []
        with self.assertRaises(StorageError):
            for item, _ in apply._each(range(6), work, lambda: None, 3):
                given.append(item)
        self.assertIn(0, given)
        self.assertIn(2, given)
        self.assertNotIn(1, given)
        self.assertTrue(all(n < 3 for n in given), "nothing begun after the failure")

    def test_a_service_keeping_two_entries_of_one_name_takes_its_moves_one_at_a_time(self):
        def features(duplicates: bool) -> RemoteFeatures:
            return RemoteFeatures(moves=True, copies=False, moves_folders=True, precision_ns=1, hashes=(),
                                  reports_space=True, keeps_empty_folders=True, case_insensitive=True,
                                  duplicate_names=duplicates, partial_uploads=False, deletes_folders=True,
                                  encrypted=False)

        root = RemoteRoot("cloud", "Backups")
        self.assertEqual(RemoteStorage(None, root, features(False)).parallel_requests, PARALLEL_REQUESTS)
        self.assertEqual(RemoteStorage(None, root, features(True)).parallel_requests, 1)

    def test_renames_sharing_a_path_are_kept_in_order(self):
        chain = [Rename("a.txt", "b.txt", 1), Rename("b.txt", "c.txt", 2)]
        alone = [Rename("x.txt", "y\\x.txt", 3), Rename("Z.txt", "z.txt", 4)]
        free, chained = apply._independent([chain[0], alone[0], chain[1], alone[1]])
        self.assertEqual((free, chained), (alone, chain))


class WithoutEngineTest(unittest.TestCase):
    def test_the_sources_arrival_runs_a_remote_destination_and_a_drives_arrival_does_not(self):
        s, d = volume(1, label="S"), volume(2, label="D")
        job = new_job("Work", endpoint(s, "Work"), [endpoint(d, "Backup"), RemoteEndpoint("cloud", "Backups")])
        drive = destination_key(job.destinations[0].marker_id)
        present = frozenset({source_key(job), drive})
        self.assertEqual(arrival_selection(job, present, frozenset({source_key(job)})), (1, 2))
        self.assertEqual(arrival_selection(job, present, frozenset({drive})), (1,))
        self.assertIsNone(arrival_selection(job, frozenset({drive}), frozenset({drive})))

    def test_the_gate_judges_a_free_space_the_destination_reports_and_none_it_does_not(self):
        listing = TreeListing(Path("s"), Side.SOURCE, files={"a": Entry("a", 5 * GIB, 0)})
        plan = build_plan(listing, TreeListing(Path("d"), Side.DESTINATION))
        unknown = judge(plan, holds=HoldThresholds(), first_run=False, destination=Space(None))
        self.assertEqual((unknown.verdict, unknown.free_bytes), (Verdict.PROCEED, None))
        small = judge(plan, holds=HoldThresholds(), first_run=False, destination=Space(GIB))
        self.assertEqual(small.verdict, Verdict.STOP)

    def test_a_record_says_what_the_service_may_keep_and_one_older_than_schema_5_says_nothing(self):
        cleaned = VersionsCleaned(30, ("2026-06-01T10-00-00Z",), 1, 2, 300, (), True)
        record = RunRecord("r" * 32, "j" * 32, "Job", "m" * 32, 1, "manual", "2026-10-06T10:00:00Z",
                           "2026-10-06T10:05:00Z", Outcome.COMPLETED, planned=dict.fromkeys(PLANNED_KEYS, 0),
                           done=dict.fromkeys(DONE_KEYS, 0), left=dict.fromkeys(LEFT_KEYS, 0),
                           versions_cleaned=cleaned)
        doc = record.to_document()
        self.assertEqual((doc["schema_version"], doc["versions_cleaned"]["trash"]), (RECORD_SCHEMA, True))
        self.assertEqual(RunRecord.from_document(doc), record)
        self.assertIn("; the service may keep them until it removes them", cleaned.describe())
        records = runtime_layout(Path(self.id().replace(".", "_")) / "mirrorhold.json")
        with mock.patch("mirrorhold.records.record._write_json") as written:
            write_record(records, record)
        self.assertEqual(RunRecord.from_document(json.loads(json.dumps(written.call_args[0][1]))), record)
        for wrong in ("yes", None):
            with self.assertRaises(ContractError):
                RunRecord.from_document({**doc, "versions_cleaned": {**doc["versions_cleaned"], "trash": wrong}})
        del doc["planned"]["to_delete_permanently"], doc["done"]["deleted_permanently"]     # schema 7's
        del doc["encrypted"]                                            # schema 6's
        doc["schema_version"] = 5
        self.assertTrue(RunRecord.from_document(doc).versions_cleaned.trash)
        with self.assertRaises(ContractError):
            RunRecord.from_document({**doc, "schema_version": 4})          # schema 4 knows no trash
        del doc["versions_cleaned"]["trash"]
        doc["schema_version"] = 4
        self.assertFalse(RunRecord.from_document(doc).versions_cleaned.trash)
        with self.assertRaises(ContractError):
            RunRecord.from_document({**doc, "schema_version": 5})          # schema 5 says it

    def test_a_preview_counts_what_the_cleanup_frees_only_where_the_service_frees_it(self):
        class Reporting:
            def __init__(self, free):
                self.free = free

            def free_bytes(self):
                if isinstance(self.free, Exception):
                    raise self.free
                return self.free

        batch = ExpiredBatch("2020-01-01T00-00-00Z", datetime(2020, 1, 1, tzinfo=timezone.utc), 1, 50)
        self.assertEqual(_remote_space(Reporting(100), CleanupReport(1, (batch,))).free_bytes, 150)
        self.assertEqual(_remote_space(Reporting(100), CleanupReport(1, (batch,), trash=True)).free_bytes, 100)
        self.assertIsNone(_remote_space(Reporting(None), CleanupReport(1, (batch,))).free_bytes)
        with self.assertRaises(StorageError):
            _remote_space(Reporting(StorageError("the sync engine did not answer")))

    def test_the_runs_notice_says_a_remotes_low_space_is_at_the_remote(self):
        record = RunRecord("r" * 32, "j" * 32, "Job", "m" * 32, 1, "manual", "2026-10-06T10:00:00Z",
                           "2026-10-06T10:05:00Z", Outcome.COMPLETED, planned=dict.fromkeys(PLANNED_KEYS, 0),
                           done=dict.fromkeys(DONE_KEYS, 0), left=dict.fromkeys(LEFT_KEYS, 0), space=(6, 100))
        chosen = Notifications(on_completion=True)
        self.assertTrue(notice_for([record], chosen).lines[0].endswith(" - only 6 % free on its drive"))
        self.assertTrue(notice_for([record], chosen, remote=frozenset({1})).lines[0]
                        .endswith(" - only 6 % free at its remote"))


if __name__ == "__main__":
    unittest.main()
