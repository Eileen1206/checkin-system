# -*- coding: utf-8 -*-
"""維護時段的排定與取消。

這一頁的網址被中介層放行，所以維護進行中也進得來 —— 不然就沒人能提早
把它關掉了。
"""
from datetime import datetime

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from ..models import MaintenanceWindow
from .base import require_group


def _parse_local(value):
    """<input type="datetime-local"> 的值 → 有時區的 datetime。"""
    for fmt in ('%Y-%m-%dT%H:%M', '%Y-%m-%d %H:%M'):
        try:
            return timezone.make_aware(datetime.strptime(value, fmt))
        except (TypeError, ValueError):
            continue
    return None


@login_required
@require_group('admin')
def maintenance(request):
    now = timezone.now()

    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'cancel':
            w = get_object_or_404(MaintenanceWindow, pk=request.POST.get('pk'))
            w.cancelled = True
            w.save(update_fields=['cancelled'])
            messages.success(request, '已取消這個維護時段')
            return redirect('dashboard:maintenance')

        if action == 'end_now':
            w = get_object_or_404(MaintenanceWindow, pk=request.POST.get('pk'))
            # 不是取消，是提早結束 —— 已經做過的維護要留在紀錄裡
            w.ends_at = timezone.now()
            w.save(update_fields=['ends_at'])
            messages.success(request, '維護已結束，系統恢復正常')
            return redirect('dashboard:maintenance')

        starts = _parse_local(request.POST.get('starts_at'))
        ends = _parse_local(request.POST.get('ends_at'))
        if not starts or not ends:
            messages.error(request, '請填寫開始與結束時間')
            return redirect('dashboard:maintenance')
        if ends <= starts:
            messages.error(request, '結束時間要晚於開始時間')
            return redirect('dashboard:maintenance')

        try:
            notice = max(int(request.POST.get('notice_hours') or 24), 0)
        except ValueError:
            notice = 24

        w = MaintenanceWindow.objects.create(
            starts_at=starts, ends_at=ends,
            reason=(request.POST.get('reason') or '').strip()[:100],
            notice_hours=notice, created_by=request.user,
        )
        messages.success(
            request,
            f'已排定 {timezone.localtime(w.starts_at):%-m/%-d %H:%M} 起的維護，'
            f'後台會提前 {notice} 小時開始預告')
        return redirect('dashboard:maintenance')

    windows = list(MaintenanceWindow.objects.all()[:20])
    for w in windows:
        w.state = ('cancelled' if w.cancelled else
                   'active' if w.is_active(now) else
                   'past' if w.ends_at <= now else
                   'upcoming' if w.is_upcoming(now) else 'scheduled')

    return render(request, 'attendance/maintenance.html', {
        'windows': windows,
        'current': MaintenanceWindow.current(now),
        'next_up': MaintenanceWindow.upcoming(now),
        'now_local': timezone.localtime(now),
    })
