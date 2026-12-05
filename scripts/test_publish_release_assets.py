#!/usr/bin/env python3
"""publish_release_assets.py 与 build_registry.py 的 release_assets 部分的单元测试（只用标准库，不访问网络）。"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import sys
import tempfile
import unittest
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import build_registry as br  # noqa: E402
import publish_release_assets as pra  # noqa: E402

REPO = "owner/registry"
TAG = "v2-packages"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FakeGitHub:
    """内存中的 Release：记录删除与上传。"""

    def __init__(self, assets: list[dict[str, Any]] | None = None, has_release: bool = True) -> None:
        self.release = {"id": 7} if has_release else None
        self.assets = list(assets or [])
        self.deleted: list[str] = []
        self.uploaded: list[str] = []
        self.created = False
        self._next_id = 100

    def find_release(self, repo: str, tag: str) -> dict[str, Any] | None:
        return self.release

    def create_release(self, repo: str, tag: str) -> dict[str, Any]:
        self.created = True
        self.release = {"id": 8}
        return self.release

    def list_assets(self, repo: str, release_id: int) -> list[dict[str, Any]]:
        return list(self.assets)

    def delete_asset(self, repo: str, asset_id: int) -> None:
        asset = next(a for a in self.assets if a["id"] == asset_id)
        self.assets.remove(asset)
        self.deleted.append(asset["name"])

    def upload_asset(self, repo: str, release_id: int, path: pathlib.Path, name: str) -> dict[str, Any]:
        data = path.read_bytes()
        self._next_id += 1
        asset = {"id": self._next_id, "name": name, "state": "uploaded", "size": len(data), "digest": "sha256:" + sha(data)}
        self.assets.append(asset)
        self.uploaded.append(name)
        return asset


class ReleaseAssetsConfigTests(unittest.TestCase):
    def test_config_and_urls(self) -> None:
        self.assertIsNone(br.release_assets_config({}))
        self.assertEqual((REPO, TAG), br.release_assets_config({"release_assets": {"repo": REPO, "tag": TAG}}))
        for bad in ({"repo": "noslash", "tag": TAG}, {"repo": REPO, "tag": ""}, {"repo": "/x", "tag": TAG}):
            with self.assertRaises(ValueError):
                br.release_assets_config({"release_assets": bad})

        self.assertEqual(
            "https://github.com/owner/registry/releases/download/v2-packages/a-1.0.0-win-x64.zip",
            br.hosted_package_url("https://x.test/v2", (REPO, TAG), "a-1.0.0-win-x64.zip"),
        )
        self.assertEqual("https://x.test/v2/packages/a.zip", br.hosted_package_url("https://x.test/v2", None, "a.zip"))
        self.assertEqual("packages/a.zip", br.hosted_package_url("", None, "a.zip"))


class PlanTests(unittest.TestCase):
    def test_referenced_assets_only_counts_this_release(self) -> None:
        registry = {"plugins": [
            {"packages": {
                "win-x64": {"download_url": br.release_asset_url(REPO, TAG, "a-1-win-x64.zip"), "sha256": "AA"},
                "linux-x64": {"download_url": "https://cdn.example/a-linux.zip", "sha256": "bb"},
            }},
            {"packages": {"osx-arm64": {"download_url": br.release_asset_url(REPO, "other", "b.zip"), "sha256": "cc"}}},
        ]}
        self.assertEqual({"a-1-win-x64.zip": "aa"}, pra.referenced_assets(registry, REPO, TAG))

    def test_referenced_assets_include_history(self) -> None:
        registry = {"plugins": [{
            "packages": {"win-x64": {"download_url": br.release_asset_url(REPO, TAG, "a-2-win-x64.zip"), "sha256": "22"}},
            "history": [{"version": "1", "packages": {"win-x64": {"download_url": br.release_asset_url(REPO, TAG, "a-1-win-x64.zip"), "sha256": "11"}}}],
        }]}
        self.assertEqual({"a-2-win-x64.zip": "22", "a-1-win-x64.zip": "11"}, pra.referenced_assets(registry, REPO, TAG))

    def test_missing_carried(self) -> None:
        remote = [
            {"name": "ok.zip", "state": "uploaded", "digest": "sha256:aa"},
            {"name": "nodigest.zip", "state": "uploaded"},
            {"name": "bad.zip", "state": "uploaded", "digest": "sha256:ff"},
            {"name": "partial.zip", "state": "starter"},
        ]
        carried = {"ok.zip": "aa", "nodigest.zip": "bb", "bad.zip": "cc", "partial.zip": "dd", "gone.zip": "ee"}
        self.assertEqual(["bad.zip", "gone.zip", "partial.zip"], pra.missing_carried(carried, remote))

    def test_plan_upload_skips_identical_and_replaces_changed(self) -> None:
        remote = [
            {"id": 1, "name": "same.zip", "state": "uploaded", "digest": "sha256:AA"},
            {"id": 2, "name": "changed.zip", "state": "uploaded", "digest": "sha256:00"},
            {"id": 3, "name": "broken.zip", "state": "starter", "digest": "sha256:cc"},
            {"id": 4, "name": "nodigest.zip", "state": "uploaded"},
            {"id": 5, "name": "old.zip", "state": "uploaded", "digest": "sha256:ee"},
        ]
        local = {"same.zip": "aa", "changed.zip": "bb", "broken.zip": "cc", "nodigest.zip": "dd", "new.zip": "ff"}
        upload, delete = pra.plan_upload(local, remote)
        self.assertEqual(["broken.zip", "changed.zip", "new.zip", "nodigest.zip"], upload)
        self.assertEqual({2, 3, 4}, {a["id"] for a in delete})
        # 没被引用的旧附件留给 prune（部署之后）处理
        self.assertEqual(["old.zip"], [a["name"] for a in pra.plan_prune(set(local), remote)])


class CommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="et_pra_test_"))
        self.config = self.root / "registry.config.json"
        self.config.write_text(json.dumps({"base_url": "https://x.test/v2", "release_assets": {"repo": REPO, "tag": TAG}}),
                               encoding="utf-8")
        self.site = self.root / "site"
        (self.site / "packages").mkdir(parents=True)

    def tearDown(self) -> None:
        br.remove_tree(self.root)

    def write_site(self, files: dict[str, bytes]) -> None:
        packages = {}
        for i, (name, data) in enumerate(files.items()):
            (self.site / "packages" / name).write_bytes(data)
            packages[f"rid{i}"] = {"download_url": br.release_asset_url(REPO, TAG, name), "sha256": sha(data), "size_bytes": len(data)}
        registry = {"schema_version": 3, "plugins": [{"id": "p", "packages": packages}]}
        (self.site / "registry.json").write_text(json.dumps(registry), encoding="utf-8")

    def run_cmd(self, gh: FakeGitHub, *argv: str) -> int:
        return pra.run(pra.build_parser().parse_args(["--config", str(self.config), *argv]), gh)

    def test_upload_creates_release_uploads_and_removes_local_packages(self) -> None:
        self.write_site({"a-1-win-x64.zip": b"aaa", "a-1-linux-x64.zip": b"bbb"})
        gh = FakeGitHub(has_release=False)
        self.assertEqual(0, self.run_cmd(gh, "upload", "--site", str(self.site)))
        self.assertTrue(gh.created)
        self.assertEqual(["a-1-linux-x64.zip", "a-1-win-x64.zip"], gh.uploaded)
        self.assertFalse((self.site / "packages").exists())
        self.assertTrue((self.site / "registry.json").exists())

    def test_upload_keeps_published_package_and_records_its_sha(self) -> None:
        # 同一版本重新构建字节不同：不替换已发布的附件，registry.json 改记附件的 sha256 与大小
        self.write_site({"same.zip": b"same", "changed.zip": b"rebuilt", "new.zip": b"n"})
        gh = FakeGitHub([
            {"id": 1, "name": "same.zip", "state": "uploaded", "size": 4, "digest": "sha256:" + sha(b"same")},
            {"id": 2, "name": "changed.zip", "state": "uploaded", "size": 3, "digest": "sha256:" + sha(b"old")},
            {"id": 3, "name": "broken.zip", "state": "starter"},
        ])
        self.assertEqual(0, self.run_cmd(gh, "upload", "--site", str(self.site)))
        self.assertEqual([], gh.deleted)
        self.assertEqual(["new.zip"], gh.uploaded)
        registry = json.loads((self.site / "registry.json").read_text(encoding="utf-8"))
        pkgs = {p["download_url"].rsplit("/", 1)[1]: p for p in registry["plugins"][0]["packages"].values()}
        self.assertEqual(sha(b"old"), pkgs["changed.zip"]["sha256"])
        self.assertEqual(3, pkgs["changed.zip"]["size_bytes"])
        self.assertEqual(sha(b"same"), pkgs["same.zip"]["sha256"])
        self.assertIn(sha(b"old"), (self.site / "index.html").read_text(encoding="utf-8"))

    def test_upload_repairs_history_sha_left_by_failed_deploy(self) -> None:
        # 以前替换了附件但部署失败：上一次 registry.json 的历史版本 sha256 与附件不同，改记附件的值而不是报错
        self.write_site({"a-2.zip": b"new"})
        registry = json.loads((self.site / "registry.json").read_text(encoding="utf-8"))
        registry["plugins"][0]["history"] = [{"version": "1", "packages": {
            "win-x64": {"download_url": br.release_asset_url(REPO, TAG, "a-1.zip"), "sha256": sha(b"stale"), "size_bytes": 5}}}]
        (self.site / "registry.json").write_text(json.dumps(registry), encoding="utf-8")
        gh = FakeGitHub([{"id": 1, "name": "a-1.zip", "state": "uploaded", "size": 6, "digest": "sha256:" + sha(b"actual")}])
        self.assertEqual(0, self.run_cmd(gh, "upload", "--site", str(self.site)))
        saved = json.loads((self.site / "registry.json").read_text(encoding="utf-8"))
        self.assertEqual(sha(b"actual"), saved["plugins"][0]["history"][0]["packages"]["win-x64"]["sha256"])
        self.assertEqual(6, saved["plugins"][0]["history"][0]["packages"]["win-x64"]["size_bytes"])

    def test_upload_keeps_history_packages_already_in_release(self) -> None:
        self.write_site({"a-2.zip": b"new"})
        registry = json.loads((self.site / "registry.json").read_text(encoding="utf-8"))
        registry["plugins"][0]["history"] = [{"version": "1", "packages": {
            "win-x64": {"download_url": br.release_asset_url(REPO, TAG, "a-1.zip"), "sha256": sha(b"old"), "size_bytes": 3}}}]
        (self.site / "registry.json").write_text(json.dumps(registry), encoding="utf-8")
        gh = FakeGitHub([{"id": 1, "name": "a-1.zip", "state": "uploaded", "digest": "sha256:" + sha(b"old")}])
        self.assertEqual(0, self.run_cmd(gh, "upload", "--site", str(self.site)))
        self.assertEqual(["a-2.zip"], gh.uploaded)
        self.assertEqual([], gh.deleted)

        # 历史版本的包既没构建也不在 Release 里：拒绝上传（不部署引用不到包的 registry.json）
        (self.site / "packages").mkdir(parents=True, exist_ok=True)
        self.write_site({"a-2.zip": b"new"})
        (self.site / "registry.json").write_text(json.dumps(registry), encoding="utf-8")
        with self.assertRaises(FileNotFoundError):
            self.run_cmd(FakeGitHub([]), "upload", "--site", str(self.site))

    def test_upload_refuses_package_that_does_not_match_registry(self) -> None:
        self.write_site({"a.zip": b"aaa"})
        (self.site / "packages" / "a.zip").write_bytes(b"tampered")
        gh = FakeGitHub()
        with self.assertRaises(ValueError):
            self.run_cmd(gh, "upload", "--site", str(self.site))
        self.assertEqual([], gh.uploaded)

    def test_dry_run_changes_nothing(self) -> None:
        self.write_site({"a.zip": b"aaa"})
        gh = FakeGitHub([{"id": 1, "name": "a.zip", "state": "uploaded", "digest": "sha256:00"}])
        self.assertEqual(0, self.run_cmd(gh, "--dry-run", "upload", "--site", str(self.site)))
        self.assertEqual(([], []), (gh.deleted, gh.uploaded))
        self.assertTrue((self.site / "packages" / "a.zip").exists())

    def test_prune_deletes_only_unreferenced_and_refuses_empty_registry(self) -> None:
        self.write_site({"keep.zip": b"k"})
        gh = FakeGitHub([
            {"id": 1, "name": "keep.zip", "state": "uploaded", "digest": "sha256:" + sha(b"k")},
            {"id": 2, "name": "old-1.0.0.zip", "state": "uploaded"},
        ])
        self.assertEqual(0, self.run_cmd(gh, "prune", "--registry", str(self.site / "registry.json")))
        self.assertEqual(["old-1.0.0.zip"], gh.deleted)

        empty = self.root / "empty.json"
        empty.write_text(json.dumps({"plugins": []}), encoding="utf-8")
        gh2 = FakeGitHub([{"id": 1, "name": "keep.zip", "state": "uploaded"}])
        self.assertEqual(1, self.run_cmd(gh2, "prune", "--registry", str(empty)))
        self.assertEqual([], gh2.deleted)


if __name__ == "__main__":
    unittest.main()
