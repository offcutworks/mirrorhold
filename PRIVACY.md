# MirrorHold — privacy statement

This statement says what MirrorHold keeps on your computer, what it sends and to whom, how it
handles passwords, and what you control. It describes MirrorHold from release 2026.12.2 on,
whether set up from its setup program, unpacked from its zip, installed through a package
manager, or run from source. Earlier releases make the same connections and keep their files
in the same places; they cannot make an encrypted remote.

**In short.** MirrorHold has no account, no server and no telemetry. It sends nothing to its
maintainer, and the maintainer receives nothing from it. It keeps its files on your computer.
The only data MirrorHold sends off your computer is the backup itself, and only when you
choose a folder of a cloud store as a backup's destination: it then goes to the service of the
rclone remote you made, through rclone, and nowhere else. A backup folder that another program
synchronises is uploaded by that program, under its own terms (below).

## What stays on your computer

MirrorHold keeps its files in `%LOCALAPPDATA%\MirrorHold`; run from source, the same files are
in `Config\` beside the program. They are:

- **Your jobs and preferences** (`mirrorhold.json`), and copies of that file as it stood
  before each of its last five saves. A job names its source folder and its backup destinations by their paths and by
  the identity of their drives' partitions and file systems; your preferences name the rclone
  configuration file you chose, by its path, and how it is unlocked.
- **The records of runs, verifications and repairs**, which name files and folders of your
  sources and backups, how many were copied, moved, held or skipped, and the free space of the
  backup drives; the lists of copies a verification found unchanged, as fingerprints; the live
  status of work in progress.
- **Diagnostic logs** (`logs\`) of what runs, verifications, repairs and automatic starts did,
  with their paths, and of any failure MirrorHold did not foresee.
- **Notices** it has yet to show you, and the setup record of the copy that is set up.
- **Working files** of work in progress or waiting, which name the same paths: a preview's plan
  awaiting your confirmation, the drives a job's automatic runs last saw attached, the record of
  a volume snapshot a run made, the error output of a run another program started, and a job
  file that could not be read, moved aside.
- **The rclone configuration's password**, only where you chose to have it remembered
  (`remote-password.dpapi`, below).

The setup program installs the program itself in the folder you choose,
`%LOCALAPPDATA%\Programs\MirrorHold` unless you choose another; nothing of yours is kept there.
Windows keeps what MirrorHold registers with it for your account: the scheduled tasks automatic
runs need, which Task Scheduler runs as your Windows account, the Start menu entry, and, where
the setup program installed it, its entry in the list of installed apps.

To protect folders other programs synchronise, MirrorHold reads Windows' record of the folders
cloud clients register, and Google Drive for desktop's own list of the folders it synchronises.
It reads them on your computer and sends them nowhere.

What you save yourself goes only where you choose: *Save history...* and *Save log...* write a
spreadsheet file or a text file, and exporting jobs writes the jobs you chose, each carrying the
same paths. An encrypted remote's recovery details — its two passwords and the rclone command
that makes it again — go where you copy or save them; *Save as...* writes them as plain text.

## What leaves your computer, and to whom

**A backup onto a drive** stays on that drive, unless another program synchronises the backup
folder. MirrorHold refuses a backup folder inside one a cloud client keeps on every computer of
your account, such as OneDrive's, but allows one inside a folder Google Drive for desktop keeps
a copy of in its cloud, saying so when you make the job and in every preview; a folder a client
synchronises without registering it with Windows is not recognised. Such a program uploads the
backup to its service, under its own terms. Each backup folder holds a hidden `.mirrorhold`
folder: a marker naming the job, the versions of files a run replaced or removed, a copy of the
job's definition — which names your source folder's path on this computer — copies of the
records of its runs, verifications and repairs, which name files, and, where the job left what
the folder already held, the record of which files are the job's own.

**A backup onto a folder of a cloud store** sends that same content to the service the rclone
remote names: every file's content, name and modification time, the folders, and the backup's
`.mirrorhold` folder with everything it holds, as above. The service is one you chose and signed in to with rclone; its own privacy terms govern what it
does with what it holds, and anyone who can sign in to that account can read it. MirrorHold
signs in to no service itself: it starts rclone, which it carries pinned to one version
(v1.75.1), with the configuration file you named, and rclone reaches the services your remotes
name. rclone may write that file again as it renews a service's sign-in.

To keep a backup's content from the service, back up to an rclone `crypt` remote over your
remote; MirrorHold makes one for you when you ask, as you add a destination (*Encrypt it*).
It encrypts the files' contents and their names; their sizes, times and number, and how the
folders nest, stay visible to the service. Whether to encrypt is your choice: MirrorHold
accepts a remote that does not encrypt, and says so in the job's editor, in every preview and
in the list of jobs.

## Network connections and telemetry

MirrorHold makes no connection of its own to the internet. It sends no telemetry, no usage
statistics and no crash reports, checks for no updates and shows no advertising.

- **rclone** is how MirrorHold reaches a cloud store: MirrorHold asks it to only for work
  that involves a remote you named — a backup, verification or repair, a preview, browsing
  its folders, checking what it can do, or making the encrypted remote you asked for.
- **MirrorHold talks to rclone** over a connection on your own computer (`127.0.0.1`), with a
  password made for that one start of rclone and handed to it only as a hash, in a temporary
  file. Nothing on that connection leaves your computer.
- **The *About* window's link** opens MirrorHold's repository page in your browser, only when
  you click it.
- **Run from source**, the script `tools\fetch_engine.py` downloads rclone from rclone's own
  server (`downloads.rclone.org`) when you run it, unless you hand it the release file you
  already have. Building a release, `tools\fetch_build_inputs.py` downloads what is missing
  of the pinned interpreter, Tk, pywin32 and the setup program's compiler from python.org,
  PyPI and GitHub. A release carries neither script.

## Passwords and sign-ins

- **Your services' sign-ins** stay in your rclone configuration, which is rclone's file, not
  MirrorHold's. MirrorHold keeps only its path, not a copy.
- **The configuration's own password**, where you encrypted the configuration, is needed for
  automatic runs to open it. You choose one of three under *Preferences*, *Remote
  destinations*: *Remember its password* seals it with Windows' data protection for your
  Windows account (DPAPI) and an entropy of MirrorHold's own, in `remote-password.dpapi`, so
  only a program of your Windows account that knows that entropy can open it; *A command prints
  it* runs a command of your own, such as one that reads your password manager, and MirrorHold
  keeps the command, not the password; *No password* keeps nothing. The remembered password is
  opened only to check it as you save it and to hand it to rclone; it never appears on a
  command line, in an environment variable or in a log. It is off unless you choose it.
- **An encrypted remote's two passwords**, when MirrorHold makes one, are shown to you once,
  with *Copy* and *Save as...*, to keep somewhere other than this computer, and handed to
  rclone, which writes them into your configuration. MirrorHold keeps them nowhere of its own
  and writes them to no log; a file you save them to holds them in plain text, and it makes such a
  remote only in a configuration that is locked, locking it first where it is not.
- A password Windows alone remembers is lost if Windows loses your account's keys — when an
  administrator resets your account's password, for one. Keep it somewhere else too.

## Security

Your sources are only read. MirrorHold keeps its own files in your Windows account's own
folder, `%LOCALAPPDATA%`. Anyone who can read your rclone configuration while it is
not encrypted can use the accounts it signs in to, so MirrorHold's `README.md` describes how to
lock it. A security problem in MirrorHold can be reported privately, with *Report a
vulnerability* on the repository's *Security* tab.

## How long things are kept, and how to delete them

- **Diagnostic logs**: the newest 200, and no more than 32 MB together. Older ones are deleted
  as new ones are written.
- **Copies of the job file**: the five before the last five saves.
- **Records of runs, verifications and repairs**: kept until you delete them, on your computer
  and in each backup's `.mirrorhold` folder; removing a job deletes none of them.
- **Versions** on a backup: kept until you delete them, unless you switch on version cleanup
  for a job, which deletes versions older than the number of days you choose.
- **The remembered password**: until you choose another way to unlock the configuration under
  *Remote destinations*, or run `password clear`.
- **Backups**: stay on their drives and in their cloud stores until you delete them.

To delete everything MirrorHold keeps on your computer, remove it (below) and delete
`%LOCALAPPDATA%\MirrorHold`, or, run from source, the `Config\` folder beside the program,
and any file you saved yourself.

## Removing MirrorHold

Removing MirrorHold from Windows' list of installed apps, or choosing *Remove* in *Preferences*
for a release from the zip, takes away the scheduled tasks and the Start menu entry, and the
list's removal deletes the program's folder. Run from source, *Uninstall* in *Preferences*, or
`python -m mirrorhold uninstall`, removes the scheduled tasks, the Start menu entry and the
installed copy. Either way, your jobs, their records, the remembered password and your backups
stay — in `%LOCALAPPDATA%\MirrorHold`, or `Config\` run from source, and on their drives or
cloud stores — until you delete them.

## The maintainer

MirrorHold is made by offcutworks and published on GitHub. The maintainer runs no server and
receives no data from MirrorHold. What you send yourself — an issue, or a vulnerability report —
reaches the maintainer through GitHub, under GitHub's terms; an issue is public. Downloading
MirrorHold from GitHub, or through winget or Scoop, is governed by those services' own terms.

## Changes

A change to this statement is published in this file, in the repository's history.
