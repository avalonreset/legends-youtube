# Changelog

## 0.3.1 (2026-12-19)

- Changed `draft-freeze` and `draft-upload` default `notify_subscribers` (`notifySubscribers`) from `False` to `True` so subscriber upload notifications are enabled by default; pass `--no-notify-subscribers` on `draft-freeze` to suppress them.
- Raised the `yt-dlp` package dependency floor to `yt-dlp[default]>=2026.12.12` (bringing `2026.12.06` `tcl` player JS 8-digit `signatureTimestamp` and `web` default client fixes plus `2026.12.12` `tv_simply`, webpage client, livestream muxed m3u8, fragment downloader option, and numeric format-filter fixes alongside `yt-dlp-ejs==0.9.0`) while keeping the `MIN_SAFE_YTDLP_VERSION` security floor at `2026.10.26`.
- Upgraded `legends-yt-dlp doctor` `ejs_check` to report the installed `yt-dlp-ejs` version and emit a non-blocking advisory warning whenever installed `yt-dlp-ejs` is missing or mismatches the version expected by the resolved `yt-dlp` installation, and surfaced an advisory (`required=False`) JS runtime check in `doctor --offline` (noting `yt-dlp[default,deno]` as an optional convenience when no system JS runtime is installed).
- Updated `find_ytdlp()` to prefer a strictly newer verified managed binary in `.local/bin` over an older venv or PATH copy, extended `find_js_runtime()` detection to cover `deno` (including venv-installed `deno`), `node`, `quickjs` (`qjs`), and `bun`, and documented why `--remote-components` stays blocked in `yt-dlp.conf`.
- Added hermetic YouTube API hardening tests covering draft privacy guards, quota 403 handling, OAuth refresh failure, analytics paging, and metadata limits.

## 0.3.0 (2026-12-02)

- Retry stale YouTube Data API v3 readbacks with bounded exponential backoff in `metadata-apply` while failing closed immediately on `privacyStatus` drift.
- Raised `MAX_THUMBNAIL_BYTES` from 2 MB to 50 MB (per 2026-09-14 `thumbnails.set` revision) and added 9:16 Shorts custom thumbnail support (`720x1280`+ without false aspect-ratio warnings) in `thumbnail-check`.
- Added explicit `paidProductPlacementDetails` (`{"hasPaidProductPlacement": False}` default, opt-in `--paid-product-placement` flag on `draft-freeze`) to `videos.insert` payloads per the 2026-11-16 API policy change, and added explicit regression tests locking `privacyStatus="private"` across `upload.py` and `metadata.py`.
- Exposed `videos.batchGetStats` in `quota.py` (`ENDPOINT_COSTS`: 1 unit in its own dedicated 10,000/day granular bucket off the main quota pool), `YouTubeClient.batch_get_video_stats`, and CLI `batch-stats`.
- Surfaced the 2026-11-16 TV co-views metric boundary note in `analytics-audit`, `packaging-audit`, `batch-stats`, and `docs/AGENT-RECIPE.md`.
- Tightened `yt-dlp` dependency to `yt-dlp[default]>=2026.10.26` (mitigating certifi `GHSA-6q48-6c7w-9gw2` and brotli `GHSA-9v8h-qqgm-4m35` and bundling `yt-dlp-ejs`), enforced `MIN_SAFE_YTDLP_VERSION = (2026, 10, 26)` in `legends_ytdlp`, added advisory `yt_dlp_ejs` reporting in `legends-yt-dlp doctor`, and fixed cross-platform help text in `legends_ytdlp/cli.py`.
- Added `*.words.jsonl` word-ledger ingestion to `load_transcript_segments` so `legends-yt-dlp` word ledgers feed directly into `transcript-package` and `retention-xray`.
- Added machine-readable `routes.json` at repository root covering both `legends-youtube` and `legends-yt-dlp` commands with quota and cost metadata, and synced the vendored `cto-legends` router skill pin (`ff90a8bd2348`).

