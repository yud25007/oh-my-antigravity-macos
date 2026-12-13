#!/usr/bin/env python3
"""在伪终端(pty)里跑 agy，抓取真实终端渲染输出。

用法：
  pty_run.py [--cols 120] [--rows 32] [--wait 12] [--send "文本" --delay 3]
             [--keys "Enter,C-c"] [--plain] -- <cmd...>
"""
import argparse, os, pty, re, select, subprocess, sys, time, fcntl, termios, struct


def run(cols, rows, wait, sends, plain, cmd):
    mfd, sfd = pty.openpty()
    fcntl.ioctl(sfd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    env = dict(os.environ)
    p = subprocess.Popen(cmd, stdin=sfd, stdout=sfd, stderr=sfd, env=env,
                         close_fds=True, start_new_session=True)
    os.close(sfd)
    buf = bytearray()
    t0 = time.time()
    sent = 0
    next_at = t0 + (sends[0][1] if sends else 0)
    deadline = t0 + wait
    idle_since = None
    while time.time() < deadline:
        remaining = deadline - time.time()
        if sent < len(sends):
            remaining = min(remaining, max(0.05, next_at - time.time()))
        r, _, _ = select.select([mfd], [], [], max(0.05, min(0.5, remaining)))
        if r:
            try:
                chunk = os.read(mfd, 65536)
            except OSError:
                break
            if not chunk:
                break
            buf.extend(chunk)
            idle_since = time.time()
        now = time.time()
        if sent < len(sends) and now >= next_at:
            text, offset = sends[sent]
            payload = (text + "\r").encode()
            try:
                os.write(mfd, payload)
            except OSError:
                pass
            sent += 1
            next_at = now + offset
        if p.poll() is not None and idle_since and now - idle_since > 0.6:
            break
    try:
        while True:
            rr, _, _ = select.select([mfd], [], [], 0.1)
            if not rr:
                break
            c = os.read(mfd, 65536)
            if not c:
                break
            buf.extend(c)
    except OSError:
        pass
    try:
        p.terminate()
        p.wait(timeout=3)
    except Exception:
        try:
            p.kill()
        except Exception:
            pass
    os.close(mfd)
    raw = bytes(buf)
    if plain:
        txt = raw.decode("utf-8", "replace")
        txt = re.sub(r"\x1b\][0-9];[^\x07]*(\x07|\x1b\\)", "", txt)   # OSC
        txt = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", txt)            # CSI
        txt = re.sub(r"\x1b[()=>#][0-9A-Za-z]", "", txt)               # charset
        txt = re.sub(r"\x1b[@-Z\\-_]", "", txt)
        txt = txt.replace("\r\n", "\n").replace("\r", "\n")
        txt = re.sub(r"\n{3,}", "\n\n", txt)
        sys.stdout.write(txt)
    else:
        sys.stdout.write(raw.decode("utf-8", "replace"))
    return p.returncode


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cols", type=int, default=120)
    ap.add_argument("--rows", type=int, default=34)
    ap.add_argument("--wait", type=float, default=14.0)
    ap.add_argument("--send", action="append", default=[],
                    help='"文本@延迟秒"，可重复')
    ap.add_argument("--plain", action="store_true")
    ap.add_argument("cmd", nargs=argparse.REMAINDER)
    a = ap.parse_args(sys.argv[1:])
    cmd = a.cmd[1:] if a.cmd and a.cmd[0] == "--" else a.cmd
    sends = []
    for s in a.send:
        if "@" in s:
            text, off = s.rsplit("@", 1)
            sends.append((text, float(off)))
        else:
            sends.append((s, 4.0))
    return run(a.cols, a.rows, a.wait, sends, a.plain, cmd)


if __name__ == "__main__":
    sys.exit(main() or 0)