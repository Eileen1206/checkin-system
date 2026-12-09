# -*- coding: utf-8 -*-
"""出勤週表：一週一頁，橫向看完所有人每一天。

現有的 reports.report 是「一個人、一整月」的月曆，適合對單一員工；
這個是反過來——人當列、日期當欄，用來橫向比較整個團隊。

效能上刻意批次撈資料：打卡、休假、假日、加班申請各一次查詢，
再在記憶體裡分組。工時仍走 get_work_minutes()，因為寬限與午休的規則
必須跟薪資完全一致，不能在這裡另寫一套。
"""
import calendar
import json
from datetime import date, datetime, timedelta

from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import timezone
from django.utils.timezone import localtime

from attendance.dashboard_views.base import get_work_minutes
from attendance.models import (
    AttendanceRecord, Employee, Holiday, LeaveRecord, OvertimeRequest,
    ShiftOverride,
)
from attendance.utils import payroll

LATE_GRACE_SECONDS = 600          # 與 reports.report 一致：遲到 10 分鐘內不算

WD_TXT = ['一', '二', '三', '四', '五', '六', '日']

PUNCH_TYPES = ('clock_in', 'break_start', 'break_end', 'clock_out')


def week_start(d):
    """那天所屬的週一。"""
    return d - timedelta(days=d.weekday())


def weeks_of_month(year, month):
    """該月涵蓋的每一週（以週一起算）。跨月的頭尾週也算進來。"""
    last = calendar.monthrange(year, month)[1]
    cur = week_start(date(year, month, 1))
    end = date(year, month, last)
    out = []
    while cur <= end:
        out.append(cur)
        cur += timedelta(days=7)
    return out


