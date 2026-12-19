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


STATE_LABEL = {
    'unscheduled': '還沒排',
    'scheduled':   '已排定',
    'used':        '已休',
    'overdue':     '逾期未休',
    'pending':     '待審核',
    'denied':      '已拒絕',
    'cancelled':   '已取消',
    'cashed':      '已折現',
}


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


def can_apply(emp, source_date, target_date=None, today=None):
    """整筆申請能不能成立。target_date 可以留空 —— 先把扣打拿到手，之後再排。"""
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
    if target_date is None:
        return True, ''
    return can_target(emp, source_date, target_date, today)


def apply_for(emp, source_date, target_date=None, source='line', note='', today=None):
    """建立一筆調移申請。target_date 留空就是「先拿扣打，之後再排」。"""
    ok, reason = can_apply(emp, source_date, target_date, today)
    if not ok:
        return None, reason
    shift = HolidayShift.objects.create(
        employee=emp, source_date=source_date, target_date=target_date,
        deadline=deadline_for(source_date), source=source, note=note[:100])
    due = shift.deadline
    if target_date:
        return shift, (f'{source_date.month}/{source_date.day} 的假已送出申請，'
                       f'改到 {target_date.month}/{target_date.day}')
    return shift, (f'{source_date.month}/{source_date.day} 的假已送出申請，'
                   f'{due.month}/{due.day} 前都可以排')


def change_target(shift, new_target, actor=None, today=None):
    """改調休日。只要還沒到就能改 —— 已經過去的不能動，那是既成事實。"""
    from ..models import AuditLog
    today = today or timezone.localdate()

    if shift.status not in (HolidayShift.STATUS_PENDING,
                            HolidayShift.STATUS_APPROVED):
        return False, f'這筆已經是「{shift.get_status_display()}」，不能改日期。'
    if shift.used_on:
        return False, '這天已經休掉了。'
    # 已經排定而且那天過了：那是既成事實，不能事後改
    if shift.target_date and shift.target_date <= today:
        return False, '原本的調休日已經過了，改不了。要再調一天請跟老闆說。'
    if new_target is not None:
        ok, reason = can_target(shift.employee, shift.source_date, new_target, today)
        if not ok:
            return False, reason

    old = shift.target_date
    shift.target_date = new_target
    shift.save(update_fields=['target_date'])
    verb = (f'已改成 {new_target.month}/{new_target.day}' if new_target
            else '已取消排定，期限內可以再排')
    AuditLog.objects.create(
        actor=actor if (actor and actor.is_authenticated) else None,
        action='update', target_model='HolidayShift', target_id=shift.pk,
        changes={'employee': shift.employee.employee_id,
                 'source_date': str(shift.source_date),
                 'target_date': {'from': str(old), 'to': str(new_target)}},
    )
    return True, f'調休日{verb}'


def decide(shift, approved, actor=None, allow_change=False):
    """核准或拒絕。改判要 allow_change —— 核准過的日別已經在影響薪資了。"""
    from django.utils import timezone as tz
    from ..models import AuditLog

    want = (HolidayShift.STATUS_APPROVED if approved
            else HolidayShift.STATUS_DENIED)
    was = shift.status
    name = shift.employee.user.get_full_name() or shift.employee.user.username

    for d in (shift.source_date, shift.target_date):
        if d and _locked(shift.employee, d):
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
        src = f'{shift.source_date.month}/{shift.source_date.day}'
        if shift.target_date:
            return True, (f'{name} {src} 的假已改到 '
                          f'{shift.target_date.month}/{shift.target_date.day}，'
                          f'原本那天改算平日')
        return True, (f'{name} {src} 的假已核准調移，'
                      f'{shift.deadline.month}/{shift.deadline.day} 前要排定')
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
             'target': (f'{s.target_date.month}/{s.target_date.day}'
                        if s.target_date else ''),
             'target_iso': s.target_date.isoformat() if s.target_date else '',
             'deadline': s.deadline.isoformat(),
             'deadline_label': f'{s.deadline.month}/{s.deadline.day}',
             'status': s.status,
             'status_label': s.get_status_display(),
             'state': s.state(today),
             'state_label': STATE_LABEL.get(s.state(today), s.get_status_display()),
             'can_change': (s.status in (HolidayShift.STATUS_PENDING,
                                         HolidayShift.STATUS_APPROVED)
                            and not s.used_on
                            and (s.target_date is None or s.target_date > today)),
             'days_to_deadline': s.days_to_deadline(today),
             'days_left': s.days_left(today)}
            for s in shifts
        ],
    }


