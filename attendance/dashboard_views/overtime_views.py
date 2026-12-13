# -*- coding: utf-8 -*-
"""加班審核：一頁處理完一個月的加班與工時異議。

為什麼要獨立一頁：審核加班的依據是「那天幾點上下班」，但原本待處理事項
上的加班卡片只有姓名、日期、時數 —— 判斷要用的打卡時間根本不在畫面上，
得另外開薪資明細才看得到。加上未申請的只在薪資明細、已申請的只在待處理，
兩種東西分在兩個地方，月結前沒有任何一頁能告訴你「加班這塊處理完了」。

這頁把三種東西收在一起：
    員工申請的（待審核）、沒人申請但有超時的、對工時提出的異議。
清空這一頁 = 這個月的加班可以結了。

資料走 reports.weekly.build_rows()，與出勤週表共用同一套工時與加班判定，
不另外寫一份算法。查詢次數固定，不隨人數成長。
"""
from datetime import date, datetime

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.utils import timezone

from ..models import AttendanceDispute, Employee, OvertimeRequest
from ..utils import overtime as ot_utils, payroll
from .base import require_group

SHOW_CHOICES = ('todo', 'done', 'all')

# 影響判斷的異常：這幾種要標在行上，其他的不吵
ROW_FLAG = {
    'late':    '遲到',
    'missing': '漏打卡',
}


def _month(request, today):
    try:
        year = int(request.GET.get('year', today.year))
        month = int(request.GET.get('month', today.month))
        date(year, month, 1)
    except (TypeError, ValueError):
        return today.year, today.month
    if not 1 <= month <= 12 or not 2000 <= year <= 2100:
        return today.year, today.month
    return year, month


def _punch_map(employee, d):
    from ..models import AttendanceRecord
    from django.utils.timezone import localtime
    out = {}
    for r in AttendanceRecord.objects.filter(
            employee=employee, timestamp__date=d).order_by('timestamp'):
        out.setdefault(r.record_type, {'id': r.pk,
                                       'time': localtime(r.timestamp).strftime('%H:%M')})
    return [{'key': k, 'label': lbl, **out.get(k, {'id': None, 'time': None})}
            for k, lbl in (('clock_in', '上班'), ('break_start', '午休始'),
                           ('break_end', '午休末'), ('clock_out', '下班'))]


@login_required
@require_group('admin', 'finance')
def overtime_review(request):
    from reports.weekly import build_rows, month_days

    today = timezone.localdate()
    year, month = _month(request, today)
    days = [d for d in month_days(year, month) if d <= today]
    show = request.GET.get('show', 'todo')
    if show not in SHOW_CHOICES:
        show = 'todo'

    employees = list(Employee.tracked.select_related('user').order_by('employee_id'))

    groups, todo_days, todo_minutes = [], 0, 0
    if days:
        rows, _day_minutes, _holidays = build_rows(employees, days, today)
        reqs = {
            (r.employee_id, r.date): r
            for r in OvertimeRequest.objects.filter(
                employee__in=employees, date__range=(days[0], days[-1]))
        }

        for row in rows:
            emp = row['emp']
            items, g_todo, g_minutes = [], 0, 0
            for c in row['cells']:
                if c['ot_minutes'] <= 0:
                    continue
                req = reqs.get((emp.pk, c['date']))
                # 零頭不吵：未達門檻又沒人動過的，不該佔住審核清單
                if req is None and not payroll.worth_filing(c['ot_minutes']):
                    continue

                status = req.status if req else 'none'
                is_todo = status in ('none', OvertimeRequest.STATUS_PENDING)
                if show == 'todo' and not is_todo:
                    continue
                if show == 'done' and is_todo:
                    continue

                items.append({
                    'date': c['date'],
                    'weekday': '一二三四五六日'[c['date'].weekday()],
                    'cls': c['cls'],
                    'punches': c['punches'],
                    'work_hm': payroll.fmt_hm(c['minutes']),
                    'ot_minutes': c['ot_minutes'],
                    'ot_hm': c['ot_hm'],
                    'status': status,
                    'approved_hm': (payroll.fmt_hm(req.minutes)
                                    if req and status == OvertimeRequest.STATUS_APPROVED
                                    else ''),
                    'trimmed': bool(req and status == OvertimeRequest.STATUS_APPROVED
                                    and req.minutes < c['ot_minutes']),
                    'flag': ROW_FLAG.get(c['status'], ''),
                    'late_minutes': c['late_minutes'],
                    'is_todo': is_todo,
                })
                if is_todo:
                    g_todo += 1
                    g_minutes += c['ot_minutes']

            if items:
                groups.append({
                    'emp': emp,
                    'items': items,
                    'todo': g_todo,
                    'todo_hm': payroll.fmt_hm(g_minutes),
                })
                todo_days += g_todo
                todo_minutes += g_minutes

    # 更早月份還沒處理的申請：不主動浮上來的話會一直沉在底下
    older = OvertimeRequest.objects.filter(
        status=OvertimeRequest.STATUS_PENDING,
        date__lt=date(year, month, 1)).count()

    disputes = list(
        AttendanceDispute.objects
        .filter(status=AttendanceDispute.STATUS_PENDING)
        .select_related('employee__user').order_by('date'))
    for dp in disputes:
        dp.punch_list = _punch_map(dp.employee, dp.date)
        _cls, dp.ot_minutes = payroll.overtime_minutes(dp.employee, dp.date)
        dp.ot_hm = payroll.fmt_hm(dp.ot_minutes) if dp.ot_minutes else '—'

    return render(request, 'attendance/overtime_review.html', {
        'year': year,
        'month': month,
        'show': show,
        'groups': groups,
        'todo_days': todo_days,
        'todo_hm': payroll.fmt_hm(todo_minutes),
        'older': older,
        'older_month': date(year, month, 1),
        'disputes': disputes,
        'years': list(range(today.year - 2, today.year + 1)),
        'months': list(range(1, 13)),
        'threshold': payroll.filing_threshold_minutes(),
    })


