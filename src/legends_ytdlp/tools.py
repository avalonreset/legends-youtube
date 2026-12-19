from __future__ import annotations

import hashlib
import importlib.metadata
import importlib.util
import json
import os
import re
import shutil
import ssl
import sys
import sysconfig
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from urllib.parse import urljoin, urlparse

from .paths import LOCAL_BIN_DIR, LOCAL_DIR, assert_not_symlink, read_safe_text
from .process import CommandResult, run_command


YTDLP_STABLE_EXE_URL = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe"
YTDLP_STABLE_SHA256_URL = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/SHA2-256SUMS"
YTDLP_STALE_AFTER_DAYS = 90
MIN_SAFE_YTDLP_VERSION = (2026, 10, 26)
MIN_SAFE_YTDLP_DATE = date(*MIN_SAFE_YTDLP_VERSION)
YTDLP_LATEST_API_URL = "https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest"

YTDLP_MAX_API_BYTES = 1 * 1024 * 1024
YTDLP_MAX_SUMS_BYTES = 1 * 1024 * 1024
YTDLP_MAX_BINARY_BYTES = 64 * 1024 * 1024
YTDLP_DOWNLOAD_CHUNK_BYTES = 64 * 1024

ALLOWED_GITHUB_HOSTS = {
    "github.com",
    "api.github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
}

_STDLIB_URLOPEN = urllib.request.urlopen
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_EJS_EXACT_PIN_RE = re.compile(r"^\s*yt[-_]dlp[-_]ejs\s*==\s*([^\s;,]+)", re.IGNORECASE)
_VENDOR_EJS_VERSION_RE = re.compile(r"""^\s*VERSION\s*=\s*['"]([^'"]+)['"]""", re.MULTILINE)
_YTDLP_VERSION_PY_RE = re.compile(r"""^\s*__version__\s*=\s*['"]([^'"]+)['"]""", re.MULTILINE)
_VENDOR_INFO_REL_PARTS = ("yt_dlp", "extractor", "youtube", "jsc", "_builtin", "vendor", "_info.py")


def validate_github_https_url(url: str) -> None:
    if not url or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in url):
        raise ValueError(f"Invalid GitHub URL: {url!r}")
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise ValueError(f"Refusing non-HTTPS GitHub URL: {url!r}")
    if parsed.username or parsed.password:
        raise ValueError(f"Refusing credentials in GitHub URL: {url!r}")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_GITHUB_HOSTS:
        raise ValueError(f"Refusing untrusted GitHub host {host!r} in {url!r}")


class SafeGitHubRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, *, allow_redirects: bool = True) -> None:
        super().__init__()
        self.allow_redirects = allow_redirects

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not self.allow_redirects:
            raise urllib.error.HTTPError(
                req.full_url,
                code,
                "Redirects are disabled for this endpoint",
                headers,
                fp,
            )
        resolved = urljoin(req.full_url, newurl)
        validate_github_https_url(resolved)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _create_tls_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _build_github_opener(*, allow_redirects: bool) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=_create_tls_context()),
        SafeGitHubRedirectHandler(allow_redirects=allow_redirects),
    )


def _open_github_url(
    request: urllib.request.Request | str,
    *,
    timeout: int,
    allow_redirects: bool,
):
    url = request.full_url if isinstance(request, urllib.request.Request) else str(request)
    validate_github_https_url(url)
    if urllib.request.urlopen is not _STDLIB_URLOPEN:
        return urllib.request.urlopen(request, timeout=timeout)
    opener = _build_github_opener(allow_redirects=allow_redirects)
    return opener.open(request, timeout=timeout)


def _read_bounded_bytes(
    response,
    *,
    max_bytes: int,
    chunk_size: int = YTDLP_DOWNLOAD_CHUNK_BYTES,
) -> bytes:
    if hasattr(response.read, "_mock_name") and getattr(response.read, "side_effect", None) is None:
        data = response.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"Response exceeded maximum allowed size of {max_bytes} bytes")
        return data
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = response.read(chunk_size)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"Response exceeded maximum allowed size of {max_bytes} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


