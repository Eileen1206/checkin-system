# -*- coding: utf-8 -*-
"""出勤週表：一週一頁，橫向看完所有人每一天。

現有的 reports.report 是「一個人、一整月」的月曆，適合對單一員工；
這個是反過來——人當列、日期當欄，用來橫向比較整個團隊。

畫面是一週一頁（盯當下用），匯出的 Excel 則是一整月（存檔、對帳、
勞檢用）。兩邊共用 build_rows()，數字不會有兩套。

效能上刻意批次撈資料：打卡、休假、假日、加班申請各一次查詢，
再在記憶體裡分組。工時仍走 get_work_minutes()，因為寬限與午休的規則
必須跟薪資完全一致，不能在這裡另寫一套。
"""
import calendar
import json
from datetime import date, datetime, timedelta

from django.contrib.auth.decorators import login_required
from django.db.models import Q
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


def _cell(emp, d, punches, leave, holiday_name, ot_req, today, sched, shifted=None):
    """一格的內容。punches 是 {type: record}、sched 是 (上班, 下班)。

    打卡與班別都由呼叫端批次撈好餵進來，這裡不再查資料庫。
    shifted 是該員工的國定假日調移，會改變這一格到底算不算假日。
    """
    sched_start, _sched_end = sched
    moved_out, moved_in = shifted or (frozenset(), frozenset())
    # 調移過的：原本那天對他來說已經是上班日，改到的那天才是假日
    if d in moved_out:
        holiday_name = ''
    elif d in moved_in:
        holiday_name = holiday_name or '調休'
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
                {d} if (leave and leave.is_full_day) else set(),
                (moved_out, moved_in))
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


ISSUE_STATUSES = {'late', 'missing', 'absent'}


def build_rows(employees, days, today, only_issues=False):
    """把一段日期內所有人的格子組好。

    回傳 (rows, day_minutes, holidays)。資料全部批次撈 —— 查詢次數固定，
    不隨人數或天數成長，所以同一支函式餵一週或餵一整月都一樣便宜。
    """
    emp_ids = [e.pk for e in employees]
    start, end = days[0], days[-1]

    punch_map = {}
    for r in AttendanceRecord.objects.filter(
            employee_id__in=emp_ids, timestamp__date__range=(start, end)
    ).order_by('timestamp'):
        key = (r.employee_id, localtime(r.timestamp).date())
        punch_map.setdefault(key, {}).setdefault(r.record_type, r)

    leave_map = {
        (lr.employee_id, lr.date): lr
        for lr in LeaveRecord.objects.filter(
            employee_id__in=emp_ids, date__range=(start, end))
    }
    holidays = {
        h.date: (h.name or '國定假日')
        for h in Holiday.objects.filter(date__range=(start, end))
    }
    ot_map = {
        (o.employee_id, o.date): o
        for o in OvertimeRequest.objects.filter(
            employee_id__in=emp_ids, date__range=(start, end))
    }
    shift_map = {
        (sh.employee_id, sh.date): (sh.start_time, sh.end_time)
        for sh in ShiftOverride.objects.filter(
            employee_id__in=emp_ids, date__range=(start, end))
    }
    # 國定假日調移：一次撈完所有人，維持「查詢數不隨人數成長」
    from attendance.models import HolidayShift
    hol_shift = {}
    for hs in HolidayShift.objects.filter(
            employee_id__in=emp_ids, status=HolidayShift.STATUS_APPROVED
    ).filter(Q(source_date__range=(start, end)) |
             Q(target_date__range=(start, end))):
        out, into = hol_shift.setdefault(hs.employee_id, (set(), set()))
        out.add(hs.source_date)
        if hs.target_date:
            into.add(hs.target_date)

    rows, day_minutes = [], [0] * len(days)
    for emp in employees:
        cells = [
            _cell(emp, d, punch_map.get((emp.pk, d), {}),
                  leave_map.get((emp.pk, d)), holidays.get(d),
                  ot_map.get((emp.pk, d)), today,
                  shift_map.get((emp.pk, d),
                                (emp.work_start_time, emp.work_end_time)),
                  hol_shift.get(emp.pk))
            for d in days
        ]
        total = sum(c['minutes'] for c in cells)
        issues = sum(1 for c in cells if c['status'] in ISSUE_STATUSES)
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
    return rows, day_minutes, holidays


def _selected_employees(dept):
    """回傳 (全部在職, 篩選後, 部門清單)。"""
    employees = list(Employee.tracked.select_related('user').order_by('employee_id'))
    departments = sorted({e.department for e in employees if e.department})
    if dept:
        employees = [e for e in employees if e.department == dept]
    return employees, departments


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

    employees, departments = _selected_employees(dept)
    rows, day_minutes, holidays = build_rows(employees, days, today, only_issues)

    week_list = [
        {'start': w, 'end': w + timedelta(days=6),
         'no': i + 1, 'current': w == monday}
        for i, w in enumerate(weeks_of_month(year, month))
    ]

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
        'export_years': list(range(today.year - 2, today.year + 1)),
        'export_months': list(range(1, 13)),
    })


