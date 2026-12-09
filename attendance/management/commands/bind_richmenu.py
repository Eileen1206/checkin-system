"""
將 Rich Menu 綁定給所有已綁定 LINE 的員工。
每次部署時自動執行，確保新員工也有選單。
用法：python manage.py bind_richmenu

這支排在啟動腳本的 gunicorn 之前，所以它卡住 = 網站起不來。
因此每一個請求都有 timeout、整體也有預算上限，時間到就放棄剩下的；
綁不到選單只是不方便，網站起不來是停機。
"""
import time

import requests
from django.conf import settings
from django.core.management.base import BaseCommand

from attendance.models import Employee

REQUEST_TIMEOUT = 5        # 單一請求（連線＋讀取）
TOTAL_BUDGET = 60          # 整支指令的上限，超過就放棄剩下的員工


class Command(BaseCommand):
    help = '將 Rich Menu 綁定給所有已綁定 LINE 的員工'

    def handle(self, *args, **options):
        delivery_menu_id = settings.RICHMENU_DELIVERY
        staff_menu_id = settings.RICHMENU_STAFF

        if not delivery_menu_id or not staff_menu_id:
            self.stdout.write(self.style.WARNING('RICHMENU_DELIVERY 或 RICHMENU_STAFF 未設定，跳過綁定'))
            return

        token = settings.LINE_CHANNEL_ACCESS_TOKEN
        headers = {'Authorization': f'Bearer {token}'}

        employees = Employee.objects.filter(
            line_user_id__isnull=False, is_active=True
        ).exclude(line_user_id='')

        deadline = time.monotonic() + TOTAL_BUDGET
        count = failed = 0
        skipped = 0

        for emp in employees:
            if time.monotonic() > deadline:
                skipped += 1
                continue
            menu_id = delivery_menu_id if emp.is_delivery else staff_menu_id
            try:
                resp = requests.post(
                    f'https://api.line.me/v2/bot/user/{emp.line_user_id}/richmenu/{menu_id}',
                    headers=headers,
                    timeout=REQUEST_TIMEOUT,
                )
                resp.raise_for_status()
                count += 1
            except Exception as e:
                failed += 1
                self.stdout.write(self.style.WARNING(f'  綁定失敗 {emp}：{e}'))

        msg = f'Rich Menu 綁定完成，共 {count} 位員工'
        if failed:
            msg += f'（{failed} 位失敗）'
        if skipped:
            msg += f'（超過 {TOTAL_BUDGET} 秒預算，{skipped} 位略過，下次部署會再試）'
        self.stdout.write(self.style.SUCCESS(msg))
