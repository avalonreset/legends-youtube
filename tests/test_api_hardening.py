"""BL-053 hermetic hardening tests: draft privacy guards, quota accounting and 403 handling,
OAuth refresh failure, Analytics date range and pagination, metadata length limits.

Every HTTP call is served by a scripted fake opener. A class-level guard on
urllib.request.OpenerDirector.open fails any test that tries to reach the network.
Tests marked expectedFailure document known product gaps (see the BL-053 receipt
OWNER STEP entries); they flip to "unexpected success" once the gap is fixed.
"""
from __future__ import annotations

import datetime
import email.message
import io
import json
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, Callable
from unittest.mock import patch

from legends_youtube.analytics import parse_analytics_api_response
from legends_youtube.api import YouTubeClient, YouTubeError
from legends_youtube.cli import build_parser, main
from legends_youtube.metadata import (
    canonical_plan_sha256,
    execute_metadata_plan,
    generate_link_migration_plan,
    validate_metadata_plan,
)
from legends_youtube.quota import plan_quota_budget
from legends_youtube.upload import (
    _canonical_draft_plan_sha256,
    build_resumable_insert_body,
    execute_private_draft_upload,
    freeze_draft_plan,
    sha256_file,
    verify_frozen_draft_plan,
)

CHANNEL = "UC_x5XG1OV2P6uZZ5FSM9Ttw"
PHRASE = f"UPLOAD_PRIVATE_DRAFT {CHANNEL}"
# Token-shaped fakes assembled at runtime so secret scanners do not flag the source.
FAKE_REFRESH = "1//" + "0g" + "FakeRefreshTokenValue" + "x" * 12
FAKE_SECRET = "GOCSPX-" + "FakeClientSecretValue123"
TOKEN_URL = "https://oauth2.googleapis.com/token"
QUOTA_BODY = {
    "error": {
        "code": 403,
        "message": "The request cannot be completed because you have exceeded your quota.",
        "errors": [{"message": "quota", "domain": "youtube.quota", "reason": "quotaExceeded"}],
    }
}


def _png(width: int = 1280, height: int = 720) -> bytes:
    import struct

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + ihdr
        + struct.pack(">I", 0)
        + struct.pack(">I", 0)
        + b"IEND"
        + struct.pack(">I", 0)
    )


class FakeResp:
    def __init__(self, body: bytes | dict | list = b"", headers: dict[str, str] | None = None) -> None:
        self._body = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        self.headers = headers or {}
        self.status = 200

    def read(self, _n: int = -1) -> bytes:
        return self._body

    def __enter__(self) -> "FakeResp":
        return self

    def __exit__(self, *args: Any) -> None:
        return None


def http_error(url: str, code: int, body: bytes | dict = b"") -> urllib.error.HTTPError:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    return urllib.error.HTTPError(url, code, "err", email.message.Message(), io.BytesIO(raw))


class ScriptedOpener:
    """Serves one scripted item per open(): a FakeResp, an exception, or a callable(req)."""

    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)
        self.requests: list[urllib.request.Request] = []

    def open(self, req: urllib.request.Request, timeout: float | None = None) -> FakeResp:
        self.requests.append(req)
        if not self.script:
            raise AssertionError(f"Unscripted request: {req.get_method()} {req.full_url}")
        item = self.script.pop(0)
        if callable(item) and not isinstance(item, BaseException):
            item = item(req)
        if isinstance(item, BaseException):
            raise item
        return item


def _no_network(*_a: Any, **_k: Any) -> None:
    raise AssertionError("Hermetic test attempted a real network call.")


class HermeticTestCase(unittest.TestCase):
    def setUp(self) -> None:
        guard = patch.object(urllib.request.OpenerDirector, "open", side_effect=_no_network)
        guard.start()
        self.addCleanup(guard.stop)

    def scripted(self, client: YouTubeClient, script: list[Any]) -> ScriptedOpener:
        opener = ScriptedOpener(script)
        p = patch.object(client._opener, "open", side_effect=opener.open)
        p.start()
        self.addCleanup(p.stop)
        return opener

    def run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()


def _assets(root: Path, *, title: str = "a private draft title\n", desc: str = "00:00 intro\n") -> dict[str, Path]:
    paths = {
        "video": root / "video.mp4",
        "title": root / "title.txt",
        "description": root / "description.txt",
        "thumbnail": root / "thumb.png",
    }
    paths["video"].write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 4096)
    paths["title"].write_bytes(title.encode("utf-8"))
    paths["description"].write_bytes(desc.encode("utf-8"))
    paths["thumbnail"].write_bytes(_png())
    return paths


def _freeze(paths: dict[str, Path], **kw: Any) -> dict[str, Any]:
    return freeze_draft_plan(
        video_path=paths["video"],
        title_path=paths["title"],
        description_path=paths["description"],
        thumbnail_path=paths["thumbnail"],
        channel_id=CHANNEL,
        **kw,
    )


