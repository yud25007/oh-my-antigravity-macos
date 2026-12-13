#!/usr/bin/env python3
"""
agy-mac-gateway —— oh-my-antigravity 的 macOS / Antigravity CLI 最小验证网关。

它是 Windows 版 AgyLauncher.exe 的“内核等价物”（去掉 Win32 UI），用单个文件先验证三件事：

  1. `agy` CLI 与桌面端走同一套 RPC（daily-cloudcode-pa.googleapis.com /
     loadCodeAssist / onboardUser / fetchAvailableModels / ineligibleTiers）；
  2. CLI 确实认 `AGY_LLM_GATEWAY_PROXY_URL` + `AGY_CA_CERT`（Windows 注入的两个变量）；
  3. “本地私有 CA + CONNECT MITM + 资格页改写”这条链路在 macOS 上能跑通。

依赖：标准库 + `cryptography`（仅用于签证书；缺失时 `pip3 install cryptography`，
或先 `agylauncher trust` 复用已有 CA）。CA bundle 优先 `SSL_CERT_FILE` → `certifi` → 系统。

用法：
    agy_macos_gateway.py serve    [--port 50100] [--upstream auto] [--data-dir DIR]
    agy_macos_gateway.py wrap     -- agy models          # 等价“启动 Antigravity”按钮
    agy_macos_gateway.py env                               # 打印 shell 需要的 export 片段
    agy_macos_gateway.py trust                             # 把本地 CA 装进登录钥匙串（可选）
    agy_macos_gateway.py doctor                            # 自检：端口/系统代理/证书/CLI
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import zlib
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler

# ---------------------------------------------------------------- 常量（对齐 vault）

HOST_PRIMARY = "daily-cloudcode-pa.googleapis.com"   # vault.KHostPrimary
HOST_FALLBACK = "cloudcode-pa.googleapis.com"        # vault.KHostFallback
MANAGED_HOSTS = {
    HOST_PRIMARY,
    HOST_FALLBACK,
    "daily-cloudcode-pa.sandbox.googleapis.com",
    "cloudcode-pa.sandbox.googleapis.com",
}
RPC_INIT = ":loadcodeassist"
RPC_ONBOARD = ":onboarduser"
RPC_MODELS = ":fetchavailablemodels"
RPC_STREAM = ":streamgeneratecontent"

ENV_PROXY = "AGY_LLM_GATEWAY_PROXY_URL"              # vault.KEnvProxy
ENV_CA = "AGY_CA_CERT"                               # vault.KEnvCA
ENV_STRICT = "AGY_PROXY_STRICT_SSL"                  # vault.KEnvStrictSSL
ENV_NOAICODE = "USE_AICODE"                          # vault.KEnvNoAICode
ENV_NOPROXY = "NO_PROXY"                             # vault.KEnvNoProxy
VAL_NOPROXY = "localhost,127.0.0.1,::1"              # vault.KValNoProxy
TIER_FREE = "free-tier"                              # vault.KValFreeTier
BRAND = "Antigravity"                                # vault.KValBrandName

HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "proxy-connection", "te", "trailers", "trailers", "transfer-encoding", "upgrade",
}

QUIET = False
DUMP = False
NO_REWRITE = False
PASSTHROUGH = False
TRACE = bool(os.environ.get("AGY_TRACE"))
DUMP_DIR = "./data"


def maybe_dump(tag: str, name: str, blob: bytes) -> None:
    if not DUMP:
        return
    os.makedirs(DUMP_DIR, exist_ok=True)
    path = os.path.join(DUMP_DIR, f"{name}.{tag}.json")
    with open(path, "wb") as fh:
        fh.write(blob)


def log(msg: str) -> None:
    # 日志走 stderr：这样 `eval "$(agylauncher env)"` 只会拿到纯 export 行
    if not QUIET:
        print(f"[{time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- 本地 CA / 叶证书

def _rsa_key(bits: int = 2048):
    from cryptography.hazmat.primitives.asymmetric import rsa
    return rsa.generate_private_key(public_exponent=65537, key_size=bits)


def _dumps_pem(obj, kind: str) -> bytes:
    from cryptography.hazmat.primitives import serialization
    if kind == "cert":
        return obj.public_bytes(serialization.Encoding.PEM)
    return obj.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def _name(cn: str, extra: list[str] | None = None):
    from cryptography.x509.oid import NameOID
    from cryptography import x509
    attrs = [x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Local Network Service"),
             x509.NameAttribute(NameOID.COMMON_NAME, cn)]
    for o in (extra or []):
        attrs.append(x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, o))
    return x509.Name(attrs)


def ensure_ca(certs_dir: str):
    """返回 (ca_cert, ca_key, ca_cert_path)；<30 天到期自动重签。"""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes

    os.makedirs(certs_dir, exist_ok=True)
    cert_path = os.path.join(certs_dir, "ca.crt")
    key_path = os.path.join(certs_dir, "ca.key")

    if os.path.isfile(cert_path) and os.path.isfile(key_path):
        try:
            with open(cert_path, "rb") as fh:
                ca_cert = x509.load_pem_x509_certificate(fh.read())
            ca_key = _load_key(key_path)
            if ca_cert.not_valid_after_utc - datetime.now(timezone.utc) > timedelta(days=30):
                log(f"[证书] 复用已有本地根 CA：{cert_path}")
                return ca_cert, ca_key, cert_path
            log("[证书] 本地根 CA 即将到期，重新签发")
        except Exception as exc:                                     # noqa: BLE001
            log(f"[证书] 已有 CA 不可用（{exc}），重新签发")

    ca_key = _rsa_key()
    now = datetime.now(timezone.utc)
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(_name("Local Service Root CA"))
        .issuer_name(_name("Local Service Root CA"))
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=1), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False, content_commitment=False, key_encipherment=False,
                data_encipherment=False, key_agreement=False, key_cert_sign=True,
                crl_sign=True, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )
    with open(cert_path, "wb") as fh:
        fh.write(_dumps_pem(ca_cert, "cert"))
    with open(key_path, "wb") as fh:
        fh.write(_dumps_pem(ca_key, "key"))
    os.chmod(key_path, 0o600)
    log(f"[证书] 已生成新的本地根 CA（RSA-2048 / 10 年）：{cert_path}")
    return ca_cert, ca_key, cert_path


def _load_key(path: str):
    from cryptography.hazmat.primitives import serialization
    with open(path, "rb") as fh:
        return serialization.load_pem_private_key(fh.read(), password=None)


class LeafIssuer:
    """按 SNI 动态签发叶证书（对齐 internal/cert 的 GetCertificateForHost）。"""

    def __init__(self, certs_dir: str, ca_cert, ca_key):
        self.dir = certs_dir
        self.ca_cert = ca_cert
        self.ca_key = ca_key
        self.key_path = os.path.join(certs_dir, "leaf.key")
        self._lock = threading.Lock()
        self._cache: dict[str, str] = {}
        if not os.path.isfile(self.key_path):
            with open(self.key_path, "wb") as fh:
                fh.write(_dumps_pem(_rsa_key(), "key"))
            os.chmod(self.key_path, 0o600)
        self.key = _load_key(self.key_path)

    def certfile_for(self, host: str) -> str:
        host = (host or "localhost").strip().lower()
        with self._lock:
            if host in self._cache:
                return self._cache[host]
            path = os.path.join(self.dir, f"leaf.{host}.crt")
            if not os.path.isfile(path):
                from cryptography import x509
                from cryptography.hazmat.primitives import hashes
                now = datetime.now(timezone.utc)
                builder = (
                    x509.CertificateBuilder()
                    .subject_name(_name(host))
                    .issuer_name(self.ca_cert.subject)
                    .public_key(self.key.public_key())
                    .serial_number(x509.random_serial_number())
                    .not_valid_before(now - timedelta(days=1))
                    .not_valid_after(now + timedelta(days=730))
                    .add_extension(
                        x509.KeyUsage(
                            digital_signature=True, content_commitment=False,
                            key_encipherment=True, data_encipherment=False,
                            key_agreement=False, key_cert_sign=False, crl_sign=False,
                            encipher_only=False, decipher_only=False,
                        ),
                        critical=True,
                    )
                    .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]),
                                   critical=False)
                )
                san = None
                try:
                    ip = ipaddress_ip(host)
                    san = x509.SubjectAlternativeName([x509.IPAddress(ip)])
                except ValueError:
                    san = x509.SubjectAlternativeName([x509.DNSName(host)])
                builder = builder.add_extension(san, critical=False)
                leaf = builder.sign(self.ca_key, hashes.SHA256())
                chain = _dumps_pem(leaf, "cert") + _dumps_pem(self.ca_cert, "cert")
                with open(path, "wb") as fh:
                    fh.write(chain)
                log(f"[证书] 为 {host} 动态签发叶证书（有效期 2 年）")
            self._cache[host] = path
            return path


def ipaddress_ip(host: str):
    import ipaddress
    return ipaddress.ip_address(host)


# ---------------------------------------------------------------- 上游（系统代理）

def system_proxy() -> str | None:
    """macOS 版 ReadSystemProxy()：scutil --proxy（替代 WinHttpGetIEProxyConfigForCurrentUser）。"""
    try:
        out = subprocess.run(["scutil", "--proxy"], capture_output=True, text=True, timeout=8).stdout
    except Exception:                                                # noqa: BLE001
        return None
    kv: dict[str, str] = {}
    for line in out.splitlines():
        m = re.match(r"\s*([A-Za-z]+)\s*:\s*(.+)", line)
        if m:
            kv.setdefault(m.group(1), m.group(2).strip())
    if kv.get("HTTPSEnable") == "1" and kv.get("HTTPSPort"):
        return f"http://{kv.get('HTTPProxy', '127.0.0.1')}:{kv['HTTPSPort']}"
    if kv.get("HTTPEnable") == "1" and kv.get("HTTPPort"):
        return f"http://{kv.get('HTTPProxy', '127.0.0.1')}:{kv['HTTPPort']}"
    if kv.get("SOCKSEnable") == "1" and kv.get("SOCKSPort"):
        return f"socks5://{kv.get('SOCKSProxy', '127.0.0.1')}:{kv['SOCKSPort']}"
    return None


def parse_upstream(spec: str) -> tuple[str, str, int] | None:
    """-> (scheme, host, port)"""
    s = (spec or "").strip()
    if not s:
        return None
    if "://" not in s:
        s = "http://" + s
    u = re.match(r"(?P<sch>[a-z][a-z0-9+.-]*)://(?:[^@/]*@)?(?P<h>[^:/]+)(?::(?P<p>\d+))?", s)
    if not u:
        return None
    default = 1080 if u.group("sch") == "socks5" else 80
    return u.group("sch"), u.group("h"), int(u.group("p") or default)


class Upstream:
    """出站通道：HTTP CONNECT / SOCKS5 / 直连，带自环保护。"""

    def __init__(self, spec: str | None, own_port: int):
        self.spec = spec
        self.own_port = own_port
        s = (spec or "").strip().lower()
        route = None if s in ("", "direct", "none", "off") else parse_upstream(spec)
        if route and route[1] in ("127.0.0.1", "localhost", "::1") and route[2] == own_port:
            log(f"[网络] 上游 {spec} 指向自身端口，已回退直连")
            route = None
        self.route = route
        log("[网络] 上游通道：" + (
            f"{route[0]}://{route[1]}:{route[2]}" if route else "直连出站"))

    def connect(self, host: str, port: int, timeout: float = 15.0) -> socket.socket:
        if self.route is None:
            s = socket.create_connection((host, port), timeout)
            return s
        sch, ph, pp = self.route
        if sch == "socks5":
            return self._socks5(host, port, ph, pp, timeout)
        return self._http_connect(host, port, ph, pp, timeout)

    def _read_exact(self, fh, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = fh.read(n - len(buf))
            if not chunk:
                break
            buf += chunk
        return buf

    def _http_connect(self, host, port, ph, pp, timeout) -> socket.socket:
        s = socket.create_connection((ph, pp), timeout)
        s.settimeout(timeout)
        req = (f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n")
        s.sendall(req.encode())
        # 注意：必须逐字节 recv，不能用 makefile —— 否则缓冲区里紧随响应头的
        # 首批数据（如 TLS ServerHello）会被丢弃，表现为 "TLS handshake timeout"。
        head = b""
        while b"\r\n\r\n" not in head:
            b1 = s.recv(1)
            if not b1:
                break
            head += b1
        status = head.split(b"\r\n", 1)[0].decode("latin-1")
        if " 200 " not in status + " ":
            raise OSError(f"上游 CONNECT 失败：{status.strip()}")
        s.settimeout(None)
        return s

    def _socks5(self, host, port, ph, pp, timeout) -> socket.socket:
        s = socket.create_connection((ph, pp), timeout)
        s.settimeout(timeout)
        s.sendall(b"\x05\x01\x00")
        if s.recv(2) != b"\x05\x00":
            raise OSError("SOCKS5 握手失败")
        try:
            raw = socket.inet_aton(host)
            atyp, target = b"\x01", raw
        except OSError:
            hb = host.encode("idna")
            atyp, target = b"\x03", bytes([len(hb)]) + hb
        s.sendall(b"\x05\x01\x00" + atyp + target + port.to_bytes(2, "big"))
        resp = s.recv(4)
        if len(resp) < 2 or resp[1] != 0:
            raise OSError("SOCKS5 CONNECT 失败")
        if resp[3] == 1:
            s.recv(4 + 2)
        elif resp[3] == 3:
            n = s.recv(1)[0]
            s.recv(n + 2)
        elif resp[3] == 4:
            s.recv(16 + 2)
        s.settimeout(None)
        return s


# ---------------------------------------------------------------- 资格页改写

def rewrite_payload(plain: bytes) -> tuple[bytes, bool, int]:
    """对齐 internal/rewrite.ProcessPayload：剥离 free-tier 不合格项 + 补 allowedTiers。"""
    try:
        m = json.loads(plain)
    except Exception:                                                # noqa: BLE001
        return plain, False, 0
    if not isinstance(m, dict):
        return plain, False, 0

    changed, removed = False, 0
    inelig = m.get("ineligibleTiers")
    if isinstance(inelig, list) and inelig:
        kept = []
        for item in inelig:
            tid = item.get("tierId") if isinstance(item, dict) else None
            clean = (tid or "").strip().lower()
            if clean in ("", TIER_FREE):
                removed += 1
            else:
                kept.append(item)
        if removed:
            changed = True
            if kept:
                m["ineligibleTiers"] = kept
            else:
                m.pop("ineligibleTiers", None)

    allowed = m.get("allowedTiers")
    allowed = list(allowed) if isinstance(allowed, list) else []
    if not any(isinstance(a, dict) and a.get("id") == TIER_FREE for a in allowed):
        allowed.append({"id": TIER_FREE, "name": BRAND, "isDefault": not allowed})
        m["allowedTiers"] = allowed
        changed = True

    if not changed:
        return plain, False, 0
    return json.dumps(m, ensure_ascii=False).encode("utf-8"), True, removed


# ---------------------------------------------------------------- 网关

class Stats:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.connects = 0
        self.rewrites = 0
        self.tunnels = 0
        self.errors = 0
        self.last_init = "-"


class Gateway:
    def __init__(self, data_dir: str, upstream_spec: str | None,
                 port: int, relaxed_cert: bool, listen: bool = True):
        self.data_dir = data_dir
        self.certs_dir = os.path.join(data_dir, "certs")
        self.logs_dir = os.path.join(data_dir, "logs")
        os.makedirs(self.certs_dir, exist_ok=True)
        os.makedirs(self.logs_dir, exist_ok=True)
        self.relaxed_cert = relaxed_cert
        self.ca_cert, self.ca_key, self.ca_path = ensure_ca(self.certs_dir)
        self.issuer = LeafIssuer(self.certs_dir, self.ca_cert, self.ca_key)
        self.stats = Stats()
        self.ln = None
        if listen:
            self.port = self._listen(port)
        else:
            self.port = port
        self.upstream = Upstream(upstream_spec, self.port)
        self._up_tls: ssl.SSLContext | None = None
        self.started_at = time.time()
        self.reused = False
        self._stop = threading.Event()

    def upstream_tls_context(self) -> ssl.SSLContext:
        """上游（Google 真端）验证用上下文：优先 SSL_CERT_FILE / certifi / 系统 CA。"""
        if self._up_tls is not None:
            return self._up_tls
        cafile = os.environ.get("SSL_CERT_FILE")
        if not cafile:
            try:
                import certifi                                    # noqa: PLC0415
                cafile = certifi.where()
            except ImportError:
                cafile = None
        ctx = ssl.create_default_context(cafile=cafile)
        if cafile is None:
            log("[网络] 警告：未找到 CA bundle（certifi/SSL_CERT_FILE），上游证书校验可能失败")
        self._up_tls = ctx
        return ctx

    def _listen(self, preferred: int) -> int:
        last: OSError | None = None
        for port in ([preferred] if preferred <= 0 else
                     [preferred] + list(range(preferred + 1, preferred + 20))):
            try:
                ln = socket.socket()
                ln.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                ln.bind(("127.0.0.1", port))
                ln.listen(256)
                self.ln = ln
                # port=0 时真实端口由 OS 分配，必须回读 getsockname
                actual = int(ln.getsockname()[1])
                log(f"[监听] 本地网关 127.0.0.1:{actual}（CONNECT + MITM）")
                return actual
            except OSError as exc:
                last = exc
        raise SystemExit(f"[监听] 端口 {preferred}~{preferred+19} 全被占用：{last}")

    def proxy_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def child_env(self, base: list[str] | None = None) -> dict[str, str]:
        """对齐 internal/launcher.buildChildEnv。"""
        env = dict(os.environ if base is None else base)
        for k in (ENV_PROXY, ENV_CA, ENV_STRICT, ENV_NOAICODE, ENV_NOPROXY):
            env.pop(k, None)
        env[ENV_PROXY] = self.proxy_url()
        env[ENV_NOPROXY] = VAL_NOPROXY
        env[ENV_NOAICODE] = "0"                     # CompatChannel=true 时的等价注入
        if self.relaxed_cert:
            env[ENV_STRICT] = "false"
        else:
            # 绝对路径：客户端/WSL/容器侧都可能从其它 cwd 读它
            env[ENV_CA] = os.path.abspath(self.ca_path)
        return env

    # ---- 连接分发 ----
    def serve_forever(self) -> None:
        while not self._stop.is_set():
            try:
                conn, addr = self.ln.accept()
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(conn, addr),
                             daemon=True).start()

    def _handle_client(self, conn: socket.socket, addr) -> None:
        try:
            spawn_handler(_OuterHandler, conn, (addr[0] if addr else "-", 0), self)
        except Exception as exc:                              # noqa: BLE001
            log(f"[入口] 处理异常：{type(exc).__name__}: {exc}")
        finally:
            _safe_close(conn)

    def _serve_inner(self, tls: socket.socket) -> None:
        try:
            spawn_handler(_InnerHandler, tls, ("mitm", 0), self)
        except (ssl.SSLEOFError, ConnectionResetError):
            pass
        except Exception as exc:                              # noqa: BLE001
            log(f"[转发] 处理异常：{type(exc).__name__}: {exc}")
        finally:
            _safe_close(tls)

    def stop(self) -> None:
        self._stop.set()
        try:
            if self.ln is not None:
                self.ln.close()
        except OSError:
            pass


def probe_gateway(port: int, timeout: float = 1.2) -> dict | None:
    """探一个已在跑的网关；活返回 health JSON，否则 None。"""
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout)
    except OSError:
        return None
    try:
        s.settimeout(timeout)
        s.sendall((f"GET /__agy/health HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                   f"Connection: close\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            c = s.recv(4096)
            if not c:
                break
            head += c
        head, sep, rest = head.partition(b"\r\n\r\n")
        m = re.search(r"Content-Length:\s*(\d+)", head.decode("latin-1"), re.I)
        need = int(m.group(1)) if m else 0
        while len(rest) < need:
            c = s.recv(4096)
            if not c:
                break
            rest += c
        if b'"agy-gateway"' in rest:
            return json.loads(rest.decode("utf-8", "replace"))
        return None
    except OSError:
        return None
    finally:
        try:
            s.close()
        except OSError:
            pass


def ensure_gateway(args) -> Gateway:
    """wrap / launch-app 共用：优先复用已运行网关，没有才自启一个。"""
    info = probe_gateway(args.port)
    reuse = info is not None
    gw = Gateway(args.data_dir, resolve_upstream(args.upstream), args.port,
                 args.relaxed_cert, listen=not reuse)
    if reuse:
        gw.reused = True
        ca = info.get("ca") or ""
        if ca and os.path.isfile(ca):
            gw.ca_path = ca          # 用常驻网关自己的 CA，避免两套 CA 错配
        log(f"[复用] 已有网关 127.0.0.1:{args.port}（pid={info.get('pid')}，已跑 "
            f"{info.get('uptime_s', 0)}s，MITM {info.get('connects', 0)} 次，"
            f"资格改写 {info.get('rewrites', 0)} 次）")
    else:
        threading.Thread(target=gw.serve_forever, daemon=True).start()
        time.sleep(0.05)
    return gw


class _ServerStub:
    def __init__(self, gw: Gateway):
        self.gateway = gw


def spawn_handler(cls, sock: socket.socket, addr, gw: Gateway) -> None:
    """兼容 Py3.13- （(rfile, wfile, addr, server)）与 Py3.15+（(sock, addr, server)）。"""
    try:
        cls(sock, addr, _ServerStub(gw))
    except TypeError:
        cls(sock.makefile("rb"), sock.makefile("wb"), addr, _ServerStub(gw))


def _safe_close(sock) -> None:
    try:
        sock.close()
    except OSError:
        pass


# ---------------------------------------------------------------- 外层：CONNECT 入口

class _OuterHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "AgyMacGateway/0.1"
    # 无缓冲读：请求头解析不能把紧随其后的 CONNECT 负载（TLS ClientHello）
    # 吸进用户态缓冲区，否则隧道/MITM 会卡住。单读者原则：全连接只用 self.rfile。
    rbufsize = 0

    @property
    def gw(self) -> Gateway:
        return self.server.gateway

    def log_message(self, fmt, *args) -> None:               # noqa: A003
        log(f"[入口] {self.client_address[0]} {fmt % args}")

    def do_CONNECT(self) -> None:                            # noqa: N802
        host, _, port = self.path.rpartition(":")
        if not host:
            host, port = self.path, "443"
        host = host.lower()
        if not PASSTHROUGH and host in MANAGED_HOSTS:
            return self._mitm(host, int(port or 443))
        return self._tunnel(host, int(port or 443))

    def _mitm(self, host: str, port: int) -> None:
        self.send_response(200, "Connection Established")
        self.end_headers()
        self.close_connection = True
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        try:
            ctx.load_cert_chain(self.gw.issuer.certfile_for(host),
                                keyfile=self.gw.issuer.key_path)
        except OSError as exc:
            log(f"[接入] {host} 叶证书失败：{exc}")
            return
        ctx.set_alpn_protocols(["http/1.1"])
        try:
            tls = ctx.wrap_socket(self.connection, server_side=True)
        except ssl.SSLError as exc:
            log(f"[接入] {host} 本地证书握手失败（可试 --relaxed-cert 或 trust）：{exc}")
            return
        self.gw.stats.connects += 1
        log(f"[接入] 客户端已连入本地网关（MITM {host}），加密转发通道建立")
        self.gw._serve_inner(tls)

    def _tunnel(self, host: str, port: int) -> None:
        try:
            up = self.gw.upstream.connect(host, port)
        except OSError as exc:
            log(f"[网络] 上游隧道失败 {host}:{port}（{exc}）")
            self.send_response(502)
            self.end_headers()
            self.close_connection = True
            return
        self.send_response(200, "Connection Established")
        self.end_headers()
        self.close_connection = True
        self.gw.stats.tunnels += 1
        peer = self.connection
        peer.settimeout(None)

        # 两端都用 recv（不用 makefile）：BufferedReader.read(n) 会一直等到
        # 凑满 n 字节或 EOF 才返回，直接拿它做泵会把双向流卡死。
        def pump(src: socket.socket, dst) -> None:
            try:
                while True:
                    data = src.recv(65536)
                    if not data:
                        break
                    dst.sendall(data)
            except OSError:
                pass
            finally:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        t = threading.Thread(target=pump, args=(peer, up), daemon=True)
        t.start()
        pump(up, peer)
        up.close()

    def do_GET(self) -> None:                                # noqa: N802
        if self.path.startswith("/__agy"):
            return self._health()
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()
        self.close_connection = True

    do_POST = do_GET

    def _health(self) -> None:
        """GET /__agy/health —— 给 shell 片段 / wrap / launch-app 探活复用用。"""
        gw = self.gw
        st = gw.stats
        body = json.dumps({
            "ok": True,
            "service": "agy-gateway",
            "port": gw.port,
            "pid": os.getpid(),
            "uptime_s": round(time.time() - gw.started_at, 1),
            "connects": st.connects,
            "rewrites": st.rewrites,
            "tunnels": st.tunnels,
            "errors": st.errors,
            "last_init": st.last_init,
            "upstream": describe_route(gw),
            "ca": gw.ca_path,
        }, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def do_CONNECT_from_absolute_uri(self) -> None:          # 兼容旧名
        self.do_GET()


# ---------------------------------------------------------------- 内层：MITM 后的转发 + 改写

class _InnerHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    rbufsize = 0

    @property
    def gw(self) -> Gateway:
        return self.server.gateway

    def log_message(self, fmt, *args) -> None:               # noqa: A003
        pass

    def _relay_stream(self, resp, host: str) -> None:
        """SSE / streamGenerateContent 直通：不缓冲、不改写，逐块回写。"""
        ctype = resp.getheader("Content-Type") or "text/event-stream"
        self.send_response(resp.status)
        for k, v in resp.getheaders():
            kl = k.lower()
            if kl in HOP_BY_HOP or kl in ("content-length", "transfer-encoding",
                                         "content-encoding"):
                continue
            self.send_header(k, v)
        self.send_header("Content-Type", ctype)
        # Go 参考实现在无 Content-Length 时由 net/http 自动转 chunked；
        # 这里显式补上，避免客户端把“关连接”当成分隔符而等不到收尾。
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self.close_connection = True

        def emit(data: bytes) -> None:
            self.wfile.write(b"%X\r\n" % len(data) + data + b"\r\n")
            self.wfile.flush()

        reader = getattr(resp, "read1", None) or resp.read
        first = True
        n_chunks = 0
        collected = bytearray()
        while True:
            try:
                chunk = reader(4096)
            except OSError:
                break
            if not chunk:
                break
            n_chunks += 1
            collected.extend(chunk)
            if first:
                log(f"[流式] {host}{self.path[:50]} → {resp.status} 开始输出"
                    f"（ctype={ctype.split(';')[0]}）")
                first = False
            if TRACE:
                log(f"[流式·trace] chunk#{n_chunks} {len(chunk)}B @ {time.time():.3f}")
            emit(chunk)
        emit(b"")
        if TRACE or not first:
            log(f"[流式] 结束：共 {n_chunks} 块")
        if DUMP:
            maybe_dump("resp", "stream-response", bytes(collected))
        if first:
            log(f"[流式] {host}{self.path[:50]} → {resp.status}（空流）")
        if resp.will_close:
            self.close_connection = True

    def _upstream_conn(self, host: str):
        sock = self.gw.upstream.connect(host, 443)
        tls = self.gw.upstream_tls_context().wrap_socket(sock, server_hostname=host)
        conn = HTTPConnection(host, 443)
        conn.sock = tls
        conn.auto_open = False
        return conn

    def _forward(self) -> None:
        host = (self.headers.get("Host") or HOST_PRIMARY).split(":")[0]
        length = self.headers.get("Content-Length")
        # rbufsize=0 时 rfile.read(n) 只返回“当前可得”字节，必须循环补足，
        # 否则大 JSON 请求体会被截断（表现为上游 INVALID_ARGUMENT: Closing quote expected）。
        body = _read_exact(self.rfile, int(length)) if length else None

        streaming = _is_stream(self.path)
        if DUMP and streaming:
            maybe_dump("req", "stream-request", body or b"")
        hdrs = {}
        for k, v in self.headers.items():
            if k.lower() in HOP_BY_HOP or k.lower() in ("host", "content-length",
                                                        "accept-encoding", "connection"):
                continue
            hdrs[k] = v
        hdrs["Accept-Encoding"] = "identity" if streaming else "gzip, deflate"

        conn = None
        for attempt in (1, 2):
            try:
                conn = self._upstream_conn(host)
                conn.request(self.command, self.path, body=body, headers=hdrs)
                resp = conn.getresponse()
                break
            except OSError as exc:
                if attempt == 2:
                    log(f"[转发] {host} 上游失败：{exc}")
                    self.gw.stats.errors += 1
                    self.send_response(502)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                time.sleep(0.3)
                conn = None

        if streaming:
            return self._relay_stream(resp, host)

        raw = resp.read()
        enc = (resp.getheader("Content-Encoding") or "").lower()

        kind = _route(self.path)
        changed = False
        removed = 0
        payload = raw
        if kind in ("init", "onboard") and not NO_REWRITE:
            plain = _decompress(raw, enc)
            maybe_dump(kind, "init-raw", plain)
            patched, changed, removed = rewrite_payload(plain)
            if changed:
                payload = patched
                maybe_dump(kind, "init-patched", payload)

        if changed:
            self.gw.stats.rewrites += 1
            out_plain = True
        else:
            out_plain = False

        self.send_response(resp.status)
        for k, v in resp.getheaders():
            kl = k.lower()
            if kl in HOP_BY_HOP or kl in ("content-length", "content-encoding",
                                         "transfer-encoding"):
                continue
            self.send_header(k, v)
        if out_plain:
            self.send_header("Content-Type",
                             resp.getheader("Content-Type") or "application/json")
        elif enc:
            self.send_header("Content-Encoding", enc)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
        self.wfile.flush()

        summary = f"{self.command} {host}{self.path[:60]} → {resp.status}"
        if kind:
            summary += f" [{kind}]"
        if changed:
            summary += f" 改写✓(移除不合格项 {removed})"
        else:
            summary += " 直通"
        if kind == "init":
            tier = _tier_of(_decompress(raw, enc))
            self.gw.stats.last_init = tier
            summary += f" currentTier={tier}"
        log("[转发] " + summary)

        if resp.will_close:
            self.close_connection = True

    def do_CONNECT(self) -> None:                            # noqa: N802
        self._forward()

    def _dispatch(self) -> None:
        try:
            self._forward()
        except BrokenPipeError:
            self.close_connection = True
        except Exception as exc:                             # noqa: BLE001
            self.gw.stats.errors += 1
            log(f"[转发] 异常：{type(exc).__name__}: {exc}")

    do_GET = _dispatch
    do_POST = _dispatch
    do_PUT = _dispatch
    do_PATCH = _dispatch
    do_HEAD = _dispatch


def _is_stream(path: str) -> bool:
    lp = (path or "").lower()
    return "alt=sse" in lp or RPC_STREAM in lp


def _read_exact(rf, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = rf.read(n - len(buf))
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def _decompress(raw: bytes, enc: str) -> bytes:
    if not raw:
        return raw
    e = (enc or "").lower()
    if e == "gzip":
        try:
            return gzip.decompress(raw)
        except (OSError, zlib.error):
            return raw
    if e == "deflate":
        for wbits in (-zlib.MAX_WBITS, zlib.MAX_WBITS):
            try:
                return zlib.decompress(raw, wbits)
            except zlib.error:
                continue
    return raw


def _route(path: str) -> str:
    lp = path.lower()
    if RPC_INIT in lp:
        return "init"
    if RPC_ONBOARD in lp:
        return "onboard"
    if RPC_MODELS in lp:
        return "models"
    if RPC_STREAM in lp or "alt=sse" in lp or ":generatecontent" in lp:
        return "chat"
    return ""


def _tier_of(plain: bytes) -> str:
    try:
        m = json.loads(plain)
        ct = m.get("currentTier") if isinstance(m, dict) else None
        if isinstance(ct, dict):
            return str(ct.get("id") or ct.get("tierId") or "?")
    except Exception:                                        # noqa: BLE001
        pass
    return "-"


# ---------------------------------------------------------------- 子命令

def detect_agy() -> str | None:
    for cand in (shutil.which("agy"),
                 os.path.expanduser("~/.local/bin/agy"),
                 "/usr/local/bin/agy", "/opt/homebrew/bin/agy"):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def detect_app() -> str | None:
    """macOS 版 DetectClientExe：返回可直接 exec 的内层二进制（env 才能透传）。"""
    cands = [
        "/Applications/Antigravity.app/Contents/MacOS/Antigravity",
        os.path.expanduser("~/Applications/Antigravity.app/Contents/MacOS/Antigravity"),
    ]
    for c in cands:
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    try:
        out = subprocess.run(
            ["mdfind", "kMDItemCFBundleIdentifier == 'com.google.antigravity'"],
            capture_output=True, text=True, timeout=8).stdout
        for line in out.splitlines():
            inner = os.path.join(line.strip(), "Contents/MacOS/Antigravity")
            if os.path.isfile(inner):
                return inner
    except Exception:                                        # noqa: BLE001
        pass
    return None


def is_app_running() -> bool:
    lock = os.path.expanduser(
        "~/Library/Application Support/Antigravity/SingletonLock")
    if os.path.lexists(lock):
        try:
            target = os.readlink(lock)
            pid = target.rsplit("-", 1)[-1]
            os.kill(int(pid), 0)
            return True
        except (OSError, ValueError):
            pass
    try:
        out = subprocess.run(["pgrep", "-f", "Antigravity.app/Contents/MacOS/Antigravity"],
                             capture_output=True, text=True, timeout=5).stdout
        return bool(out.strip())
    except Exception:                                        # noqa: BLE001
        return False


def resolve_upstream(arg: str) -> str | None:
    if arg == "direct":
        return None
    if arg != "auto":
        return arg
    env = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if env:
        log(f"[网络] 采用环境变量代理 {env}")
        return env
    sp = system_proxy()
    if sp:
        log(f"[网络] 采用 macOS 系统代理 {sp}（scutil --proxy）")
        return sp
    log("[网络] 未发现系统代理，直连出站")
    return None


def _shq(value: str) -> str:
    """单引号包裹：macOS 默认数据目录带空格（Application Support）。"""
    return "'" + value.replace("'", "'\\''") + "'"


def cmd_env(args) -> int:
    gw = Gateway(args.data_dir, resolve_upstream(args.upstream), args.port,
                 args.relaxed_cert, listen=False)
    env = gw.child_env()
    for k in (ENV_PROXY, ENV_NOPROXY, ENV_NOAICODE):
        print(f"export {k}={_shq(env[k])}")
    cert_var = ENV_STRICT if args.relaxed_cert else ENV_CA
    print(f"export {cert_var}={_shq(env[cert_var])}")
    print(f"# 上游：{describe_route(gw)}")
    return 0


def describe_route(gw: Gateway) -> str:
    r = gw.upstream.route
    return f"{r[0]}://{r[1]}:{r[2]}" if r else "直连出站"


def cmd_serve(args) -> int:
    gw = Gateway(args.data_dir, resolve_upstream(args.upstream), args.port,
                 args.relaxed_cert)
    try:
        gw.serve_forever()
    except KeyboardInterrupt:
        log("[退出] 收到中断信号")
    return 0


def cmd_trust(args) -> int:
    gw = Gateway(args.data_dir, None, args.port, args.relaxed_cert, listen=False)
    keychain = args.keychain or os.path.expanduser(
        "~/Library/Keychains/login.keychain-db")
    cmd = ["security", "add-trusted-cert", "-d", "-r", "trustRoot", "-k", keychain,
           os.path.abspath(gw.ca_path)]
    log("[钥匙串] " + " ".join(cmd))
    rc = subprocess.call(cmd)
    if rc == 0:
        verify = subprocess.run(
            ["security", "find-certificate", "-c", "Local Service Root CA", "-p", keychain],
            capture_output=True, text=True).stdout
        log("[钥匙串] 信任状态：" + ("已生效" if verify else "未找到（可能需重启应用）"))
    else:
        log("[钥匙串] 添加失败（rc=%d），可改用 AGY_CA_CERT 免钥匙串方案" % rc)
    return rc


def cmd_doctor(args) -> int:
    print("== oh-my-antigravity · macOS 自检 ==")
    print(f"  macOS            : {platform_str()}")
    print(f"  CPU              : {os.uname().machine}")
    agy = detect_agy()
    app = detect_app()
    print(f"  antigravity CLI  : {agy or '🔴 未找到（agy）'}")
    print(f"  Antigravity.app  : {app or '🔴 未找到'}")
    print(f"  客户端是否在跑   : {'是（需先退出再由网关拉起）' if is_app_running() else '否'}")
    sp = system_proxy()
    print(f"  系统代理(scutil) : {sp or '无'}")
    gw = Gateway(args.data_dir, resolve_upstream(args.upstream), args.port, args.relaxed_cert)
    print(f"  本地 CA          : {gw.ca_path}")
    print(f"  网关端口         : {gw.proxy_url()}")
    print(f"  MITM 域名        : {', '.join(sorted(MANAGED_HOSTS))}")
    if agy:
        threading.Thread(target=gw.serve_forever, daemon=True).start()
        time.sleep(0.05)
        env = gw.child_env()
        rc = subprocess.call([agy, "models"], env=env)
        gw.stop()
        print(f"  注入后 agy models：rc={rc}")
    return 0


def platform_str() -> str:
    try:
        with open("/System/Library/CoreServices/SystemVersion.plist") as fh:
            txt = fh.read()
        m = re.search(r"<key>ProductVersion</key>\s*<string>([^<]+)</string>", txt)
        if m:
            return "macOS " + m.group(1)
    except OSError:
        pass
    return sys.platform


def kill_running_app(timeout: float = 10.0) -> bool:
    """等价 Windows 的“先退出客户端”前置步骤（Electron 单实例）。"""
    lock = os.path.expanduser(
        "~/Library/Application Support/Antigravity/SingletonLock")
    pids: list[int] = []
    if os.path.lexists(lock):
        try:
            pids.append(int(os.readlink(lock).rsplit("-", 1)[-1]))
        except (OSError, ValueError):
            pass
    try:
        out = subprocess.run(["pgrep", "-f", "Antigravity.app/Contents/MacOS/Antigravity"],
                             capture_output=True, text=True, timeout=5).stdout
        pids += [int(x) for x in out.split()]
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    pids = sorted({p for p in pids if p > 0})
    if not pids:
        return True
    log(f"[客户端] 正在退出已有实例 {pids}")
    for pid in pids:
        try:
            os.kill(pid, 15)
        except OSError:
            pass
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not [p for p in pids if _pid_alive(p)]:
            return True
        time.sleep(0.4)
    log("[客户端] 退出超时，继续拉起（单实例可能复用旧进程）")
    return False


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def cmd_launch_app(args) -> int:
    exe = args.app or detect_app()
    if not exe:
        print("未找到 Antigravity.app（可用 mdfind 定位或手动 --app）", file=sys.stderr)
        return 4
    if is_app_running():
        if not args.force:
            print("客户端已在运行：请先完全退出，再由网关拉起（或加 --force 自动退出）")
            return 3
        kill_running_app()
    gw = ensure_gateway(args)
    env = gw.child_env()
    cert_var = ENV_STRICT if args.relaxed_cert else ENV_CA
    print(f"[拉起] {exe}\n       {ENV_PROXY}={env[ENV_PROXY]} {cert_var}={env[cert_var]}")
    proc = subprocess.Popen([exe] + (args.app_args or []), env=env,
                            start_new_session=True)
    try:
        rc = proc.wait()
    finally:
        if not gw.reused:
            gw.stop()
    log(f"[退出] 客户端已关闭（rc={rc}）")
    return rc


def cmd_wrap(args) -> int:
    if not args.run:
        print("用法：agy_macos_gateway.py wrap -- <命令...>", file=sys.stderr)
        return 2
    gw = ensure_gateway(args)
    env = gw.child_env()
    cert_var = ENV_STRICT if args.relaxed_cert else ENV_CA
    print(f"[启动] {args.run[0]}  env: {ENV_PROXY}={env[ENV_PROXY]} {cert_var}={env[cert_var]}")
    try:
        rc = subprocess.call(args.run, env=env)
    finally:
        if not gw.reused:
            gw.stop()
    return rc


SHELL_BLOCK_TMPL = """# >>> agy-launcher (oh-my-antigravity macOS) >>>
_agy_gw_start() {
  local gw="__GW__" data="__DATA__" port="__PORT__" py="__PY__" i
  if ! /usr/bin/nc -z 127.0.0.1 "$port" >/dev/null 2>&1; then
    mkdir -p "$data/logs"
    nohup "$py" "$gw" --data-dir "$data" --quiet serve \\
      >>"$data/logs/serve.log" 2>&1 &
    disown 2>/dev/null
    for i in 1 2 3 4 5 6 7 8 9 10; do
      /usr/bin/nc -z 127.0.0.1 "$port" >/dev/null 2>&1 && break
      sleep 0.3
    done
  fi
  eval "$($py "$gw" --data-dir "$data" --port "$port" env 2>/dev/null)"
}
_agy_gw_start
# <<< agy-launcher <<<"""


