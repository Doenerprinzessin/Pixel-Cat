"""pixelcat.adapters.windows.selfupdate: the port in the running cat and the updater (``--install --quiet --update``)
with a fake registry, fake shortcuts and fake processes (temp folders; real Windows only in CI)."""
from __future__ import annotations

import os
import types
from pathlib import Path
from typing import Any

import pytest

from adapters.windows.test_installer import fake_winreg, lay, links, root_handlers, src  # noqa: F401 - fixtures
from pixelcat.adapters.windows import installer, selfupdate
from pixelcat.adapters.windows.selfupdate import Updater, WindowsSelfUpdate, read_state, write_state
from pixelcat.domain.updates import Release

OLD, NEW = b"MZ old cat" * 50, b"MZ new cat" * 60


class Proc:
    """A started process: ``poll`` is None while it runs; ``on_poll`` lets the test play the new cat."""

    def __init__(self, on_poll: Any = None) -> None:
        self.code: int | None = None
        self.on_poll = on_poll
        self.polls = 0

    def poll(self) -> int | None:
        self.polls += 1
        if self.on_poll is not None:
            self.on_poll(self)
        return self.code


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


class UI:
    def __init__(self) -> None:
        self.texts: list[str] = []

    def progress(self, text: str) -> None:
        self.texts.append(text)

    def info(self, text: str) -> None:
        self.texts.append(text)

    def ask(self, text: str, choices: list[str]) -> str:
        return choices[0]


@pytest.fixture
def installed(lay, links, fake_winreg):  # type: ignore[no-untyped-def]  # noqa: F811
    """1.0 is installed (the old exe, its Start menu entry and its Settings -> Apps entry)."""
    lay.install_dir.mkdir(parents=True)
    lay.exe.write_bytes(OLD)
    installer.set_display_version(lay, "1.0")
    return lay


def updater(lay, new_exe: Path, started: list, proc_for: Any, clock: Clock, close: str = "closed",  # type: ignore[no-untyped-def]
            exited: bool = True, waited: list | None = None):
    def start(exe: Path, args: list[str]) -> Any:
        started.append((exe.read_bytes(), args))
        return proc_for(exe)

    def wait_for_exit(pid: int, timeout: float) -> bool:
        if waited is not None:
            waited.append(pid)
        return exited

    return Updater(lay, new_exe, close_running=lambda timeout: close, wait_for_exit=wait_for_exit, start=start,
                   now=clock.now, sleep=clock.sleep)


@pytest.fixture
def new_exe(tmp_path: Path) -> Path:
    p = tmp_path / "updates" / "download" / "pixelcat-abc.exe"
    p.parent.mkdir(parents=True)
    p.write_bytes(NEW)
    return p


# ---------------------------------------------------------------- the updater
def test_an_update_that_comes_up_replaces_the_exe_and_cleans_up(installed, new_exe) -> None:  # type: ignore[no-untyped-def]
    write_state(installed, version="2.0", previous="1.0", state="installing")
    started: list = []

    def new_cat(proc: Proc) -> None:                  # the new cat: starting ... then its window is up
        if proc.polls == 3:
            write_state(installed, state="ui_up")
    clock = Clock()
    assert updater(installed, new_exe, started, lambda exe: Proc(new_cat), clock).run() == 0
    assert installed.exe.read_bytes() == NEW and started == [(NEW, [])]
    assert not selfupdate.backup_exe(installed).exists() and read_state(installed) == {}
    assert installed.desktop_link is not None and not installed.desktop_link.exists()     # (as it was: none)


def test_an_update_that_ends_before_its_window_rolls_back_and_starts_the_old_cat(installed, new_exe) -> None:  # type: ignore[no-untyped-def]
    write_state(installed, version="2.0", previous="1.0", state="installing")
    started: list = []
    procs = iter([Proc(lambda p: setattr(p, "code", 3)), Proc()])
    assert updater(installed, new_exe, started, lambda exe: next(procs), Clock()).run() == 1
    assert installed.exe.read_bytes() == OLD and [s[0] for s in started] == [NEW, OLD]
    assert installer.installed_version(installed) == "1.0"
    assert read_state(installed)["state"] == "rolled_back" and not selfupdate.backup_exe(installed).exists()


