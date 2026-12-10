# EasyTier with Extension 官方插件源

## 如何使用

- **官方订阅地址**（客户端内置，无需手动添加）：
  ```text
  https://0511150.github.io/Easytier_Extension_v2_Registry/registry.json
  ```
- **添加第三方源**：客户端 **插件中心 → ⚙ 来源管理 → + 添加来源**，粘贴 `registry.json` 地址。
- **3 分钟自建插件源**：
  1. 点击右上角 **Use this template** 创建公开仓库。
  2. 在 `Settings → Pages` 将 `Source` 设为 **GitHub Actions**。
  3. 修改 `registry.config.json` 与 `plugins/*.json`，推送 `main` 即自动发布。

## 功能

- **零服务器全自动构建**：GitHub Actions 按六平台（`win/linux/osx` × `x64/arm64`）发布插件并托管到 Release，Pages 仅保留 `registry.json` 与 `index.html`（schema v3）。
- **随包原生依赖**：自动为 macOS/Linux 插件打包 FFmpeg、剪贴板工具与 X11 客户端库，用户安装即用。
- **历史版本与校验**：自动校验 `manifest.json` 与 SHA256，保留最近 10 个历史版本供客户端一键回退。