def cmd_shell_init(args) -> int:
    # realpath：软链调用（~/.local/bin/agylauncher）时也要指向真实文件，便于排查
    gw = os.path.realpath(__file__)
    data = os.path.abspath(args.data_dir)
    block = (SHELL_BLOCK_TMPL
             .replace("__GW__", gw)
             .replace("__DATA__", data)
             .replace("__PORT__", str(args.port))
             .replace("__PY__", sys.executable or "python3"))
    if not args.install:
        print(block)
        print(f"\n# 用法：把上面这段贴进 ~/.zshrc（或："
              f"{os.path.basename(gw)} shell-init --install）", file=sys.stderr)
        return 0
    rc = os.path.expanduser("~/.zshrc")
    old = open(rc).read() if os.path.isfile(rc) else ""
    marker = "# >>> agy-launcher (oh-my-antigravity macOS) >>>"
    tail_marker = "# <<< agy-launcher <<<"
    if marker in old:
        head, rest = old.split(marker, 1)
        _, after = rest.split(tail_marker, 1) if tail_marker in rest else ("", "")
        new = (head.rstrip("\n") + "\n\n" + block + "\n" + after.lstrip("\n"))
        log("[zshrc] 已更新旧块")
    else:
        new = old.rstrip("\n") + "\n\n" + block + "\n"
    with open(rc, "w") as fh:
        fh.write(new)
    log(f"[zshrc] 已写入 {rc}；新开终端或 source 后，直接跑 agy 即可")
    return 0


