#!/usr/bin/env python3
"""
Build and validate static plugin registry (registry.json + index.html + optional GitHub Pages packages)
for EasyTier with Extension from declarative plugins/*.json descriptors.

Registry schema v3 (EasyTier with Extension 2.0.0+):
  * every entry carries ``platforms`` and ``packages: { "<rid>": { download_url, sha256, size_bytes } }``;
  * there are no top-level ``download_url`` / ``sha256`` / ``size_bytes`` fields (schema v2 is no longer produced);
  * every plugin manifest must declare ``platforms``.

Packages built from source go to ``<output>/packages/``. With ``release_assets: {"repo": "owner/name", "tag": "..."}``
in registry.config.json their download_url points at that GitHub Release instead, and publish_release_assets.py uploads
them there (the Pages site keeps only registry.json / index.html, staying far below the 1 GB Pages limit).

Supported RIDs: win-x64, win-arm64, linux-x64, linux-arm64, osx-x64, osx-arm64.
（插件没有 win-arm64 包时，主程序在 win-arm64 上安装 win-x64 包、以 x64 仿真运行；这个回退由客户端完成，插件源不需要处理。）
Uses only Python 3 standard library.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import fnmatch
import hashlib
import html
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from typing import Any, Iterable, Iterator


USER_AGENT = "EasyTierExtension-RegistryBuilder/2.0"

SCHEMA_VERSION = 3
ALL_RIDS = ["win-x64", "win-arm64", "linux-x64", "linux-arm64", "osx-x64", "osx-arm64"]
# 插件描述只给出单个包（download_url / asset_pattern，没有 packages）或 --local-override 不带 @rid 时，该包所属的平台
LEGACY_RID = "win-x64"
# 每个插件在 registry.json 的 history 里保留的旧版本数（客户端插件中心点版本号可安装）
MAX_HISTORY = 10
# GitHub Pages：站点上限 1 GB（另有每月 100 GB 的带宽软上限）；超过提醒值时在构建日志里给出警告
PAGES_SITE_LIMIT_BYTES = 1024 * 1024 * 1024
PAGES_SITE_WARN_BYTES = 800 * 1024 * 1024
WORK_DIR_MARKER = ".et_reg_build_workdir"
PLATFORM_LABELS = {
    "win-x64": "Win(x64)",
    "win-arm64": "Win(arm64)",
    "linux-x64": "Linux(x64)",
    "linux-arm64": "Linux(arm64)",
    "osx-x64": "Mac(x64)",
    "osx-arm64": "Mac(arm64)",
}


def http_get_bytes(url: str, headers: dict[str, str] | None = None, timeout: int = 60) -> bytes:
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def http_get_json(url: str, headers: dict[str, str] | None = None, timeout: int = 30) -> Any:
    raw = http_get_bytes(url, headers=headers, timeout=timeout)
    return json.loads(raw.decode("utf-8"))


def resolve_github_release_asset(
    github_repo: str,
    tag: str,
    asset_pattern: str,
    github_token: str | None = None,
) -> tuple[str, str]:
    headers: dict[str, str] = {"Accept": "application/vnd.github+json"}
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    if not tag or tag == "latest":
        api_url = f"https://api.github.com/repos/{github_repo}/releases/latest"
    else:
        api_url = f"https://api.github.com/repos/{github_repo}/releases/tags/{tag}"

    release = http_get_json(api_url, headers=headers)
    assets = release.get("assets") or []
    for asset in assets:
        name = asset.get("name", "")
        if fnmatch.fnmatch(name, asset_pattern):
            download_url = asset.get("browser_download_url", "")
            published_at = asset.get("updated_at") or release.get("published_at") or ""
            if download_url:
                return download_url, published_at

    raise RuntimeError(
        f"No release asset matching '{asset_pattern}' found in {github_repo} ({tag})."
    )


# ---------------------------------------------------------------------------
# Unix permissions for zip entries (so macOS / Linux keep the executable bit after extraction)
# ---------------------------------------------------------------------------

def is_native_executable_header(head: bytes) -> bool:
    """ELF or Mach-O (including fat binaries)."""
    if len(head) < 4:
        return False
    if head[:4] == b"\x7fELF":
        return True
    magic = int.from_bytes(head[:4], "big")
    if magic in (0xFEEDFACE, 0xFEEDFACF, 0xCEFAEDFE, 0xCFFAEDFE):
        return True
    if magic in (0xCAFEBABE, 0xCAFEBABF):
        # Java class files share 0xCAFEBABE; for a fat binary the next field is a small architecture count.
        if len(head) < 8:
            return True
        return 1 <= int.from_bytes(head[4:8], "big") < 40
    return False


def unix_file_mode(file_path: pathlib.Path, extra_executable_names: set[str] | None = None) -> int:
    name = file_path.name
    ext = file_path.suffix.lower()
    if ext in (".sh", ".command"):
        return 0o755
    if ext == "" and extra_executable_names and name in extra_executable_names:
        return 0o755
    try:
        with file_path.open("rb") as f:
            if is_native_executable_header(f.read(8)):
                return 0o755
    except OSError:
        pass
    return 0o644


def write_zip_with_unix_permissions(
    src_dir: pathlib.Path,
    zip_path: pathlib.Path,
    extra_executable_names: set[str] | None = None,
    date_time: tuple[int, int, int, int, int, int] | None = None,
) -> None:
    """
    Zip ``src_dir`` (entries at archive root); stores Unix mode in external_attr (high 16 bits).

    ``date_time`` (e.g. the source commit time) is written to every entry so that rebuilding the same sources
    yields a byte-identical zip (same sha256); without it each entry uses its file modification time.
    """
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(src_dir.rglob("*")):
            arcname = path.relative_to(src_dir).as_posix()
            entry_time = date_time or _zip_time(path)
            if path.is_dir():
                info = zipfile.ZipInfo(arcname + "/", date_time=entry_time)
                info.create_system = 3  # Unix
                info.external_attr = ((stat.S_IFDIR | 0o755) << 16) | 0x10
                zf.writestr(info, b"")
                continue
            info = zipfile.ZipInfo(arcname, date_time=entry_time)
            info.create_system = 3  # Unix
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (stat.S_IFREG | unix_file_mode(path, extra_executable_names)) << 16
            with path.open("rb") as f:
                zf.writestr(info, f.read())


def _zip_time(path: pathlib.Path) -> tuple[int, int, int, int, int, int]:
    t = datetime.datetime.fromtimestamp(path.stat().st_mtime)
    if t.year < 1980:
        t = datetime.datetime(1980, 1, 1)
    return (t.year, t.month, t.day, t.hour, t.minute, t.second)


def fixed_zip_time(published_at: str = "") -> tuple[int, int, int, int, int, int] | None:
    """
    Timestamp for every entry of a plugin zip built from source: the commit time (``published_at``, ISO 8601),
    else ``SOURCE_DATE_EPOCH``; None (use file modification times) when neither is available.
    """
    t: datetime.datetime | None = None
    if published_at:
        try:
            t = datetime.datetime.fromisoformat(published_at.replace("Z", "+00:00"))
            if t.tzinfo is not None:
                t = t.astimezone(datetime.timezone.utc).replace(tzinfo=None)
        except ValueError:
            t = None
    if t is None:
        epoch = (os.environ.get("SOURCE_DATE_EPOCH") or "").strip()
        if epoch.isdigit():
            t = datetime.datetime.fromtimestamp(int(epoch), datetime.timezone.utc).replace(tzinfo=None)
    if t is None:
        return None
    if t.year < 1980:
        t = datetime.datetime(1980, 1, 1)
    return (t.year, t.month, t.day, t.hour, t.minute, t.second)


def remove_tree(path: pathlib.Path) -> None:
    """shutil.rmtree that also deletes read-only files (git pack files are read-only on Windows)."""
    if not path.exists():
        return

    def _retry_writable(func: Any, failed_path: str, _exc: Any) -> None:
        try:
            os.chmod(failed_path, stat.S_IWRITE | stat.S_IREAD)
            func(failed_path)
        except OSError:
            pass

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_retry_writable)
    else:
        shutil.rmtree(path, onerror=_retry_writable)


@contextlib.contextmanager
def stable_work_dir(path: pathlib.Path) -> Iterator[pathlib.Path]:
    """
    Fixed working directory for clones and ``dotnet publish`` outputs (removed before and after the build).

    The compiler records absolute paths (pdb path, CallerFilePath) in the assemblies: building the same commit in the
    same directory gives byte-identical plugin packages, so a scheduled rebuild does not change the sha256 of a version
    that is already published (a random temporary directory would change it on every run).
    """
    if path.is_symlink():
        raise ValueError(f"Work directory {path} must not be a symbolic link.")
    path = path.resolve()
    if path.exists():
        if not path.is_dir():
            raise ValueError(f"Work directory {path} is not a directory.")
        if any(path.iterdir()) and not (path / WORK_DIR_MARKER).exists():
            raise ValueError(f"Work directory {path} is not empty and was not created by this script; choose another --work-dir.")
        remove_tree(path)
        if path.exists():
            raise RuntimeError(f"Cannot clean work directory {path}.")
    path.mkdir(parents=True)
    (path / WORK_DIR_MARKER).write_text("", encoding="utf-8")
    try:
        yield path
    finally:
        remove_tree(path)


# ---------------------------------------------------------------------------
# 历史版本：从上一次部署的 registry.json 延续，plugins/*.json 的 history_refs 可从源码仓库的旧标签补建

def load_previous_registry(source: str) -> dict[str, Any] | None:
    """
    上一次部署的 registry.json（http(s) 地址或本地文件）。首次部署（404 / 文件不存在）返回 None；
    其他错误抛出：读取失败时不能生成没有历史的 registry.json，否则随后的 prune 会删掉旧版本的包。
    """
    if source.startswith(("http://", "https://")):
        try:
            data = http_get_json(source)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise
    else:
        path = pathlib.Path(source)
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("plugins"), list):
        raise ValueError(f"{source} is not a plugin registry.")
    return data


def history_item(version: str, min_host_version: str, published_at: str, packages: dict[str, Any]) -> dict[str, Any]:
    return {
        "version": version,
        "min_host_version": min_host_version or "1.0.0",
        "published_at": published_at,
        "packages": packages,
    }


def previous_versions(
    prev_entry: dict[str, Any] | None,
    allowed_platforms: set[str] | None = None,
) -> list[dict[str, Any]]:
    """上一次 registry.json 里该插件的全部版本：当前版本在前，随后是它的 history。没有包的版本跳过。"""
    if not prev_entry:
        return []
    items: list[dict[str, Any]] = []
    for source in [prev_entry, *(prev_entry.get("history") or [])]:
        if not isinstance(source, dict):
            continue
        version = str(source.get("version") or "").strip()
        packages = source.get("packages")
        if not (version and isinstance(packages, dict) and packages):
            continue
        if allowed_platforms is not None:
            packages = {rid: pkg for rid, pkg in packages.items() if rid in allowed_platforms}
            if not packages:
                continue
        items.append(history_item(version, str(source.get("min_host_version") or ""), str(source.get("published_at") or ""), packages))
    return items


def merge_history(current_version: str, candidates: Iterable[dict[str, Any]], limit: int = MAX_HISTORY) -> list[dict[str, Any]]:
    """历史版本：去掉当前版本与重复的版本（先出现的为准），按版本号从新到旧，最多 limit 个。"""
    seen = {current_version}
    result: list[dict[str, Any]] = []
    for item in candidates:
        version = item["version"]
        if version in seen:
            continue
        seen.add(version)
        result.append(item)
    result.sort(key=lambda i: version_tuple(i["version"]), reverse=True)
    return result[:limit]


def fetch_manifest_version(github_repo: str, ref: str, manifest_path: str) -> str | None:
    """源码仓库某个 ref 上清单的版本号（补建历史版本前先看是否已有）；ref 或文件不存在时返回 None。"""
    url = f"https://raw.githubusercontent.com/{github_repo}/{urllib.parse.quote(ref, safe='')}/{manifest_path}"
    try:
        data = json.loads(http_get_bytes(url).decode("utf-8-sig"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    return str(data.get("version") or "").strip() or None


def source_with_withdrawal_fallback(desc: dict[str, Any], withdrawn: set[str]) -> dict[str, Any]:
    if not withdrawn:
        return desc
    version = fetch_manifest_version(
        desc["github_repo"].strip(), (desc.get("git_ref") or "main").strip(),
        (desc.get("manifest_path") or "").strip(),
    )
    fallback = (desc.get("withdrawn_fallback_ref") or "").strip()
    if version in withdrawn and fallback:
        return {**desc, "git_ref": fallback}
    return desc


def version_tuple(version: str) -> tuple[int, ...]:
    """'v2.0.1-beta' -> (2, 0, 1); non-numeric parts count as 0."""
    core = (version or "").strip().lstrip("vV").split("-", 1)[0].split("+", 1)[0]
    parts: list[int] = []
    for piece in core.split("."):
        digits = ""
        for ch in piece:
            if not ch.isdigit():
                break
            digits += ch
        parts.append(int(digits) if digits else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def missing_declared_platforms(
    manifest: dict[str, Any],
    packaged_rids: Iterable[str],
    rid_filter: list[str] | None = None,
) -> list[str]:
    """Platforms listed in manifest.platforms (restricted to --rids when given) that have no package."""
    packaged = set(packaged_rids)
    return [
        rid
        for rid in manifest_platforms(manifest)
        if (not rid_filter or rid in rid_filter) and rid not in packaged
    ]


def directory_size(path: pathlib.Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def site_size_warning(total_bytes: int) -> str | None:
    """GitHub Actions annotation when the Pages site gets close to (or over) the 1 GB limit."""
    mb = total_bytes / (1024 * 1024)
    if total_bytes > PAGES_SITE_LIMIT_BYTES:
        return (
            f"::warning::Pages site is {mb:.0f} MB, over the GitHub Pages 1 GB site limit; deployment may fail. "
            "Host large plugin packages elsewhere (GitHub Release assets or object storage, see README)."
        )
    if total_bytes > PAGES_SITE_WARN_BYTES:
        return (
            f"::warning::Pages site is {mb:.0f} MB, close to the GitHub Pages 1 GB site limit. "
            "Consider hosting plugin packages as GitHub Release assets (github_release / direct_url, see README)."
        )
    return None


# ---------------------------------------------------------------------------
# Manifest helpers
# ---------------------------------------------------------------------------

def release_assets_config(config: dict[str, Any]) -> tuple[str, str] | None:
    """registry.config.json 的 ``release_assets``：源码构建的插件包作为该仓库 Release（tag）的附件发布。"""
    spec = config.get("release_assets")
    if not spec:
        return None
    repo = str(spec.get("repo") or "").strip()
    tag = str(spec.get("tag") or "").strip()
    if repo.count("/") != 1 or not all(repo.split("/")) or not tag:
        raise ValueError('release_assets must be {"repo": "owner/name", "tag": "<release tag>"}.')
    return repo, tag


def release_asset_url(repo: str, tag: str, filename: str) -> str:
    return f"https://github.com/{repo}/releases/download/{urllib.parse.quote(tag)}/{urllib.parse.quote(filename)}"


def hosted_package_url(base_url: str, release_assets: tuple[str, str] | None, filename: str) -> str:
    """源码构建的插件包的下载地址：配置了 release_assets 时为 Release 附件，否则为 Pages 上的 packages/。"""
    if release_assets:
        return release_asset_url(release_assets[0], release_assets[1], filename)
    return f"{base_url}/packages/{filename}" if base_url else f"packages/{filename}"


def manifest_platforms(manifest: dict[str, Any]) -> list[str]:
    """manifest.platforms (required: the client does not install plugins whose manifest omits it)."""
    platforms = [str(p).strip() for p in (manifest.get("platforms") or []) if str(p).strip()]
    if not platforms:
        raise ValueError("manifest.platforms is required (e.g. [\"win-x64\", \"win-arm64\", \"linux-x64\", \"linux-arm64\", \"osx-x64\", \"osx-arm64\"]).")
    return platforms


def resolve_entry_for_rid(entry: str, rid: str) -> str:
    """Windows keeps (or appends) .exe; other platforms drop .exe (mirrors PluginPlatforms.ResolveEntryFileName)."""
    name = entry.strip().replace("\\", "/")
    if not name or "/" in name or name in (".", ".."):
        raise ValueError(f"manifest.entry must be a file name inside the plugin folder: {entry}")
    has_exe = name.lower().endswith(".exe")
    if rid.startswith("win"):
        return name if has_exe or "." in name else name + ".exe"
    return name[:-4] if has_exe else name


def resolve_plugin_commit_time(
    repo_dir: pathlib.Path,
    project_rel: str,
    manifest_rel: str = "",
) -> str:
    """Return the UTC ISO-8601 timestamp of the latest commit touching this plugin or its shared dependencies."""
    proj_parent = pathlib.PurePosixPath(project_rel.replace("\\", "/")).parent
    proj_dir = "." if str(proj_parent) in ("", ".") else proj_parent.as_posix()

    candidates: list[str] = [proj_dir]
    if manifest_rel:
        candidates.append(pathlib.PurePosixPath(manifest_rel.replace("\\", "/")).as_posix())
    # 共享依赖改动会影响插件构建产物；刻意不含 Directory.Build.props，避免主程序发版改版本号时重刷所有插件 zip 时间戳
    candidates.extend(["src/EasyTierExt.PluginKit", "src/EasyTierExt.Contracts"])

    relevant_paths: list[str] = []
    seen: set[str] = set()
    for rel in candidates:
        if rel in seen:
            continue
        seen.add(rel)
        if (repo_dir / rel).exists():
            relevant_paths.append(rel)

    iso_ts = ""
    if relevant_paths:
        iso_ts = subprocess.check_output(
            ["git", "-C", str(repo_dir), "log", "-1", "--format=%cI", "--", *relevant_paths],
            text=True,
        ).strip()
    if not iso_ts:
        iso_ts = subprocess.check_output(
            ["git", "-C", str(repo_dir), "log", "-1", "--format=%cI"],
            text=True,
        ).strip()
    if not iso_ts:
        return ""
    dt = datetime.datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_github_source_dotnet_plugin(
    desc: dict[str, Any],
    plugin_id: str,
    tmp_dir: pathlib.Path,
    rid_filter: list[str] | None = None,
    local_source: pathlib.Path | None = None,
    native_deps_dir: pathlib.Path | None = None,
) -> tuple[dict[str, pathlib.Path], str]:
    """Clone (or use a local checkout) and publish the plugin once per platform listed in manifest.platforms."""
    github_repo = desc["github_repo"].strip()
    git_ref = (desc.get("git_ref") or "main").strip()
    project_rel = desc["project_path"].strip()
    manifest_rel = (desc.get("manifest_path") or "").strip()

    published_at = ""
    if local_source is not None:
        repo_dir = local_source
        print(f"[{plugin_id}] Using local source {repo_dir}")
    else:
        repo_dir = tmp_dir / f"{plugin_id}_src"
        clone_url = f"https://github.com/{github_repo}.git"
        print(f"[{plugin_id}] Cloning {clone_url} ({git_ref}) ...")
        try:
            subprocess.run(
                ["git", "clone", "--filter=blob:none", "--no-tags", "--branch", git_ref, clone_url, str(repo_dir)],
                check=True,
            )
        except subprocess.CalledProcessError:
            remove_tree(repo_dir)
            subprocess.run(
                ["git", "clone", "--depth", "1", "--branch", git_ref, clone_url, str(repo_dir)],
                check=True,
            )
        published_at = resolve_plugin_commit_time(repo_dir, project_rel, manifest_rel)

    csproj_path = repo_dir / project_rel
    if not csproj_path.exists():
        raise FileNotFoundError(f"Project file not found in repo: {project_rel}")

    src_manifest = repo_dir / manifest_rel if manifest_rel else None
    if src_manifest is not None and not src_manifest.exists():
        raise FileNotFoundError(f"Manifest file not found in repo: {manifest_rel}")
    manifest_for_platforms: dict[str, Any] = {}
    if src_manifest is not None:
        manifest_for_platforms = json.loads(src_manifest.read_text(encoding="utf-8-sig"))
    rids = manifest_platforms(manifest_for_platforms) if manifest_for_platforms else [LEGACY_RID]
    for rid in rids:
        if rid not in ALL_RIDS:
            raise ValueError(f"[{plugin_id}] manifest.platforms contains unsupported RID '{rid}'.")
    if rid_filter:
        rids = [r for r in rids if r in rid_filter]
    if not rids:
        raise ValueError(f"[{plugin_id}] none of the requested platforms is supported by the plugin manifest.")

    entry_names: set[str] = set()
    zips: dict[str, pathlib.Path] = {}
    # 所有条目使用提交时间：同一提交重新构建（定时任务每 6 小时一次）得到相同的 zip 与 sha256，
    # 避免已缓存插件源的客户端安装时 SHA256 校验失败
    zip_time = fixed_zip_time(published_at)
    is_host_dotnet = (
        str(manifest_for_platforms.get("runtime") or "").strip().lower() == "host-dotnet"
        or str(manifest_for_platforms.get("entry") or "").strip().lower().endswith(".dll")
    )
    csproj_text = csproj_path.read_text(encoding="utf-8-sig")
    uses_windows_trim = "<PublishTrimmed>true</PublishTrimmed>" in csproj_text

    def strip_runtimepack_files(pub_dir: pathlib.Path) -> None:
        deps_files = list(pub_dir.glob("*.deps.json"))
        if not deps_files:
            return
        doc = json.loads(deps_files[0].read_text(encoding="utf-8-sig"))
        runtime_packs = {
            name
            for name, meta in (doc.get("libraries") or {}).items()
            if isinstance(meta, dict)
            and meta.get("type") == "runtimepack"
            and str(name).lower().startswith("runtimepack.microsoft.netcore.app.")
        }
        runtime_files: set[str] = {"createdump.exe", "createdump"}
        apphost_stem = deps_files[0].name[:-len(".deps.json")] if deps_files[0].name.endswith(".deps.json") else ""
        if apphost_stem:
            runtime_files.add((apphost_stem + ".exe").lower())
        for target_libs in (doc.get("targets") or {}).values():
            if not isinstance(target_libs, dict):
                continue
            for lib_name, lib_meta in target_libs.items():
                if lib_name not in runtime_packs or not isinstance(lib_meta, dict):
                    continue
                for group in ("runtime", "native", "resources"):
                    for file_key in (lib_meta.get(group) or {}):
                        leaf = str(file_key).replace("\\", "/").rsplit("/", 1)[-1]
                        if leaf:
                            runtime_files.add(leaf.lower())
        for p in pub_dir.iterdir():
            if p.is_file() and (p.name.lower() in runtime_files or p.suffix.lower() == ".pdb"):
                p.unlink()

    for rid in rids:
        pub_dir = tmp_dir / f"{plugin_id}_pub_{rid}"
        zip_path = tmp_dir / f"{plugin_id}-{rid}.zip"
        pub_dir.mkdir(parents=True, exist_ok=True)
        # The plugin csproj picks its target framework from -r; do not pass -f.
        if is_host_dotnet:
            needs_trim_then_strip = uses_windows_trim and rid.startswith("win-")
            if needs_trim_then_strip:
                print(f"[{plugin_id}] Publishing {project_rel} for {rid} (host-dotnet, trim WinRT then strip runtimepack) ...")
                cmd = [
                    "dotnet",
                    "publish",
                    str(csproj_path),
                    "-c",
                    "Release",
                    "-r",
                    rid,
                    "--self-contained",
                    "true",
                    "-p:PublishReadyToRun=false",
                    "-p:UseAppHost=true",
                    "-p:DebugType=none",
                    "-p:DebugSymbols=false",
                    "-p:SatelliteResourceLanguages=en%3Bzh-Hans",
                    "-o",
                    str(pub_dir),
                ]
            else:
                print(f"[{plugin_id}] Publishing {project_rel} for {rid} (host-dotnet framework-dependent) ...")
                cmd = [
                    "dotnet",
                    "publish",
                    str(csproj_path),
                    "-c",
                    "Release",
                    "-r",
                    rid,
                    "--self-contained",
                    "false",
                    "-p:UseAppHost=false",
                    "-p:DebugType=none",
                    "-p:DebugSymbols=false",
                    "-p:SatelliteResourceLanguages=en%3Bzh-Hans",
                    "-o",
                    str(pub_dir),
                ]
            subprocess.run(cmd, check=True)
            if needs_trim_then_strip:
                strip_runtimepack_files(pub_dir)
        else:
            print(f"[{plugin_id}] Publishing {project_rel} for {rid} (self-contained ReadyToRun) ...")
            subprocess.run(
                [
                    "dotnet",
                    "publish",
                    str(csproj_path),
                    "-c",
                    "Release",
                    "-r",
                    rid,
                    "--self-contained",
                    "true",
                    "-p:PublishReadyToRun=true",
                    "-o",
                    str(pub_dir),
                ],
                check=True,
            )
        if src_manifest is not None:
            shutil.copy2(src_manifest, pub_dir / "manifest.json")
            entry = (manifest_for_platforms.get("entry") or "").strip()
            if entry:
                entry_names.add(resolve_entry_for_rid(entry, rid))
        if native_deps_dir is not None:
            bundled = native_deps_dir / plugin_id / rid
            if bundled.is_dir():
                shutil.copytree(bundled, pub_dir, symlinks=False, dirs_exist_ok=True)
                bundled_bin = bundled / "native" / "bin"
                if bundled_bin.is_dir():
                    for bin_file in bundled_bin.iterdir():
                        if bin_file.is_file():
                            entry_names.add(bin_file.name)
        write_zip_with_unix_permissions(pub_dir, zip_path, extra_executable_names=entry_names, date_time=zip_time)
        remove_tree(pub_dir)
        zips[rid] = zip_path

    if local_source is None:
        remove_tree(repo_dir)
    return zips, published_at


def validate_manifest(
    manifest: dict[str, Any],
    expected_id: str,
    zip_names: set[str],
    root_prefix: str,
    rid: str = LEGACY_RID,
) -> None:
    manifest_id = (manifest.get("id") or "").strip()
    name = (manifest.get("name") or "").strip()
    version = (manifest.get("version") or "").strip()
    entry = (manifest.get("entry") or "").strip()
    menus = manifest.get("menus") or []

    if not manifest_id:
        raise ValueError("manifest.id cannot be empty.")
    if manifest_id != expected_id:
        raise ValueError(f"manifest.id '{manifest_id}' does not match plugin descriptor id '{expected_id}'.")
    if not name:
        raise ValueError("manifest.name cannot be empty.")
    if not version:
        raise ValueError("manifest.version cannot be empty.")
    if not entry:
        raise ValueError("manifest.entry cannot be empty.")
    if not isinstance(menus, list) or len(menus) == 0:
        raise ValueError("manifest.menus must declare at least one menu item.")

    platforms = manifest_platforms(manifest)
    for p in platforms:
        if p not in ALL_RIDS:
            raise ValueError(f"manifest.platforms contains unsupported RID '{p}' (supported: {', '.join(ALL_RIDS)}).")
    if rid not in platforms:
        raise ValueError(f"Package built for '{rid}' but manifest.platforms is {platforms}.")

    expected_prefix = f"{name} - "
    seen_ids: set[str] = set()
    for menu in menus:
        mid = (menu.get("id") or "").strip()
        title = menu.get("title") or ""
        if not mid:
            raise ValueError("Menu id cannot be empty.")
        if mid in seen_ids:
            raise ValueError(f"Duplicate menu id '{mid}'.")
        seen_ids.add(mid)
        if not title.startswith(expected_prefix) or not title[len(expected_prefix):].strip():
            raise ValueError(
                f"Menu title '{title}' violates naming rule: must start with '{expected_prefix}<menu_name>'."
            )

    entry_file = resolve_entry_for_rid(entry, rid)
    expected_zip_entry = f"{root_prefix}{entry_file}"
    if expected_zip_entry not in zip_names:
        raise ValueError(f"Entry executable '{expected_zip_entry}' not found inside plugin archive ({rid}).")


def inspect_and_validate_zip(
    zip_path: pathlib.Path,
    expected_id: str,
    rid: str = LEGACY_RID,
) -> tuple[dict[str, Any], str, int]:
    size_bytes = zip_path.stat().st_size
    sha256_hash = hashlib.sha256()
    with zip_path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            sha256_hash.update(chunk)
    sha256_hex = sha256_hash.hexdigest().lower()

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = {info.filename.replace("\\", "/") for info in zf.infolist() if not info.is_dir()}
        root_prefix = ""
        manifest_member = "manifest.json"
        if manifest_member not in names:
            top_dirs = {n.split("/", 1)[0] for n in names if "/" in n}
            candidates = [f"{d}/manifest.json" for d in top_dirs if f"{d}/manifest.json" in names]
            if len(candidates) == 1:
                manifest_member = candidates[0]
                root_prefix = manifest_member[: -len("manifest.json")]
            else:
                raise ValueError("Plugin archive does not contain manifest.json at root or single top-level folder.")

        manifest = json.loads(zf.read(manifest_member).decode("utf-8-sig"))
        validate_manifest(manifest, expected_id, names, root_prefix, rid)

    return manifest, sha256_hex, size_bytes


def download_zip(url: str, dest: pathlib.Path, plugin_id: str) -> None:
    print(f"[{plugin_id}] Downloading {url} ...")
    dest.write_bytes(http_get_bytes(url, timeout=180))


def render_index_html(registry: dict[str, Any], homepage: str) -> str:
    store_name = html.escape(registry.get("store_name") or "插件商店")
    store_desc = html.escape(registry.get("store_description") or "")
    updated_at = html.escape(registry.get("updated_at") or "")
    homepage_esc = html.escape(homepage)

    cards_html: list[str] = []
    for p in registry.get("plugins", []):
        icon = html.escape(p.get("icon") or "🧩")
        name = html.escape(p.get("name") or p.get("id") or "")
        version = html.escape(p.get("version") or "")
        author = html.escape(p.get("author") or "")
        category = html.escape(p.get("category") or "扩展工具")
        desc = html.escape(p.get("description") or "")
        packages = p.get("packages") or {}
        platform_badges = "".join(
            f'<span class="plat">{html.escape(PLATFORM_LABELS.get(rid, rid))}</span>'
            for rid in (p.get("platforms") or list(packages.keys()))
        )
        sha_lines = "".join(
            f'<div class="sha">{html.escape(rid)} SHA256: <code>{html.escape(pkg.get("sha256") or "")}</code> '
            f'({(pkg.get("size_bytes") or 0) / (1024 * 1024):.2f} MB)</div>'
            for rid, pkg in packages.items()
        )
        cards_html.append(
            f"""
            <article class="card">
              <div class="card-head">
                <div class="icon">{icon}</div>
                <div class="meta">
                  <h2>{name} <span class="badge">v{version}</span> <span class="cat">{category}</span></h2>
                  <div class="sub">{author}</div>
                  <div class="plats">{platform_badges}</div>
                </div>
                <span class="app-only">仅限客户端「插件中心」下载安装</span>
              </div>
              <p class="desc">{desc}</p>
              {sha_lines}
            </article>
            """
        )

    cards_block = "\n".join(cards_html) if cards_html else '<p class="empty">暂无插件</p>'
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{store_name} - EasyTier with Extension</title>
  <style>
    :root {{ color-scheme: dark; }}
    body {{ margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: #141416; color: #f3f4f6; }}
    .wrap {{ max-width: 880px; margin: 0 auto; padding: 36px 20px 64px; }}
    h1 {{ margin: 0 0 6px; font-size: 26px; }}
    .subtitle {{ color: #9ca3af; margin: 0 0 20px; font-size: 14px; }}
    .sub-box {{ background: #1b1b1e; border: 1px solid #2e2e35; border-radius: 10px; padding: 14px 16px; margin-bottom: 24px; display: flex; gap: 12px; align-items: center; justify-content: space-between; flex-wrap: wrap; }}
    .sub-url {{ font-family: ui-monospace, monospace; font-size: 13px; color: #c4b5fd; word-break: break-all; }}
    .btn {{ background: #7c5cff; color: #fff; text-decoration: none; border: none; border-radius: 8px; padding: 8px 14px; font-size: 13px; font-weight: 600; cursor: pointer; white-space: nowrap; }}
    .btn-ghost {{ background: #27272e; color: #e5e7eb; border: 1px solid #3f3f4a; }}
    .app-only {{ background: #242131; color: #c4b5fd; border: 1px solid #443b6b; border-radius: 8px; padding: 7px 12px; font-size: 12.5px; font-weight: 500; white-space: nowrap; }}
    .card {{ background: #222226; border: 1px solid #2e2e35; border-radius: 12px; padding: 18px; margin-bottom: 14px; }}
    .card-head {{ display: flex; gap: 14px; align-items: center; flex-wrap: wrap; }}
    .icon {{ width: 46px; height: 46px; border-radius: 10px; background: #2b2b34; display: flex; align-items: center; justify-content: center; font-size: 24px; }}
    .meta {{ flex: 1; min-width: 200px; }}
    .meta h2 {{ margin: 0; font-size: 16px; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }}
    .badge {{ font-size: 12px; background: #2d2647; color: #c4b5fd; padding: 2px 8px; border-radius: 999px; }}
    .cat {{ font-size: 12px; background: #27272e; color: #9ca3af; padding: 2px 8px; border-radius: 999px; }}
    .sub {{ font-size: 12.5px; color: #9ca3af; margin-top: 3px; }}
    .plats {{ margin-top: 6px; display: flex; gap: 6px; flex-wrap: wrap; }}
    .plat {{ font-size: 11.5px; background: #1f2a2a; color: #7dd3c0; border: 1px solid #2f4a47; padding: 1px 8px; border-radius: 999px; }}
    .desc {{ margin: 12px 0 8px; font-size: 13.5px; color: #d1d5db; line-height: 1.5; }}
    .sha {{ font-size: 12px; color: #6b7280; word-break: break-all; }}
    footer {{ margin-top: 32px; font-size: 12.5px; color: #6b7280; display: flex; justify-content: space-between; flex-wrap: wrap; gap: 10px; }}
    a {{ color: #a78bfa; }}
  </style>
</head>
<body>
  <div class="wrap">
    <h1>{store_name}</h1>
    <p class="subtitle">{store_desc}</p>
    <div class="sub-box">
      <div>
        <div style="font-size:12px;color:#9ca3af;margin-bottom:4px;">插件中心订阅地址 (在客户端「来源管理」中添加此 URL)</div>
        <div id="regUrl" class="sub-url">./registry.json</div>
      </div>
      <button class="btn btn-ghost" onclick="copyUrl()">复制订阅地址</button>
    </div>
    {cards_block}
    <footer>
      <span>更新时间: {updated_at}</span>
      <span><a href="{homepage_esc}" target="_blank" rel="noopener">基于纯 GitHub 开源插件源模板构建</a></span>
    </footer>
  </div>
  <script>
    const fullUrl = new URL("registry.json", window.location.href).href;
    document.getElementById("regUrl").textContent = fullUrl;
    function copyUrl() {{
      navigator.clipboard.writeText(fullUrl).then(() => alert("已复制订阅地址: " + fullUrl));
    }}
  </script>
</body>
</html>
"""


