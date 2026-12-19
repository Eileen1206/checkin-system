from django.core.exceptions import PermissionDenied
from django.utils import timezone
from datetime import datetime
from ..models import Employee, AttendanceRecord, MonthlyAllowance


def require_group(*group_names):
    def decorator(view_func):
        def wrapper(request, *args, **kwargs):
            if not request.user.is_authenticated:
                from django.contrib.auth.views import redirect_to_login
                return redirect_to_login(request.get_full_path())
            if request.user.groups.filter(name__in=group_names).exists() or request.user.is_superuser:
                return view_func(request, *args, **kwargs)
            raise PermissionDenied
        return wrapper
    return decorator


def require_superuser(view_func):
    """只有 superuser 能改打卡紀錄，其他人看得到但改不了。

    打卡是算錢的源頭 —— 改一個時間就改掉工時、加班、薪水。原本這些端點
    只有 @login_required，任何有帳號的員工都能改自己或別人的打卡。

    回 JSON 的端點要回 JSON，不然前端的 fetch 會拿到一頁 403 HTML，
    畫面上只看得到「儲存失敗」，不知道是權限問題。
    """
    from functools import wraps

    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            from django.contrib.auth.views import redirect_to_login
            return redirect_to_login(request.get_full_path())
        if request.user.is_superuser:
            return view_func(request, *args, **kwargs)
        wants_json = (
            request.headers.get('x-requested-with') == 'XMLHttpRequest'
            or 'application/json' in request.headers.get('accept', '')
            or request.headers.get('x-csrftoken') is not None
        )
        if wants_json:
            from django.http import JsonResponse
            return JsonResponse(
                {'ok': False, 'error': '只有系統管理員可以修改打卡紀錄'}, status=403)
        raise PermissionDenied
    return wrapper


def get_today_status():
    """
    回傳今日所有員工的出勤狀態。
    回傳格式：{employee: status_string}
    status 值：'absent' | 'working' | 'break' | 'left'
    """
    employees = Employee.tracked.select_related('user').all()
    today = timezone.localdate()
    status_map = {}

    for emp in employees:
        last = AttendanceRecord.objects.filter(
            employee=emp,
            timestamp__date=today
        ).first()

        if last is None:
            status_map[emp] = 'absent'
        elif last.record_type in ('clock_in', 'break_end'):
            status_map[emp] = 'working'
        elif last.record_type == 'break_start':
            status_map[emp] = 'break'
        else:
            status_map[emp] = 'left'

    return status_map


LATE_GRACE_SECONDS = 600         # 遲到寬限 10 分鐘（寬限內從排班上班時間起算）
OVERTIME_GRACE_SECONDS = 600     # 下班寬限 10 分鐘（寬限內算到排班下班時間，不算加班）


def scheduled_times(employee, date):
    """回傳某天的 (上班時間, 下班時間)。

    當天若在月曆上排了不同班別（例如只排下半天）就以那個為準，
    否則用員工資料的預設時間。沒設定則回 (None, None)。
    """
    from ..models import ShiftOverride
    shift = ShiftOverride.objects.filter(employee=employee, date=date).first()
    if shift:
        return shift.start_time, shift.end_time
    return employee.work_start_time, employee.work_end_time



