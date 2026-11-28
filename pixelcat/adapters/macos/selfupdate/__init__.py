"""Self-update, local self-signing and the integrity self-check of the macOS app bundle: ``MacSelfUpdate`` is the
platform's :class:`~pixelcat.ports.updates.SelfUpdatePort`.

Only a bundled app in /Applications or ~/Applications, started as the default instance, updates itself; a source
run (or ``PIXELCAT_INSTANCE``) is unsupported and behaves as it always did.  Everything that touches the system is
in the modules next to this one (and behind ``_objc``), so tests fake it.
"""
from __future__ import annotations

import logging
import os
import platform as _platform
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ....domain.updates import InstallResult, Release, StartResult, UninstallResult
from ....ports.updates import ProgressUI, StartUI
from . import bundle, codesig, health
from .firstrun import StartFlow
from .install import Host, Installer
from .layout import Context, Layout
from .localsign import Signer, common_name
from .uninstall import Uninstaller

log = logging.getLogger(__name__)

NOT_SUPPORTED = "This build can't update itself."


class MacSelfUpdate:
    def __init__(self, store: Any, release_lock: Callable[[], None] | None = None,
                 acquire_lock: Callable[[], bool] | None = None, autostart_off: Callable[[], bool] | None = None,
                 marks_file: Callable[[], Path] | None = None, host: Host | None = None,
                 ctx: Context | None = None, code: codesig.CodeSigning | None = None) -> None:
        self.store = store
        self._code = code
        self._release, self._acquire = release_lock, acquire_lock
        self._autostart_off = autostart_off or (lambda: True)
        self._marks_file = marks_file
        self._host = host
        self._ctx: Context | None = ctx
        self._parts: tuple[Signer, codesig.CodeSigning, Installer, health.Health, StartFlow] | None = None

    # ------------------------------------------------------------------ what this copy is
    @property
    def ctx(self) -> Context:
        if self._ctx is None:
            from .... import paths
            from ....updates import buildinfo

            own = bundle.own_bundle()
            info = bundle.read_info(own) if own is not None else None
            if info is not None:
                version, bundle_id = info.version, buildinfo.bundle_id() or info.bundle_id
            else:
                from .... import __version__ as version
                bundle_id = buildinfo.bundle_id() or ""
            self._ctx = Context(Layout(paths.data_dir()), own, bundle_id, version, buildinfo.is_dev())
        return self._ctx

    def _parts_(self) -> tuple[Signer, codesig.CodeSigning, Installer, health.Health, StartFlow]:
        if self._parts is None:
            ctx = self.ctx
            code = self._code or codesig.CodeSigning()
            signer = Signer(ctx.layout.signing, common_name(ctx.dev), self.store, code)
            host = self._host or Host(self._release, self._acquire)
            installer = Installer(ctx, signer, code, self.store, host)
            hh = health.Health(ctx.layout.health, ctx.version)

            def read_hooks() -> None:
                self.store.read_hooks = (lambda: None, lambda: hh.write("starting_ui"))
            flow = StartFlow(ctx, signer, code, installer, hh, self.store, read_hooks)
            self._parts = (signer, code, installer, hh, flow)
        return self._parts

    # ------------------------------------------------------------------ the port
    def supported(self) -> bool:
        return self.ctx.bundle is not None and not os.environ.get("PIXELCAT_INSTANCE") and bool(self.ctx.bundle_id)

    def blocked_reason(self) -> str | None:
        if not self.supported():
            return NOT_SUPPORTED
        signer, _, _, _, flow = self._parts_()
        if flow.blocked:
            return flow.blocked
        assert self.ctx.bundle is not None
        if not bundle.in_install_location(self.ctx.bundle, self.ctx.dev):
            return "Pixel Cat can only update itself when it is in the Applications folder."
        if signer.metadata() is not None and not signer.keychain.exists():
            return "Pixel Cat's signing key is gone, so it can't update itself. Download the new version instead."
        return None

    def current_version(self) -> str:
        return self.ctx.version

    def arch(self) -> str:
        return _platform.machine() or "arm64"

    def prepare_start(self, ui: StartUI) -> StartResult:
        if not self.supported():
            return StartResult("continue")
        try:
            return self._parts_()[4].run(ui)
        except ImportError:
            log.warning("self-update is off: pyobjc's Security module is missing", exc_info=True)
        except Exception:  # noqa: BLE001 - a bug here must never keep the cat from starting
            log.exception("the start checks failed")
        self._parts_()[4].blocked = "Pixel Cat couldn't run its start-up checks, so it can't update itself."
        return StartResult("continue")

    def started(self) -> None:
        if not self.supported():
            return
        try:
            signer, _, installer, hh, flow = self._parts_()
            hh.write("ui_up")
            if flow.adopted is not None:
                installer.layout.pending.unlink(missing_ok=True)
                installer.cleanup_staging()
                flow.adopted = None
            signer.seal_password()
        except Exception:  # noqa: BLE001
            log.exception("finishing the start failed")

    def install(self, release: Release, dmg: Path, ui: ProgressUI) -> InstallResult:
        reason = self.blocked_reason()
        if reason:
            return InstallResult("failed", reason)
        return self._parts_()[2].run_update(release, dmg, ui)

    def uninstall(self, keep_progress_to: Path | None, delete_data: bool = True) -> UninstallResult:
        from .. import storage

        signer = self._parts_()[0] if self.supported() else None
        if signer is None:
            ctx = self.ctx
            signer = Signer(ctx.layout.signing, common_name(ctx.dev), self.store)
        marks = self._marks_file or storage.marks_file
        return Uninstaller(self.ctx, signer, self.store, self._autostart_off, marks).run(keep_progress_to,
                                                                                         delete_data)
