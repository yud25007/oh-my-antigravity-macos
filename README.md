# oh-my-antigravity · macOS

[![verify](https://github.com/yud25007/oh-my-antigravity-macos/actions/workflows/verify.yml/badge.svg)](../../actions/workflows/verify.yml)
![macOS](https://img.shields.io/badge/macOS-13%2B-lightgrey)
![python](https://img.shields.io/badge/python-3.10%2B-blue)
![license](https://img.shields.io/badge/license-MIT-green)

**Antigravity 桌面端 + Antigravity CLI（`agy`）的 macOS 启动助手** —— 解决 Google 账号服务条款归属地为「中国」时，
登录后被整页资格页拦截的问题：

```
Sorry, this account is ineligible to use Antigravity, because it is not
currently available in your location.
```

**零改包**：不动 `Antigravity.app`、不改 `app.asar`、不污染系统证书库；
靠「本地 CONNECT 网关 + 本地私有 CA + 资格页 JSON 改写 + 环境变量注入」，
官方客户端自动更新也不失效。

> 上游对照：[`zc-zhangchen/oh-my-antigravity`](https://github.com/zc-zhangchen/oh-my-antigravity)（Windows 单文件 `AgyLauncher.exe`，Go，零第三方依赖）。
> 本仓库是它的 **macOS 移植 + CLI 支持**，方案与实测细节见 [`MACOS-ADAPTATION.md`](MACOS-ADAPTATION.md)。

---

## English TL;DR

`agy` (the Antigravity CLI) and `language_server` (the desktop backend) share the same protocol surface:
same host (`daily-cloudcode-pa.googleapis.com`), same RPCs (`loadCodeAssist` / `onboardUser` /
`fetchAvailableModels` / `ineligibleTiers`), and **both binaries contain `AGY_LLM_GATEWAY_PROXY_URL` /
`AGY_CA_CERT` / `AGY_LLM_GATEWAY_CA_CERT` / `AGY_PROXY_STRICT_SSL` / `USE_AICODE`**.
So the Windows launcher's injection mechanism ports to the CLI unchanged — one local gateway serves both.

```bash
./install.sh                    # symlink + ~/.zshrc autostart + keychain trust
# open a new terminal, then:
agy models && agy usage && agy -p "hello"
agylauncher launch-app --force  # or launch the desktop app through the gateway
```

Verified on macOS 27.0.1 / arm64 with Antigravity 2.40.0: `verify.sh --app` → **10/10 PASS**.

---

## 30 秒上手

```bash
git clone <this repo> && cd oh-my-antigravity-macos
./install.sh            # ① 软链 agylauncher ② CA 进钥匙串 ③ 写 ~/.zshrc 自启块
```

然后**新开一个终端窗口**：

```bash
agy                     # 交互 TUI
agy models              # 模型列表
agy usage               # 配额
agy -p "你的问题"        # 单次问答
```

自启块的逻辑：`nc -z` 探 50100 → 没人监听就 `nohup … serve` 自启（轮询等就绪）→
`eval "$(… env)"` 注入 `AGY_LLM_GATEWAY_PROXY_URL` / `AGY_CA_CERT` / `NO_PROXY` / `USE_AICODE`。

### 不改 shell 的三种用法

```bash
agylauncher wrap -- agy models          # 包一层跑（自动起/复用网关）
agylauncher launch-app --force          # 拉起 Antigravity.app（自动退旧实例）
agylauncher serve &                     # 自己常驻，再 eval "$(agylauncher env)"
agylauncher stop                        # 停掉常驻网关
```

### 辅助命令

```bash
agylauncher doctor                      # 环境画像 + 注入后跑一次 agy models
agylauncher trust                       # 本地 CA 装进登录钥匙串（curl/git 也信任）
agylauncher shell-init                  # 只打印自启块（不写入）
curl -s localhost:50100/__agy/health    # 探活：pid/uptime/connects/rewrites/ca
./verify.sh --app                       # 全量验证看板（10/10 PASS）
./verify.sh --cli-only                  # 只验 CLI
python3 pty_probe.py --wait 45 --send "@4" --send "说一个字@30" --plain -- agy
```

---

## 实测结论（macOS 27.0.1 / arm64 / Antigravity 2.40.0）

| 场景 | 无网关 | 有网关 |
| :--- | :--- | :--- |
| `agy models` | 🔴 `Eligibility check failed` | 🟢 20 个模型 |
| `agy usage` | 🔴 同上 | 🟢 配额 4 行 |
| `agy -p "…"` | 🔴 同上 | 🟢 `status: SUCCESS`、`step_update state: DONE` |
| `Antigravity.app` | 🟡 资格页拦截 | 🟢 `language_server` 连入网关，正常对话 |
| 交互 TUI | 🟡 顶部 `⚠ Eligibility Check` | 🟢 无警告，spinner/颜色/边框/CJK 正常 |

三条关键证据：

1. `strings agy` 命中 `AGY_LLM_GATEWAY_PROXY_URL` / `AGY_CA_CERT` / `USE_AICODE` → **CLI 原生支持**；
2. 把该变量指向死端口 `127.0.0.1:9`，错误从 eligibility 变成 `timed out` → **决定性证明 CLI 真的读它**；
3. 只给系统代理（`HTTPS_PROXY=:7897`）**不够**，必须本地 CA + MITM + 资格页改写。

终端输出实测 T1–T12（含 80×24 窄终端、非 TTY 重定向、管道 SIGPIPE、`TERM=dumb` / `NO_COLOR` / `LC_ALL=C`）见
[`MACOS-ADAPTATION.md` 附录 B](MACOS-ADAPTATION.md#附录-b终端输出实测agy-cli-在终端能不能正常输出)。

---

## 工作原理

```
agy / Antigravity.app
   │  AGY_LLM_GATEWAY_PROXY_URL=http://127.0.0.1:50100
   ▼
本地网关（127.0.0.1:50100，占用自动 +1）
   ├── host ∈ {daily-cloudcode-pa, cloudcode-pa}(+sandbox) ─▶ MITM
   │       ① 本地根 CA 按 SNI 动态签叶证书，终结 TLS
   │       ② 转发到真端（gzip/deflate 解压）
   │       ③ 命中 :loadCodeAssist / :onboardUser ─▶ 改写 JSON：
   │            · ineligibleTiers 剥离 tierId ∈ {"", free-tier}（空则删键）
   │            · allowedTiers 补 {id: free-tier, name: Antigravity}
   │       ④ 其余（含 SSE 流）原样直通，chunked 分帧
   └── 其它 host（www / play / aicode / …）────────────▶ 透明 CONNECT 隧道
                                                          （上游 = 系统代理 / 手填 / 直连）
```

完整架构映射表（Win32 → macOS 逐文件替换）、5 个实测坑、3 条分发路线、M0–M5 里程碑：
**[`MACOS-ADAPTATION.md`](MACOS-ADAPTATION.md)**。

---

## 仓库结构

```
├── agy_launcher.py       ★ 主程序（serve/wrap/launch-app/env/doctor/trust/shell-init/stop）
├── verify.sh             验证看板（--cli-only / --app）
├── pty_probe.py          伪终端探针（验证 TUI 渲染）
├── install.sh            一键安装
├── uninstall.sh          一键卸载（不动 agy 与客户端）
├── tests/test_core.py    纯逻辑单测（15 项，不需 agy）
├── .github/workflows/    CI（macOS + ubuntu 跑编译/单测/doctor）
├── MACOS-ADAPTATION.md   主方案文档
├── CHANGELOG.md
├── LICENSE               MIT
└── data/                 运行时数据（gitignore）：certs / logs / dump
```

---

## 环境要求

| 项 | 要求 |
| :--- | :--- |
| 系统 | macOS 13+（本机验证 27.0.1 / arm64；Intel 未测） |
| Python | 3.10+（本机 3.15） |
| 依赖 | 标准库 + `cryptography`（仅签证书；装不上可用 `--relaxed-cert` 兜底） |
| Antigravity | `Antigravity.app`（桌面端）与/或 `agy`（CLI，`agy install` 装到 `~/.local/bin`） |
| 网络 | 能访问 Google 账号服务（系统代理 / TUN / 直连均可） |

数据目录默认 `~/Library/Application Support/AgyLauncher`；
**同级存在 `data/` 目录即自动切便携模式**（对齐上游 `%APPDATA%` + `./data` 的双模式设计）。

---

## 排障

| 症状 | 处理 |
| :--- | :--- |
| 进入主界面但 403 / 拉不到模型 | 账号云端未赋权，本地改写替代不了服务端；换账号或合规 GCP 项目 |
| 本地证书握手失败 | `agylauncher --relaxed-cert wrap -- agy models` 试一次；或 `agylauncher trust` |
| 50100 被占 | 自动 +1，实际端口在日志与 `health` 里 |
| 桌面端没生效 | 客户端有单实例保护：`agylauncher launch-app --force` |
| 新终端 `agy` 仍报资格 | 确认 `~/.zshrc` 里有自启块；`agylauncher shell-init --install` 重装 |
| 想全机器信任本地 CA | `agylauncher trust`（写登录钥匙串，`curl`/`git`/`python` 都受益） |

---

## 致谢与许可

- 上游：[`zc-zhangchen/oh-my-antigravity`](https://github.com/zc-zhangchen/oh-my-antigravity)
  —— 常量、RPC 名与改写规则来自其 `internal/vault` 加密字符串表与 `internal/rewrite`。
- 许可：[MIT](LICENSE)（上游未声明 LICENSE，本仓库对自己新增的 macOS 部分采用 MIT）。