"""LINE 員工端：加班申請。

設計原則與排休／請假一致 —— 全程按鈕，員工不用打字，更不用自己算時數。
系統從打卡算好超時幾分鐘，員工只要確認那天要不要申請。

加班要核准才有加成倍率；沒申請的時數仍照 ×1 給（勞基法上只要有加班
事實就有給付義務），所以這裡的門檻放低：列出所有可申請的日子讓員工點。
"""
from datetime import datetime

from django.conf import settings
from django.utils import timezone

from linebot.v3.messaging import TextMessage

from . import line_ui
from .models import OvertimeRequest
from .utils import line_push, overtime, payroll


DRAFT_PREFIX = 'ot'
COLOR = line_ui.COLOR_OVERTIME
MAX_LIST = 8             # 一次最多列幾天，卡片太長反而難按


# ───────────────────── 畫面 ─────────────────────

def _liff_url():
    liff_id = getattr(settings, 'LIFF_OVERTIME_ID', '')
    return f'https://liff.line.me/{liff_id}' if liff_id else ''


def _web_button(label='📋 用網頁看整月'):
    url = _liff_url()
    return [line_ui.uri_button(label, url, style='secondary')] if url else []


def _ask_which_day(days):
    body = [line_ui.text('選擇要申請加班的日子', color=line_ui.COLOR_MUTED)]
    footer = [
        line_ui.button(
            f"{line_ui.fmt_date(x['date'])}　{x['cls']}　{x['hm']}",
            f"action=ot_pick&date={x['date']}",
            COLOR,
        )
        for x in days[:MAX_LIST]
    ]
    footer += _web_button('📋 用網頁一次選多天')
    footer.append(line_ui.button('✖ 取消', 'action=ot_cancel', style='secondary'))
    return line_ui.flex('加班申請', line_ui.bubble('加班申請', COLOR, body, footer))


def _confirm(draft):
    body = [
        line_ui.text('確認送出', size='xs', color=line_ui.COLOR_MUTED, weight='bold'),
        line_ui.text(f"日期　{line_ui.fmt_date(draft['date'])}", size='md'),
        line_ui.text(f"日別　{draft['cls']}", size='md'),
        line_ui.text(f"加班　{draft['hm']}", size='md'),
        line_ui.text('時數由打卡紀錄計算，核准後才會有加成。',
                     size='xs', color=line_ui.COLOR_MUTED),
    ]
    footer = [
        line_ui.button('✅ 送出申請', 'action=ot_submit', line_ui.COLOR_INK),
        line_ui.button('✖ 取消', 'action=ot_cancel', style='secondary'),
    ]
    return line_ui.flex('確認加班申請', line_ui.bubble('加班申請', COLOR, body, footer))


# ───────────────────── 進入點 ─────────────────────

def start(employee, line_user_id):
    line_ui.clear_draft(DRAFT_PREFIX, line_user_id)
    days = overtime.filable_days(employee)
    if not days:
        reason = overtime.no_days_reason(employee)
        web = _web_button()
        if not web:
            return [TextMessage(text=reason)]
        # 沒得申請也讓他能開網頁看整月的狀態
        return [line_ui.flex('加班申請', line_ui.bubble(
            '加班申請', COLOR, [line_ui.text(reason)], web))]
    line_ui.set_draft(DRAFT_PREFIX, line_user_id, {'days': {
        str(x['date']): {'cls': x['cls'], 'minutes': x['minutes'], 'hm': x['hm']}
        for x in days
    }})
    return [_ask_which_day(days)]


def _expired():
    return [TextMessage(text='這個申請已經逾時了，請重新點一次「加班」。')]


def handle_postback(employee, line_user_id, action, params, postback_params):
    """處理 ot_* 系列 postback；不屬於此流程則回 None。"""
    if not action.startswith('ot_'):
        return None

    if action == 'ot_cancel':
        line_ui.clear_draft(DRAFT_PREFIX, line_user_id)
        return [TextMessage(text='已取消，沒有送出任何申請。')]

    if action == 'ot_start':
        return start(employee, line_user_id)

    draft = line_ui.get_draft(DRAFT_PREFIX, line_user_id)
    if not draft:
        return _expired()

    if action == 'ot_pick':
        picked = params.get('date')
        info = (draft.get('days') or {}).get(picked)
        if not info:
            return _expired()
        draft.update({'date': picked, **info})
        line_ui.set_draft(DRAFT_PREFIX, line_user_id, draft)
        return [_confirm(draft)]

    if action == 'ot_submit':
        return _submit(employee, line_user_id, draft)

    return None


# ───────────────────── 送出 ─────────────────────