## 0.2.1 (2026-11-22)

- Sync vendored `cto-legends` router skill pin (`69ddc4f68faa`), enforce LF line endings via `.gitattributes`, and standardize release artifact checksums.

## 0.2.0 (2026-11-21)

- Unified `legends-youtube` (`legends_youtube`) and `legends-yt-dlp` (`legends_ytdlp`) into a single first-class YouTube Studio, Data API v3, Analytics API v2, and verified `yt-dlp` media archiving and GPU word-ledger package (`legends-youtube 0.2.0`).
- Exposed all console script entrypoints (`legends-youtube`, `legends-yt-dlp`, `legends-ytdlp`, `slayer`, `printing-press`) and added direct subcommand forwarding inside `legends-youtube` (`legends-youtube yt-dlp|archive|pull|transcribe|clips <args>`).
- Rendered the unified 7-card `r1` outlined Legends Font SVG suite (`assets/cards/r1/`) and updated the evergreen README, agent recipe, and attachable 18-file `legends.knowledge-pack/v1` YouTube Operations Vault (`knowledge/youtube/pack.json`).

## 0.1.6 (2026-11-21)

- Added `scripts/render_cards.py` and the 7 outlined Legends Font `r1` SVG design cards under `assets/cards/r1/`, and rewrote `README.md` to the evergreen CTO Legends architecture and reference standard.
- Included `assets/**/*.svg` in `MANIFEST.in` and synchronized version metadata across `pyproject.toml`, `CITATION.cff`, `assets/manifest.json`, and `SECURITY.md`.

## 0.1.5 (2026-11-11)

- Hardened `batch.py` against config and URL newline injection, validated `--max-filesize`, enforced a strict `yt-dlp.conf` option allowlist (blocking `--exec*`, `--alias`, `--plugin-dirs`, `--config-location*`, `--load-info-json`, `--print-to-file`, and `--proxy`), and enforced SHA-256 config verification inside both `preflight` and `run_batch()`.
- Validated `source_url` and inserted `"--"` before the positional URL argument in `inventory.py:run_ytdlp_inventory()`.
- Hardened `tools.py` upstream `yt-dlp` release checks and binary downloads with HTTPS-only host allowlisting, `ProxyHandler({})`, TLS 1.2+ context, bounded chunked reads, symlink refusal, and cross-platform binary selection (`yt-dlp.exe`, `yt-dlp_macos`, `yt-dlp_linux`).
- Hardened `render_clip_plan()`, `verify.py:probe_media()`, `extract_audio()`, `run_nfa_alignment()`, `mullvad.py`, and `process.py` with symlink refusal, output path containment, fail-closed `--overwrite` semantics, `-i` media flags, Hydra override validation, and 16-digit Mullvad account number validation.

## 0.1.1 (2026-11-21)

- Added outlined Legends Font `r1` SVG architecture, capability, operator prompt-chain, and comparison cards (`assets/cards/r1/`) for `legends-youtube` with `.svg` wheel data mirroring in `setup.py` and `MANIFEST.in`.

## 0.1.0 (2026-11-09)

- Initial release of `legends-youtube` and `legends-yt-dlp` for the `cto-legends` Studio stack: pure-stdlib YouTube Data API v3, Resumable Upload API, and Analytics API v2 client, deterministic `quota-plan` calculator, 2-unit-per-50-video `channel-inventory`, 0-quota `public-readback` and `channel-outliers`, Perfect Video Score `score-idea`, lossless `If-Match` ETag `metadata-plan`/`metadata-apply`, `chapters-lint`, `quiz-lint`, `thumbnail-check`, `draft-freeze`/`draft-upload`, preview-first `yt-dlp` batch archiving, `ffprobe` stream verification, local GPU CrispASR Parakeet word ledgers, FFmpeg clip plans, and the 18-file YouTube Operations Vault (`knowledge/youtube/pack.json`).
