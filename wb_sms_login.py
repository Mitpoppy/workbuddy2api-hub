"""Web-panel phone/SMS login for WorkBuddy.

The CodeBuddy OAuth page uses a JavaScript-driven OneID login widget.  This
module drives that page with a private headless Edge instance (CDP) while the
normal AccountPool login state is kept by the gateway.  Only the phone number
and the 6-digit SMS code are sent to the panel; the browser is isolated in a
temporary profile and is closed as soon as the login finishes.

Public entry point: :class:`SmsLoginManager`, owned by ``wb_proxy``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

import websocket


class SmsLoginError(RuntimeError):
    """A user-facing failure from the phone login flow."""


_PHONE_RE = re.compile(r"^1[3-9]\d{9}$")
_CODE_RE = re.compile(r"^\d{6}$")
_MAX_SESSIONS = 3
_SESSION_TTL = 12 * 60


def _find_edge():
    candidates = [
        os.environ.get("WB_SMS_LOGIN_BROWSER") or "",
        # Chrome is preferred: Edge exits immediately when the gateway runs as
        # the SYSTEM service account on Windows Server.
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        shutil.which("chrome") or "",
        shutil.which("msedge") or "",
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    raise SmsLoginError("未找到可用的 Chrome/Edge 浏览器，无法打开授权登录页")


def _free_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def _http_json(url, timeout=5):
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class _CDP:
    """Minimal Chrome DevTools Protocol client over websocket-client."""

    def __init__(self, ws_url):
        self.ws = websocket.create_connection(ws_url, timeout=45, suppress_origin=True)
        self._next = 0

    def send(self, method, params=None, timeout=45):
        self._next += 1
        ident = self._next
        self.ws.send(json.dumps({"id": ident, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        while time.time() < deadline:
            raw = self.ws.recv()
            if not raw:
                continue
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if msg.get("id") != ident:
                continue
            if "error" in msg:
                raise RuntimeError("%s: %s" % (method, msg["error"]))
            return msg.get("result") or {}
        raise TimeoutError(method)

    def eval(self, expression, await_promise=False):
        result = self.send(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": bool(await_promise),
            },
        )
        if "exceptionDetails" in result:
            raise RuntimeError("JS evaluation failed")
        return (result.get("result") or {}).get("value")

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


_JS_SUMMARY = r"""(() => {
  const txt = (el) => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
  const visible = (el) => !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
  return JSON.stringify({
    url: location.href,
    text: txt(document.body).slice(0, 1800),
    inputs: [...document.querySelectorAll('input')].filter(visible).map(el => ({type: el.type, placeholder: el.placeholder, value: el.type === 'checkbox' ? el.checked : el.value})),
    buttons: [...document.querySelectorAll('button,[role=button]')].filter(visible).map(el => ({text: txt(el).slice(0, 40), disabled: !!el.disabled}))
  });
})()"""


def _set_input_js(placeholder, value):
    return (
        "(() => { const input = [...document.querySelectorAll('input')].find(i => i.placeholder === %s);"
        " if (!input) return 'not found'; input.focus();"
        " const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;"
        " setter.call(input, %s);"
        " input.dispatchEvent(new Event('input', {bubbles: true}));"
        " input.dispatchEvent(new Event('change', {bubbles: true}));"
        " return input.value; })()"
        % (json.dumps(placeholder, ensure_ascii=False), json.dumps(value))
    )


def _wait_value(cdp, js, timeout=30.0, interval=0.45):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            value = cdp.eval(js)
        except Exception:
            value = None
        if value:
            return value
        time.sleep(interval)
    return None


class _EdgeSession:
    """One private headless browser bound to one pending CodeBuddy login."""

    def __init__(self, browser, auth_url, log=None):
        self.browser = browser
        self.auth_url = auth_url
        self.log = log or (lambda *a, **k: None)
        self.port = _free_port()
        self.profile = tempfile.mkdtemp(prefix="wb-sms-login-")
        self.proc = None
        self.cdp = None
        args = [
            browser,
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-sync",
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-default-apps",
            "--disable-extensions",
            "--disable-popup-blocking",
            "--disable-prompt-on-repost",
            "--metrics-recording-only",
            "--mute-audio",
            "--hide-scrollbars",
            "--window-size=1280,900",
            "--remote-debugging-port=%d" % self.port,
            "--user-data-dir=%s" % self.profile,
            "about:blank",
        ]
        creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creation,
        )
        self._connect()

    def _connect(self):
        deadline = time.time() + 20
        last_error = None
        while time.time() < deadline:
            try:
                pages = _http_json("http://127.0.0.1:%d/json/list" % self.port, timeout=2)
                page = next((p for p in pages if p.get("type") == "page"), None)
                if page and page.get("webSocketDebuggerUrl"):
                    self.cdp = _CDP(page["webSocketDebuggerUrl"])
                    self.cdp.send("Page.enable")
                    self.cdp.send("Network.enable")
                    return
            except Exception as exc:
                last_error = exc
            time.sleep(0.35)
        raise SmsLoginError("授权登录页启动超时，请稍后重试")

    def open_login(self):
        self.cdp.send("Page.navigate", {"url": self.auth_url})
        js = (
            "(() => { const txt = e => (e.innerText || e.textContent || '').trim();"
            " const phone = [...document.querySelectorAll('button')].find(e => txt(e) === '手机号' && (e.offsetWidth || e.offsetHeight || e.getClientRects().length));"
            " if (phone) { phone.click(); return 'clicked'; }"
            " const p = [...document.querySelectorAll('input')].find(i => i.placeholder === '请输入手机号');"
            " if (p) return 'ready';"
            " return ''; })()"
        )
        if not _wait_value(self.cdp, js, timeout=35.0):
            raise SmsLoginError("打开 CodeBuddy 登录页超时，请稍后重试")
        js_ready = (
            "(() => { const txt = e => (e.innerText || e.textContent || '').trim();"
            " const input = [...document.querySelectorAll('input')].find(i => i.placeholder === '请输入手机号');"
            " const btn = [...document.querySelectorAll('button')].find(e => txt(e).indexOf('获取验证码') !== -1);"
            " return !!(input && btn); })()"
        )
        if not _wait_value(self.cdp, js_ready, timeout=15.0):
            raise SmsLoginError("登录表单未就绪，请稍后重试")
        # The OneID widget renders before React finishes hydrating its handlers.
        # Give it a beat so the first input/click events are not dropped.
        time.sleep(1.2)

    def request_code(self, phone):
        js = (
            "(() => { const set = (ph, val) => { const el = [...document.querySelectorAll('input')].find(i => i.placeholder === ph);"
            " if (!el) return false; el.focus(); const s = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;"
            " s.call(el, val); el.dispatchEvent(new Event('input', {bubbles: true})); el.dispatchEvent(new Event('change', {bubbles: true})); return true; };"
            " if (!set('请输入手机号', %s)) return 'no-phone-input';"
            " const cb = [...document.querySelectorAll('input[type=checkbox]')].find(el => (el.offsetWidth || el.offsetHeight || el.getClientRects().length));"
            " if (cb && !cb.checked) cb.click();"
            " return 'filled'; })()"
            % json.dumps(phone)
        )
        if self.cdp.eval(js) != "filled":
            raise SmsLoginError("未找到手机号输入框")
        time.sleep(0.6)
        click_js = (
            "(() => { const txt = e => (e.innerText || e.textContent || '').trim();"
            " const visible = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);"
            " const btn = [...document.querySelectorAll('button,[role=button],.t-button,.oneid-react-button')].find(e => visible(e) && txt(e) === '获取验证码');"
            " if (!btn) return 'missing'; if (btn.disabled) return 'disabled'; btn.click(); return 'clicked'; })()"
        )
        clicked = self.cdp.eval(click_js)
        if clicked != "clicked":
            raise SmsLoginError("获取验证码按钮暂不可用")
        deadline = time.time() + 20.0
        last_info = None
        while time.time() < deadline:
            time.sleep(0.4)
            try:
                raw = self.cdp.eval(_JS_SUMMARY)
                info = json.loads(raw or "{}")
            except Exception:
                continue
            last_info = info
            text = info.get("text") or ""
            buttons = " ".join((b.get("text") or "") for b in (info.get("buttons") or []))
            # The OneID countdown is rendered as text in a button-like component
            # that is not always a native <button>; its visible label lives in
            # the page text even when the buttons array has no text entry.
            if "重新获取" in text or "重新获取" in buttons or "验证码已发送" in text or "验证码已发至" in text:
                match = re.search(r"重新获取\s*\((\d+)\)", text + " " + buttons)
                return int(match.group(1)) if match else 60
            for bad in ("验证码发送失败", "发送失败", "发送过于频繁", "操作过于频繁", "请求过于频繁",
                        "今日获取验证码次数已达上限", "安全验证", "人机验证", "captcha", "too many"):
                if bad in text:
                    self.log("sms send rejected page=%s" % json.dumps({"text": text[:500], "buttons": buttons[:200]}, ensure_ascii=False), level="WARN", tag="sms-login")
                    raise SmsLoginError("验证码发送失败：%s" % bad)
        if last_info:
            self.log("sms send timeout page=%s" % json.dumps({"url": last_info.get("url"), "text": (last_info.get("text") or "")[:700], "buttons": last_info.get("buttons")}, ensure_ascii=False), level="WARN", tag="sms-login")
        raise SmsLoginError("验证码发送超时，请稍后重试")

    def submit_code(self, code):
        js = _set_input_js("请输入验证码", code)
        if self.cdp.eval(js) != code:
            raise SmsLoginError("未找到验证码输入框")
        time.sleep(0.25)
        click_js = (
            "(() => { const txt = e => (e.innerText || e.textContent || '').trim();"
            " const visible = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);"
            " const btn = [...document.querySelectorAll('button,[role=button],.t-button,.oneid-react-button')].find(e => visible(e) && txt(e) === '登录');"
            " if (!btn) return 'missing'; if (btn.disabled) return 'disabled'; btn.click(); return 'clicked'; })()"
        )
        clicked = self.cdp.eval(click_js)
        if clicked != "clicked":
            raise SmsLoginError("登录按钮暂不可用")
        deadline = time.time() + 30.0
        error_words = ("验证码错误", "验证码已失效", "验证码已过期", "请重新获取", "验证码输入错误", "请输入正确的验证码", "验证失败", "账号暂不可用")
        while time.time() < deadline:
            time.sleep(0.5)
            try:
                raw = self.cdp.eval(_JS_SUMMARY)
                info = json.loads(raw or "{}")
            except Exception:
                continue
            text = info.get("text") or ""
            if "登录成功" in text or "返回 CLI" in text or "继续使用" in text:
                return True
            for word in error_words:
                if word in text:
                    raise SmsLoginError("验证失败：%s" % word)
        raise SmsLoginError("登录确认超时，请重新获取验证码")

    def close(self):
        if self.cdp is not None:
            self.cdp.close()
            self.cdp = None
        if self.proc is not None:
            try:
                creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                subprocess.run(
                    ["taskkill", "/PID", str(self.proc.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=creation,
                    timeout=8,
                )
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            self.proc = None
        for _ in range(4):
            try:
                shutil.rmtree(self.profile, ignore_errors=True)
                if not os.path.exists(self.profile):
                    break
            except Exception:
                pass
            time.sleep(0.25)


class SmsLoginManager:
    """Owns pending phone login sessions for the running WorkBuddy gateway."""

    def __init__(self, pool, log=None):
        self.pool = pool
        self.log = log or (lambda *a, **k: None)
        self._lock = threading.RLock()
        self._sessions = {}
        self._browser = None

    def _browser_path(self):
        if self._browser is None:
            self._browser = _find_edge()
        return self._browser

    def _cleanup_locked(self):
        now = time.time()
        for state, sess in list(self._sessions.items()):
            if now - sess.get("created", 0) > _SESSION_TTL:
                self._drop_locked(state)

    def _drop_locked(self, state, cancel_pool=False):
        sess = self._sessions.pop(state, None)
        if sess is not None:
            try:
                sess["edge"].close()
            except Exception:
                pass
        if cancel_pool:
            try:
                self.pool.cancel_login(state)
            except Exception:
                pass

    def _get(self, state):
        with self._lock:
            self._cleanup_locked()
            return self._sessions.get(state)

    def send_code(self, phone):
        phone = re.sub(r"[\s-]", "", str(phone or ""))
        if not _PHONE_RE.match(phone):
            raise SmsLoginError("请输入正确的 11 位中国大陆手机号")
        with self._lock:
            self._cleanup_locked()
            # Retire the oldest pending session when too many browsers are open.
            while len(self._sessions) >= _MAX_SESSIONS:
                oldest = min(self._sessions, key=lambda k: self._sessions[k].get("created", 0))
                self._drop_locked(oldest, cancel_pool=True)
        started = self.pool.start_login(realm="cn", platform="CLI")
        state = started.get("state") or ""
        auth_url = started.get("authUrl") or ""
        if not state or not auth_url:
            raise SmsLoginError("申请登录授权失败，请稍后重试")
        masked = phone[:3] + "****" + phone[-4:]
        self.log("sms login opening browser for %s (state=%s)" % (masked, state[:8]), level="INFO", tag="sms-login")
        edge = None
        try:
            edge = _EdgeSession(self._browser_path(), auth_url, log=self.log)
            edge.open_login()
            self.log("sms login form ready for %s (state=%s)" % (masked, state[:8]), level="INFO", tag="sms-login")
            retry_after = edge.request_code(phone)
        except Exception as exc:
            self.log("sms login request_code failed for %s (state=%s): %s" % (masked, state[:8], exc), level="WARN", tag="sms-login")
            if edge is not None:
                edge.close()
            try:
                self.pool.cancel_login(state)
            except Exception:
                pass
            raise
        with self._lock:
            self._sessions[state] = {
                "created": time.time(),
                "phone": phone,
                "edge": edge,
                "state": state,
            }
        self.log("sms login code requested for %s (state=%s)" % (masked, state[:8]), level="INFO", tag="sms-login")
        return {
            "ok": True,
            "state": state,
            "masked_phone": masked,
            "retry_after": int(retry_after),
            "message": "验证码已发送",
        }

    def verify_code(self, state, code):
        state = str(state or "").strip()
        code = re.sub(r"\s", "", str(code or ""))
        if not _CODE_RE.match(code):
            raise SmsLoginError("请输入 6 位短信验证码")
        sess = self._get(state)
        if not sess:
            raise SmsLoginError("登录会话已过期，请重新获取验证码")
        edge = sess["edge"]
        try:
            edge.submit_code(code)
        except SmsLoginError as exc:
            # A wrong code keeps the login session alive so the user can retry.
            self.log("sms login failed for %s: %s" % (sess["phone"][-4:], exc), level="WARN", tag="sms-login")
            raise
        except Exception as exc:
            with self._lock:
                self._drop_locked(state, cancel_pool=True)
            raise SmsLoginError("登录确认失败，请重新获取验证码") from exc
        result = {}
        for _ in range(10):
            result = self.pool.poll_login(state)
            if result.get("status") == "ok":
                break
            if result.get("status") in ("expired", "unknown", "error"):
                break
            time.sleep(1.0)
        if result.get("status") == "ok":
            account = result.get("account") or {}
            # 短信登录已知真实手机号：上游若返回带星号脱敏昵称，回写成完整手机号
            real_phone = str(sess.get("phone") or "").strip()
            acc_uid = str(account.get("uid") or "")
            if real_phone and acc_uid:
                obj = self.pool.get(acc_uid)
                if obj is not None and ("*" in (obj.nickname or "") or not obj.nickname):
                    obj.nickname = real_phone
                    if obj.path and os.path.exists(os.path.dirname(obj.path)):
                        try:
                            obj.save(os.path.dirname(obj.path))
                        except Exception:
                            pass
                    account = obj.public()
            with self._lock:
                # pool.poll_login already popped its own login record; only close
                # the browser here.
                self._drop_locked(state, cancel_pool=False)
            self.log("sms login succeeded: uid=%s nickname=%s" % (str(account.get("uid") or "")[:8], account.get("nickname") or ""), level="INFO", tag="sms-login")
            return {"ok": True, "account": account, "message": "登录成功，账号已加入池"}
        with self._lock:
            self._drop_locked(state, cancel_pool=True)
        raise SmsLoginError(result.get("message") or "登录授权未完成，请重新获取验证码")

    def cancel(self, state):
        state = str(state or "").strip()
        with self._lock:
            sess = self._sessions.pop(state, None)
        if sess is not None:
            try:
                sess["edge"].close()
            except Exception:
                pass
            try:
                self.pool.cancel_login(state)
            except Exception:
                pass
            self.log("sms login cancelled (state=%s)" % state[:8], level="INFO", tag="sms-login")
            return {"ok": True, "cancelled": True}
        return {"ok": True, "cancelled": False}
