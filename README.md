# anti · oh-my-antigravity 的 macOS 适配

把 Windows 单文件启动助手 **[oh-my-antigravity](https://github.com/zc-zhangchen/oh-my-antigravity)**（`AgyLauncher.exe`）
搬到 macOS，并让**同一套内核同时服务 Antigravity 桌面端与 Antigravity CLI（`agy`）**。

> 上游解决的问题：Google 账号服务条款归属地为「中国」时，登录后被整页资格页拦截
> —— `Sorry, this account is ineligible to use Antigravity`。
> 手法：**不改客户端**（不动 `app.asar` / 系统根证书库），靠「环境变量 + 本地 CONNECT 转发 + 本地私有 CA + 资格页 JSON 改写」。

---

## 文件

| 文件 | 说明 |
| :--- | :--- |
| **[`MACOS-ADAPTATION.md`](MACOS-ADAPTATION.md)** | ★ 主方案：架构映射表、CLI 双形态设计、五个实测坑、三条分发路线、里程碑 |
| [`poc/agy_macos_gateway.py`](poc/agy_macos_gateway.py) | 已验证的内核等价物（Python，标准库 + `cryptography`）：`serve` / `wrap` / `launch-app` / `env` / `doctor` / `trust` |
| [`poc/verify.sh`](poc/verify.sh) | 一键验证看板（`--cli-only` / `--app`），当前 **10/10 PASS** |
| [`poc/pty_probe.py`](poc/pty_probe.py) | 终端探针：在伪终端里跑 `agy` 并抓取渲染输出（`--send "文本@延迟"` 自动键入、`--plain` 剥 ANSI） |

常用子命令：`shell-init`（装进 `.zshrc`，开终端自启）· `wrap`（包一层跑）· `launch-app`（拉桌面端）·
`serve` / `stop`（常驻/停掉）· `env`（只打印 export）· `doctor`（自检）· `trust`（装钥匙串）。
| `data/` | 便携模式数据：本地根 CA、日志、`--dump` 取证产物 |

---

## 30 秒上手

### 推荐：已装好——新开终端直接跑 `agy`

> ✅ **本机已完成安装**（~/.zshrc 已写入自启块，CA 已进登录钥匙串，并已建
> `~/.local/bin/agylauncher` 软链）。下面只是重装/换机器时的做法。

```bash
cd /Users/dong/Desktop/chat/anti
ln -sf "$PWD/poc/agy_macos_gateway.py" ~/.local/bin/agylauncher      # 可选：全局命令
agylauncher shell-init --install                                     # 写入 ~/.zshrc（幂等）
agylauncher trust                                                    # CA 进钥匙串（可选）
```

然后**新开一个终端窗口**，直接：

```bash
agy models          # 模型列表
agy usage           # 配额
agy                 # 交互 TUI
agy -p "你的问题"    # 单次问答
```

> 自启块做的事：`nc -z` 探 50100 → 没人监听就 `nohup … serve` 自启（并轮询等就绪）
> → `eval "$(… env)"` 注入 `AGY_LLM_GATEWAY_PROXY_URL` / `AGY_CA_CERT` / `NO_PROXY` / `USE_AICODE`。
> 已验证：新开交互式 zsh 里三条命令全通。

**卸掉/重装**：`shell-init --install` 幂等（只替换旧块）；删掉 `~/.zshrc` 里
`# >>> agy-launcher … >>>` 到 `# <<< agy-launcher <<<` 那段即可卸载。

### 单网关约定（wrap / launch-app 会复用常驻网关）

`wrap` 与 `launch-app` 不再各起一个网关：先请求 `GET /__agy/health` 探活，
探到就**直接复用**并沿用它的 CA（日志：`[复用] 已有网关 127.0.0.1:50100（pid=…，资格改写 N 次）`）；
探不到才自启。因此全机只会有一个网关，不会出现 50100/50101 两套 CA 错配。

### 临时用法 A：包一层跑（不改 shell）

```bash
agylauncher wrap -- agy models
agylauncher wrap -- agy -p "你的问题"
```

### 临时用法 B：自己起网关 + eval

```bash
agylauncher serve        # 前台常驻（默认目录 ~/Library/Application Support/AgyLauncher）
agylauncher stop         # 停掉（按端口 lsof 杀）
eval "$(agylauncher env)"
agy models
```

### 拉起桌面端（不是 CLI）

```bash
agylauncher launch-app --force
```

### 其它

```bash
agylauncher doctor       # 自检：环境画像 + 注入后跑一次 agy models
agylauncher trust        # 把本地 CA 装进登录钥匙串（让 curl/git 也信任）
agylauncher shell-init   # 只看自启块内容（不写入）
./poc/verify.sh --app    # 全量验证看板（当前 10/10 PASS）
python3 poc/pty_probe.py --wait 45 --send "@4" --send "说一个字@30" --plain -- agy   # 终端渲染探针
```

> `agylauncher` = `~/.local/bin/agylauncher` → `poc/agy_macos_gateway.py` 的软链（建一次即可）。
> 探活接口：`curl -s http://127.0.0.1:50100/__agy/health` 返回
> `{ok, service, port, pid, uptime_s, connects, rewrites, tunnels, errors, last_init, upstream, ca}`。

### 参数速查

| 参数 | 默认 | 说明 |
| :--- | :--- | :--- |
| `--data-dir` | `~/Library/Application Support/AgyLauncher` | 证书/日志/配置目录；**同级有 `data/` 则自动转便携模式** |
| `--port` | `50100` | 被占自动 +1，实际端口回写日志 |
| `--upstream` | `auto` | `auto`（系统代理→环境变量→直连）/ `direct` / `http://127.0.0.1:7890` / `socks5://…` |
| `--relaxed-cert` | off | 宽松证书模式：改注入 `AGY_PROXY_STRICT_SSL=false` |
| `--quiet` / `--dump` / `--no-rewrite` / `--passthrough` | off | 排障开关（`--dump` 落盘资格响应原文/改写后/SSE 原字节） |

---

## 已验证结论（macOS 27.0.1 / arm64）

| 场景 | 无网关 | 有网关 |
| :--- | :--- | :--- |
| `agy models` | 🔴 `Eligibility check failed` | 🟢 20 个模型 |
| `agy usage` | 🔴 同上 | 🟢 配额 4 行 |
| `agy -p "…"` | 🔴 同上 | 🟢 `status: SUCCESS`、`step_update state: DONE` |
| `Antigravity.app` | 🟡 资格页拦截 | 🟢 `language_server` 连入网关，正常对话 |

**终端输出实测（T1–T12，详见方案附录 B）：** 交互 TUI / print 模式 / 子命令三种形态均正常——
无网关时 TUI 顶部出 `⚠ Eligibility Check`，走网关后消失；182 条 CSI / 126 条 SGR 颜色 / braille spinner /
box-drawing / CJK 全部正常；80×24 窄终端不错行；`> f` 重定向、`| head` 管道、`< /dev/null`、
`TERM=dumb` / `NO_COLOR=1` / `LC_ALL=C` 均不报错。

关键机制（E1～E11 详见方案 §2）：

1. `agy` 二进制里确实存在 `AGY_LLM_GATEWAY_PROXY_URL` / `AGY_CA_CERT` / `AGY_LLM_GATEWAY_CA_CERT` / `AGY_PROXY_STRICT_SSL` / `USE_AICODE`
   → **Windows 的注入机制原样适用于 CLI**；
2. `AGY_LLM_GATEWAY_PROXY_URL=http://127.0.0.1:9`（死端口）会让错误从 eligibility 变成 timeout
   → **决定性证明 CLI 真的读这个变量**；
3. 光有系统代理不够（`HTTPS_PROXY=…:7897` 仍失败），**必须本地 CA + MITM + 资格页改写**；
4. 桌面端必须 `exec` `.app/Contents/MacOS/Antigravity` 内层二进制，`open -a` 会吞环境变量。

---

## 下一步（Go 版移植）

| 里程碑 | 内容 | 预估 |
| :-: | :--- | :--- |
| M0 | PoC 验证内核链路 | ✅ 已完成 |
| M1 | `upstream`→`scutil --proxy`、`launcher`→`.app`/`SingletonLock`/`exec`、`config`→`~/Library/Application Support` | 1 天 |
| M2 | CLI 形态 `serve/wrap/env/doctor/trust/install-agent` + LaunchAgent | 1 天 |
| M3 | Homebrew tap + Release 资产（名称/大小/SHA-256） | 0.5 天 |
| M4 | 菜单栏 App（Swift 外壳）或纯 Go+cgo 托盘；WSL→容器 remote 抽象 | 2～3 天 |

`internal/proxy`、`internal/rewrite`、`internal/cert`、`internal/vault` 四个包 **零改动复用**；
唯一需要重写的是 `internal/ui`（Win32 + GDI 窗口/托盘/DPI，约 1450 行）。详见方案 §3、§6。