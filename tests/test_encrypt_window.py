"""The window's logic for an encrypted remote made as a destination is added
(``mirrorhold_gui.encrypt_model``), and what it reaches through the remote session and the
job file. No test imports tkinter, none reads the user's configuration, and every store and
configuration is the test's.

Covered: *Encrypt it* as the engine's answer stands; the window's fields read by the checks
that need no engine, a job's destinations not saved yet among them; the core's refusals in
the window's words, every remedy the core names in the command line's terms included; the
work handed to the window's thread; the recovery details written to a file; and, against the
pinned engine, the check as the window opens and *Make it* — the window's own engine ended
before anything is locked or written, the configuration locked and its settings saved, the
remote made, and each refusal leaving the configuration as it was."""
import re
import sys
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path

from support import TempDirTest, endpoint, volume
from test_engine_contract import ENGINE, needs_engine

from mirrorhold.endpoints.endpoint import RemoteEndpoint
from mirrorhold.endpoints.volumes import FixedVolumeSource
from mirrorhold.engine.rclone import Configuration, RemoteRoot, run_engine
from mirrorhold.jobs.model import Preferences, RemoteSettings, Unlock, new_job
from mirrorhold.jobs.store import ConfigStore, StoreContents
from mirrorhold.locations import runtime_layout
from mirrorhold.remotes import encrypt, seal
from mirrorhold.remotes.reach import NO_CONFIGURATION, RemoteSetupError, open_session

from mirrorhold_gui.encrypt_model import (ASKING_ENCRYPTS, CHECKING, ENCRYPTS_ALREADY, ENDING, LOCK_FIRST, LOCKING,
                                          LOCK_PASSWORDS_DIFFER, MAKING, NOT_SAVEABLE, TYPE_COMMAND,
                                          TYPE_LOCK_PASSWORD, TYPE_NAME, TYPE_PASSWORDS, Handover, Request, WindowGone,
                                          make_remote, new_draft, offer, opening_check, read_draft,
                                          recovery_file_name, window_words, write_recovery)
from mirrorhold_gui.remote_model import (RemoteAccess, ask_setup, engine_in_use, engines_in_use,
                                         until_no_engine)
from mirrorhold_gui.session import CHANGED_SINCE, GuiSession, StoreConflict

WINDOWS = sys.platform == "win32"
needs_windows = unittest.skipUnless(WINDOWS, "Windows' data protection")
CONFIG_PASS = "invented-config-pass"
SOURCE = endpoint(volume(1, mounts=("S:\\",), label="S"), "Work")


class OfferTest(unittest.TestCase):
    def test_encrypt_it_follows_the_engines_answer_about_the_remote(self):
        asking = offer(asking=True)
        self.assertEqual((asking.shown, asking.enabled, asking.ticked, asking.note), (True, False, False, ASKING_ENCRYPTS))
        plain = offer(asking=False, encrypts=False)
        self.assertEqual((plain.shown, plain.enabled, plain.ticked, plain.note), (True, True, True, ""))
        sealed = offer(asking=False, encrypts=True)
        self.assertEqual((sealed.shown, sealed.note), (False, ENCRYPTS_ALREADY))
        unknown = offer(asking=False, failure="the service could not be reached.")
        self.assertEqual((unknown.shown, unknown.enabled, unknown.ticked), (True, True, False))
        self.assertEqual(unknown.note, "Whether it encrypts could not be asked: the service could not be reached.")


