"""加班申請的可申請範圍判定。

期限綁在發薪流程上：某個月的加班，可以申請到次月 5 號為止（含當天），
因為 10 號發薪，中間要留時間審核與結算。過期的要老闆開該月的補申請
窗口。已結算鎖定的月份一律擋掉。
"""
from datetime import date, timedelta

from django.conf import settings
from django.utils import timezone

from ..models import OvertimeFilingWindow, OvertimeRequest, PayrollRecord
from . import payroll


def deadline_day():
    """次月幾號截止（含當天）。"""
    return getattr(settings, 'OVERTIME_FILING_DEADLINE_DAY', 5)


def filing_deadline(d):
    """d 所屬月份的加班，最晚可以申請到哪一天（含當天）。"""
    year, month = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    return date(year, month, deadline_day())


def window_is_open(year, month):
    return OvertimeFilingWindow.objects.filter(
        year=year, month=month, is_open=True).exists()


def is_locked(emp, year, month):
    return PayrollRecord.objects.filter(
        employee=emp, year=year, month=month, locked=True).exists()


def can_file(emp, d, today=None):
    """這個日期在不在申請期限內。回傳 (可否, 原因)，原因是給員工看的句子。

    只管期限，不管時數 —— 時數門檻由呼叫端用 payroll.worth_filing() 判斷，
    訊息才分得出「那天根本沒加班」與「有但未達門檻」。
    """
    today = today or timezone.localdate()

    if d > today:
        return False, '還沒到的日子不能先申請。'
    if is_locked(emp, d.year, d.month):
        return False, f'{d.year}/{d.month:02d} 的薪資已結算鎖定，請先請老闆解鎖。'
    if today <= filing_deadline(d):
        return True, ''
    if window_is_open(d.year, d.month):
        return True, ''
    due = filing_deadline(d)
    return False, (f'{d.year}/{d.month:02d} 的加班申請已於 '
                   f'{due.month}/{due.day} 截止，要補申請請跟老闆說。')


