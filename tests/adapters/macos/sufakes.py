"""Fakes for the self-update tests: the signing tools (security, openssl, codesign, xattr ...) as one ``_objc.run``,
the Security-framework answers (:class:`FakeCode`), and a secret store."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from pixelcat.adapters.macos.selfupdate import codesig
from pixelcat.domain import KeyMissing

LOGIN = "/Users/test/Library/Keychains/login.keychain-db"
SHA1 = "AB" * 20
FINGERPRINT = "SHA1 Fingerprint=" + ":".join(["AB"] * 20)


class FakeTools:
    """``_objc.run`` for security / openssl / codesign / xattr / hdiutil / ditto / tccutil ...; every call is
    recorded in ``calls`` (argv), ``inputs`` (stdin) and ``envs``.  ``events`` is the ordered log of what happened."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.inputs: list[str | None] = []
        self.envs: list[dict[str, str] | None] = []
        self.events: list[str] = []
        self.search_list = [LOGIN]
        self.search_lists_at_sign: list[list[str]] = []
        self.identity_imported = False
        self.password: str | None = None
        self.locked = True
        self.script: list[str] = []
        self.fail: dict[str, int] = {}              # "codesign:Foo" / "security:unlock-keychain" ... -> rc / status
        self.xattrs = ""                            # what ``xattr -r`` prints
        self.signed: list[str] = []
        self.dr_leaf = SHA1
        self.refuse_restore = False                 # a restore of the list doesn't take

    def __call__(self, argv: list[str], timeout: float, input: str | None = None,
                 env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        self.inputs.append(input)
        self.envs.append(env)
        tool = Path(argv[0]).name
        handler = getattr(self, "_" + tool, None)
        if handler is None:
            raise AssertionError(f"unexpected program {argv!r} (give FakeTools a _{tool})")
        res = handler(argv, input, env)
        return subprocess.CompletedProcess(argv, *res)

    # -- security
    def _security(self, argv: list[str], input: str | None, env: Any) -> tuple[int, str, str]:
        if argv[1] == "-i":
            out = ""
            for line in (input or "").splitlines():
                words = re.findall(r'"([^"]*)"|(\S+)', line)
                cmd = [a or b for a, b in words]
                self.script.append(" ".join(cmd))
                status = self.fail.get("security:" + cmd[0], 0)
                if status:
                    out += f"{cmd[0]}: returned {status}\n"
                    continue
                self.events.append("security " + cmd[0])
                if cmd[0] == "create-keychain":
                    self.password = cmd[cmd.index("-p") + 1]
                    Path(cmd[-1]).write_text("kc")
                elif cmd[0] == "unlock-keychain":
                    if cmd[cmd.index("-p") + 1] != self.password:
                        out += "unlock-keychain: returned -25293\n"
                    else:
                        self.locked = False
                elif cmd[0] == "import":
                    self.identity_imported = True
            return 0, "", out
        if argv[1] == "list-keychains":
            if "-s" in argv:
                wanted = argv[argv.index("-s") + 1:]
                if not (self.refuse_restore and len(wanted) < len(self.search_list)):
                    self.search_list = wanted
                self.events.append("list-keychains -s")
                return 0, "", ""
            return 0, "".join(f'    "{p}"\n' for p in self.search_list), ""
        if argv[1] == "find-identity":
            return 0, (f'  1) {SHA1} "x"\n' if self.identity_imported else ""), ""
        if argv[1] == "lock-keychain":
            self.locked = True
            self.events.append("lock-keychain")
            return 0, "", ""
        if argv[1] == "delete-keychain":
            Path(argv[2]).unlink(missing_ok=True)
            self.events.append("delete-keychain")
            return 0, "", ""
        raise AssertionError(f"unexpected security {argv!r}")

    # -- openssl
    def _openssl(self, argv: list[str], input: str | None, env: Any) -> tuple[int, str, str]:
        if argv[1] == "req":
            Path(argv[argv.index("-keyout") + 1]).write_text("key")
            Path(argv[argv.index("-out") + 1]).write_text("cert")
            return 0, "", ""
        if argv[1] == "pkcs12":
            Path(argv[argv.index("-out") + 1]).write_text("p12")
            return 0, "", ""
        if argv[1] == "x509":
            return 0, FINGERPRINT + "\n", ""
        raise AssertionError(f"unexpected openssl {argv!r}")

    # -- codesign / xattr
    def _codesign(self, argv: list[str], input: str | None, env: Any) -> tuple[int, str, str]:
        if "--verify" in argv:
            return self.fail.get("codesign:verify", 0), "", "invalid" if self.fail.get("codesign:verify") else ""
        target = argv[-1]
        self.signed.append(target)
        self.events.append("codesign " + Path(target).name)
        self.search_lists_at_sign.append(list(self.search_list))
        rc = self.fail.get("codesign:" + Path(target).name, 0)
        return rc, "", "boom" if rc else ""

    def _xattr(self, argv: list[str], input: str | None, env: Any) -> tuple[int, str, str]:
        if argv[1] == "-r":
            return 0, self.xattrs, ""
        self.events.append("xattr " + " ".join(argv[1:-1]))
        return 0, "", ""


class FakeSealer:
    """The data-key store as the signer sees it."""

    def __init__(self, exists: bool = False) -> None:
        self.exists = exists
        self.missing = False

    def key_exists(self) -> bool:
        return self.exists

    def protect(self, data: bytes) -> bytes:
        return b"SEALED:" + data[::-1]

    def unprotect(self, blob: bytes) -> bytes:
        if self.missing:
            raise KeyMissing("no key")
        return blob.removeprefix(b"SEALED:")[::-1]


class FakeCode:
    """``codesig.CodeSigning`` with chosen answers."""

    def __init__(self, own: str | None = f'identifier "x" and certificate leaf = H"{SHA1}"') -> None:
        self.own = own
        self.bundles: dict[str, str | None] = {}       # path -> declared DR (default: ours)
        self.invalid: set[str] = set()                 # paths failing the static check
        self.peers: dict[bytes, codesig.Peer] = {}
        self.default_peer = codesig.Peer(False, None, "unknown peer")
        self.checked: list[tuple[str, str | None]] = []
        self.peer_checks: list[tuple[bytes, str]] = []

    def own_requirement(self) -> str | None:
        return self.own

    def bundle_requirement(self, path: Path) -> str | None:
        return self.bundles.get(str(path), self.own)

    def check_bundle(self, path: Path, requirement: str | None = None) -> codesig.Check:
        self.checked.append((str(path), requirement))
        if str(path) in self.invalid:
            return codesig.Check(False, "the signature is invalid")
        return codesig.Check(True)

    def check_peer(self, token: bytes, requirement: str) -> codesig.Peer:
        self.peer_checks.append((token, requirement))
        return self.peers.get(token, self.default_peer)