# ---------------------------------------------------------------------------
# 1. Draft-upload guards: private by construction, never public or unlisted
# ---------------------------------------------------------------------------
class DraftUploadPrivacyGuardTests(HermeticTestCase):
    def setUp(self) -> None:
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.paths = _assets(self.root)

    def test_freeze_and_insert_body_are_private_with_no_publish_schedule(self) -> None:
        frozen = _freeze(self.paths)
        self.assertEqual(frozen["plan"]["privacyStatus"], "private")
        body = build_resumable_insert_body(frozen["plan"])
        self.assertEqual(body["status"]["privacyStatus"], "private")
        self.assertNotIn("publishAt", body["status"])
        self.assertFalse(body["status"]["selfDeclaredMadeForKids"])

    def test_verify_rejects_public_unlisted_and_casing_even_with_recomputed_hash(self) -> None:
        frozen = _freeze(self.paths)
        for bad in ("public", "unlisted", "PRIVATE", "", None):
            with self.subTest(privacy=bad):
                forged = json.loads(json.dumps(frozen))
                forged["plan"]["privacyStatus"] = bad
                forged["plan_sha256"] = _canonical_draft_plan_sha256(forged["plan"])
                with self.assertRaisesRegex(YouTubeError, "privacyStatus='private'"):
                    verify_frozen_draft_plan(forged)
                # Bare inner plan (no envelope / no hash) must be rejected as well.
                with self.assertRaisesRegex(YouTubeError, "privacyStatus='private'"):
                    verify_frozen_draft_plan(forged["plan"])

    def test_insert_body_refuses_non_private_and_ignores_injected_status(self) -> None:
        for bad in ("public", "unlisted", None):
            with self.subTest(privacy=bad):
                with self.assertRaises(YouTubeError):
                    build_resumable_insert_body({"privacyStatus": bad, "title": "t", "description": ""})
        injected = {
            "privacyStatus": "private",
            "title": "t",
            "description": "",
            "publishAt": "2026-12-31T00:00:00Z",
            "status": {"privacyStatus": "public"},
        }
        body = build_resumable_insert_body(injected)
        self.assertEqual(body["status"]["privacyStatus"], "private")
        self.assertNotIn("publishAt", body["status"])
        self.assertNotIn("publishAt", body)

    def test_wrong_confirm_phrase_makes_zero_network_calls(self) -> None:
        frozen = _freeze(self.paths)
        client = YouTubeClient(access_token="tok")
        opener = self.scripted(client, [])
        with patch.object(client, "get_channel", side_effect=AssertionError("must not verify channel")):
            for phrase in ("", "UPLOAD_PRIVATE_DRAFT", f"UPLOAD_PUBLIC {CHANNEL}", PHRASE.lower()):
                with self.subTest(phrase=phrase):
                    with self.assertRaisesRegex(YouTubeError, "Confirmation phrase mismatch"):
                        execute_private_draft_upload(client, frozen, confirm_phrase=phrase, apply=True)
        self.assertEqual(opener.requests, [])

    def test_live_upload_sends_private_body_after_channel_check(self) -> None:
        frozen = _freeze(self.paths)
        client = YouTubeClient(access_token="tok")
        session = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&upload_id=s1"
        opener = self.scripted(
            client,
            [
                FakeResp(b"", {"Location": session}),
                FakeResp({"id": "VidPriv0001", "status": {"privacyStatus": "private"}}),
            ],
        )
        with patch.object(client, "get_channel", return_value={"id": CHANNEL}) as gc:
            res = execute_private_draft_upload(client, frozen, confirm_phrase=PHRASE, apply=True)
        gc.assert_called_once_with(mine=True)
        self.assertEqual(res["privacy_status"], "private")
        init = opener.requests[0]
        self.assertEqual(init.get_method(), "POST")
        q = urllib.parse.parse_qs(urllib.parse.urlparse(init.full_url).query)
        self.assertIn("status", q["part"][0].split(","))
        sent = json.loads(init.data.decode("utf-8"))
        self.assertEqual(sent["status"]["privacyStatus"], "private")
        self.assertEqual(opener.requests[1].get_method(), "PUT")

    def test_cli_draft_upload_without_apply_is_offline_dry_run(self) -> None:
        frozen = _freeze(self.paths)
        plan_path = self.root / "plan.json"
        plan_path.write_text(json.dumps(frozen), encoding="utf-8")
        with patch("legends_youtube.cli.resolve_credentials", side_effect=AssertionError("no creds on dry run")):
            code, out, _err = self.run_cli(["draft-upload", "--plan", str(plan_path)])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["mode"], "dry_run_verified")
        self.assertEqual(payload["insert_body"]["status"]["privacyStatus"], "private")

    def test_upload_init_403_quota_raises_before_any_bytes(self) -> None:
        frozen = _freeze(self.paths)
        client = YouTubeClient(access_token="tok")
        init_url = "https://www.googleapis.com/upload/youtube/v3/videos"
        opener = self.scripted(client, [http_error(init_url, 403, QUOTA_BODY)])
        with patch.object(client, "get_channel", return_value={"id": CHANNEL}):
            with self.assertRaises(YouTubeError) as ctx:
                execute_private_draft_upload(client, frozen, confirm_phrase=PHRASE, apply=True)
        self.assertEqual(ctx.exception.status, 403)
        self.assertIn("quotaExceeded", str(ctx.exception))
        self.assertEqual([r.get_method() for r in opener.requests], ["POST"])

    @unittest.expectedFailure
    def test_known_gap_upload_init_403_exposes_quota_reason(self) -> None:
        """OWNER STEP 2: upload.py:421 drops reason/domain, so callers cannot back off on quotaExceeded."""
        frozen = _freeze(self.paths)
        client = YouTubeClient(access_token="tok")
        self.scripted(client, [http_error("https://www.googleapis.com/upload/youtube/v3/videos", 403, QUOTA_BODY)])
        with patch.object(client, "get_channel", return_value={"id": CHANNEL}):
            with self.assertRaises(YouTubeError) as ctx:
                execute_private_draft_upload(client, frozen, confirm_phrase=PHRASE, apply=True)
        self.assertEqual(ctx.exception.reason, "quotaExceeded")

    @unittest.expectedFailure
    def test_known_gap_upload_rejects_server_reported_non_private(self) -> None:
        """OWNER STEP 3: upload.py:497 echoes whatever privacyStatus the server returns instead of failing loud."""
        frozen = _freeze(self.paths)
        client = YouTubeClient(access_token="tok")
        self.scripted(
            client,
            [
                FakeResp(b"", {"Location": "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=s2"}),
                FakeResp({"id": "VidPub00001", "status": {"privacyStatus": "public"}}),
            ],
        )
        with patch.object(client, "get_channel", return_value={"id": CHANNEL}):
            with self.assertRaises(YouTubeError):
                execute_private_draft_upload(client, frozen, confirm_phrase=PHRASE, apply=True)


