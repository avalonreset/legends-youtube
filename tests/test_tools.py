import unittest
from datetime import date
from pathlib import Path

from legends_ytdlp.tools import (
    MIN_SAFE_YTDLP_VERSION,
    SafeGitHubRedirectHandler,
    compare_ytdlp_versions,
    download_file,
    expected_sha256_from_sums,
    fetch_upstream_ytdlp_version,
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

        with (
            patch("legends_ytdlp.tools.importlib.util.find_spec", return_value=SimpleNamespace(origin="yt_dlp_ejs/__init__.py")),
            patch("legends_ytdlp.tools.importlib.metadata.version", return_value="0.8.0"),
        ):
            present = find_ytdlp_ejs()
            self.assertTrue(present.ok)
            self.assertEqual(present.version, "0.8.0")