def parse_local_overrides(items: list[str]) -> dict[tuple[str, str], pathlib.Path]:
    """--local-override id=path (win-x64) or id@rid=path."""
    overrides: dict[tuple[str, str], pathlib.Path] = {}
    for item in items:
        if "=" not in item:
            raise ValueError(f"Invalid --local-override '{item}', expected id=path or id@rid=path.")
        key, ppath = item.split("=", 1)
        key = key.strip()
        pid, _, rid = key.partition("@")
        overrides[(pid.strip(), rid.strip() or LEGACY_RID)] = pathlib.Path(ppath.strip())
    return overrides


def collect_external_packages(
    desc: dict[str, Any],
    plugin_id: str,
    source_type: str,
    tmp_dir: pathlib.Path,
    github_token: str | None,
) -> dict[str, tuple[pathlib.Path, str, str]]:
    """
    github_release / direct_url sources. Returns rid -> (zip_path, download_url, published_at).

    Descriptor forms:
      * v3: ``"packages": { "<rid>": { "download_url": ... } | { "asset_pattern": ..., "tag": ... } }``
            (github_release also accepts ``"asset_patterns": { "<rid>": "pattern-*.zip" }``);
      * legacy single package: ``download_url`` / ``asset_pattern`` -> treated as win-x64 (or ``"rid"`` if given).
    """
    result: dict[str, tuple[pathlib.Path, str, str]] = {}

    def fetch(rid: str, spec: dict[str, Any]) -> None:
        published_at = ""
        if source_type == "github_release":
            pattern = spec.get("asset_pattern") or desc.get("asset_pattern")
            if not pattern:
                raise ValueError(f"[{plugin_id}] asset_pattern missing for {rid}.")
            url, published_at = resolve_github_release_asset(
                github_repo=desc["github_repo"],
                tag=spec.get("tag", desc.get("tag", "latest")),
                asset_pattern=pattern,
                github_token=github_token,
            )
        else:
            url = spec.get("download_url") or ""
            if not url:
                raise ValueError(f"[{plugin_id}] download_url missing for {rid}.")
        zip_path = tmp_dir / f"{plugin_id}-{rid}.zip"
        download_zip(url, zip_path, plugin_id)
        result[rid] = (zip_path, url, published_at)

    packages = desc.get("packages")
    patterns = desc.get("asset_patterns")
    if isinstance(packages, dict) and packages:
        for rid, spec in packages.items():
            fetch(rid, spec if isinstance(spec, dict) else {"download_url": str(spec)})
    elif isinstance(patterns, dict) and patterns and source_type == "github_release":
        for rid, pattern in patterns.items():
            fetch(rid, {"asset_pattern": pattern})
    else:
        fetch((desc.get("rid") or LEGACY_RID).strip(), desc)
    return result


