#!/usr/bin/env python3
"""
Publish plugin packages as GitHub Release assets (registry.config.json ``release_assets``).

  upload  在 build_registry.py 之后、部署 Pages 之前运行：把 <site>/packages/ 里 registry.json 引用的插件包上传到
          release_assets 指定的 Release（不存在时创建）。已发布的同名附件不替换：digest 不同时 registry.json 改记附件的值，
          部署失败也不会让线上 registry.json 与附件对不上；全部上传成功后删除 <site>/packages/，Pages 站点只保留 registry.json 与 index.html。
  prune   在部署 Pages 之后运行：删除 Release 里新 registry.json 不再引用的附件（超出 history 的旧版本的包）。
          先上传、再部署、最后清理，任何时刻线上 registry.json 引用的包都存在。
  registry.json 引用的包包括各插件 history 里的历史版本；历史版本的包大多是以前上传的，本次没有构建，
  upload 时要求它们已在 Release 里。

Uses only Python 3 standard library. Needs GITHUB_TOKEN with contents: write (except --dry-run).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import build_registry as br  # noqa: E402

API = "https://api.github.com"
UPLOADS = "https://uploads.github.com"
USER_AGENT = "EasyTierExtension-RegistryPublisher/2.0"


# ---------------------------------------------------------------------------
# 纯函数（单元测试覆盖）

def referenced_assets(registry: dict[str, Any], repo: str, tag: str) -> dict[str, str]:
    """registry.json 中指向该 Release 的包（含 history 里的历史版本）：附件名 -> sha256（小写十六进制）。"""
    prefix = br.release_asset_url(repo, tag, "")
    result: dict[str, str] = {}
    sources = [s for plugin in registry.get("plugins", []) for s in [plugin, *(plugin.get("history") or [])]]
    for source in sources:
        for pkg in (source.get("packages") or {}).values():
            url = str(pkg.get("download_url") or "")
            if url.startswith(prefix):
                name = urllib.parse.unquote(url[len(prefix):])
                result[name] = str(pkg.get("sha256") or "").lower()
    return result


def asset_sha256(asset: dict[str, Any]) -> str:
    """GitHub 为附件计算的 digest（``sha256:<hex>``）；没有时返回空串。"""
    digest = str(asset.get("digest") or "")
    return digest[len("sha256:"):].lower() if digest.lower().startswith("sha256:") else ""


def plan_upload(local: dict[str, str], remote: list[dict[str, Any]]) -> tuple[list[str], list[dict[str, Any]]]:
    """
    local: 附件名 -> sha256；remote: Release 现有附件。
    返回 (要上传的附件名, 上传前要删除的现有附件)。同名且已上传完成、digest 相同的跳过。
    """
    by_name = {a.get("name"): a for a in remote}
    upload: list[str] = []
    delete: list[dict[str, Any]] = []
    for name in sorted(local):
        existing = by_name.get(name)
        if existing is not None and existing.get("state") == "uploaded" and asset_sha256(existing) == local[name]:
            continue
        if existing is not None:
            delete.append(existing)
        upload.append(name)
    return upload, delete


def missing_carried(carried: dict[str, str], remote: list[dict[str, Any]]) -> list[str]:
    """本次没有构建、应已在 Release 里的包中缺少的（或 digest 与 registry.json 不符的）。"""
    by_name = {a.get("name"): a for a in remote}
    missing: list[str] = []
    for name in sorted(carried):
        asset = by_name.get(name)
        if asset is None or asset.get("state") != "uploaded":
            missing.append(name)
            continue
        digest = asset_sha256(asset)
        if digest and carried[name] and digest != carried[name]:
            missing.append(name)
    return missing


def plan_prune(referenced: set[str], remote: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [a for a in remote if a.get("name") not in referenced]


def published_overrides(referenced: dict[str, str], remote: list[dict[str, Any]]) -> dict[str, tuple[str, int]]:
    """
    已发布的包不替换：registry.json 引用、Release 里已上传完成且有 digest、但 sha256 与 registry.json 不同的附件，
    返回 附件名 -> (附件的 sha256, 大小)，registry.json 改记附件的值。
    同一版本重新构建的字节不同（编译不可复现），若替换附件而之后的部署失败，线上 registry.json 就与附件对不上；
    以前这样留下的不一致也在这里纠正。
    """
    by_name = {a.get("name"): a for a in remote}
    result: dict[str, tuple[str, int]] = {}
    for name, expected in referenced.items():
        asset = by_name.get(name)
        if asset is None or asset.get("state") != "uploaded":
            continue
        digest = asset_sha256(asset)
        if digest and digest != expected:
            result[name] = (digest, int(asset.get("size") or 0))
    return result


def apply_overrides(registry: dict[str, Any], repo: str, tag: str, overrides: dict[str, tuple[str, int]]) -> None:
    prefix = br.release_asset_url(repo, tag, "")
    sources = [s for plugin in registry.get("plugins", []) for s in [plugin, *(plugin.get("history") or [])]]
    for source in sources:
        for pkg in (source.get("packages") or {}).values():
            url = str(pkg.get("download_url") or "")
            name = urllib.parse.unquote(url[len(prefix):]) if url.startswith(prefix) else None
            if name in overrides:
                digest, size = overrides[name]
                pkg["sha256"] = digest
                if size:
                    pkg["size_bytes"] = size


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# GitHub REST

class GitHub:
    def __init__(self, token: str | None) -> None:
        self.token = token

    def request(self, method: str, url: str, data: bytes | None = None,
                content_type: str = "application/json", timeout: int = 60) -> Any:
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if data is not None:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
        return json.loads(body) if body else None

    def find_release(self, repo: str, tag: str) -> dict[str, Any] | None:
        try:
            return self.request("GET", f"{API}/repos/{repo}/releases/tags/{urllib.parse.quote(tag, safe='')}")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise

    def create_release(self, repo: str, tag: str) -> dict[str, Any]:
        body = {
            "tag_name": tag,
            "name": f"插件包（{tag}）",
            "body": "由插件源的 GitHub Actions 自动上传与清理，供客户端「插件中心」下载。请勿手动修改附件。",
            "make_latest": "false",
        }
        return self.request("POST", f"{API}/repos/{repo}/releases", json.dumps(body).encode("utf-8"))

    def list_assets(self, repo: str, release_id: int) -> list[dict[str, Any]]:
        assets: list[dict[str, Any]] = []
        page = 1
        while True:
            batch = self.request("GET", f"{API}/repos/{repo}/releases/{release_id}/assets?per_page=100&page={page}") or []
            assets.extend(batch)
            if len(batch) < 100:
                return assets
            page += 1

    def delete_asset(self, repo: str, asset_id: int) -> None:
        self.request("DELETE", f"{API}/repos/{repo}/releases/assets/{asset_id}")

    def upload_asset(self, repo: str, release_id: int, path: pathlib.Path, name: str) -> dict[str, Any]:
        url = f"{UPLOADS}/repos/{repo}/releases/{release_id}/assets?name={urllib.parse.quote(name, safe='')}"
        return self.request("POST", url, path.read_bytes(), "application/zip", timeout=1800)


# ---------------------------------------------------------------------------

def load_release_target(config_path: pathlib.Path) -> tuple[str, str]:
    config = json.loads(config_path.read_text(encoding="utf-8-sig"))
    target = br.release_assets_config(config)
    if target is None:
        raise ValueError(f"{config_path} has no release_assets; nothing to publish.")
    return target


def cmd_upload(args: argparse.Namespace, gh: GitHub) -> int:
    repo, tag = load_release_target(pathlib.Path(args.config))
    site = pathlib.Path(args.site)
    registry = json.loads((site / "registry.json").read_text(encoding="utf-8"))
    referenced = referenced_assets(registry, repo, tag)
    pkg_dir = site / "packages"
    # 本次构建的包在 <site>/packages；其余（历史版本）必须已在 Release 里
    local = {name: sha for name, sha in referenced.items() if (pkg_dir / name).is_file()}
    carried = {name: sha for name, sha in referenced.items() if name not in local}

    # 本地文件必须与 registry.json 记录的 sha256 一致（客户端按它校验）
    for name, sha in local.items():
        path = pkg_dir / name
        if not path.is_file():
            raise FileNotFoundError(f"registry.json references {name}, but {path} does not exist.")
        actual = sha256_file(path)
        if actual != sha:
            raise ValueError(f"{name}: sha256 {actual} does not match registry.json ({sha}).")

    release = gh.find_release(repo, tag)
    if release is None and carried:
        raise FileNotFoundError(f"registry.json references {sorted(carried)}, but release {tag} does not exist.")
    if release is None:
        if args.dry_run:
            print(f"[dry-run] would create release {tag} in {repo} and upload {len(local)} packages")
            return 0
        release = gh.create_release(repo, tag)
        print(f"Created release {tag} in {repo}")
    remote = gh.list_assets(repo, release["id"])
    overrides = published_overrides(referenced, remote)
    if overrides:
        for name in sorted(overrides):
            print(f"{name} is already published with a different sha256; keeping the published package.")
        apply_overrides(registry, repo, tag, overrides)
        local = {name: sha for name, sha in local.items() if name not in overrides}
        carried = {name: overrides[name][0] if name in overrides else sha for name, sha in carried.items()}
        if not args.dry_run:
            config = json.loads(pathlib.Path(args.config).read_text(encoding="utf-8-sig"))
            (site / "registry.json").write_text(json.dumps(registry, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            (site / "index.html").write_text(br.render_index_html(registry, config.get("homepage", "")), encoding="utf-8")
    missing = missing_carried(carried, remote)
    if missing:
        raise FileNotFoundError(f"registry.json references {missing}, which were neither built now nor found in release {tag}.")
    upload, delete = plan_upload(local, remote)
    print(f"{len(local)} packages referenced; {len(local) - len(upload)} unchanged, {len(upload)} to upload.")

    for asset in delete:
        print(f"{'[dry-run] would delete' if args.dry_run else 'Deleting'} changed asset {asset['name']}")
        if not args.dry_run:
            gh.delete_asset(repo, asset["id"])
    for name in upload:
        path = pkg_dir / name
        print(f"{'[dry-run] would upload' if args.dry_run else 'Uploading'} {name} ({path.stat().st_size} bytes)")
        if args.dry_run:
            continue
        result = gh.upload_asset(repo, release["id"], path, name)
        if int(result.get("size") or 0) != path.stat().st_size:
            raise RuntimeError(f"{name}: uploaded size {result.get('size')} != local {path.stat().st_size}.")
        uploaded_sha = asset_sha256(result)
        if uploaded_sha and uploaded_sha != local[name]:
            raise RuntimeError(f"{name}: GitHub digest {uploaded_sha} != local {local[name]}.")

    if not args.dry_run and not args.keep_local:
        shutil.rmtree(pkg_dir, ignore_errors=True)
        print(f"Removed {pkg_dir} from the Pages site.")
    return 0


def cmd_prune(args: argparse.Namespace, gh: GitHub) -> int:
    repo, tag = load_release_target(pathlib.Path(args.config))
    registry = json.loads(pathlib.Path(args.registry).read_text(encoding="utf-8"))
    referenced = set(referenced_assets(registry, repo, tag))
    if not referenced:
        # 防止 registry.json 为空或地址写错时把所有包删光
        print("registry.json references no release assets; refusing to prune.")
        return 1
    release = gh.find_release(repo, tag)
    if release is None:
        print(f"Release {tag} not found in {repo}; nothing to prune.")
        return 0
    stale = plan_prune(referenced, gh.list_assets(repo, release["id"]))
    for asset in stale:
        print(f"{'[dry-run] would delete' if args.dry_run else 'Deleting'} unreferenced asset {asset['name']}")
        if not args.dry_run:
            gh.delete_asset(repo, asset["id"])
    print(f"{len(stale)} unreferenced assets {'found' if args.dry_run else 'deleted'}.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Publish registry plugin packages as GitHub Release assets.")
    parser.add_argument("--config", default="registry.config.json", help="registry.config.json with release_assets")
    parser.add_argument("--dry-run", action="store_true", help="Only print what would change")
    sub = parser.add_subparsers(dest="command", required=True)
    up = sub.add_parser("upload", help="Upload <site>/packages referenced by <site>/registry.json")
    up.add_argument("--site", default="site", help="Output directory of build_registry.py")
    up.add_argument("--keep-local", action="store_true", help="Keep <site>/packages after uploading")
    pr = sub.add_parser("prune", help="Delete release assets the deployed registry.json no longer references")
    pr.add_argument("--registry", default="site/registry.json", help="The registry.json that was deployed")
    return parser


def run(args: argparse.Namespace, gh: Any) -> int:
    return cmd_upload(args, gh) if args.command == "upload" else cmd_prune(args, gh)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return run(args, GitHub(os.environ.get("GITHUB_TOKEN") or None))


if __name__ == "__main__":
    raise SystemExit(main())
