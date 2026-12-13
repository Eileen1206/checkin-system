"""LINE 員工端：加班申請（入口，實際操作在網頁）。

申請本身已經搬到 LIFF 網頁（`liff_views.liff_overtime_*`）。原本在 LINE 裡
逐日按鈕的流程移除了 —— 一次只能挑一天、看不到整個月，天數一多就得重複
點六七次；網頁可以整月勾選一次送出，還能對算錯的時數提出異議。

這裡只剩兩件事：
  1. 員工打「加班」時給一張卡，帶一顆開網頁的按鈕，順便先講本月有幾天可申請
  2. 舊卡片上那些 ot_pick／ot_submit 按鈕（聊天室裡翻得到）不讓它變成死按鈕，
     一律導到網頁

老闆端的通知與審核按鈕沒有動，仍在這個檔案下半部。

加班要核准才有加成倍率；沒申請的時數仍照 ×1 給（勞基法上只要有加班事實
就有給付義務），這點不因為入口搬到網頁而改變。
"""
from django.conf import settings

from linebot.v3.messaging import TextMessage

from . import line_ui
from .utils import line_push, overtime, payroll


DRAFT_PREFIX = 'ot'
COLOR = line_ui.COLOR_OVERTIME


# ───────────────────── 畫面 ─────────────────────

def _liff_url():
    liff_id = getattr(settings, 'LIFF_OVERTIME_ID', '')
    return f'https://liff.line.me/{liff_id}' if liff_id else ''


def _not_configured():
    """LIFF 沒設好就講實話，不要給一顆按不動的按鈕。"""
    return [TextMessage(text='加班申請網頁還沒設定好，請聯絡管理員。')]


def _entry_card(lead, sub=None):
    body = [line_ui.text(lead, size='md', weight='bold')]
    if sub:
        body.append(line_ui.text(sub, size='xs', color=line_ui.COLOR_MUTED))
    body.append(line_ui.text('時數算錯也可以在網頁上提出異議。',
                             size='xs', color=line_ui.COLOR_MUTED))
    footer = [line_ui.uri_button('📋 開啟加班申請', _liff_url(), COLOR)]
    return line_ui.flex('加班申請', line_ui.bubble('加班申請', COLOR, body, footer))


# ───────────────────── 進入點 ─────────────────────

def start(employee, line_user_id):
    """「加班」的入口：一張卡、一顆開網頁的按鈕。

    先算好本月有幾天可申請再送出去 —— 點開網頁才發現沒事可做很浪費時間。
    """
    line_ui.clear_draft(DRAFT_PREFIX, line_user_id)   # 清掉舊流程殘留的草稿
    if not _liff_url():
        return _not_configured()

    days = overtime.filable_days(employee)
    if not days:
        # 沒得申請也讓他開得了網頁，整月的狀態在那邊看得到
        return [_entry_card(overtime.no_days_reason(employee))]

    total = payroll.fmt_hm(sum(x['minutes'] for x in days))
    return [_entry_card(
        f'本月有 {len(days)} 天可以申請，合計 {total}',
        '在網頁上一次勾選送出，不用一天一天點。',
    )]


def handle_postback(employee, line_user_id, action, params, postback_params):
    """處理員工端 ot_* postback；不屬於此流程則回 None。

    老闆端的 ot_approve／ot_deny／ot_approve_all／ot_open_pending 在
    views 的 webhook 裡就處理完並 return 了，不會走到這裡。
    """
    if not action.startswith('ot_'):
        return None

    if action == 'ot_cancel':
        line_ui.clear_draft(DRAFT_PREFIX, line_user_id)
        return [TextMessage(text='已取消，沒有送出任何申請。')]

    if action == 'ot_start':
        return start(employee, line_user_id)

    # ot_pick／ot_submit 是舊流程的按鈕。聊天室往上滑就按得到，
    # 不能讓它靜靜地沒反應，也不能讓它真的建立申請。
    if action in ('ot_pick', 'ot_submit'):
        line_ui.clear_draft(DRAFT_PREFIX, line_user_id)
        if not _liff_url():
            return _not_configured()
        return [TextMessage(text='加班申請已經改到網頁上操作，這張舊卡片的按鈕不能用了。'),
                _entry_card('請改用網頁申請')]

    return None


def remind_filing(emp, year, month, days, due):
    """期限前提醒員工還有哪幾天沒申請。

    days 是 utils.overtime.month_view() 回傳的那種 dict，已經過濾成
    「現在還能申請」的那些。回傳有沒有送出。
    """
    if not emp.line_user_id or not days:
        return False

    total = sum(x['minutes'] for x in days)
    body = [
        line_ui.text(f'{month} 月的加班申請，{due.month}/{due.day} 截止',
                     size='md', weight='bold'),
        line_ui.text(f'你還有 {len(days)} 天沒申請，合計 {payroll.fmt_hm(total)}',
                     size='sm'),
        {'type': 'separator', 'margin': 'md'},
    ]
    for x in days[:8]:
        body.append(line_ui.text(
            f"{month}/{x['day']}（{x['weekday']}）　{x['cls']}　{x['hm']}", size='sm'))
    if len(days) > 8:
        body.append(line_ui.text(f'⋯ 另外 {len(days) - 8} 天',
                                 size='xs', color=line_ui.COLOR_MUTED))
    body += [
        {'type': 'separator', 'margin': 'md'},
        # 這句一定要寫：過期不是不給錢，是少了加成。不講清楚會以為被吃掉
        line_ui.text('過期後時數仍照 ×1 計薪，只是沒有加成倍率。',
                     size='xs', color=line_ui.COLOR_MUTED),
    ]

    url = _liff_url()
    if url:
        msgs = [line_ui.flex(
            f'{month} 月加班申請 {due.month}/{due.day} 截止',
            line_ui.bubble('加班申請', COLOR, body,
                           [line_ui.uri_button('📋 現在去申請', url, COLOR)]))]
    else:
        # 沒有網頁可以開，就不要送一張按不了的卡片
        msgs = '\n'.join([
            f'⏰ {month} 月的加班申請，{due.month}/{due.day} 截止',
            f'你還有 {len(days)} 天沒申請，合計 {payroll.fmt_hm(total)}。',
            '過期後時數仍照 ×1 計薪，只是沒有加成倍率。',
            '申請網頁還沒設定好，請聯絡管理員。',
        ])
    # 一個月只提醒一次，排程每五分鐘跑一次也不會洗版
    return line_push.push_once(
        emp.line_user_id, msgs,
        dedupe_key=f'ot_remind_{emp.pk}_{year}_{month:02d}',
        ttl=7 * 24 * 3600)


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
