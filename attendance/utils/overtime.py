"""加班申請的可申請範圍判定。

平常員工只能申請最近幾天的加班（做完就申請）；人資開放某個月份的
補申請窗口後，該月任一天都能補。已結算鎖定的月份擋掉。
"""
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from ..models import OvertimeFilingWindow, OvertimeRequest, PayrollRecord
from . import payroll


def self_filing_days():
    """平常可以回頭申請幾天（0 = 只能當天）。"""
    return getattr(settings, 'OVERTIME_SELF_FILING_DAYS', 1)


def window_is_open(year, month):
    return OvertimeFilingWindow.objects.filter(
        year=year, month=month, is_open=True).exists()


def is_locked(emp, year, month):
    return PayrollRecord.objects.filter(
        employee=emp, year=year, month=month, locked=True).exists()


def can_file(emp, d, today=None):
    """回傳 (可否申請, 不可的原因)。原因是給員工看的句子。"""
    today = today or timezone.localdate()

    if d > today:
        return False, '還沒到的日子不能先申請。'
    if is_locked(emp, d.year, d.month):
        return False, f'{d.year}/{d.month:02d} 的薪資已結算鎖定，請先請老闆解鎖。'
    if d >= today - timedelta(days=self_filing_days()):
        return True, ''
    if window_is_open(d.year, d.month):
        return True, ''
    return False, f'已超過申請期限，{d.year}/{d.month:02d} 的補申請尚未開放。'


def filable_days(emp, today=None, limit=10):
    """列出員工現在可以申請的日子。

    條件：有加班事實、還沒申請過、在可申請範圍內。
    回傳 [{'date', 'cls', 'minutes', 'hm'}]，由近而遠。
    """
    today = today or timezone.localdate()
    已申請 = set(OvertimeRequest.objects.filter(
        employee=emp, date__gte=today - timedelta(days=62)
    ).values_list('date', flat=True))

    results = []
    for back in range(0, 62):
        d = today - timedelta(days=back)
        if d in 已申請:
            continue
        ok, _ = can_file(emp, d, today)
        if not ok:
            continue
        cls, minutes = payroll.overtime_minutes(emp, d)
        if minutes <= 0:
            continue
        results.append({
            'date': d, 'cls': cls, 'minutes': minutes,
            'hm': payroll.fmt_hm(minutes),
        })
        if len(results) >= limit:
            break
    return results


def no_days_reason(emp, today=None):
    """沒有可申請的日子時，告訴員工為什麼。"""
    today = today or timezone.localdate()
    recent_ot = any(
        payroll.overtime_minutes(emp, today - timedelta(days=b))[1] > 0
        for b in range(0, 8)
    )
    if not recent_ot:
        return '最近沒有加班紀錄。'
    if not window_is_open(today.year, today.month):
        return ('可申請的日子都申請過了。\n'
                '更早的要等人資開放補申請。')
    return '可申請的日子都申請過了。'
