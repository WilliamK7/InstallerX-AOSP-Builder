# InstallerX AOSP Builder

轻量级、非 Fork 的个人自动构建仓库：追踪上游 [wxxsfxyzm/InstallerX-Revived](https://github.com/wxxsfxyzm/InstallerX-Revived) 的最新 GitHub Releases（包含 `Preview` 预发布与 `Stable` 正式版），将其编译为 AOSP 系统安装器包名（`com.android.packageinstaller`）的独立 APK，并自动推送到个人 Telegram 私聊。

仓库内**不包含任何上游应用源码**，每次构建直接检出上游精确提交 SHA，彻底消除源码分叉与合并冲突。

## 工作机制

1. **自动轮询检测（`detect` Job，只读）**：每 30 分钟（`17,47 * * * *`，对冲 GitHub Actions 定时队列延迟与偶发丢槽）对比上游按 `published_at` 排序的最新已发布 Release 与仓库 `state.json`。无更新时直接结束，不拉取上游源码、不启动 JDK/Gradle。
2. **定时保活（`keepalive` Job）**：若上游连续 35 天未发布新版本，自动更新一次 `state.json` 中的 `lastCheckedAt`，防止公开仓库因 60 天无提交导致 GitHub Actions 自动停用定时工作流。
3. **权限隔离编译（`build` Job，仅读权限、零 Bot 凭据）**：
   - 按固定 40 位提交 SHA 检出上游源码（拒绝同名分支遮蔽与标签漂移）。
   - 自动跟随上游 Flavor（预发布构建 `Preview`，正式版构建 `Stable`）。
   - `versionCode` 设为 `1000000000 + 上游提交数`（严格单调递增），保留上游真实 `versionName`。
   - 自动检查 Android SDK / Build Tools 并在缺失时补装；使用自动临时 debug 签名（无需配置 `SIGNING_*` Secrets）。
4. **独立校验与投递（`deliver` Job，不执行任何上游代码）**：
   - 仅按本次运行可信上下文（`github.run_id`）下载中转 Artifact；在校验失败或投递成功后立即调 API 删除（若下载或网络发送发生临时故障则保留最多 1 天，便于直接重跑失败 Job）。
   - 同时运行 `aapt2 dump badging` 与 `apksigner verify`，强制校验包名、版本号、`versionName` 合法性与 APK 签名完整性，并在发送前再次核对最新 `state.json` 防止重跑产生重复或降级投递。
   - 推送 `InstallerX-AOSP-<tag>.apk`（附版本信息与同 ID Release 更新日志摘要）到配置的 Telegram 私聊。
   - 推送成功后通过 GitHub Contents API（含瞬时故障与冲突重试）原子写入 `state.json`；多阶段故障按 `(tag, sha, stage)` 列表持久去重告警，持续故障超过 35 天也会自动写入保活心跳。

## 首次配置

在仓库 **Settings → Secrets and variables → Actions** 中仅需添加两个 Secrets：

| Secret | 说明 |
| --- | --- |
| `BOT_TOKEN` | 你的 Telegram Bot Token（需先与 Bot 私聊发送 `/start`） |
| `CHAT_ID` | 你的个人正整数 Chat ID（拒绝群组或频道 ID） |

无需配置任何签名密钥 Secrets。

## 手动触发

打开 **Actions → Build AOSP InstallerX APK → Run workflow**：

- `ref`：留空则追踪上游最新 Release；也可填入指定上游 tag（如 `26.12.4c51e23` 或 `26.09`，仅支持 `26.09` 及之后采用 `getGitCommitCount()` 的版本）。
- `force`：勾选后允许强制重新构建已投递过的版本或跳过单调递增保护。

## 使用须知

- 本构建采用 GitHub Runner 临时生成的 debug 签名，每次构建签名证书不同，依赖手机端常驻 CorePatch 覆盖安装已通过模块系统化的 `com.android.packageinstaller`。
- 建议手机本地保留一份已验证可用的上一版 APK 与 InstallerX 配置备份，以防 ROM/框架更新后临时需要回退。
- 本地运行单元测试：`python -m unittest discover -s tests -v`