def validate_packages(
    plugin_id: str,
    built: dict[str, tuple[pathlib.Path, str, bool]],
    base_url: str,
    release_assets: tuple[str, str] | None,
    staged_packages: list[tuple[pathlib.Path, str]],
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """校验每个平台的包（同一版本），返回 (清单, packages)；需要上传的包加入 staged_packages。"""
    manifest: dict[str, Any] | None = None
    packages: dict[str, dict[str, Any]] = {}
    for rid in [r for r in ALL_RIDS if r in built] + [r for r in built if r not in ALL_RIDS]:
        zip_path, download_url, hosted_in_pages = built[rid]
        m, sha256_hex, size_bytes = inspect_and_validate_zip(zip_path, plugin_id, rid)
        if manifest is None:
            manifest = m
        elif m.get("version") != manifest.get("version"):
            raise ValueError(
                f"[{plugin_id}] version mismatch between platforms: {manifest.get('version')} vs {m.get('version')} ({rid})."
            )
        if hosted_in_pages:
            pkg_filename = f"{m['id']}-{m['version']}-{rid}.zip"
            staged_packages.append((zip_path, pkg_filename))
            download_url = hosted_package_url(base_url, release_assets, pkg_filename)
        packages[rid] = {"download_url": download_url, "sha256": sha256_hex, "size_bytes": size_bytes}
        print(f"[{plugin_id}] Validated v{m['version']} {rid} (sha256={sha256_hex[:12]}..., {size_bytes} bytes)")
    if manifest is None:
        raise ValueError(f"[{plugin_id}] no package was built or downloaded.")
    return manifest, packages


def keep_published_packages(
    plugin_id: str, version: str, packages: dict[str, Any], previous: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Keep the publicly indexed bytes when an official release version has not changed."""
    if previous is None or previous.get("version") != version:
        return None
    old = previous.get("packages") or {}
    if old.keys() != packages.keys() or any(
        old[rid].get("download_url") != pkg["download_url"] for rid, pkg in packages.items()
    ):
        raise ValueError(f"[{plugin_id}] v{version}: change the version before changing its published packages.")
    return old


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build EasyTier Extension plugin registry (schema v3).")
    parser.add_argument("--config", default="registry.config.json", help="Path to registry.config.json")
    parser.add_argument("--plugins-dir", default="plugins", help="Directory containing plugin *.json descriptors")
    parser.add_argument("--output", default="site", help="Output directory for registry.json and index.html")
    parser.add_argument("--dry-run", action="store_true", help="Validate only without writing output directory")
    parser.add_argument(
        "--rids",
        default="",
        help="Comma separated platforms to build (default: every platform in each manifest.platforms).",
    )
    parser.add_argument(
        "--local-source",
        action="append",
        default=[],
        help="Use a local checkout instead of cloning for github_source_dotnet plugins: id=path/to/repo (for testing).",
    )
    parser.add_argument(
        "--local-override",
        action="append",
        default=[],
        help="Override download with a local zip for testing: id=path.zip (win-x64) or id@rid=path.zip",
    )
    parser.add_argument(
        "--work-dir",
        default="",
        help=(
            "Fixed working directory for clones and publish outputs, emptied before and after the build "
            "(default: <system temp>/et_reg_build). A fixed path keeps rebuilt packages byte-identical."
        ),
    )
    parser.add_argument(
        "--previous-registry",
        default="",
        help=(
            "The registry.json deployed last time (URL or file; 'auto' = <base_url>/registry.json). "
            "Its versions are carried into each plugin's history. Omit for no history."
        ),
    )
    parser.add_argument(
        "--preserve-published",
        action="store_true",
        help="Validate new builds but retain existing release assets for unchanged public versions.",
    )
    parser.add_argument(
        "--native-deps",
        default="",
        help="Optional directory of pre-staged native dependencies (<dir>/<plugin_id>/<rid>/...) to bundle into plugin packages.",
    )
    parser.add_argument(
        "--only",
        default="",
        help="Comma separated plugin IDs to rebuild; other plugins are carried over verbatim from --previous-registry.",
    )
    args = parser.parse_args(argv)
    native_deps_dir = pathlib.Path(args.native_deps) if args.native_deps.strip() else None
    only_ids = {p.strip() for p in args.only.split(",") if p.strip()}

    overrides = parse_local_overrides(args.local_override)
    local_sources: dict[str, pathlib.Path] = {}
    for item in args.local_source:
        if "=" not in item:
            raise ValueError(f"Invalid --local-source '{item}', expected id=path.")
        pid, ppath = item.split("=", 1)
        local_sources[pid.strip()] = pathlib.Path(ppath.strip())
    rid_filter = [r.strip() for r in args.rids.split(",") if r.strip()] or None

    config = json.loads(pathlib.Path(args.config).read_text(encoding="utf-8-sig"))
    base_url = (config.get("base_url") or "").strip().rstrip("/")
    release_assets = release_assets_config(config)
    plugins_dir = pathlib.Path(args.plugins_dir)
    github_token = os.environ.get("GITHUB_TOKEN") or None

    previous_source = args.previous_registry.strip()
    if previous_source == "auto":
        previous_source = f"{base_url}/registry.json" if base_url else ""
    previous = load_previous_registry(previous_source) if previous_source else None
    preserve_published = args.preserve_published and release_assets is not None
    if preserve_published and previous is None:
        raise ValueError("--preserve-published requires the previous public registry.")
    if only_ids and previous is None:
        raise ValueError("--only requires --previous-registry so unchanged plugins can be preserved.")
    previous_by_id: dict[str, dict[str, Any]] = {
        str(p.get("id")): p for p in (previous or {}).get("plugins", []) if isinstance(p, dict) and p.get("id")
    }
    if previous_source:
        print(f"Previous registry: {previous_source} ({len(previous_by_id)} plugins)" if previous else f"Previous registry: {previous_source} (none)")

    entries: list[dict[str, Any]] = []
    staged_packages: list[tuple[pathlib.Path, str]] = []
    work_dir = pathlib.Path(args.work_dir) if args.work_dir.strip() else pathlib.Path(tempfile.gettempdir()) / "et_reg_build"

    with stable_work_dir(work_dir) as tmp_dir:
        for desc_path in sorted(plugins_dir.glob("*.json")):
            desc = json.loads(desc_path.read_text(encoding="utf-8-sig"))
            plugin_id = (desc.get("id") or desc_path.stem).strip()
            if only_ids and plugin_id not in only_ids:
                prev_entry = previous_by_id.get(plugin_id)
                if prev_entry is None:
                    raise ValueError(f"[{plugin_id}] Not found in previous registry; include it in --only or build all plugins.")
                entries.append(prev_entry)
                print(f"[{plugin_id}] Skipped (--only); keeping previous registry entry v{prev_entry.get('version', '?')}.")
                continue
            source_type = (desc.get("source_type") or "direct_url").strip()
            published_at = ""
            withdrawn = set(desc.get("withdrawn_versions") or [])

            # rid -> (zip_path, download_url, hosted_in_pages)
            built: dict[str, tuple[pathlib.Path, str, bool]] = {}

            plugin_overrides = {rid: p for (pid, rid), p in overrides.items() if pid == plugin_id}
            if plugin_overrides:
                for rid, local_zip in plugin_overrides.items():
                    if not local_zip.exists():
                        raise FileNotFoundError(f"Local override zip not found: {local_zip}")
                    zip_path = tmp_dir / f"{plugin_id}-{rid}.zip"
                    shutil.copy2(local_zip, zip_path)
                    url = desc.get("download_url") or (
                        f"https://github.com/{desc.get('github_repo', 'owner/repo')}/releases/latest/download/{local_zip.name}"
                    )
                    built[rid] = (zip_path, url, False)
            elif source_type == "github_source_dotnet":
                local_source = local_sources.get(plugin_id)
                source = desc if local_source else source_with_withdrawal_fallback(desc, withdrawn)
                zips, published_at = build_github_source_dotnet_plugin(
                    source, plugin_id, tmp_dir, rid_filter=rid_filter, local_source=local_source,
                    native_deps_dir=native_deps_dir,
                )
                for rid, zip_path in zips.items():
                    built[rid] = (zip_path, "", True)
            elif source_type in ("github_release", "direct_url"):
                for rid, (zip_path, url, ts) in collect_external_packages(
                    desc, plugin_id, source_type, tmp_dir, github_token
                ).items():
                    built[rid] = (zip_path, url, False)
                    published_at = published_at or ts
            else:
                raise ValueError(f"Unsupported source_type '{source_type}' in {desc_path.name}")

            staged_start = len(staged_packages)
            manifest, packages = validate_packages(plugin_id, built, base_url, release_assets, staged_packages)
            # 声明了某个平台就必须提供该平台的包（--local-override 用于本地测试，只提示）
            missing = missing_declared_platforms(manifest, packages.keys(), rid_filter)
            if missing:
                message = (
                    f"[{plugin_id}] manifest.platforms declares {manifest_platforms(manifest)} "
                    f"but no package was provided for: {', '.join(missing)}."
                )
                if plugin_overrides:
                    print("WARNING: " + message)
                else:
                    raise ValueError(message + " Add the packages or remove these platforms from manifest.platforms.")

            if manifest["version"] in withdrawn:
                raise ValueError(f"[{plugin_id}] v{manifest['version']} was withdrawn and cannot be published.")

            allowed_platforms = set(manifest_platforms(manifest))
            candidates = [
                item for item in previous_versions(previous_by_id.get(plugin_id), allowed_platforms=allowed_platforms)
                if item["version"] not in withdrawn
            ]
            if preserve_published and source_type == "github_source_dotnet" and not plugin_overrides:
                prior = next((item for item in candidates if item["version"] == manifest["version"]), None)
                kept = keep_published_packages(plugin_id, manifest["version"], packages, prior)
                if kept is not None:
                    del staged_packages[staged_start:]
                    packages = kept
                    published_at = prior.get("published_at") or ""
                    print(f"[{plugin_id}] Keeping already published v{manifest['version']} packages.")

            min_host_version = (manifest.get("min_host_version") or "").strip() or "1.0.0"

            # 历史版本：上一次 registry.json 里的版本 + 从 history_refs 补建的版本（已有的不再构建）
            known = {manifest["version"], *(c["version"] for c in candidates)}
            restoring = bool(withdrawn) and manifest["version"] == desc.get("withdrawn_restore_version")
            # A withdrawal must not fill the vacated history slot with a version
            # that had already aged out of the published index.
            if source_type == "github_source_dotnet" and not plugin_overrides and plugin_id not in local_sources and not restoring:
                for index, ref in enumerate(desc.get("history_refs") or []):
                    ref = str(ref).strip()
                    old_version = fetch_manifest_version(desc["github_repo"].strip(), ref, (desc.get("manifest_path") or "").strip())
                    if not old_version or old_version in known or old_version in withdrawn:
                        continue
                    print(f"[{plugin_id}] Backfilling history v{old_version} from {ref} ...")
                    ref_dir = tmp_dir / f"{plugin_id}_history_{index}"
                    ref_dir.mkdir(parents=True, exist_ok=True)
                    zips, ref_published_at = build_github_source_dotnet_plugin(
                        {**desc, "git_ref": ref}, plugin_id, ref_dir, rid_filter=rid_filter
                    )
                    old_manifest, old_packages = validate_packages(
                        plugin_id, {rid: (z, "", True) for rid, z in zips.items()}, base_url, release_assets, staged_packages
                    )
                    if old_manifest["version"] != old_version:
                        raise ValueError(f"[{plugin_id}] {ref}: built version {old_manifest['version']} != manifest {old_version}.")
                    candidates.append(history_item(
                        old_version, (old_manifest.get("min_host_version") or "").strip(), ref_published_at, old_packages
                    ))
                    known.add(old_version)
            history = merge_history(manifest["version"], candidates)

            entries.append(
                {
                    "id": manifest["id"],
                    "name": manifest["name"],
                    "name_en": manifest.get("name_en") or desc.get("name_en") or "",
                    "version": manifest["version"],
                    "author": manifest.get("author") or desc.get("author") or "",
                    "description": manifest.get("description") or desc.get("description") or "",
                    "description_en": manifest.get("description_en") or desc.get("description_en") or "",
                    "icon": desc.get("icon") or manifest.get("icon") or "🧩",
                    "category": desc.get("category") or manifest.get("category") or "扩展工具",
                    "tags": [str(t).strip() for t in (desc.get("tags") or manifest.get("tags") or []) if str(t).strip()],
                    "min_host_version": min_host_version,
                    "homepage": desc.get("homepage") or manifest.get("homepage") or "",
                    "platforms": list(packages.keys()),
                    "packages": packages,
                    "published_at": published_at,
                    "history": history,
                }
            )

        registry = {
            "schema_version": SCHEMA_VERSION,
            "store_name": config.get("store_name", "官方插件商店"),
            "store_description": config.get("store_description", ""),
            "updated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "plugins": entries,
        }

        if args.dry_run:
            print("Dry-run succeeded. Generated registry preview:")
            print(json.dumps(registry, ensure_ascii=False, indent=2))
            return 0

        out_dir = pathlib.Path(args.output)
        out_dir.mkdir(parents=True, exist_ok=True)
        if staged_packages:
            pkg_dir = out_dir / "packages"
            pkg_dir.mkdir(parents=True, exist_ok=True)
            for src_zip, pkg_filename in staged_packages:
                shutil.copy2(src_zip, pkg_dir / pkg_filename)
                print(f"Copied Pages package: {pkg_dir / pkg_filename}")

        (out_dir / "registry.json").write_text(
            json.dumps(registry, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        (out_dir / "index.html").write_text(
            render_index_html(registry, config.get("homepage", "")),
            encoding="utf-8",
        )
        print(f"Wrote {out_dir / 'registry.json'} and {out_dir / 'index.html'}")

        site_bytes = directory_size(out_dir)
        pkg_dir = out_dir / "packages"
        if release_assets and pkg_dir.exists():
            release_bytes = directory_size(pkg_dir)
            site_bytes -= release_bytes
            print(
                f"packages/ ({release_bytes / (1024 * 1024):.1f} MB) is uploaded to the {release_assets[1]} release of "
                f"{release_assets[0]} by publish_release_assets.py and removed from the Pages site."
            )
        print(f"Pages site size: {site_bytes / (1024 * 1024):.1f} MB (GitHub Pages limit: 1 GB per site, ~100 GB bandwidth per month)")
        warning = site_size_warning(site_bytes)
        if warning:
            print(warning)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