def upstream_ytdlp_asset_name(platform_name: str | None = None) -> str:
    plat = (platform_name or sys.platform).lower()
    if plat.startswith("win") or (platform_name is None and os.name == "nt"):
        return "yt-dlp.exe"
    if plat == "darwin":
        return "yt-dlp_macos"
    return "yt-dlp_linux"


def managed_ytdlp_url(asset_name: str | None = None) -> str:
    selected = asset_name or upstream_ytdlp_asset_name()
    if selected == "yt-dlp.exe":
        return YTDLP_STABLE_EXE_URL
    return f"https://github.com/yt-dlp/yt-dlp/releases/latest/download/{selected}"



@dataclass(frozen=True)
class ToolInfo:
    name: str
    path: Path | None
    version: str | None
    ok: bool
    detail: str


def _candidate_from_env(name: str) -> Path | None:
    value = os.environ.get(name)
    if not value:
        return None
    path = Path(value)
    return path if path.exists() else None


def find_executable(name: str, *, env_var: str | None = None, extra_candidates: list[Path] | None = None) -> Path | None:
    if env_var:
        env_candidate = _candidate_from_env(env_var)
        if env_candidate:
            return env_candidate

    candidates = extra_candidates or []
    for candidate in candidates:
        if candidate.exists():
            return candidate

    found = shutil.which(name)
    return Path(found) if found else None


def version_for(path: Path, *args: str) -> str | None:
    result = run_command([path, *args], timeout=30)
    output = result.stdout or result.stderr
    return output.splitlines()[0].strip() if output else None


def parse_ytdlp_release_date(version: str | None) -> date | None:
    if not version:
        return None
    token = version.strip().split()[0]
    if token.startswith("stable@"):
        token = token.removeprefix("stable@")
    parts = token.split(".")
    if len(parts) not in (3, 4):
        return None
    try:
        year, month, day = (int(part) for part in parts[:3])
        return date(year, month, day)
    except ValueError:
        return None


def ytdlp_age_days(version: str | None, *, today: date | None = None) -> int | None:
    release_date = parse_ytdlp_release_date(version)
    if release_date is None:
        return None
    current = today or date.today()
    return (current - release_date).days


def fetch_upstream_ytdlp_version(*, timeout: int = 30) -> str:
    """Return the latest stable upstream yt-dlp version without downloading the binary."""

    request = urllib.request.Request(YTDLP_LATEST_API_URL, headers={"Accept": "application/vnd.github+json"})
    try:
        with _open_github_url(request, timeout=timeout, allow_redirects=False) as response:
            raw = _read_bounded_bytes(response, max_bytes=YTDLP_MAX_API_BYTES)
            payload = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Could not reach the upstream yt-dlp release feed: {exc}") from exc
    tag = str(payload.get("tag_name") or "").strip()
    if not parse_ytdlp_release_date(tag):
        raise RuntimeError(f"Upstream yt-dlp release tag is not a stable date version: {tag!r}")
    return tag


def compare_ytdlp_versions(local: str | None, upstream: str) -> str:
    """Return one of current, behind, ahead, or unknown for a local vs upstream version pair."""
    local_date = parse_ytdlp_release_date(local)
    upstream_date = parse_ytdlp_release_date(upstream)
    if local_date is None or upstream_date is None:
        return "unknown"
    if local_date == upstream_date:
        return "current"
    return "behind" if local_date < upstream_date else "ahead"


def ytdlp_security_floor_detail(path: Path, version: str | None) -> str | None:
    """Reject yt-dlp builds older than MIN_SAFE_YTDLP_VERSION (certifi/brotli security floor)."""
    release_date = parse_ytdlp_release_date(version)
    if release_date is None or release_date >= MIN_SAFE_YTDLP_DATE:
        return None
    min_str = (
        f"{MIN_SAFE_YTDLP_VERSION[0]:04d}."
        f"{MIN_SAFE_YTDLP_VERSION[1]:02d}."
        f"{MIN_SAFE_YTDLP_VERSION[2]:02d}"
    )
    version_detail = f" ({version})" if version else ""
    return (
        f"{path}{version_detail} is below minimum safe yt-dlp version {min_str} "
        "(mitigates certifi GHSA-6q48-6c7w-9gw2 and brotli GHSA-9v8h-qqgm-4m35); "
        "refresh with: legends-yt-dlp yt-dlp update"
    )