def test_no_deadline_while_the_new_cat_waits_for_the_user(installed, new_exe) -> None:  # type: ignore[no-untyped-def]
    write_state(installed, version="2.0", previous="1.0", state="installing")
    clock = Clock()

    def new_cat(proc: Proc) -> None:
        if proc.polls == 2:
            write_state(installed, state="waiting_for_user")
        if clock.t > 1000:                            # the user answered after a long time
            write_state(installed, state="ui_up")
    assert updater(installed, new_exe, [], lambda exe: Proc(new_cat), clock).run() == 0
    assert installed.exe.read_bytes() == NEW and clock.t > 1000


def test_a_new_cat_without_an_answer_is_left_alone(installed, new_exe) -> None:  # type: ignore[no-untyped-def]
    write_state(installed, version="2.0", previous="1.0", state="installing")
    clock = Clock()
    assert updater(installed, new_exe, [], lambda exe: Proc(), clock).run() == 0
    assert clock.t > selfupdate.HEALTH_TIMEOUT and installed.exe.read_bytes() == NEW
    assert selfupdate.backup_exe(installed).read_bytes() == OLD      # (the next start removes it)


@pytest.mark.parametrize("close, exited", [("still running", True), ("closed", False)])
def test_a_cat_that_doesnt_quit_changes_nothing(installed, new_exe, close, exited) -> None:  # type: ignore[no-untyped-def]
    write_state(installed, version="2.0", previous="1.0", pid=4242, state="installing")
    started: list = []
    assert updater(installed, new_exe, started, lambda exe: Proc(), Clock(), close=close, exited=exited).run() == 2
    assert installed.exe.read_bytes() == OLD and started == [] and read_state(installed)["state"] == "failed"


def test_the_updater_waits_for_the_old_cats_process_to_end(installed, new_exe) -> None:  # type: ignore[no-untyped-def]
    write_state(installed, version="2.0", previous="1.0", pid=4242, state="installing")
    waited: list = []

    def new_cat(proc: Proc) -> None:
        write_state(installed, state="ui_up")
    assert updater(installed, new_exe, [], lambda exe: Proc(new_cat), Clock(), waited=waited).run() == 0
    assert waited == [4242]