def _cell(emp, d, punches, leave, holiday_name, ot_req, today, sched):
    """一格的內容。punches 是 {type: record}、sched 是 (上班, 下班)。

    打卡與班別都由呼叫端批次撈好餵進來，這裡不再查資料庫。
    """
    sched_start, _sched_end = sched
    is_future = d > today
    late_seconds = 0
    cls_day = None
    minutes = 0
    ot_minutes = 0

    clock_in = punches.get('clock_in')
    clock_out = punches.get('clock_out')
    break_start = punches.get('break_start')
    break_end = punches.get('break_end')

    # 狀態判定與 reports.report 的 _build_day 同一套規則
    if is_future:
        status = 'future'
    elif clock_in:
        is_late = False
        late_seconds = 0
        if sched_start:
            ci = localtime(clock_in.timestamp)
            late_seconds = (datetime.combine(d, ci.time())
                            - datetime.combine(d, sched_start)).total_seconds()
            is_late = late_seconds > LATE_GRACE_SECONDS
        if not clock_out:
            status = 'missing'
        elif break_start and not break_end:
            status = 'missing'
        else:
            status = 'late' if is_late else 'normal'
    elif clock_out:
        status = 'missing'                       # 有下班沒上班
    elif leave and leave.is_full_day:
        status = 'rest' if leave.kind == LeaveRecord.KIND_REST else 'leave'
    elif holiday_name:
        status = 'holiday'
    elif d.weekday() >= 5:
        status = 'rest'
    else:
        status = 'absent'

    if status in ('normal', 'late', 'missing', 'leave', 'holiday'):
        minutes = get_work_minutes(emp, d, punches=punches, sched=sched)
        if minutes:
            cls_day = payroll.classify_day(
                emp, d, {d} if holiday_name else set(),
                {d} if (leave and leave.is_full_day) else set())
            ot_minutes = payroll.day_overtime_minutes(cls_day, minutes)

    # 加班的申請狀態：這頁要看得出哪些加班還沒處理
    ot_state = ''
    if ot_minutes and payroll.worth_filing(ot_minutes):
        if ot_req is None:
            ot_state = 'none'
        elif ot_req.status == OvertimeRequest.STATUS_APPROVED:
            ot_state = 'approved'
        elif ot_req.status == OvertimeRequest.STATUS_PENDING:
            ot_state = 'pending'
        else:
            ot_state = 'denied'
    # 未達申請門檻的零頭不標 —— 門檻本來就是為了不讓它變成噪音。
    # 那些時數照樣算在工時裡，看 hours 就知道。

    def t(rec):
        return localtime(rec.timestamp).strftime('%H:%M') if rec else None

    late_min = int(late_seconds // 60) if status == 'late' else 0

    cell = {
        'date': d,
        'status': status,
        'minutes': minutes,
        'hours': round(minutes / 60, 1) if minutes else 0,
        'ot_minutes': ot_minutes,
        'ot_hm': payroll.fmt_hm(ot_minutes) if ot_minutes else '',
        'ot_state': ot_state,
        'late_minutes': late_min,
        'leave_label': leave.short_label if leave else '',
        'leave_full': bool(leave and leave.is_full_day),
        'holiday_name': holiday_name or '',
        'cls': cls_day or '',
        'punches': [
            {'key': k, 'label': lbl,
             'time': t(punches.get(k)),
             'id': punches[k].pk if punches.get(k) else None}
            for k, lbl in (('clock_in', '上班'), ('break_start', '午休始'),
                           ('break_end', '午休末'), ('clock_out', '下班'))
        ],
        'in_out': f"{t(clock_in) or '—'}–{t(clock_out) or '—'}",
        'has_any': any(punches.get(k) for k in PUNCH_TYPES),
    }
    cell['punches_json'] = json.dumps(cell['punches'], ensure_ascii=False)
    return cell


@login_required
def weekly(request):
    today = timezone.localdate()

    try:
        anchor = datetime.strptime(request.GET['week'], '%Y-%m-%d').date()
    except (KeyError, ValueError):
        anchor = today
    monday = week_start(anchor)
    days = [monday + timedelta(days=i) for i in range(7)]

    # 週次切換是以「這一週所屬的月份」為準，跨月的週不會憑空消失
    ref = monday + timedelta(days=3)             # 取週四代表該週的月份
    year, month = ref.year, ref.month

    dept = (request.GET.get('dept') or '').strip()
    only_issues = request.GET.get('issues') == '1'

    employees = list(Employee.tracked.select_related('user').order_by('employee_id'))
    departments = sorted({e.department for e in employees if e.department})
    if dept:
        employees = [e for e in employees if e.department == dept]

    # ── 批次撈資料，避免每格都打一次資料庫 ──
    emp_ids = [e.pk for e in employees]
    punch_map = {}
    for r in AttendanceRecord.objects.filter(
            employee_id__in=emp_ids, timestamp__date__range=(days[0], days[-1])
    ).order_by('timestamp'):
        key = (r.employee_id, localtime(r.timestamp).date())
        punch_map.setdefault(key, {}).setdefault(r.record_type, r)

    leave_map = {
        (lr.employee_id, lr.date): lr
        for lr in LeaveRecord.objects.filter(
            employee_id__in=emp_ids, date__range=(days[0], days[-1]))
    }
    holidays = {
        h.date: (h.name or '國定假日')
        for h in Holiday.objects.filter(date__range=(days[0], days[-1]))
    }
    ot_map = {
        (o.employee_id, o.date): o
        for o in OvertimeRequest.objects.filter(
            employee_id__in=emp_ids, date__range=(days[0], days[-1]))
    }
    shift_map = {
        (sh.employee_id, sh.date): (sh.start_time, sh.end_time)
        for sh in ShiftOverride.objects.filter(
            employee_id__in=emp_ids, date__range=(days[0], days[-1]))
    }

    ISSUE = {'late', 'missing', 'absent'}
    rows, day_minutes = [], [0] * 7
    for emp in employees:
        cells = [
            _cell(emp, d, punch_map.get((emp.pk, d), {}),
                  leave_map.get((emp.pk, d)), holidays.get(d),
                  ot_map.get((emp.pk, d)), today,
                  shift_map.get((emp.pk, d),
                                (emp.work_start_time, emp.work_end_time)))
            for d in days
        ]
        total = sum(c['minutes'] for c in cells)
        issues = sum(1 for c in cells if c['status'] in ISSUE)
        pending_ot = sum(1 for c in cells if c['ot_state'] in ('none', 'pending'))
        if only_issues and not issues and not pending_ot:
            continue
        for i, c in enumerate(cells):
            day_minutes[i] += c['minutes']
        rows.append({
            'emp': emp, 'cells': cells,
            'total_minutes': total,
            'total_hours': round(total / 60, 1),
            'issues': issues,
            'pending_ot': pending_ot,
        })

    week_list = [
        {'start': w, 'end': w + timedelta(days=6),
         'no': i + 1, 'current': w == monday}
        for i, w in enumerate(weeks_of_month(year, month))
    ]

    if request.GET.get('export') == 'csv':
        return _export_csv(rows, days)

    head_days = [
        {'date': d, 'wd': WD_TXT[d.weekday()],
         'weekend': d.weekday() >= 5,
         'holiday': holidays.get(d),
         'is_today': d == today}
        for d in days
    ]

    return render(request, 'reports/weekly.html', {
        'days': days,
        'head_days': head_days,
        'rows': rows,
        'monday': monday,
        'year': year,
        'month': month,
        'weeks': week_list,
        'prev_week': monday - timedelta(days=7),
        'next_week': monday + timedelta(days=7),
        'departments': departments,
        'dept': dept,
        'only_issues': only_issues,
        'today': today,
        'day_hours': [None if d > today else round(m / 60, 1)
                      for d, m in zip(days, day_minutes)],
        'grand_hours': round(sum(day_minutes) / 60, 1),
        'hidden_count': 0,
        'holidays': holidays,
    })


def _export_csv(rows, days):
    import csv
    resp = HttpResponse(content_type='text/csv; charset=utf-8-sig')
    resp['Content-Disposition'] = (
        f'attachment; filename="attendance-{days[0]}-{days[-1]}.csv"')
    w = csv.writer(resp)
    w.writerow(['工號', '姓名', '部門']
               + [f'{d.month}/{d.day}' for d in days] + ['本週合計(小時)'])
    for r in rows:
        emp = r['emp']
        line = [emp.employee_id,
                emp.user.get_full_name() or emp.user.username,
                emp.department]
        for c in r['cells']:
            if c['status'] == 'future':
                line.append('')
            elif c['has_any']:
                line.append(f"{c['in_out']} {c['hours']}h")
            else:
                line.append({'rest': '休', 'leave': '假', 'holiday': '國定假日',
                             'absent': '缺勤'}.get(c['status'], ''))
        line.append(r['total_hours'])
        w.writerow(line)
    return resp
