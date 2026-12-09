"""The release tools (tools/release): sign -> verify roundtrip, tamper detection, feed content."""
from __future__ import annotations

import base64
import json
import stat
import sys
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[2] / "tools" / "release"
sys.path.insert(0, str(TOOLS))

import _keys  # noqa: E402
import make_feed  # noqa: E402
import make_keys  # noqa: E402
import sign  # noqa: E402
import verify  # noqa: E402

TEST_KEY = Path(__file__).resolve().parents[1] / "fixtures" / "TEST-ONLY-update-signing-key.pem"


@pytest.fixture()
def key():
    return _keys.load_private_key(TEST_KEY.read_text())


@pytest.fixture()
def release(tmp_path, key):
    dmg = tmp_path / "PixelCat-1.2.0-arm64.dmg"
    dmg.write_bytes(b"not really a dmg" * 100)
    exe = tmp_path / "PixelCat-Setup.exe"
    exe.write_bytes(b"not really an exe" * 100)
    feed = tmp_path / "feed.json"
    assert make_feed.main(["--version", "1.2.0", "--out", str(feed), "--published", "2026-01-02T03:04:05Z",
                           "--asset", f"macos:arm64:14.0:{dmg}", "--asset", f"windows:x86_64:10.0:{exe}"]) == 0
    for f in (dmg, exe, feed):
        sign.sign_file(f, key)
    return dmg, exe, feed, _keys.public_b64(key)


def args(pub, feed, *assets):  # type: ignore[no-untyped-def]
    return ["--public-key", pub, "--feed", str(feed), *[x for a in assets for x in ("--asset", str(a))]]


def test_sig_is_base64_of_64_raw_bytes(release):
    dmg = release[0]
    assert len(base64.b64decode(dmg.with_name(dmg.name + ".sig").read_text().strip())) == 64


def test_roundtrip_verifies(release):
    dmg, exe, feed, pub = release
    assert verify.verify_release(pub, feed, [dmg, exe]) == []
    assert verify.main(args(pub, feed, dmg, exe)) == 0


def test_tampered_asset_or_feed_is_rejected(release):
    dmg, exe, feed, pub = release
    exe.write_bytes(exe.read_bytes() + b"x")
    problems = verify.verify_release(pub, feed, [dmg, exe])
    assert "PixelCat-Setup.exe signature does not verify" in problems
    assert "feed sha256 does not match PixelCat-Setup.exe" in problems
    exe.write_bytes(exe.read_bytes()[:-1])
    feed.write_bytes(feed.read_bytes().replace(b"1.2.0", b"9.9.9", 1))
    assert "feed signature does not verify" in verify.verify_release(pub, feed, [dmg, exe])


def test_every_feed_asset_must_be_given_and_every_given_file_must_be_in_the_feed(release, tmp_path, key):
    dmg, exe, feed, pub = release
    assert verify.verify_release(pub, feed, [dmg]) == ["the feed lists PixelCat-Setup.exe, which wasn't given"]
    extra = tmp_path / "other.zip"
    extra.write_bytes(b"zip")
    sign.sign_file(extra, key)
    assert "other.zip is not in the feed" in verify.verify_release(pub, feed, [dmg, exe, extra])


def test_wrong_public_key_is_rejected(release):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    dmg, exe, feed, _ = release
    other = _keys.public_b64(Ed25519PrivateKey.generate())
    assert verify.main(args(other, feed, dmg, exe)) == 1


def test_feed_fields_and_determinism(release):
    dmg, exe, feed, _ = release
    data = json.loads(feed.read_bytes())
    assert {k: data[k] for k in ("schema", "version", "published")} == {
        "schema": 2, "version": "1.2.0", "published": "2026-01-02T03:04:05Z"}
    assert data["notes"] == "Pixel Cat 1.2.0"
    mac, win = data["assets"]
    assert (mac["os"], mac["arch"], mac["min_os"], mac["size"]) == ("macos", "arm64", "14.0", dmg.stat().st_size)
    assert (win["os"], win["arch"], win["min_os"], win["size"]) == ("windows", "x86_64", "10.0", exe.stat().st_size)
    base = "https://github.com/Doenerprinzessin/Pixel-Cat/releases/download/v1.2.0/"
    assert mac["url"] == base + dmg.name and mac["sig_url"] == base + dmg.name + ".sig"
    assert win["url"] == base + "PixelCat-Setup.exe"
    specs = [make_feed.parse_asset(f"macos:arm64:14.0:{dmg}"), make_feed.parse_asset(f"windows:x86_64:10.0:{exe}")]
    again = make_feed.build_feed("1.2.0", specs, "Pixel Cat 1.2.0", published="2026-01-02T03:04:05Z")
    assert again == feed.read_bytes()