def test_a_failed_copy_puts_the_old_exe_back_and_starts_it(installed, new_exe, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    write_state(installed, version="2.0", previous="1.0", state="installing")

    def broken_install(lay, src, desktop):  # type: ignore[no-untyped-def]
        lay.exe.write_bytes(b"half")
        raise installer.InstallError("disk full")
    started: list = []
    u = updater(installed, new_exe, started, lambda exe: Proc(), Clock())
    u._install = broken_install
    assert u.run() == 1
    assert installed.exe.read_bytes() == OLD and started == [(OLD, [])]
    state = read_state(installed)
    assert state["state"] == "failed" and "couldn't be installed (disk full)" in state["message"]
    failed: list = []
    start = port(installed, failed=failed).prepare_start(UI())       # the old cat: tells, but 2.0 isn't "failed"
    assert "couldn't be installed" in start.message and failed == [] and read_state(installed) == {}


def test_a_failed_backup_never_touches_the_installed_exe(installed, new_exe, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    write_state(installed, version="2.0", previous="1.0", state="installing")

    def copy_fails(src, dst):  # type: ignore[no-untyped-def]
        Path(dst).write_bytes(b"half")
        raise OSError("disk full")
    monkeypatch.setattr(selfupdate.shutil, "copyfile", copy_fails)
    assert updater(installed, new_exe, [], lambda exe: Proc(), Clock()).run() == 1
    assert installed.exe.read_bytes() == OLD and not selfupdate.backup_exe(installed).exists()


def test_quiet_update_mode_runs_the_updater(monkeypatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("PIXELCAT_TEST_ROOT", str(tmp_path))
    seen: list = []
    monkeypatch.setattr(selfupdate, "run_update", lambda lay, src: seen.append((lay, src)) or 0)
    args = types.SimpleNamespace(install=True, uninstall=False, quiet=True, update=True)
    assert installer.run_quiet(args) == 0 and seen[0][0] == installer.layout()


# ---------------------------------------------------------------- the port in the running cat
def port(lay, exe: Path | None = None, *, frozen: bool = True, channel: str | None = "release",  # type: ignore[no-untyped-def]
         version: str = "1.0", started: list | None = None, failed: list | None = None) -> WindowsSelfUpdate:
    def start(path: Path, args: list[str]) -> Any:
        if started is None:
            return None
        started.append((path, args))
        return Proc()
    return WindowsSelfUpdate(layout=lambda: lay, executable=lambda: str(exe or lay.exe), frozen=lambda: frozen,
                             channel=lambda: channel, version=version, start=start,
                             remember_failed=(failed.append if failed is not None else lambda v: None))


def test_only_the_installed_release_exe_updates_itself(installed, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    assert port(installed).supported() and port(installed).blocked_reason() is None
    assert not port(installed, frozen=False).supported() and not port(installed, channel=None).supported()
    portable = tmp_path / "Downloads" / "PixelCat.exe"
    assert port(installed, portable).blocked_reason() == selfupdate.NOT_INSTALLED
    monkeypatch.setenv("PIXELCAT_INSTANCE", "test")
    assert not port(installed).supported()
    p = port(installed)
    assert (p.os_name(), p.arch(), p.current_version()) == ("windows", "x86_64", "1.0")


def test_install_writes_the_handshake_and_starts_the_setup_in_update_mode(installed, new_exe) -> None:  # type: ignore[no-untyped-def]
    started: list = []
    ui = UI()
    result = port(installed, started=started).install(Release("2.0"), new_exe, ui)
    assert result.status == "relaunched" and started == [(new_exe, ["--install", "--quiet", "--update"])]
    state = read_state(installed)
    assert (state["version"], state["previous"], state["state"]) == ("2.0", "1.0", "installing")
    assert state["pid"] == os.getpid()
    assert "Installing Pixel Cat 2.0" in ui.texts[0]


def test_install_fails_cleanly_when_blocked_or_the_setup_doesnt_start(installed, new_exe, tmp_path) -> None:  # type: ignore[no-untyped-def]
    assert port(installed, tmp_path / "x.exe").install(Release("2.0"), new_exe, UI()).status == "failed"
    assert port(installed, started=None).install(Release("2.0"), new_exe, UI()).status == "failed"
    assert read_state(installed) == {}


def test_the_new_cat_reports_starting_waiting_and_up(installed) -> None:  # type: ignore[no-untyped-def]
    write_state(installed, version="2.0", previous="1.0", state="starting")
    p = port(installed, version="2.0")
    assert p.prepare_start(UI()).action == "continue" and read_state(installed)["state"] == "starting"
    p.user_wait(True)
    assert read_state(installed)["state"] == "waiting_for_user"
    p.user_wait(False)
    p.started()
    assert read_state(installed)["state"] == "ui_up"


def test_another_version_never_answers_for_the_new_one(installed) -> None:  # type: ignore[no-untyped-def]
    write_state(installed, version="2.0", previous="1.0", state="starting")
    p = port(installed, version="1.0")
    p.prepare_start(UI())
    p.started()
    assert read_state(installed)["state"] == "starting"


def test_the_old_cat_says_once_that_the_update_was_rolled_back(installed) -> None:  # type: ignore[no-untyped-def]
    write_state(installed, version="2.0", previous="1.0", state="rolled_back")
    selfupdate.backup_exe(installed).write_bytes(OLD)
    failed: list = []
    start = port(installed, failed=failed).prepare_start(UI())
    assert "Pixel Cat 2.0 didn't start" in start.message and "(1.0) is back" in start.message
    assert failed == ["2.0"] and read_state(installed) == {} and not selfupdate.backup_exe(installed).exists()
    assert port(installed).prepare_start(UI()).message == ""


def test_a_stale_handshake_and_backup_are_removed(installed, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    write_state(installed, now=lambda: 0.0, version="2.0", previous="1.0", state="starting")
    selfupdate.backup_exe(installed).write_bytes(OLD)
    port(installed, version="3.0").prepare_start(UI())
    assert read_state(installed) == {} and not selfupdate.backup_exe(installed).exists()


def test_uninstall_removes_the_installed_copy_and_its_data(installed, monkeypatch, root_handlers) -> None:  # type: ignore[no-untyped-def]
    installed.data_dir.mkdir(parents=True)
    (installed.data_dir / "save.dat").write_bytes(b"x")
    removed: list = []
    monkeypatch.setattr(installer, "remove_program_folder", removed.append)
    monkeypatch.setattr("pixelcat.persistence.forget_folder", lambda folder, marks: None)
    result = port(installed).uninstall(None)
    assert result.ok and removed == [installed] and not installed.data_dir.exists()
    assert installer.installed_version(installed) == "?"          # (the Settings -> Apps entry is gone)


def test_a_portable_copy_doesnt_uninstall(installed, tmp_path) -> None:  # type: ignore[no-untyped-def]
    result = port(installed, tmp_path / "PixelCat.exe").uninstall(None)
    assert not result.ok and result.nothing_done and installed.exe.exists()

