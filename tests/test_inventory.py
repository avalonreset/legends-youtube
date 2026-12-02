import json
import unittest
from unittest.mock import patch

from legends_ytdlp.inventory import (
    create_batch_from_inventory,
    filter_entries,
    inventory_items,
    parse_inventory_json,
    run_ytdlp_inventory,
)
from legends_ytdlp.process import CommandResult
from legends_ytdlp.tools import ToolInfo


class InventoryTests(unittest.TestCase):
    def test_parse_flat_playlist_json_keeps_entries_and_warnings(self) -> None:
        stdout = json.dumps(
            {
                "_type": "playlist",
                "entries": [
                    {"id": "alpha123", "title": "Alpha"},
                    "not an entry",
                    {"id": "bravo456", "title": "Bravo"},
                ],
            }
        )
        stderr = "WARNING: skipped unavailable video\nERROR: ignored here\nwarning: lower-case warning"

        result = parse_inventory_json("https://www.youtube.com/@legends/videos", stdout, stderr)

        self.assertEqual(result.source_url, "https://www.youtube.com/@legends/videos")
        self.assertEqual([entry["id"] for entry in result.entries], ["alpha123", "bravo456"])
        self.assertEqual(
            result.warnings,
            ("WARNING: skipped unavailable video", "warning: lower-case warning"),
        )

    def test_filter_entries_by_live_status(self) -> None:
        entries = [
            {"id": "alpha123", "live_status": "not_live"},
            {"id": "bravo456", "live_status": "is_live"},
            {"id": "charlie789", "live_status": "was_live"},
            {"id": "delta000"},
        ]

        filtered = filter_entries(entries, live_statuses={"not_live", "was_live"})

        self.assertEqual([entry["id"] for entry in filtered], ["alpha123", "charlie789"])

    def test_inventory_items_create_canonical_urls_after_filtering(self) -> None:
        result = parse_inventory_json(
            "https://www.youtube.com/@legends/videos",
            json.dumps(
                {
                    "entries": [
                        {
                            "id": "alpha123",
                            "title": "Alpha",
                            "uploader": "Legends",
                            "duration": 60,
                            "upload_date": "20260528",
                            "live_status": "not_live",
                        },
                        {
                            "id": "bravo456",
                            "title": "Bravo",
                            "webpage_url": "https://www.youtube.com/watch?v=bravo456&feature=share",
                            "live_status": "is_live",
                        },
                    ]
                }
            ),
        )

        items = inventory_items(result, live_statuses={"not_live"})

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["position"], 1)
        self.assertEqual(items[0]["status"], "inventoried")
        self.assertEqual(items[0]["source_url"], "https://www.youtube.com/@legends/videos")
        self.assertEqual(items[0]["url"], "https://www.youtube.com/watch?v=alpha123")
        self.assertEqual(items[0]["id"], "alpha123")
        self.assertEqual(items[0]["title"], "Alpha")
        self.assertEqual(items[0]["uploader"], "Legends")
        self.assertEqual(items[0]["duration_seconds"], 60)

    def test_create_batch_from_inventory_pauses_on_source_warning(self) -> None:
        result = CommandResult(("yt-dlp",), 0, "WARNING: HTTP Error 429: Too Many Requests", "")

        with patch("legends_ytdlp.inventory.run_ytdlp_inventory", return_value=result):
            with self.assertRaisesRegex(RuntimeError, "Source-side warning"):
                create_batch_from_inventory(
                    source_url="https://www.youtube.com/@legends/videos",
                    rights_basis="fixture",
                    name="should-not-create",
                    max_items=1,
                )

    def test_run_ytdlp_inventory_validates_url_and_inserts_double_dash(self) -> None:
        from pathlib import Path

        with self.assertRaisesRegex(ValueError, "Invalid URL"):
            run_ytdlp_inventory("https://example.com/a\n--exec calc")
        with self.assertRaisesRegex(ValueError, "Invalid URL"):
            run_ytdlp_inventory("--exec=calc")

        captured: list[tuple[str, ...]] = []

        def fake_run(args, **kwargs):
            cmd = tuple(str(a) for a in args)
            captured.append(cmd)
            return CommandResult(cmd, 0, "{}", "")

        with (
            patch("legends_ytdlp.inventory.find_ytdlp", return_value=ToolInfo("yt-dlp", Path("yt-dlp"), "2026.10.01", True, "ok")),
            patch("legends_ytdlp.inventory.js_runtime_args", return_value=[]),
            patch("legends_ytdlp.inventory.run_command", side_effect=fake_run),
        ):
            run_ytdlp_inventory("https://www.youtube.com/@legends/videos", max_items=5)

        self.assertEqual(captured[0][-2:], ("--", "https://www.youtube.com/@legends/videos"))

    def test_bug02_heatmap_16_digit_json_float_not_corrupted_by_redaction(self) -> None:
        import subprocess
        from legends_ytdlp.process import redact_sensitive_text, run_command

        raw_json = json.dumps(
            {
                "id": "jNQXAC9IVRw",
                "title": "Me at the zoo",
                "heatmap": [
                    {"start_time": 3.04, "end_time": 3.23, "value": 0.1234567890123456},
                    {"start_time": 3.23, "end_time": 3.42, "value": 0.9876543210987654},
                ],
            }
        )
        # Redaction must preserve 16-digit decimal fractions in JSON floats
        self.assertEqual(redact_sensitive_text(raw_json), raw_json)
        # Still redacts genuine standalone 16-digit Mullvad account numbers
        self.assertEqual(
            redact_sensitive_text("Logged into account 1234567890123456."),
            "Logged into account ************3456.",
        )

        completed = subprocess.CompletedProcess(args=["yt-dlp"], returncode=0, stdout=raw_json, stderr="")
        with patch("legends_ytdlp.process.subprocess.run", return_value=completed):
            cmd_res = run_command(["yt-dlp", "--dump-single-json", "https://www.youtube.com/watch?v=jNQXAC9IVRw"])
        parsed = parse_inventory_json("https://www.youtube.com/watch?v=jNQXAC9IVRw", cmd_res.stdout, cmd_res.stderr)
        self.assertEqual(len(parsed.entries), 1)
        self.assertEqual(parsed.entries[0]["id"], "jNQXAC9IVRw")
        self.assertAlmostEqual(parsed.entries[0]["heatmap"][0]["value"], 0.1234567890123456)


if __name__ == "__main__":
    unittest.main()
