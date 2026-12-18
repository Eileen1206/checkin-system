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
    footer = [line_ui.button('開待處理事項', 'action=hs_open_pending', style='secondary')]
    return line_push.push_once(
        manager_id,
        [line_ui.flex(f'{name} 申請調休', line_ui.bubble('國定假日調移', COLOR, body, footer))],
        dedupe_key=f'hs_req_manager_{shift.pk}')


def notify_employee(shift, approved):
    emp = shift.employee
    if not emp.line_user_id:
        return False
    src = f'{shift.source_date.month}/{shift.source_date.day}'
    tgt = f'{shift.target_date.month}/{shift.target_date.day}'
    if approved:
        text = (f'✅ {src} 的國定假日已改到 {tgt} 放\n'
                f'{src} 當天要正常上班。')
    else:
        text = f'❌ {src} 的調休申請未核准，那天維持國定假日。'
    return line_push.push_once(
        emp.line_user_id, text,
        dedupe_key=f'hs_done_{shift.pk}_{shift.status}')


def remind_employee(shift, today):
    """提醒員工調休日快到了（或還有多久）。"""
    emp = shift.employee
    if not emp.line_user_id:
        return False
    tgt = f'{shift.target_date.month}/{shift.target_date.day}'
    body = [
        line_ui.text(f'你的調休日是 {tgt}', size='md', weight='bold'),
        line_ui.text(f'還有 {shift.days_left(today)} 天・要改日期還來得及',
                     size='sm', color=line_ui.COLOR_MUTED),
    ]
    url = _liff_url()
    footer = [line_ui.uri_button('📅 改調休日', url, COLOR)] if url else []
    msgs = ([line_ui.flex(f'調休日 {tgt}',
                          line_ui.bubble('國定假日調移', COLOR, body, footer))]
            if url else f'📅 你的調休日是 {tgt}，還有 {shift.days_left(today)} 天。')
    return line_push.push_once(
        emp.line_user_id, msgs,
        dedupe_key=f'hs_remind_emp_{shift.pk}_{shift.target_date}',
        ttl=90 * 24 * 3600)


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
