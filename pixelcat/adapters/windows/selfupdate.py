"""Self-update of the installed Windows exe: ``WindowsSelfUpdate`` is the platform's
:class:`~pixelcat.ports.updates.SelfUpdatePort`, ``run_update`` the updater (``PixelCat-Setup.exe --install --quiet
--update``).

Only the installed copy (``%LOCALAPPDATA%\\Programs\\PixelCat\\PixelCat.exe``) of a release build updates itself; a
source run, a portable copy or ``PIXELCAT_INSTANCE`` doesn't.  The steps, with ``updates\\windows-update.json`` in the
data folder as the handshake between the processes::

    the running cat (old)       install(): writes {"version": new, "previous": old, "pid": its process id,
                                "state": "installing"}, starts the verified setup exe with --update, answers
                                "relaunched" -> the app quits (saves paused)
    the updater (new code)      asks the cat to quit and waits for that process to end (the single-instance mutex
                                isn't owned, so it can't be waited on), keeps PixelCat.exe.old, installs, writes
                                "starting" and
                                starts the new cat; waits for "ui_up" (no deadline while it says "waiting_for_user")
    the new cat                 prepare_start / user_wait / started write "starting" / "waiting_for_user" / "ui_up"
    the updater                 "ui_up": removes .old and the file.  The new cat ended before that: PixelCat.exe.old
                                goes back, the file says "rolled_back" and the old cat starts, says so once and
                                remembers the version as failed.  No answer in time while it runs: it is left alone.
                                The copy itself failed (the new version never ran): the old exe stays, the file says
                                "failed" and the old cat starts and says so (the version isn't marked as failed).
"""
from __future__ import annotations

import json
import logging
import os
import platform as _platform
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ... import __version__
from ...domain.updates import InstallResult, Release, StartResult, UninstallResult
from ...ports.updates import ProgressUI, StartUI
from . import installer

log = logging.getLogger(__name__)

NOT_SUPPORTED = "This build can't update itself."
NOT_INSTALLED = ("Only the installed Pixel Cat updates itself. Run PixelCat-Setup.exe to install this version, "
                 "then it keeps itself up to date.")
STATE_FILE = "windows-update.json"
BACKUP_SUFFIX = ".old"
CLOSE_TIMEOUT = 60.0          # seconds the updater waits for the running cat to save and quit
HEALTH_TIMEOUT = 120.0        # seconds the new cat has to show its UI (not counted while it waits for the user)
STALE_AFTER = 30 * 60.0       # a handshake file this old is a leftover


# ---------------------------------------------------------------- the handshake file
def state_file(lay: installer.Layout) -> Path:
    return lay.data_dir / "updates" / STATE_FILE


def backup_exe(lay: installer.Layout) -> Path:
    return lay.exe.with_name(lay.exe.name + BACKUP_SUFFIX)