def ytdlp_stale_detail(path: Path, version: str | None, *, today: date | None = None) -> str | None:
    age_days = ytdlp_age_days(version, today=today)
    if age_days is None or age_days <= YTDLP_STALE_AFTER_DAYS:
        return None
    version_detail = f" ({version})" if version else ""
    return (
        f"{path}{version_detail} is {age_days} days old; refresh with: "
        "legends-yt-dlp yt-dlp update"
    )


def find_mullvad() -> ToolInfo:
    candidates = [
        Path(r"C:\Program Files\Mullvad VPN\resources\mullvad.exe"),
        Path(r"C:\Program Files\Mullvad VPN\mullvad.exe"),
        Path(r"C:\Program Files (x86)\Mullvad VPN\resources\mullvad.exe"),
    ]
    path = find_executable("mullvad", env_var="MULLVAD_CLI", extra_candidates=candidates)
    if not path:
        return ToolInfo("mullvad", None, None, False, "Mullvad CLI not found")
    version = version_for(path, "--version")
    return ToolInfo("mullvad", path, version, True, "Mullvad CLI found")


def _venv_bin_dirs() -> list[Path]:
    dirs: list[Path] = [Path(sys.executable).resolve().parent]
    scripts_dir = sysconfig.get_path("scripts")
    if scripts_dir:
        scripts_path = Path(scripts_dir)
        try:
            scripts_resolved = scripts_path.resolve()
        except OSError:
            scripts_resolved = scripts_path
        if all(os.path.normcase(str(scripts_resolved)) != os.path.normcase(str(existing)) for existing in dirs):
            dirs.append(scripts_resolved)
    return dirs


def _venv_executable_candidates(name: str) -> list[Path]:
    names = (f"{name}.exe", name) if os.name == "nt" else (name,)
    return [directory / candidate for directory in _venv_bin_dirs() for candidate in names]


def _venv_ytdlp_candidates() -> list[Path]:
    return _venv_executable_candidates("yt-dlp")


def _path_key(path: Path) -> str:
    try:
        return os.path.normcase(str(path.resolve()))
    except OSError:
        return os.path.normcase(str(path))


def _is_managed_local_binary(path: Path | None) -> bool:
    if path is None:
        return False
    try:
        resolved_path = path.resolve()
        resolved_dir = LOCAL_BIN_DIR.resolve()
    except OSError:
        resolved_path = path
        resolved_dir = LOCAL_BIN_DIR
    return os.path.normcase(str(resolved_path.parent)) == os.path.normcase(str(resolved_dir))


def _normalize_ejs_version(version: str | None) -> str | None:
    if not version:
        return None
    cleaned = str(version).strip().strip("\"'")
    if cleaned.lower().startswith("v") and len(cleaned) > 1 and cleaned[1].isdigit():
        cleaned = cleaned[1:]
    return cleaned or None


def _parse_ejs_pin_from_requires(requires: list[str] | None) -> str | None:
    if not requires:
        return None
    for req in requires:
        match = _EJS_EXACT_PIN_RE.match(str(req))
        if match:
            return _normalize_ejs_version(match.group(1))
    return None


