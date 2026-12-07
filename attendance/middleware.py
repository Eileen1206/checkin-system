"""閒置逾時：管理後台放著不動超過時限就自動登出。

只靠 SESSION_COOKIE_AGE 的話，cookie 過期後使用者會被默默踢回登入頁，
不知道發生什麼事。這裡自己記 last_activity，才能明確告訴他「因閒置過久
已自動登出」。

只對已登入的請求作用 —— LINE webhook、LIFF API、RFID 端點都是未登入的
csrf_exempt view，不受影響。
"""
import time

from django.conf import settings
from django.contrib.auth import logout
from django.shortcuts import redirect


SESSION_KEY = 'last_activity'


def idle_limit_seconds():
    return getattr(settings, 'ADMIN_SESSION_IDLE_SECONDS', 1800)


class IdleSessionTimeoutMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, 'user', None)
        if user is not None and user.is_authenticated:
            now = int(time.time())
            last = request.session.get(SESSION_KEY)
            limit = idle_limit_seconds()

            if last is not None and now - last > limit:
                logout(request)
                return redirect(f"{settings.LOGIN_URL}?timeout=1")

            request.session[SESSION_KEY] = now

        return self.get_response(request)
