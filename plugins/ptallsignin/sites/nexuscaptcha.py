"""NexusPHP「验证码签到」通用模块（自然 naturept.top 等）。

这类站点的 /attendance.php：
- 今天已签到：页面直接写「签到成功 … 本次签到获得 X 个魔力值」+ 日历，没有任何表单；
- 今天未签到：页面是一个带图片验证码的表单（hidden imagehash + 验证码输入框 + 提交按钮），
  验证码图片走 image.php?action=regimage&imagehash=…

所以流程是：GET 签到页 → 已签到就直接结束 → 否则解析表单与验证码图片 → MP OCR 识别 →
POST 表单 → 回读确认（验证码错就换一张重试，最多 3 轮）。
"""
from __future__ import annotations

import re
import json
import html as _html
from typing import Any, Mapping, Tuple
from urllib.parse import urljoin

SIGNED_WORDS = ("签到成功", "本次签到获得", "签到獲得", "簽到成功")
ALREADY_WORDS = ("今天已经签到", "今日已签到", "已经签到", "今天已签到")
CAPTCHA_WRONG_WORDS = ("验证码错误", "驗證碼錯誤", "验证码不正确", "验证码不对")
TURNSTILE_MARKS = ("cf-turnstile", "challenges.cloudflare.com/turnstile", "h-captcha", "hcaptcha.com")
TWOFA_MARKS = ("take2fa.php", "两步验证", "二次验证", "兩步驗證", "两步认证")
FORM_RE = re.compile(r"<form\b[^>]*>(.*?)</form>", re.IGNORECASE | re.DOTALL)
ACTION_RE = re.compile(r"""action\s*=\s*["']?([^"'>\s]+)""", re.IGNORECASE)
INPUT_RE = re.compile(r"<input\b[^>]*>", re.IGNORECASE)
ATTR_RE = re.compile(r"""([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""")
IMG_RE = re.compile(r"""<img\b[^>]*src\s*=\s*["']([^"']*image\.php[^"']*)["']""", re.IGNORECASE)
CAPTCHA_NAME_RE = re.compile(r"(imagestring|code|captcha|verify|seccode)", re.IGNORECASE)
BONUS_RE = re.compile(r"本次签到获得\s*([\d,]+)\s*个魔力值")
HOSTS = ("naturept.top", "yinghuapt.top", "vclib.online", "xloli.cc", "uhddolby.com")


def _decode(response: Any) -> str:
    """按 NexusPHP 常见编码解码（站点多为 GBK，但 headers 常写成 utf-8）。"""
    if response is None:
        return ""
    content = getattr(response, "content", None)
    if isinstance(content, bytes) and content:
        for encoding in ("utf-8", "gb18030", "gbk"):
            try:
                text = content.decode(encoding)
                if "签到" in text or "簽到" in text or "attendance" in text:
                    return text
            except Exception:
                continue
    return str(getattr(response, "text", "") or "")


