"""LINE Flex 卡片的共用元件。

排休／請假（line_leave）與加班／調休（line_overtime）兩條流程共用，
避免同一組 helper 被複製兩份後慢慢走樣。

設計原則沿用既有的：全程按鈕與滾輪，員工不用打字。
"""
from datetime import datetime

from django.core.cache import cache
from django.utils import timezone

from linebot.v3.messaging import FlexContainer, FlexMessage


DRAFT_TTL = 900          # 草稿 15 分鐘沒動作就過期

# Castiglioni 色系
COLOR_REST = '#5E6E5E'       # 灰綠：排休
COLOR_LEAVE = '#9C8428'      # 赭黃：請假
COLOR_OVERTIME = '#B0382A'   # 紅：加班
COLOR_INK = '#1F1E21'
COLOR_MUTED = '#8A8A8A'

WEEKDAY_TXT = ['一', '二', '三', '四', '五', '六', '日']


# ───────────────────── 草稿存取 ─────────────────────

def draft_key(prefix, line_user_id):
    return f'{prefix}_draft_{line_user_id}'


def get_draft(prefix, line_user_id):
    return cache.get(draft_key(prefix, line_user_id))


def set_draft(prefix, line_user_id, draft):
    cache.set(draft_key(prefix, line_user_id), draft, DRAFT_TTL)


def clear_draft(prefix, line_user_id):
    cache.delete(draft_key(prefix, line_user_id))


# ───────────────────── 小工具 ─────────────────────

def fmt_date(d):
    """2026-09-20 → 9/20（日）"""
    if isinstance(d, str):
        d = datetime.strptime(d, '%Y-%m-%d').date()
    return f'{d.month}/{d.day}（{WEEKDAY_TXT[d.weekday()]}）'


def button(label, data, color=None, style='primary'):
    btn = {
        'type': 'button', 'height': 'sm', 'style': style,
        'action': {'type': 'postback', 'label': label, 'data': data},
    }
    if color and style == 'primary':
        btn['color'] = color
    return btn


def uri_button(label, uri, color=None, style='primary'):
    """開啟網頁（LIFF）的按鈕。"""
    btn = {
        'type': 'button', 'height': 'sm', 'style': style,
        'action': {'type': 'uri', 'label': label, 'uri': uri},
    }
    if color and style == 'primary':
        btn['color'] = color
    return btn


def date_picker_button(label, data, color):
    """日期選擇器：員工用滾輪選日期，不用打字。"""
    today = timezone.localdate()
    return {
        'type': 'button', 'height': 'sm', 'style': 'primary', 'color': color,
        'action': {
            'type': 'datetimepicker', 'label': label, 'data': data,
            'mode': 'date', 'initial': str(today), 'min': str(today),
        },
    }


def text(content, size='sm', color=COLOR_INK, weight=None):
    item = {'type': 'text', 'text': content, 'size': size,
            'color': color, 'wrap': True}
    if weight:
        item['weight'] = weight
    return item


def bubble(title, color, body_contents, footer_buttons):
    # 空的 footer box 不合法，LINE 會退件 —— 沒有按鈕就整個不要放
    if not footer_buttons:
        return {
            'type': 'bubble',
            'header': {
                'type': 'box', 'layout': 'vertical', 'backgroundColor': color,
                'paddingAll': '14px',
                'contents': [
                    {'type': 'text', 'text': title, 'color': '#FFFFFF',
                     'size': 'lg', 'weight': 'bold'},
                ],
            },
            'body': {
                'type': 'box', 'layout': 'vertical', 'spacing': 'sm',
                'contents': body_contents,
            },
        }
    return {
        'type': 'bubble',
        'header': {
            'type': 'box', 'layout': 'vertical', 'backgroundColor': color,
            'paddingAll': '14px',
            'contents': [
                {'type': 'text', 'text': title, 'color': '#FFFFFF',
                 'size': 'lg', 'weight': 'bold'},
            ],
        },
        'body': {
            'type': 'box', 'layout': 'vertical', 'spacing': 'sm',
            'contents': body_contents,
        },
        'footer': {
            'type': 'box', 'layout': 'vertical', 'spacing': 'sm',
            'contents': footer_buttons,
        },
    }


def flex(alt_text, bubble_dict):
    return FlexMessage(alt_text=alt_text,
                       contents=FlexContainer.from_dict(bubble_dict))
