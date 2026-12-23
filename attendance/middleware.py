"""中介層：閒置逾時登出、維護模式。"""
import time

from django.conf import settings
from django.contrib.auth import logout
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone


SESSION_KEY = 'last_activity'


# ═════════════════════ 閒置逾時 ═════════════════════
#
# 只靠 SESSION_COOKIE_AGE 的話，cookie 過期後使用者會被默默踢回登入頁，
# 不知道發生什麼事。這裡自己記 last_activity，才能明確告訴他「因閒置過久
# 已自動登出」。
#
# 原本以為「LIFF、webhook、RFID 都是未登入的請求，不受影響」—— 那是錯的。
# 判斷依據是「這個瀏覽器有沒有帶後台的 session cookie」，不是「這個網址
# 需不需要登入」。老闆在同一台機器登過後台，之後：
#   LIFF 頁面  → 員工收到的連結在他手機上沒事，但老闆自己測就被導去登入頁
#   RFID 看板  → 店內電腦登過後台，閒置半小時後所有刷卡都變成 302，
#                而且是靜靜地失敗，沒有人會發現
# 所以這幾條路徑整個跳過：不導向，也不更新 last_activity（否則看板一直
# 輪詢就會把老闆的 session 永遠續命，閒置逾時等於沒有）。

IDLE_EXEMPT_PREFIXES = (
    '/liff/',                   # 員工端網頁，不需要後台身分
    '/attendance/webhook/',     # LINE 推來的
    '/dashboard/rfid/',         # 店內刷卡看板與其端點
    '/healthz',                 # 健康檢查
)


def idle_limit_seconds():
    return getattr(settings, 'ADMIN_SESSION_IDLE_SECONDS', 1800)


class IdleSessionTimeoutMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path.startswith(IDLE_EXEMPT_PREFIXES):
            return self.get_response(request)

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


# ═════════════════════ 維護模式 ═════════════════════

# 維護期間仍要放行的路徑。少一條就可能把自己鎖在外面。
MAINTENANCE_ALLOW_PREFIXES = (
    '/healthz',             # 擋掉的話 Railway 會以為新容器壞了，部署直接失敗
    '/accounts/login/',     # 不放行的話維護完沒人進得來
    '/accounts/logout/',
    '/static/',
    '/dashboard/maintenance/',   # 關掉維護的那一頁
    '/admin/',
)

# 這兩類不能回 HTML：LINE 會一直重試、LIFF 會噴解析錯誤
MAINTENANCE_JSON_PREFIXES = ('/liff/', '/dashboard/rfid/checkin/')
MAINTENANCE_WEBHOOK_PREFIX = '/attendance/webhook/'


def _is_staff_user(user):
    return bool(
        user and user.is_authenticated
        and (user.is_superuser or user.groups.filter(name='admin').exists())
    )


class MaintenanceModeMiddleware:
    """維護時段內擋下所有人，只有 admin 與超級使用者照常進出。

    狀態不是一個開關，是從現在時間推算的 —— 忘了關也會自己結束。
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from .models import MaintenanceWindow

        path = request.path
        if path.startswith(MAINTENANCE_ALLOW_PREFIXES):
            return self.get_response(request)

        # 一次查完，頂部橫幅的 context processor 直接讀這兩個，不再查一次
        window, soon = MaintenanceWindow.relevant()
        request.maintenance_active = window
        request.maintenance_upcoming = soon

        if window is None:
            return self.get_response(request)

        if _is_staff_user(getattr(request, 'user', None)):
            return self.get_response(request)

        text = (f'系統維護中，預計 {timezone.localtime(window.ends_at):%H:%M} 恢復。'
                f'造成不便請見諒。')

        if path.startswith(MAINTENANCE_WEBHOOK_PREFIX):
            # 回 200，不然 LINE 會重試到維護結束再一次灌進來
            return _maintenance_line_reply(request, text)

        if path.startswith(MAINTENANCE_JSON_PREFIXES):
            # message 是給 RFID 讀卡機彈窗用的、error 是給 LIFF 的，兩個都帶
            return JsonResponse(
                {'ok': False, 'message': text, 'error': text, 'maintenance': True},
                status=503)

        resp = render(request, 'maintenance.html',
                      {'window': window, 'ends_at': window.ends_at}, status=503)
        resp['Retry-After'] = str(max(int(
            (window.ends_at - timezone.now()).total_seconds()), 1))
        return resp


def _maintenance_line_reply(request, text):
    """維護期間收到 LINE 事件：回覆一句話就好，不做任何處理。"""
    try:
        import json as _json
        from linebot.v3.messaging import (
            ApiClient, Configuration, MessagingApi, ReplyMessageRequest, TextMessage,
        )
        body = _json.loads(request.body.decode('utf-8') or '{}')
        token = (body.get('events') or [{}])[0].get('replyToken')
        if token:
            cfg = Configuration(access_token=settings.LINE_CHANNEL_ACCESS_TOKEN)
            with ApiClient(cfg) as api:
                MessagingApi(api).reply_message(ReplyMessageRequest(
                    reply_token=token, messages=[TextMessage(text=text)]))
    except Exception:
        pass        # 回不了訊息也要回 200，不能讓 LINE 重試堆積
    return HttpResponse('maintenance')
