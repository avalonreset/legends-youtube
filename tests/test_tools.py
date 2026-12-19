import unittest
from datetime import date
from pathlib import Path

from legends_ytdlp.tools import (
    MIN_SAFE_YTDLP_VERSION,
    SafeGitHubRedirectHandler,
    ToolInfo,
    compare_ytdlp_versions,
    download_file,
    expected_sha256_from_sums,
    expected_ytdlp_ejs_version,
    fetch_upstream_ytdlp_version,
    find_js_runtime,
    find_ytdlp,
    find_ytdlp_ejs,
    parse_ytdlp_release_date,
    upstream_ytdlp_asset_name,
    validate_github_https_url,
    ytdlp_age_days,
    ytdlp_security_floor_detail,
    ytdlp_stale_detail,
)


class ToolTests(unittest.TestCase):
    def test_expected_sha256_from_sums(self) -> None:
        digest = "a" * 64
        text = f"{digest}  yt-dlp.exe\n" + ("f" * 64) + "  other\n"
        self.assertEqual(expected_sha256_from_sums(text, "yt-dlp.exe"), digest)
        self.assertIsNone(expected_sha256_from_sums("not-a-hex-hash  yt-dlp.exe\n", "yt-dlp.exe"))

    def test_validate_github_https_url_and_redirect_handler(self) -> None:
        import urllib.error
        import urllib.request

        validate_github_https_url("https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe")
        validate_github_https_url("https://objects.githubusercontent.com/github-production-release-asset/123")
        with self.assertRaises(ValueError):
            validate_github_https_url("http://github.com/yt-dlp/yt-dlp")
        with self.assertRaises(ValueError):
            validate_github_https_url("https://evil.example.com/yt-dlp.exe")
        with self.assertRaises(ValueError):
            validate_github_https_url("https://user:pass@github.com/yt-dlp/yt-dlp")

        req = urllib.request.Request("https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest")
        no_redirect = SafeGitHubRedirectHandler(allow_redirects=False)
        with self.assertRaises(urllib.error.HTTPError):
            no_redirect.redirect_request(req, None, 302, "Found", {}, "https://github.com/other")

        safe_redirect = SafeGitHubRedirectHandler(allow_redirects=True)
        with self.assertRaises(ValueError):
            safe_redirect.redirect_request(req, None, 302, "Found", {}, "http://objects.githubusercontent.com/file")
        with self.assertRaises(ValueError):
            safe_redirect.redirect_request(req, None, 302, "Found", {}, "https://attacker.example/file")

    def test_upstream_ytdlp_asset_name_by_platform(self) -> None:
        self.assertEqual(upstream_ytdlp_asset_name("win32"), "yt-dlp.exe")
        self.assertEqual(upstream_ytdlp_asset_name("darwin"), "yt-dlp_macos")
        self.assertEqual(upstream_ytdlp_asset_name("linux"), "yt-dlp_linux")

    def test_download_file_enforces_max_bytes_and_refuses_symlinks(self) -> None:
        import io
        import tempfile
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "yt-dlp.exe"
            with patch("legends_ytdlp.tools.urllib.request.urlopen") as opened:
                opened.return_value.__enter__.return_value = io.BytesIO(b"x" * 2048)
                with self.assertRaisesRegex(ValueError, "exceeded maximum allowed size"):
                    download_file(
                        "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe",
                        target,
                        max_bytes=1024,
                    )
                self.assertFalse(target.exists())

            with patch.object(Path, "is_symlink", return_value=True):
                with self.assertRaisesRegex(ValueError, "symlink"):
                    download_file(
                        "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe",
                        target,
                    )

    def test_parse_ytdlp_release_date(self) -> None:
        self.assertEqual(parse_ytdlp_release_date("2026.06.09"), date(2026, 6, 9))
        self.assertEqual(parse_ytdlp_release_date("stable@2026.06.09"), date(2026, 6, 9))
        self.assertIsNone(parse_ytdlp_release_date("nightly"))

    def test_parse_ytdlp_release_date_nightly_build(self) -> None:
        self.assertEqual(parse_ytdlp_release_date("2026.09.24.123456"), date(2026, 9, 24))

    def test_compare_ytdlp_versions(self) -> None:
        self.assertEqual(compare_ytdlp_versions("2026.08.19", "2026.08.19"), "current")
        self.assertEqual(compare_ytdlp_versions("2026.03.17", "2026.08.19"), "behind")
        self.assertEqual(compare_ytdlp_versions("2026.09.24.123456", "2026.08.19"), "ahead")
        self.assertEqual(compare_ytdlp_versions(None, "2026.08.19"), "unknown")
        self.assertEqual(compare_ytdlp_versions("nightly", "2026.08.19"), "unknown")

    def test_fetch_upstream_ytdlp_version(self) -> None:
        import io
        from unittest.mock import patch

        payload = io.BytesIO(b'{"tag_name": "2026.08.19"}')
        with patch("legends_ytdlp.tools.urllib.request.urlopen") as opened:
            opened.return_value.__enter__.return_value.read.return_value = payload.read()
            self.assertEqual(fetch_upstream_ytdlp_version(), "2026.08.19")

    def test_fetch_upstream_ytdlp_version_rejects_nonstable_tag(self) -> None:
        from unittest.mock import patch

        with patch("legends_ytdlp.tools.urllib.request.urlopen") as opened:
            opened.return_value.__enter__.return_value.read.return_value = b'{"tag_name": "latest"}'
            with self.assertRaises(RuntimeError):
                fetch_upstream_ytdlp_version()

    def test_ytdlp_age_days(self) -> None:
        self.assertEqual(ytdlp_age_days("2026.06.09", today=date(2026, 6, 24)), 15)

    def test_ytdlp_stale_detail_after_90_days(self) -> None:
        detail = ytdlp_stale_detail(Path("yt-dlp.exe"), "2026.03.17", today=date(2026, 6, 24))
        self.assertIsNotNone(detail)
        self.assertIn("99 days old", detail or "")
        self.assertIn("yt-dlp update", detail or "")

    def test_ytdlp_stale_detail_allows_current_build(self) -> None:
        detail = ytdlp_stale_detail(Path("yt-dlp.exe"), "2026.06.09", today=date(2026, 6, 24))
        self.assertIsNone(detail)

    def test_install_ytdlp_fails_closed_when_checksum_missing(self) -> None:
        import tempfile
        from unittest.mock import patch
        from legends_ytdlp.tools import install_ytdlp

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            def fake_download(url: str, target: Path) -> None:
                target.write_text("deadbeef  other-file.exe\n", encoding="utf-8")

            with patch("legends_ytdlp.tools.LOCAL_BIN_DIR", tmp_dir), patch(
                "legends_ytdlp.tools.download_file", side_effect=fake_download
            ):
                with self.assertRaises(RuntimeError):
                    install_ytdlp()
                self.assertFalse((tmp_dir / "yt-dlp.exe").exists())

    def test_ytdlp_security_floor_and_find_ytdlp_fallback(self) -> None:
        from unittest.mock import patch

        self.assertEqual(MIN_SAFE_YTDLP_VERSION, (2026, 10, 26))
        pyproject_text = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('"yt-dlp[default]>=2026.12.12"', pyproject_text)
        old_detail = ytdlp_security_floor_detail(Path("yt-dlp"), "2026.10.20")
        self.assertIsNotNone(old_detail)
        self.assertIn("2026.10.26", old_detail or "")
        self.assertIn("GHSA-6q48-6c7w-9gw2", old_detail or "")
        self.assertIsNotNone(ytdlp_security_floor_detail(Path("yt-dlp"), "2026.10.25"))
        self.assertIsNone(ytdlp_security_floor_detail(Path("yt-dlp"), "2026.10.26"))
        self.assertIsNone(ytdlp_security_floor_detail(Path("yt-dlp"), "2026.11.23"))

        # find_ytdlp rejects vulnerable binary when it is the only candidate
        with (
            patch("legends_ytdlp.tools._candidate_from_env", return_value=Path("yt-dlp")),
            patch("legends_ytdlp.tools.version_for", return_value="2026.10.15"),
        ):
            info = find_ytdlp()
            self.assertFalse(info.ok)
            self.assertIn("2026.10.26", info.detail)

    def test_find_ytdlp_ejs_detection(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import patch

        with patch("legends_ytdlp.tools.importlib.util.find_spec", return_value=None):
            missing = find_ytdlp_ejs()
            self.assertFalse(missing.ok)
            self.assertIn("yt_dlp_ejs", missing.detail)
            self.assertIn("yt-dlp[default]>=2026.12.12", missing.detail)

        with (
            patch("legends_ytdlp.tools.importlib.util.find_spec", return_value=SimpleNamespace(origin="yt_dlp_ejs/__init__.py")),
            patch("legends_ytdlp.tools.importlib.metadata.version", return_value="0.9.0"),
        ):
            present = find_ytdlp_ejs()
            self.assertTrue(present.ok)
            self.assertEqual(present.version, "0.9.0")

    def test_expected_ytdlp_ejs_version_from_metadata_and_vendor_info(self) -> None:
        import importlib.metadata
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import patch

        # 1. Exact pin from active Python env metadata when release dates match
        ytdlp_pip = ToolInfo("yt-dlp", Path("Scripts/yt-dlp.exe"), "2026.12.12", True, "yt-dlp found")
        with (
            patch("legends_ytdlp.tools.importlib.metadata.version", return_value="2026.12.12"),
            patch(
                "legends_ytdlp.tools.importlib.metadata.requires",
                return_value=["certifi", "yt-dlp-ejs==0.9.0; extra == 'default'", "yt-dlp-ejs==0.9.0; extra == 'pin'"],
            ),
        ):
            self.assertEqual(expected_ytdlp_ejs_version(ytdlp_pip), "0.9.0")

        # 1b. Leading-zero PEP 440 normalization (2026.12.06 == 2026.12.6)
        ytdlp_zero_padded = ToolInfo("yt-dlp", Path("Scripts/yt-dlp.exe"), "2026.12.06", True, "yt-dlp found")
        with (
            patch("legends_ytdlp.tools.importlib.metadata.version", return_value="2026.12.6"),
            patch(
                "legends_ytdlp.tools.importlib.metadata.requires",
                return_value=["certifi", "yt-dlp-ejs==0.9.0; extra == 'default'"],
            ),
        ):
            self.assertEqual(expected_ytdlp_ejs_version(ytdlp_zero_padded), "0.9.0")

        # 2. Managed standalone binary in LOCAL_BIN_DIR does not inherit pip metadata
        with tempfile.TemporaryDirectory() as tmp:
            local_bin = Path(tmp) / "bin"
            local_bin.mkdir()
            managed_exe = local_bin / "yt-dlp.exe"
            managed_exe.write_bytes(b"")
            managed_tool = ToolInfo("yt-dlp", managed_exe, "2026.12.12", True, "yt-dlp found")
            with (
                patch("legends_ytdlp.tools.LOCAL_BIN_DIR", local_bin),
                patch("legends_ytdlp.tools.importlib.metadata.version", return_value="2026.11.23"),
                patch("legends_ytdlp.tools.importlib.metadata.requires", return_value=["yt-dlp-ejs==0.8.0; extra == 'default'"]),
            ):
                self.assertIsNone(expected_ytdlp_ejs_version(managed_tool))

        # 3. Active env fallback to vendor/_info.py when requires has no exact == pin
        with tempfile.TemporaryDirectory() as tmp:
            pkg_root = Path(tmp) / "yt_dlp"
            vendor_dir = pkg_root / "extractor" / "youtube" / "jsc" / "_builtin" / "vendor"
            vendor_dir.mkdir(parents=True)
            (pkg_root / "__init__.py").write_text("", encoding="utf-8")
            (vendor_dir / "_info.py").write_text("VERSION = '0.9.0'\n", encoding="utf-8")
            with (
                patch("legends_ytdlp.tools.importlib.metadata.version", return_value="2026.12.12"),
                patch("legends_ytdlp.tools.importlib.metadata.requires", return_value=[]),
                patch("legends_ytdlp.tools.importlib.util.find_spec", return_value=SimpleNamespace(origin=str(pkg_root / "__init__.py"))),
            ):
                self.assertEqual(expected_ytdlp_ejs_version(ytdlp_pip), "0.9.0")

        # 4. External venv pip script resolves sibling vendor/_info.py when active env has a different release
        with tempfile.TemporaryDirectory() as tmp:
            other_env = Path(tmp) / "other-venv"
            scripts_dir = other_env / "Scripts"
            vendor_dir = other_env / "Lib" / "site-packages" / "yt_dlp" / "extractor" / "youtube" / "jsc" / "_builtin" / "vendor"
            scripts_dir.mkdir(parents=True)
            vendor_dir.mkdir(parents=True)
            other_exe = scripts_dir / "yt-dlp.exe"
            other_exe.write_bytes(b"")
            (vendor_dir / "_info.py").write_text("VERSION = '0.9.0'\n", encoding="utf-8")
            (other_env / "Lib" / "site-packages" / "yt_dlp" / "version.py").write_text(
                "__version__ = '2026.12.12'\n", encoding="utf-8"
            )
            other_tool = ToolInfo("yt-dlp", other_exe, "2026.12.12", True, "yt-dlp found")
            with (
                patch("legends_ytdlp.tools.importlib.metadata.version", side_effect=importlib.metadata.PackageNotFoundError("yt-dlp")),
                patch("legends_ytdlp.tools.importlib.metadata.requires", side_effect=importlib.metadata.PackageNotFoundError("yt-dlp")),
            ):
                self.assertEqual(expected_ytdlp_ejs_version(other_tool), "0.9.0")
                # Stale sibling site-packages with a different yt-dlp __version__ is ignored
                newer_standalone = ToolInfo("yt-dlp", other_exe, "2026.12.20", True, "yt-dlp found")
                self.assertIsNone(expected_ytdlp_ejs_version(newer_standalone))

    def test_find_ytdlp_prefers_newer_managed_binary_over_older_venv(self) -> None:
        import tempfile
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            venv_bin = root / "venv" / "yt-dlp.exe"
            local_bin_dir = root / "local-bin"
            managed_bin = local_bin_dir / "yt-dlp.exe"
            venv_bin.parent.mkdir(parents=True)
            local_bin_dir.mkdir(parents=True)
            venv_bin.write_bytes(b"")
            managed_bin.write_bytes(b"")

            def fake_version(path: Path, *args: str) -> str:
                return "2026.12.12" if path.resolve() == managed_bin.resolve() else "2026.11.23"

            with (
                patch("legends_ytdlp.tools._candidate_from_env", return_value=None),
                patch("legends_ytdlp.tools._venv_ytdlp_candidates", return_value=[venv_bin]),
                patch("legends_ytdlp.tools.shutil.which", return_value=None),
                patch("legends_ytdlp.tools.LOCAL_BIN_DIR", local_bin_dir),
                patch("legends_ytdlp.tools.version_for", side_effect=fake_version),
                patch("legends_ytdlp.tools.ytdlp_stale_detail", return_value=None),
            ):
                info = find_ytdlp()
                self.assertTrue(info.ok)
                self.assertEqual(info.path.resolve(), managed_bin.resolve())
                self.assertEqual(info.version, "2026.12.12")

            # When venv binary is equal or newer, venv stays preferred
            def fake_version_venv_newer(path: Path, *args: str) -> str:
                return "2026.11.23" if path.resolve() == managed_bin.resolve() else "2026.12.12"

            with (
                patch("legends_ytdlp.tools._candidate_from_env", return_value=None),
                patch("legends_ytdlp.tools._venv_ytdlp_candidates", return_value=[venv_bin]),
                patch("legends_ytdlp.tools.shutil.which", return_value=None),
                patch("legends_ytdlp.tools.LOCAL_BIN_DIR", local_bin_dir),
                patch("legends_ytdlp.tools.version_for", side_effect=fake_version_venv_newer),
                patch("legends_ytdlp.tools.ytdlp_stale_detail", return_value=None),
            ):
                info = find_ytdlp()
                self.assertTrue(info.ok)
                self.assertEqual(info.path.resolve(), venv_bin.resolve())
                self.assertEqual(info.version, "2026.12.12")

    def test_find_js_runtime_supports_quickjs_and_bun(self) -> None:
        from unittest.mock import patch

        def only_qjs(name: str, *, env_var: str | None = None, extra_candidates=None):
            return Path("/usr/bin/qjs") if name == "qjs" else None

        with (
            patch("legends_ytdlp.tools.find_executable", side_effect=only_qjs),
            patch("legends_ytdlp.tools.version_for", return_value="QuickJS version 2025-04-26") as ver,
        ):
            rt = find_js_runtime()
            self.assertTrue(rt.ok)
            self.assertEqual(rt.detail, "quickjs")
            ver.assert_called_once_with(Path("/usr/bin/qjs"), "--help")

        def only_bun(name: str, *, env_var: str | None = None, extra_candidates=None):
            return Path("/usr/local/bin/bun") if name == "bun" else None

        with (
            patch("legends_ytdlp.tools.find_executable", side_effect=only_bun),
            patch("legends_ytdlp.tools.version_for", return_value="1.3.2") as ver,
        ):
            rt = find_js_runtime()
            self.assertTrue(rt.ok)
            self.assertEqual(rt.detail, "bun")
            ver.assert_called_once_with(Path("/usr/local/bin/bun"), "--version")

        with patch("legends_ytdlp.tools.find_executable", return_value=None):
            missing = find_js_runtime()
            self.assertFalse(missing.ok)
            self.assertIn("quickjs", missing.detail)
            self.assertIn("bun", missing.detail)

    def test_find_js_runtime_discovers_venv_deno(self) -> None:
        import tempfile
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            venv_deno = Path(tmp) / "deno.exe"
            venv_deno.write_bytes(b"")
            with (
                patch("legends_ytdlp.tools._candidate_from_env", return_value=None),
                patch("legends_ytdlp.tools._venv_executable_candidates", return_value=[venv_deno]),
                patch("legends_ytdlp.tools.shutil.which", return_value=None),
                patch("legends_ytdlp.tools.version_for", return_value="deno 2.9.9"),
            ):
                rt = find_js_runtime()
                self.assertTrue(rt.ok)
                self.assertEqual(rt.detail, "deno")
                self.assertEqual(rt.path, venv_deno)
                self.assertEqual(rt.version, "deno 2.9.9")
