# EasyTier with Extension 官方插件源（开源插件商店模板）

> [!NOTE]
> 本仓库 [`Easytier_Extension_v2_Registry`](https://github.com/0511150/Easytier_Extension_v2_Registry) 是 **2.x 客户端**（[`Easytier-With-Extension`](https://github.com/0511150/Easytier-With-Extension)，Windows / Linux / macOS）的官方插件源：schema v3，`registry.json` 在 GitHub Pages，插件包是本仓库 [`packages`](https://github.com/0511150/Easytier_Extension_v2_Registry/releases/tag/packages) Release 的附件。
>
> **1.x 客户端**（[`Easytier_Extension`](https://github.com/0511150/Easytier_Extension)，仅 Windows）继续使用独立的 [`Easytier_Extension_Registry`](https://github.com/0511150/Easytier_Extension_Registry)（schema v2），两者互不影响。主仓库的 `registry/` 目录是本仓库的副本。

本插件源采用**纯 GitHub 零服务器架构**（GitHub Pages + GitHub Releases + GitHub Actions），同时承担两项职责：

1. **官方插件商店源**：由 GitHub Actions 从主仓库源码按平台自动构建官方插件（schema v3），`registry.json` 托管在 GitHub Pages，插件包（`<id>-<version>-<rid>.zip`）作为插件源仓库 Release 的附件发布，官方插件**仅限通过客户端「插件中心」（软件中心）下载安装**。
2. **第三方厂商开源建源模板**：任何厂商或社区开发者均可点击右上角 **`Use this template`**（或 Fork）一键搭建自己的独立插件源，在客户端「插件中心 -> ⚙ 来源管理」中订阅使用。

---

## 一、客户端订阅地址

- **官方插件源订阅地址**（2.x 客户端内置，无需手动添加）：
  ```text
  https://0511150.github.io/Easytier_Extension_v2_Registry/registry.json
  ```
  1.x 客户端使用 `https://0511150.github.io/Easytier_Extension_Registry/registry.json`（schema v2）；从 1.x 升级的配置读取时自动换成上面的地址。
- 打开客户端左侧 **插件中心** → 点击右上角 **⚙ 来源管理** → **+ 添加来源**，即可添加任意第三方厂商的 `registry.json` 订阅地址。

---

## 二、第三方厂商 3 分钟零服务器自建插件源指南

无需购买服务器或配置域名，按以下 3 步即可拥有自动化校验与全球 CDN 分发的独立插件商店：

1. **基于模板建仓**：点击本仓库右上角 **`Use this template`** 创建您自己的公开仓库（例如 `my-easytier-store`）。
2. **开启 GitHub Pages**：进入您新仓库的 `Settings -> Pages`，将 `Source` 设置为 **`GitHub Actions`**。
3. **配置商店与插件**：
   - 修改根目录 [`registry.config.json`](registry.config.json) 中的 `store_name`（商店名称）、`store_description`（商店简介）、`homepage` 以及可选的 `base_url`（用于生成绝对路径 `packages/...` 下载地址）；
   - 删除或替换 `plugins/` 目录下的 JSON 描述文件，推送至 `main` 分支后，GitHub Actions 会自动构建/抓取插件包、校验 `manifest.json` 规范、计算 `SHA256` 并生成静态 `registry.json` 发布到您的 GitHub Pages：
     `https://<您的用户名>.github.io/<您的仓库名>/registry.json`

---

## 三、插件声明文件规范 (`plugins/<id>.json`)

支持 **GitHub 源码自动构建托管到 Pages（官方采用）**、**GitHub Release 直链自动解析** 与 **任意外部 HTTPS 直链** 三种模式：

### 模式 A：GitHub 源码自动构建（官方推荐）
插件仓库无需发布 Release，每次同步时由 GitHub Actions 拉取源码执行 `dotnet publish` 并打包。包默认放在 Pages 的 `packages/` 目录；`registry.config.json` 写了 `release_assets` 时改为插件源仓库 Release 的附件（官方插件源采用，见“容量限制”）：
```json
{
  "id": "screen-share",
  "source_type": "github_source_dotnet",
  "github_repo": "0511150/Easytier-With-Extension",
  "git_ref": "main",
  "project_path": "plugins/ScreenShare/ScreenShare.csproj",
  "manifest_path": "plugins/ScreenShare/manifest.json",
  "icon": "🖥️",
  "category": "远程协作",
  "homepage": "https://github.com/0511150/Easytier-With-Extension"
}
```

`tags`（主程序 3.0.2 起，可选）为插件中心卡片名称右侧的标签，声明文件里没写时取插件 `manifest.json` 的 `tags`，约定值 `公用网络` / `专用网络` / `无需内网`。`name_en` / `description_en`（主程序 3.0.3 起，可选）为 English 界面显示的名称与说明，同样默认取插件 `manifest.json` 的值。

> [!IMPORTANT]
> 发布工作流在推送本仓库 `main`、主仓库插件源码变更自动触发（`workflow_dispatch`）或手动触发时运行，每次都从 `git_ref` 的最新提交重新构建。
> - `git_ref` 写分支（如 `main`）时，该分支上的插件代码会直接发布给用户，**即使没有修改版本号**；已安装同一版本的用户不会收到更新，新安装的用户却拿到新代码。请在修改插件代码的同一个提交里提高 `manifest.json` 的 `version`，或者把 `git_ref` 写成发布标签（如 `v2.0.0`，`git clone --branch` 也接受标签），需要发布时再改这里的标签。
> - 为了让重复构建不改变已发布版本的 `sha256`，构建脚本在固定的工作目录（`--work-dir`，默认系统临时目录下的 `et_reg_build`）里克隆和发布，zip 内所有条目的时间都取该插件及其共享依赖的最近提交时间：同一提交、同一 .NET SDK 重新构建得到逐字节相同的包。源码变了、或 `setup-dotnet` 装上了新的 SDK 补丁版本时，同一版本的包仍会变化；主程序 2.0.0 起遇到 SHA256 与缓存的插件源不一致时会重新读取插件源再试一次，1.x 客户端需要在插件中心点“刷新”。

> [!NOTE]
> **历史版本**（客户端 2.2.2 起，插件中心点版本号可安装任一版本）：发布工作流读取上一次部署的 `registry.json`（`--previous-registry auto`），
> 把其中的版本写进每个插件的 `history`（新的在前，最多 10 个），这些版本的包留在 Release 里不再清理。
> `history_refs` 列出源码仓库的旧标签，`history` 里还没有该标签上的版本时补建一次（之后从上一次的 `registry.json` 延续），用于补齐启用历史版本之前发布过的版本。

### 模式 B：第三方 GitHub Release 自动解析
第三方插件仓库发布新 Release 后，可通过 `workflow_dispatch` 自动触发或在 Actions 页面手动点击 `Run workflow` 同步商店源：
```json
{
  "id": "my-plugin",
  "source_type": "github_release",
  "github_repo": "vendor/my-easytier-plugin",
  "tag": "latest",
  "asset_pattern": "my-plugin-*.zip",
  "icon": "🔌",
  "category": "网络工具",
  "homepage": "https://github.com/vendor/my-easytier-plugin"
}
```

### 模式 C：任意 HTTPS 直链（兼容自有对象存储 / CDN）
```json
{
  "id": "my-plugin",
  "source_type": "direct_url",
  "download_url": "https://cdn.vendor.com/plugins/my-plugin-1.0.0.zip",
  "icon": "🔌",
  "category": "网络工具",
  "homepage": "https://vendor.com/my-plugin"
}
```

> [!NOTE]
> 插件 `.zip` 包内必须包含合法的 `manifest.json` 与声明的 `entry` 可执行文件，且菜单项标题必须严格遵循 `<name> - <菜单名>` 规范，否则构建校验会自动拦截。

### 多平台（schema v3，主程序 2.0.0 起）

- **模式 A（源码构建）**：由插件 `manifest.json` 的 `platforms`（**必填**，可选 `win-x64`、`win-arm64`、`linux-x64`、`linux-arm64`、`osx-x64`、`osx-arm64`；缺少时构建与 PR 校验失败）决定要构建哪些平台。构建脚本对每个平台执行 `dotnet publish -r <rid> --self-contained true -p:PublishReadyToRun=true`（**不要**加 `-f`，插件 csproj 按 `-r` 自动选择目标框架），打包为 `packages/<id>-<version>-<rid>.zip`。zip 内 ELF / Mach-O 程序、`*.sh` 与 `entry` 程序会写入 Unix 可执行权限（`external_attr`），客户端解压后还会再补一次可执行位。
- `entry` 可以写 `X.exe`：非 Windows 平台自动去掉 `.exe`，所以包内入口文件在 Linux / macOS 上叫 `X`。
- **模式 B / C（直链）**：需要提供各平台的包。可以在声明文件里写 `packages`：

  ```json
  {
    "id": "my-plugin",
    "source_type": "direct_url",
    "packages": {
      "win-x64":   { "download_url": "https://cdn.vendor.com/my-plugin-1.0.0-win-x64.zip" },
      "linux-x64": { "download_url": "https://cdn.vendor.com/my-plugin-1.0.0-linux-x64.zip" }
    },
    "icon": "🔌",
    "category": "网络工具"
  }
  ```

  `github_release` 模式用 `asset_patterns` 给出各平台的资产名匹配：`"asset_patterns": { "win-x64": "my-plugin-*-win-x64.zip", "linux-x64": "my-plugin-*-linux-x64.zip" }`。只写单个 `download_url` / `asset_pattern` 时，该包按 `win-x64` 处理。
- **声明了的平台都必须有包**：`manifest.platforms` 里的每个平台都要在 `packages` / `asset_patterns` 中给出对应的包（用 `--rids` 时只检查所选平台），缺少时构建与 PR 校验都会失败；反过来，包所属的平台也必须写在 `manifest.platforms` 里。
- 本地验证：`python scripts/build_registry.py --dry-run --rids linux-x64 --local-source screen-share=<主仓库本地路径>` 只构建指定平台并使用本地源码（不克隆）。构建脚本自身的单元测试：`python -m unittest discover -s scripts -p "test_*.py"`（两个工作流都会先运行）。

### `registry.json` schema v3

```json
{
  "schema_version": 3,
  "plugins": [
    {
      "id": "screen-share",
      "version": "1.3.0",
      "platforms": ["win-x64", "win-arm64", "linux-x64", "linux-arm64", "osx-x64", "osx-arm64"],
      "packages": {
        "win-x64":   { "download_url": "https://github.com/0511150/Easytier_Extension_v2_Registry/releases/download/packages/screen-share-1.3.0-win-x64.zip",   "sha256": "...", "size_bytes": 1234567 },
        "win-arm64": { "download_url": "https://github.com/0511150/Easytier_Extension_v2_Registry/releases/download/packages/screen-share-1.3.0-win-arm64.zip", "sha256": "...", "size_bytes": 1234567 },
        "linux-x64": { "download_url": "https://github.com/0511150/Easytier_Extension_v2_Registry/releases/download/packages/screen-share-1.3.0-linux-x64.zip", "sha256": "...", "size_bytes": 1234567 }
      }
    }
  ]
}
```

- 条目只有 `packages`，没有 schema v2 的顶层 `download_url` / `sha256` / `size_bytes`；没有 `packages` 的条目客户端不能安装（1.x 客户端不再支持）。
- 客户端按当前平台从 `packages` 里选择包（`RegistryPluginEntry.ResolvePackage(rid)`）；当前平台不在 `packages` 里的插件显示为“不支持当前系统”，不能安装。唯一的回退：win-arm64 客户端在没有 `win-arm64` 包时使用 `win-x64` 包（以 x64 仿真运行），所以只提供 win-x64 包的插件在 Windows ARM64 上也能安装；其他平台不回退。
- 每个平台的包独立计算 `sha256`，安装时强制校验。

### 容量限制与 Release 托管

GitHub Pages 的站点上限为 **1 GB**，带宽软上限约为**每月 100 GB**。四个官方插件按六个平台自包含发布后约 24 个包、900 MB 以上（每个包 35–55 MB），已接近 Pages 的 800 MB 提醒值，插件或平台再多就会超过 1 GB。所以官方插件源在 `registry.config.json` 里配置了：

```json
"release_assets": { "repo": "0511150/Easytier_Extension_v2_Registry", "tag": "packages" }
```

- `build_registry.py` 照常把包写到 `<output>/packages/`，但 `download_url` 写成 `https://github.com/<repo>/releases/download/<tag>/<文件名>`；
- `publish_release_assets.py upload` 在部署 Pages 之前上传这些包（Release 不存在时创建；同名附件的 sha256 相同则跳过，不同则替换），成功后删除 `<output>/packages/`，Pages 只托管 `registry.json` 与 `index.html`；
- 部署完成后 `publish_release_assets.py prune` 删除新 `registry.json` 不再引用的旧版本附件。顺序是先上传、再部署、最后清理，线上 `registry.json` 引用的包始终存在；
- Release 附件单个文件上限 2 GB，总量与带宽不受 Pages 限制，客户端设置的 GitHub 加速前缀对它同样生效。

没有配置 `release_assets` 时包仍放在 Pages 站点里：构建日志会打印站点大小，超过 800 MB 时给出警告（`::warning::`）。第三方用本模板建源时，插件较多或较大也应配置 `release_assets`（工作流需要 `contents: write` 权限），或改用模式 B / C。

---

## 四、向官方插件源投稿

1. Fork 本仓库并在 `plugins/` 下新增 `<your-plugin-id>.json`；
2. 提交 Pull Request，`validate-pr.yml` 将按 `manifest.platforms` 为每个平台构建/下载插件包，校验 `manifest.json`、菜单命名规范与入口文件；
3. 审核合并后自动发布至官方插件商店。