class ReadDraftTest(unittest.TestCase):
    def read(self, draft, jobs=(), unsaved=(), lock_needed=False):
        return read_draft(draft, jobs, unsaved, lock_needed=lock_needed)

    def test_the_defaults_make_a_request_with_passwords_made_and_no_lock(self):
        draft = new_draft("cloud", "Backups/Recipes")
        self.assertEqual((draft.name, draft.over), ("cloud-encrypted", "MirrorHold"))
        reading = self.read(draft)
        self.assertFalse(reading.wrong)
        request = reading.request
        self.assertEqual(request.over, RemoteEndpoint("cloud", "MirrorHold"))
        self.assertEqual(request.name, "cloud-encrypted")
        self.assertEqual(request.destination, RemoteEndpoint("cloud-encrypted", "Backups/Recipes"))
        self.assertEqual((request.passwords, request.lock), (None, None))
        self.assertEqual(reading.line, "Backups go to cloud-encrypted:Backups/Recipes.")
        self.assertEqual(self.read(replace(draft, folder="")).request.destination,
                         RemoteEndpoint("cloud-encrypted", ""))

    def test_what_is_still_to_type_is_said_and_not_called_wrong(self):
        draft = new_draft("cloud", "Backups")
        for changed, line in ((dict(name="  "), TYPE_NAME), (dict(own_passwords=True, password="a"), TYPE_PASSWORDS)):
            reading = self.read(replace(draft, **changed))
            self.assertEqual((reading.request, reading.line, reading.wrong), (None, line, False))
        for changed, line in ((dict(), TYPE_LOCK_PASSWORD), (dict(lock_password="x"), TYPE_LOCK_PASSWORD),
                              (dict(unlock=Unlock.COMMAND), TYPE_COMMAND)):
            reading = self.read(replace(draft, **changed), lock_needed=True)
            self.assertEqual((reading.request, reading.line, reading.wrong), (None, line, False))

    def test_what_the_job_file_and_the_job_not_saved_refuse_is_said_in_the_windows_words(self):
        draft = new_draft("cloud", "Backups")
        job = new_job("Recipes", SOURCE, [RemoteEndpoint("cloud", "MirrorHold/Recipes")])
        cases = (
            (replace(draft, over=""), (), (), "Name a folder of cloud for the encrypted remote to lie over"),
            (replace(draft, name="cloud"), (), (), "The encrypted remote needs a name of its own"),
            (replace(draft, name="-x"), (), (), "Not a remote's name: '-x': a remote's name holds letters"),
            (replace(draft, over="It\u2019s"), (), (), "The folder's name holds U+2019"),
            (draft, (job,), (), "cloud:MirrorHold holds or lies inside destination 1 of job 'Recipes' "
                                "(cloud:MirrorHold/Recipes)"),
            (draft, (), (RemoteEndpoint("cloud", "MirrorHold"),), "cloud:MirrorHold holds or lies inside "
                                                                  "cloud:MirrorHold, a destination of this job"),
            (replace(draft, folder="a\\b"), (), (), "The destination's folder: "),
        )
        for case, jobs, unsaved, said in cases:
            with self.subTest(said):
                reading = self.read(case, jobs, unsaved)
                self.assertIsNone(reading.request)
                self.assertTrue(reading.wrong)
                self.assertTrue(reading.line.startswith(said) and reading.line.endswith("."), reading.line)

    def test_passwords_typed_are_checked_before_anything_is_asked_of_the_engine(self):
        draft = replace(new_draft("cloud", "Backups"), own_passwords=True)
        for password, salt, said in (("same", "same", "The salt password must differ from the password."),
                                     ('a"b', "salt", "The password holds U+0022")):
            reading = self.read(replace(draft, password=password, salt=salt))
            self.assertTrue(reading.wrong)
            self.assertIn(said, reading.line)
        request = self.read(replace(draft, password="first one", salt="second one")).request
        self.assertEqual(request.passwords, ("first one", "second one"))

    def test_the_lock_is_read_only_where_the_configuration_was_found_unlocked(self):
        draft = replace(new_draft("cloud", "Backups"), lock_password="new", lock_again="new")
        self.assertIsNone(self.read(draft).request.lock)
        self.assertEqual(self.read(draft, lock_needed=True).request.lock, encrypt.Lock(Unlock.REMEMBERED, "new"))
        differ = self.read(replace(draft, lock_again="other"), lock_needed=True)
        self.assertEqual((differ.request, differ.line, differ.wrong), (None, LOCK_PASSWORDS_DIFFER, True))
        commanded = self.read(replace(draft, unlock=Unlock.COMMAND, lock_command='"C:\\My Tools\\pass.exe" show it'),
                              lock_needed=True).request.lock
        self.assertEqual(commanded, encrypt.Lock(Unlock.COMMAND, command=("C:\\My Tools\\pass.exe", "show", "it")))

    def test_no_password_shows_in_what_the_draft_and_the_request_print(self):
        draft = replace(new_draft("cloud", "Backups"), own_passwords=True, password="pw-one-secret",
                        salt="pw-two-secret", lock_password="pw-three-secret", lock_again="pw-three-secret")
        request = self.read(draft, lock_needed=True).request
        for shown in (repr(draft), repr(request)):
            for secret in ("pw-one-secret", "pw-two-secret", "pw-three-secret"):
                self.assertNotIn(secret, shown)