# ───────────────────── 匯出整月 Excel ─────────────────────
#
# 匯出刻意是「一整月」而不是畫面上的那一週：對帳、報稅、勞檢要看的都是
# 月為單位，一週一個檔案得自己拼七次。畫面留著一週一頁，因為那是用來
# 「盯當下」的；要留存就整月拿走。

STATUS_TXT = {
    'normal': '正常', 'late': '遲到', 'missing': '漏打卡', 'absent': '缺勤',
    'rest': '休息', 'leave': '請假', 'holiday': '國定假日', 'future': '',
}

# 格子裡沒有工時可寫時，用這個短標籤佔位
STATUS_SHORT = {
    'rest': '休', 'leave': '假', 'holiday': '國定', 'absent': '缺勤',
    'missing': '漏卡', 'future': '',
}

OT_STATE_TXT = {
    '': '', 'none': '未申請', 'pending': '待審核',
    'approved': '已核准', 'denied': '未核准',
}

# 顏色跟畫面上一致：異常要跳出來，休假類往後退
FILL = {
    'late':    'FFF3D6',
    'missing': 'FBDDD9',
    'absent':  'F6D4D0',
    'rest':    'F2F2F0',
    'holiday': 'EDEFEA',
    'leave':   'E7EDF5',
}

HEAD_BG = '5E6E5E'          # 與站上主色一致
HEAD_WEEKEND_BG = '7C8A7C'
SUBTLE = 'F7F7F6'

PAY_NOTE = ('加班狀態為「未申請」或「未核准」時，該時數仍以 ×1 計入工資，'
            '只是沒有加成倍率。')


def month_days(year, month):
    last = calendar.monthrange(year, month)[1]
    return [date(year, month, i) for i in range(1, last + 1)]


def _parse_month(request, today):
    """從 ?year=&month= 取月份，壞值一律退回本月。"""
    try:
        year = int(request.GET.get('year', today.year))
        month = int(request.GET.get('month', today.month))
        date(year, month, 1)
    except (TypeError, ValueError):
        return today.year, today.month
    if not 1 <= month <= 12 or not 2000 <= year <= 2100:
        return today.year, today.month
    return year, month


