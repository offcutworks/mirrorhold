"""The window that makes an encrypted remote as a destination is added, and the one that gives
back what to keep of it, once. Tk.

``EncryptWindow``, *Encrypt backups on <remote>*, takes the new remote's name, the folder of
the chosen remote it lies over, its passwords made or typed, and — only where the
configuration opens without a password — how it is locked: its new password typed twice,
remembered, or a command of the user's that prints it. The engine is asked as the window
opens, on a thread, and *Make it* is offered once it has answered; *Make it* works on a thread
too, saying each stage, while the window cannot be closed: a lock's settings are saved by this
window's thread as the core asks (``encrypt_model.Handover``). What is wrong is said in the
line above the buttons, the window staying open.

``RecoveryWindow``, *Keep these somewhere other than this computer*, shows the recovery
details once, with *Copy* and *Save as...*, beside a refusal where the remote was made all the
same; it closes only once *I have kept them somewhere else* is ticked. Neither window keeps a
password once it is closed.
"""
from __future__ import annotations

import tkinter as tk
from dataclasses import replace
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Callable, Optional, Sequence

from mirrorhold.endpoints.endpoint import RemoteEndpoint
from mirrorhold.jobs.model import Unlock
from mirrorhold.remotes.encrypt import Made

from .common_view import PAD, Hint, em, grow_to_content, modal, set_enabled, size_to_content, tone_style
from .encrypt_model import (AGAIN, COPY, DONE, KEEP_NOTE, KEEP_TITLE, KEPT, LOCK_NOTE, LOCK_TITLE, MADE_PASSWORDS,
                            MAKE_IT, NAME_LABEL, NEW_PASSWORD, OPENING, OVER_LABEL, OVER_NOTE, OWN_PASSWORDS,
                            PASSWORD_LABEL, SALT_LABEL, SALT_NOTE, SAVE_AS, EncryptDraft, Handover, Outcome, Reading,
                            make_remote, new_draft, opening_check, read_draft, recovery_file_name, title,
                            write_recovery)
from .jobs_model import Tone
from .prefs_model import COMMAND_NOTE, COMMAND_PASSWORD, REMEMBER_NOTE, REMEMBER_PASSWORD
from .remote_model import Background, window_message
from .session import GuiSession

_POLL_MS = 100