# ---------------------------------------------------------------------------
# 2. Quota accounting and 403 quotaExceeded handling (no hammering, batch halts)
# ---------------------------------------------------------------------------
class _MiniFake(YouTubeClient):
    def __init__(self, videos: dict[str, dict[str, Any]], *, fail_update_on: str = "", fail_readback: bool = False) -> None:
        super().__init__(access_token="fake")
        self.store = json.loads(json.dumps(videos))
        self.fail_update_on = fail_update_on
        self.fail_readback = fail_readback
        self.updates: list[str] = []
        self.list_calls = 0

    def list_videos_by_ids(self, video_ids: list[str], *, part: str = "") -> list[dict[str, Any]]:
        self.list_calls += 1
        if self.fail_readback and self.updates:
            raise YouTubeError("quota", status=403, reason="quotaExceeded", domain="youtube.quota")
        return [json.loads(json.dumps(self.store[v])) for v in video_ids if v in self.store]

    def update_video_snippet(self, *, video_id: str, snippet: dict[str, Any], etag: str) -> dict[str, Any]:
        if video_id == self.fail_update_on:
            raise YouTubeError("quota", status=403, reason="quotaExceeded", domain="youtube.quota")
        self.updates.append(video_id)
        self.store[video_id]["snippet"] = dict(snippet)
        self.store[video_id]["etag"] = etag + "_v2"
        return json.loads(json.dumps(self.store[video_id]))


def _videos(*ids: str) -> dict[str, dict[str, Any]]:
    return {
        v: {
            "id": v,
            "etag": f"etag-{v}",
            "snippet": {"title": f"old {v}", "description": "d", "categoryId": "27", "channelId": CHANNEL},
            "status": {"privacyStatus": "private"},
        }
        for v in ids
    }


def _plan(*ids: str) -> dict[str, Any]:
    plan = {"schemaVersion": 1, "allowedVideoIds": list(ids), "updates": [{"videoId": v, "title": f"new {v}"} for v in ids]}
    return plan


