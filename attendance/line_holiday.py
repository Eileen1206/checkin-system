# -*- coding: utf-8 -*-
"""LINE 推播：國定假日調移。

跟加班一樣的原則 —— 卡片只講結論，細節在網頁上。
"""
from django.conf import settings

from . import line_ui
from .utils import line_push

COLOR = line_ui.COLOR_LEAVE          # 赭黃，跟休假同一組


def _liff_url():
    liff_id = getattr(settings, 'LIFF_HOLIDAY_ID', '')
    return f'https://liff.line.me/{liff_id}' if liff_id else ''


def _pending_url():
    """老闆端的待處理事項。SITE_URL 沒設成正式網址就不給按鈕。"""
    site = getattr(settings, 'SITE_URL', '').rstrip('/')
    return f'{site}/dashboard/pending/' if site.startswith('https://') else ''


def _manager_footer():
    url = _pending_url()
    return [line_ui.uri_button('開待處理事項', url, style='secondary')] if url else []


# ───────────────────── 員工端入口 ─────────────────────

def _entry_card(lead):
    """跟加班卡片同一個原則：只講有幾天可以處理，細節在網頁上。"""
    footer = [line_ui.uri_button('🗓 開啟調休', _liff_url(), COLOR)]
    return line_ui.flex('國定假日調休', line_ui.bubble(
        '國定假日調休', COLOR,
        [line_ui.text(lead, size='md', weight='bold')], footer))


def start(employee, line_user_id):
    """「調休」的入口：一張卡、一顆開網頁的按鈕。

    先把「有幾天可以申請、手上還有幾天沒休掉」算出來 —— 點開網頁才發現
    沒事可做很浪費時間，而手上有假快到期的話更該在卡片上就看到。
    """
    from linebot.v3.messaging import TextMessage
    from django.utils import timezone

    from .models import HolidayShift
    from .utils import holiday_shift as hs

    if not _liff_url():
        return [TextMessage(text='調休申請網頁還沒設定好，請聯絡管理員。')]

    today = timezone.localdate()
    can_apply = len(hs.eligible_holidays(employee, today=today))
    held = list(HolidayShift.objects.filter(
        employee=employee, status=HolidayShift.STATUS_APPROVED,
        used_on__isnull=True).order_by('deadline'))

    parts = []
    if can_apply:
        parts.append(f'有 {can_apply} 天國定假日可以申請調移')
    if held:
        due = held[0].deadline
        parts.append(f'手上有 {len(held)} 天假還沒休，最近一天 '
                     f'{due.month}/{due.day} 到期')
    return [_entry_card('，'.join(parts) if parts
                        else '目前沒有可以調移的國定假日')]


def notify_manager(shift):
    """送審通知老闆。同一筆只送一次。"""
    manager_id = getattr(settings, 'MANAGER_LINE_USER_ID', '')
    if not manager_id:
        return False
    name = shift.employee.user.get_full_name() or shift.employee.user.username
    body = [
        line_ui.text(name, size='lg', weight='bold'),
        line_ui.text(f'{shift.source_date.month}/{shift.source_date.day} 的國定假日'
                     f'想改到 {shift.target_date.month}/{shift.target_date.day} 放',
                     size='sm'),
        line_ui.text('核准後原本那天算平日，調休日當天不要排他班。',
                     size='xs', color=line_ui.COLOR_MUTED),
    ]
    footer = _manager_footer()
    return line_push.push_once(
        manager_id,
        [line_ui.flex(f'{name} 申請調休', line_ui.bubble('國定假日調移', COLOR, body, footer))],
        dedupe_key=f'hs_req_manager_{shift.pk}')


