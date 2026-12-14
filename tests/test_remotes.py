"""Remote destinations as the job contract, the command line and the preferences know them:
the remembered password's seal, the unlock command the engine runs, what the engine says of
a remote folder, and the commands that set a remote destination up — none of which runs a
backup onto one.

Remotes are the pinned engine's local and encrypting backends, and a WebDAV remote whose
server does not run, named in a throwaway configuration in each test's temporary folder
whose secrets are invented: nothing reaches the internet, and the user's configuration is
never named. Every command names a store in the test's folder."""
import io
import json
import os
import socket
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

from support import TempDirTest, volume
from test_engine_contract import ENGINE, needs_engine

from mirrorhold import exchange
from mirrorhold.cli import EXIT_OK, EXIT_REFUSED, main
from mirrorhold.endpoints.volumes import FixedVolumeSource
from mirrorhold.engine.rclone import Configuration, run_engine
from mirrorhold.engine.remote import unreachable
from mirrorhold.invocation import unlock_command, windowless_interpreter
from mirrorhold.jobs.model import Unlock
from mirrorhold.jobs.store import SCHEMA_VERSION, ConfigStore
from mirrorhold.locations import PROJECT_ROOT, runtime_layout
from mirrorhold.remotes import reach, seal
from mirrorhold.remotes.facts import Reach, SetupState
from mirrorhold.remotes.reach import gather
from mirrorhold.storage.destination import StorageError
from mirrorhold.storage.remote import RemoteStorage

WINDOWS = sys.platform == "win32"
needs_windows = unittest.skipUnless(WINDOWS, "Windows' data protection")
CONFIG_PASS = "invented-config-pass"