class WindowWordsTest(unittest.TestCase):
    def test_every_remedy_the_core_names_in_the_command_lines_terms_is_said_in_the_windows(self):
        source = Path(encrypt.__file__).read_text(encoding="utf-8")
        named = set(re.findall(r"'mirrorhold [^']*'", source))
        remedies = {encrypt.REMEMBER_IT, encrypt.CHOOSE_COMMAND, encrypt.CLEAR_IT}
        self.assertEqual(named, {re.search(r"'mirrorhold [^']*'", r).group(0) for r in remedies},
                         "a refusal names a command the window does not say in its own words")
        for remedy in remedies:
            said = window_words(f"something went wrong; {remedy}")
            self.assertNotIn("'mirrorhold", said)
            self.assertIn("File > Preferences" if remedy != encrypt.CLEAR_IT else "no program keeps it open", said)
            self.assertTrue(said.startswith("Something went wrong; ") and said.endswith("."), said)

    def test_a_configuration_not_named_or_not_locked_is_said_as_the_window_remedies_it(self):
        self.assertEqual(window_words(NO_CONFIGURATION), "Name the rclone configuration in File > Preferences first.")
        self.assertEqual(window_words(encrypt.NOT_LOCKED), LOCK_FIRST)


class HandoverTest(unittest.TestCase):
    def test_work_handed_over_runs_on_the_serving_thread_and_its_answer_or_error_comes_back(self):
        handover = Handover()
        answers, ran_on = [], []

        def hand(work):
            try:
                answers.append(handover.call(work))
            except Exception as exc:  # the error the work raised
                answers.append(exc)

        def worked():
            ran_on.append(threading.current_thread())
            return 42

        def failed():
            raise StoreConflict("the job file changed since this window read it")

        for work in (worked, failed):
            thread = threading.Thread(target=hand, args=(work,))
            thread.start()
            deadline = time.monotonic() + 5
            while thread.is_alive() and time.monotonic() < deadline:
                handover.serve()
                time.sleep(0.01)
            thread.join(5)
        self.assertEqual(ran_on, [threading.main_thread()])
        self.assertEqual(answers[0], 42)
        self.assertIsInstance(answers[1], StoreConflict)

    def test_work_nobody_takes_up_ends_the_wait(self):
        handover = Handover(patience=0.2)
        with self.assertRaises(WindowGone):
            handover.call(lambda: 1)
        handover.serve()                      # nothing is left pending


class RecoveryFileTest(TempDirTest):
    def test_the_details_are_written_whole_as_utf8_with_windows_line_ends(self):
        made = encrypt.Made("cloud-encrypted", RemoteEndpoint("cloud", "MirrorHold"), "p" * 32, "s" * 32, "C:\\r.conf")
        self.assertEqual(recovery_file_name(made), "cloud-encrypted - keep elsewhere.txt")
        path = self.tmp / recovery_file_name(made)
        write_recovery(path, made.recovery())
        data = path.read_bytes()
        self.assertEqual(data.decode("utf-8"), made.recovery().replace("\n", "\r\n") + "\r\n")