def test_the_feed_the_tools_write_is_the_feed_the_app_reads(release):
    from pixelcat.domain.updates import parse_feed

    rel = parse_feed(release[2].read_bytes())
    assert rel.asset_for("windows", "x86_64").suffix == ".exe" and rel.asset_for("macos", "arm64").min_os == "14.0"


@pytest.mark.parametrize("spec", ["macos:arm64:14.0", "Mac:arm64:14.0:x.dmg", "macos:arm64:soon:x.dmg",
                                  "macos:arm64:14.0:"])
def test_bad_asset_specs(spec):
    with pytest.raises(Exception):
        make_feed.parse_asset(spec)


def test_a_windows_path_with_a_drive_letter_is_one_file():
    assert make_feed.parse_asset("windows:x86_64:10.0:C:\\dist\\PixelCat-Setup.exe").path.name.endswith(".exe")


def test_two_assets_for_one_platform_are_refused(tmp_path):
    f = tmp_path / "a.exe"
    f.write_bytes(b"a")
    spec = make_feed.parse_asset(f"windows:x86_64:10.0:{f}")
    with pytest.raises(ValueError):
        make_feed.build_feed("1.0", [spec, spec], "n")


def test_sign_reads_key_from_environment(tmp_path, monkeypatch, key):
    f = tmp_path / "x.bin"
    f.write_bytes(b"data")
    monkeypatch.setenv(_keys.KEY_ENV, TEST_KEY.read_text())
    assert sign.main([str(f)]) == 0
    assert _keys.verify_bytes(key.public_key(), b"data", (tmp_path / "x.bin.sig").read_text())
    monkeypatch.setenv(_keys.KEY_ENV, "")
    assert sign.main([str(f)]) == 2


def test_make_keys_writes_private_key_0600_and_never_overwrites(tmp_path, capsys):
    out = tmp_path / "k" / "key.pem"
    assert make_keys.main(["--out", str(out)]) == 0
    assert stat.S_IMODE(out.stat().st_mode) == 0o600 or sys.platform == "win32"
    pub = _keys.public_b64(_keys.load_private_key(out.read_text()))
    assert f'RELEASE_PUBLIC_KEY = "{pub}"' in capsys.readouterr().out
    before = out.read_bytes()
    assert make_keys.main(["--out", str(out)]) == 2 and out.read_bytes() == before


def test_make_keys_refuses_a_path_inside_the_repo():
    assert make_keys.main(["--out", str(make_keys.REPO_ROOT / "key.pem")]) == 2


# ---------------------------------------------------------------- next_version.py
import next_version as nv  # noqa: E402


def pr(number, *labels, title="A change"):  # type: ignore[no-untyped-def]
    return nv.PullRequest(number, title, frozenset(labels))


@pytest.mark.parametrize("labels, expected", [((), "1.4.3"), (("minor",), "1.5.0"), (("major",), "2.0.0"),
                                              (("minor", "major"), "2.0.0"), (("documentation",), "1.4.3")])
def test_the_highest_label_of_a_pull_request_picks_the_bump(labels, expected):
    d = nv.decide("v1.4.2", [], [pr(7, *labels)], "1.0.0")
    assert d.release and d.version == expected and d.tag == f"v{expected}"


def test_every_pull_request_since_the_tag_counts():
    d = nv.decide("v1.4.2", [], [pr(7), pr(8, "minor"), pr(9)], "")
    assert d.version == "1.5.0" and d.notes == ("Pixel Cat 1.5.0\n\n- A change (#7)\n- A change (#8)\n"
                                                "- A change (#9)\n")


def test_no_release_only_when_every_pull_request_says_so():
    assert not nv.decide("v1.4.2", [], [pr(7, "no-release"), pr(8, "no-release")], "").release
    d = nv.decide("v1.4.2", [], [pr(7, "no-release"), pr(8, title="Fix")], "")
    assert d.version == "1.4.3" and "#7" not in d.notes and "- Fix (#8)" in d.notes


