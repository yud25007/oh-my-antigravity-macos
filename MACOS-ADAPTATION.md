# oh-my-antigravity · macOS 适配方案

> 目标：把 [zc-zhangchen/oh-my-antigravity](https://github.com/zc-zhangchen/oh-my-antigravity)（Windows 单文件启动助手 `AgyLauncher.exe`）移植到 macOS，
> 并且**同一套内核同时服务两个客户端**：Antigravity 桌面端（`Antigravity.app`）与 **Antigravity CLI（`agy`）**。
>
> 状态：**方案已落地验证**（本机 macOS 27.0.1 / arm64，2026-12-13）。
> 代码见 [`agy_launcher.py`](agy_launcher.py)，一键验证见 [`verify.sh`](verify.sh)。

---

## 目录

| 章节 | 内容 |
| :--- | :--- |
| [§0 结论速览](#0-结论速览) | 一句话结论 + 现在就能用的命令 |
| [§1 上游项目解剖](#1-上游项目解剖) | 它到底靠什么起作用（含 vault 解密出的真实常量） |
| [§2 本机实测证据](#2-本机实测证据) | 每条结论对应的命令与输出 |
| [§3 架构映射表](#3-架构映射表windows--macos) | Win32 → macOS 逐文件替换方案 |
| [§4 CLI 优先的双形态设计](#4-cli-优先的双形态设计) | 一个网关，两个注入目标 |
| [§5 五个实测坑](#5-实测踩出来的五个坑) | 不看会白写一天的部分 |
| [§6 交付形态与分发](#6-交付形态与分发) | 单文件 / Homebrew / .app 三条路线 |
| [§7 里程碑](#7-里程碑与工时) | M0～M4 |
| [§8 风险与未决问题](#8-风险与未决问题) | |
| 附录 A/B/C | 文件清单 · **终端输出实测（T1–T12）** · PoC 子命令速查 |

---

## 0. 结论速览

**这个项目的移植成本极低，因为它几乎全部工作都在 OS 无关的 Go 标准库里。**

| 层 | 代码占比 | macOS 移植方式 |
| :--- | :--- | :--- |
| `internal/proxy`（CONNECT 网关 + MITM + 分流） | ~45% | **零改动**（纯 `net`/`crypto/tls`） |
| `internal/rewrite`（资格页 JSON 改写） | ~10% | **零改动** |
| `internal/cert`（本地私有根 CA + 按域名签发） | ~13% | **零改动**，只多一个「装进钥匙串」的可选步骤 |
| `internal/vault`（加密字符串库） | ~7% | **零改动** |
| `internal/upstream`（系统代理探测 / 上游隧道） | ~23% | **换掉 1 个函数**：`WinHttpGetIEProxyConfigForCurrentUser` → `scutil --proxy` |
| `internal/launcher`（客户端定位 / 判活 / 拉起） | ~12% | **换掉 3 个函数**：exe 定位 → `.app` 内层二进制；`lockfile` errno32 → `SingletonLock`/`pgrep`；`ShellExecuteW` → `exec` |
| `internal/ui`（Win32 + GDI 窗口 / 托盘 / DPI） | ~30%（约 1450 行） | **唯一需要重写的部分**，三种路线见 §6 |
| `internal/upstream/wsl`（WSL 2 兼容） | ~16% | macOS 无对应物 → 换成容器/远程场景，见 §3.6（可选） |

**CLI 侧的关键结论（这是本方案与普通「Windows→macOS 移植」最大的差别）：**
`agy` 与桌面端 `language_server` **共用同一套协议面**——同一个 `daily-cloudcode-pa.googleapis.com`、
同一批 RPC（`loadCodeAssist` / `onboardUser` / `fetchAvailableModels` / `ineligibleTiers` / `currentTier` / `cloudaicompanionProject`），
**并且二进制里确实存在 `AGY_LLM_GATEWAY_PROXY_URL` / `AGY_CA_CERT` / `AGY_LLM_GATEWAY_CA_CERT` / `AGY_PROXY_STRICT_SSL` / `USE_AICODE` 这些字符串**。
所以 Windows 版那套「注入两个环境变量」的机制**原封不动适用于 CLI**，不需要为 CLI 另写一套。

**现在就能用的三条命令：**

```bash
# ① 自检（环境画像 + 注入后跑一次 agy models）
python3 agy_launcher.py doctor

# ② 用网关拉起桌面端（等价 Windows 的“启动 Antigravity”按钮）
python3 agy_launcher.py launch-app --force

# ③ 用网关跑 CLI 单次对话
python3 agy_launcher.py wrap -- agy -p "你的问题"

# ④ 全量验证看板
./verify.sh --app
```

---

## 1. 上游项目解剖

### 1.1 仓库事实

| 项 | 值 |
| :--- | :--- |
| 仓库 | `zc-zhangchen/oh-my-antigravity`（Go，**零第三方依赖**，仅标准库 + Win32 syscall） |
| 发布物 | `AgyLauncher.exe`（单文件，v2.2.1 = 6,627,328 B，带 SHA-256） |
| 最新 tag | `v2.2.1`（v2.1 → v2.2 WSL2 兼容 → v2.2.1 WSL 边界场景） |
| 解决的问题 | 账号服务条款归属地为「中国」时，登录后被整页资格页拦截：`Sorry, this account is ineligible to use Antigravity` |
| 手法 | **不改包**：不动 `Antigravity.exe`、`app.asar`、系统根证书库；靠**环境变量 + 本地转发通道 + 本地私有 CA** |
| 抗升级 | 官方客户端自动更新不失效（因为没改客户端） |

### 1.2 它到底怎么起作用（源码级）

`tools/audit_binary.py` 的 `FORBIDDEN` 列表暴露了所有被 `internal/vault` 加密的常量；
本地解密 `internal/vault/vault.go` 后得到全表：

| 常量 | 实际值 | 作用 |
| :--- | :--- | :--- |
| `KHostPrimary` | `daily-cloudcode-pa.googleapis.com` | **MITM 主域名** |
| `KHostFallback` | `cloudcode-pa.googleapis.com` | MITM 备域名 |
| `KRpcLoad` / `KRpcOnboard` / `KRpcModels` / `KRpcUserInfo` / `KRpcStream` | `loadCodeAssist` / `onboardUser` / `fetchAvailableModels` / `fetchUserInfo` / `streamGenerateContent` | 路由分类（`rewrite.ClassifyRoute`） |
| `KKeyCurrentTier` / `KKeyAllowed` / `KKeyIneligible` | `currentTier` / `allowedTiers` / `ineligibleTiers` | 改写的三个字段 |
| `KValFreeTier` / `KValBrandName` | `free-tier` / `Antigravity` | 注入 `allowedTiers` 用 |
| `KEnvProxy` | **`AGY_LLM_GATEWAY_PROXY_URL`** | 注入给客户端的网关地址 |
| `KEnvCA` | **`AGY_CA_CERT`** | 注入给客户端的本地根 CA 路径 |
| `KEnvStrictSSL` / `KEnvNoAICode` / `KEnvNoProxy` | `AGY_PROXY_STRICT_SSL` / `USE_AICODE` / `NO_PROXY` | 宽松证书模式 / 兼容通道 / 免代理域 |
| `KClientDirName` / `KClientExeName` / `KClientLockName` | `Antigravity` / `Antigravity.exe` / `lockfile` | 客户端定位与判活 |
| `KEnvWSLDistro` / `KWSLStateFile` | `ANTIGRAVITY_WSL_DISTRO` / `wsl_state.json` | WSL 兼容 |

**内核链路（`internal/proxy/proxy.go`）：**

```
客户端 ──HTTP CONNECT──▶ 本地网关 127.0.0.1:50100（端口占用自动 +1）
                            │
        ┌───────────────────┴────────────────────┐
        │ host ∈ {daily-cloudcode-pa,            │ 其它 host（www / play /
        │         cloudcode-pa}                  │ aicode / googleusercontent…）
        ▼                                        ▼
   ① MITM：用本地根 CA 签的叶证书终结 TLS      纯 CONNECT 隧道（按系统代理/手填上游出站）
        │
        ▼
   ② 内层 HTTP/1.1 转发到真端（gzip/deflate 解压）
        │
        ├─ path 命中 :loadCodeAssist / :onboardUser ─▶ ③ 改写 JSON：
        │     · ineligibleTiers 中 tierId ∈ {"", free-tier} 的项剥离（空则整键删除）
        │     · allowedTiers 补 {id: free-tier, name: Antigravity, isDefault: …}
        │     · 重算 Content-Length，丢掉 Content-Encoding
        │
        └─ 其它（含 :streamGenerateContent / alt=sse）─▶ 原样流式回写
```

**注入给子进程的环境（`internal/launcher.buildChildEnv`）：**

| 变量 | 值 | 何时 |
| :--- | :--- | :--- |
| `AGY_LLM_GATEWAY_PROXY_URL` | `http://127.0.0.1:<port>` | 总是 |
| `NO_PROXY` | `localhost,127.0.0.1,::1` | 总是 |
| `USE_AICODE` | `0` | 兼容通道开启时（默认开） |
| `AGY_CA_CERT` | `<dataDir>/certs/ca.crt` | 严格证书模式 |
| `AGY_PROXY_STRICT_SSL` | `false` | 宽松证书模式（与上一行互斥） |
| `WSLENV` | 合并透传（`/u`、`/pu`） | WSL 兼容模式（macOS 无对应） |

### 1.3 本机上的对应物

| Windows | 本机 macOS 实测 |
| :--- | :--- |
| `Antigravity.exe` | `/Applications/Antigravity.app/Contents/MacOS/Antigravity`（Electron，`com.google.antigravity`，v2.34.0，`LSMinimumSystemVersion=13.0`） |
| `%APPDATA%\Antigravity\lockfile`（errno 32 判活） | `~/Library/Application Support/Antigravity/SingletonLock`（软链 `主机名-pid`）+ `pgrep` |
| 后台语言服务 | `/Applications/Antigravity.app/Contents/Resources/bin/language_server`（196 MB，`--cloud_code_endpoint https://daily-cloudcode-pa.googleapis.com`） |
| — | **`~/.local/bin/agy`（275 MB，Antigravity CLI）** ← 本方案的第二目标 |
| CLI 配置 | `~/.gemini/antigravity-cli/{settings.json,conversations,cache,hooks.json,brain}` |
| `%APPDATA%\AgyLauncher` | `~/Library/Application Support/AgyLauncher` |

---

## 2. 本机实测证据

环境：macOS 27.0.1（26A434）/ arm64 / Homebrew Python 3.15.2 / 系统代理 `127.0.0.1:7897`（Clash 系）。

| # | 实验 | 结果 | 说明 |
| :-: | :--- | :--- | :--- |
| E1 | `strings agy \| grep AGY_` | 命中 `AGY_LLM_GATEWAY_PROXY_URL`、`AGY_CA_CERT`、`AGY_LLM_GATEWAY_CA_CERT`、`AGY_PROXY_STRICT_SSL`、`ca_cert.go`、`HTTPS_PROXY`、`NODE_EXTRA_CA_CERTS`、`SSL_CERT_FILE` | **CLI 原生支持 Windows 那套变量** |
| E2 | `strings language_server \| grep …` | 同样命中 `AGY_LLM_GATEWAY_*`、`USE_AICODE`、`daily-cloudcode-pa.sandbox.googleapis.com` | 桌面端与 CLI 共用协议面 |
| E3 | `agy models`（无任何注入） | `Error: Eligibility check failed: … not eligible … in your location` | **问题在 macOS 上原样复现** |
| E4 | `HTTPS_PROXY=http://127.0.0.1:7897 agy models` | 仍然 eligibility 失败 | 光有代理不够，**必须 MITM + 改写** |
| E5 | `AGY_LLM_GATEWAY_PROXY_URL=http://127.0.0.1:9 agy models` | 错误从 eligibility 变成 `timed out waiting for available models` | **决定性证据：CLI 真的读这个变量** |
| E6 | `USE_AICODE=0 agy models`（无网关） | 仍失败 | 该变量不是解锁主因 |
| E7 | PoC 网关 + `agy models` | **rc=0，20 个模型** | 解锁成功 |
| E8 | PoC 网关 + `agy usage` | **rc=0**，配额 4 行 | 成功 |
| E9 | PoC 网关 + `agy -p "…"` `--output-format stream-json` | `status: SUCCESS`、`num_turns: 1`、`usage{in:13730,out:30}`、`step_update state: DONE` | 对话整轮闭环（**需 chunked 分帧**，见 §5.2） |
| E10 | PoC 网关 `launch-app` 拉起 `.app` | 客户端 + `language_server` 均连入网关，`loadCodeAssist` 改写命中；截图显示正常对话（Gemini 4 Neon） | **桌面端同样生效** |
| E11 | 网关日志 | 除两个 cloudcode 域名走 MITM，`www` / `play` / `aicode` / `lh3.googleusercontent` 全走透明隧道 | 与 Windows 分流策略一致 |
| E12 | 会话期间客户端自更新 **2.34.0 → 2.40.0**，更新后重新由网关拉起 | 仍全部命中（`loadCodeAssist` 改写✓） | 上游宣传的「零改包、抗升级」在 macOS 同样成立 |

---

## 3. 架构映射表（Windows → macOS）

### 3.1 `internal/upstream/upstream.go` —— 系统代理探测

| Windows 实现 | macOS 替换 |
| :--- | :--- |
| `syscall.NewLazyDLL("winhttp.dll")` → `WinHttpGetIEProxyConfigForCurrentUser` | **`exec.Command("scutil", "--proxy")` + 解析**（保持零 cgo、零依赖） |
| `utf16PtrToString` / `GlobalFree` | 删除（不再需要） |
| `parseProxySpec`（`https=…;http=…;<bypass>`） | 复用；`scutil` 输出是 `HTTPEnable/HTTPPort/HTTPProxy/SOCKSEnable/SOCKSProxy/ExceptionsList` 键值对 |

```go
// macOS：读系统代理（HTTP/HTTPS/SOCKS 三态），失败返回 nil → 直连
func ReadSystemProxy() *url.URL {
    out, err := exec.Command("scutil", "--proxy").Output()   // ~1ms，纯 ASCII 键名
    // HTTPSEnable==1 → http://HTTPProxy:HTTPSPort
    // 否则 HTTPEnable==1 → http://HTTPProxy:HTTPPort
    // 否则 SOCKSEnable==1 → socks5://SOCKSProxy:SOCKSPort
    // 都无 → nil（直连）
}
```

可选增强（不破坏零依赖）：`SCDynamicStore` 变更监听需要 cgo，先用 **10s 轮询 + 端口变更重探**即可，行为等价 Windows 的「Clash 中途改端口」。

> 实测：本机 `scutil --proxy` 返回 `HTTPSEnable:1 / HTTPSPort:7897 / SOCKSEnable:1 / SOCKSPort:7897`，
> 与 `HTTPS_PROXY` 环境变量冲突时**环境变量优先**（对齐 Windows 版行为）。

### 3.2 `internal/launcher/launcher.go` —— 定位 / 判活 / 拉起

| 函数 | Windows | macOS |
| :--- | :--- | :--- |
| `DetectClientExe` | `%LOCALAPPDATA%\Programs\Antigravity\Antigravity.exe`、`%ProgramFiles%`、`%ProgramFiles(x86)%` | ① 用户保存路径 ② `/Applications/Antigravity.app/Contents/MacOS/Antigravity` ③ `~/Applications/…` ④ `mdfind "kMDItemCFBundleIdentifier == 'com.google.antigravity'"` |
| `IsClientRunning` | `%APPDATA%\Antigravity\lockfile` 打开报 `errno 32`（共享冲突） | `~/Library/Application Support/Antigravity/SingletonLock` → `readlink` 取尾部 pid → `kill -0`；兜底 `pgrep -f Antigravity.app/Contents/MacOS/Antigravity` |
| `Launch` | `exec.Command(exe)` + `ShellExecuteW` 打开 | **`exec.Command(innerBinary)`，必须直接 exec 内层 Mach-O** |
| `buildChildEnv` | 同上表 | **零改动**（`WSLENV` 分支在 macOS 直接不触发） |

> ★ **最大的坑**：`open -a Antigravity` 经 LaunchServices 启动，**环境变量基本丢失**。
> 必须 `exec` `Contents/MacOS/Antigravity` 才能把 `AGY_LLM_GATEWAY_PROXY_URL` 带进去（E10 已验证）。
> 副作用：直接 exec 不经过 LaunchServices 激活，Dock/前台激活需自行 `NSApp activate`（Electron 自带）或用
> `open -a Antigravity --args` 只做「激活已有窗口」的兜底。

### 3.3 `internal/cert/cert.go` —— 证书信任（三级）

| 级别 | 手段 | 覆盖范围 | 何时用 |
| :-: | :--- | :--- | :--- |
| L1（默认，零污染） | 注入 `AGY_CA_CERT=<dataDir>/certs/ca.crt` | 只覆盖**读这个变量的进程**（CLI、`language_server`） | 默认；对齐项目「不污染系统证书库」philosophy |
| L2 | `security add-trusted-cert -d -r trustRoot -k ~/Library/Keychains/login.keychain-db ca.crt` | 登录钥匙串内所有进程（`curl`、`python`、`git`…） | 用户想让全机器都信任时 |
| L3 | `NODE_EXTRA_CA_CERTS` / `SSL_CERT_FILE` / `SSL_CERT_DIR` | Electron 主进程、Node 侧、Go `crypto/x509` 兜底 | L1 握手失败时自动补 |
| 兜底 | `AGY_PROXY_STRICT_SSL=false` | 跳过校验 | 界面上的「宽松证书模式」 |

证书生成逻辑（RSA-2048 根 CA / 10 年、按 SNI 动态签叶证书 / 2 年、30 天内到期自动重签）**原样复用**。

### 3.4 `internal/config/config.go` —— 目录

| Windows | macOS |
| :--- | :--- |
| `%APPDATA%\AgyLauncher` | `~/Library/Application Support/AgyLauncher`（`{certs,logs,settings.json}`） |
| 便携模式：exe 同级 `data\` | **同机制保留**：二进制同级存在 `data/` 目录即切便携模式（Go 代码零改动，只是判目录） |
| 日志 `%APPDATA%\AgyLauncher\logs\run.log` | `~/Library/Application Support/AgyLauncher/logs/run.log` |

### 3.5 `internal/ui` —— 唯一的重写区（三种路线）

| 路线 | 做法 | 优点 | 代价 | 建议 |
| :-: | :--- | :--- | :--- | :--- |
| **A. CLI + launchd（推荐首发）** | 砍掉窗口，`agylauncher serve` 常驻 + `LaunchAgent` plist 自启 + `doctor/status/logs` 子命令 | 与 CLI 场景天然契合；**零 cgo**，仍单文件；1～2 天 | 无 GUI 状态面板 | ✅ **M2** |
| **B. 菜单栏 App（Swift 外壳 + Go 内核）** | Go 侧起本地 HTTP/Unix-socket 状态接口；Swift 用 `NSStatusItem`+`NSMenu` 画托盘菜单，`LSUIElement=1` | 原生观感、可签名公证、代码量最小（~300 行 Swift） | 引入 Xcode/Swift 工具链，两个产物 | ✅ **M3** |
| **C. 纯 Go + cgo/AppKit** | 在 Go 里 `#cgo LDFLAGS -framework AppKit -framework Cocoa` 自己画窗口/托盘/DPI | 单语言单产物 | 丢掉「零第三方依赖」的纯度，~600～900 行 ObjC 桥；DPI/托盘细节多 | ⚠️ 备选 |

> 说明：Windows 版 1450 行 UI 里，**Per-Monitor V2 DPI** 与 **双缓冲 GDI** 在 macOS 直接消失
>（AppKit/Core Animation 自带 Retina 与合成），真正要移植的只有**托盘状态胶囊**和**流程日志面板**两件事，
> 而它们正好就是路线 A/B 的全部内容。

### 3.6 WSL 兼容（`internal/upstream/wsl.go`，257 行）→ macOS 等价

macOS 没有 WSL，但「客户端跑在另一个网络命名空间里」这个需求真实存在：

| Windows 场景 | macOS 等价 | 适配动作 |
| :--- | :--- | :--- |
| Antigravity 切 WSL 后端 | **Docker / OrbStack / Colima 里跑 `agy`** | 网关额外监听 `0.0.0.0`（或指定网卡），容器内用 `host.docker.internal:50100`；证书路径从 `/mnt/c/...` 换成 `/host/...` 绑定挂载路径 |
| `.wslconfig networkingMode=mirrored` | **OrbStack 默认共享宿主回环** | 探测到宿主回环可达即复用 `127.0.0.1`，逻辑与 `IsWSLMirroredMode` 同构 |
| `WSLENV` 变量透传 | `docker run -e` / `--env-file` | 新增 `agylauncher env --format docker` 输出 `KEY=VALUE` 列表 |
| `/proc/net/route` 探网关 | `route -n get default` | 同构替换（冷启动兜底） |

**建议**：`wsl.go` 改名 `remote.go`，把「探测虚拟网卡 / 探网关 / 双监听 / 变量透传」抽成接口，
Windows 保留 `wslImpl`，macOS 提供 `containerImpl`（默认关闭）。**M4 再做，不阻塞主线。**

---

## 4. CLI 优先的双形态设计

这是本方案相对「照搬 Windows 版」的核心增量：**一个网关进程，两个注入目标，一份配置。**

```
                    ┌──────────────────────────────────────┐
                    │  agylauncher serve（launchd 常驻）    │
                    │  127.0.0.1:50100  CONNECT + MITM     │
                    │  本地根 CA · 资格页改写 · 上游隧道     │
                    └───────────┬──────────────┬───────────┘
                                │              │
              AGY_LLM_GATEWAY_PROXY_URL   AGY_LLM_GATEWAY_PROXY_URL
              AGY_CA_CERT                AGY_CA_CERT
                                │              │
                     ┌──────────▼───┐   ┌──────▼─────────────────┐
                     │  agy（CLI）  │   │ Antigravity.app         │
                     │  models/usage│   │  └ language_server      │
                     │  -p / acp    │   │  └ Electron 渲染层       │
                     └──────────────┘   └────────────────────────┘
```

### 4.1 注入矩阵

| 目标 | 触发方式 | 必需变量 | 备注 |
| :--- | :--- | :--- | :--- |
| `agy`（任意子命令） | `agylauncher wrap -- agy <args>` | `AGY_LLM_GATEWAY_PROXY_URL` + `AGY_CA_CERT` + `NO_PROXY` | 也可 `eval "$(agylauncher env)"` 后直接跑 `agy` |
| `agy`（长期） | shell rc 里 `eval "$(agylauncher env)"` + 常驻网关 | 同上 | **CLI 用户最优解**：网关常驻，CLI 零摩擦 |
| `Antigravity.app` | `agylauncher launch-app [--force]` | 同上（+ 可选 `NODE_EXTRA_CA_CERTS`） | 必须先退出旧实例（单实例保护） |
| 容器内 `agy` | `agylauncher env --format docker` | 同上，地址换 `host.docker.internal` | M4 |

### 4.2 为什么 CLI 值得优先
- CLI（`agy`）在 macOS 上**独立可用**（`~/.local/bin/agy`，275 MB，含 `login/models/usage/mcp/plugin/acp/remote-control` 全套），
  不依赖桌面端；
- CLI 的失败面**更小更好测**（纯 stdout + `--log-file`），适合做回归验证（`verify.sh` 就是照这个设计的）；
- 桌面端与 CLI 共享 `~/.gemini/antigravity-cli` 与 `~/Library/Application Support/Antigravity`，
  **网关只需跑一次，两边同时受益**（E10 实测：桌面端起来后自动复用同一份已解锁状态）。

### 4.3 CLI 专属注意点

| 点 | 处理 |
| :--- | :--- |
| `agy install` 会改 shell profile 的 PATH/alias | 网关的 `env` 子命令**只输出 export**，不写文件；用户自己决定 |
| CLI 配置在 `~/.gemini/antigravity-cli/settings.json` | 不要覆写；`--settings` 传一次性 JSON 即可 |
| `agy --log-file` | 排障首选，`verify.sh` 用它抓 `step_update state` |
| `agy -p` 需要 `--print-timeout` | 默认 `0` 会一直等；验证脚本给 120s |
| 资格状态有缓存 | 首次必须走网关；之后 `agy models` 可能因缓存暂时成功（**别让 verify 误判为“不需要网关”**） |

### 4.4 单网关不变量（macOS 实测后新增）

Windows 版是「一个托盘进程 = 一个网关」；macOS 上如果每个终端都自启网关，会很快裂成
50100/50101/50102 三套不同 CA 的网关。因此：

1. 网关暴露 `GET /__agy/health`（pid / uptime / 计数 / **自己的 CA 路径**）；
2. `wrap` / `launch-app` 先探活，探到就复用并把 `AGY_CA_CERT` 改写成**常驻网关的 CA**；
3. shell 自启块用 `nc -z` + 轮询避免双启。

结果：全机只有一个网关，桌面端与 CLI 共用同一份解锁状态与同一套证书。

---

## 5. 实测踩出来的五个坑

> 这五条是 PoC 阶段真金白银换来的，Go 版照着写可以少踩一半。

### 5.1 `open -a` 吞环境变量 → 必须 exec 内层二进制
`open -a Antigravity` 走 LaunchServices，子进程拿不到 `AGY_LLM_GATEWAY_PROXY_URL`。
**解法**：`exec /Applications/Antigravity.app/Contents/MacOS/Antigravity`（`start_new_session=True` 防止终端关闭连带杀）。

### 5.2 SSE 流不做 chunked 分帧 → CLI 永远「turn in progress」★ 最隐蔽
症状：模型文本已经打出来了（`好`），但 `agy -p` 一直等到超时，`stream-json` 显示
`step_update state: ACTIVE` / `usage` 全 0 / `finished_reason: print_timeout`。
原因：Go 参考实现用 `net/http`，**无 `Content-Length` 时自动转 `Transfer-Encoding: chunked`**；
裸 socket 实现若两个都不发，就成了「关连接分隔」，客户端收不到明确收尾。
**解法**：流式回写时显式补 `Transfer-Encoding: chunked`，每块 `%X\r\n + data + \r\n`，结束发 `0\r\n\r\n`。
加上后立刻变 `state: DONE` / `status: SUCCESS`（E9）。

### 5.3 上游 CONNECT 响应头之后不能丢缓冲字节
用 `makefile()` 逐字节读 CONNECT 响应头，再把 file 对象丢掉 → **紧随其后的 TLS ServerHello 被缓冲区吞掉**，
表现为 `net/http: TLS handshake timeout`。**解法**：`recv(1)` 逐字节读到 `\r\n\r\n`，不走缓冲层。

### 5.4 泵函数别用 `BufferedReader.read(n)`
`read(65536)` 会**一直等到凑满 65536 或 EOF**，双向流直接卡死。**解法**：两端都用 `recv()`。

### 5.5 Python 3.15 的 `BaseHTTPRequestHandler` 签名变了（仅 PoC 相关）
3.15 起 `BaseRequestHandler.__init__(request, client_address, server)`，`rfile/wfile` 由 `setup()` 从 socket 派生；
3.13- 是 `(rfile, wfile, addr, server)`。**Go 版无此问题**，记录以便 PoC 跨版本复用。

> 另有两条环境侧提醒：
> ① **`AGY_CA_CERT` 只对被读它的进程有效**——`curl`/`python`/`git` 不认，需要 L2 钥匙串或 `SSL_CERT_FILE`；
> ② **端口 50100 冲突自动 +1** 的逻辑要保留，但**状态展示要跟着变**（网关实际端口回写 `settings.json`）。

---

## 6. 交付形态与分发

### 路线 1：单文件二进制 + launchd（M2，最先交付）

```bash
# 构建（universal，零第三方依赖）
GOOS=darwin go build -trimpath -ldflags "-s -w" \
  -o dist/AgyLauncher ./cmd/agy-unlocker            # 注意：去掉 -H=windowsgui

# 安装
install -m 755 dist/AgyLauncher /usr/local/bin/agylauncher
agylauncher install-agent          # 写 ~/Library/LaunchAgents/com.agy.launcher.plist
agylauncher doctor
```

`LaunchAgent` 要点：`Label=com.agy.launcher`、`RunAtLoad=true`、`KeepAlive=true`、
`StandardOutPath/StandardErrorPath` 指向 `logs/run.log`、`ProcessType=interactive`。

### 路线 2：Homebrew Tap（M3，CLI 用户首选）

```ruby
class AgyLauncher < Formula
  desc "Antigravity launcher / eligibility unlocker for macOS (desktop + agy CLI)"
  on_arm    { url ".../AgyLauncher-darwin-arm64.tar.gz"; sha256 "..." }
  on_intel  { url ".../AgyLauncher-darwin-amd64.tar.gz"; sha256 "..." }
  def install
    bin.install "AgyLauncher" => "agylauncher"
  end
  service do
    run [opt_bin/"agylauncher", "serve"]
    keep_alive true
    log_path var/"log/agylauncher.log"
  end
end
```
> 复用上游习惯：Release 里同时给 **文件名 / 大小 / SHA-256**（v2.2.1 的 body 就是这个格式），formula 直接对齐。

### 路线 3：`AgyLauncher.app` 菜单栏应用（M4）

- `Contents/MacOS/AgyLauncher`（Go 内核，`LSUIElement=1` 无 Dock 图标）+ `Contents/Resources/status.json`；
- Swift 壳用 `NSStatusItem` 画状态胶囊（🟢/🟡/⚪ 对应 Windows 版的诊断三态），菜单项：
  `启动 Antigravity` / `重启客户端` / `测试连接` / `打开日志` / `退出`；
- **签名 + 公证**：`codesign --deep --force --options runtime --timestamp` + `notarytool staple`，
  否则首次打开被 Gatekeeper 拦（`com.apple.quarantine`）；
- 自更新：直接复用 GitHub Releases + SHA-256 校验（与上游 `app-update.yml` 的 generic provider 风格一致）。

### 三条路线的取舍

| | 单文件 + launchd | Homebrew | .app 菜单栏 |
| :--- | :--- | :--- | :--- |
| 工时 | 1～2 天 | +0.5 天 | +2～3 天 |
| 覆盖 CLI 场景 | ✅ 完整 | ✅ 完整 | ✅ 完整 |
| 覆盖桌面端场景 | ✅ 完整 | ✅ 完整 | ✅ 完整 |
| 「零依赖单文件」纯度 | ✅ 保持 | ✅ 保持 | ⚠️ 双产物 |
| 观感 | 终端 | 终端 | 原生托盘 |

---

## 7. 里程碑与工时

| 里程碑 | 内容 | 产出 | 预估 | 状态 |
| :-: | :--- | :--- | :--- | :-: |
| **M0** | PoC 验证内核链路（Python） | `agy_launcher.py` + `verify.sh`，CLI/桌面端双通（**10/10 PASS**） | — | ✅ **已完成** |
| **M1** | Go 内核移植：`upstream`（scutil）+ `launcher`（.app/SingletonLock/exec）+ `config`（Library 路径）；`proxy/rewrite/cert/vault` 直接复用 | `internal/upstream/darwin.go`、`internal/launcher/darwin.go`、`internal/config/paths.go`；`go test ./...` 全绿；`--self-test` 通过 | 1 天 | ⬜ |
| **M2** | CLI 形态：`serve` / `wrap` / `env` / `doctor` / `trust` / `install-agent` + LaunchAgent；`audit_binary.py` 的 FORBIDDEN 列表补 macOS 常量 | `dist/AgyLauncher`（universal）+ `verify.sh` 转成 `agylauncher selftest` | 1 天 | ⬜ |
| **M3** | 分发：Homebrew tap + Release 资产（含 SHA-256/大小）+ `install.sh`（去 quarantine） | `brew install zc-zhangchen/tap/agylauncher` | 0.5 天 | ⬜ |
| **M4** | 菜单栏 App（Swift 外壳）或纯 Go+cgo 托盘；WSL→容器 remote 抽象 | `AgyLauncher.app`（签名+公证） | 2～3 天 | ⬜ |
| **M5** | 回归矩阵：Apple Silicon / Intel、macOS 13～27、Clash TUN / 镜像 / 直连、无代理、证书宽松模式 | CI（`go test` + `selftest` + `codesign --verify`） | 1 天 | ⬜ |

> 关键路径只有 M1+M2（**2 天**）；M3/M4 可并行。

---

## 8. 风险与未决问题

| # | 风险 / 未决 | 影响 | 处置 |
| :-: | :--- | :--- | :--- |
| R1 | **账号侧 403**（云端未分配档位）——本地改写替代不了服务端赋权 | 解锁后仍可能部分模型不可用 | 与上游 FAQ 一致：换账号或合规 GCP 项目；实测本机 `standard-tier` + `cloudaicompanionProject=aicode-consumers` 可用 |
| R2 | 资格状态**有缓存**，可能掩盖「是否真的走了网关」 | 验证误判 | `verify.sh` 用「无网关基线必须失败 + 有网关必须成功」双向断言 |
| R3 | `daily-cloudcode-pa.**sandbox**.googleapis.com` / `cloudcode-pa.sandbox...` 只在 `language_server` 里出现 | 沙箱账号可能走备域名 | 已加入 MITM 域名集合（PoC 的 `MANAGED_HOSTS`）；Go 版把 `shouldHandleHost` 改成**后缀白名单** |
| R4 | `aicode.googleapis.com` / `jetski-webchannel.googleapis.com` 走透明隧道 | 若将来也要改写，需要扩 MITM 集合 | 先观察；扩集合成本＝加一个域名常量 |
| R5 | Electron 主进程（Chromium）不读 `AGY_CA_CERT` | 渲染层请求可能证书告警 | L2 钥匙串 + `NODE_EXTRA_CA_CERTS` 兜底；实测 `language_server` 侧握手正常（E10） |
| R6 | 直接 exec 内层二进制的**激活/Dock 行为**与 `open` 略有差异 | 观感 | 需要时补 `open -a Antigravity` 做「激活已有窗口」兜底 |
| R7 | 端口 50100 被占 → 自动 +1 | 注入的 URL 会变 | 实际端口回写 `settings.json` 并在状态里展示（Windows 版已如此） |
| R8 | Intel Mac 需要 `darwin/amd64`；`LSMinimumSystemVersion=13.0` | 分发矩阵 | universal binary + CI 双架构自检 |
| R9 | 上游无 LICENSE 文件 | 二次分发 | 提 issue 或 README 标注「作者未声明许可」 |
| R10 | 系统代理为 **SOCKS-only** 时 | 出站 | PoC 已实现 SOCKS5 拨号（`_socks5`）；Go 版复用现成 `dialSOCKS5` |
| R11 | 默认数据目录带空格（`Application Support`） | `eval "$(… env)"` 会被词拆分截断 `AGY_CA_CERT` | `cmd_env` 已用单引号包裹输出；Go 版同理需 `shellescape` |
| R12 | 多终端各起一个网关 → 多套 CA | 证书错配、排障难 | 已由 §4.4 的 health 探活 + 复用解决 |

---

## 附录 A：文件清单

```
oh-my-antigravity-macos/
├── README.md                      # 仓库门面（中文为主 + English TL;DR）
├── MACOS-ADAPTATION.md            # 本方案（主文档）
├── CHANGELOG.md
├── LICENSE                        # MIT
├── install.sh                     # 一键安装（软链 + shell-init + trust）
├── uninstall.sh
├── agy_launcher.py                # ★ 主程序：serve/wrap/launch-app/env/doctor/trust/shell-init/stop
├── verify.sh                      # 验证看板（--cli-only / --app）
├── pty_probe.py                   # 终端探针：抓伪终端渲染输出
├── tests/test_core.py             # 纯逻辑单测（CI 可跑，不需 agy）
├── .github/workflows/verify.yml   # macOS runner 回归
├── .gitignore
└── data/                          # 便携模式数据（gitignore）
    ├── certs/{ca.crt,ca.key,leaf.key,leaf.<host>.crt}
    ├── logs/serve.log
    └── dump/                      # --dump 取证产物
        ├── init-raw.init.json / init-patched.init.json   # 资格响应原文 vs 改写后
        ├── stream-request.req.json                       # 流式请求体
        └── stream-response.resp.json                     # SSE 原样字节
```

## 附录 B：终端输出实测（`agy` CLI 在终端能不能正常输出）

探针：[`pty_probe.py`](pty_probe.py)（`pty.openpty` + `TIOCSWINSZ` 设终端尺寸，`--send "文本@延迟"` 自动键入，`--plain` 剥 ANSI）。

```bash
# 交互 TUI（带网关）：12 秒启动 → 4 秒后回车 → 32 秒后发一句
python3 pty_probe.py --wait 45 --send "@4" --send "说一个字@30" --plain -- agy

# 只看渲染后的纯文本（等价人眼看到的屏幕）
python3 pty_probe.py --cols 80 --rows 24 --wait 40 --plain -- agy
```

| # | 场景 | 命令 | 结果 |
| :-: | :--- | :--- | :--- |
| T1 | 交互 TUI · 无网关 | `agy` | 🟡 TUI 正常渲染，但顶部出 `⚠ Eligibility Check / not eligible … in your location` |
| T2 | 交互 TUI · 带网关 | `eval "$(agylauncher env)"; agy` | 🟢 **无资格警告**；braille spinner（`Generating...`）+ 回复「好」正常输出 |
| T3 | 窄终端 80×24（CJK 宽度） | `--cols 80 --rows 24` | 🟢 边框/对齐正常，无错行，回复正常 |
| T4 | 非 TTY（stdout 重定向） | `agy -p "…" > f` | 🟢 `rc=0`，文件内容就是 `好`（4 B，无转义污染） |
| T5 | 结构化输出 | `agy -p … --output-format json` | 🟢 `{status: SUCCESS, response: "好\n", num_turns: 1, usage:{in:13741,out:15}}` |
| T6 | 管道 + SIGPIPE | `agy models \| head -2` | 🟢 `rc=0`，无 broken pipe 异常 |
| T7 | stdin 已关 | `agy < /dev/null` | 🟢 TUI 不崩，停在输入框 |
| T8 | 终端能力 | 原始字节统计 | 🟢 120×34/10s 内 **182 条 CSI、126 条 SGR 颜色、13 条备用屏/清屏**，启用括号粘贴，box-drawing 正常 |
| T9 | `TERM=dumb` | `TERM=dumb agy models` | 🟢 降级为纯文本列表，不报错 |
| T10 | `NO_COLOR=1` | 同上 | 🟢 正常输出 |
| T11 | `LC_ALL=C LANG=C`（无中文 locale） | `agy models` | 🟢 正常（模型名/提示全 ASCII） |
| T12 | 网关侧取证 | — | 🟢 一轮 TUI 对话 = `[接入] MITM` → `loadCodeAssist 改写✓`×3 → `[流式] streamGenerateContent → 200`

### 结论

**终端使用 `agy` 完全正常**，且分三种形态：

1. **交互 TUI**（推荐日常）：唯一区别是资格警告——走网关后消失；spinner / 颜色 / 边框 / CJK 全部正常；
2. **print 模式**（`-p`，适合脚本）：TTY 与非 TTY 都干净，`--output-format json|stream-json` 可拿结构化结果；
3. **子命令**（`models` / `usage` / `agent` / `mcp`）：纯文本表格，`head` 截断不报错。

> 一个对 Go 移植的提醒：TUI 形态下 CLI 会**自己发 `loadCodeAssist`**，所以网关必须**先于 CLI 启动**
> （常驻 `serve` / LaunchAgent，或 `wrap` / `launch-app` 包一层）；
> 若用户直接裸跑 `agy`，资格警告仍会出现——这也是 macOS 版应该提供
> `agylauncher shell-init`（往 `.zshrc` 里写 `eval` 行）的理由。

---

## 附录 C：PoC 子命令速查

| 命令 | 作用 | 对应 Windows 版 |
| :--- | :--- | :--- |
| `serve` | 前台常驻网关 | 托盘常驻 |
| `stop` | 按端口 `lsof -ti` 杀干净常驻网关 | 托盘「退出程序」 |
| `/__agy/health` | `GET` 探活接口：返回 `{ok, port, pid, uptime_s, connects, rewrites, tunnels, errors, last_init, upstream, ca}` | （Windows 版的状态胶囊数据源） |
| 复用机制 | `wrap` / `launch-app` 先探 health，探到就**复用常驻网关并沿用其 CA**，探不到才自启 | 单实例保护 |
| shell-init | 写 `.zshrc` 自启块（探端口→自启→轮询等就绪→eval 注入），幂等可重装 | 桌面快捷方式 + 托盘常驻 |
| `wrap -- <cmd…>` | 起网关 + 注入 env + 跑子命令 | 「启动 Antigravity」按钮 |
| `launch-app [--force]` | 起网关 + 注入 env + 拉起 `.app`（自动退旧实例） | 「启动 Antigravity」+ 单实例保护 |
| `env` | 打印 `export` 片段 | 手动配 shell |
| `doctor` | 环境画像 + 注入后跑一次 `agy models` | 界面「测试连接」 |
| `trust` | 把本地根 CA 装进登录钥匙串 | （Windows 版靠系统证书库） |
| `--dump` | 落盘到 `data/dump/`：资格响应原文/改写后/流式请求与 SSE 原字节 | 界面「流程日志」的加强版 |
| `--passthrough` / `--no-rewrite` / `--relaxed-cert` / `--quiet` | 排障开关 | 「宽松证书模式」等 |
| `--upstream auto\|direct\|http://…\|socks5://…` | 上游模式 | 「上游模式」三选 |