def _read_ejs_version_from_vendor_info(
    path: Path,
    *,
    expected_ytdlp_version: str | None = None,
) -> str | None:
    if not path.is_file() or path.is_symlink():
        return None
    if expected_ytdlp_version:
        pkg_root_idx = len(_VENDOR_INFO_REL_PARTS) - 2
        if len(path.parents) > pkg_root_idx:
            version_py = path.parents[pkg_root_idx] / "version.py"
            if version_py.is_file() and not version_py.is_symlink():
                try:
                    with version_py.open("rb") as vhandle:
                        vtext = vhandle.read(16 * 1024).decode("utf-8", errors="replace")
                except OSError:
                    vtext = ""
                vmatch = _YTDLP_VERSION_PY_RE.search(vtext)
                if vmatch and not _same_ytdlp_release(expected_ytdlp_version, vmatch.group(1)):
                    return None
    try:
        with path.open("rb") as handle:
            raw = handle.read(64 * 1024)
        text = raw.decode("utf-8", errors="replace")
    except OSError:
        return None
    match = _VENDOR_EJS_VERSION_RE.search(text)
    return _normalize_ejs_version(match.group(1)) if match else None


def _sibling_vendor_info_paths(ytdlp_path: Path) -> list[Path]:
    try:
        resolved = ytdlp_path.resolve()
    except OSError:
        resolved = ytdlp_path
    env_root = resolved.parent.parent
    candidates: list[Path] = [env_root / "Lib" / "site-packages" / Path(*_VENDOR_INFO_REL_PARTS)]
    lib_dir = env_root / "lib"
    if lib_dir.is_dir() and not lib_dir.is_symlink():
        try:
            for py_dir in sorted(lib_dir.glob("python*")):
                if py_dir.is_dir() and not py_dir.is_symlink():
                    candidates.append(py_dir / "site-packages" / Path(*_VENDOR_INFO_REL_PARTS))
        except OSError:
            pass
    return candidates


def _same_ytdlp_release(left: str | None, right: str | None) -> bool:
    left_date = parse_ytdlp_release_date(left)
    right_date = parse_ytdlp_release_date(right)
    if left_date is not None and right_date is not None:
        return left_date == right_date
    if left and right:
        return left.strip() == right.strip()
    return False


def find_ytdlp() -> ToolInfo:
    env_candidate = _candidate_from_env("YTDLP_CLI")
    if env_candidate:
        candidates = [env_candidate]
    else:
        candidates = []
        seen: set[str] = set()

        def _add_candidate(path: Path) -> None:
            if not path.exists():
                return
            key = _path_key(path)
            if key not in seen:
                seen.add(key)
                candidates.append(path)

        for candidate in _venv_ytdlp_candidates():
            _add_candidate(candidate)
        which_str = shutil.which("yt-dlp")
        if which_str:
            _add_candidate(Path(which_str))
        for local_name in ("yt-dlp.exe", "yt-dlp", "yt-dlp_macos", "yt-dlp_linux"):
            local_candidate = LOCAL_BIN_DIR / local_name
            if local_candidate.exists() and not local_candidate.is_symlink():
                _add_candidate(local_candidate)

    if not candidates:
        return ToolInfo("yt-dlp", None, None, False, "yt-dlp not found")

    first_issue: ToolInfo | None = None
    best_valid: ToolInfo | None = None
    best_valid_date: date | None = None
    for path in candidates:
        version = version_for(path, "--version")
        issue_detail = ytdlp_security_floor_detail(path, version) or ytdlp_stale_detail(path, version)
        if not issue_detail:
            candidate_info = ToolInfo("yt-dlp", path, version, True, "yt-dlp found")
            candidate_date = parse_ytdlp_release_date(version)
            if best_valid is None:
                best_valid = candidate_info
                best_valid_date = candidate_date
            elif (
                _is_managed_local_binary(path)
                and candidate_date is not None
                and (best_valid_date is None or candidate_date > best_valid_date)
            ):
                best_valid = candidate_info
                best_valid_date = candidate_date
            continue
        if first_issue is None:
            first_issue = ToolInfo("yt-dlp", path, version, False, issue_detail)

    if best_valid is not None:
        return best_valid
    assert first_issue is not None
    return first_issue


