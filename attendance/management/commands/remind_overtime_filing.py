# -*- coding: utf-8 -*-
"""截止前一天提醒員工還有加班沒申請。

申請有期限（某個月的加班只能申請到次月 5 號），但審核沒有 —— 老闆
隨時都能補核准。所以會吃虧的只有「忘記申請」的員工：過了期限時數
仍照 ×1 計薪，但拿不到 1.34／1.67／2 倍的加成，而且他不會知道。

這支指令在截止日前一天（預設 4 號）早上，把還沒申請的日子推播給他。

排程每五分鐘跑一次也不會重複發 —— 推播走 push_once，一個人一個月
只會收到一次。

    python manage.py remind_overtime_filing              # 只在 4 號早上會動
    python manage.py remind_overtime_filing --dry-run    # 看會送給誰，不送
    python manage.py remind_overtime_filing --force      # 不管今天幾號，馬上送
"""
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from attendance import line_overtime
from attendance.models import Employee
from attendance.utils import overtime as ot, payroll

# 幾點之後才送。太早發沒人看，太晚發來不及處理。
REMIND_HOUR = 10


class Command(BaseCommand):
    help = '截止日前一天提醒員工還有加班沒申請'

    def add_arguments(self, p):
        p.add_argument('--dry-run', action='store_true', help='只印出要送給誰，不推播')
        p.add_argument('--force', action='store_true', help='忽略日期與時間限制')

    def handle(self, *args, **o):
        now = timezone.localtime()
        today = now.date()
        remind_day = ot.deadline_day() - 1

        if not o['force']:
            if today.day != remind_day or now.hour < REMIND_HOUR:
                return                      # 不是時候，安靜結束

        # 要提醒的是「明天就截止」的那個月 —— 也就是上個月
        last = (today.replace(day=1) - timedelta(days=1))
        due = ot.filing_deadline(last)

        sent = 0
        for emp in (Employee.tracked
                    .select_related('user')
                    .filter(remind_enabled=True)
                    .exclude(line_user_id='')
                    .exclude(line_user_id__isnull=True)):
            view = ot.month_view(emp, last.year, last.month, today)
            days = [x for x in view['days'] if x['can_file']]
            if not days:
                continue

            name = emp.user.get_full_name() or emp.user.username
            total = sum(x['minutes'] for x in days)
            self.stdout.write(
                f"  {emp.employee_id} {name}：{len(days)} 天未申請，"
                f"合計 {payroll.fmt_hm(total)}")

            if o['dry_run']:
                continue
            if line_overtime.remind_filing(emp, last.year, last.month, days, due):
                sent += 1

        tag = '（乾跑）' if o['dry_run'] else ''
        self.stdout.write(self.style.SUCCESS(
            f'{last.year}/{last.month:02d} 加班申請提醒{tag}：'
            f'{due.month}/{due.day} 截止，通知 {sent} 位'))