def get_work_minutes(employee, date=None, punches=None, sched=None):
    """回傳某天的計薪分鐘數（整數分鐘，不做任何半小時進位）。

    punches / sched 是給批次頁面（出勤週表）用的：先一次撈好整週的打卡與
    班別再餵進來，避免每一格都重打一次資料庫。不給就照原本自己查，
    行為完全一樣 —— 計薪規則只有這一份，不另寫第二套。

    計薪區間：
    - 起點：排班上班時間與實際打卡取「晚」的那個。
      早到不因此多算；遲到超過寬限則從實際打卡起算（沒做就沒錢，但不額外罰）。
    - 終點：實際下班打卡時間，但排班下班後 10 分鐘內算到排班時間（收個尾不算加班）；
      超過寬限才照實際打卡算。今天還沒下班用現在時間估；過去日期缺下班卡視為異常，不計。
    - 中間扣掉午休，但只在兩張午休卡都有時才扣；只打一張不猜長度，
      改為標記待校對，由老闆補上正確時間。
    """
    date = date or timezone.localdate()
    sched_start, sched_end = (sched if sched is not None
                              else scheduled_times(employee, date))

    def _punch(kind):
        if punches is not None:
            return punches.get(kind)
        return AttendanceRecord.objects.filter(
            employee=employee, timestamp__date=date, record_type=kind
        ).first()

    clock_in = _punch('clock_in')
    if clock_in is None:
        return 0

    clock_out = _punch('clock_out')
    if clock_out:
        end_time = clock_out.timestamp
        if sched_end:
            co_local = clock_out.timestamp.astimezone()
            scheduled_naive = datetime.combine(co_local.date(), sched_end)
            co_naive = datetime.combine(co_local.date(), co_local.time())
            over_seconds = (co_naive - scheduled_naive).total_seconds()
            if 0 < over_seconds <= OVERTIME_GRACE_SECONDS:
                # 下班後 10 分鐘內收個尾 → 算到排班下班時間，不算加班
                end_time = clock_out.timestamp + (scheduled_naive - co_naive)
    elif date == timezone.localdate():
        end_time = timezone.now()
    else:
        return 0

    # 起算時間
    start_time = clock_in.timestamp
    if sched_start:
        ci_local = clock_in.timestamp.astimezone()
        scheduled_naive = datetime.combine(ci_local.date(), sched_start)
        ci_naive = datetime.combine(ci_local.date(), ci_local.time())
        late_seconds = (ci_naive - scheduled_naive).total_seconds()
        if late_seconds <= LATE_GRACE_SECONDS:
            # 早到或寬限內遲到 → 從排班時間起算
            start_time = clock_in.timestamp + (scheduled_naive - ci_naive)

    total_seconds = max((end_time - start_time).total_seconds(), 0)

    # 扣除午休（只扣落在計薪區間內的部分）
    break_start = _punch('break_start')
    break_end = _punch('break_end')

    if break_start and break_end:
        eff_start = max(break_start.timestamp, start_time)
        eff_end = min(break_end.timestamp, end_time)
        if eff_end > eff_start:
            total_seconds -= (eff_end - eff_start).total_seconds()
    # 午休只打了一張卡 → 不知道實際長度，不自作主張扣一個預設值。
    # 當天會記一筆漏打卡並在薪資明細標出來，由老闆補上正確時間。

    total_seconds = max(total_seconds, 0)

    return int(total_seconds // 60)


def get_work_hours(employee, date=None):
    """計薪工時（小時）。以分鐘為精度，不做半小時進位。"""
    return round(get_work_minutes(employee, date) / 60, 2)


def get_late_minutes(employee, date=None):
    """回傳當天遲到分鐘數（未超過寬限回 0）。遲到不扣薪，只供報表顯示。"""
    date = date or timezone.localdate()
    sched_start, _ = scheduled_times(employee, date)
    if not sched_start:
        return 0

    clock_in = AttendanceRecord.objects.filter(
        employee=employee, timestamp__date=date, record_type='clock_in'
    ).first()
    if clock_in is None:
        return 0

    ci_local = clock_in.timestamp.astimezone()
    scheduled = datetime.combine(ci_local.date(), sched_start)
    actual = datetime.combine(ci_local.date(), ci_local.time())
    late_seconds = (actual - scheduled).total_seconds()
    if late_seconds <= LATE_GRACE_SECONDS:
        return 0
    return int(late_seconds // 60)


WORK_DAY_CHOICES = [
    (0, '週一'), (1, '週二'), (2, '週三'), (3, '週四'),
    (4, '週五'), (5, '週六'), (6, '週日'),
]


MAINTENANCE_FULL = 100       # 當天工時達 4 小時的保養費（車油錢）
MAINTENANCE_HALF = 50
MAINTENANCE_THRESHOLD_MIN = 240


def _settled_result(emp, settled, year, month):
    """已鎖定的月份：金額用凍結的，明細仍即時算給對帳看。"""
    from attendance.utils import payroll
    work = payroll.monthly_work_detail(emp, year, month)
    return {
        'employee': emp,
        'base': settled.base,
        'maintenance': settled.maintenance,
        'allowance': settled.allowance,
        'job_allowance': float(settled.job_allowance or 0),
        'extra_allowance': float(settled.allowance) - float(settled.job_allowance or 0),
        'overtime': settled.overtime,
        'deduction': settled.deduction,
        'total': settled.total,
        'normal_hours': work['normal_hours'],
        'overtime_detail': [
            {'date': x['date'], 'cls': x['cls'], 'hours': x['hours'],
             'hm': x['hm'], 'amount': x['ot_amount']}
            for x in work['detail'] if x['ot_amount'] > 0
        ],
        'overtime_tiers': work['tiers'],
        'day_detail':    work['detail'],
        'work_minutes':  settled.work_minutes,
        'work_hm':       settled.work_hm,
        'late_days':     settled.late_days,
        'late_minutes':  settled.late_minutes,
        'late_hm':       payroll.fmt_hm(settled.late_minutes),
        'missed_punch':       settled.missed_punch,
        'missed_punch_limit': getattr(settings_module(), 'MISSED_PUNCH_MONTHLY_LIMIT', 5),
        'missed_punch_over':  settled.missed_punch > getattr(
            settings_module(), 'MISSED_PUNCH_MONTHLY_LIMIT', 5),
        'missed_punch_dates': [],
        'incomplete_days':    work['incomplete_days'],
        'half_break_days':    work['half_break_days'],
        'unapplied_overtime_days':    work['unapplied_overtime_days'],
        'unapplied_overtime_minutes': work['unapplied_overtime_minutes'],
        'pending_overtime_days':      work['pending_overtime_days'],
        'pending_overtime_minutes':   work['pending_overtime_minutes'],
        'settled': settled,
    }


def settings_module():
    from django.conf import settings
    return settings


def calculate_salary(emp, year, month, live=False):
    """當月薪資。

    時薪制：工時以分鐘計，每日金額四捨五入到元後加總，
    因此明細逐日相加會剛好等於底薪與加班費總額。
    遲到不扣薪，只回傳次數與分鐘供報表顯示。

    已鎖定結算的月份直接回傳凍結的金額，之後改打卡不會動到已發的薪資。
    live=True 可強制重新試算（結算與比對用）。
    """
    from ..models import PayrollRecord

    if not live:
        settled = PayrollRecord.objects.filter(
            employee=emp, year=year, month=month, locked=True).first()
        if settled:
            return _settled_result(emp, settled, year, month)

    # 職務津貼是員工資料上的固定值，每月自動帶入；
    # MonthlyAllowance 留給臨時性的加給（獎金、補發之類），兩者相加。
    job_allowance = float(emp.job_allowance or 0)
    extra = MonthlyAllowance.objects.filter(
        employee=emp, year=year, month=month
    ).first()
    extra_amount = float(extra.amount) if extra else 0
    allowance_amount = job_allowance + extra_amount

    from attendance.utils import payroll, punch_check
    work = payroll.monthly_work_detail(emp, year, month)
    overtime = work['overtime']
    missed = punch_check.monthly_stats(emp, year, month)

    if emp.employment_type == 'monthly':
        base = float(emp.monthly_salary) if emp.monthly_salary else 0
        maintenance = 0
        deduction = 0
    else:
        # 底薪只計「正常工時」，加班時數由加班費（全額）計算，避免重複
        base = work['base']
        maintenance = sum(
            MAINTENANCE_FULL if x['minutes'] >= MAINTENANCE_THRESHOLD_MIN else MAINTENANCE_HALF
            for x in work['detail'] if x['worked']
        )
        labor = float(emp.labor_insurance_amount) if emp.labor_insurance_amount else 0
        health = float(emp.health_insurance_amount) if emp.health_insurance_amount else 0
        deduction = labor + health

    total = base + maintenance + allowance_amount + overtime - deduction
    return {
        'employee': emp,
        'base': base,
        'normal_hours': work['normal_hours'],
        'maintenance': maintenance,
        'allowance': allowance_amount,
        'job_allowance': job_allowance,
        'extra_allowance': extra_amount,
        'overtime': overtime,
        'overtime_detail': [
            {'date': x['date'], 'cls': x['cls'], 'hours': x['hours'],
             'hm': x['hm'], 'amount': x['ot_amount']}
            for x in work['detail'] if x['ot_amount'] > 0
        ],
        'overtime_tiers': work['tiers'],
        'deduction': deduction,
        'total': total,
        # 工時與遲到（遲到不影響金額）
        'day_detail':    work['detail'],
        'work_minutes':  work['work_minutes'],
        'work_hm':       work['work_hm'],
        'late_days':     work['late_days'],
        'late_minutes':  work['late_minutes'],
        'late_hm':       work['late_hm'],
        # 漏打卡（不影響金額，超過每月上限即標紅）
        'missed_punch':        missed['count'],
        'missed_punch_limit':  missed['limit'],
        'missed_punch_over':   missed['over_limit'],
        'missed_punch_dates':  missed['dates'],
        'incomplete_days':     work['incomplete_days'],
        'half_break_days':     work['half_break_days'],
        'unapplied_overtime_days':    work['unapplied_overtime_days'],
        'unapplied_overtime_minutes': work['unapplied_overtime_minutes'],
        'pending_overtime_days':      work['pending_overtime_days'],
        'pending_overtime_minutes':   work['pending_overtime_minutes'],
        'settled': None,
    }
