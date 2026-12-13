# Changelog

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循 SemVer。

## [0.1.0] — 2026-12-13

### 首个可用版本：oh-my-antigravity 的 macOS 适配 + Antigravity CLI 支持

上游对照：[`zc-zhangchen/oh-my-antigravity`](https://github.com/zc-zhangchen/oh-my-antigravity) v2.2.1（`AgyLauncher.exe`）。

### Added

- **`agy_launcher.py`** —— Windows 版内核的 macOS 等价物（CONNECT 网关 + 本地私有 CA + 资格页改写）：
  - `serve`：常驻网关（端口 50100，占用自动 +1）
  - `wrap -- <cmd>`：注入环境变量后运行任意命令（等价「启动 Antigravity」按钮）
  - `launch-app [--force] [--app]`：拉起 `Antigravity.app` 内层二进制（自动退旧实例）
  - `env`：打印 `export` 片段（单引号包裹，兼容 `Application Support` 空格路径）
  - `doctor`：环境画像 + 注入后跑一次 `agy models`
  - `trust [--keychain]`：把本地根 CA 装进登录钥匙串
  - `shell-init [--install]`：生成/写入 `~/.zshrc` 自启块（探端口 → 自启 → 轮询等就绪 → eval 注入）
  - `stop`：按端口停掉常驻网关
  - `GET /__agy/health`：探活接口（pid / uptime / connects / rewrites / tunnels / errors / ca）
  - 排障开关：`--quiet` `--dump` `--no-rewrite` `--passthrough` `--relaxed-cert`
    `--upstream auto|direct|http://…|socks5://…` `--port` `--data-dir`
- **`verify.sh`** —— 验证看板：基线对照 + `agy models/usage/-p` + 证书检查 + 桌面端检查（`--cli-only` / `--app`）
- **`pty_probe.py`** —— 伪终端探针：设终端尺寸、自动键入、抓 ANSI 渲染，用于验证 TUI 输出
- **`install.sh` / `uninstall.sh`** —— 一键装/卸（软链 + shell-init + trust；卸载不动 `agy` 与客户端）
- **`tests/test_core.py`** —— 纯逻辑单测（不需要 `agy`，CI 可跑）
- **`MACOS-ADAPTATION.md`** —— 主方案文档（454+ 行）：
  架构映射表、CLI 双形态设计、5 个实测坑、3 条分发路线、M0–M5 里程碑、12 条风险、
  附录 A 文件清单 / 附录 B 终端输出实测 T1–T12 / 附录 C 子命令速查
- **CI**：`.github/workflows/verify.yml`（macOS runner 上跑编译 + 单测 + doctor）

### Verified（macOS 27.0.1 / arm64 / Antigravity 2.40.0 / agy CLI）

- `agy` 二进制原生包含 `AGY_LLM_GATEWAY_PROXY_URL`、`AGY_CA_CERT`、`AGY_LLM_GATEWAY_CA_CERT`、
  `AGY_PROXY_STRICT_SSL`、`USE_AICODE` → **Windows 的注入机制原样适用于 CLI**
- 死端口实验（`AGY_LLM_GATEWAY_PROXY_URL=http://127.0.0.1:9`）使错误从 eligibility 变 timeout
  → 决定性证明 CLI 确实读该变量
- 无网关：`Eligibility check failed` → 有网关：`agy models` 20 个模型 / `agy usage` 配额 /
  `agy -p` `status: SUCCESS`
- 桌面端：`language_server` 连入网关，`loadCodeAssist` 改写命中，正常对话
- 客户端自更新 2.34.0 → 2.40.0 后仍生效（零改包、抗升级）
- `verify.sh --app` **10/10 PASS**

### Known issues

- `agy -p` 首次运行需要给足 `--print-timeout`（默认 0 会一直等）
- 资格状态有 CLI 侧缓存，可能掩盖「是否真的走了网关」→ `verify.sh` 用双向断言规避
- 仅 `daily-cloudcode-pa` / `cloudcode-pa`（含 sandbox 变体）走 MITM，其余域名透明隧道