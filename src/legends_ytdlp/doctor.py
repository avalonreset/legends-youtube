from __future__ import annotations

from dataclasses import dataclass

from .envfile import read_env_file, redact, resolve_mullvad_account
from .mullvad import (
    auto_connect_setting,
    lan_setting,
    lockdown_setting,
    split_tunnel_setting,
    status as mullvad_status,
)
from .paths import PROJECT_ROOT
from .tools import (
    ToolInfo,
    expected_ytdlp_ejs_version,
    find_ffmpeg,
    find_js_runtime,
    find_mullvad,
    find_ytdlp,
    find_ytdlp_ejs,
)


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str
    required: bool = True


def tool_check(tool: ToolInfo, *, required: bool = True) -> Check:
    if not tool.ok or not tool.path:
        if not tool.path and not required:
            return Check(
                tool.name,
                True,
                f"{tool.detail} (optional external tool until live capture)",
                required=False,
            )
        return Check(tool.name, False, tool.detail, required=required)
    version = f" ({tool.version})" if tool.version else ""
    return Check(tool.name, True, f"{tool.path}{version}", required=required)


def mullvad_setting_check(name: str, raw: str, ok: bool, expected: str) -> Check:
    detail = raw.replace("\n", " | ")
    if not detail:
        detail = f"expected {expected}"
    return Check(name, ok, detail)


def _clean_version(value: str | None) -> str | None:
    if not value:
        return None
    cleaned = str(value).strip().strip("\"'")
    if cleaned.lower().startswith("v") and len(cleaned) > 1 and cleaned[1].isdigit():
        cleaned = cleaned[1:]
    return cleaned or None


def ejs_check(
    tool: ToolInfo,
    *,
    expected_version: str | None = None,
    ytdlp: ToolInfo | None = None,
) -> Check:
    """Advisory check for yt_dlp_ejs JS challenge-solver availability and version pairing (non-blocking)."""
    expected = _clean_version(expected_version)
    installed = _clean_version(tool.version)
    ytdlp_label = f"yt-dlp {ytdlp.version}" if ytdlp and ytdlp.version else "yt-dlp"

    if not tool.ok:
        if expected:
            return Check(
                tool.name,
                False,
                (
                    f"yt_dlp_ejs not installed; {ytdlp_label} expects {expected} "
                    "(advisory for pip installs; install yt-dlp[default]>=2026.12.12 or use standalone binary)"
                ),
                required=False,
            )
        return Check(tool.name, False, tool.detail, required=False)

    if expected:
        if not installed:
            return Check(
                tool.name,
                False,
                (
                    f"yt_dlp_ejs version unknown, expected {expected} for {ytdlp_label}; "
                    'sync with: python -m pip install -U "yt-dlp[default]"'
                ),
                required=False,
            )
        if installed != expected:
            return Check(
                tool.name,
                False,
                (
                    f"yt_dlp_ejs version mismatch: installed {installed}, expected {expected} for {ytdlp_label}; "
                    'sync with: python -m pip install -U "yt-dlp[default]"'
                ),
                required=False,
            )
        return Check(
            tool.name,
            True,
            f"{tool.detail} ({installed}; matches {ytdlp_label} expected {expected})",
            required=False,
        )

    version = f" ({installed})" if installed else ""
    return Check(tool.name, True, f"{tool.detail}{version}", required=False)


def js_runtime_check(tool: ToolInfo, *, required: bool = False) -> Check:
    """Check JS runtime availability for yt-dlp EJS solving (advisory offline, required in production)."""
    if not tool.ok or not tool.path:
        guidance = (
            'install deno, node, quickjs, or bun, or run '
            'python -m pip install "yt-dlp[default,deno]"'
        )
        if not required:
            return Check(
                tool.name,
                False,
                f"{tool.detail} (advisory for YouTube EJS solving; {guidance})",
                required=False,
            )
        return Check(
            tool.name,
            False,
            f"{tool.detail} ({guidance})",
            required=True,
        )
    return tool_check(tool, required=required)


def run_doctor(
    *,
    production: bool = False,
    with_vpn: bool = False,
    offline: bool = False,
    require_tools: bool = False,
) -> list[Check]:
    need_tools = bool(production or require_tools)
    ytdlp = find_ytdlp()
    expected_ejs = expected_ytdlp_ejs_version(ytdlp)
    checks = [
        tool_check(ytdlp, required=need_tools),
        tool_check(find_ffmpeg(), required=need_tools),
        ejs_check(find_ytdlp_ejs(), expected_version=expected_ejs, ytdlp=ytdlp),
        js_runtime_check(find_js_runtime(), required=production),
    ]
    if offline or not (with_vpn or production):
        return checks

    account = resolve_mullvad_account(env_reader=read_env_file)
    checks.extend([
        tool_check(find_mullvad(), required=True),
        Check(".env account", bool(account), f"MULLVAD_ACCOUNT_NUMBER={redact(account)}" if account else "missing"),
    ])

    mullvad = mullvad_status(verbose=True)
    if mullvad.available:
        checks.append(Check("mullvad connected", mullvad.connected, "connected" if mullvad.connected else "not connected"))
    else:
        checks.append(Check("mullvad connected", False, mullvad.error or "status unavailable"))

    if production:
        for name, state in [
            ("mullvad lockdown", lockdown_setting()),
            ("mullvad split tunnel off", split_tunnel_setting()),
            ("mullvad LAN sharing blocked", lan_setting()),
            ("mullvad auto-connect", auto_connect_setting()),
        ]:
            checks.append(mullvad_setting_check(name, state.raw, state.ok, state.expected))

    return checks


def overall_ok(checks: list[Check], *, require_connected: bool = False) -> bool:
    for check in checks:
        if not require_connected and (check.name.startswith("mullvad") or check.name == ".env account"):
            continue
        if not check.required:
            continue
        if not check.ok:
            return False
    return True
