"""
Unit tests for build_registry.py (standard library only; no dotnet / git / network needed).

Run from the repository root of the registry:
    python -m unittest discover -s scripts -p "test_*.py" -v
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import build_registry as br  # noqa: E402


def _manifest(plugin_id: str, name: str, platforms: list[str], min_host: str = "1.0.0") -> dict:
    return {
        "id": plugin_id,
        "name": name,
        "version": "1.0.0",
        "entry": "Tool.exe",
        "min_host_version": min_host,
        "platforms": platforms,
        "menus": [{"id": "main", "title": f"{name} - 主页"}],
    }


class PreservePublishedTests(unittest.TestCase):
    def test_retains_same_version_even_when_new_build_has_different_digest(self) -> None:
        url = "https://example.invalid/plugin.zip"
        old = {"win-x64": {"download_url": url, "sha256": "old", "size_bytes": 17}}
        new = {"win-x64": {"download_url": url, "sha256": "new", "size_bytes": 19}}
        previous = {"version": "1.0.0", "packages": old}
        self.assertEqual(old, br.keep_published_packages("demo", "1.0.0", new, previous))
        self.assertIsNone(br.keep_published_packages("demo", "1.0.1", new, previous))
        with self.assertRaisesRegex(ValueError, "change the version"):
            br.keep_published_packages("demo", "1.0.0", {"win-arm64": new["win-x64"]}, previous)


class WithdrawalTests(unittest.TestCase):
    def test_falls_back_only_while_source_still_has_withdrawn_version(self) -> None:
        source = {
            "github_repo": "owner/repo",
            "git_ref": "main",
            "manifest_path": "plugin/manifest.json",
            "withdrawn_fallback_ref": "old-tag",
        }
        with mock.patch.object(br, "fetch_manifest_version", side_effect=["2.0.31", "2.0.30"]) as fetch:
            self.assertEqual("old-tag", br.source_with_withdrawal_fallback(source, {"2.0.31"})["git_ref"])
            self.assertEqual("main", br.source_with_withdrawal_fallback(source, {"2.0.31"})["git_ref"])
            self.assertEqual(2, fetch.call_count)


class TempDirTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="et_reg_test_"))

    def tearDown(self) -> None:
        br.remove_tree(self.root)

    def make_plugin_zip(self, name: str, manifest: dict, rid: str) -> pathlib.Path:
        src = self.root / f"src_{name}"
        src.mkdir(parents=True)
        (src / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        (src / br.resolve_entry_for_rid(manifest["entry"], rid)).write_bytes(b"MZ" if rid.startswith("win") else b"\x7fELF")
        zip_path = self.root / f"{name}.zip"
        br.write_zip_with_unix_permissions(src, zip_path, date_time=(2026, 1, 1, 0, 0, 0))
        return zip_path


class ZipReproducibilityTests(TempDirTestCase):
    def _tree(self, name: str, mtime: int) -> pathlib.Path:
        d = self.root / name
        (d / "sub").mkdir(parents=True)
        (d / "manifest.json").write_text('{"id": "x"}', encoding="utf-8")
        (d / "sub" / "lib.dll").write_bytes(b"MZ" + bytes(range(200)))
        (d / "run.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        for p in [d, *d.rglob("*")]:
            os.utime(p, (mtime, mtime))
        return d

    def test_fixed_date_time_gives_identical_bytes_for_different_mtimes(self) -> None:
        a = self._tree("a", 1_700_000_000)
        b = self._tree("b", 1_800_000_000)
        za, zb = self.root / "a.zip", self.root / "b.zip"
        fixed = (2026, 11, 29, 8, 0, 0)
        br.write_zip_with_unix_permissions(a, za, date_time=fixed)
        br.write_zip_with_unix_permissions(b, zb, date_time=fixed)
        self.assertEqual(za.read_bytes(), zb.read_bytes())
        with zipfile.ZipFile(za) as zf:
            infos = {i.filename: i for i in zf.infolist()}
            self.assertEqual(fixed, infos["manifest.json"].date_time)
            self.assertEqual(3, infos["run.sh"].create_system)
            self.assertEqual(stat.S_IFREG | 0o755, infos["run.sh"].external_attr >> 16)
            self.assertEqual(stat.S_IFREG | 0o644, infos["manifest.json"].external_attr >> 16)
            self.assertEqual(stat.S_IFDIR | 0o755, infos["sub/"].external_attr >> 16)

    def test_without_date_time_uses_file_mtimes(self) -> None:
        a = self._tree("a", 1_700_000_000)
        b = self._tree("b", 1_800_000_000)
        za, zb = self.root / "a.zip", self.root / "b.zip"
        br.write_zip_with_unix_permissions(a, za)
        br.write_zip_with_unix_permissions(b, zb)
        self.assertNotEqual(za.read_bytes(), zb.read_bytes())

    def test_fixed_zip_time_uses_commit_time_then_source_date_epoch(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SOURCE_DATE_EPOCH", None)
            self.assertEqual((2026, 11, 29, 8, 30, 5), br.fixed_zip_time("2026-11-29T08:30:05Z"))
            self.assertEqual((2026, 11, 29, 0, 30, 5), br.fixed_zip_time("2026-11-29T08:30:05+08:00"))
            self.assertIsNone(br.fixed_zip_time(""))
            self.assertIsNone(br.fixed_zip_time("not a date"))
            os.environ["SOURCE_DATE_EPOCH"] = "1764400000"
            self.assertEqual((2025, 11, 29, 7, 6, 40), br.fixed_zip_time(""))
            self.assertEqual((1980, 1, 1, 0, 0, 0), br.fixed_zip_time("1970-01-01T00:00:00Z"))


class StableWorkDirTests(TempDirTestCase):
    def test_refuses_foreign_non_empty_directory(self) -> None:
        foreign = self.root / "foreign"
        foreign.mkdir()
        (foreign / "keep.txt").write_text("keep", encoding="utf-8")
        with self.assertRaises(ValueError):
            with br.stable_work_dir(foreign):
                pass
        self.assertEqual("keep", (foreign / "keep.txt").read_text(encoding="utf-8"))

    def test_cleans_previous_run_including_read_only_files_and_removes_on_exit(self) -> None:
        work = self.root / "work"
        with br.stable_work_dir(work) as d:
            self.assertEqual(work.resolve(), d)
            ro = d / "clone" / "objects" / "pack.idx"
            ro.parent.mkdir(parents=True)
            ro.write_bytes(b"x")
            os.chmod(ro, stat.S_IREAD)
        self.assertFalse(work.exists())

        # 上次运行被中断留下的目录（带标记）：下次运行先清空
        work.mkdir()
        (work / br.WORK_DIR_MARKER).write_text("", encoding="utf-8")
        leftover = work / "old_src" / "file.bin"
        leftover.parent.mkdir()
        leftover.write_bytes(b"old")
        os.chmod(leftover, stat.S_IREAD)
        with br.stable_work_dir(work) as d:
            self.assertFalse((d / "old_src").exists())
            self.assertTrue((d / br.WORK_DIR_MARKER).exists())
        self.assertFalse(work.exists())


class RegistryEntryRulesTests(unittest.TestCase):
    def test_version_tuple(self) -> None:
        self.assertEqual((2, 0, 0), br.version_tuple("2"))
        self.assertEqual((1, 4, 0), br.version_tuple("v1.4"))
        self.assertEqual((2, 0, 1), br.version_tuple("2.0.1-beta.1"))
        self.assertLess(br.version_tuple("1.10.0"), br.version_tuple("2.0.0"))
        self.assertGreater(br.version_tuple("1.10.0"), br.version_tuple("1.9.9"))

    def test_missing_declared_platforms(self) -> None:
        manifest = {"platforms": ["win-x64", "linux-x64", "osx-arm64"]}
        self.assertEqual(["osx-arm64"], br.missing_declared_platforms(manifest, ["win-x64", "linux-x64"]))
        self.assertEqual([], br.missing_declared_platforms(manifest, ["linux-x64"], rid_filter=["linux-x64"]))

    def test_manifest_platforms_is_required(self) -> None:
        self.assertEqual(["win-x64", "linux-x64"], br.manifest_platforms({"platforms": [" win-x64 ", "linux-x64", ""]}))
        for manifest in ({}, {"platforms": []}, {"platforms": ["  "]}):
            with self.assertRaises(ValueError) as ctx:
                br.manifest_platforms(manifest)
            self.assertIn("platforms", str(ctx.exception))
        self.assertFalse(hasattr(br, "effective_min_host_version"))  # 不再为 1.x 客户端改写 min_host_version

    def test_win_arm64_is_an_official_platform(self) -> None:
        self.assertEqual(["win-x64", "win-arm64", "linux-x64", "linux-arm64", "osx-x64", "osx-arm64"], br.ALL_RIDS)
        self.assertEqual("Win(arm64)", br.PLATFORM_LABELS["win-arm64"])
        self.assertEqual("Linux(arm64)", br.PLATFORM_LABELS["linux-arm64"])
        self.assertEqual("Mac(x64)", br.PLATFORM_LABELS["osx-x64"])
        self.assertEqual("Mac(arm64)", br.PLATFORM_LABELS["osx-arm64"])
        self.assertEqual(set(br.ALL_RIDS), set(br.PLATFORM_LABELS))
        self.assertEqual("Tool.exe", br.resolve_entry_for_rid("Tool", "win-arm64"))
        self.assertEqual("Tool.exe", br.resolve_entry_for_rid("Tool.exe", "win-arm64"))

        manifest = {"platforms": ["win-x64", "win-arm64"]}
        self.assertEqual(["win-arm64"], br.missing_declared_platforms(manifest, ["win-x64"]))

    def test_site_size_warning_thresholds(self) -> None:
        mb = 1024 * 1024
        self.assertIsNone(br.site_size_warning(635 * mb))
        self.assertIn("close to", br.site_size_warning(900 * mb) or "")
        self.assertIn("over", br.site_size_warning(1100 * mb) or "")


class HistoryTests(TempDirTestCase):
    def _pkg(self, name: str) -> dict:
        return {"win-x64": {"download_url": f"https://x.test/{name}", "sha256": "aa", "size_bytes": 1}}

    def test_previous_versions_include_current_then_history_and_skip_empty(self) -> None:
        prev = {
            "id": "p", "version": "2.0.0", "min_host_version": "2.0.0", "published_at": "t2", "packages": self._pkg("2"),
            "history": [
                {"version": "1.0.0", "packages": self._pkg("1")},
                {"version": "0.9.0", "packages": {}},
                "junk",
            ],
        }
        items = br.previous_versions(prev)
        self.assertEqual(["2.0.0", "1.0.0"], [i["version"] for i in items])
        self.assertEqual("2.0.0", items[0]["min_host_version"])
        self.assertEqual("1.0.0", items[1]["min_host_version"])  # 缺省 1.0.0
        self.assertEqual([], br.previous_versions(None))

    def test_merge_history_drops_current_and_duplicates_sorts_and_limits(self) -> None:
        items = [br.history_item(v, "", "", self._pkg(v)) for v in ["2.0.9", "2.0.10", "2.0.9", "2.0.11", "1.0.0"]]
        merged = br.merge_history("2.0.11", items, limit=2)
        self.assertEqual(["2.0.10", "2.0.9"], [i["version"] for i in merged])
        # 先出现的为准（上一次 registry.json 的包优先于本次补建的）
        first = br.merge_history("3.0.0", [br.history_item("1.0.0", "", "a", {}), br.history_item("1.0.0", "", "b", {})])
        self.assertEqual("a", first[0]["published_at"])

    def test_load_previous_registry_from_file(self) -> None:
        self.assertIsNone(br.load_previous_registry(str(self.root / "missing.json")))
        path = self.root / "registry.json"
        path.write_text(json.dumps({"plugins": [{"id": "p"}]}), encoding="utf-8")
        self.assertEqual("p", br.load_previous_registry(str(path))["plugins"][0]["id"])
        path.write_text(json.dumps({"no": "plugins"}), encoding="utf-8")
        with self.assertRaises(ValueError):
            br.load_previous_registry(str(path))


class MainEndToEndTests(TempDirTestCase):
    def _run(self, descriptors: dict[str, dict], extra: list[str]) -> dict:
        plugins = self.root / "plugins"
        plugins.mkdir(exist_ok=True)
        for name, desc in descriptors.items():
            (plugins / f"{name}.json").write_text(json.dumps(desc), encoding="utf-8")
        config = self.root / "registry.config.json"
        config.write_text(json.dumps({"store_name": "test", "base_url": "https://example.test/reg"}), encoding="utf-8")
        out = self.root / "site"
        code = br.main(
            ["--config", str(config), "--plugins-dir", str(plugins), "--output", str(out), "--work-dir", str(self.root / "work")]
            + extra
        )
        self.assertEqual(0, code)
        self.assertFalse((self.root / "work").exists())
        return json.loads((out / "registry.json").read_text(encoding="utf-8"))

    def test_entry_without_win_package_keeps_manifest_min_host_version(self) -> None:
        zip_path = self.make_plugin_zip("linux-only", _manifest("linux-only", "仅Linux", ["linux-x64"], "1.0.0"), "linux-x64")
        reg = self._run(
            {"linux-only": {"id": "linux-only", "source_type": "direct_url", "download_url": "https://cdn.example/l.zip"}},
            ["--local-override", f"linux-only@linux-x64={zip_path}"],
        )
        entry = reg["plugins"][0]
        self.assertEqual("1.0.0", entry["min_host_version"])
        self.assertEqual(["linux-x64"], entry["platforms"])
        self.assertEqual(["linux-x64"], list(entry["packages"]))
        for legacy_field in ("download_url", "sha256", "size_bytes"):
            self.assertNotIn(legacy_field, entry)

    def test_direct_url_must_provide_every_declared_platform(self) -> None:
        manifest = _manifest("multi", "多平台", ["win-x64", "linux-x64"], "1.4.0")
        win_zip = self.make_plugin_zip("multi-win", manifest, "win-x64")
        linux_zip = self.make_plugin_zip("multi-linux", manifest, "linux-x64")
        urls = {"https://cdn.example/w.zip": win_zip, "https://cdn.example/l.zip": linux_zip}

        def fake_download(url: str, dest: pathlib.Path, plugin_id: str) -> None:
            shutil.copyfile(urls[url], dest)

        with mock.patch.object(br, "download_zip", side_effect=fake_download):
            with self.assertRaises(ValueError) as ctx:
                self._run(
                    {"multi": {"id": "multi", "source_type": "direct_url",
                               "packages": {"win-x64": {"download_url": "https://cdn.example/w.zip"}}}},
                    [],
                )
            self.assertIn("linux-x64", str(ctx.exception))
            self.assertFalse((self.root / "work").exists())

            reg = self._run(
                {"multi": {"id": "multi", "source_type": "direct_url", "tags": ["专用网络", " "],
                           "packages": {"win-x64": {"download_url": "https://cdn.example/w.zip"},
                                        "linux-x64": {"download_url": "https://cdn.example/l.zip"}}}},
                [],
            )
        entry = reg["plugins"][0]
        self.assertEqual("1.4.0", entry["min_host_version"])
        self.assertEqual(["win-x64", "linux-x64"], entry["platforms"])
        self.assertEqual("https://cdn.example/w.zip", entry["packages"]["win-x64"]["download_url"])
        self.assertEqual(["专用网络"], entry["tags"])
        self.assertNotIn("download_url", entry)

    def test_win_arm64_package_is_listed_after_win_x64(self) -> None:
        manifest = _manifest("arm", "ARM插件", ["win-x64", "win-arm64"], "1.4.0")
        x64_zip = self.make_plugin_zip("arm-x64", manifest, "win-x64")
        arm_zip = self.make_plugin_zip("arm-arm64", manifest, "win-arm64")
        urls = {"https://cdn.example/x.zip": x64_zip, "https://cdn.example/a.zip": arm_zip}

        def fake_download(url: str, dest: pathlib.Path, plugin_id: str) -> None:
            shutil.copyfile(urls[url], dest)

        with mock.patch.object(br, "download_zip", side_effect=fake_download):
            # 描述文件里先写 win-arm64：registry 仍按 ALL_RIDS 的顺序输出
            reg = self._run(
                {"arm": {"id": "arm", "source_type": "direct_url",
                         "packages": {"win-arm64": {"download_url": "https://cdn.example/a.zip"},
                                      "win-x64": {"download_url": "https://cdn.example/x.zip"}}}},
                [],
            )
        entry = reg["plugins"][0]
        self.assertEqual(["win-x64", "win-arm64"], entry["platforms"])
        self.assertEqual(["win-x64", "win-arm64"], list(entry["packages"]))
        self.assertNotIn("download_url", entry)
        self.assertEqual("https://cdn.example/x.zip", entry["packages"]["win-x64"]["download_url"])
        self.assertEqual("https://cdn.example/a.zip", entry["packages"]["win-arm64"]["download_url"])
        self.assertEqual("1.4.0", entry["min_host_version"])
        index_html = (self.root / "site" / "index.html").read_text(encoding="utf-8")
        self.assertIn("Win(arm64)", index_html)

    def test_history_is_carried_from_previous_registry(self) -> None:
        manifest = _manifest("hist", "历史插件", ["win-x64"])
        manifest["version"] = "1.2.0"
        zip_path = self.make_plugin_zip("hist", manifest, "win-x64")
        previous = self.root / "previous.json"
        previous.write_text(json.dumps({"plugins": [{
            "id": "hist", "version": "1.1.0", "min_host_version": "2.0.0", "published_at": "2026-11-01T00:00:00Z",
            "packages": {"win-x64": {"download_url": "https://x.test/hist-1.1.0.zip", "sha256": "11", "size_bytes": 1}},
            "history": [
                {"version": "1.2.0", "packages": {"win-x64": {"download_url": "https://x.test/old-1.2.0.zip", "sha256": "12", "size_bytes": 1}}},
                {"version": "1.0.0", "packages": {"win-x64": {"download_url": "https://x.test/hist-1.0.0.zip", "sha256": "10", "size_bytes": 1}}},
            ],
        }]}), encoding="utf-8")
        reg = self._run(
            {"hist": {"id": "hist", "source_type": "direct_url", "download_url": "https://cdn.example/h.zip"}},
            ["--local-override", f"hist@win-x64={zip_path}", "--previous-registry", str(previous)],
        )
        entry = reg["plugins"][0]
        self.assertEqual("1.2.0", entry["version"])
        self.assertEqual(["1.1.0", "1.0.0"], [h["version"] for h in entry["history"]])
        self.assertEqual("https://x.test/hist-1.1.0.zip", entry["history"][0]["packages"]["win-x64"]["download_url"])
        self.assertEqual("2.0.0", entry["history"][0]["min_host_version"])

        # 没有 --previous-registry：history 为空
        reg = self._run(
            {"hist": {"id": "hist", "source_type": "direct_url", "download_url": "https://cdn.example/h.zip"}},
            ["--local-override", f"hist@win-x64={zip_path}"],
        )
        self.assertEqual([], reg["plugins"][0]["history"])

    def test_previous_versions_drops_platforms_removed_from_manifest(self) -> None:
        prev = {
            "id": "win-only",
            "version": "1.0.1",
            "min_host_version": "3.2.0",
            "published_at": "2026-12-20T17:03:09Z",
            "packages": {
                "win-x64": {"download_url": "https://x/1.0.1-win-x64.zip", "sha256": "a", "size_bytes": 1},
                "linux-x64": {"download_url": "https://x/1.0.1-linux-x64.zip", "sha256": "b", "size_bytes": 1},
            },
            "history": [
                {
                    "version": "1.0.0",
                    "min_host_version": "2.0.0",
                    "published_at": "2026-12-20T11:10:22Z",
                    "packages": {
                        "win-x64": {"download_url": "https://x/1.0.0-win-x64.zip", "sha256": "c", "size_bytes": 1},
                        "osx-arm64": {"download_url": "https://x/1.0.0-osx-arm64.zip", "sha256": "d", "size_bytes": 1},
                    },
                },
                {
                    "version": "0.9.0",
                    "min_host_version": "2.0.0",
                    "published_at": "2026-12-19T00:00:00Z",
                    "packages": {
                        "linux-x64": {"download_url": "https://x/0.9.0-linux-x64.zip", "sha256": "e", "size_bytes": 1},
                    },
                },
            ],
        }
        filtered = br.previous_versions(prev, allowed_platforms={"win-x64", "win-arm64"})
        self.assertEqual(["1.0.1", "1.0.0"], [item["version"] for item in filtered])
        self.assertEqual(["win-x64"], list(filtered[0]["packages"].keys()))
        self.assertEqual(["win-x64"], list(filtered[1]["packages"].keys()))


class CommitTimestampTests(TempDirTestCase):
    def _git(self, repo: pathlib.Path, *args: str, date: str | None = None) -> None:
        env = dict(os.environ)
        env["GIT_AUTHOR_NAME"] = "Test"
        env["GIT_AUTHOR_EMAIL"] = "test@example.com"
        env["GIT_COMMITTER_NAME"] = "Test"
        env["GIT_COMMITTER_EMAIL"] = "test@example.com"
        if date:
            env["GIT_AUTHOR_DATE"] = date
            env["GIT_COMMITTER_DATE"] = date
        subprocess.run(["git", "-C", str(repo), *args], check=True, env=env, capture_output=True, text=True)

    def _commit_file(self, repo: pathlib.Path, rel: str, content: str, date: str) -> None:
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        self._git(repo, "add", rel, date=date)
        self._git(repo, "commit", "-m", f"update {rel}", date=date)

    def test_unrelated_docs_props_or_other_plugin_do_not_change_zip_hash(self) -> None:
        repo = self.root / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True, text=True)

        self._commit_file(repo, "plugins/Alpha/Alpha.csproj", "<Project />", "2026-10-01T10:00:00Z")
        self._commit_file(repo, "plugins/Alpha/manifest.json", '{"id":"alpha"}', "2026-10-01T10:00:00Z")

        ts_before = br.resolve_plugin_commit_time(repo, "plugins/Alpha/Alpha.csproj", "plugins/Alpha/manifest.json")
        self.assertEqual("2026-10-01T10:00:00Z", ts_before)

        out_tree = self.root / "alpha_pub"
        out_tree.mkdir()
        (out_tree / "manifest.json").write_text('{"id":"alpha"}', encoding="utf-8")
        zip_before = self.root / "alpha-before.zip"
        br.write_zip_with_unix_permissions(out_tree, zip_before, date_time=br.fixed_zip_time(ts_before))
        sha_before = hashlib.sha256(zip_before.read_bytes()).hexdigest()

        # 修改其他插件、文档与 Directory.Build.props：Alpha 的构建时间戳与 zip SHA256 不变
        self._commit_file(repo, "plugins/Beta/Beta.csproj", "<Project />", "2026-10-02T12:00:00Z")
        self._commit_file(repo, "docs/README.md", "docs", "2026-10-03T08:00:00Z")
        self._commit_file(repo, "Directory.Build.props", "<Project><PropertyGroup><Version>3.0.9</Version></PropertyGroup></Project>", "2026-10-03T09:00:00Z")

        ts_after = br.resolve_plugin_commit_time(repo, "plugins/Alpha/Alpha.csproj", "plugins/Alpha/manifest.json")
        self.assertEqual("2026-10-01T10:00:00Z", ts_after)

        zip_after = self.root / "alpha-after.zip"
        br.write_zip_with_unix_permissions(out_tree, zip_after, date_time=br.fixed_zip_time(ts_after))
        sha_after = hashlib.sha256(zip_after.read_bytes()).hexdigest()
        self.assertEqual(sha_before, sha_after)

        # 修改共享依赖 src/EasyTierExt.PluginKit：Alpha 的提交时间随之更新
        self._commit_file(repo, "src/EasyTierExt.PluginKit/Kit.cs", "// updated", "2026-10-04T15:30:00Z")
        ts_dep = br.resolve_plugin_commit_time(repo, "plugins/Alpha/Alpha.csproj", "plugins/Alpha/manifest.json")
        self.assertEqual("2026-10-04T15:30:00Z", ts_dep)

    def test_clone_prefers_blobless_and_falls_back_to_shallow(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], check: bool = False, **kwargs: object) -> None:
            calls.append(cmd)
            if cmd[:3] == ["git", "clone", "--filter=blob:none"]:
                # 模拟部分环境不支持 --filter=blob:none，并验证回退前清理残留目录
                repo_dest = pathlib.Path(cmd[-1])
                repo_dest.mkdir(parents=True, exist_ok=True)
                (repo_dest / "partial").write_text("x", encoding="utf-8")
                raise subprocess.CalledProcessError(1, cmd)
            if cmd[:3] == ["git", "clone", "--depth"]:
                repo_dest = pathlib.Path(cmd[-1])
                self.assertFalse(repo_dest.exists())
                (repo_dest / "plugins" / "P").mkdir(parents=True)
                (repo_dest / "plugins" / "P" / "P.csproj").write_text("<Project />", encoding="utf-8")
                (repo_dest / "plugins" / "P" / "manifest.json").write_text(
                    json.dumps(_manifest("p", "P", ["win-x64"])), encoding="utf-8"
                )
            if cmd[:2] == ["dotnet", "publish"]:
                out_dir = pathlib.Path(cmd[cmd.index("-o") + 1])
                (out_dir / "Tool.exe").write_bytes(b"MZ")

        with (
            mock.patch.object(br.subprocess, "run", side_effect=fake_run),
            mock.patch.object(br.subprocess, "check_output", return_value="2026-10-05T00:00:00Z\n"),
        ):
            zips, published_at = br.build_github_source_dotnet_plugin(
                {
                    "github_repo": "owner/repo",
                    "git_ref": "main",
                    "project_path": "plugins/P/P.csproj",
                    "manifest_path": "plugins/P/manifest.json",
                },
                "p",
                self.root,
                rid_filter=["win-x64"],
            )

        self.assertEqual("2026-10-05T00:00:00Z", published_at)
        self.assertIn("win-x64", zips)
        self.assertEqual(["git", "clone", "--filter=blob:none"], calls[0][:3])
        self.assertEqual(["git", "clone", "--depth", "1"], calls[1][:4])


if __name__ == "__main__":
    unittest.main()