class SaveRemotesTest(TempDirTest):
    def test_how_the_configuration_is_opened_is_saved_alone_and_refused_once_the_file_changed(self):
        store = ConfigStore(self.tmp / "Config" / "mirrorhold.json")
        job = new_job("Recipes", SOURCE, [RemoteEndpoint("cloud", "Backups")])
        store.save(StoreContents(jobs=(job,), preferences=Preferences(remotes=RemoteSettings(str(self.tmp / "r.conf")))))
        session = GuiSession(store.path, volume_source=FixedVolumeSource(()), sync_roots=())
        session.load()
        self.assertEqual(session.save_refusal(), "")
        settings = RemoteSettings(str(self.tmp / "r.conf"), Unlock.REMEMBERED)
        session.save_remotes(settings)
        self.assertIsNone(session.automation, "no job changed, so the scheduled tasks are left alone")
        saved = store.load().contents
        self.assertEqual((saved.preferences.remotes, saved.jobs), (settings, (job,)))
        store.save(replace(saved, jobs=()))   # another program saves meanwhile
        self.assertEqual(session.save_refusal(), CHANGED_SINCE)
        with self.assertRaises(StoreConflict):
            session.save_remotes(RemoteSettings(str(self.tmp / "r.conf")))


class EngineCountTest(unittest.TestCase):
    def test_the_wait_for_the_windows_engines_ends_once_every_one_counted_has_ended(self):
        self.assertEqual(engines_in_use(), 0)
        held, release = threading.Event(), threading.Event()

        def hold():
            with engine_in_use():
                held.set()
                release.wait(5)

        thread = threading.Thread(target=hold)
        thread.start()
        self.assertTrue(held.wait(5))
        self.assertEqual(engines_in_use(), 1)
        threading.Timer(0.3, release.set).start()
        began = time.monotonic()
        until_no_engine(poll=0.02)
        self.assertGreaterEqual(time.monotonic() - began, 0.2)
        self.assertEqual(engines_in_use(), 0)
        thread.join(5)