def _submit(employee, line_user_id, draft):
    if not draft.get('date'):
        return [TextMessage(text='還沒選日期，請重新點一次「加班」。')]

    d = datetime.strptime(draft['date'], '%Y-%m-%d').date()

    ok, reason = overtime.can_file(employee, d)
    if not ok:
        line_ui.clear_draft(DRAFT_PREFIX, line_user_id)
        return [TextMessage(text=f'無法申請：{reason}')]

    # 以送出當下重新計算，避免草稿放太久期間打卡被改過
    cls, minutes = payroll.overtime_minutes(employee, d)
    if not payroll.worth_filing(minutes):
        line_ui.clear_draft(DRAFT_PREFIX, line_user_id)
        note = ('這天的打卡紀錄沒有加班時數，可能已經被修改過。' if minutes <= 0 else
                f'這天超時只有 {payroll.fmt_hm(minutes)}，未滿 '
                f'{payroll.filing_threshold_minutes()} 分鐘不需要申請。\n'
                f'時數仍會照常計薪，只是沒有加成。')
        return [TextMessage(text=note)]

    req, created = OvertimeRequest.objects.get_or_create(
        employee=employee, date=d,
        defaults={'day_class': cls, 'detected_minutes': minutes,
                  'minutes': minutes, 'source': 'line'},
    )
    line_ui.clear_draft(DRAFT_PREFIX, line_user_id)

    if not created:
        return [TextMessage(text=f'{line_ui.fmt_date(d)} 的加班已經申請過了。')]

    notify_manager(req)
    return [TextMessage(
        text=f'✅ 加班申請已送出，等待老闆確認：\n'
             f'{line_ui.fmt_date(d)}　{cls}　{req.hm}'
    )]


def notify_manager(req):
    """推播給老闆，附同意／拒絕按鈕。同一筆只會送一次。"""
    manager_id = getattr(settings, 'MANAGER_LINE_USER_ID', '')
    if not manager_id:
        return

    emp_name = req.employee.user.get_full_name() or req.employee.user.username
    body = [
        line_ui.text(emp_name, size='lg', weight='bold'),
        line_ui.text(f'{line_ui.fmt_date(req.date)}　{req.day_class}',
                     size='sm', color=line_ui.COLOR_MUTED),
        {'type': 'separator', 'margin': 'md'},
        line_ui.text(f'加班 {req.hm}', size='md', weight='bold'),
        line_ui.text('核准後才會套加成倍率。', size='xs', color=line_ui.COLOR_MUTED),
    ]
    footer = [{
        'type': 'box', 'layout': 'horizontal', 'spacing': 'sm',
        'contents': [
            line_ui.button('✅ 同意', f'action=ot_approve&pk={req.pk}', line_ui.COLOR_INK),
            line_ui.button('❌ 拒絕', f'action=ot_deny&pk={req.pk}', style='secondary'),
        ],
    }]
    line_push.push_once(
        manager_id,
        [line_ui.flex(f'{emp_name} 申請加班',
                      line_ui.bubble('加班申請', COLOR, body, footer))],
        dedupe_key=f'ot_req_manager_{req.pk}',
    )


def notify_employee(req, approved):
    emp = req.employee
    if not emp.line_user_id:
        return
    when = line_ui.fmt_date(req.date)
    if approved:
        text = f'✅ {when} 的加班申請已核准：{req.hm}'
    else:
        text = f'❌ {when} 的加班申請未核准。\n該時段仍會照一般工資計算。'
    # 鍵帶 revision：改判是新的一次決定，不能被 24 小時的去重擋掉
    line_push.push_once(
        emp.line_user_id, text,
        dedupe_key=f'ot_req_emp_{req.pk}_{req.revision}_'
                   f'{"approved" if approved else "denied"}',
    )


# ───────────────────── 批次通知老闆 ─────────────────────

BATCH_TTL = 7 * 24 * 3600


def stash_batch(reqs):
    """把一批申請的 pk 寄放在快取，postback 只帶一個短 key。

    postback data 有長度上限，日期一多就塞不下，所以不直接串 pk。
    """
    import uuid
    from django.core.cache import cache
    key = uuid.uuid4().hex[:12]
    cache.set(f'ot_batch_{key}', [r.pk for r in reqs], BATCH_TTL)
    return key


def pop_batch(key):
    from django.core.cache import cache
    return cache.get(f'ot_batch_{key}') or []


def notify_manager_batch(reqs):
    """一次送多天時，給老闆一張彙總卡，不要洗版成好幾張。"""
    if not reqs:
        return
    if len(reqs) == 1:
        return notify_manager(reqs[0])

    manager_id = getattr(settings, 'MANAGER_LINE_USER_ID', '')
    if not manager_id:
        return

    emp = reqs[0].employee
    emp_name = emp.user.get_full_name() or emp.user.username
    total = sum(r.minutes for r in reqs)

    body = [
        line_ui.text(emp_name, size='lg', weight='bold'),
        line_ui.text(f'一次申請 {len(reqs)} 天', size='sm', color=line_ui.COLOR_MUTED),
        {'type': 'separator', 'margin': 'md'},
    ]
    for r in sorted(reqs, key=lambda x: x.date)[:10]:
        body.append(line_ui.text(
            f'{line_ui.fmt_date(r.date)}　{r.day_class}　{r.hm}', size='sm'))
    if len(reqs) > 10:
        body.append(line_ui.text(f'⋯ 另外 {len(reqs) - 10} 天',
                                 size='xs', color=line_ui.COLOR_MUTED))
    body += [
        {'type': 'separator', 'margin': 'md'},
        line_ui.text(f'合計 {payroll.fmt_hm(total)}', size='md', weight='bold'),
    ]

    key = stash_batch(reqs)
    footer = [
        line_ui.button('✅ 全部同意', f'action=ot_approve_all&b={key}', line_ui.COLOR_INK),
        line_ui.button('逐筆處理（開後台）', f'action=ot_open_pending', style='secondary'),
    ]
    line_push.push_once(
        manager_id,
        [line_ui.flex(f'{emp_name} 申請加班 {len(reqs)} 天',
                      line_ui.bubble('加班申請', COLOR, body, footer))],
        dedupe_key=f'ot_batch_{key}',
    )
