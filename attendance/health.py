# -*- coding: utf-8 -*-
"""健康檢查端點。

Railway 用它判斷新容器能不能接流量 —— 通過之前舊容器繼續服務，
部署的切換空窗就幾乎不存在。所以這支要「真的能服務才回 200」，
光是行程活著不算。

刻意保持便宜：只打一次資料庫，不碰 LINE、不碰外部服務。
外部服務掛掉不該讓整個網站被判定為不健康。
"""
from django.db import connection
from django.http import JsonResponse
from django.views.decorators.cache import never_cache


@never_cache
def healthz(request):
    try:
        with connection.cursor() as cur:
            cur.execute('SELECT 1')
            cur.fetchone()
    except Exception as exc:
        return JsonResponse(
            {'ok': False, 'db': False, 'error': exc.__class__.__name__},
            status=503)
    return JsonResponse({'ok': True, 'db': True})