def read_state(lay: installer.Layout) -> dict[str, Any]:
    try:
        data = json.loads(state_file(lay).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_state(lay: installer.Layout, now: Callable[[], float] = time.time, **values: Any) -> None:
    path = state_file(lay)
    data = {**read_state(lay), **values, "time": now()}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        log.warning("couldn't write %s", path, exc_info=True)


def clear_state(lay: installer.Layout) -> None:
    try:
        state_file(lay).unlink(missing_ok=True)
    except OSError:
        log.warning("couldn't remove %s", state_file(lay), exc_info=True)


def _start(exe: Path, args: list[str]) -> subprocess.Popen | None:
    """Start ``exe`` as its own process (it outlives the one that starts it)."""
    flags = 0x00000008 | 0x00000200            # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    for extra in (0x01000000, 0):              # CREATE_BREAKAWAY_FROM_JOB if allowed
        try:
            return subprocess.Popen([str(exe), *args], cwd=str(exe.parent), creationflags=flags | extra,
                                    close_fds=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
        except OSError:
            continue
    return None


# ---------------------------------------------------------------- the updater (runs the new version's code)
class Updater:
    """``run`` installs ``src`` over the installed copy, starts it and rolls back if it doesn't come up."""

    def __init__(self, lay: installer.Layout, src: Path, *, close_running: Callable[[float], str] | None = None,
                 wait_for_exit: Callable[[int, float], bool] | None = None,
                 install: Callable[[installer.Layout, Path, bool], Path] | None = None,
                 start: Callable[[Path, list[str]], Any] = _start,
                 set_version: Callable[[installer.Layout, str], None] | None = None,
                 now: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
                 health_timeout: float = HEALTH_TIMEOUT) -> None:
        from . import system

        self.lay, self.src = lay, Path(src)
        self._close = close_running or system.close_running
        self._wait_for_exit = wait_for_exit or system.wait_for_exit
        self._install = install or installer.install
        self._start = start
        self._set_version = set_version or installer.set_display_version
        self._now, self._sleep = now, sleep
        self._health_timeout = health_timeout

    def run(self) -> int:
        lay = self.lay
        wanted = read_state(lay)
        version, previous = str(wanted.get("version") or __version__), str(wanted.get("previous") or "")
        pid = wanted.get("pid")
        closed = self._close(CLOSE_TIMEOUT) != "still running"
        if closed and isinstance(pid, int) and not isinstance(pid, bool):
            closed = self._wait_for_exit(pid, CLOSE_TIMEOUT)
        if not closed:
            log.error("update: the running Pixel Cat didn't quit; nothing changed")
            write_state(lay, state="failed", message="Pixel Cat didn't close, so the update wasn't installed.")
            return 2
        backup = backup_exe(lay)
        backed_up = False
        try:
            if lay.exe.is_file():
                shutil.copyfile(lay.exe, backup)
                backed_up = True
            desktop = lay.desktop_link is not None and lay.desktop_link.exists()
            self._install(lay, self.src, desktop)
        except (installer.InstallError, OSError) as exc:
            log.error("update: install failed: %s", exc)
            self._restore(backup, previous, backed_up, state="failed",
                          message=f"Pixel Cat {version} couldn't be installed ({exc}). Pixel Cat stays as it was.")
            return 1
        write_state(lay, version=version, previous=previous, state="starting")
        proc = self._start(lay.exe, [])
        up = self._wait_for_ui(version, proc)
        if up is False:
            log.error("update: Pixel Cat %s ended before its window came up: rolling back", version)
            self._restore(backup, previous, backed_up)
            return 1
        if up is None:
            log.warning("update: Pixel Cat %s is still starting after %.0f s; leaving it alone", version,
                        self._health_timeout)
            return 0
        log.info("update: Pixel Cat %s is up", version)
        backup.unlink(missing_ok=True)
        clear_state(lay)
        return 0

    def _wait_for_ui(self, version: str, proc: Any) -> bool | None:
        """True: the new cat says "ui_up"; False: it ended (or never started) before; None: still no answer."""
        if proc is None:
            return False
        since = self._now()
        while True:
            state = read_state(self.lay)
            mine = state.get("version") == version
            if mine and state.get("state") == "ui_up":
                return True
            if proc.poll() is not None:
                return False
            if mine and state.get("state") == "waiting_for_user":
                since = self._now()
            elif self._now() - since > self._health_timeout:
                return None
            self._sleep(0.5)

    def _restore(self, backup: Path, previous: str, backed_up: bool, state: str = "rolled_back",
                 message: str = "") -> None:
        lay = self.lay
        if not backed_up:
            backup.unlink(missing_ok=True)       # (a half-written copy; the installed exe was never touched)
        elif backup.is_file():
            for _ in range(40):                  # the new exe may take a moment to be released
                try:
                    os.replace(backup, lay.exe)
                    break
                except PermissionError:
                    self._sleep(0.25)
            else:
                log.error("update: couldn't put %s back", lay.exe)
        if previous:
            try:
                self._set_version(lay, previous)
            except OSError:
                log.warning("update: couldn't reset the version in Settings -> Apps", exc_info=True)
        write_state(lay, state=state, message=message)
        if lay.exe.is_file():
            self._start(lay.exe, [])


def run_update(lay: installer.Layout, src: Path) -> int:
    return Updater(lay, src).run()


# ---------------------------------------------------------------- the port (runs in the cat)
class WindowsSelfUpdate:
    def __init__(self, *, layout: Callable[[], installer.Layout] = installer.layout,
                 executable: Callable[[], str] = lambda: sys.executable,
                 frozen: Callable[[], bool] = lambda: bool(getattr(sys, "frozen", False)),
                 channel: Callable[[], str | None] | None = None, version: str = __version__,
                 start: Callable[[Path, list[str]], Any] = _start, now: Callable[[], float] = time.time,
                 remember_failed: Callable[[str], None] | None = None) -> None:
        if channel is None:
            from ...updates import buildinfo
            channel = buildinfo.channel
        if remember_failed is None:
            from ...updates import failed
            remember_failed = failed.remember
        self._layout, self._executable, self._frozen, self._channel = layout, executable, frozen, channel
        self._version, self._start, self._now, self._remember_failed = version, start, now, remember_failed

    def _installed(self, lay: installer.Layout) -> bool:
        try:
            return Path(self._executable()).resolve() == lay.exe.resolve()
        except OSError:
            return False

    def _mine(self, lay: installer.Layout) -> dict[str, Any] | None:
        """The handshake if it is about this version starting after an update."""
        state = read_state(lay)
        if state.get("version") == self._version and state.get("state") in ("starting", "waiting_for_user"):
            return state
        return None

    def supported(self) -> bool:
        return self._frozen() and self._channel() is not None and not os.environ.get("PIXELCAT_INSTANCE")

    def blocked_reason(self) -> str | None:
        if not self.supported():
            return NOT_SUPPORTED
        if not self._installed(self._layout()):
            return NOT_INSTALLED
        return None

    def current_version(self) -> str:
        return self._version

    def arch(self) -> str:
        return "x86_64"                       # (the exe; Windows on Arm runs it too)

    def os_name(self) -> str:
        return "windows"

    def os_version(self) -> str:
        return _platform.version()

    def prepare_start(self, ui: StartUI) -> StartResult:
        if not self.supported():
            return StartResult("continue")
        try:
            return self._prepare_start()
        except Exception:  # noqa: BLE001 - a bug here must never keep the cat from starting
            log.exception("the update start checks failed")
            return StartResult("continue")

    def _prepare_start(self) -> StartResult:
        lay = self._layout()
        state = read_state(lay)
        message = ""
        if state.get("state") == "rolled_back" and state.get("previous") == self._version:
            new = str(state.get("version") or "")
            self._remember_failed(new)
            message = (f"Pixel Cat {new} didn't start on this PC, so the version you had ({self._version}) is back. "
                       "Your progress is unchanged.")
            clear_state(lay)
        elif state.get("state") == "failed" and state.get("previous") == self._version:
            message = str(state.get("message") or "")
            clear_state(lay)
        elif self._mine(lay) is not None:
            write_state(lay, self._now, state="starting")
        elif state and self._now() - float(state.get("time") or 0) > STALE_AFTER:
            clear_state(lay)
        if not read_state(lay):
            try:
                backup_exe(lay).unlink(missing_ok=True)
            except OSError:
                log.debug("couldn't remove the old exe yet", exc_info=True)
        return StartResult("continue", message)

    def started(self) -> None:
        if self.supported() and self._mine(self._layout()) is not None:
            write_state(self._layout(), self._now, state="ui_up")

    def user_wait(self, waiting: bool) -> None:
        if self.supported() and self._mine(self._layout()) is not None:
            write_state(self._layout(), self._now, state="waiting_for_user" if waiting else "starting")

    def install(self, release: Release, dmg: Path, ui: ProgressUI) -> InstallResult:
        reason = self.blocked_reason()
        if reason:
            return InstallResult("failed", reason)
        lay = self._layout()
        write_state(lay, self._now, version=release.version, previous=self._version, pid=os.getpid(),
                    state="installing", message="")
        ui.progress(f"Installing Pixel Cat {release.version}… Pixel Cat restarts in a moment.")
        if self._start(Path(dmg), ["--install", "--quiet", "--update"]) is None:
            clear_state(lay)
            return InstallResult("failed", "The update couldn't be started. Pixel Cat stays as it was.")
        log.info("update: the installer for %s runs; quitting", release.version)
        return InstallResult("relaunched")

    def uninstall(self, keep_progress_to: Path | None) -> UninstallResult:
        lay = self._layout()
        if not self.supported() or not self._installed(lay):
            return UninstallResult(False, "Only the installed Pixel Cat can uninstall itself (Settings → Apps).",
                                   nothing_done=True)
        left = installer.uninstall(lay, True)
        installer.remove_program_folder(lay)
        if left:
            return UninstallResult(False, "Pixel Cat was uninstalled, but these couldn't be removed: "
                                   + ", ".join(left))
        return UninstallResult(True, "Pixel Cat is uninstalled. Bye!")