def closed_port() -> int:
    """A loopback port nothing listens on."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@needs_windows
class SealTest(TempDirTest):
    def test_a_password_is_sealed_read_back_and_forgotten(self):
        path = self.tmp / "remote-password.dpapi"
        seal.remember(path, "pässword with spaces")
        self.assertEqual(seal.remembered(path), "pässword with spaces".encode("utf-8"))
        self.assertNotIn("password".encode("utf-8"), path.read_bytes())
        seal.remember(path, "another")
        self.assertEqual(seal.remembered(path), b"another")
        self.assertTrue(seal.forget(path))
        self.assertFalse(path.exists())
        with self.assertRaisesRegex(seal.SealError, "no password is remembered"):
            seal.remembered(path)

    def test_a_seal_that_was_altered_is_refused(self):
        path = self.tmp / "remote-password.dpapi"
        seal.remember(path, "invented")
        data = bytearray(path.read_bytes())
        data[-1] ^= 0xFF
        path.write_bytes(bytes(data))
        with self.assertRaisesRegex(seal.SealError, "Windows refused to open it"):
            seal.remembered(path)

    def test_an_empty_password_or_one_with_a_line_break_is_never_sealed(self):
        path = self.tmp / "remote-password.dpapi"
        for password in ("", "two\nlines", "carriage\rreturn"):
            with self.subTest(password=password):
                with self.assertRaises(seal.SealError):
                    seal.remember(path, password)
                self.assertFalse(path.exists())


class UnlockCommandTest(unittest.TestCase):
    def test_the_command_names_this_copy_and_the_store_and_needs_no_working_folder(self):
        store = Path("Config") / "mirrorhold.json"
        program, isolated, flag, code = unlock_command(store)
        self.assertEqual((program, isolated, flag), (str(windowless_interpreter()), "-I", "-c"))
        self.assertIn(repr(str(PROJECT_ROOT)), code)
        self.assertIn(repr(os.path.abspath(store)), code)
        self.assertIn("'unlock'", code)
        self.assertNotIn("'--seal'", code)
        tried = Path("C:/Config/remote-password.bin.0123456789ab.trial")
        self.assertIn(f"'unlock', '--seal', {str(tried)!r}", unlock_command(store, sealed=tried)[3])


class SealPresenceTest(TempDirTest):
    """A seal not there for the moment a new one is renamed over it is looked for again, by
    an activity asking whether one is remembered and by the unlock reading it."""

    def missing_once(self, target):
        real, missed = exchange.open_shared, []

        def opening(path):
            if Path(path) == Path(target) and not missed:
                missed.append(path)
                raise FileNotFoundError(2, "renamed over", str(path))
            return real(path)
        return mock.patch.object(exchange, "open_shared", side_effect=opening), missed

    @needs_windows
    def test_a_seal_met_as_a_new_one_is_renamed_over_it_is_read(self):
        path = self.tmp / "remote-password.bin"
        seal.remember(path, "pässword")
        patched, missed = self.missing_once(path)
        with patched:
            self.assertEqual(seal.remembered(path), "pässword".encode("utf-8"))
        self.assertEqual(len(missed), 1)

    def test_a_seal_that_appears_while_it_is_looked_for_is_present(self):
        path = self.tmp / "remote-password.bin"
        self.assertFalse(seal.present(path))
        appearing = threading.Timer(0.05, path.write_bytes, (b"sealed",))
        appearing.start()
        self.addCleanup(appearing.join)
        self.assertTrue(seal.present(path))

    @needs_windows
    def test_a_password_on_trial_is_taken_up_whole(self):
        path = self.tmp / "remote-password.bin"
        seal.remember(path, "before")
        tried = seal.trial(path)
        self.assertEqual((tried.parent, tried.name.startswith(path.name), tried.suffix), (path.parent, True, ".trial"))
        seal.remember(tried, "after")
        self.assertEqual(seal.remembered(path), b"before", "a password on trial is not the remembered one")
        seal.take_up(tried, path)
        self.assertEqual(seal.remembered(path), b"after")

    def test_a_trial_a_process_left_is_swept_once_stale_and_a_trial_at_work_is_not(self):
        path = self.tmp / "remote-password.bin"
        left = seal.trial(path)
        left.write_bytes(b"sealed")
        written = left.stat().st_mtime
        seal.sweep_trials(path, now=written + seal.STALE_TRIAL_SECONDS - 1)
        self.assertTrue(left.exists(), "a trial at work")
        seal.sweep_trials(path, now=written + seal.STALE_TRIAL_SECONDS)
        self.assertFalse(left.exists())

    def test_a_seal_being_replaced_is_never_kept_as_none(self):
        path = self.tmp / "remote-password.bin"
        path.write_bytes(b"sealed")
        patched, missed = self.missing_once(path)
        with patched:
            self.assertEqual(seal.kept(path), b"sealed")
        self.assertEqual((len(missed), seal.kept(self.tmp / "none.bin")), (1, None))


@needs_engine
class RemoteCommandTest(TempDirTest):
    """The commands that set up and look at a remote destination, in process against a
    volume mapped onto the test's folder and remotes of a throwaway configuration."""

    def setUp(self):
        super().setUp()
        self.vol_d = self.tmp / "volD"
        (self.vol_d / "Work").mkdir(parents=True)
        (self.vol_d / "Work" / "a.txt").write_text("a", encoding="utf-8")
        self.volumes = FixedVolumeSource((volume(1, mounts=(str(self.vol_d) + "\\",), label="D"),))
        self.store_path = self.tmp / "Config" / "mirrorhold.json"
        self.remote_dir = self.tmp / "remote"
        self.remote_dir.mkdir()
        (self.tmp / "cryptbase").mkdir()
        self.configuration = self.tmp / "throwaway.conf"
        obscured = run_engine(ENGINE, ["obscure", "loopback-crypt-pass"]).stdout.strip()
        self.configuration.write_text(
            "[loc]\ntype = local\n\n"
            f"[enc]\ntype = crypt\nremote = loc:{(self.tmp / 'cryptbase').as_posix()}\npassword = {obscured}\n\n"
            f"[dav]\ntype = webdav\nurl = http://127.0.0.1:{closed_port()}/\nvendor = rclone\n", encoding="utf-8")
        self.folder = (self.remote_dir / "Work").as_posix()
        self.asked = []

    def cli(self, *args, password=None):
        out, err = io.StringIO(), io.StringIO()

        def ask(prompt):
            self.asked.append(prompt)
            return password

        code = main(["--store", str(self.store_path), *args], volume_source=self.volumes, sync_roots=(), out=out,
                    err=err, ask_password=ask)
        return code, out.getvalue(), err.getvalue()

    def configured(self):
        code, out, err = self.cli("remotes", "--configuration", str(self.configuration))
        self.assertEqual(code, EXIT_OK, out + err)
        return out

    def add(self, *destinations):
        args = ["add", "Work", "--source", str(self.vol_d / "Work"), "--no-survey"]
        for d in destinations:
            args += ["--remote-dest", d] if ":" in d and not d[1:2] == ":" else ["--dest", d]
        return self.cli(*args)

    def encrypt_configuration(self):
        script = self.tmp / "pass word" / "unlock.py"
        script.parent.mkdir()
        script.write_text(f"import sys\nsys.stdout.write({CONFIG_PASS!r} + '\\n')\n", encoding="utf-8")
        result = run_engine(ENGINE, ["config", "encryption", "set"],
                            configuration=Configuration(self.configuration, (sys.executable, str(script))),
                            timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("type = local", self.configuration.read_text(encoding="utf-8"))

    def test_a_remote_destination_is_added_listed_validated_and_resolved(self):
        out = self.configured()
        self.assertIn(f"configuration  {self.configuration}", out)
        self.assertIn("unlock         none", out)
        self.assertIn("remotes        loc, enc, dav", out)
        code, out, err = self.add(f"loc:{self.folder}")
        self.assertEqual(code, EXIT_OK, out + err)
        self.assertIn("NOTICE [destination-not-encrypted] destination 1: this remote does not encrypt: the service, "
                      "and anyone signed in to its account, can read every file and its name", out)
        doc = json.loads(self.store_path.read_text(encoding="utf-8"))
        self.assertEqual(doc["schema_version"], SCHEMA_VERSION)
        self.assertEqual(doc["jobs"][0]["destinations"][0]["endpoint"], {"remote": "loc", "folder": self.folder})
        self.assertEqual(doc["preferences"]["remotes"],
                         {"configuration": str(self.configuration), "unlock": "none", "unlock_command": []})
        self.assertIn(f"    destination 1 loc:{self.folder} (remote)", self.cli("jobs")[1])
        self.assertIn(f"destination 1: remote loc:{self.folder} - reachable; marker missing",
                      self.cli("resolve", "Work")[1])
        self.assertEqual(self.cli("validate", "Work")[0], EXIT_OK)

    def test_an_encrypting_remote_has_no_notice_and_a_drive_destination_beside_it_stays_as_it_is(self):
        self.configured()
        (self.vol_d / "Backup").mkdir()
        code, out, err = self.add(str(self.vol_d / "Backup"), "enc:Work")
        self.assertEqual(code, EXIT_OK, out + err)
        self.assertNotIn("destination-not-encrypted", out)
        doc = json.loads(self.store_path.read_text(encoding="utf-8"))
        first, second = (d["endpoint"] for d in doc["jobs"][0]["destinations"])
        self.assertEqual((sorted(first), second), (["path", "volume"], {"remote": "enc", "folder": "Work"}))

    def test_a_job_naming_a_remote_is_refused_with_no_configuration_or_an_unknown_remote(self):
        code, out, _ = self.add(f"loc:{self.folder}")
        self.assertEqual(code, EXIT_REFUSED)
        self.assertIn("REFUSED [remote-configuration-missing] destination 1: no rclone configuration is set", out)
        self.configured()
        code, out, _ = self.add("elsewhere:Work")
        self.assertEqual(code, EXIT_REFUSED)
        self.assertIn("REFUSED [remote-unknown] destination 1: the rclone configuration holds no remote named "
                      "'elsewhere'", out)
        self.assertFalse(self.store_path.exists() and json.loads(self.store_path.read_text(encoding="utf-8"))["jobs"])

    def test_a_file_where_the_folder_is_named_is_refused_and_resolved_as_one(self):
        self.configured()
        self.assertEqual(self.add(f"loc:{self.folder}")[0], EXIT_OK)
        (self.remote_dir / "Work").write_text("a file", encoding="utf-8")
        self.assertIn(f"destination 1: remote loc:{self.folder} - reachable; a file, not a folder, stands there",
                      self.cli("resolve", "Work")[1])
        code, out, _ = self.cli("validate", "Work")
        self.assertEqual(code, EXIT_REFUSED)
        self.assertIn("REFUSED [destination-not-a-folder] destination 1: this is a file", out)

    def test_a_remote_that_stops_answering_as_its_marker_is_read_is_resolved_as_the_remote(self):
        self.configured()
        self.assertEqual(self.add(f"loc:{self.folder}")[0], EXIT_OK)
        unanswered = StorageError("the sync engine did not answer: invented")
        with mock.patch.object(RemoteStorage, "read_file", autospec=True, side_effect=unanswered), \
                mock.patch.object(RemoteStorage, "entry", autospec=True, side_effect=unanswered):
            out = self.cli("resolve", "Work")[1]
        self.assertIn(f"destination 1: remote loc:{self.folder} - stopped answering: the sync engine did not answer: "
                      "invented\n", out)

    def test_a_remote_whose_server_does_not_answer_waits_and_says_why(self):
        """MEASURED: a WebDAV remote whose server does not run fails with the network's own
        reason, which ``unreachable`` reads as the service not reached."""
        self.configured()
        code, out, err = self.add("dav:Work")
        self.assertEqual(code, EXIT_OK, out + err)
        self.assertIn("NOTICE [remote-unreachable] destination 1: dav:Work cannot be reached: ", out)
        line = next(x for x in self.cli("resolve", "Work")[1].splitlines() if x.startswith("destination 1"))
        self.assertTrue(line.startswith("destination 1: remote dav:Work - cannot be reached: "), line)
        self.assertTrue(unreachable(line), line)

    def test_a_locked_configuration_says_why_and_a_remembered_password_unlocks_it(self):
        """MEASURED: the engine runs this copy's ``unlock`` command on the windowless
        interpreter as the password command, from no particular folder, and it unlocks the
        configuration; a wrong password is never remembered."""
        self.encrypt_configuration()
        code, out, err = self.cli("remotes", "--configuration", str(self.configuration))
        self.assertEqual(code, EXIT_REFUSED)
        self.assertIn("the configuration cannot be opened: the configuration", err)
        self.assertIn("password", err)
        code, _, err = self.cli("password", "set", password="not the password")
        self.assertEqual(code, EXIT_REFUSED)
        self.assertIn("the configuration could not be opened with this password, so it was not remembered", err)
        layout = runtime_layout(self.store_path)
        self.assertFalse(layout.remote_password.exists())
        code, out, err = self.cli("password", "set", password=CONFIG_PASS)
        self.assertEqual(code, EXIT_OK, out + err)
        self.assertIn(f"Password of the rclone configuration {self.configuration} (not shown): ", self.asked)
        self.assertIn("Remembered for your Windows account only. Keep it somewhere else too", out)
        store = ConfigStore(self.store_path).load().contents.preferences.remotes
        self.assertEqual((store.unlock, store.unlock_command), (Unlock.REMEMBERED, ()))
        self.assertNotIn(CONFIG_PASS, self.store_path.read_text(encoding="utf-8"))
        self.assertIn("unlock         the remembered password", self.cli("remotes")[1])
        self.assertEqual(self.add(f"loc:{self.folder}")[0], EXIT_OK)
        self.assertIn("reachable; marker missing", self.cli("resolve", "Work")[1])
        code, out, _ = self.cli("password", "clear")
        self.assertEqual(code, EXIT_OK)
        self.assertIn("the remembered password was removed; the configuration is now opened with no unlock", out)
        self.assertFalse(layout.remote_password.exists())
        self.assertIn("the configuration cannot be opened", self.cli("resolve", "Work")[1])

    def test_a_new_password_whose_seal_fails_its_read_back_leaves_the_remembered_one(self):
        """The engine runs the unlock command in a process of its own, out of reach of the
        stub, so the configuration opening afterwards is opened by the password kept."""
        self.configured()
        self.encrypt_configuration()
        layout = runtime_layout(self.store_path)
        self.assertEqual(self.cli("password", "set", password=CONFIG_PASS)[0], EXIT_OK)
        kept = layout.remote_password.read_bytes()
        unreadable = seal.SealError("Windows refused to open it: invented (13)")
        with mock.patch.object(seal, "unseal", side_effect=unreadable):
            code, _, err = self.cli("password", "set", password="another password")
        self.assertEqual(code, EXIT_REFUSED)
        self.assertIn("the password was not remembered: the sealed password could not be read back", err)
        self.assertEqual(layout.remote_password.read_bytes(), kept)
        store = ConfigStore(self.store_path).load().contents.preferences.remotes
        self.assertIs(store.unlock, Unlock.REMEMBERED)
        self.assertEqual(self.add(f"loc:{self.folder}")[0], EXIT_OK)
        self.assertIn("reachable; marker missing", self.cli("resolve", "Work")[1])

    def test_a_password_on_trial_never_reaches_an_activity_unlocking_meanwhile(self):
        """The new password is tried from a seal of its own: while the configuration is opened
        with it the remembered file holds the password remembered before, and a password that
        does not open the configuration never touches that file."""
        self.configured()
        self.encrypt_configuration()
        layout = runtime_layout(self.store_path)
        self.assertEqual(self.cli("password", "set", password=CONFIG_PASS)[0], EXIT_OK)
        kept = layout.remote_password.read_bytes()
        real, trials = reach.open_session, []

        def opening(preferences, store_path, **options):
            if options.get("sealed") is not None:
                trials.append(layout.remote_password.read_bytes())
            return real(preferences, store_path, **options)

        with mock.patch.object(reach, "open_session", side_effect=opening):
            code, _, err = self.cli("password", "set", password="not the password")
        self.assertEqual(code, EXIT_REFUSED, err)
        self.assertEqual(trials, [kept], "tried once, the remembered file as it was")
        self.assertEqual(layout.remote_password.read_bytes(), kept)
        self.assertEqual(list(layout.root.glob("*.trial")), [], "no password on trial is left behind")

    def test_the_unlock_command_prints_the_remembered_password_alone(self):
        layout = runtime_layout(self.store_path)
        layout.root.mkdir(parents=True)
        seal.remember(layout.remote_password, "pässword")
        result = subprocess.run(unlock_command(self.store_path), capture_output=True, cwd=self.tmp, timeout=60,
                                stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual((result.returncode, result.stdout), (0, "pässword\n".encode("utf-8")), result.stderr)
        tried = seal.trial(layout.remote_password)
        seal.remember(tried, "on trial")
        result = subprocess.run(unlock_command(self.store_path, sealed=tried), capture_output=True, cwd=self.tmp,
                                timeout=60, stdin=subprocess.DEVNULL,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual((result.returncode, result.stdout), (0, b"on trial\n"), result.stderr)
        seal.forget(tried)
        seal.forget(layout.remote_password)
        result = subprocess.run(unlock_command(self.store_path), capture_output=True, cwd=self.tmp, timeout=60,
                                stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual((result.returncode, result.stdout), (EXIT_REFUSED, b""))

    def test_a_configuration_that_is_not_encrypted_has_no_password_to_remember(self):
        self.configured()
        code, _, err = self.cli("password", "set", password="anything")
        self.assertEqual(code, EXIT_REFUSED)
        self.assertIn("opens without a password: it is not encrypted, so there is no password to remember", err)
        self.assertEqual(self.asked, [])
        self.assertFalse(runtime_layout(self.store_path).remote_password.exists())

    def test_choosing_another_unlock_or_another_configuration_forgets_the_remembered_password(self):
        self.configured()
        layout = runtime_layout(self.store_path)
        code, _, err = self.cli("remotes", "--unlock", "remembered")
        self.assertEqual(code, EXIT_REFUSED)
        self.assertIn("no password is remembered for this job file", err)
        self.assertIn("--unlock-command needs the command", self.cli("remotes", "--unlock-command")[2])
        self.encrypt_configuration()
        self.assertEqual(self.cli("password", "set", password=CONFIG_PASS)[0], EXIT_OK)
        script = str(self.tmp / "pass word" / "unlock.py")
        code, out, err = self.cli("remotes", "--unlock-command", sys.executable, script)
        self.assertEqual(code, EXIT_OK, out + err)
        self.assertIn("the remembered password was removed", out)
        self.assertIn("unlock         command: ", out)
        self.assertIn("remotes        loc, enc, dav", out)
        self.assertFalse(layout.remote_password.exists())
        settings = ConfigStore(self.store_path).load().contents.preferences.remotes
        self.assertEqual((settings.unlock, settings.unlock_command), (Unlock.COMMAND, (sys.executable, script)))
        self.assertEqual(self.cli("password", "set", password=CONFIG_PASS)[0], EXIT_OK)
        other = self.tmp / "other.conf"
        other.write_text("[loc]\ntype = local\n", encoding="utf-8")
        code, _, err = self.cli("remotes", "--configuration", str(other), "--unlock", "remembered")
        self.assertEqual(code, EXIT_REFUSED)
        self.assertIn("the remembered password is the previous configuration's", err)
        self.assertTrue(layout.remote_password.exists())
        code, out, err = self.cli("remotes", "--configuration", str(other))
        self.assertEqual(code, EXIT_OK, out + err)
        self.assertIn("the remembered password was removed", out)
        self.assertIn("unlock         none", out)
        self.assertFalse(layout.remote_password.exists())

    def test_gather_reports_each_folder_reached_and_a_configuration_not_named(self):
        self.configured()
        preferences = ConfigStore(self.store_path).load().contents.preferences
        from mirrorhold.endpoints.endpoint import RemoteEndpoint
        here, there = RemoteEndpoint("loc", self.folder), RemoteEndpoint("dav", "x")
        setup = gather(preferences, self.store_path, [here, there])
        self.assertEqual((setup.state, setup.remotes), (SetupState.READY, ("loc", "enc", "dav")))
        self.assertEqual(setup.facts[here].reach, Reach.REACHED)
        self.assertFalse(setup.facts[here].features.encrypted)
        self.assertEqual(setup.facts[there].reach, Reach.UNREACHABLE)
        from dataclasses import replace
        missing = replace(preferences, remotes=replace(preferences.remotes, configuration=None))
        self.assertEqual(gather(missing, self.store_path, [here]).state, SetupState.MISSING)

    # --- an encrypted remote made on request -------------------------------------------

    def answers(self, *typed):
        """An ``ask_password`` that answers each prompt with the next of ``typed``."""
        left = list(typed)

        def ask(prompt):
            self.asked.append(prompt)
            return left.pop(0)
        return ask

    def encrypt(self, *args, ask=None):
        out, err = io.StringIO(), io.StringIO()
        code = main(["--store", str(self.store_path), "encrypt", *args], volume_source=self.volumes, sync_roots=(),
                    out=out, err=err, ask_password=ask or self.answers())
        return code, out.getvalue(), err.getvalue()

    def opened(self) -> Configuration:
        """The configuration as the job file now says it is opened."""
        from mirrorhold.remotes.reach import configuration_for
        return configuration_for(ConfigStore(self.store_path).load().contents.preferences.remotes, self.store_path)

    @staticmethod
    def recovery_command(out: str):
        """The rclone command the recovery details print, split as PowerShell splits it."""
        line = next(line.strip() for line in out.splitlines() if line.strip().startswith(".\\rclone.exe "))
        words, word, quoted, i, text = [], "", False, 0, line[len(".\\rclone.exe "):]
        while i < len(text):
            c = text[i]
            if quoted and c == "'" and text[i + 1:i + 2] == "'":
                word, i = word + "'", i + 2
                continue
            if c == "'":
                quoted = not quoted
            elif c == " " and not quoted:
                if word:
                    words.append(word)
                word = ""
            else:
                word += c
            i += 1
        return words + ([word] if word else [])

    @needs_windows
    def test_an_encrypted_remote_is_made_in_a_configuration_it_locks_first(self):
        self.configured()
        before = self.configuration.read_bytes()
        area = (self.tmp / "cloud").as_posix()
        code, _, err = self.encrypt(f"loc:{area}")
        self.assertEqual(code, EXIT_REFUSED)
        self.assertIn("the rclone configuration is not locked: rclone keeps an encrypted remote's passwords only "
                      "obscured", err)
        self.assertIn("--lock remembered", err)
        code, _, err = self.encrypt("nowhere:Here", "--lock", "remembered", ask=self.answers(CONFIG_PASS, CONFIG_PASS))
        self.assertEqual(code, EXIT_REFUSED)
        self.assertIn("the rclone configuration holds no remote named 'nowhere'", err)
        self.assertEqual(self.asked, [], "nothing is asked for, and nothing locked, for a remote that cannot be made")
        self.assertEqual(self.configuration.read_bytes(), before)
        code, out, err = self.encrypt(f"loc:{area}", "--lock", "remembered",
                                      ask=self.answers(CONFIG_PASS, CONFIG_PASS))
        self.assertEqual(code, EXIT_OK, out + err)
        self.assertEqual(self.asked, [f"New password of the rclone configuration {self.configuration} (not shown): ",
                                      "The same again (not shown): "])
        self.assertIn("the configuration is locked; it is opened with the remembered password", out)
        self.assertIn(seal.REMINDER, out)
        self.assertIn(f"The encrypted remote loc-encrypted, in the rclone configuration {self.configuration}:", out)
        self.assertIn(f"  lies over       loc:{area}", out)
        self.assertIn("  names           encrypted, folder names too, in base32768", out)
        password = next(l.split()[-1] for l in out.splitlines() if l.startswith("  password "))
        salt = next(l.split()[-1] for l in out.splitlines() if l.startswith("  salt password "))
        self.assertEqual((len(password), len(salt)), (32, 32))
        self.assertNotEqual(password, salt)
        text = self.configuration.read_bytes()
        self.assertTrue(text.startswith(b"# Encrypted rclone configuration File"))
        for secret in (password, salt, CONFIG_PASS):
            self.assertNotIn(secret.encode(), text)
            self.assertNotIn(secret, self.store_path.read_text(encoding="utf-8"))
        layout = runtime_layout(self.store_path)
        self.assertEqual(seal.remembered(layout.remote_password), CONFIG_PASS.encode())
        self.assertEqual(list(layout.root.glob("*.trial")), [], "no password on trial is left behind")
        settings = ConfigStore(self.store_path).load().contents.preferences.remotes
        self.assertEqual((settings.unlock, settings.unlock_command), (Unlock.REMEMBERED, ()))
        self.assertIn("remotes        loc, enc, dav, loc-encrypted", self.cli("remotes")[1])
        code, out, err = self.add("loc-encrypted:Work")
        self.assertEqual(code, EXIT_OK, out + err)
        self.assertNotIn("destination-not-encrypted", out)
        from mirrorhold.engine.rclone import RemoteRoot
        preferences = ConfigStore(self.store_path).load().contents.preferences
        with reach.open_session(preferences, self.store_path) as session:
            self.assertEqual([len(n) for n in session.encoded(RemoteRoot("loc-encrypted", ""), ["mirrorhold"])], [9])

    @needs_windows
    def test_an_encrypted_remote_made_again_from_its_recovery_encrypts_names_alike(self):
        """The recovery details are whole: rclone alone, given them in a configuration of its
        own, makes a remote that encrypts every name as the one made does."""
        self.configured()
        area = (self.tmp / "cloud").as_posix()
        code, out, err = self.encrypt(f"loc:{area}", "--name", "sealed", "--lock", "remembered",
                                      ask=self.answers(CONFIG_PASS, CONFIG_PASS))
        self.assertEqual(code, EXIT_OK, out + err)
        again = self.tmp / "again.conf"
        again.write_text("[loc]\ntype = local\n", encoding="utf-8")
        result = run_engine(ENGINE, self.recovery_command(out), configuration=Configuration(again), timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        names = ["a.txt", "Project Notes", "\u306a\u307e\u3048.docx", "x" * 100]
        made = run_engine(ENGINE, ["backend", "encode", "sealed:", *names], configuration=self.opened(), timeout=60)
        remade = run_engine(ENGINE, ["backend", "encode", "sealed:", *names], configuration=Configuration(again),
                            timeout=60)
        self.assertEqual(made.returncode, 0, made.stderr)
        self.assertEqual(made.stdout, remade.stdout)
        self.assertEqual(len(made.stdout.split()), len(names))

    @needs_windows
    def test_a_configuration_locked_with_a_command_names_the_command_as_its_unlock(self):
        self.configured()
        script = self.tmp / "pass word" / "unlock.py"
        script.parent.mkdir()
        script.write_text(f"import sys\nsys.stdout.write({CONFIG_PASS!r} + '\\n')\n", encoding="utf-8")
        area = (self.tmp / "cloud").as_posix()
        self.assertIn("--lock-command goes with --lock command",
                      self.encrypt(f"loc:{area}", "--lock", "remembered", "--lock-command", "x")[2])
        self.assertIn("--lock command needs the command", self.encrypt(f"loc:{area}", "--lock", "command")[2])
        self.assertIn("--lock-command needs the command", self.encrypt(f"loc:{area}", "--lock-command")[2])
        code, out, err = self.encrypt(f"loc:{area}", "--lock", "command", "--lock-command", sys.executable,
                                      str(script))
        self.assertEqual(code, EXIT_OK, out + err)
        self.assertEqual(self.asked, [])
        self.assertIn("the configuration is locked; it is opened with command: ", out)
        settings = ConfigStore(self.store_path).load().contents.preferences.remotes
        self.assertEqual((settings.unlock, settings.unlock_command), (Unlock.COMMAND, (sys.executable, str(script))))
        self.assertFalse(runtime_layout(self.store_path).remote_password.exists())
        self.assertNotIn("type = local", self.configuration.read_text(encoding="utf-8"))
        code, out, err = self.encrypt(f"loc:{(self.tmp / 'other').as_posix()}", "--name", "second", "--lock",
                                      "remembered")
        self.assertEqual(code, EXIT_OK, out + err)
        self.assertIn("the configuration is locked already", out)
        self.assertEqual(self.asked, [], "a locked configuration's password is not asked for")

    @needs_windows
    def test_what_would_go_wrong_is_refused_and_leaves_the_configuration_as_it_was(self):
        self.configured()
        self.encrypt_configuration()
        self.assertEqual(self.cli("password", "set", password=CONFIG_PASS)[0], EXIT_OK)
        self.assertEqual(self.add(f"loc:{self.folder}")[0], EXIT_OK)
        before = self.configuration.read_bytes()
        area = (self.tmp / "cloud").as_posix()
        refusals = {
            ("enc:Here",): "enc encrypts already: choose it as the destination's remote",
            ("loc:",): "name a folder of loc for the encrypted remote to lie over",
            ("nowhere:Here",): "the rclone configuration holds no remote named 'nowhere'",
            (f"loc:{area}", "--name", "enc"): "the rclone configuration holds a remote named 'enc' already",
            (f"loc:{area}", "--name", "ENC"): "the rclone configuration holds a remote named 'ENC' already",
            (f"loc:{area}", "--name", "loc"): "the encrypted remote needs a name of its own, not loc's",
            (f"loc:{area}", "--name=-dash"): "not a remote's name: '-dash'",
            (f"loc:{self.remote_dir.as_posix()}",): "holds or lies inside destination 1 of job 'Work'",
            (f"loc:{self.folder}/inner",): "holds or lies inside destination 1 of job 'Work'",
            (f"loc:{(self.tmp / 'cryptbase').as_posix()}",): "holds files already",
            (f'loc:{area}/a"b',): "the folder's name holds U+0022 (\")",
        }
        (self.tmp / "cryptbase" / "an earlier file").write_text("x", encoding="utf-8")
        for args, words in refusals.items():
            with self.subTest(args=args):
                code, _, err = self.encrypt(*args)
                self.assertEqual(code, EXIT_REFUSED)
                self.assertIn(words, err)
        same = self.answers("one", "one", "one", "one")
        self.assertIn("the salt password must differ from the password",
                      self.encrypt(f"loc:{area}", "--own-passwords", ask=same)[2])
        self.assertIn("the two passwords typed differ",
                      self.encrypt(f"loc:{area}", "--own-passwords", ask=self.answers("one", "two"))[2])
        self.assertIn("the password holds U+0022 (\"), which the command that makes the remote again could not "
                      "hand rclone whole",
                      self.encrypt(f"loc:{area}", "--own-passwords", ask=self.answers('a"b', 'a"b', "c", "c"))[2])
        self.assertIn("the salt password holds U+005C (\\)",
                      self.encrypt(f"loc:{area}", "--own-passwords", ask=self.answers("a", "a", "c\\", "c\\"))[2])
        self.assertEqual(self.configuration.read_bytes(), before)
        code, out, err = self.encrypt(f"loc:{area}", "--own-passwords",
                                      ask=self.answers("my own", "my own", "and salt", "and salt"))
        self.assertEqual(code, EXIT_OK, out + err)
        self.assertIn("  password        my own", out)
        self.assertIn("  salt password   and salt", out)
        self.assertIn("'password=my own' 'password2=and salt'", out)

    @needs_windows
    def test_the_configuration_is_left_alone_while_an_activity_names_a_remote(self):
        """An engine that read the configuration holds it until it ends (the engine contract's
        measurement), so neither change is made while a run, verification or repair names a
        remote — admitted or waiting — nor while one has not yet said what it claims, or its
        claim cannot be read."""
        from mirrorhold.records.admission import Activity, Claim
        from mirrorhold.remotes import encrypt as encrypting
        from mirrorhold.endpoints.endpoint import RemoteEndpoint
        self.configured()
        before = self.configuration.read_bytes()
        area = (self.tmp / "cloud").as_posix()
        waiting = Activity("r1", "run", "j1", "Recipes", "", "2026-12-13T00:00:00Z", False, False,
                           Claim(writes=(RemoteEndpoint("loc", "Elsewhere"),), remote=False))
        starting = Activity("r4", "repair", "j4", "Photos", "", "2026-12-13T00:00:00Z", False, False, None)
        unreadable = Activity("r2", "verification", "j2", "", "", "2026-12-13T00:00:00Z", True, False, None,
                              readable=False)
        for activity, words in ((waiting, "the run of 'Recipes' is in progress, and may reach a remote through the "
                                          "rclone configuration"),
                                (starting, "the repair of 'Photos' is in progress"),
                                (unreadable, "an activity whose status cannot be read now is in progress")):
            with self.subTest(activity=activity.run_id):
                with mock.patch.object(encrypting, "activities_in_progress", return_value=[activity]):
                    code, _, err = self.encrypt(f"loc:{area}", "--lock", "remembered",
                                                ask=self.answers(CONFIG_PASS, CONFIG_PASS))
                self.assertEqual(code, EXIT_REFUSED)
                self.assertIn(words, err)
                self.assertEqual(self.configuration.read_bytes(), before)
                layout = runtime_layout(self.store_path)
                self.assertFalse(layout.remote_password.exists())
                self.assertEqual(list(layout.root.glob("*.trial")), [])
                self.assertIs(ConfigStore(self.store_path).load().contents.preferences.remotes.unlock, Unlock.NONE)
        self.encrypt_configuration()
        self.assertEqual(self.cli("password", "set", password=CONFIG_PASS)[0], EXIT_OK)
        locked = self.configuration.read_bytes()
        with mock.patch.object(encrypting, "activities_in_progress", return_value=[waiting]):
            code, _, err = self.encrypt(f"loc:{area}")
        self.assertEqual(code, EXIT_REFUSED)
        self.assertIn("the run of 'Recipes' is in progress", err)
        self.assertEqual(self.configuration.read_bytes(), locked)
        idle = Activity("r3", "run", "j3", "Photos", "", "2026-12-13T00:00:00Z", True, False,
                        Claim(writes=(), remote=False))
        with mock.patch.object(encrypting, "activities_in_progress", return_value=[idle]):
            code, out, err = self.encrypt(f"loc:{area}")
        self.assertEqual(code, EXIT_OK, out + err)

    @needs_windows
    def test_a_remote_made_and_then_refused_still_gives_back_its_passwords(self):
        """Once the engine was asked to make the remote it may stand, so a refusal after that
        prints the recovery details beside its reason."""
        from mirrorhold.engine.remote import RemoteError, RemoteSession
        self.configured()
        self.encrypt_configuration()
        self.assertEqual(self.cli("password", "set", password=CONFIG_PASS)[0], EXIT_OK)
        area = (self.tmp / "cloud").as_posix()
        failing = RemoteError("invented: the engine did not answer the check")
        with mock.patch.object(RemoteSession, "encoded", side_effect=failing):
            code, out, err = self.encrypt(f"loc:{area}")
        self.assertEqual(code, EXIT_REFUSED)
        self.assertIn("the remote loc-encrypted was made, but could not be checked: invented", err)
        self.assertIn(f"  lies over       loc:{area}", out)
        self.assertTrue(any(line.startswith("  password ") for line in out.splitlines()), out)
        self.assertIn("remotes        loc, enc, dav, loc-encrypted", self.cli("remotes")[1])

    @needs_windows
    def test_locking_with_a_command_forgets_a_password_remembered_before(self):
        """A configuration whose remembered password stands, but which was unlocked since by
        hand, locked again with a command: the job file names the command, and the password
        remembered before goes, as choosing another unlock makes it go."""
        self.configured()
        self.encrypt_configuration()
        self.assertEqual(self.cli("password", "set", password=CONFIG_PASS)[0], EXIT_OK)
        script = self.tmp / "pass word" / "unlock.py"
        result = run_engine(ENGINE, ["config", "encryption", "remove"],
                            configuration=Configuration(self.configuration, (sys.executable, str(script))),
                            timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("type = local", self.configuration.read_text(encoding="utf-8"))
        layout = runtime_layout(self.store_path)
        self.assertTrue(layout.remote_password.exists())
        code, out, err = self.encrypt(f"loc:{(self.tmp / 'cloud').as_posix()}", "--lock", "command",
                                      "--lock-command", sys.executable, str(script))
        self.assertEqual(code, EXIT_OK, out + err)
        settings = ConfigStore(self.store_path).load().contents.preferences.remotes
        self.assertEqual((settings.unlock, settings.unlock_command), (Unlock.COMMAND, (sys.executable, str(script))))
        self.assertFalse(layout.remote_password.exists())

    def test_a_configuration_named_but_not_there_is_refused_and_not_made(self):
        self.configured()
        self.configuration.unlink()
        code, _, err = self.encrypt(f"loc:{(self.tmp / 'cloud').as_posix()}", "--lock", "remembered",
                                    ask=self.answers(CONFIG_PASS, CONFIG_PASS))
        self.assertEqual(code, EXIT_REFUSED)
        self.assertIn(f"{self.configuration}: no such file; name the configuration you made with rclone", err)
        self.assertFalse(self.configuration.exists())
        self.assertEqual(self.asked, [])


if __name__ == "__main__":
    unittest.main()