def test_a_direct_push_is_a_patch_release():
    d = nv.decide("v1.4.2", [], [], "")
    assert d.version == "1.4.3" and "direct push" in d.reason


def test_a_higher_version_in_the_code_wins_a_lower_one_is_ignored():
    assert nv.decide("v1.4.2", [], [pr(7)], "3.0.0").version == "3.0.0"
    assert nv.decide("v1.4.2", [], [pr(7, "major")], "2.0.0").version == "2.0.0"
    assert nv.decide("v1.4.2", [], [pr(7)], "1.1.1").version == "1.4.3"


def test_a_released_commit_is_not_released_again_and_no_tag_starts_at_zero():
    assert not nv.decide("v1.4.2", ["v1.4.2"], [pr(7)], "").release
    assert nv.decide(None, [], [pr(1)], "").version == "0.0.1"


def test_the_latest_tag_is_compared_as_numbers_and_odd_tags_are_ignored():
    assert nv.latest_tag(["v1.9.0", "v1.10.0", "v2.0", "vnext", "1.11.0", "v1.2.3-beta"]) == "v1.10.0"
    assert nv.latest_tag(["x"]) is None


def test_merged_prs_reads_labels_and_skips_open_or_other_branches():
    answers = {
        "commits/a/pulls": [{"number": 5, "title": " Mac port ", "merged_at": "2026-12-01", "base": {"ref": "main"},
                             "labels": [{"name": "Major"}]}],
        "commits/b/pulls": [{"number": 5, "title": "Mac port", "merged_at": "x", "base": {"ref": "main"}, "labels": []},
                            {"number": 6, "title": "open", "merged_at": None, "base": {"ref": "main"}},
                            {"number": 4, "title": "elsewhere", "merged_at": "x", "base": {"ref": "dev"}}],
        "commits/c/pulls": [],
    }
    prs = nv.merged_prs(["a", "b", "c"], answers.__getitem__)
    assert prs == [nv.PullRequest(5, "Mac port", frozenset({"major"}))]


# ---------------------------------------------------------------- build.py (the Windows exe)
sys.path.insert(0, str(TOOLS.parents[1]))
import build as win_build  # noqa: E402


def test_only_the_release_build_carries_the_release_channel():
    assert win_build.build_info("2.0.1", True) == {"channel": "release", "version": "2.0.1"}
    assert win_build.build_info("2.0.1", False) is None


def test_the_version_resource_is_what_pyinstaller_reads(tmp_path):
    versioninfo = pytest.importorskip("PyInstaller.utils.win32.versioninfo")   # (needs pefile: Windows)
    f = tmp_path / "version_info.txt"
    f.write_text(win_build.version_resource("2.0.1"), encoding="utf-8")
    info = versioninfo.load_version_info_from_text_file(str(f))
    assert (info.ffi.fileVersionMS, info.ffi.fileVersionLS) == ((2 << 16) | 0, (1 << 16) | 0)
    assert "'ProductVersion', '2.0.1'" in win_build.version_resource("2.0.1")


# ---------------------------------------------------------------- set_version.py
import set_version  # noqa: E402


def test_set_version_rewrites_the_one_version_line(tmp_path):
    f = tmp_path / "__init__.py"
    f.write_text('"""doc"""\n\n__version__ = "1.1.1"   # note\nAPP_NAME = "PixelCat"\n', encoding="utf-8")
    assert set_version.main(["2.0.1", "--file", str(f)]) == 0
    assert f.read_text(encoding="utf-8") == '"""doc"""\n\n__version__ = "2.0.1"   # note\nAPP_NAME = "PixelCat"\n'
    assert set_version.main(["2.0", "--file", str(f)]) == 2
    f.write_text("APP_NAME = 1\n", encoding="utf-8")
    assert set_version.main(["2.0.1", "--file", str(f)]) == 2


def test_set_version_finds_the_real_line():
    text = (TOOLS.parents[1] / "pixelcat" / "__init__.py").read_text(encoding="utf-8")
    assert len(set_version.LINE.findall(text)) == 1


def test_the_exe_bundles_every_module_the_windows_adapter_loads_by_name():
    import ast

    source = (TOOLS.parents[1] / "pixelcat" / "adapters" / "windows" / "platform.py").read_text(encoding="utf-8")
    assert "importlib.import_module" in ast.unparse(ast.parse(source))       # (still loaded by name: see build.COLLECT)
    assert "pixelcat.adapters.windows" in win_build.COLLECT
