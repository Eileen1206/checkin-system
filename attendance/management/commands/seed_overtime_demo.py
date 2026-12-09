# -*- coding: utf-8 -*-
"""塞加班測試用的打卡紀錄，讓整條申請流程跑得起來。

產生的日子刻意涵蓋每一種情境：可以馬上申請的、要開窗才能補的、
休息日、例假，必要時再加一天國定假日。

    python manage.py seed_overtime_demo --employee EMP001          # 看會做什麼
    python manage.py seed_overtime_demo --employee EMP001 --apply  # 真的寫進去
    python manage.py seed_overtime_demo --employee EMP001 --undo   # 收乾淨

預設是乾跑（只印不寫），要加 --apply 才會動資料庫。時間戳是算出來的，
同樣參數跑兩次結果一樣，所以 --undo 能精準刪掉自己建的那幾筆、
不會碰到真實打卡。
"""
from datetime import datetime, time, timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from attendance.models import AttendanceRecord, Employee, Holiday, OvertimeRequest

LUNCH_START = time(12, 0)
LUNCH_END = time(13, 0)


class Command(BaseCommand):
    help = '塞加班測試資料（打卡紀錄），讓 LINE 申請與薪資標紅都有東西可看'

    def add_arguments(self, parser):
        parser.add_argument('--employee', default='EMP001', help='工號，預設 EMP001')
        parser.add_argument('--apply', action='store_true', help='真的寫入；不加就只是乾跑')
        parser.add_argument('--undo', action='store_true', help='刪掉本指令建立的資料')
        parser.add_argument('--with-holiday', action='store_true',
                            help='另外建一天國定假日出勤（會新增 Holiday，影響全體）')
        parser.add_argument('--force', action='store_true',
                            help='該日已有打卡也照塞（預設會跳過，避免蓋掉真實資料）')

    # ── 要產生哪些日子 ──────────────────────────────────────────

    def plan(self, emp, today, with_holiday):
        """回傳 [(日期, 下班時間, 說明)]。日期都往回找，不會碰到未來。"""
        self.missing = []
        work_set = {int(x) for x in str(emp.work_days).split(',') if x.strip().isdigit()}

        def back_to(pred, start=0, limit=30):
            d = today - timedelta(days=start)
            for _ in range(limit):
                if pred(d):
                    return d
                d -= timedelta(days=1)
            return None

        is_workday = lambda d: d.weekday() in work_set            # noqa: E731
        rows = []

        # 1) 今天／昨天的平日超時 → 員工現在就能在 LINE 申請
        d = back_to(is_workday, 0)
        if d:
            rows.append((d, time(20, 0), '平日超時 2 小時（可立即申請）'))
        d2 = back_to(is_workday, (today - d).days + 1) if d else None
        if d2:
            rows.append((d2, time(19, 30), '平日超時 1.5 小時'))

        # 2) 八天前的平日 → 超出自行申請範圍，要開補申請窗口才看得到
        d3 = back_to(is_workday, 8)
        if d3 and d3 not in {r[0] for r in rows}:
            rows.append((d3, time(21, 0), '平日超時 3 小時（需開窗才能補申請）'))

        # 3) 最近的非工作日 → 休息日，整日都算加班。
        #    排六天班的員工只有週日休，那天算例假不算休息日，這裡就會排不出來。
        d4 = back_to(lambda x: x.weekday() != 6 and x.weekday() not in work_set, 0)
        if d4:
            rows.append((d4, time(17, 0), '休息日出勤 7 小時（整日皆加班）'))
        else:
            self.missing.append(
                '休息日：這位員工週一到週六都排班，週日算例假，'
                '所以排不出休息日。要測休息日請先把他的工作日改成五天。')

        # 4) 最近的週日 → 例假，時薪制整日 ×2
        d5 = back_to(lambda x: x.weekday() == 6, 0)
        if d5:
            rows.append((d5, time(16, 0), '例假出勤 6 小時（整日 ×2）'))

        # 5) 選配：國定假日
        if with_holiday:
            taken = {r[0] for r in rows}
            d6 = back_to(lambda x: x not in taken, 3)
            if d6:
                rows.append((d6, time(16, 0), '國定假日出勤 6 小時（需新增 Holiday）'))

        return rows

    def punches(self, emp, d, end):
        """那天要建立的四張卡。時間戳是算出來的，--undo 才能精準比對。"""
        start = emp.work_start_time or time(9, 0)
        out = []
        for kind, t in (('clock_in', start), ('break_start', LUNCH_START),
                        ('break_end', LUNCH_END), ('clock_out', end)):
            ts = timezone.make_aware(datetime.combine(d, t))
            out.append((kind, ts))
        return out

    # ── 主流程 ─────────────────────────────────────────────────

    def handle(self, *args, **opts):
        code = opts['employee']
        try:
            emp = Employee.objects.get(employee_id=code)
        except Employee.DoesNotExist:
            raise CommandError(f'找不到工號 {code}')

        if not emp.work_start_time or not emp.work_end_time:
            raise CommandError(f'{code} 沒有設定上下班時間，無法推算加班')

        today = timezone.localdate()
        self.missing = []
        rows = self.plan(emp, today, opts['with_holiday'])
        name = emp.user.get_full_name() or emp.user.username
        self.stdout.write(f'員工：{code} {name}　班表 {emp.work_start_time}'
                          f'–{emp.work_end_time}　工作日 {emp.work_days}')

        if opts['undo']:
            return self.undo(emp, rows, opts['apply'])

        wet = opts['apply']
        created = skipped = 0
        with transaction.atomic():
            for d, end, note in rows:
                has = AttendanceRecord.objects.filter(
                    employee=emp, timestamp__date=d).exists()
                if has and not opts['force']:
                    self.stdout.write(self.style.WARNING(
                        f'  跳過 {d}（已有打卡紀錄，要覆蓋請加 --force）── {note}'))
                    skipped += 1
                    continue

                if '國定假日' in note and wet:
                    Holiday.objects.get_or_create(
                        date=d, defaults={'name': '測試用國定假日'})

                for kind, ts in self.punches(emp, d, end):
                    if wet:
                        AttendanceRecord.objects.get_or_create(
                            employee=emp, record_type=kind, timestamp=ts,
                            defaults={'is_valid': True, 'distance_meters': 0,
                                      'source': 'admin'},
                        )
                self.stdout.write(f'  {d}（{"一二三四五六日"[d.weekday()]}）'
                                  f'{emp.work_start_time:%H:%M}–{end:%H:%M}　{note}')
                created += 1

            if not wet:
                transaction.set_rollback(True)

        for note in self.missing:
            self.stdout.write(self.style.WARNING(f'  ⚠ {note}'))

        self.stdout.write('')
        if wet:
            self.stdout.write(self.style.SUCCESS(
                f'已寫入 {created} 天（跳過 {skipped} 天）。'
                f'員工現在可以在 LINE 輸入「加班」。'))
            self.stdout.write('收乾淨：同一行指令把 --apply 換成 --undo --apply')
        else:
            self.stdout.write(self.style.WARNING(
                f'乾跑：上面 {created} 天還沒寫入。確認沒問題請加 --apply'))

    def undo(self, emp, rows, wet):
        n_rec = n_req = n_hol = 0
        with transaction.atomic():
            for d, end, note in rows:
                stamps = [ts for _, ts in self.punches(emp, d, end)]
                qs = AttendanceRecord.objects.filter(
                    employee=emp, timestamp__in=stamps)
                n_rec += qs.count()
                reqs = OvertimeRequest.objects.filter(employee=emp, date=d)
                n_req += reqs.count()
                hols = Holiday.objects.filter(date=d, name='測試用國定假日')
                n_hol += hols.count()
                if wet:
                    qs.delete()
                    reqs.delete()
                    hols.delete()
            if not wet:
                transaction.set_rollback(True)

        msg = f'打卡 {n_rec} 筆、加班申請 {n_req} 筆、測試假日 {n_hol} 筆'
        if wet:
            self.stdout.write(self.style.SUCCESS(f'已刪除 {msg}'))
        else:
            self.stdout.write(self.style.WARNING(
                f'乾跑：會刪除 {msg}。確認請加 --apply'))
