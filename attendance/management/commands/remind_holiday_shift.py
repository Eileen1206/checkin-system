# -*- coding: utf-8 -*-
"""國定假日調休的催促排程。

這個功能的目標是「假一定要放掉」，不是「過期就折現」。所以能做的只有
盯緊它：到期前催員工排、排定日前催老闆別排班、逾期了就一直吵老闆。

每天跑一次就夠。排程每五分鐘跑也不會洗版 —— 推播都走 push_once。

    python manage.py remind_holiday_shift             # 早上 9 點後才真的送
    python manage.py remind_holiday_shift --dry-run
    python manage.py remind_holiday_shift --force
"""
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from attendance import line_holiday
from attendance.utils import holiday_shift as hs

REMIND_HOUR = 9
NUDGE_AFTER_DAYS = 30        # 核准後幾天開始催員工排
HEADS_UP_DAYS = 3            # 調休日前幾天提醒老闆別排班


class Command(BaseCommand):
    help = '催國定假日調休：催員工排、催老闆別排班、逾期一直吵'

    def add_arguments(self, p):
        p.add_argument('--dry-run', action='store_true')
        p.add_argument('--force', action='store_true', help='忽略時間限制')

    def handle(self, *args, **o):
        now = timezone.localtime()
        today = now.date()
        if not o['force'] and now.hour < REMIND_HOUR:
            return

        dry = o['dry_run']

        # ① 排定的日子過了 → 結算成已休，或標成「那天還是來上班了」
        if not dry:
            rested, worked = hs.settle_elapsed(today)
        else:
            rested, worked = [], hs.worked_on_swap_day(today)
        if rested:
            self.stdout.write(f'  {len(rested)} 張扣打休掉了')
        if worked:
            for s in worked:
                name = s.employee.user.get_full_name() or s.employee.user.username
                self.stdout.write(self.style.WARNING(
                    f'  ⚠ {name} {s.target_date} 是調休日卻有打卡 —— 假沒放到'))

        # ② 調休日快到了 → 提醒老闆別排班
        soon = [s for s in hs.open_credits(today)
                if s.target_date and 0 <= (s.target_date - today).days <= HEADS_UP_DAYS]
        if soon and not dry:
            line_holiday.remind_manager(soon, today)
        if soon:
            self.stdout.write(f'  {len(soon)} 天內有調休日，已提醒老闆')

        # ③ 還沒排、而且核准超過一個月 → 催員工
        nudged = 0
        for s in hs.open_credits(today):
            if s.target_date:
                continue
            if not s.processed_at:
                continue
            if (today - s.processed_at.date()).days < NUDGE_AFTER_DAYS:
                continue
            name = s.employee.user.get_full_name() or s.employee.user.username
            self.stdout.write(f'  催 {name} 排 {s.source_date} 的調休'
                              f'（{s.days_to_deadline(today)} 天後到期）')
            if not dry and line_holiday.nudge_employee(s, today):
                nudged += 1

        # ④ 逾期未休 → 一直吵老闆，直到他排掉或折現
        overdue = hs.open_credits(today, overdue_only=True)
        if overdue and not dry:
            line_holiday.remind_manager_overdue(overdue, today)
        if overdue:
            self.stdout.write(self.style.WARNING(
                f'  ⚠ {len(overdue)} 張扣打已逾期還沒休掉'))

        tag = '（乾跑）' if dry else ''
        self.stdout.write(self.style.SUCCESS(
            f'調休催促完成{tag}：休掉 {len(rested)}、'
            f'當天仍上班 {len(worked)}、催員工 {nudged}、逾期 {len(overdue)}'))