class EncryptWindow:
    """``made``: the new remote's name once it was made and its recovery details kept, else
    None. ``unsaved``: the job's remote destinations as the editor holds them, not saved yet;
    ``quiet()``, run off this window's thread, ends every engine session the windows below it
    opened and waits for any still at work."""

    def __init__(self, parent: tk.Misc, session: GuiSession, remote: str, folder: str, *,
                 unsaved: Sequence[RemoteEndpoint], quiet: Callable[[], None]):
        self.session = session
        self.unsaved = tuple(unsaved)
        self.quiet = quiet
        self.made: Optional[str] = None
        self.draft = new_draft(remote, folder)
        self.reading = Reading()
        self.lock_needed = False
        self._problem = ""                     # what the engine said last, until a field changes
        self._opening: Optional[Background] = None
        self._checked = self.draft                 # the fields the opening check was made with
        self._working: Optional[Background] = None
        self._stage = ""
        self._handover = Handover()

        w = self.window = tk.Toplevel(parent)
        w.title(title(remote))
        w.resizable(False, False)
        frame = ttk.Frame(w, padding=em(w, 0.7))
        frame.grid(sticky="nsew")
        frame.columnconfigure(2, weight=1)
        ttk.Label(frame, text=NAME_LABEL).grid(row=0, column=0, sticky="w", padx=(0, PAD))
        self.name = tk.StringVar(value=self.draft.name)
        self.name_entry = ttk.Entry(frame, textvariable=self.name, width=34)
        self.name_entry.grid(row=0, column=1, columnspan=2, sticky="ew")
        over_label = ttk.Label(frame, text=OVER_LABEL)
        over_label.grid(row=1, column=0, sticky="w", padx=(0, PAD), pady=(PAD, 0))
        Hint(over_label, OVER_NOTE)
        ttk.Label(frame, text=f"{remote}:").grid(row=1, column=1, sticky="w", pady=(PAD, 0))
        self.over = tk.StringVar(value=self.draft.over)
        self.over_entry = ttk.Entry(frame, textvariable=self.over)
        self.over_entry.grid(row=1, column=2, sticky="ew", pady=(PAD, 0))
        self._build_passwords(frame, row=2)
        self._build_lock(frame, row=3)
        self.line = ttk.Label(frame, text="", wraplength=em(w, 28), justify="left")
        self.line.grid(row=4, column=0, columnspan=3, sticky="w", pady=(PAD, 0))
        buttons = ttk.Frame(frame)
        buttons.grid(row=5, column=0, columnspan=3, sticky="e", pady=(em(w, 0.6), 0))
        self.make_button = ttk.Button(buttons, text=MAKE_IT, default="active", command=self._make)
        self.make_button.grid(row=0, column=0)
        self.cancel_button = ttk.Button(buttons, text="Cancel", command=self._close)
        self.cancel_button.grid(row=0, column=1, padx=(PAD, 0))
        w.protocol("WM_DELETE_WINDOW", self._close)
        w.bind("<Escape>", lambda e: self._close())
        w.bind("<Return>", lambda e: self._make())
        for var in (self.name, self.over, self.password, self.salt, self.lock_password, self.lock_again,
                    self.command):
            var.trace_add("write", lambda *a: self._changed())
        self._show_lock()
        self._open()
        size_to_content(w, parent=parent)
        modal(w, parent)
        self.name_entry.focus_set()
        parent.wait_window(w)

    def _build_passwords(self, frame, row):
        box = ttk.LabelFrame(frame, text="Passwords", padding=PAD)
        box.grid(row=row, column=0, columnspan=3, sticky="ew", pady=(PAD, 0))
        box.columnconfigure(2, weight=1)
        indent = em(frame, 1.2)
        self.own = tk.BooleanVar(value=self.draft.own_passwords)
        self.made_button = ttk.Radiobutton(box, text=MADE_PASSWORDS, variable=self.own, value=False,
                                           command=self._changed)
        self.made_button.grid(row=0, column=0, columnspan=3, sticky="w")
        self.own_button = ttk.Radiobutton(box, text=OWN_PASSWORDS, variable=self.own, value=True,
                                          command=self._changed)
        self.own_button.grid(row=1, column=0, columnspan=3, sticky="w")
        self.password, self.salt = tk.StringVar(), tk.StringVar()
        ttk.Label(box, text=PASSWORD_LABEL).grid(row=2, column=1, sticky="w", padx=(indent, PAD))
        self.password_entry = ttk.Entry(box, textvariable=self.password, show="*")
        self.password_entry.grid(row=2, column=2, sticky="ew")
        salt = ttk.Label(box, text=SALT_LABEL)
        salt.grid(row=3, column=1, sticky="w", padx=(indent, PAD), pady=(PAD // 2, 0))
        Hint(salt, SALT_NOTE)
        self.salt_entry = ttk.Entry(box, textvariable=self.salt, show="*")
        self.salt_entry.grid(row=3, column=2, sticky="ew", pady=(PAD // 2, 0))

    def _build_lock(self, frame, row):
        box = self.lock_box = ttk.LabelFrame(frame, text=LOCK_TITLE, padding=PAD)
        box.grid(row=row, column=0, columnspan=3, sticky="ew", pady=(PAD, 0))
        box.columnconfigure(2, weight=1)
        indent = em(frame, 1.2)
        ttk.Label(box, text=LOCK_NOTE, wraplength=em(frame, 26), justify="left").grid(row=0, column=0, columnspan=3,
                                                                                    sticky="w")
        self.unlock = tk.StringVar(value=self.draft.unlock.value)
        self.remembered_button = ttk.Radiobutton(box, text=REMEMBER_PASSWORD, variable=self.unlock,
                                                 value=Unlock.REMEMBERED.value, command=self._changed)
        self.remembered_button.grid(row=1, column=0, columnspan=3, sticky="w", pady=(PAD, 0))
        Hint(self.remembered_button, REMEMBER_NOTE)
        self.lock_password, self.lock_again = tk.StringVar(), tk.StringVar()
        ttk.Label(box, text=NEW_PASSWORD).grid(row=2, column=1, sticky="w", padx=(indent, PAD))
        self.lock_entry = ttk.Entry(box, textvariable=self.lock_password, show="*")
        self.lock_entry.grid(row=2, column=2, sticky="ew")
        ttk.Label(box, text=AGAIN).grid(row=3, column=1, sticky="w", padx=(indent, PAD), pady=(PAD // 2, 0))
        self.again_entry = ttk.Entry(box, textvariable=self.lock_again, show="*")
        self.again_entry.grid(row=3, column=2, sticky="ew", pady=(PAD // 2, 0))
        self.commanded_button = ttk.Radiobutton(box, text=COMMAND_PASSWORD, variable=self.unlock,
                                                value=Unlock.COMMAND.value, command=self._changed)
        self.commanded_button.grid(row=4, column=0, columnspan=2, sticky="w", padx=(0, PAD), pady=(PAD, 0))
        Hint(self.commanded_button, COMMAND_NOTE)
        self.command = tk.StringVar()
        self.command_entry = ttk.Entry(box, textvariable=self.command)
        self.command_entry.grid(row=4, column=2, sticky="ew", pady=(PAD, 0))

    # --- the fields ----------------------------------------------------------------------

    def _draft(self) -> EncryptDraft:
        return replace(self.draft, name=self.name.get(), over=self.over.get(), own_passwords=self.own.get(),
                       password=self.password.get(), salt=self.salt.get(), unlock=Unlock(self.unlock.get()),
                       lock_password=self.lock_password.get(), lock_again=self.lock_again.get(),
                       lock_command=self.command.get())

    def _changed(self) -> None:
        if self._working is None:
            self._problem = ""
        self._read()

    def _read(self) -> None:
        """Read the fields, say what is wrong or still to type, and offer *Make it* while
        nothing is and the engine is not being asked."""
        if not self.window.winfo_exists():
            return
        self.draft = self._draft()
        self.reading = read_draft(self.draft, self.session.contents.jobs, self.unsaved, lock_needed=self.lock_needed)
        busy = self._opening is not None or self._working is not None
        if busy:
            self._say(self._stage)
        elif self._problem:
            self._say(self._problem, Tone.PROBLEM)
        else:
            self._say(self.reading.line, Tone.PROBLEM if self.reading.wrong else Tone.NORMAL)
        set_enabled(self.make_button, not busy and self.reading.request is not None)
        set_enabled(self.cancel_button, self._working is None)
        idle = self._working is None
        for control in (self.name_entry, self.over_entry, self.made_button, self.own_button, self.remembered_button,
                        self.commanded_button):
            set_enabled(control, idle)
        set_enabled(self.password_entry, idle and self.draft.own_passwords)
        set_enabled(self.salt_entry, idle and self.draft.own_passwords)
        remembered = self.draft.unlock is Unlock.REMEMBERED
        set_enabled(self.lock_entry, idle and remembered)
        set_enabled(self.again_entry, idle and remembered)
        set_enabled(self.command_entry, idle and not remembered)

    def _say(self, text: str, tone: Tone = Tone.NORMAL) -> None:
        self.line.configure(text=text, style=tone_style(tone))
        if self.window.winfo_ismapped():
            grow_to_content(self.window)

    def _show_lock(self) -> None:
        """The lock's fields, shown only while the configuration was last found unlocked; once
        it is locked, what was typed in them goes."""
        if self.lock_needed:
            self.lock_box.grid()
        else:
            self.lock_box.grid_remove()
            for typed in (self.lock_password, self.lock_again):
                if typed.get():
                    typed.set("")
        if self.window.winfo_ismapped():
            grow_to_content(self.window)

    # --- the engine ----------------------------------------------------------------------

    def _open(self) -> None:
        contents, path, draft, unsaved = self.session.contents, self.session.store.path, self.draft, self.unsaved
        self._checked = draft
        self._stage = OPENING.format(remote=draft.remote)
        opening = self._opening = Background(
            lambda: opening_check(contents.preferences, path, contents.jobs, draft, unsaved))
        self._read()
        self._wait_opening(opening)

    def _wait_opening(self, opening: Background) -> None:
        if not self.window.winfo_exists():
            return
        if not opening.done:
            self.window.after(_POLL_MS, lambda: self._wait_opening(opening))
            return
        self._opening = None
        locked, problem = opening.value or (None, window_message(opening.failure))
        self.lock_needed = locked is False
        self._show_lock()                    # first: emptying the lock's fields counts as a change
        now = self._draft()
        if (now.name, now.over) == (self._checked.name, self._checked.over):
            self._problem = problem          # else it was said of a name or folder no longer typed
        self._read()

    def _make(self) -> None:
        if self._opening is not None or self._working is not None:
            return
        self._read()
        request = self.reading.request
        if request is None:
            return
        contents, path, session, handover = self.session.contents, self.session.store.path, self.session, \
            self._handover

        def save(settings) -> None:
            handover.call(lambda: session.save_remotes(settings))

        def say(text: str) -> None:
            self._stage = text

        self._problem = ""
        self._working = Background(lambda: make_remote(request, contents.preferences, path, contents.jobs,
                                                       quiet=self.quiet, save=save,
                                                       save_refusal=session.save_refusal, say=say))
        self._read()
        self._wait_working()

    def _wait_working(self) -> None:
        self._handover.serve()
        working = self._working
        if working is None or not self.window.winfo_exists():
            return
        if not working.done:
            self._say(self._stage)
            self.window.after(_POLL_MS, self._wait_working)
            return
        self._working = None
        outcome = working.value or Outcome(refusal=window_message(working.failure))
        if outcome.locked is not None:
            self.lock_needed = not outcome.locked
            self._show_lock()
        if outcome.made is not None:
            RecoveryWindow(self.window, outcome.made, outcome.refusal)
            if not self.window.winfo_exists():
                return
            self.window.grab_set()           # modal again once the smaller window closes
            if not outcome.refusal:
                self.made = outcome.made.name
                self.window.destroy()
                return
        self._problem = outcome.refusal
        self._read()

    def _close(self) -> None:
        """Close the window, unless *Make it* is at work: the configuration may be being
        locked, and the settings that open it are saved through this window."""
        if self._working is None:
            self.window.destroy()


class RecoveryWindow:
    """The recovery details of ``made``, shown once, beside ``refusal`` where the remote was made
    all the same; returns once they are said to be kept."""

    def __init__(self, parent: tk.Misc, made: Made, refusal: str = ""):
        self.file_name = recovery_file_name(made)
        details = made.recovery()
        w = self.window = tk.Toplevel(parent)
        w.title(KEEP_TITLE)
        w.resizable(False, False)
        frame = ttk.Frame(w, padding=em(w, 0.7))
        frame.grid(sticky="nsew")
        frame.columnconfigure(0, weight=1)
        if refusal:
            ttk.Label(frame, text=refusal, wraplength=em(w, 40), justify="left",
                      style=tone_style(Tone.PROBLEM)).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, PAD))
        ttk.Label(frame, text=KEEP_NOTE, wraplength=em(w, 40), justify="left").grid(row=1, column=0, columnspan=2,
                                                                                    sticky="w")
        lines = details.splitlines()
        self.text = tk.Text(frame, height=len(lines), width=min(100, max(len(line) for line in lines)), wrap="none",
                            font="TkFixedFont")
        self.text.insert("1.0", details)
        self.text.configure(state="disabled")
        self.text.grid(row=2, column=0, sticky="ew", pady=(PAD, 0))
        across = ttk.Scrollbar(frame, orient="horizontal", command=self.text.xview)
        self.text.configure(xscrollcommand=across.set)
        across.grid(row=3, column=0, sticky="ew")
        actions = ttk.Frame(frame)
        actions.grid(row=4, column=0, columnspan=2, sticky="w", pady=(PAD, 0))
        ttk.Button(actions, text=COPY, command=self._copy).grid(row=0, column=0)
        ttk.Button(actions, text=SAVE_AS, command=self._save_as).grid(row=0, column=1, padx=(PAD, 0))
        self.saved = ttk.Label(actions, text="")
        self.saved.grid(row=0, column=2, sticky="w", padx=(PAD, 0))
        self.kept = tk.BooleanVar(value=False)
        ttk.Checkbutton(frame, text=KEPT, variable=self.kept, command=self._kept_changed).grid(
            row=5, column=0, columnspan=2, sticky="w", pady=(PAD, 0))
        self.done = ttk.Button(frame, text=DONE, default="active", command=self._done)
        self.done.grid(row=6, column=0, columnspan=2, sticky="e", pady=(em(w, 0.6), 0))
        set_enabled(self.done, False)
        w.protocol("WM_DELETE_WINDOW", self._done)
        w.bind("<Escape>", lambda e: self._done())
        size_to_content(w, parent=parent)
        modal(w, parent)
        parent.wait_window(w)

    def _details(self) -> str:
        return self.text.get("1.0", "end-1c")

    def _copy(self) -> None:
        self.window.clipboard_clear()
        self.window.clipboard_append(self._details())

    def _save_as(self) -> None:
        chosen = filedialog.asksaveasfilename(parent=self.window, title="Save the recovery details",
                                              initialfile=self.file_name, defaultextension=".txt",
                                              filetypes=[("Text", "*.txt"), ("All files", "*.*")])
        if not chosen:
            return
        try:
            write_recovery(Path(chosen), self._details())
        except OSError as exc:
            messagebox.showwarning(SAVE_AS.rstrip("."), f"{chosen} could not be written: {exc.strerror or exc}.",
                                   parent=self.window)
            return
        self.saved.configure(text=f"Saved to {chosen}.")
        grow_to_content(self.window)

    def _kept_changed(self) -> None:
        set_enabled(self.done, self.kept.get())

    def _done(self) -> None:
        """Close the window, only once the details are said to be kept: it is not shown again."""
        if self.kept.get():
            self.window.destroy()