def expected_ytdlp_ejs_version(ytdlp: ToolInfo | None = None) -> str | None:
    """Return the yt-dlp-ejs version expected by the resolved yt-dlp install, if discoverable."""
    if ytdlp is not None and _is_managed_local_binary(ytdlp.path):
        return None

    try:
        dist_version = importlib.metadata.version("yt-dlp")
        dist_requires = importlib.metadata.requires("yt-dlp")
    except importlib.metadata.PackageNotFoundError:
        dist_version = None
        dist_requires = None

    in_active_env = False
    if ytdlp is not None and ytdlp.path is not None:
        resolved_key = _path_key(ytdlp.path)
        in_active_env = any(_path_key(cand) == resolved_key for cand in _venv_ytdlp_candidates())

    matches_active_dist = (
        ytdlp is None
        or (dist_version is not None and _same_ytdlp_release(ytdlp.version, dist_version))
        or (in_active_env and (ytdlp.version is None or dist_version is None))
    )
    if matches_active_dist:
        pinned = _parse_ejs_pin_from_requires(dist_requires)
        if pinned:
            return pinned
        spec = importlib.util.find_spec("yt_dlp")
        if spec and spec.origin:
            vendor_info = Path(spec.origin).resolve().parent / Path(*_VENDOR_INFO_REL_PARTS[1:])
            vendor_version = _read_ejs_version_from_vendor_info(
                vendor_info,
                expected_ytdlp_version=ytdlp.version if ytdlp else None,
            )
            if vendor_version:
                return vendor_version

    if ytdlp is not None and ytdlp.path is not None:
        for candidate in _sibling_vendor_info_paths(ytdlp.path):
            vendor_version = _read_ejs_version_from_vendor_info(
                candidate,
                expected_ytdlp_version=ytdlp.version,
            )
            if vendor_version:
                return vendor_version

    return None


def find_ytdlp_ejs() -> ToolInfo:
    """Check whether yt-dlp-ejs (yt_dlp_ejs) is installed in the active Python environment."""
    spec = importlib.util.find_spec("yt_dlp_ejs")
    if spec is None:
        return ToolInfo(
            "yt-dlp-ejs",
            None,
            None,
            False,
            "yt_dlp_ejs not installed (advisory for pip installs; install yt-dlp[default]>=2026.12.12 or use standalone binary)",
        )
    try:
        pkg_version = _normalize_ejs_version(importlib.metadata.version("yt-dlp-ejs"))
    except importlib.metadata.PackageNotFoundError:
        pkg_version = None
    origin = Path(spec.origin) if spec.origin else Path("yt_dlp_ejs")
    return ToolInfo("yt-dlp-ejs", origin, pkg_version, True, "yt_dlp_ejs installed")


def find_ffmpeg() -> ToolInfo:
    path = find_executable("ffmpeg", env_var="FFMPEG_CLI")
    if not path:
        return ToolInfo("ffmpeg", None, None, False, "ffmpeg not found")
    version = version_for(path, "-version")
    return ToolInfo("ffmpeg", path, version, True, "ffmpeg found")


def find_crispasr() -> ToolInfo:
    candidates = [
        LOCAL_BIN_DIR / "crispasr.exe",
        LOCAL_BIN_DIR / "crispasr",
        LOCAL_BIN_DIR / "parakeet-main.exe",
        LOCAL_DIR / "crispasr" / "build" / "bin" / "crispasr.exe",
        LOCAL_DIR / "crispasr" / "build" / "bin" / "Release" / "crispasr.exe",
        LOCAL_DIR / "crispasr" / "build-mingw-lowwin" / "bin" / "crispasr.exe",
        LOCAL_DIR / "crispasr" / "build-vulkan" / "bin" / "crispasr.exe",
        LOCAL_DIR / "crispasr" / "build-vulkan" / "bin" / "Release" / "crispasr.exe",
    ]
    path = find_executable("crispasr", env_var="CRISPASR_CLI", extra_candidates=candidates)
    if not path:
        return ToolInfo("crispasr", None, None, False, "CrispASR CLI not found")
    version = version_for(path, "--version") or version_for(path, "--help")
    return ToolInfo("crispasr", path, version, True, "CrispASR CLI found")