class QuotaAccountingAndBackoffTests(HermeticTestCase):
    def test_metadata_accounting_and_wave_split(self) -> None:
        res = plan_quota_budget(metadata_updates=200)
        self.assertEqual(res["usable_daily_units"], 9500)
        self.assertEqual(res["breakdown"]["metadata_update_units"], 4 + 200 * 50 + 200)
        self.assertEqual(res["total_estimated_units"], 10204)
        self.assertFalse(res["fits_in_single_day"])
        self.assertEqual(res["estimated_days_required"], 2)
        waves = res["recommended_waves"]
        self.assertEqual([w["items"] for w in waves], [186, 14])
        self.assertEqual([w["estimated_units"] for w in waves], [4 + 186 * 51, 1 + 14 * 51])
        for w in waves:
            self.assertLessEqual(w["estimated_units"], res["usable_daily_units"])
        self.assertTrue(any("exceeding usable single-day budget" in m for m in res["warnings"]))

    def test_draft_upload_accounting_and_granular_cap(self) -> None:
        res = plan_quota_budget(draft_uploads=101)
        self.assertEqual(res["breakdown"]["draft_upload_units"], 101 * 202)
        self.assertEqual(res["estimated_days_required"], 3)
        self.assertEqual(res["safe_daily_capacities"]["max_video_uploads_per_day"], 47)
        self.assertTrue(any("videos.insert calls/day" in m for m in res["warnings"]))
        bare = plan_quota_budget(draft_uploads=10, include_preflight_and_readback=False)
        self.assertEqual(bare["breakdown"]["draft_upload_units"], 1000)
        self.assertTrue(bare["fits_in_single_day"])

    def test_batch_stats_bucket_is_off_main_pool(self) -> None:
        res = plan_quota_budget(batch_stats_calls=10_001)
        self.assertEqual(res["total_estimated_units"], 0)
        self.assertEqual(res["breakdown"]["batch_stats_dedicated_units"], 10_001)
        self.assertEqual(res["estimated_days_required"], 2)
        self.assertFalse(res["fits_in_single_day"])

    def test_invalid_budget_inputs_raise(self) -> None:
        for kw in ({"daily_limit": 0}, {"daily_limit": 100, "safety_reserve": 100}, {"safety_reserve": -1}):
            with self.subTest(kw=kw):
                with self.assertRaises(ValueError):
                    plan_quota_budget(**kw)

    def test_403_quota_exceeded_is_structured_and_not_retried_or_refreshed(self) -> None:
        client = YouTubeClient(access_token="tok", refresh_token=FAKE_REFRESH, client_id="cid", client_secret=FAKE_SECRET)
        url = "https://www.googleapis.com/youtube/v3/videos"
        opener = self.scripted(client, [http_error(url, 403, QUOTA_BODY)])
        with self.assertRaises(YouTubeError) as ctx:
            client.request_json("GET", url, params={"part": "id", "id": "VidPriv0001"})
        exc = ctx.exception
        self.assertEqual((exc.status, exc.reason, exc.domain), (403, "quotaExceeded", "youtube.quota"))
        self.assertEqual(len(opener.requests), 1)  # no retry, no token refresh on 403
        self.assertEqual(client.access_token, "tok")

    def test_403_rate_limit_and_non_json_bodies(self) -> None:
        client = YouTubeClient(api_key="AIza" + "FakeKeyValue" + "y" * 16)
        url = "https://www.googleapis.com/youtube/v3/search"
        rate = {"error": {"message": "slow down", "errors": [{"reason": "rateLimitExceeded", "domain": "youtube.quota"}]}}
        self.scripted(client, [http_error(url, 403, rate), http_error(url, 403, b"<html>Forbidden</html>")])
        with self.assertRaises(YouTubeError) as ctx:
            client.request_json("GET", url)
        self.assertEqual(ctx.exception.reason, "rateLimitExceeded")
        with self.assertRaises(YouTubeError) as ctx2:
            client.request_json("GET", url)
        self.assertEqual(ctx2.exception.status, 403)
        self.assertIsNone(ctx2.exception.reason)
        self.assertIn("Forbidden", str(ctx2.exception))
        self.assertNotIn("FakeKeyValue", str(ctx2.exception))

    def test_metadata_batch_halts_on_quota_exceeded(self) -> None:
        ids = ("VidAAAAAAA1", "VidBBBBBBB2", "VidCCCCCCC3")
        client = _MiniFake(_videos(*ids), fail_update_on=ids[1])
        plan = _plan(*ids)
        sha = canonical_plan_sha256(validate_metadata_plan(plan))
        sleeps: list[float] = []
        with self.assertRaises(YouTubeError) as ctx:
            execute_metadata_plan(client, plan, expected_plan_sha256=sha, confirm=True, _sleep_fn=sleeps.append)
        self.assertEqual(ctx.exception.reason, "quotaExceeded")
        self.assertEqual(client.updates, [ids[0]])  # third video never attempted
        self.assertEqual(sleeps, [])

    def test_readback_quota_error_is_not_swallowed_by_retry_loop(self) -> None:
        ids = ("VidAAAAAAA1",)
        client = _MiniFake(_videos(*ids), fail_readback=True)
        plan = _plan(*ids)
        sha = canonical_plan_sha256(validate_metadata_plan(plan))
        sleeps: list[float] = []
        with self.assertRaises(YouTubeError) as ctx:
            execute_metadata_plan(client, plan, expected_plan_sha256=sha, confirm=True, _sleep_fn=sleeps.append)
        self.assertEqual(ctx.exception.reason, "quotaExceeded")
        self.assertEqual(sleeps, [])
        self.assertEqual(client.list_calls, 2)  # preflight + one readback, no retries

    def test_readback_backoff_is_linear_and_bounded(self) -> None:
        vid = "VidAAAAAAA1"
        client = _MiniFake(_videos(vid))
        real_list = client.list_videos_by_ids
        stale_reads = {"n": 0}

        def eventually_consistent(video_ids: list[str], *, part: str = "") -> list[dict[str, Any]]:
            items = real_list(video_ids, part=part)
            if client.updates and stale_reads["n"] < 2:
                stale_reads["n"] += 1
                items[0]["snippet"]["title"] = f"old {vid}"
            return items

        client.list_videos_by_ids = eventually_consistent  # type: ignore[method-assign]
        plan = _plan(vid)
        sha = canonical_plan_sha256(validate_metadata_plan(plan))
        sleeps: list[float] = []
        res = execute_metadata_plan(
            client, plan, expected_plan_sha256=sha, confirm=True, readback_backoff_seconds=2.0, _sleep_fn=sleeps.append
        )
        self.assertEqual(sleeps, [2.0, 4.0])
        self.assertEqual(res["results"][0]["readback_attempts"], 3)

        stale_reads["n"] = -100  # never converges
        client.store[vid]["snippet"]["title"] = f"old {vid}"
        sleeps.clear()
        with self.assertRaisesRegex(YouTubeError, r"after 3 readback attempt"):
            execute_metadata_plan(
                client, plan, expected_plan_sha256=sha, confirm=True, readback_retries=3, _sleep_fn=sleeps.append
            )
        self.assertEqual(len(sleeps), 2)

    def test_cli_surfaces_quota_reason_in_error_payload(self) -> None:
        err = YouTubeError("quota", status=403, reason="quotaExceeded", domain="youtube.quota")
        with (
            patch("legends_youtube.cli.resolve_credentials", return_value={"access_token": "tok"}),
            patch.object(YouTubeClient, "query_analytics_report", side_effect=err),
        ):
            code, _out, errtxt = self.run_cli(
                ["analytics-audit", "--live", "--start-date", "2026-11-01", "--end-date", "2026-11-30"]
            )
        self.assertEqual(code, 1)
        payload = json.loads(errtxt)
        self.assertEqual((payload["ok"], payload["status"], payload["reason"]), (False, 403, "quotaExceeded"))