def _attrs(tag: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for match in ATTR_RE.finditer(tag):
        name = match.group(1).lower()
        value = match.group(2)
        if value is None:
            value = match.group(3) if match.group(3) is not None else match.group(4) or ""
        found[name] = value
    return found


class NexusCaptcha:
    """NexusPHP 图片验证码签到。"""

    site_url = "naturept.top"

    @staticmethod
    def match(url: str) -> bool:
        try:
            from urllib.parse import urlparse
            host = (urlparse(str(url or "")).hostname or "").lower()
        except Exception:
            return False
        return any(host == item or host.endswith("." + item) for item in HOSTS)

    def _load(self, ctx: Any, url: str) -> str:
        response = ctx.get(url)
        return _decode(response)

    def signin(self, site: Mapping[str, Any], ctx: Any) -> Tuple[bool, str]:
        base = str(site.get("url") or "https://naturept.top").rstrip("/")
        target = urljoin(base + "/", "attendance.php")
        page = self._load(ctx, target)
        if not page:
            return False, "签到失败：打不开签到页"
        if "login.php" in page and "签到" not in page:
            return False, "签到失败：Cookie 已失效"
        if any(word in page for word in SIGNED_WORDS):
            return True, "今日已签到"
        # 站点把签到入口挡在浏览器挑战/二次验证后面时，直接给出可读结论，别在表单里空转
        if any(mark in page for mark in TURNSTILE_MARKS):
            return False, "签到需过 Cloudflare Turnstile 人机验证（需浏览器引擎或 Browserless）"
        if any(mark in page for mark in TWOFA_MARKS):
            return False, "签到页要求两步验证（take2fa），需先过一次 2FA 或信任本机"

        last_reason = ""
        for attempt in range(3):
            if attempt:
                page = self._load(ctx, target)
                if any(word in page for word in SIGNED_WORDS):
                    return True, "今日已签到"
            form, fields, captcha_name, image_url = self._parse_form(page, target)
            if not form:
                if any(word in page for word in ALREADY_WORDS):
                    return True, "今日已签到"
                # 没有验证码表单：有些站点的签到入口是页面 JS 直接 POST ajax.php
                ajax = self._try_ajax_signin(ctx, base, page)
                if ajax is not None:
                    return ajax
                return False, "签到失败：" + self._page_evidence(page)

            code = (ctx.ocr(image_url, referer=target) or "").strip() if image_url else ""
            if not code:
                last_reason = "OCR 没识别出验证码"
                continue
            fields[captcha_name] = code

            response = ctx.post(form, data=fields, headers={"Referer": target})
            body = _decode(response)
            if getattr(response, "status_code", 0) >= 400:
                last_reason = f"签到接口 HTTP {getattr(response, 'status_code', '无响应')}"
                continue
            if any(word in body for word in SIGNED_WORDS):
                match = BONUS_RE.search(body)
                if match:
                    return True, f"签到成功（本次获得 {match.group(1)} 个魔力值）"
                return True, "签到成功"
            if any(word in body for word in ALREADY_WORDS):
                return True, "今日已签到"
            if any(word in body for word in CAPTCHA_WRONG_WORDS):
                last_reason = "验证码错误"
                continue
            # 有的站点提交后返回空页/跳转：回读签到页确认
            after = self._load(ctx, target)
            if any(word in after for word in SIGNED_WORDS):
                return True, "签到成功"
            if any(word in after for word in ALREADY_WORDS):
                return True, "今日已签到"
            last_reason = "提交后未确认到签到成功"
        return False, f"签到失败：{last_reason or '未知原因'}"


    # ---------------- 兜底：ajax.php 直接签到 ----------------
    AJAX_ACTION_RE = re.compile(r"action\s*:\s*[\"']([A-Za-z0-9_]+)[\"']")
    SIGN_ACTION_RE = re.compile(r"(attend|sign|check|clock)", re.IGNORECASE)

    @classmethod
    def _ajax_actions(cls, page: str) -> list[str]:
        """从页面内联脚本里找出 ajax.php 的 action 名（排除补签那类）。"""
        found: list[str] = []
        for name in cls.AJAX_ACTION_RE.findall(page or ""):
            if not cls.SIGN_ACTION_RE.search(name):
                continue
            if "retro" in name.lower():      # 补签（retroactive）不是签到
                continue
            if name not in found:
                found.append(name)
        return found

    def _try_ajax_signin(self, ctx: Any, base: str, page: str):
        """页面里能看出签到走 ajax.php 时，直接调它（正常/已签都能覆盖）。"""
        actions = self._ajax_actions(page)
        if not actions:
            return None
        ajax_url = urljoin(base + "/", "ajax.php")
        last = ""
        for action in actions:
            response = ctx.post(ajax_url, data={"action": action},
                                headers={"Referer": urljoin(base + "/", "attendance.php")})
            body = _decode(response) or str(getattr(response, "text", "") or "")
            if getattr(response, "status_code", 0) >= 400:
                last = f"ajax {action}：HTTP {getattr(response, 'status_code', '无响应')}"
                continue
            try:
                payload = json.loads(body)
            except Exception:
                payload = None
            if isinstance(payload, dict):
                ret = str(payload.get("ret", payload.get("state", ""))).lower()
                message = str(payload.get("msg") or payload.get("message") or "")
                if ret in {"0", "true", "success"}:
                    return True, f"签到成功（{message}）" if message else "签到成功"
                if any(word in message for word in ALREADY_WORDS):
                    return True, "今日已签到"
                last = f"ajax {action}：{message or '返回失败'}"
                continue
            if any(word in body for word in SIGNED_WORDS):
                return True, "签到成功"
            last = f"ajax {action}：响应异常"
        return (False, f"签到失败：{last}") if last else None

    @staticmethod
    def _page_evidence(page: str) -> str:
        """没找到验证码表单时，把页面里有什么写清楚，方便下一轮定位。"""
        facts = [f"长度 {len(page)}"]
        for label, marker in (("form", "<form"), ("input", "<input"),
                              ("image.php", "image.php"), ("ajax.php", "ajax.php"),
                              ("立即签到", "立即签到"), ("签到", "签到")):
            count = page.count(marker)
            if count:
                facts.append(f"{label}×{count}")
        return "签到页既没有验证码表单也没有可识别的签到接口（" + "，".join(facts) + "）"

    @staticmethod
    def _parse_form(page: str, target: str) -> Tuple[str, dict[str, str], str, str]:
        """解析签到页里的验证码表单，返回 (action 绝对地址, 字段, 验证码字段名, 验证码图片地址)。"""
        for match in FORM_RE.finditer(page):
            block = match.group(1)
            inputs = INPUT_RE.findall(block)
            captcha_name = ""
            fields: dict[str, str] = {}
            for tag in inputs:
                attrs = _attrs(tag)
                name = attrs.get("name") or ""
                if not name:
                    continue
                if CAPTCHA_NAME_RE.search(name):
                    captcha_name = name
                    continue
                fields[name] = attrs.get("value", "")
            if not captcha_name:
                continue
            action = ACTION_RE.search(match.group(0))
            form_action = urljoin(target, action.group(1)) if action else target
            image = IMG_RE.search(block) or IMG_RE.search(page)
            # 页面里的 & 是 HTML 实体（&amp;），不反转义会拼出 404 的验证码地址，
            # 表现就是「OCR 没识别出验证码」，实际上图片压根没下下来。
            image_url = urljoin(target, _html.unescape(image.group(1))) if image else ""
            return form_action, fields, captcha_name, image_url
        return "", {}, "", ""
