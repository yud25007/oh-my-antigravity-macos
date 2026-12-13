#!/usr/bin/env python3
"""agy_launcher.py 的纯逻辑单测（不需要 agy / 不需要网络，CI 可跑）。

    python3 -m unittest discover -s tests -v
    # 或
    python3 tests/test_core.py
"""
import importlib.util
import json
import os
import pathlib
import socket
import sys
import tempfile
import threading
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
MOD_PATH = ROOT / "agy_launcher.py"


def load_module():
    spec = importlib.util.spec_from_file_location("agy_launcher", MOD_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


G = load_module()


class TestRewrite(unittest.TestCase):
    """对齐 internal/rewrite.ProcessPayload。"""

    def test_strips_free_tier_and_adds_allowed(self):
        raw = json.dumps({
            "currentTier": {"id": "standard-tier"},
            "allowedTiers": [{"id": "standard-tier", "name": "Antigravity",
                              "isDefault": True}],
            "cloudaicompanionProject": "aicode-consumers",
            "ineligibleTiers": [{"reasonCode": "UNSUPPORTED_LOCATION",
                                 "tierId": "free-tier", "tierName": "Antigravity"}],
        }).encode()
        out, changed, removed = G.rewrite_payload(raw)
        m = json.loads(out)
        self.assertTrue(changed)
        self.assertEqual(removed, 1)
        self.assertNotIn("ineligibleTiers", m)          # 空列表 → 整键删除
        ids = [t.get("id") for t in m["allowedTiers"]]
        self.assertIn("free-tier", ids)
        ft = next(t for t in m["allowedTiers"] if t.get("id") == "free-tier")
        self.assertEqual(ft["name"], "Antigravity")
        self.assertFalse(ft["isDefault"])               # 已有默认项时不抢

    def test_keeps_non_free_ineligible(self):
        raw = json.dumps({"ineligibleTiers": [
            {"tierId": "free-tier"}, {"tierId": "pro-tier"}, {"tierId": ""},
        ]}).encode()
        out, changed, removed = G.rewrite_payload(raw)
        self.assertTrue(changed)
        self.assertEqual(removed, 2)                    # free-tier + 空 tierId
        self.assertEqual([t["tierId"] for t in json.loads(out)["ineligibleTiers"]],
                         ["pro-tier"])

    def test_idempotent(self):
        raw = json.dumps({"allowedTiers": [{"id": "free-tier", "name": "Antigravity"}]}).encode()
        out, changed, _ = G.rewrite_payload(raw)
        self.assertFalse(changed)
        self.assertEqual(out, raw)                      # 已合规 → 原样返回

    def test_non_json_passthrough(self):
        self.assertEqual(G.rewrite_payload(b"not json"), (b"not json", False, 0))
        self.assertEqual(G.rewrite_payload(b""), (b"", False, 0))


class TestRouting(unittest.TestCase):

    def test_route_classification(self):
        self.assertEqual(G._route("/v1internal:loadCodeAssist"), "init")
        self.assertEqual(G._route("/v1internal:onboardUser"), "onboard")
        self.assertEqual(G._route("/v1internal:fetchAvailableModels"), "models")
        self.assertEqual(G._route("/v1internal:streamGenerateContent?alt=sse"), "chat")
        self.assertEqual(G._route("/v1internal:fetchUserInfo"), "")

    def test_is_stream(self):
        self.assertTrue(G._is_stream("/v1internal:streamGenerateContent"))
        self.assertTrue(G._is_stream("/x?alt=SSE"))
        self.assertFalse(G._is_stream("/v1internal:loadCodeAssist"))


class TestUpstreamParsing(unittest.TestCase):

    def test_parse_upstream(self):
        self.assertEqual(G.parse_upstream("http://127.0.0.1:7890"),
                         ("http", "127.0.0.1", 7890))
        self.assertEqual(G.parse_upstream("socks5://127.0.0.1:1080"),
                         ("socks5", "127.0.0.1", 1080))
        self.assertEqual(G.parse_upstream("127.0.0.1:8118"),
                         ("http", "127.0.0.1", 8118))   # 缺 scheme 补 http
        self.assertIsNone(G.parse_upstream(""))

    def test_self_loop_guard(self):
        """上游指回自己的端口 → 回退直连（对齐 isSelfLoop）。"""
        with tempfile.TemporaryDirectory() as td:
            gw = G.Gateway(td, "http://127.0.0.1:50100", 50100, False, listen=False)
            self.assertIsNone(gw.upstream.route)
            gw2 = G.Gateway(td, "http://127.0.0.1:7897", 50100, False, listen=False)
            self.assertEqual(gw2.upstream.route, ("http", "127.0.0.1", 7897))

    def test_system_proxy_shape(self):
        spec = G.system_proxy()
        if spec is None:
            self.skipTest("本机无系统代理")
        self.assertTrue(spec.startswith(("http://", "socks5://")), spec)


class TestDecompress(unittest.TestCase):

    def test_identity_gzip_deflate(self):
        import gzip
        import zlib
        plain = b'{"a":1}'
        co = zlib.compressobj(zlib.Z_DEFAULT_COMPRESSION, zlib.DEFLATED,
                              -zlib.MAX_WBITS)          # 裸 deflate
        raw_deflate = co.compress(plain) + co.flush()
        self.assertEqual(G._decompress(plain, ""), plain)
        self.assertEqual(G._decompress(gzip.compress(plain), "gzip"), plain)
        self.assertEqual(G._decompress(raw_deflate, "deflate"), plain)
        self.assertEqual(G._decompress(plain, "gzip"), plain)   # 坏 gzip → 原样


class TestCert(unittest.TestCase):

    def test_ensure_ca_and_leaf(self):
        with tempfile.TemporaryDirectory() as td:
            certs = os.path.join(td, "certs")
            ca_cert, ca_key, ca_path = G.ensure_ca(certs)
            self.assertTrue(os.path.isfile(ca_path))
            issuer = G.LeafIssuer(certs, ca_cert, ca_key)
            crt = issuer.certfile_for("daily-cloudcode-pa.googleapis.com")
            self.assertTrue(os.path.isfile(crt))
            self.assertEqual(crt, issuer.certfile_for(
                "daily-cloudcode-pa.googleapis.com"))     # 命中缓存
            # 两次 ensure_ca 应复用同一张 CA（<30 天到期才重签）
            _, _, ca_path2 = G.ensure_ca(certs)
            self.assertEqual(ca_path, ca_path2)


class TestHealthAndReuse(unittest.TestCase):
    """health 探活 + 复用（单网关不变量）。"""

    def test_probe_and_health(self):
        with tempfile.TemporaryDirectory() as td:
            gw = G.Gateway(td, "direct", 0, False)       # port=0 → 随机端口
            t = threading.Thread(target=gw.serve_forever, daemon=True)
            t.start()
            try:
                info = G.probe_gateway(gw.port, timeout=3)
                self.assertIsNotNone(info, "health 接口无响应")
                self.assertTrue(info["ok"])
                self.assertEqual(info["service"], "agy-gateway")
                self.assertEqual(info["port"], gw.port)
                self.assertIn("ca", info)
            finally:
                gw.stop()
            self.assertIsNone(G.probe_gateway(gw.port, timeout=1))

    def test_child_env_quoting_and_absoluteness(self):
        with tempfile.TemporaryDirectory() as td:
            gw = G.Gateway(td, "direct", 50100, False, listen=False)
            env = gw.child_env()
            self.assertEqual(env[G.ENV_PROXY], "http://127.0.0.1:50100")
            self.assertEqual(env[G.ENV_NOPROXY], "localhost,127.0.0.1,::1")
            self.assertEqual(env[G.ENV_NOAICODE], "0")
            self.assertTrue(os.path.isabs(env[G.ENV_CA]))
            self.assertTrue(os.path.isfile(env[G.ENV_CA]))
            quoted = G._shq("/tmp/Application Support/x")
            self.assertEqual(quoted, "'/tmp/Application Support/x'")

    def test_relaxed_cert_switches_var(self):
        with tempfile.TemporaryDirectory() as td:
            gw = G.Gateway(td, "direct", 50100, True, listen=False)
            env = gw.child_env()
            self.assertNotIn(G.ENV_CA, env)
            self.assertEqual(env[G.ENV_STRICT], "false")


class TestShellBlock(unittest.TestCase):

    def test_block_is_substituted_and_idempotent_shape(self):
        block = (G.SHELL_BLOCK_TMPL
                 .replace("__GW__", "/x/agy_launcher.py")
                 .replace("__DATA__", "/y/data")
                 .replace("__PORT__", "50100")
                 .replace("__PY__", "python3"))
        self.assertNotIn("__", block)
        self.assertIn("nc -z 127.0.0.1", block)
        self.assertIn("eval", block)
        self.assertTrue(block.startswith("# >>> agy-launcher"))
        self.assertIn("# <<< agy-launcher <<<", block)


if __name__ == "__main__":
    unittest.main(verbosity=2)