def notify_employee(shift, approved):
    emp = shift.employee
    if not emp.line_user_id:
        return False
    src = f'{shift.source_date.month}/{shift.source_date.day}'
    if not approved:
        text = f'❌ {src} 的調休申請未核准，那天維持國定假日。'
    elif shift.target_date:
        tgt = f'{shift.target_date.month}/{shift.target_date.day}'
        text = (f'✅ {src} 的國定假日已改到 {tgt} 放\n'
                f'{src} 當天要正常上班。')
    else:
        # 還沒排的扣打 —— 把期限講清楚，不然他不知道要在什麼時候之前用掉
        due = f'{shift.deadline.month}/{shift.deadline.day}'
        text = (f'✅ {src} 的調休已核准，你有一天假可以放\n'
                f'{due} 前都可以排，到網頁上選日子。\n'
                f'{src} 當天要正常上班。')
    return line_push.push_once(
        emp.line_user_id, text,
        dedupe_key=f'hs_done_{shift.pk}_{shift.status}')


def nudge_employee(shift, today):
    """催員工把還沒排的那天排掉。"""
    emp = shift.employee
    if not emp.line_user_id:
        return False
    left = shift.days_to_deadline(today)
    due = f'{shift.deadline.month}/{shift.deadline.day}'
    body = [
        line_ui.text(f'你有一天調休還沒排', size='md', weight='bold'),
        line_ui.text(f'{due} 前要休掉・剩 {left} 天',
                     size='sm', color=line_ui.COLOR_MUTED),
    ]
    url = _liff_url()
    msgs = ([line_ui.flex('調休還沒排',
                          line_ui.bubble('國定假日調休', COLOR, body,
                                         [line_ui.uri_button('📅 現在排', url, COLOR)]))]
            if url else f'📅 你有一天調休還沒排，{due} 前要休掉，剩 {left} 天。')
    # 一週催一次就好，不要天天吵
    week = today.isocalendar()[:2]
    return line_push.push_once(
        emp.line_user_id, msgs,
        dedupe_key=f'hs_nudge_{shift.pk}_{week[0]}_{week[1]}',
        ttl=14 * 24 * 3600)


def remind_manager_overdue(shifts, today):
    """逾期未休：一直吵老闆，直到他排掉或折現。"""
    manager_id = getattr(settings, 'MANAGER_LINE_USER_ID', '')
    if not manager_id or not shifts:
        return False
    body = [line_ui.text(f'有 {len(shifts)} 天調休逾期還沒休掉',
                         size='md', weight='bold')]
    for s in shifts[:10]:
        name = s.employee.user.get_full_name() or s.employee.user.username
        body.append(line_ui.text(
            f'{name}　{s.source_date.month}/{s.source_date.day} 的假・'
            f'{s.deadline.month}/{s.deadline.day} 到期', size='sm'))
    body.append(line_ui.text('國定假日的工資是照給的，排一天給他或在後台折現。',
                             size='xs', color=line_ui.COLOR_MUTED))
    week = today.isocalendar()[:2]
    return line_push.push_once(
        manager_id,
        [line_ui.flex('調休逾期', line_ui.bubble(
            '國定假日調休', COLOR, body, _manager_footer()))],
        dedupe_key=f'hs_overdue_{week[0]}_{week[1]}',
        ttl=14 * 24 * 3600)


def remind_manager(shifts, today):
    """提醒老闆：這幾天是調休日，不要排班。"""
    manager_id = getattr(settings, 'MANAGER_LINE_USER_ID', '')
    if not manager_id or not shifts:
        return False
    body = [line_ui.text('這幾天有人調休，別排班', size='md', weight='bold')]
    for s in shifts[:10]:
        name = s.employee.user.get_full_name() or s.employee.user.username
        body.append(line_ui.text(
            f'{s.target_date.month}/{s.target_date.day}　{name}', size='sm'))
    body.append(line_ui.text('那天來上班就是國定假日加倍，而且假還是沒放到。',
                             size='xs', color=line_ui.COLOR_MUTED))
    key = '_'.join(str(s.pk) for s in shifts[:10])
    return line_push.push_once(
        manager_id,
        [line_ui.flex('調休日提醒', line_ui.bubble('國定假日調移', COLOR, body, []))],
        dedupe_key=f'hs_remind_mgr_{today}_{key}'[:200],
        ttl=7 * 24 * 3600)