@needs_engine
class EncryptWindowEngineTest(TempDirTest):
    """The window's work against the pinned engine, on a throwaway configuration holding a
    local remote and one that encrypts a folder of it."""

    def setUp(self):
        super().setUp()
        (self.tmp / "cryptbase").mkdir()
        self.configuration = self.tmp / "throwaway.conf"
        obscured = run_engine(ENGINE, ["obscure", "loopback-crypt-pass"]).stdout.strip()
        self.configuration.write_text(
            "[loc]\ntype = local\n\n"
            f"[enc]\ntype = crypt\nremote = loc:{(self.tmp / 'cryptbase').as_posix()}\npassword = {obscured}\n",
            encoding="utf-8")
        self.store = ConfigStore(self.tmp / "Config" / "mirrorhold.json")
        self.store.save(StoreContents(preferences=Preferences(remotes=RemoteSettings(str(self.configuration)))))
        self.session = GuiSession(self.store.path, volume_source=FixedVolumeSource(()), sync_roots=())
        self.session.load()
        self.area = (self.tmp / "cloud").as_posix()
        self.steps = []

    def request(self, *, name="loc-encrypted", over=None, lock=None, passwords=None):
        over = over or RemoteEndpoint("loc", self.area)
        return Request(over, name, RemoteEndpoint(name, "Recipes"), passwords, lock)

    def make(self, request, *, save=None, access=None, save_refusal=None):
        """*Make it* as the window runs it, the window's session ``access`` open beside it."""

        def quiet():
            self.steps.append("quiet")
            if access is not None:
                access.close()

        def keep(settings):
            self.steps.append("save")
            (save or self.session.save_remotes)(settings)

        return make_remote(request, self.session.contents.preferences, self.store.path, self.session.contents.jobs,
                           quiet=quiet, save=keep, save_refusal=save_refusal or self.session.save_refusal,
                           say=self.steps.append)

    def lock_with_a_command(self):
        script = self.tmp / "pass word" / "unlock.py"
        script.parent.mkdir()
        script.write_text(f"import sys\nsys.stdout.write({CONFIG_PASS!r} + '\\n')\n", encoding="utf-8")
        command = (sys.executable, str(script))
        result = run_engine(ENGINE, ["config", "encryption", "set"],
                            configuration=Configuration(self.configuration, command), timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.session.save_remotes(RemoteSettings(str(self.configuration), Unlock.COMMAND, command))
        return command

    def encodes_in_base32768(self, name):
        with open_session(self.session.contents.preferences, self.store.path) as session:
            return [len(n) for n in session.encoded(RemoteRoot(name, ""), ["mirrorhold"])] == [9]

    def test_the_window_asks_once_per_remote_whether_it_encrypts(self):
        access = RemoteAccess(self.session.contents.preferences, self.store.path)
        try:
            self.assertEqual(access.open(), ("loc", "enc"))
            self.assertEqual(engines_in_use(), 1, "the session is counted while its engine lives")
            self.assertEqual((access.encrypts("loc"), access.encrypts("enc")), (False, True))
        finally:
            access.close()
        self.assertEqual(engines_in_use(), 0)
        with self.assertRaises(RemoteSetupError):
            access.encrypts("loc")
        ask_setup(self.session.contents.preferences, self.store.path, [RemoteEndpoint("loc", self.area)])
        self.assertEqual(engines_in_use(), 0, "a look counted while it runs is let go")

    def test_the_opening_check_says_whether_the_file_is_locked_and_what_the_engine_refuses(self):
        preferences, jobs = self.session.contents.preferences, self.session.contents.jobs
        draft = replace(new_draft("loc", "Recipes"), over=self.area)
        self.assertEqual(opening_check(preferences, self.store.path, jobs, draft, ()), (False, ""))
        Path(self.area).mkdir()
        (Path(self.area) / "kept.txt").write_text("kept", encoding="utf-8")
        locked, problem = opening_check(preferences, self.store.path, jobs, draft, ())
        self.assertFalse(locked)
        self.assertTrue(problem.startswith(f"loc:{self.area} holds files already"), problem)
        self.assertEqual(opening_check(preferences, self.store.path, jobs, replace(draft, over=""), ()), (False, ""),
                         "what the job file alone refuses is the fields' to say")
        self.assertEqual(opening_check(preferences, self.store.path, jobs, replace(draft, remote="enc"), ())[1],
                         "enc encrypts already: choose it as the destination's remote.")
        missing = replace(preferences, remotes=RemoteSettings())
        self.assertEqual(opening_check(missing, self.store.path, jobs, draft, ()),
                         (None, "Name the rclone configuration in File > Preferences first."))

    @needs_windows
    def test_make_it_ends_the_windows_engine_then_locks_saves_and_makes_the_remote(self):
        access = RemoteAccess(self.session.contents.preferences, self.store.path)
        access.open()
        outcome = self.make(self.request(lock=encrypt.Lock(Unlock.REMEMBERED, CONFIG_PASS)), access=access)
        self.assertEqual(outcome.refusal, "")
        self.assertTrue(outcome.locked)
        self.assertEqual(self.steps, [ENDING, "quiet", CHECKING.format(remote="loc"), LOCKING, "save", MAKING])
        with self.assertRaises(RemoteSetupError):
            access.folders(RemoteEndpoint("loc", ""))       # the window's session ended first
        made = outcome.made
        self.assertEqual((made.name, made.over), ("loc-encrypted", RemoteEndpoint("loc", self.area)))
        self.assertEqual((len(made.password), len(made.salt)), (32, 32))
        self.assertTrue(self.configuration.read_bytes().startswith(b"# Encrypted rclone configuration File"))
        saved = self.store.load().contents.preferences.remotes
        self.assertEqual((saved.unlock, saved.unlock_command), (Unlock.REMEMBERED, ()))
        self.assertEqual(self.session.contents.preferences.remotes, saved)
        self.assertEqual(seal.remembered(runtime_layout(self.store.path).remote_password), CONFIG_PASS.encode())
        for secret in (made.password, made.salt, CONFIG_PASS):
            self.assertNotIn(secret, self.store.path.read_text(encoding="utf-8"))
        self.assertTrue(self.encodes_in_base32768("loc-encrypted"))

    def test_a_refusal_before_the_lock_leaves_the_configuration_as_it_was(self):
        before = self.configuration.read_bytes()
        Path(self.area).mkdir()
        (Path(self.area) / "kept.txt").write_text("kept", encoding="utf-8")
        outcome = self.make(self.request(lock=encrypt.Lock(Unlock.REMEMBERED, CONFIG_PASS)))
        self.assertIsNone(outcome.made)
        self.assertIs(outcome.locked, False)
        self.assertIn("holds files already, whose names the encrypted remote would read", outcome.refusal)
        self.assertNotIn("save", self.steps)
        self.assertNotIn(LOCKING, self.steps)
        self.assertEqual(self.configuration.read_bytes(), before)
        self.assertFalse(runtime_layout(self.store.path).remote_password.exists())

    def test_a_job_file_that_could_not_be_saved_now_leaves_the_configuration_unlocked(self):
        before = self.configuration.read_bytes()
        outcome = self.make(self.request(lock=encrypt.Lock(Unlock.REMEMBERED, CONFIG_PASS)),
                            save_refusal=lambda: CHANGED_SINCE)
        self.assertEqual((outcome.made, outcome.locked), (None, False))
        self.assertEqual(outcome.refusal, NOT_SAVEABLE.format(why=CHANGED_SINCE))
        self.assertNotIn(LOCKING, self.steps)
        self.assertEqual(self.configuration.read_bytes(), before)
        self.assertFalse(runtime_layout(self.store.path).remote_password.exists())

    def test_an_unlocked_configuration_with_no_lock_chosen_is_not_locked_and_says_so(self):
        before = self.configuration.read_bytes()
        outcome = self.make(self.request())
        self.assertEqual((outcome.made, outcome.refusal, outcome.locked), (None, LOCK_FIRST, False))
        self.assertEqual(self.configuration.read_bytes(), before)

    def test_a_configuration_locked_already_is_not_locked_again_and_passwords_typed_are_used(self):
        command = self.lock_with_a_command()
        outcome = self.make(self.request(name="typed", lock=encrypt.Lock(Unlock.REMEMBERED, "never used"),
                                         passwords=("first one", "second one")))
        self.assertEqual(outcome.refusal, "")
        self.assertNotIn(LOCKING, self.steps)
        self.assertEqual((outcome.made.password, outcome.made.salt), ("first one", "second one"))
        self.assertEqual(self.store.load().contents.preferences.remotes.unlock_command, command)
        self.assertTrue(self.encodes_in_base32768("typed"))

    def test_a_lock_whose_settings_cannot_be_saved_says_the_file_is_locked_and_makes_nothing(self):
        script = self.tmp / "unlock.py"
        script.write_text(f"import sys\nsys.stdout.write({CONFIG_PASS!r} + '\\n')\n", encoding="utf-8")

        def refuse(settings):
            raise StoreConflict("the job file changed since this window read it")

        outcome = self.make(self.request(lock=encrypt.Lock(Unlock.COMMAND, command=(sys.executable, str(script)))),
                            save=refuse)
        self.assertIsNone(outcome.made)
        self.assertIs(outcome.locked, True)
        self.assertEqual(outcome.refusal, "The configuration is locked, but the job file could not be saved to say how "
                                          "it is opened (the job file changed since this window read it): choose how "
                                          "it is opened in File > Preferences.")
        self.assertTrue(self.configuration.read_bytes().startswith(b"# Encrypted rclone configuration File"))
        self.assertNotIn(MAKING, self.steps)
        self.assertNotIn("loc-encrypted", run_engine(ENGINE, ["listremotes"], configuration=Configuration(
            self.configuration, (sys.executable, str(script))), timeout=60).stdout)


if __name__ == "__main__":
    unittest.main()