# ---------------------------------------------------------------------------
# 3. OAuth token refresh failure paths
# ---------------------------------------------------------------------------
class OAuthRefreshFailureTests(HermeticTestCase):
    def _client(self, **kw: Any) -> YouTubeClient:
        base = {"refresh_token": FAKE_REFRESH, "client_id": "cid.apps.googleusercontent.com", "client_secret": FAKE_SECRET}
        base.update(kw)
        return YouTubeClient(**base)

    def test_invalid_grant_is_structured_hinted_and_scrubbed(self) -> None:
        client = self._client()
        body = {"error": "invalid_grant", "error_description": f"Token {FAKE_REFRESH} expired; secret {FAKE_SECRET}"}
        opener = self.scripted(client, [http_error(TOKEN_URL, 400, body)])
        with self.assertRaises(YouTubeError) as ctx:
            client.ensure_access_token()
        exc = ctx.exception
        self.assertEqual((exc.status, exc.reason), (400, "oauthRefreshFailed"))
        self.assertIn("7 days", str(exc))
        self.assertNotIn(FAKE_REFRESH, str(exc))
        self.assertNotIn(FAKE_SECRET, str(exc))
        self.assertEqual(client.access_token, "")
        req = opener.requests[0]
        self.assertEqual(req.get_method(), "POST")
        form = urllib.parse.parse_qs(req.data.decode("utf-8"))
        self.assertEqual(form["grant_type"], ["refresh_token"])

    def test_non_invalid_grant_failure_has_no_testing_mode_hint(self) -> None:
        client = self._client()
        self.scripted(client, [http_error(TOKEN_URL, 401, {"error": "invalid_client"})])
        with self.assertRaises(YouTubeError) as ctx:
            client.refresh_access_token()
        self.assertEqual(ctx.exception.status, 401)
        self.assertNotIn("7 days", str(ctx.exception))

    def test_network_error_and_bad_token_payloads(self) -> None:
        client = self._client()
        self.scripted(
            client,
            [
                urllib.error.URLError("connection reset"),
                FakeResp(b"not json"),
                FakeResp(b"[]"),
                FakeResp({"token_type": "Bearer"}),
            ],
        )
        expected = ["Network error during OAuth refresh", "Invalid JSON", "did not return a JSON object", "no access_token"]
        for needle in expected:
            with self.subTest(needle=needle):
                with self.assertRaisesRegex(YouTubeError, needle):
                    client.refresh_access_token()
        self.assertEqual(client.access_token, "")

    def test_missing_pieces_and_non_google_token_url_fail_before_network(self) -> None:
        for kw in ({"refresh_token": ""}, {"client_id": ""}, {"client_secret": ""}):
            with self.subTest(missing=kw):
                client = self._client(**kw)
                with self.assertRaisesRegex(YouTubeError, "requires YOUTUBE_REFRESH_TOKEN"):
                    client.refresh_access_token()
                with self.assertRaisesRegex(YouTubeError, "Missing OAuth credentials"):
                    client.ensure_access_token()
        evil = self._client(token_url="https://evil.example.com/token")
        opener = self.scripted(evil, [])
        with self.assertRaisesRegex(YouTubeError, "non-Google API host"):
            evil.refresh_access_token()
        self.assertEqual(opener.requests, [])

    def test_401_then_refresh_failure_does_not_retry_api(self) -> None:
        client = self._client(access_token="expired")
        api = "https://www.googleapis.com/youtube/v3/channels"
        opener = self.scripted(
            client,
            [http_error(api, 401, {"error": {"message": "expired"}}), http_error(TOKEN_URL, 400, {"error": "invalid_grant"})],
        )
        with self.assertRaises(YouTubeError) as ctx:
            client.request_json("GET", api, params={"mine": "true"})
        self.assertEqual(ctx.exception.reason, "oauthRefreshFailed")
        self.assertEqual(len(opener.requests), 2)
        self.assertIn("oauth2.googleapis.com", opener.requests[1].full_url)

    def test_401_after_successful_refresh_is_not_looped(self) -> None:
        client = self._client(access_token="expired")
        api = "https://www.googleapis.com/youtube/v3/channels"
        opener = self.scripted(
            client,
            [
                http_error(api, 401, {"error": {"message": "expired"}}),
                FakeResp({"access_token": "fresh-token-value"}),
                http_error(api, 401, {"error": {"message": "still unauthorized", "errors": [{"reason": "authError"}]}}),
            ],
        )
        with self.assertRaises(YouTubeError) as ctx:
            client.request_json("GET", api)
        self.assertEqual((ctx.exception.status, ctx.exception.reason), (401, "authError"))
        self.assertEqual(len(opener.requests), 3)
        retry = opener.requests[2]
        self.assertEqual(retry.get_header("Authorization"), "Bearer fresh-token-value")
        self.assertNotIn("_retried_oauth_refresh", {k.lower() for k, _ in retry.header_items()})

    def test_401_without_refresh_credentials_fails_fast(self) -> None:
        client = YouTubeClient(access_token="expired")
        api = "https://www.googleapis.com/youtube/v3/channels"
        opener = self.scripted(client, [http_error(api, 401, {"error": {"message": "expired"}})])
        with self.assertRaises(YouTubeError) as ctx:
            client.request_json("GET", api)
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(len(opener.requests), 1)

    def test_draft_upload_aborts_when_refresh_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            frozen = _freeze(_assets(Path(tmp)))
            client = self._client()
            opener = self.scripted(client, [http_error(TOKEN_URL, 400, {"error": "invalid_grant"})])
            with self.assertRaises(YouTubeError) as ctx:
                execute_private_draft_upload(client, frozen, confirm_phrase=PHRASE, apply=True)
        self.assertEqual(ctx.exception.reason, "oauthRefreshFailed")
        self.assertEqual(len(opener.requests), 1)
        self.assertNotIn("/upload/", opener.requests[0].full_url)