# ───────────────────── 扣打的下場 ─────────────────────

def settle_elapsed(today=None):
    """排定的日子過了之後，決定那張扣打的下場。回傳 (已休, 當天仍上班的).

    真的沒來上班 → 記成已休，這張扣打結束。
    那天還是來上班了 → 不自動還他一天，也不自動加錢：那天已經算國定假日
    §39 加倍了，再補一天是老闆的決定，不是系統的。這裡只負責標出來，
    讓它出現在待處理事項上，不要靜靜過去。
    """
    from ..models import AttendanceRecord
    today = today or timezone.localdate()

    rested, worked = [], []
    for s in HolidayShift.objects.filter(
            status=HolidayShift.STATUS_APPROVED, used_on__isnull=True,
            target_date__isnull=False, target_date__lt=today
    ).select_related('employee__user'):
        punched = AttendanceRecord.objects.filter(
            employee=s.employee, timestamp__date=s.target_date).exists()
        if punched:
            worked.append(s)
            continue
        s.used_on = s.target_date
        s.save(update_fields=['used_on'])
        rested.append(s)
    return rested, worked


def worked_on_swap_day(today=None):
    """排定日已過、那天卻有打卡、而且還沒被處理掉的扣打。

    這是「假沒放到」的唯一入口，老闆要在這裡決定補不補。
    """
    from ..models import AttendanceRecord
    today = today or timezone.localdate()
    rows = []
    for s in HolidayShift.objects.filter(
            status=HolidayShift.STATUS_APPROVED, used_on__isnull=True,
            target_date__isnull=False, target_date__lt=today
    ).select_related('employee__user').order_by('target_date'):
        if AttendanceRecord.objects.filter(
                employee=s.employee, timestamp__date=s.target_date).exists():
            rows.append(s)
    return rows


def open_credits(today=None, overdue_only=False):
    """還在員工手上的扣打。overdue_only 只要已經逾期的。"""
    today = today or timezone.localdate()
    qs = HolidayShift.objects.filter(
        status=HolidayShift.STATUS_APPROVED, used_on__isnull=True
    ).select_related('employee__user')
    if overdue_only:
        qs = qs.filter(deadline__lt=today)
    return list(qs.order_by('deadline'))


def release(shift, actor=None):
    """把排定清掉，扣打回到「還沒排」—— 老闆決定補他一天時用。"""
    from ..models import AuditLog
    if shift.used_on:
        return False, '這天已經結算成已休了。'
    old = shift.target_date
    shift.target_date = None
    shift.save(update_fields=['target_date'])
    AuditLog.objects.create(
        actor=actor if (actor and actor.is_authenticated) else None,
        action='update', target_model='HolidayShift', target_id=shift.pk,
        changes={'employee': shift.employee.employee_id,
                 'target_date': {'from': str(old), 'to': None},
                 'why': '調休日當天仍出勤，扣打退回重排'},
    )
    name = shift.employee.user.get_full_name() or shift.employee.user.username
    return True, f'{name} 的調休扣打已退回，期限內可以重新排'


def mark_used(shift, actor=None):
    """老闆認定那天就算休掉了（例如他只來一下下）。"""
    from ..models import AuditLog
    if shift.used_on:
        return False, '已經是已休了。'
    shift.used_on = shift.target_date or timezone.localdate()
    shift.save(update_fields=['used_on'])
    AuditLog.objects.create(
        actor=actor if (actor and actor.is_authenticated) else None,
        action='update', target_model='HolidayShift', target_id=shift.pk,
        changes={'employee': shift.employee.employee_id,
                 'used_on': str(shift.used_on), 'why': '老闆認定已休'},
    )
    return True, '已標記為休掉了'