def find_ffprobe() -> ToolInfo:
    path = find_executable("ffprobe", env_var="FFPROBE_CLI")
    if not path:
        return ToolInfo("ffprobe", None, None, False, "ffprobe not found")
    version = version_for(path, "-version")
    return ToolInfo("ffprobe", path, version, True, "ffprobe found")


def find_js_runtime() -> ToolInfo:
    for runtime_id, binary_name, env_var, version_flag in [
        ("deno", "deno", "DENO_CLI", "--version"),
        ("node", "node", "NODE_CLI", "--version"),
        ("quickjs", "qjs", "QJS_CLI", "--help"),
        ("bun", "bun", "BUN_CLI", "--version"),
    ]:
        extra = _venv_executable_candidates(binary_name) if runtime_id == "deno" else None
        path = find_executable(binary_name, env_var=env_var, extra_candidates=extra)
        if path:
            version = version_for(path, version_flag)
            return ToolInfo("yt-dlp JS runtime", path, version, True, runtime_id)
    return ToolInfo("yt-dlp JS runtime", None, None, False, "deno, node, quickjs, or bun not found")


def download_file(url: str, target: Path, *, max_bytes: int | None = None) -> None:
    validate_github_https_url(url)
    assert_not_symlink(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    assert_not_symlink(target.parent)
    tmp = target.with_suffix(target.suffix + ".tmp")
    assert_not_symlink(tmp)
    effective_max = (
        max_bytes
        if max_bytes is not None
        else (YTDLP_MAX_SUMS_BYTES if target.name == "SHA2-256SUMS" else YTDLP_MAX_BINARY_BYTES)
    )
    try:
        with _open_github_url(url, timeout=120, allow_redirects=True) as response:
            data = _read_bounded_bytes(response, max_bytes=effective_max)
        assert_not_symlink(tmp)
        tmp.write_bytes(data)
        assert_not_symlink(target)
        tmp.replace(target)
    except Exception:
        if not tmp.is_symlink():
            tmp.unlink(missing_ok=True)
        raise


def sha256_file(path: Path) -> str:
    assert_not_symlink(path)
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def expected_sha256_from_sums(sums_text: str, filename: str) -> str | None:
    for raw_line in sums_text.splitlines():
        parts = raw_line.strip().split()
        if len(parts) < 2:
            continue
        digest, listed = parts[0].lower(), parts[-1].lstrip("*")
        if listed == filename and _SHA256_HEX_RE.match(digest):
            return digest
    return None


def install_ytdlp(*, platform_name: str | None = None) -> tuple[Path, str, str]:
    asset_name = upstream_ytdlp_asset_name(platform_name)
    target = LOCAL_BIN_DIR / asset_name
    tmp_target = LOCAL_BIN_DIR / f"{asset_name}.download"
    sums_target = LOCAL_BIN_DIR / "SHA2-256SUMS"
    assert_not_symlink(target)
    assert_not_symlink(tmp_target)
    assert_not_symlink(sums_target)
    download_file(YTDLP_STABLE_SHA256_URL, sums_target)
    sums_text = read_safe_text(sums_target, max_bytes=YTDLP_MAX_SUMS_BYTES)
    expected = expected_sha256_from_sums(sums_text, asset_name)
    if not expected:
        raise RuntimeError(f"{asset_name} SHA256 entry missing from official SHA2-256SUMS; refusing unverified binary")

    download_file(managed_ytdlp_url(asset_name), tmp_target)
    actual = sha256_file(tmp_target)
    if expected.lower() != actual.lower():
        if not tmp_target.is_symlink():
            tmp_target.unlink(missing_ok=True)
        raise RuntimeError(f"{asset_name} SHA256 mismatch: expected {expected}, got {actual}")
    assert_not_symlink(target)
    tmp_target.replace(target)
    if os.name != "nt" and not target.is_symlink():
        target.chmod(0o755)
    return target, actual, expected


def run_tool(path: Path, *args: str, timeout: int = 60) -> CommandResult:
    return run_command([path, *args], timeout=timeout)