@login_required
def monthly_xlsx(request):
    """整月出勤 Excel。兩張工作表：可以直接加總的總表，和逐日明細。"""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    today = timezone.localdate()
    year, month = _parse_month(request, today)
    days = month_days(year, month)

    dept = (request.GET.get('dept') or '').strip()
    only_issues = request.GET.get('issues') == '1'
    employees, _departments = _selected_employees(dept)
    rows, day_minutes, holidays = build_rows(employees, days, today, only_issues)

    thin = Side(style='thin', color='DDDDDD')
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    head_font = Font(bold=True, color='FFFFFF', size=10)
    center = Alignment(horizontal='center', vertical='center', wrap_text=True)

    wb = Workbook()

    # ── 工作表一：總表（人 × 日，數字可以直接加總）──
    ws = wb.active
    ws.title = '出勤總表'

    n_day_cols = len(days)
    last_col = 3 + n_day_cols + 3          # 工號/姓名/部門 + 日期 + 三個合計欄

    ws.cell(1, 1, f'{year} 年 {month} 月　出勤總表').font = Font(bold=True, size=14)
    scope = dept or '全部部門'
    if only_issues:
        scope += '（只含有狀況的員工）'
    ws.cell(2, 1, f'{scope}　|　{len(rows)} 人　|　'
                  f'產生時間 {localtime(timezone.now()):%Y-%m-%d %H:%M}'
            ).font = Font(size=9, color='888888')
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=last_col)
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=last_col)

    HEAD = 3
    for col, title in enumerate(['工號', '姓名', '部門'], start=1):
        c = ws.cell(HEAD, col, title)
        c.font, c.alignment, c.border = head_font, center, box
        c.fill = PatternFill('solid', fgColor=HEAD_BG)
    for i, d in enumerate(days):
        c = ws.cell(HEAD, 4 + i, f'{d.day}\n{WD_TXT[d.weekday()]}')
        c.font, c.alignment, c.border = head_font, center, box
        weekend = d.weekday() >= 5 or d in holidays
        c.fill = PatternFill('solid',
                             fgColor=HEAD_WEEKEND_BG if weekend else HEAD_BG)
    for j, title in enumerate(['合計\n(小時)', '異常\n(天)', '加班未處理\n(天)']):
        c = ws.cell(HEAD, 4 + n_day_cols + j, title)
        c.font, c.alignment, c.border = head_font, center, box
        c.fill = PatternFill('solid', fgColor=HEAD_BG)

    for ri, r in enumerate(rows, start=HEAD + 1):
        emp = r['emp']
        for col, val in enumerate(
                [emp.employee_id,
                 emp.user.get_full_name() or emp.user.username,
                 emp.department], start=1):
            c = ws.cell(ri, col, val)
            c.border = box
            c.alignment = Alignment(vertical='center')
        for i, cell in enumerate(r['cells']):
            c = ws.cell(ri, 4 + i)
            c.border, c.alignment = box, center
            if cell['hours']:
                c.value = cell['hours']
                c.number_format = '0.0'
            else:
                c.value = STATUS_SHORT.get(cell['status'], '')
                c.font = Font(size=9, color='999999')
            if cell['status'] in FILL:
                c.fill = PatternFill('solid', fgColor=FILL[cell['status']])
        for j, val in enumerate([r['total_hours'], r['issues'], r['pending_ot']]):
            c = ws.cell(ri, 4 + n_day_cols + j, val)
            c.border, c.alignment = box, center
            if j == 0:
                c.number_format = '0.0'
                c.font = Font(bold=True)

    # 每日合計：未來的日子留空，不要寫 0 讓人誤會當天沒人上班
    foot = HEAD + 1 + len(rows)
    c = ws.cell(foot, 1, '每日合計')
    c.font = Font(bold=True)
    for col in (1, 2, 3):
        ws.cell(foot, col).fill = PatternFill('solid', fgColor=SUBTLE)
        ws.cell(foot, col).border = box
    for i, (d, m) in enumerate(zip(days, day_minutes)):
        c = ws.cell(foot, 4 + i, None if d > today else round(m / 60, 1))
        c.number_format = '0.0'
        c.font, c.alignment, c.border = Font(bold=True), center, box
        c.fill = PatternFill('solid', fgColor=SUBTLE)
    for j, val in enumerate([round(sum(day_minutes) / 60, 1),
                             sum(r['issues'] for r in rows),
                             sum(r['pending_ot'] for r in rows)]):
        c = ws.cell(foot, 4 + n_day_cols + j, val)
        c.font, c.alignment, c.border = Font(bold=True), center, box
        c.fill = PatternFill('solid', fgColor=SUBTLE)
        if j == 0:
            c.number_format = '0.0'

    ws.cell(foot + 2, 1, PAY_NOTE).font = Font(size=9, color='888888')

    ws.freeze_panes = 'D4'
    ws.column_dimensions['A'].width = 10
    ws.column_dimensions['B'].width = 12
    ws.column_dimensions['C'].width = 10
    for i in range(n_day_cols):
        ws.column_dimensions[get_column_letter(4 + i)].width = 6.5
    for j in range(3):
        ws.column_dimensions[get_column_letter(4 + n_day_cols + j)].width = 11
    ws.row_dimensions[HEAD].height = 30

    # ── 工作表二：逐日明細（一人一天一列，可以篩選、樞紐）──
    ws2 = wb.create_sheet('逐日明細')
    ws2.cell(1, 1, PAY_NOTE).font = Font(size=9, color='888888')
    headers = ['日期', '星期', '工號', '姓名', '部門', '日別', '狀態',
               '上班', '午休始', '午休末', '下班', '遲到(分)',
               '工時(小時)', '加班(小時)', '加班狀態', '假別', '國定假日']
    for col, title in enumerate(headers, start=1):
        c = ws2.cell(2, col, title)
        c.font, c.alignment, c.border = head_font, center, box
        c.fill = PatternFill('solid', fgColor=HEAD_BG)

    ri = 3
    for r in rows:
        emp = r['emp']
        name = emp.user.get_full_name() or emp.user.username
        for cell in r['cells']:
            if cell['status'] == 'future':
                continue                       # 還沒發生的事不要留痕
            times = {p['key']: p['time'] for p in cell['punches']}
            vals = [
                cell['date'], WD_TXT[cell['date'].weekday()],
                emp.employee_id, name, emp.department,
                cell['cls'], STATUS_TXT.get(cell['status'], cell['status']),
                times.get('clock_in') or '', times.get('break_start') or '',
                times.get('break_end') or '', times.get('clock_out') or '',
                cell['late_minutes'] or '',
                cell['hours'] or '',
                round(cell['ot_minutes'] / 60, 2) if cell['ot_minutes'] else '',
                OT_STATE_TXT.get(cell['ot_state'], ''),
                cell['leave_label'], cell['holiday_name'],
            ]
            for col, val in enumerate(vals, start=1):
                c = ws2.cell(ri, col, val)
                c.border = box
                if col == 1:
                    c.number_format = 'yyyy-mm-dd'
                elif col in (13, 14):
                    c.number_format = '0.0'
                if col >= 2:
                    c.alignment = center
            if cell['status'] in FILL:
                ws2.cell(ri, 7).fill = PatternFill(
                    'solid', fgColor=FILL[cell['status']])
            ri += 1

    ws2.freeze_panes = 'A3'
    ws2.auto_filter.ref = f'A2:{get_column_letter(len(headers))}{max(ri - 1, 2)}'
    for col, width in enumerate(
            [11, 5, 9, 11, 9, 9, 9, 7, 7, 7, 7, 8, 10, 10, 10, 10, 12], start=1):
        ws2.column_dimensions[get_column_letter(col)].width = width

    resp = HttpResponse(content_type='application/vnd.openxmlformats-'
                                     'officedocument.spreadsheetml.sheet')
    resp['Content-Disposition'] = (
        f'attachment; filename="attendance-{year}-{month:02d}.xlsx"')
    wb.save(resp)
    return resp