# ---------------------------------------------------------------------------
# 4. Analytics date range and pagination (Data + Analytics API mocked)
# ---------------------------------------------------------------------------
class AnalyticsDateRangeAndPaginationTests(HermeticTestCase):
    def test_analytics_query_params_host_and_auth(self) -> None:
        client = YouTubeClient(access_token="tok")
        opener = self.scripted(client, [FakeResp({"rows": []}), FakeResp({"rows": []})])
        client.query_analytics_report(start_date="2026-11-01", end_date="2026-11-30")
        client.query_analytics_report(start_date="2026-11-01", end_date="2026-11-30", filters="video==VidAAAAAAA1", max_results=25)
        first, second = opener.requests
        parsed = urllib.parse.urlparse(first.full_url)
        self.assertEqual((parsed.hostname, parsed.path), ("youtubeanalytics.googleapis.com", "/v2/reports"))
        q = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(q["startDate"], ["2026-11-01"])
        self.assertEqual(q["endDate"], ["2026-11-30"])
        self.assertEqual(q["ids"], ["channel==MINE"])
        self.assertEqual(q["maxResults"], ["200"])
        self.assertNotIn("filters", q)
        self.assertNotIn("key", q)
        self.assertEqual(first.get_header("Authorization"), "Bearer tok")
        q2 = urllib.parse.parse_qs(urllib.parse.urlparse(second.full_url).query)
        self.assertEqual((q2["filters"], q2["maxResults"]), (["video==VidAAAAAAA1"], ["25"]))

    def test_analytics_requires_oauth_and_never_sends_api_key(self) -> None:
        client = YouTubeClient(api_key="AIza" + "FakeKeyValue" + "z" * 16)
        opener = self.scripted(client, [])
        with self.assertRaisesRegex(YouTubeError, "Missing OAuth credentials"):
            client.query_analytics_report(start_date="2026-11-01", end_date="2026-11-30")
        self.assertEqual(opener.requests, [])

    def test_cli_rejects_malformed_and_inverted_dates_before_any_call(self) -> None:
        bad = [
            ("2026-1-01", "2026-11-30"),
            ("20261101", "2026-11-30"),
            ("2026-02-30", "2026-03-01"),
            ("2026-11-01T00:00", "2026-11-30"),
            ("2026-11-30", "2026-11-01"),
        ]
        with (
            patch("legends_youtube.cli.resolve_credentials", side_effect=AssertionError("must validate first")),
            patch.object(YouTubeClient, "query_analytics_report", side_effect=AssertionError("must not query")),
        ):
            for start, end in bad:
                with self.subTest(start=start, end=end):
                    code, _o, errtxt = self.run_cli(["analytics-audit", "--live", "--start-date", start, "--end-date", end])
                    self.assertEqual(code, 1)
                    self.assertIn("date", json.loads(errtxt)["error"].lower())

    def test_cli_same_day_range_and_default_90_day_window(self) -> None:
        report = {"columnHeaders": [{"name": "video"}, {"name": "views"}], "rows": [["VidAAAAAAA1", 10]]}
        with (
            patch("legends_youtube.cli.resolve_credentials", return_value={"access_token": "tok"}),
            patch.object(YouTubeClient, "query_analytics_report", return_value=report) as q,
        ):
            code, out, _e = self.run_cli(["analytics-audit", "--live", "--start-date", " 2026-11-15 ", "--end-date", "2026-11-15"])
        self.assertEqual(code, 0)
        q.assert_called_once_with(start_date="2026-11-15", end_date="2026-11-15")
        payload = json.loads(out)
        self.assertEqual((payload["row_count"], payload["rows"][0]["views"]), (1, 10))
        args = build_parser().parse_args(["analytics-audit"])
        start = datetime.date.fromisoformat(args.start_date)
        end = datetime.date.fromisoformat(args.end_date)
        self.assertEqual((end - start).days, 90)

    def test_parse_analytics_response_edge_shapes(self) -> None:
        self.assertEqual(parse_analytics_api_response({}), [])
        report = {
            "columnHeaders": [{"name": "video"}, {"name": "views"}, {}],
            "rows": [["VidAAAAAAA1", 5, 9], ["VidBBBBBBB2"], "garbage", None],
        }
        rows = parse_analytics_api_response(report)
        self.assertEqual(rows, [{"video": "VidAAAAAAA1", "views": 5, "col_2": 9}, {"video": "VidBBBBBBB2"}])

    def test_playlist_paging_tokens_batch_sizes_and_max_items(self) -> None:
        client = YouTubeClient(api_key="AIza" + "FakeKeyValue" + "w" * 16)

        def page(n: int, prefix: str, token: str | None) -> FakeResp:
            items = [{"contentDetails": {"videoId": f"{prefix}{i:06d}x"}} for i in range(n)]
            items.append({"contentDetails": {"videoId": "bad id"}})  # filtered
            body: dict[str, Any] = {"items": items}
            if token:
                body["nextPageToken"] = token
            return FakeResp(body)

        opener = self.scripted(client, [page(50, "Pg1A", "T2"), page(50, "Pg2B", "T3"), page(20, "Pg3C", "T4")])
        ids = client.list_playlist_video_ids("UU" + "x" * 22, max_items=120)
        self.assertEqual(len(ids), 120)
        qs = [urllib.parse.parse_qs(urllib.parse.urlparse(r.full_url).query) for r in opener.requests]
        self.assertEqual([q["maxResults"][0] for q in qs], ["50", "50", "20"])
        self.assertEqual([q.get("pageToken", [None])[0] for q in qs], [None, "T2", "T3"])
        self.assertEqual(len(opener.requests), 3)  # stops at max_items despite T4

        short = self.scripted(client, [page(3, "OnP4", None)])
        self.assertEqual(len(client.list_playlist_video_ids("UU" + "y" * 22)), 3)
        self.assertEqual(len(short.requests), 1)

    def test_video_and_batch_stats_chunking(self) -> None:
        client = YouTubeClient(api_key="AIza" + "FakeKeyValue" + "v" * 16)
        ids = [f"Vid{i:07d}x" for i in range(120)]
        echo: Callable[[urllib.request.Request], FakeResp] = lambda req: FakeResp(
            {"items": [{"id": v} for v in urllib.parse.parse_qs(urllib.parse.urlparse(req.full_url).query)["id"][0].split(",")]}
        )
        opener = self.scripted(client, [echo] * 6)
        self.assertEqual(len(client.list_videos_by_ids(ids)), 120)
        self.assertEqual(len(client.batch_get_video_stats(ids)), 120)
        sizes = [len(urllib.parse.parse_qs(urllib.parse.urlparse(r.full_url).query)["id"][0].split(",")) for r in opener.requests]
        self.assertEqual(sizes, [50, 50, 20, 50, 50, 20])
        self.assertTrue(all(r.full_url.split("?")[0].endswith("/videos:batchGetStats") for r in opener.requests[3:]))
        with self.assertRaises(YouTubeError):
            client.list_videos_by_ids(["short"])

    @unittest.expectedFailure
    def test_known_gap_live_analytics_pages_past_first_200_rows(self) -> None:
        """OWNER STEP 4: api.py:790 / cli.py:908 issue one reports.query; channels with >200 videos are truncated."""
        page1 = {"columnHeaders": [{"name": "video"}], "rows": [[f"Vid{i:07d}x"] for i in range(200)]}
        page2 = {"columnHeaders": [{"name": "video"}], "rows": [[f"Vid{i:07d}y"] for i in range(5)]}
        with (
            patch("legends_youtube.cli.resolve_credentials", return_value={"access_token": "tok"}),
            patch.object(YouTubeClient, "request_json", side_effect=[page1, page2, {"rows": []}]),
        ):
            code, out, _e = self.run_cli(["analytics-audit", "--live", "--start-date", "2026-11-01", "--end-date", "2026-11-30"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["row_count"], 205)


# ---------------------------------------------------------------------------
# 5. Metadata length limits (title 100 chars, description 5000, no angle brackets)
# ---------------------------------------------------------------------------
class MetadataLengthLimitTests(HermeticTestCase):
    def _one(self, **fields: Any) -> dict[str, Any]:
        entry = {"videoId": "VidAAAAAAA1"}
        entry.update(fields)
        return {"schemaVersion": 1, "allowedVideoIds": ["VidAAAAAAA1"], "updates": [entry]}

    def test_plan_title_and_description_boundaries(self) -> None:
        ok = [
            {"title": "t" * 100},
            {"title": "\U0001F600" * 100},
            {"title": "x", "description": "d" * 5000},
            {"description": ""},
        ]
        for fields in ok:
            with self.subTest(ok=list(fields)):
                validate_metadata_plan(self._one(**fields))
        bad = [
            ({"title": "t" * 101}, "1..100"),
            ({"title": ""}, "1..100"),
            ({"title": "   "}, "1..100"),
            ({"title": "a <b> title"}, "angle brackets"),
            ({"title": 42}, "must be a string"),
            ({"description": "d" * 5001}, "<= 5000"),
            ({"description": "see <here>"}, "angle brackets"),
            ({"tags": ["x"]}, "forbidden field"),
        ]
        for fields, needle in bad:
            with self.subTest(bad=list(fields), needle=needle):
                with self.assertRaisesRegex(YouTubeError, needle):
                    validate_metadata_plan(self._one(**fields))

    def test_freeze_enforces_limits_and_strips_trailing_newline(self) -> None:
        cases = [
            ("t" * 100 + "\r\n", "d" * 5000 + "\n", None),
            ("t" * 101, "d", "1..100"),
            ("\n", "d", "1..100"),
            ("ok", "d" * 5001, "<= 5000"),
            ("a > b", "d", "angle brackets"),
            ("ok", "x < y", "angle brackets"),
        ]
        for title, desc, needle in cases:
            with self.subTest(title=title[:10], needle=needle):
                with tempfile.TemporaryDirectory() as tmp:
                    paths = _assets(Path(tmp), title=title, desc=desc)
                    if needle is None:
                        frozen = _freeze(paths)
                        self.assertEqual(len(frozen["plan"]["title"]), 100)
                        self.assertEqual(len(frozen["plan"]["description"]), 5000)
                    else:
                        with self.assertRaisesRegex(YouTubeError, needle):
                            _freeze(paths)

    def test_verify_rechecks_limits_on_bare_plan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = _assets(Path(tmp), title="t" * 101, desc="d")
            plan = {
                "privacyStatus": "private",
                "channelId": CHANNEL,
                "title": "t" * 101,
                "description": "d",
                "paths": {k: str(v) for k, v in paths.items()},
                "sha256": {k: sha256_file(v) for k, v in paths.items()},
            }
            with self.assertRaisesRegex(YouTubeError, "length or angle-bracket"):
                verify_frozen_draft_plan(plan)

    def test_link_migration_cannot_push_description_past_limit(self) -> None:
        videos = [{"video_id": "VidAAAAAAA1", "format": "long", "description": "go https://a.example " + "d" * 4970}]
        with self.assertRaisesRegex(YouTubeError, "<= 5000"):
            generate_link_migration_plan(videos, find_url="https://a.example", replace_url="https://" + "b" * 60 + ".example")

    @unittest.expectedFailure
    def test_known_gap_description_limit_is_5000_utf8_bytes(self) -> None:
        """OWNER STEP 1: YouTube caps snippet.description at 5000 bytes; metadata.py:105 / upload.py:216 / upload.py:321 count code points."""
        with self.assertRaises(YouTubeError):
            validate_metadata_plan(self._one(description="\U0001F600" * 1700))  # 1700 chars, 6800 UTF-8 bytes


if __name__ == "__main__":
    unittest.main()