def filable_days(emp, today=None, limit=40):
    """列出員工現在可以申請的日子。

    條件：有加班事實、還沒申請過、在可申請範圍內。
    回傳 [{'date', 'cls', 'minutes', 'hm'}]，由近而遠。

    limit 要放得夠大 —— 期限是次月 5 號，月初時整個上個月都還能申請，
    一個月可能有二三十天有加班，截斷的話卡片上的天數就是錯的。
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
        cls, minutes = payroll.overtime_minutes(emp, d)
        if not payroll.worth_filing(minutes):
            continue
        ok, _ = can_file(emp, d, today)
        if not ok:
            continue
        results.append({
            'date': d, 'cls': cls, 'minutes': minutes,
            'hm': payroll.fmt_hm(minutes),
        })
        if len(results) >= limit:
            break
    return results


def no_days_reason(emp, today=None):
    """沒有可申請的日子時，告訴員工為什麼。

    看的範圍要跟期限一致 —— 月初時上個月整個都還能申請，只看最近
    一週會講出「最近沒有加班紀錄」這種跟畫面對不起來的話。
    """
    today = today or timezone.localdate()
    first_this = today.replace(day=1)
    # 還沒過截止日的話，上個月整個月也還在期限內
    earliest = ((first_this - timedelta(days=1)).replace(day=1)
                if today.day <= deadline_day() else first_this)
    span = (today - earliest).days + 1
    recent = [payroll.overtime_minutes(emp, today - timedelta(days=b))[1]
              for b in range(0, span)]
    if not any(recent):
        return '這段期間沒有加班紀錄。'
    if not any(payroll.worth_filing(m) for m in recent):
        return (f'超時都未滿 {payroll.filing_threshold_minutes()} 分鐘，'
                f'不需要申請。\n這些時數仍會照常計薪，只是沒有加成。')
    due = filing_deadline(today)
    return (f'可申請的日子都申請過了。\n'
            f'本月的加班可以申請到 {due.month}/{due.day}；'
            f'更早的要請老闆開放補申請。')


# ───────────────────── 整月一覽（LIFF 網頁用） ─────────────────────

STATUS_LABEL = {
    'none': '未申請',
    OvertimeRequest.STATUS_PENDING: '待審核',
    OvertimeRequest.STATUS_APPROVED: '已核准',
    OvertimeRequest.STATUS_DENIED: '未核准',
}


def month_view(emp, year, month, today=None):
    """某員工某月的加班一覽，一頁看完。

    每天都帶「現在能不能申請」與原因，前端只要照著畫，不用自己判斷規則。
    """
    from calendar import monthrange
    from datetime import date as _date

    today = today or timezone.localdate()
    last = monthrange(year, month)[1]

    reqs = {r.date: r for r in OvertimeRequest.objects.filter(
        employee=emp, date__year=year, date__month=month)}

    days, total, approved_total = [], 0, 0
    pending = filable = 0
    for n in range(1, last + 1):
        d = _date(year, month, n)
        if d > today:
            break
        cls, minutes = payroll.overtime_minutes(emp, d)
        if minutes <= 0:
            continue

        req = reqs.get(d)
        status = req.status if req else 'none'
        ok, reason = can_file(emp, d, today)
        if ok and not payroll.worth_filing(minutes):
            ok, reason = False, (
                f'超時未滿 {payroll.filing_threshold_minutes()} 分鐘，不需要申請。'
                f'時數仍會照常計薪，只是沒有加成。')
        # 已經申請過的就不用再申請了，不是「不能」
        if req:
            ok, reason = False, ''

        total += minutes
        if status == OvertimeRequest.STATUS_APPROVED:
            approved_total += min(req.minutes, minutes)
        elif status == OvertimeRequest.STATUS_PENDING:
            pending += 1
        if ok:
            filable += 1

        days.append({
            'date': d.isoformat(),
            'day': d.day,
            'weekday': '一二三四五六日'[d.weekday()],
            'cls': cls,
            'minutes': minutes,
            'hm': payroll.fmt_hm(minutes),
            'status': status,
            'status_label': STATUS_LABEL[status],
            'approved_hm': payroll.fmt_hm(min(req.minutes, minutes)) if req and
                           status == OvertimeRequest.STATUS_APPROVED else '',
            'can_file': ok,
            'reason': reason,
        })

    from ..models import AttendanceDispute
    disputes = [
        {
            'date': x.date.isoformat(),
            'day': x.date.day,
            'weekday': '一二三四五六日'[x.date.weekday()],
            'message': x.message,
            'status': x.status,
            'status_label': x.get_status_display(),
            'reply': x.reply,
        }
        for x in AttendanceDispute.objects.filter(
            employee=emp, date__year=year, date__month=month).order_by('date')
    ]

    return {
        'year': year,
        'month': month,
        'days': days,
        'disputes': disputes,
        'locked': is_locked(emp, year, month),
        'window_open': window_is_open(year, month),
        'summary': {
            'total_hm': payroll.fmt_hm(total),
            'approved_hm': payroll.fmt_hm(approved_total),
            'days_count': len(days),
            'pending': pending,
            'filable': filable,
        },
    }


# ───────────────────── 核准／拒絕（唯一入口） ─────────────────────

def decide(req, approved, actor=None, allow_change=False, minutes=None):
    """處理一筆加班申請。回傳 (成功與否, 給人看的訊息)。

    LINE、待處理事項、薪資明細、加班審核頁都走這裡 —— 之前各自實作，結果是
    有的擋、有的覆蓋、有的什麼都不做也不說，老闆根本不知道按下去發生什麼。

    allow_change：已經決定過的能不能改判。有確認對話框的後台給 True；
    LINE 卡片給 False —— 翻到舊卡片誤觸就改掉金額太危險。

    minutes：核准時可以改小（例如他留到 20:30 但只認到 20:00）。
    上限是系統偵測到的時數 —— 核准不能無中生有，往上加要先補正打卡。
    """
    from django.utils import timezone as tz
    from ..models import AuditLog, OvertimeRequest

    want = (OvertimeRequest.STATUS_APPROVED if approved
            else OvertimeRequest.STATUS_DENIED)
    was = req.status
    was_minutes = req.minutes
    name = req.employee.user.get_full_name() or req.employee.user.username

    # 已鎖定的月份改了也不會影響已發的金額，存下去只會讓人以為改好了
    if is_locked(req.employee, req.date.year, req.date.month):
        return False, (f'{req.date} 屬於已結算鎖定的月份，金額是凍結的。'
                       f'請先到薪資頁解鎖，改完再重新結算。')

    new_minutes = was_minutes
    if approved and minutes is not None:
        if minutes <= 0:
            return False, '核准時數要大於 0。整天不計的話請按「不計」。'
        if minutes > req.detected_minutes:
            return False, (f'核准時數不能超過系統偵測到的 '
                           f'{payroll.fmt_hm(req.detected_minutes)}。'
                           f'時數不對的話請先補正打卡。')
        new_minutes = minutes

    changed_minutes = approved and new_minutes != was_minutes
    if was == want and not changed_minutes:
        verb = '核准' if approved else '不計'
        return False, f'{name} {req.date} 的加班已經是「{verb}」了，沒有變動。'

    if was != OvertimeRequest.STATUS_PENDING and not allow_change:
        return False, (f'{name} {req.date} 的加班已經處理過了'
                       f'（目前：{req.get_status_display()}）。'
                       f'要改判請到加班審核頁操作。')

    req.status = want
    req.minutes = new_minutes
    req.revision += 1
    req.processed_at = tz.now()
    req.processed_by = actor
    req.save(update_fields=['status', 'minutes', 'revision',
                            'processed_at', 'processed_by'])

    # 錢的決定一定要留痕：誰、何時、從什麼改成什麼
    AuditLog.objects.create(
        actor=actor if (actor and actor.is_authenticated) else None,
        action='update',
        target_model='OvertimeRequest',
        target_id=req.pk,
        changes={
            'employee': req.employee.employee_id,
            'date': str(req.date),
            'minutes': ({'from': was_minutes, 'to': req.minutes}
                        if changed_minutes else req.minutes),
            'status': {'from': was, 'to': want},
            'revision': req.revision,
        },
    )

    from .. import line_overtime
    line_overtime.notify_employee(req, approved)

    cut = ''
    if changed_minutes and new_minutes < req.detected_minutes:
        cut = f'（偵測 {payroll.fmt_hm(req.detected_minutes)}，' \
              f'核准 {payroll.fmt_hm(new_minutes)}）'

    verb = '已核准' if approved else '已標記不計'
    if was == OvertimeRequest.STATUS_PENDING:
        extra = '，加成會算進加班費' if approved else '，時數仍照 ×1 計入底薪'
        return True, f'{name} {req.date} 的加班{verb}{cut}{extra}'

    old_label = dict(OvertimeRequest.STATUS_CHOICES).get(was, was)
    return True, (f'{name} {req.date} 的加班已改判：{old_label} → '
                  f'{req.get_status_display()}{cut}，金額已重算')