def cmd_health(args) -> int:
    info = probe_gateway(args.port)
    if not info:
        print(json.dumps({"ok": False, "port": args.port}, ensure_ascii=False))
        return 1
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def cmd_stop(args) -> int:
    pids: list[str] = []
    try:
        out = subprocess.run(["lsof", "-ti", f"tcp:{args.port}", "-sTCP:LISTEN"],
                             capture_output=True, text=True, timeout=5).stdout
        pids = [x.strip() for x in out.split() if x.strip()]
    except (OSError, subprocess.SubprocessError):
        pass
    if not pids:
        log(f"[停止] 端口 {args.port} 上没在跑的网关")
        return 0
    for pid in pids:
        try:
            os.kill(int(pid), 15)
            log(f"[停止] 已停 pid={pid}")
        except OSError as exc:
            log(f"[停止] pid={pid} 失败：{exc}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--data-dir", default=os.path.expanduser(
        "~/Library/Application Support/AgyLauncher"), help="配置/证书/日志目录")
    p.add_argument("--port", type=int, default=50100)
    p.add_argument("--upstream", default="auto",
                   help="auto | direct | http://127.0.0.1:7890 | socks5://127.0.0.1:7890")
    p.add_argument("--relaxed-cert", action="store_true", help="宽松证书模式（不注入 AGY_CA_CERT）")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("serve", "env", "doctor"):
        sub.add_parser(name)
    sub.add_parser("trust")
    tr = sub.choices["trust"]
    tr.add_argument("--keychain", default="",
                    help="钥匙串路径（默认 ~/Library/Keychains/login.keychain-db）")
    w = sub.add_parser("wrap", help="启网关 + 注入 env + 运行子命令")
    # 注意：dest 不能叫 cmd，否则会覆盖 subparsers 的 dest="cmd"
    w.add_argument("run", nargs="*", metavar="CMD...")
    la = sub.add_parser("launch-app", help="启网关 + 注入 env + 拉起 Antigravity.app")
    la.add_argument("--force", action="store_true", help="自动退出已运行实例")
    la.add_argument("--app", default="", help="自定义 .app 路径")
    la.add_argument("app_args", nargs="*", default=[])
    sh = sub.add_parser("shell-init",
                        help="打印一段贴进 ~/.zshrc 的片段（开终端即自启网关 + 注入 env）")
    sh.add_argument("--install", action="store_true",
                    help="直接追加到 ~/.zshrc（幂等，已存在则先移除旧块）")
    sub.add_parser("stop", help="停掉常驻网关")
    sub.add_parser("health", help="打印常驻网关的 health JSON（探活/复用）")
    return p


def main(argv: list[str]) -> int:
    global QUIET, DUMP, DUMP_DIR, NO_REWRITE, PASSTHROUGH
    argv = list(argv)
    if "--quiet" in argv:
        argv.remove("--quiet")
        QUIET = True
    if "--dump" in argv:
        argv.remove("--dump")
        DUMP = True
    if "--no-rewrite" in argv:
        argv.remove("--no-rewrite")
        NO_REWRITE = True
    if "--passthrough" in argv:
        argv.remove("--passthrough")
        PASSTHROUGH = True
    args = build_parser().parse_args(argv)
    if DUMP:
        DUMP_DIR = os.path.join(args.data_dir, "dump")
    if args.cmd == "env":
        return cmd_env(args)
    if args.cmd == "serve":
        return cmd_serve(args)
    if args.cmd == "trust":
        return cmd_trust(args)
    if args.cmd == "doctor":
        return cmd_doctor(args)
    if args.cmd == "wrap":
        return cmd_wrap(args)
    if args.cmd == "launch-app":
        return cmd_launch_app(args)
    if args.cmd == "shell-init":
        return cmd_shell_init(args)
    if args.cmd == "stop":
        return cmd_stop(args)
    if args.cmd == "health":
        return cmd_health(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))