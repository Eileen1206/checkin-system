# -*- coding: utf-8 -*-
"""國定假日調移（§37）的規則判定。

把國定假日挪到其他工作日放：原本那天改成上班（平日工資），指定的那天
改成假日（不用上班、工資照給）。

期限限制的是「可以挪到多遠」，不是「過期作廢」—— 指定日一定在期限之內，
所以日子一到義務就結束。真正要盯的是「調休日當天又被排班」，那天會變成
§39 加倍，錢不會少但假沒放到，提醒排程看的就是這個。
"""
from datetime import date, timedelta

from django.conf import settings
from django.utils import timezone

from ..models import Holiday, HolidayShift, LeaveRecord, PayrollRecord


def window_months():
    """核准後最多可以挪幾個月。"""
    return getattr(settings, 'HOLIDAY_SHIFT_MONTHS', 2)


def deadline_for(source_date, months=None):
    """最晚可以調到哪一天。落在月底的日期會收斂到該月最後一天。"""
    months = window_months() if months is None else months
    total = source_date.month - 1 + months
    year = source_date.year + total // 12
    month = total % 12 + 1
    import calendar
    day = min(source_date.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _is_workday(emp, d):
    """那天原本要不要上班（不看國定假日，只看排班）。"""
    if d.weekday() == 6:                       # 週日例假
        return False
    work_set = {int(x) for x in str(emp.work_days).split(',') if x.strip().isdigit()}
    return d.weekday() in work_set


def _locked(emp, d):
    return PayrollRecord.objects.filter(
        employee=emp, year=d.year, month=d.month, locked=True).exists()


def eligible_holidays(emp, today=None, back_days=60, ahead_days=120):
    """這個員工現在可以申請調移的國定假日。

    條件：是國定假日、那天他原本要上班（否則沒有班可以調）、還沒調過、
    該月未結算鎖定。
    """
    today = today or timezone.localdate()
    taken = set(HolidayShift.objects.filter(employee=emp).exclude(
        status__in=[HolidayShift.STATUS_DENIED,
                    HolidayShift.STATUS_CANCELLED]
    ).values_list('source_date', flat=True))

    rows = []
    for h in Holiday.objects.filter(
            date__range=(today - timedelta(days=back_days),
                         today + timedelta(days=ahead_days))).order_by('date'):
        if h.date in taken or not _is_workday(emp, h.date) or _locked(emp, h.date):
            continue
        rows.append({
            'date': h.date,
            'name': h.name or '國定假日',
            'deadline': deadline_for(h.date),
            'past': h.date < today,
        })
    return rows


def can_target(emp, source_date, target_date, today=None):
    """指定的那天能不能拿來放。回傳 (可否, 給人看的原因)。

    擋在申請當下，不要等核准才發現不能用。
    """
    today = today or timezone.localdate()

    if target_date <= source_date:
        return False, '調休日要在原本的假日之後。'
    deadline = deadline_for(source_date)
    if target_date > deadline:
        return False, (f'最晚只能調到 {deadline.month}/{deadline.day}'
                       f'（{window_months()} 個月內）。')
    if not _is_workday(emp, target_date):
        return False, '那天本來就不用上班，調過去等於沒放到。'
    if Holiday.objects.filter(date=target_date).exists():
        return False, '那天已經是國定假日了。'
    if LeaveRecord.objects.filter(employee=emp, date=target_date).exists():
        return False, '那天已經排休或請假了。'
    if HolidayShift.objects.filter(
            employee=emp, target_date=target_date,
            status__in=[HolidayShift.STATUS_PENDING,
                        HolidayShift.STATUS_APPROVED]).exists():
        return False, '那天已經是另一個調休日了。'
    if _locked(emp, target_date):
        return False, f'{target_date.year}/{target_date.month:02d} 的薪資已結算鎖定。'
    return True, ''


def can_apply(emp, source_date, target_date, today=None):
    """整筆申請能不能成立。"""
    today = today or timezone.localdate()

    if not Holiday.objects.filter(date=source_date).exists():
        return False, '那天不是國定假日。'
    if not _is_workday(emp, source_date):
        return False, '那天你本來就不用上班，沒有班可以調。'
    if _locked(emp, source_date):
        return False, (f'{source_date.year}/{source_date.month:02d} 的薪資已結算鎖定，'
                       f'請先請老闆解鎖。')
    if HolidayShift.objects.filter(employee=emp, source_date=source_date).exclude(
            status__in=[HolidayShift.STATUS_DENIED,
                        HolidayShift.STATUS_CANCELLED]).exists():
        return False, '這個假日已經申請過調移了。'
    return can_target(emp, source_date, target_date, today)


def apply_for(emp, source_date, target_date, source='line', note='', today=None):
    """建立一筆調移申請。回傳 (物件或 None, 訊息)。"""
    ok, reason = can_apply(emp, source_date, target_date, today)
    if not ok:
        return None, reason
    shift = HolidayShift.objects.create(
        employee=emp, source_date=source_date, target_date=target_date,
        deadline=deadline_for(source_date), source=source, note=note[:100])
    return shift, f'{source_date.month}/{source_date.day} 的假已送出申請，改到 ' \
                  f'{target_date.month}/{target_date.day}'


def change_target(shift, new_target, actor=None, today=None):
    """改調休日。只要還沒到就能改 —— 已經過去的不能動，那是既成事實。"""
    from ..models import AuditLog
    today = today or timezone.localdate()

    if shift.status not in (HolidayShift.STATUS_PENDING,
                            HolidayShift.STATUS_APPROVED):
        return False, f'這筆已經是「{shift.get_status_display()}」，不能改日期。'
    if shift.target_date <= today:
        return False, '原本的調休日已經過了，改不了。要再調一天請跟老闆說。'

    ok, reason = can_target(shift.employee, shift.source_date, new_target, today)
    if not ok:
        return False, reason

    old = shift.target_date
    shift.target_date = new_target
    shift.save(update_fields=['target_date'])
    AuditLog.objects.create(
        actor=actor if (actor and actor.is_authenticated) else None,
        action='update', target_model='HolidayShift', target_id=shift.pk,
        changes={'employee': shift.employee.employee_id,
                 'source_date': str(shift.source_date),
                 'target_date': {'from': str(old), 'to': str(new_target)}},
    )
    return True, f'調休日已改成 {new_target.month}/{new_target.day}'


def decide(shift, approved, actor=None, allow_change=False):
    """核准或拒絕。改判要 allow_change —— 核准過的日別已經在影響薪資了。"""
    from django.utils import timezone as tz
    from ..models import AuditLog

    want = (HolidayShift.STATUS_APPROVED if approved
            else HolidayShift.STATUS_DENIED)
    was = shift.status
    name = shift.employee.user.get_full_name() or shift.employee.user.username

    for d in (shift.source_date, shift.target_date):
        if _locked(shift.employee, d):
            return False, (f'{d.year}/{d.month:02d} 的薪資已結算鎖定，'
                           f'金額是凍結的。請先解鎖再處理。')

    if was == want:
        return False, f'{name} 這筆已經是「{shift.get_status_display()}」了。'
    if was != HolidayShift.STATUS_PENDING and not allow_change:
        return False, (f'{name} 這筆已經處理過了'
                       f'（目前：{shift.get_status_display()}）。')

    shift.status = want
    shift.processed_at = tz.now()
    shift.processed_by = actor
    shift.save(update_fields=['status', 'processed_at', 'processed_by'])

    AuditLog.objects.create(
        actor=actor if (actor and actor.is_authenticated) else None,
        action='update', target_model='HolidayShift', target_id=shift.pk,
        changes={'employee': shift.employee.employee_id,
                 'source_date': str(shift.source_date),
                 'target_date': str(shift.target_date),
                 'status': {'from': was, 'to': want}},
    )

    from .. import line_holiday
    line_holiday.notify_employee(shift, approved)

    if approved:
        return True, (f'{name} {shift.source_date.month}/{shift.source_date.day} 的假'
                      f'已改到 {shift.target_date.month}/{shift.target_date.day}，'
                      f'原本那天改算平日')
    return True, f'{name} 的調移申請已拒絕，那天維持國定假日'


def month_view(emp, today=None):
    """員工端要看的全部：可以申請的假日 ＋ 自己的調移紀錄。"""
    today = today or timezone.localdate()
    shifts = list(HolidayShift.objects.filter(employee=emp).order_by('-source_date')[:20])
    return {
        'holidays': [
            {'date': x['date'].isoformat(),
             'label': f"{x['date'].month}/{x['date'].day}",
             'weekday': '一二三四五六日'[x['date'].weekday()],
             'name': x['name'],
             'deadline': x['deadline'].isoformat(),
             'deadline_label': f"{x['deadline'].month}/{x['deadline'].day}",
             'past': x['past']}
            for x in eligible_holidays(emp, today)
        ],
        'mine': [
            {'pk': s.pk,
             'source': f'{s.source_date.month}/{s.source_date.day}',
             'target': f'{s.target_date.month}/{s.target_date.day}',
             'target_iso': s.target_date.isoformat(),
             'deadline_label': f'{s.deadline.month}/{s.deadline.day}',
             'status': s.status,
             'status_label': s.get_status_display(),
             'can_change': (s.status in (HolidayShift.STATUS_PENDING,
                                         HolidayShift.STATUS_APPROVED)
                            and s.target_date > today),
             'days_left': s.days_left(today)}
            for s in shifts
        ],
    }
