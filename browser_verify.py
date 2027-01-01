"""Automated headless browser verification for video_tester using only the Python standard library.

    python browser_verify.py [--browser auto|edge|chrome|firefox] [--interop DIR] [--screenshots DIR]

Drives Chromium/Edge via Chrome DevTools Protocol (WebSocket) and Firefox via Marionette (TCP),
muted and unattended, against copied offline folders opened over file:// URLs.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

import generate_example
import media_info
import video_tester


# ---------------------------------------------------------------------------
# Minimal RFC 6455 WebSocket client (Python stdlib only) for CDP
# ---------------------------------------------------------------------------

class SimpleWebSocket:
    def __init__(self, ws_url: str, timeout: float = 20.0):
        assert ws_url.startswith("ws://"), f"Unsupported WS URL: {ws_url}"
        rest = ws_url[5:]
        host_port, _, path = rest.partition("/")
        path = "/" + path
        host, _, port_s = host_port.partition(":")
        port = int(port_s or 80)
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket handshake closed unexpectedly")
            resp += chunk
        header_bytes, self._buf = resp.split(b"\r\n\r\n", 1)
        if b"101" not in header_bytes.splitlines()[0]:
            raise ConnectionError(f"WebSocket upgrade failed: {header_bytes.decode(errors='replace')}")
        expected = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        if expected.encode("ascii") not in header_bytes:
            raise ConnectionError("WebSocket Sec-WebSocket-Accept mismatch")

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise ConnectionError("WebSocket closed during read")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", n))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", n))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def recv_text(self) -> str:
        chunks: list[bytes] = []
        while True:
            b1, b2 = self._read_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else b""
            data = self._read_exact(length)
            if masked:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
            if opcode == 0x8:
                raise ConnectionError("WebSocket close frame received")
            if opcode == 0x9:  # ping -> pong
                self._send_pong(data)
                continue
            if opcode == 0xA:  # pong
                continue
            chunks.append(data)
            if fin:
                return b"".join(chunks).decode("utf-8")

    def _send_pong(self, payload: bytes) -> None:
        mask = os.urandom(4)
        hdr = bytes([0x8A, 0x80 | len(payload)]) + mask
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(hdr + masked)

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Chromium / Edge CDP Driver
# ---------------------------------------------------------------------------

def pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ChromiumDriver:
    def __init__(self, exe: Path, name: str):
        self.exe = exe
        self.name = name
        self.port = pick_free_port()
        self.tmp = tempfile.TemporaryDirectory(prefix="vt_cdp_", ignore_cleanup_errors=True)
        self.proc: subprocess.Popen | None = None
        self.ws: SimpleWebSocket | None = None
        self.version = ""
        self._msg_id = 0

    def __enter__(self) -> "ChromiumDriver":
        args = [
            str(self.exe),
            "--headless=new",
            "--disable-gpu",
            "--mute-audio",
            "--autoplay-policy=no-user-gesture-required",
            "--no-first-run",
            "--no-default-browser-check",
            "--window-size=1280,900",
            f"--user-data-dir={self.tmp.name}",
            f"--remote-debugging-port={self.port}",
            "about:blank",
        ]
        if sys.platform != "win32":
            args.insert(3, "--no-sandbox")
        self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        base = f"http://127.0.0.1:{self.port}"
        for _ in range(80):
            if self.proc.poll() is not None:
                raise RuntimeError(f"{self.name} exited early with code {self.proc.returncode}")
            try:
                with urllib.request.urlopen(f"{base}/json/version", timeout=0.5) as resp:
                    ver = json.loads(resp.read().decode())
                    self.version = ver.get("Browser", self.name)
                with urllib.request.urlopen(f"{base}/json/list", timeout=0.5) as resp:
                    pages = json.loads(resp.read().decode())
                page = next((p for p in pages if p.get("type") == "page" and p.get("webSocketDebuggerUrl")), None)
                if page:
                    self.ws = SimpleWebSocket(page["webSocketDebuggerUrl"])
                    self.cdp("Page.enable")
                    self.cdp("Runtime.enable")
                    self.cdp(
                        "Emulation.setDeviceMetricsOverride",
                        {"width": 1280, "height": 900, "deviceScaleFactor": 1, "mobile": False},
                    )
                    return self
            except Exception:
                time.sleep(0.2)
        raise RuntimeError(f"Timed out connecting to {self.name} CDP on port {self.port}")

    def __exit__(self, *exc):
        if self.ws:
            self.ws.close()
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=2)
        self.tmp.cleanup()

    def cdp(self, method: str, params: dict | None = None) -> dict:
        assert self.ws is not None
        self._msg_id += 1
        mid = self._msg_id
        self.ws.send_text(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self.ws.recv_text())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                return msg.get("result", {})

    def navigate(self, url: str) -> None:
        self.cdp("Page.navigate", {"url": url})
        self.wait_until("document.readyState === 'complete' && document.getElementById('stage') !== null", timeout=15)

    def eval_js(self, expr: str) -> Any:
        wrapped = f"(async () => {{ return ({expr}); }})()"
        res = self.cdp(
            "Runtime.evaluate",
            {"expression": wrapped, "awaitPromise": True, "returnByValue": True},
        )
        if "exceptionDetails" in res:
            raise RuntimeError(f"JS error: {res['exceptionDetails']}")
        return res.get("result", {}).get("value")

    def exec_js(self, body: str) -> Any:
        wrapped = f"(async () => {{ {body} }})()"
        res = self.cdp(
            "Runtime.evaluate",
            {"expression": wrapped, "awaitPromise": True, "returnByValue": True},
        )
        if "exceptionDetails" in res:
            raise RuntimeError(f"JS error: {res['exceptionDetails']}")
        return res.get("result", {}).get("value")

    def wait_until(self, condition_js: str, timeout: float = 12.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if self.eval_js(condition_js):
                    return
            except Exception:
                pass
            time.sleep(0.1)
        raise TimeoutError(f"Condition timed out after {timeout}s: {condition_js}")

    def screenshot(self, path: Path) -> None:
        res = self.cdp("Page.captureScreenshot", {"format": "png"})
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(base64.b64decode(res["data"]))


# ---------------------------------------------------------------------------
# Firefox Marionette Protocol v3 Driver (Python stdlib only)
# ---------------------------------------------------------------------------

class FirefoxDriver:
    def __init__(self, exe: Path):
        self.exe = exe
        self.name = "Firefox"
        self.port = pick_free_port()
        self.tmp = tempfile.TemporaryDirectory(prefix="vt_ff_", ignore_cleanup_errors=True)
        self.proc: subprocess.Popen | None = None
        self.sock: socket.socket | None = None
        self._buf = b""
        self._msg_id = 0
        self.version = ""

    def __enter__(self) -> "FirefoxDriver":
        (Path(self.tmp.name) / "user.js").write_text(
            f'user_pref("marionette.port", {self.port});\n'
            'user_pref("media.volume_scale", "0.0");\n'
            'user_pref("media.autoplay.default", 0);\n'
            'user_pref("security.fileuri.strict_origin_policy", false);\n',
            encoding="utf-8",
        )
        self.proc = subprocess.Popen(
            [str(self.exe), "--headless", "--marionette", "--no-remote", "-profile", self.tmp.name, "about:blank"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(80):
            if self.proc.poll() is not None:
                raise RuntimeError(f"Firefox exited early with code {self.proc.returncode}")
            try:
                s = socket.create_connection(("127.0.0.1", self.port), timeout=15.0)
                self.sock = s
                _hello = self._recv()
                session = self._cmd("WebDriver:NewSession", {"capabilities": {}})
                caps = session.get("capabilities", {})
                self.version = f"Firefox/{caps.get('browserVersion', 'unknown')}"
                self._cmd("WebDriver:SetWindowRect", {"width": 1280, "height": 900})
                return self
            except Exception:
                if self.sock:
                    self.sock.close()
                    self.sock = None
                time.sleep(0.25)
        raise RuntimeError(f"Timed out connecting to Firefox Marionette on port {self.port}")

    def __exit__(self, *exc):
        try:
            if self.sock:
                self._cmd("WebDriver:DeleteSession", {})
        except Exception:
            pass
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=2)
        self.tmp.cleanup()

    def _read_exact(self, n: int) -> bytes:
        assert self.sock is not None
        while len(self._buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise ConnectionError("Marionette socket closed")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _recv(self) -> Any:
        assert self.sock is not None
        while b":" not in self._buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("Marionette closed waiting for length")
            self._buf += chunk
        len_b, self._buf = self._buf.split(b":", 1)
        payload = self._read_exact(int(len_b.decode("ascii")))
        return json.loads(payload.decode("utf-8"))

    def _cmd(self, name: str, params: dict | None = None) -> Any:
        assert self.sock is not None
        self._msg_id += 1
        mid = self._msg_id
        raw = json.dumps([0, mid, name, params or {}]).encode("utf-8")
        self.sock.sendall(f"{len(raw)}:".encode("ascii") + raw)
        while True:
            msg = self._recv()
            if isinstance(msg, list) and len(msg) == 4 and msg[0] == 1 and msg[1] == mid:
                if msg[2] is not None:
                    raise RuntimeError(f"Marionette {name} error: {msg[2]}")
                return msg[3]

    def navigate(self, url: str) -> None:
        self._cmd("WebDriver:Navigate", {"url": url})
        self.wait_until("document.readyState === 'complete' && document.getElementById('stage') !== null", timeout=15)

    def eval_js(self, expr: str) -> Any:
        script = f"return ({expr});"
        res = self._cmd("WebDriver:ExecuteScript", {"script": script, "args": []})
        return res.get("value") if isinstance(res, dict) and "value" in res else res

    def exec_js(self, body: str) -> Any:
        # Use ExecuteAsyncScript so async operations / awaits resolve cleanly
        script = (
            "const __done = arguments[arguments.length - 1];"
            f"(async () => {{ try {{ const __v = await (async () => {{ {body} }})(); __done({{ok:true, v:__v}}); }}"
            " catch (e) { __done({ok:false, err: String(e && e.stack || e)}); } })();"
        )
        res = self._cmd("WebDriver:ExecuteAsyncScript", {"script": script, "args": []})
        val = res.get("value") if isinstance(res, dict) and "value" in res else res
        if not isinstance(val, dict) or not val.get("ok"):
            raise RuntimeError(f"Firefox JS error: {val}")
        return val.get("v")

    def wait_until(self, condition_js: str, timeout: float = 12.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if self.eval_js(condition_js):
                    return
            except Exception:
                pass
            time.sleep(0.1)
        raise TimeoutError(f"Condition timed out after {timeout}s: {condition_js}")

    def screenshot(self, path: Path) -> None:
        res = self._cmd("WebDriver:TakeScreenshot", {"full": False})
        data = res.get("value") if isinstance(res, dict) else res
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(base64.b64decode(data))


# ---------------------------------------------------------------------------
# Verification Scenarios
# ---------------------------------------------------------------------------

def assert_true(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def run_example_and_blinding_checks(drv, repo_root: Path, screenshots_dir: Path | None) -> dict[str, Any]:
    """Verify copied offline folder, blinding, delayed reveal, sync, stepping, wipe, side-by-side, zoom, loop, and missing frame."""
    report: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="vt_offline_") as tmp:
        tmp_path = Path(tmp)
        built_dir = tmp_path / "built_page"
        copied_dir = tmp_path / "moved_offline_copy"
        video_tester.build(repo_root / "example", built_dir, "Blind Video Comparison")
        # Copy generated folder to a brand-new path and delete original build to prove moved offline portability
        shutil.copytree(built_dir, copied_dir)
        shutil.rmtree(built_dir)

        url = (copied_dir / "index.html").resolve().as_uri()
        drv.navigate(url)
        drv.wait_until("document.getElementById('trialStatePill').textContent === 'Ready to vote'")

        # 1. Verify starts paused, sound off, zero encoder leakage before reveal
        init = drv.exec_js("""
            const allText = document.body.innerText;
            const attrText = [...document.querySelectorAll('*')].map(el =>
                [el.getAttribute('title'), el.getAttribute('alt'), el.getAttribute('aria-label')].filter(Boolean).join(' ')
            ).join(' ');
            return {
                playText: document.getElementById('playBtn').textContent,
                status: document.getElementById('statusText').textContent,
                question: document.getElementById('questionText').textContent,
                combined: allText + ' ' + attrText,
                trialCount: document.getElementById('trialSelect').options.length,
            };
        """)
        assert_true(init["playText"] == "Play", f"Expected initial paused state, got {init['playText']}")
        assert_true("Sound off" in init["status"], f"Expected sound off status, got {init['status']}")
        assert_true(init["trialCount"] == 3, f"Expected 3 trials in example, got {init['trialCount']}")
        assert_true("difference visible" in init["question"].lower(), f"Expected single-candidate prompt on trial 1, got {init['question']}")
        secret_names = ["synthetic-blur", "synthetic-blocks-band", "synthetic-band", "identical-copy", str(tmp_path)]
        for secret in secret_names:
            assert_true(secret not in init["combined"], f"Identity/path leaked before reveal: {secret}")
        report["zero_leak_before_reveal"] = "PASS"

        # 2. Enable session-wide Delayed reveal, lock Trial 1 as Tie ("No visible difference")
        drv.exec_js("""
            const cb = document.getElementById('delayedRevealToggle');
            cb.checked = true;
            cb.dispatchEvent(new Event('change'));
            const btns = [...document.getElementById('answerButtons').children];
            btns.find(b => b.textContent === 'No visible difference').click();
        """)
        t1_after = drv.exec_js("""
            return {
                pill: document.getElementById('trialStatePill').textContent,
                reveal: document.getElementById('revealBox').textContent,
                allText: document.body.innerText,
                disabledCount: [...document.getElementById('answerButtons').querySelectorAll('button')].filter(b => b.disabled).length,
            };
        """)
        assert_true("Locked (hidden)" in t1_after["pill"], f"Expected locked hidden state, got {t1_after}")
        assert_true("identical-copy" not in t1_after["allText"], "Encoder leaked while delayed reveal was enabled")
        assert_true(t1_after["disabledCount"] >= 3, "Answer buttons should lock after voting")

        # 3. Advance to Trial 2 (pan-fence @ low: 3 candidates) & test synchronization, cut stepping, wipe, side-by-side, zoom, loop
        drv.exec_js("document.getElementById('nextTrialBtn').click();")
        drv.wait_until("document.getElementById('trialSubtitle').textContent.includes('Trial 2 of 3') && document.getElementById('trialStatePill').textContent === 'Ready to vote'")

        # Step to frame 4 and capture Split-Wipe screenshot if requested
        drv.exec_js("""
            for (let i = 0; i < 4; i++) {
                document.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
            }
            document.dispatchEvent(new KeyboardEvent('keydown', { key: 'w', bubbles: true }));
        """)
        drv.wait_until("document.getElementById('readout').textContent.includes('frame 4/35') && document.getElementById('stage').classList.contains('mode-wipe')")

        # Verify wipe keyboard drag updates clip-path
        wipe_before = drv.eval_js("document.getElementById('wipeHandle').getAttribute('aria-valuenow')")
        drv.exec_js("""
            const h = document.getElementById('wipeHandle');
            h.focus();
            h.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', shiftKey: true, bubbles: true }));
        """)
        wipe_after = drv.eval_js("document.getElementById('wipeHandle').getAttribute('aria-valuenow')")
        assert_true(int(wipe_after) > int(wipe_before), f"Wipe handle did not move: {wipe_before} -> {wipe_after}")
        if screenshots_dir:
            drv.screenshot(screenshots_dir / "wipe_fence.png")

        # Switch to Side-by-Side + 400% zoom + verify locked pan/zoom + step across cut (17 -> 18 -> 19 -> 18 -> 17)
        drv.exec_js("""
            document.getElementById('modeSideBtn').click();
            document.getElementById('zoom4Btn').click();
            const scrub = document.getElementById('scrub');
            scrub.value = '17';
            scrub.dispatchEvent(new Event('input'));
        """)
        drv.wait_until("document.getElementById('readout').textContent.includes('frame 17/35')")

        cut_trace = []
        for key, expected_f in [("ArrowRight", 18), ("ArrowRight", 19), ("ArrowLeft", 18), ("ArrowLeft", 17)]:
            drv.exec_js(f"document.dispatchEvent(new KeyboardEvent('keydown', {{ key: '{key}', bubbles: true }}));")
            drv.wait_until(f"document.getElementById('readout').textContent.includes('frame {expected_f}/35')")
            snap = drv.exec_js("""
                const visibleImgs = [...document.querySelectorAll('.media-layer.visible img')];
                return {
                    count: visibleImgs.length,
                    srcs: visibleImgs.map(i => i.src.split('/').pop()),
                    transforms: visibleImgs.map(i => i.style.transform),
                    pixelated: document.getElementById('stage').classList.contains('pixelated'),
                    readout: document.getElementById('readout').textContent,
                };
            """)
            assert_true(snap["count"] == 2, f"Expected 2 visible views in side-by-side, got {snap['count']}")
            assert_true(
                snap["srcs"] == [f"{expected_f:06d}.png", f"{expected_f:06d}.png"],
                f"Frame mismatch across views at {expected_f}: {snap['srcs']}",
            )
            assert_true(snap["transforms"][0] == snap["transforms"][1], f"Zoom/pan not locked: {snap['transforms']}")
            assert_true(snap["pixelated"], "Expected sharp pixel inspection at 400% zoom")
            cut_trace.append(snap["srcs"][0])
            if screenshots_dir and key == "ArrowRight" and expected_f == 18:
                drv.screenshot(screenshots_dir / "side_zoom.png")
        report["exact_cut_stepping_and_locked_zoom"] = f"PASS ({' -> '.join(cut_trace)})"

        # Loop in/out across cut [16..20] and play
        drv.exec_js("""
            const scrub = document.getElementById('scrub');
            scrub.value = '16'; scrub.dispatchEvent(new Event('input'));
        """)
        drv.wait_until("document.getElementById('readout').textContent.includes('frame 16/35')")
        drv.exec_js("""
            document.getElementById('loopInBtn').click();
            const scrub = document.getElementById('scrub');
            scrub.value = '20'; scrub.dispatchEvent(new Event('input'));
        """)
        drv.wait_until("document.getElementById('readout').textContent.includes('frame 20/35')")
        drv.exec_js("""
            document.getElementById('loopOutBtn').click();
            const scrub = document.getElementById('scrub');
            scrub.value = '16'; scrub.dispatchEvent(new Event('input'));
        """)
        drv.wait_until("document.getElementById('readout').textContent.includes('frame 16/35')")
        drv.exec_js("document.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true }));")
        time.sleep(0.45)
        drv.exec_js("document.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true }));")
        loop_frame = int(drv.eval_js("document.getElementById('scrub').value"))
        assert_true(16 <= loop_frame <= 20, f"Loop playback escaped [16..20]: got {loop_frame}")
        report["loop_playback_over_cut"] = f"PASS (landed at F{loop_frame})"

        # Pin a timestamped observation and vote A on Trial 2
        drv.exec_js("""
            document.getElementById('zoomFitBtn').click();
            const note = document.getElementById('noteInput');
            note.value = 'Visible softness on picket fence edges';
            document.getElementById('addNoteBtn').click();
            const btns = [...document.getElementById('answerButtons').children];
            btns.find(b => b.textContent === 'A').click();
        """)

        # Advance to Trial 3 (pan-fence @ medium: 2 candidates) and click Skip
        drv.exec_js("document.getElementById('nextTrialBtn').click();")
        drv.wait_until("document.getElementById('trialSubtitle').textContent.includes('Trial 3 of 3') && document.getElementById('trialStatePill').textContent === 'Ready to vote'")
        drv.exec_js("""
            const btns = [...document.getElementById('answerButtons').children];
            btns.find(b => b.textContent === 'Skip').click();
        """)

        # Confirm STILL zero encoder leakage before clicking Reveal all locked
        pre_reveal_text = drv.eval_js("document.body.innerText")
        for secret in secret_names:
            assert_true(secret not in pre_reveal_text, f"Leaked before delayed reveal: {secret}")

        # Trigger Reveal all locked and inspect exported JSON + TSV + Trial 2 revisit mapping stability
        drv.exec_js("document.getElementById('revealAllBtn').click();")
        drv.exec_js("document.getElementById('prevTrialBtn').click();")
        drv.wait_until("document.getElementById('trialSubtitle').textContent.includes('Trial 2 of 3')")
        if screenshots_dir:
            drv.exec_js("window.scrollTo(0, document.body.scrollHeight);")
            time.sleep(0.1)
            drv.screenshot(screenshots_dir / "revealed_summary.png")
            drv.exec_js("window.scrollTo(0, 0);")

        # Extract JSON export via clicking download? Instead inspect buildExportData via Blob URL hook or clipboard fallback!
        export_check = drv.exec_js("""
            let capturedJson = null;
            const origBlob = window.Blob;
            window.Blob = function(parts, opts) {
                if (opts && String(opts.type).includes('json')) capturedJson = parts.join('');
                return new origBlob(parts, opts);
            };
            document.getElementById('downloadJsonBtn').click();
            window.Blob = origBlob;
            const revealText = document.getElementById('revealBox').textContent;
            const summaryText = document.getElementById('summaryCounts').textContent;
            return { json: JSON.parse(capturedJson), revealText, summaryText };
        """)
        exp = export_check["json"]
        assert_true(exp["summary"]["scored_trials"] == 2, f"Expected 2 scored trials (1 tie + 1 vote), got {exp['summary']}")
        assert_true(exp["summary"]["no_visible_difference"] == 1, f"Expected 1 tie, got {exp['summary']}")
        assert_true(exp["summary"]["skips"] == 1, f"Expected 1 skip (distinct from tie), got {exp['summary']}")
        assert_true(exp["summary"]["invalid_excluded"] == 0, f"Expected 0 invalid, got {exp['summary']}")
        t2 = exp["trials"][1]
        assert_true(t2["choice_label"] == "A", f"Expected choice A on trial 2, got {t2}")
        assert_true(t2["choice_encoder"] == t2["letter_mapping"]["A"], "choice_encoder did not match actual shuffled mapping for A!")
        assert_true(t2["choice_encoder"] in export_check["revealText"], "Revealed UI text did not match exported identity")
        assert_true("picket fence" in t2["note"], f"Observation missing from export: {t2}")
        report["blind_voting_delayed_reveal_export"] = "PASS"
        report["sample_export"] = exp

        # 4. Runtime missing frame check (delete frame 5 of candidate v001 in copied folder)
        missing_target = copied_dir / "assets" / "s002" / "v001" / "000005.png"
        assert_true(missing_target.is_file(), f"Expected frame asset at {missing_target}")
        missing_target.unlink()

        drv.navigate(url)
        drv.wait_until("document.getElementById('trialStatePill').textContent === 'Ready to vote'")
        drv.exec_js("document.getElementById('nextTrialBtn').click();")
        drv.wait_until("document.getElementById('trialSubtitle').textContent.includes('Trial 2 of 3') && document.getElementById('trialStatePill').textContent === 'Ready to vote'")
        # Switch through all candidate letters at frame 5 so whichever letter maps to v001 triggers load error
        drv.exec_js("""
            const scrub = document.getElementById('scrub');
            scrub.value = '5';
            scrub.dispatchEvent(new Event('input'));
        """)
        time.sleep(0.25)
        drv.exec_js("""
            const btns = [...document.getElementById('versionButtons').children];
            for (const b of btns) {
                b.click();
                await new Promise(r => setTimeout(r, 80));
            }
        """)
        drv.wait_until("document.getElementById('trialStatePill').textContent.includes('Unscorable')", timeout=8)
        missing_state = drv.exec_js("""
            const votingDisabled = [...document.getElementById('answerButtons').querySelectorAll('button')]
                .filter(b => b.textContent !== 'Next trial ->')
                .every(b => b.disabled);
            return {
                pill: document.getElementById('trialStatePill').textContent,
                banners: document.getElementById('banners').innerText,
                votingDisabled,
            };
        """)
        assert_true(missing_state["votingDisabled"], f"Voting not disabled on missing frame: {missing_state}")
        assert_true("failed to load" in missing_state["banners"].lower(), f"Missing frame banner not shown: {missing_state}")
        report["runtime_missing_frame_detection"] = "PASS"

        # 5. Many-candidate reachability (>9 keys: 11 candidates -> A..K)
        many_clips = tmp_path / "many_clips" / "crowd"
        many_clips.mkdir(parents=True)
        (many_clips / "timing.json").write_text('{"fps_num": 24, "fps_den": 1}', encoding="utf-8")
        png_bytes = generate_example.encode_png_rgb(16, 12, bytes((40, 60, 80)) * (16 * 12))
        for name in ["original"] + [f"enc{i:02d}@low" for i in range(1, 12)]:
            d = many_clips / name
            d.mkdir()
            (d / "000000.png").write_bytes(png_bytes)
            (d / "000001.png").write_bytes(png_bytes)
        many_out = tmp_path / "many_page"
        video_tester.build(tmp_path / "many_clips", many_out, "11 Candidates")
        drv.navigate((many_out / "index.html").resolve().as_uri())
        drv.wait_until("document.getElementById('trialStatePill').textContent === 'Ready to vote'")
        # Cycle with ArrowUp from Original wraps to K (candidate 11, beyond number keys 1-9!)
        drv.exec_js("document.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp', bubbles: true }));")
        badge_k = drv.eval_js("document.getElementById('badgeLeft').textContent")
        btn_labels = drv.eval_js("[...document.getElementById('versionButtons').children].map(b => b.textContent)")
        assert_true(badge_k == "K" and "K" in btn_labels, f"Expected candidate K reachable beyond 1-9, got badge={badge_k}, labels={btn_labels}")
        report["over_9_candidates_reachable"] = "PASS"

    return report


def run_interop_checks(drv, interop_dir: Path) -> dict[str, Any]:
    """Verify real H.264/VP9/AV1/HEVC direct playback, drift recovery, mismatched duration, unsupported stream, and prepared PNG frames."""
    report: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="vt_interop_") as tmp:
        tmp_path = Path(tmp)

        # 1. Direct playback (codecs: H.264 + VP9 + AV1; hevc: H.265; mismatch: 1.0s vs 1.5s; unsupported: corrupt)
        direct_out = tmp_path / "direct_page"
        video_tester.build(interop_dir / "direct", direct_out, "Direct Interop")
        drv.navigate((direct_out / "index.html").resolve().as_uri())

        # Trial 1: codecs (x264, vp9, aom-av1 vs original.mp4)
        drv.wait_until("document.getElementById('stageOverlay').classList.contains('show') === false", timeout=12)
        codecs_state = drv.exec_js("""
            const vids = [...document.querySelectorAll('video')];
            return {
                pill: document.getElementById('trialStatePill').textContent,
                readout: document.getElementById('readout').textContent,
                videoCount: vids.length,
                dims: vids.map(v => `${v.videoWidth}x${v.videoHeight}`),
                allMuted: vids.every(v => v.muted && v.volume === 0),
                rvfc: 'requestVideoFrameCallback' in HTMLVideoElement.prototype,
                banners: document.getElementById('banners').innerText,
            };
        """)
        assert_true(codecs_state["pill"] == "Ready to vote", f"Direct H.264/VP9/AV1 failed preflight: {codecs_state}")
        assert_true(codecs_state["allMuted"], "Videos did not start muted")
        assert_true("approx." in codecs_state["readout"], f"Expected approximate label for video mode, got {codecs_state['readout']}")

        # Test direct playback in Wipe mode + candidate audio stays silent + drift recovery & unrecoverable invalidation
        drv.exec_js("""
            document.getElementById('modeWipeBtn').click();
            document.getElementById('origAudioBtn').click();
        """)
        cand_muted = drv.eval_js("[...document.querySelectorAll('video')].slice(1).every(v => v.muted && v.volume === 0)")
        assert_true(cand_muted, "Candidate audio was not kept silent when Original audio toggled on!")
        # Return to muted state for deterministic headless playback across hosts without audio devices
        drv.exec_js("""
            document.getElementById('origAudioBtn').click();
            document.getElementById('playBtn').click();
        """)
        drv.wait_until("document.getElementById('playBtn').textContent === 'Pause'", timeout=6)
        time.sleep(0.25)

        # Repeatedly inject a >1-frame drift (+0.30s) on candidate video 1 once resync settles
        for attempt in range(8):
            is_unscorable = drv.eval_js("document.getElementById('trialStatePill').textContent.includes('Unscorable')")
            if is_unscorable:
                break
            drv.exec_js("""
                const vids = [...document.querySelectorAll('video')];
                if (vids.length >= 2 && document.getElementById('playBtn').textContent === 'Pause') {
                    const target = Math.min(vids[1].duration - 0.05, vids[0].currentTime + 0.30);
                    vids[1].currentTime = target;
                }
            """)
            time.sleep(0.35)
        drift_state = drv.exec_js("""
            return {
                pill: document.getElementById('trialStatePill').textContent,
                banners: document.getElementById('banners').innerText,
                votingDisabled: [...document.getElementById('answerButtons').querySelectorAll('button')]
                    .filter(b => b.textContent !== 'Next trial ->')
                    .every(b => b.disabled),
            };
        """)
        assert_true("drift" in drift_state["banners"].lower() or "synchronization" in drift_state["banners"].lower(), f"Expected drift warning: {drift_state}")
        assert_true("Unscorable" in drift_state["pill"] and drift_state["votingDisabled"], f"Expected unrecoverable drift to mark trial unscorable: {drift_state}")
        report["direct_h264_vp9_av1_and_drift_recovery"] = f"PASS (rVFC={codecs_state['rvfc']}, dims={set(codecs_state['dims'])})"

        # Trial 2: direct HEVC (record actual browser capability honestly; if unsupported, verify cannot earn a vote)
        drv.exec_js("document.getElementById('nextTrialBtn').click();")
        drv.wait_until("document.getElementById('trialSubtitle').textContent.includes('hevc') && !document.getElementById('stageOverlay').classList.contains('show')", timeout=12)
        hevc_state = drv.exec_js("""
            const vids = [...document.querySelectorAll('video')];
            const voteBtns = [...document.getElementById('answerButtons').querySelectorAll('button')]
                .filter(b => b.textContent !== 'Next trial ->');
            return {
                pill: document.getElementById('trialStatePill').textContent,
                dims: vids.map(v => `${v.videoWidth}x${v.videoHeight}`),
                banners: document.getElementById('banners').innerText,
                votingDisabled: voteBtns.every(b => b.disabled),
            };
        """)
        if "Unscorable" in hevc_state["pill"]:
            assert_true(hevc_state["votingDisabled"], "Unsupported HEVC file was allowed to earn a vote!")
            report["direct_hevc"] = "UNSUPPORTED_BLOCKED_SAFELY (voting disabled, original inspectable)"
        else:
            report["direct_hevc"] = f"DECODED_NATIVELY ({hevc_state['dims']})"

        # Trial 3: mismatched duration (1.0s vs 1.5s)
        drv.exec_js("document.getElementById('nextTrialBtn').click();")
        drv.wait_until("document.getElementById('trialSubtitle').textContent.includes('mismatch') && !document.getElementById('stageOverlay').classList.contains('show')", timeout=12)
        mm_banners = drv.eval_js("document.getElementById('banners').innerText")
        assert_true("duration" in mm_banners.lower(), f"Expected duration mismatch warning, got: {mm_banners}")
        report["direct_duration_mismatch_warning"] = "PASS"

        # Trial 4: deliberately unsupported / corrupt stream
        drv.exec_js("document.getElementById('nextTrialBtn').click();")
        drv.wait_until("document.getElementById('trialSubtitle').textContent.includes('unsupported') && !document.getElementById('stageOverlay').classList.contains('show')", timeout=12)
        unsup = drv.exec_js("""
            const vids = [...document.querySelectorAll('video')];
            const voteBtns = [...document.getElementById('answerButtons').querySelectorAll('button')]
                .filter(b => b.textContent !== 'Next trial ->');
            return {
                pill: document.getElementById('trialStatePill').textContent,
                origReady: vids[0] && vids[0].videoWidth > 0,
                votingDisabled: voteBtns.every(b => b.disabled),
                banners: document.getElementById('banners').innerText,
            };
        """)
        assert_true(unsup["origReady"], "Original should remain inspectable when candidate fails decode")
        assert_true("Unscorable" in unsup["pill"] and unsup["votingDisabled"], f"Unsupported file could earn a vote: {unsup}")
        report["unsupported_file_cannot_earn_vote"] = "PASS"

        # 2. Prepared exact PNG frames decoded from H.264, VP9, AV1, AND HEVC
        frames_out = tmp_path / "frames_page"
        video_tester.build(interop_dir / "frames", frames_out, "Prepared Frames (H.264/VP9/AV1/HEVC)")
        drv.navigate((frames_out / "index.html").resolve().as_uri())
        drv.wait_until("document.getElementById('trialStatePill').textContent === 'Ready to vote'")
        frames_state = drv.exec_js("""
            const btns = [...document.getElementById('versionButtons').children];
            return {
                count: btns.length,
                readout: document.getElementById('readout').textContent,
                pill: document.getElementById('trialStatePill').textContent,
            };
        """)
        assert_true(frames_state["count"] == 5, f"Expected Original + 4 codecs (H.264/VP9/AV1/HEVC), got {frames_state}")
        assert_true("(exact)" in frames_state["readout"], f"Expected exact frame readout, got {frames_state}")
        report["prepared_frames_h264_vp9_av1_hevc"] = "PASS (5/5 versions exact-frame ready)"

    return report


def detect_browsers(choice: str) -> list[tuple[str, Path]]:
    candidates: list[tuple[str, list[str]]] = [
        (
            "edge",
            [
                r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
                "/usr/bin/microsoft-edge",
            ],
        ),
        (
            "chrome",
            [
                r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
                "/usr/bin/google-chrome",
                "/usr/bin/chromium",
                "/usr/bin/chromium-browser",
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            ],
        ),
        (
            "firefox",
            [
                r"C:\Program Files\Mozilla Firefox\firefox.exe",
                "/usr/bin/firefox",
                "/Applications/Firefox.app/Contents/MacOS/firefox",
            ],
        ),
    ]
    found: list[tuple[str, Path]] = []
    for name, paths in candidates:
        if choice != "auto" and choice != name:
            continue
        for p in paths:
            path = Path(p)
            if path.is_file():
                found.append((name, path))
                break
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--browser", choices=["auto", "edge", "chrome", "firefox"], default="auto")
    parser.add_argument("--interop", type=Path, help="optional folder with direct/ and frames/ real-encoder clips")
    parser.add_argument("--screenshots", type=Path, help="optional folder to save rendered PNG screenshots")
    parser.add_argument("--save-export", type=Path, help="optional path to write a sample result export JSON")
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parent
    browsers = detect_browsers(args.browser)
    if not browsers:
        print(f"No matching browser binary found for --browser={args.browser}", file=sys.stderr)
        return 1

    all_reports: dict[str, Any] = {}
    saved_export = False
    for kind, exe in browsers:
        driver_ctx = FirefoxDriver(exe) if kind == "firefox" else ChromiumDriver(exe, kind)
        with driver_ctx as drv:
            print(f"=== Verifying {drv.version} ({exe}) ===")
            shots = args.screenshots if (args.screenshots and kind in ("edge", "chrome")) else None
            rep = run_example_and_blinding_checks(drv, repo_root, shots)
            if args.save_export and not saved_export and "sample_export" in rep:
                args.save_export.parent.mkdir(parents=True, exist_ok=True)
                args.save_export.write_text(json.dumps(rep["sample_export"], indent=2) + "\n", encoding="utf-8")
                saved_export = True
            rep_clean = {k: v for k, v in rep.items() if k != "sample_export"}
            if args.interop and args.interop.is_dir():
                rep_clean["interop"] = run_interop_checks(drv, args.interop)
            all_reports[drv.version] = rep_clean
            print(json.dumps(rep_clean, indent=2))

    print("\nALL BROWSER CHECKS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