@login_required
@require_group('admin', 'finance')
def overtime_batch(request):
    """核准／不計，一筆或一批都走這裡。

    每一項是 "員工pk:YYYY-MM-DD"。沒有申請紀錄的會由老闆代為建立 —— 員工
    忘了申請不代表那天沒加班，不能因此就不處理。
    """
    if request.method != 'POST':
        return redirect('dashboard:overtime_review')

    # next 來自表單，只收本站的相對網址，免得變成開放轉址
    from django.utils.http import url_has_allowed_host_and_scheme
    back = request.POST.get('next') or ''
    if not url_has_allowed_host_and_scheme(back, allowed_hosts=None):
        back = 'dashboard:overtime_review'

    approve = request.POST.get('action') == 'approve'
    items = request.POST.getlist('item')

    minutes = None
    raw = (request.POST.get('minutes') or '').strip()
    if raw and len(items) == 1:
        try:
            minutes = int(round(float(raw) * 60))
        except ValueError:
            messages.error(request, '時數格式不對')
            return redirect(back)

    if not items:
        messages.warning(request, '沒有選取任何日期')
        return redirect(back)

    done, skipped = 0, []
    for raw_item in items[:200]:
        try:
            emp_pk, date_str = raw_item.split(':', 1)
            d = datetime.strptime(date_str, '%Y-%m-%d').date()
            emp = Employee.objects.select_related('user').get(pk=int(emp_pk))
        except (ValueError, Employee.DoesNotExist):
            continue

        cls, detected = payroll.overtime_minutes(emp, d)
        if detected <= 0:
            skipped.append(f'{d} 沒有超時紀錄')
            continue

        req, _created = OvertimeRequest.objects.get_or_create(
            employee=emp, date=d,
            defaults={'day_class': cls, 'detected_minutes': detected,
                      'minutes': detected, 'source': 'admin'},
        )
        ok, msg = ot_utils.decide(req, approve, actor=request.user,
                                  allow_change=True, minutes=minutes)
        if ok:
            done += 1
        else:
            skipped.append(msg)

    if done:
        verb = '核准' if approve else '標記不計'
        messages.success(request, f'已{verb} {done} 天的加班')
    for msg in skipped[:5]:
        messages.warning(request, msg)
    if len(skipped) > 5:
        messages.warning(request, f'另外 {len(skipped) - 5} 筆未處理')

    return redirect(back)
