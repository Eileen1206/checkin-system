import json
from unittest.mock import patch
from django.test import TestCase, Client, override_settings
from django.contrib.auth.models import User
from django.urls import reverse
from django.core.cache import cache
from attendance.models import (
    Employee, Customer, AttendanceRecord, DeliverySession, DeliveryTask, LeaveRecord,
)
from django.utils import timezone
from datetime import date, datetime, timedelta
from attendance.utils import routing, scheduling, payroll


class LoginRequiredTest(TestCase):
    """未登入時應被導向登入頁"""

    def test_dashboard_redirects_to_login(self):
        resp = self.client.get('/dashboard/')
        self.assertRedirects(resp, '/accounts/login/?next=/dashboard/')

    def test_employee_list_redirects_to_login(self):
        resp = self.client.get('/dashboard/employees/')
        self.assertEqual(resp.status_code, 302)

    def test_salary_redirects_to_login(self):
        resp = self.client.get('/dashboard/salary/')
        self.assertEqual(resp.status_code, 302)


class DashboardAccessTest(TestCase):
    """登入後可以正常開啟各頁面"""

    def setUp(self):
        self.user = User.objects.create_user(
            username='testadmin', password='testpass123',
            is_staff=True, is_superuser=True,
        )
        self.client.login(username='testadmin', password='testpass123')

    def test_dashboard_index(self):
        resp = self.client.get('/dashboard/')
        self.assertEqual(resp.status_code, 200)

    def test_employee_list(self):
        resp = self.client.get('/dashboard/employees/')
        self.assertEqual(resp.status_code, 200)

    def test_customer_list(self):
        resp = self.client.get('/dashboard/customers/')
        self.assertEqual(resp.status_code, 200)

    def test_salary_page(self):
        resp = self.client.get('/dashboard/salary/')
        self.assertEqual(resp.status_code, 200)

    def test_binding_list(self):
        resp = self.client.get('/dashboard/binding/')
        self.assertEqual(resp.status_code, 200)


class EmployeeModelTest(TestCase):
    """Employee model 基本行為"""

    def setUp(self):
        self.user = User.objects.create_user(
            username='emp1', password='pass',
            first_name='小明', last_name='王',
        )
        self.employee = Employee.objects.create(
            user=self.user,
            employee_id='E001',
            department='業務',
            employment_type='monthly',
            monthly_salary=30000,
        )

    def test_str(self):
        self.assertIn('E001', str(self.employee))

    def test_is_delivery_default_false(self):
        self.assertFalse(self.employee.is_delivery)

    def test_fuel_allowance_default_zero(self):
        self.assertEqual(self.employee.fuel_daily_allowance, 0)


class CustomerModelTest(TestCase):
    """Customer model 基本行為"""

    def setUp(self):
        self.customer = Customer.objects.create(
            customer_id='C001',
            name='測試客戶',
            address='台中市西區',
        )

    def test_is_active_default_true(self):
        self.assertTrue(self.customer.is_active)


class AttendanceRecordTest(TestCase):
    """打卡紀錄基本行為"""

    def setUp(self):
        user = User.objects.create_user(username='emp2', password='pass')
        self.employee = Employee.objects.create(
            user=user,
            employee_id='E002',
            department='倉儲',
        )

    def test_create_clock_in(self):
        record = AttendanceRecord.objects.create(
            employee=self.employee,
            record_type='clock_in',
        )
        self.assertEqual(record.record_type, 'clock_in')
        self.assertTrue(record.is_valid)

    def test_get_today_records(self):
        AttendanceRecord.objects.create(
            employee=self.employee,
            record_type='clock_in',
        )
        records = AttendanceRecord.get_today_records(self.employee)
        self.assertEqual(records.count(), 1)


class WebhookSignatureTest(TestCase):
    """LINE Webhook 簽名驗證"""

    def test_webhook_rejects_invalid_signature(self):
        resp = self.client.post(
            '/attendance/webhook/',
            data=b'{}',
            content_type='application/json',
            HTTP_X_LINE_SIGNATURE='invalid-signature',
        )
        self.assertEqual(resp.status_code, 400)

    def test_webhook_rejects_missing_signature(self):
        resp = self.client.post(
            '/attendance/webhook/',
            data=b'{}',
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 400)

    def test_webhook_returns_200_on_handler_error(self):
        """處理事件時發生非簽章錯誤，webhook 仍須回 200，避免 LINE 反覆重送。"""
        from attendance import views
        with patch.object(views.handler, 'handle', side_effect=RuntimeError('boom')):
            resp = self.client.post(
                '/attendance/webhook/',
                data=b'{}',
                content_type='application/json',
                HTTP_X_LINE_SIGNATURE='whatever',
            )
        self.assertEqual(resp.status_code, 200)


class RouteDriveCacheTest(TestCase):
    """行車時間預估：只讀路徑不得同步呼叫 ORS，避免 worker timeout"""

    def setUp(self):
        cache.clear()
        # 公司座標（get_office_coords 由 A000 客戶取得）
        Customer.objects.create(
            customer_id='A000', name='公司', address='公司地址',
            lat='25.033000', lng='121.565000',
        )
        self.customer = Customer.objects.create(
            customer_id='C001', name='客戶一', address='客戶地址',
            lat='25.040000', lng='121.560000',
        )

    def test_client_has_bounded_retry_window(self):
        """ORS client 必須設短 retry_timeout，避免伺服器掛掉時重試到 worker timeout。"""
        with patch.object(routing.openrouteservice, 'Client') as Client:
            routing.get_client()
        kwargs = Client.call_args.kwargs
        self.assertIn('retry_timeout', kwargs)
        self.assertLessEqual(kwargs['retry_timeout'], 10)
        self.assertFalse(kwargs.get('retry_over_query_limit', True))

    def test_cache_only_never_calls_ors(self):
        """cache_only=True 且快取未命中時回傳 None，且不建立 ORS client。"""
        with patch.object(routing, 'get_client',
                          side_effect=AssertionError('不應呼叫 ORS')) as m:
            result = routing.get_route_drive_minutes(
                [self.customer], cache_only=True
            )
        self.assertIsNone(result)
        m.assert_not_called()

    def test_cache_only_returns_warmed_value(self):
        """寫入路徑預熱後，cache_only 應直接回傳快取值、仍不呼叫 ORS。"""
        fake_response = {'routes': [{'summary': {'duration': 600}}]}  # 10 分鐘
        with patch.object(routing, 'get_client') as get_client:
            get_client.return_value.directions.return_value = fake_response
            warmed = routing.get_route_drive_minutes([self.customer])
        self.assertEqual(warmed, 10.0)

        with patch.object(routing, 'get_client',
                          side_effect=AssertionError('不應呼叫 ORS')):
            cached = routing.get_route_drive_minutes(
                [self.customer], cache_only=True
            )
        self.assertEqual(cached, 10.0)


class DashboardNoBlockingCallTest(TestCase):
    """儀表板即使 ORS 掛掉也要能正常渲染（不因外部 API 卡住而 500/timeout）"""

    def setUp(self):
        cache.clear()
        admin = User.objects.create_user(
            username='boss', password='pass12345',
            is_staff=True, is_superuser=True,
        )
        self.client.login(username='boss', password='pass12345')

        Customer.objects.create(
            customer_id='A000', name='公司', address='公司地址',
            lat='25.033000', lng='121.565000',
        )
        customer = Customer.objects.create(
            customer_id='C001', name='客戶一', address='客戶地址',
            lat='25.040000', lng='121.560000',
        )
        driver_user = User.objects.create_user(username='driver', password='x')
        employee = Employee.objects.create(
            user=driver_user, employee_id='D001',
            department='外送', is_delivery=True,
        )
        today = timezone.localdate()
        session = DeliverySession.objects.create(
            employee=employee, date=today, trip_number=1,
            pushed_at=timezone.now(),
        )
        DeliveryTask.objects.create(
            employee=employee, date=today, order=1,
            customer=customer, customer_name=customer.name,
            address=customer.address, status='pending', session=session,
        )

    def test_dashboard_renders_when_ors_unavailable(self):
        with patch.object(routing, 'get_client',
                          side_effect=AssertionError('儀表板不應呼叫 ORS')):
            resp = self.client.get('/dashboard/')
        self.assertEqual(resp.status_code, 200)


class DeliveryPushErrorTest(TestCase):
    """LINE 推播失敗時，delivery_push 須回滾並提示，而非回 500 錯誤頁"""

    def setUp(self):
        cache.clear()
        admin = User.objects.create_user(
            username='boss2', password='pass12345',
            is_staff=True, is_superuser=True,
        )
        self.client.login(username='boss2', password='pass12345')

        driver_user = User.objects.create_user(
            username='driver2', password='x', first_name='一', last_name='王',
        )
        self.employee = Employee.objects.create(
            user=driver_user, employee_id='D009',
            department='外送', is_delivery=True, line_user_id='Utest009',
        )
        customer = Customer.objects.create(
            customer_id='C009', name='客戶九', address='客戶地址',
            lat='25.040000', lng='121.560000',
        )
        DeliveryTask.objects.create(
            employee=self.employee, date=timezone.localdate(), order=1,
            customer=customer, customer_name=customer.name,
            address=customer.address, status='pending',
        )

    def test_push_failure_rolls_back_and_avoids_500(self):
        from attendance.dashboard_views import delivery_views
        with patch.object(delivery_views, 'MessagingApi') as MessagingApi:
            MessagingApi.return_value.push_message.side_effect = Exception('LINE 500')
            resp = self.client.post('/dashboard/delivery/push/', {
                'employee_id': self.employee.pk,
                'date': str(timezone.localdate()),
            })
        # 應為轉址（回送貨規劃頁），而非 500 錯誤頁
        self.assertEqual(resp.status_code, 302)
        # 本趟已回滾，不留半殘趟次
        self.assertEqual(DeliverySession.objects.count(), 0)
        # 任務退回未推播狀態（session 為空、仍為 pending）
        task = DeliveryTask.objects.get()
        self.assertIsNone(task.session)
        self.assertEqual(task.status, 'pending')


class SchedulingLogicTest(TestCase):
    """一例一休判定：週日公休為例假，只看週一~週六是否排了休息日"""

    def _week(self, anchor):
        """由任一日期取得其所在週的週一~週日 7 個 date。"""
        monday = anchor - timedelta(days=anchor.weekday())
        return [monday + timedelta(days=i) for i in range(7)]

    def test_no_weekday_leave_is_missing(self):
        """整週沒排平日休 → 缺休（即使固定週休二也一樣）。"""
        week = self._week(date(2026, 8, 15))
        st = scheduling.week_rest_status(week, set(), required=1)
        self.assertFalse(st['compliant'])
        self.assertEqual(st['weekday_rest'], 0)
        self.assertEqual(st['shortfall'], 1)

    def test_one_weekday_leave_is_compliant(self):
        week = self._week(date(2026, 8, 15))
        tuesday = week[1]
        st = scheduling.week_rest_status(week, {tuesday}, required=1)
        self.assertTrue(st['compliant'])
        self.assertEqual(st['weekday_rest'], 1)

    def test_sunday_leave_does_not_count(self):
        """週日已是公休（例假），週日放假不算平日休息日。"""
        week = self._week(date(2026, 8, 15))
        sunday = week[6]
        st = scheduling.week_rest_status(week, {sunday}, required=1)
        self.assertFalse(st['compliant'])
        self.assertEqual(st['weekday_rest'], 0)

    def test_required_two_needs_two_weekday_rests(self):
        week = self._week(date(2026, 8, 15))
        st = scheduling.week_rest_status(week, {week[1]}, required=2)
        self.assertFalse(st['compliant'])
        self.assertEqual(st['shortfall'], 1)

    def test_iter_month_weeks_covers_month(self):
        weeks = scheduling.iter_month_weeks(2026, 8)
        self.assertTrue(weeks)
        for wk in weeks:
            self.assertEqual(len(wk['dates']), 7)
            self.assertEqual(wk['dates'][0].weekday(), 0)   # 週一起算
            self.assertEqual(wk['dates'][6].weekday(), 6)   # 週日結束
        # 8/1 與 8/31 都要被某一週涵蓋
        all_days = {d for wk in weeks for d in wk['dates']}
        self.assertIn(date(2026, 8, 1), all_days)
        self.assertIn(date(2026, 8, 31), all_days)

    def test_understaffed_days_threshold(self):
        d1, d2 = date(2026, 8, 10), date(2026, 8, 11)
        by_date = scheduling.group_leaves_by_date([
            (d1, '甲'), (d1, '乙'),   # 2 人
            (d2, '丙'),               # 1 人
        ])
        result = scheduling.understaffed_days(by_date, threshold=2)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['date'], d1)
        self.assertEqual(result[0]['count'], 2)


class LeaveCalendarStatsViewTest(TestCase):
    """請假月曆的一例一休統計區塊"""

    def setUp(self):
        admin = User.objects.create_user(
            username='boss3', password='pass12345',
            is_staff=True, is_superuser=True,
        )
        self.client.login(username='boss3', password='pass12345')

        # 週一~週六的員工，8 月完全沒排平日休 → 應有缺休週
        u1 = User.objects.create_user(username='w1', password='x', first_name='一', last_name='王')
        self.emp1 = Employee.objects.create(
            user=u1, employee_id='W1', department='外送', work_days='0,1,2,3,4,5',
        )
        u2 = User.objects.create_user(username='w2', password='x', first_name='二', last_name='李')
        self.emp2 = Employee.objects.create(
            user=u2, employee_id='W2', department='外送', work_days='0,1,2,3,4,5',
        )
        # 同一天兩人休 → 人力吃緊
        LeaveRecord.objects.create(employee=self.emp1, date=date(2026, 8, 11))
        LeaveRecord.objects.create(employee=self.emp2, date=date(2026, 8, 11))

    def test_stats_in_context(self):
        resp = self.client.get('/dashboard/leave/?year=2026&month=8')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('week_compliance', resp.context)
        self.assertIn('understaffed', resp.context)
        # 8/11 兩人休 → 人力吃緊清單有一筆
        understaffed = resp.context['understaffed']
        self.assertTrue(any(item['date'] == date(2026, 8, 11) for item in understaffed))
        # 週一~週六且該員工只在 8/11 排一天休 → 其他週應有缺休
        rows = {r['employee'].pk: r for r in resp.context['week_compliance']}
        self.assertGreater(rows[self.emp2.pk]['miss_count'], 0)


class EmployeeDeactivateTest(TestCase):
    """停用員工：全系統隱藏、資料保留、可篩選 / 復職"""

    def setUp(self):
        admin = User.objects.create_user(
            username='boss4', password='pass12345',
            is_staff=True, is_superuser=True,
        )
        self.client.login(username='boss4', password='pass12345')

        u_active = User.objects.create_user(username='act', password='x', first_name='在', last_name='職')
        self.active_emp = Employee.objects.create(user=u_active, employee_id='A1', department='業務')
        u_inactive = User.objects.create_user(username='inact', password='x', first_name='離', last_name='職')
        self.inactive_emp = Employee.objects.create(
            user=u_inactive, employee_id='Z9', department='業務', is_active=False,
        )

    def test_default_is_active_true(self):
        self.assertTrue(self.active_emp.is_active)

    def test_active_manager_excludes_inactive_but_data_kept(self):
        active_ids = set(Employee.active.values_list('pk', flat=True))
        self.assertIn(self.active_emp.pk, active_ids)
        self.assertNotIn(self.inactive_emp.pk, active_ids)
        # 預設 manager 仍看得到（資料保留、可查/復職）
        self.assertIn(self.inactive_emp.pk, set(Employee.objects.values_list('pk', flat=True)))

    def test_employee_list_hides_inactive_by_default(self):
        resp = self.client.get('/dashboard/employees/')
        ids = [e.pk for e in resp.context['employees']]
        self.assertIn(self.active_emp.pk, ids)
        self.assertNotIn(self.inactive_emp.pk, ids)

    def test_employee_list_shows_inactive_with_flag(self):
        resp = self.client.get('/dashboard/employees/?show_inactive=1')
        ids = [e.pk for e in resp.context['employees']]
        self.assertIn(self.inactive_emp.pk, ids)

    def test_leave_calendar_roster_excludes_inactive(self):
        resp = self.client.get('/dashboard/leave/?year=2026&month=8')
        ids = [e.pk for e in resp.context['employees']]
        self.assertNotIn(self.inactive_emp.pk, ids)

    def test_salary_hides_inactive_by_default(self):
        resp = self.client.get('/dashboard/salary/')
        emp_ids = [e.pk for e in resp.context['employees']]
        self.assertIn(self.active_emp.pk, emp_ids)
        self.assertNotIn(self.inactive_emp.pk, emp_ids)

    def test_toggle_active_deactivates_and_reactivates(self):
        resp = self.client.post(f'/dashboard/employees/{self.active_emp.pk}/toggle-active/')
        self.assertEqual(resp.status_code, 302)
        self.active_emp.refresh_from_db()
        self.assertFalse(self.active_emp.is_active)
        # 再按一次 → 復職
        self.client.post(f'/dashboard/employees/{self.active_emp.pk}/toggle-active/')
        self.active_emp.refresh_from_db()
        self.assertTrue(self.active_emp.is_active)


class AdminOnlyEmployeeTest(TestCase):
    """純管理帳號：在職但不列入出勤/報表，仍在員工列表可見"""

    def setUp(self):
        admin = User.objects.create_user(
            username='boss5', password='pass12345',
            is_staff=True, is_superuser=True,
        )
        self.client.login(username='boss5', password='pass12345')

        u1 = User.objects.create_user(username='track', password='x', first_name='一', last_name='般')
        self.tracked_emp = Employee.objects.create(user=u1, employee_id='T1', department='業務')
        u2 = User.objects.create_user(username='mgr', password='x', first_name='純', last_name='管')
        self.admin_emp = Employee.objects.create(
            user=u2, employee_id='M1', department='管理', is_report_visible=False,
        )

    def test_default_is_report_visible_true(self):
        self.assertTrue(self.tracked_emp.is_report_visible)

    def test_tracked_manager_excludes_admin_only(self):
        ids = set(Employee.tracked.values_list('pk', flat=True))
        self.assertIn(self.tracked_emp.pk, ids)
        self.assertNotIn(self.admin_emp.pk, ids)
        # active（員工列表用）仍含純管理員
        self.assertIn(self.admin_emp.pk, set(Employee.active.values_list('pk', flat=True)))

    def test_employee_list_shows_admin_only(self):
        resp = self.client.get('/dashboard/employees/')
        ids = [e.pk for e in resp.context['employees']]
        self.assertIn(self.admin_emp.pk, ids)

    def test_reports_exclude_admin_only(self):
        # 請假月曆
        leave = self.client.get('/dashboard/leave/?year=2026&month=8')
        self.assertNotIn(self.admin_emp.pk, [e.pk for e in leave.context['employees']])
        # 薪資
        sal = self.client.get('/dashboard/salary/')
        self.assertNotIn(self.admin_emp.pk, [e.pk for e in sal.context['employees']])
        # 出勤報表（reports app）的員工下拉
        rpt = self.client.get('/reports/')
        self.assertNotIn(self.admin_emp.pk, [e.pk for e in rpt.context['employees']])
        self.assertIn(self.tracked_emp.pk, [e.pk for e in rpt.context['employees']])


class OnboardWizardTest(TestCase):
    """入職精靈：新增員工＋可選立即產生綁定碼"""

    def setUp(self):
        admin = User.objects.create_user(
            username='boss6', password='pass12345',
            is_staff=True, is_superuser=True,
        )
        self.client.login(username='boss6', password='pass12345')

    def _base(self, **over):
        data = {
            'need_login': 'on', 'username': 'newguy', 'password': 'pw123456',
            'first_name': '新', 'last_name': '人',
            'employee_id': 'N1', 'department': '業務',
            'employment_type': 'monthly',
        }
        data.update(over)
        return data

    def test_wizard_with_token_shows_qr(self):
        from attendance.models import BindingToken
        resp = self.client.post('/dashboard/employees/add/', self._base(make_token='on'))
        self.assertEqual(resp.status_code, 200)  # 綁定 QR done 頁
        emp = Employee.objects.get(employee_id='N1')
        self.assertTrue(emp.is_report_visible)
        self.assertEqual(BindingToken.objects.filter(employee=emp).count(), 1)

    def test_wizard_admin_only_without_token_redirects(self):
        resp = self.client.post('/dashboard/employees/add/',
                                self._base(username='mgr2', employee_id='M2', admin_only='on'))
        self.assertEqual(resp.status_code, 302)  # 轉址回列表
        emp = Employee.objects.get(employee_id='M2')
        self.assertFalse(emp.is_report_visible)

    def test_wizard_sets_work_days(self):
        self.client.post('/dashboard/employees/add/',
                         self._base(username='wd', employee_id='WD1', work_days=['0', '2', '4']))
        emp = Employee.objects.get(employee_id='WD1')
        self.assertEqual(emp.work_days, '0,2,4')


class PayrollLaborLawTest(TestCase):
    """勞基法特休天數 / 加班費 / 工資基準（純函式）"""

    def setUp(self):
        u1 = User.objects.create_user('pm', password='x')
        self.monthly = Employee.objects.create(
            user=u1, employee_id='PM', department='x',
            employment_type='monthly', monthly_salary=36000, work_days='0,1,2,3,4,5')
        u2 = User.objects.create_user('ph', password='x')
        self.hourly = Employee.objects.create(
            user=u2, employee_id='PH', department='x',
            employment_type='hourly', hourly_rate=200, work_days='0,1,2,3,4,5')

    def test_annual_leave_days_brackets(self):
        hire = date(2020, 1, 1)
        self.assertEqual(payroll.annual_leave_days(hire, date(2020, 6, 1)), 0)   # <6mo
        self.assertEqual(payroll.annual_leave_days(hire, date(2020, 7, 1)), 3)   # 6mo
        self.assertEqual(payroll.annual_leave_days(hire, date(2021, 1, 1)), 7)   # 1yr
        self.assertEqual(payroll.annual_leave_days(hire, date(2022, 1, 1)), 10)  # 2yr
        self.assertEqual(payroll.annual_leave_days(hire, date(2023, 1, 1)), 14)  # 3yr
        self.assertEqual(payroll.annual_leave_days(hire, date(2025, 1, 1)), 15)  # 5yr
        self.assertEqual(payroll.annual_leave_days(hire, date(2030, 1, 1)), 16)  # 10yr
        self.assertEqual(payroll.annual_leave_days(hire, date(2044, 1, 1)), 30)  # 24yr→30
        self.assertEqual(payroll.annual_leave_days(hire, date(2050, 1, 1)), 30)  # 上限

    def test_service_length(self):
        self.assertEqual(payroll.service_length(date(2020, 1, 1), date(2023, 4, 1)), (3, 3))

    def test_wages(self):
        self.assertAlmostEqual(payroll.hourly_wage(self.monthly), 150.0)   # 36000/240
        self.assertAlmostEqual(payroll.daily_wage(self.monthly), 1200.0)   # 36000/30
        self.assertAlmostEqual(payroll.hourly_wage(self.hourly), 200.0)
        self.assertAlmostEqual(payroll.daily_wage(self.hourly), 1600.0)    # 200×8

    def test_classify_day(self):
        monday = date(2026, 8, 15)
        monday = monday - timedelta(days=monday.weekday())
        sunday = monday + timedelta(days=6)
        self.assertEqual(monday.weekday(), 0)
        self.assertEqual(sunday.weekday(), 6)
        self.assertEqual(payroll.classify_day(self.monthly, monday, set(), set()), '平日')
        self.assertEqual(payroll.classify_day(self.monthly, sunday, set(), set()), '例假')
        self.assertEqual(payroll.classify_day(self.monthly, monday, {monday}, set()), '國定假日')
        self.assertEqual(payroll.classify_day(self.monthly, monday, set(), {monday}), '休息日')

    def test_weekday_ot_full(self):
        # 全額：11h → 3h 加班（前2×4/3 + 1×5/3）
        self.assertAlmostEqual(payroll.weekday_ot(11, 200),
                               200 * (2 * 4 / 3 + 1 * 5 / 3), places=2)
        # 勞動部範例：時薪196、8.5h → 0.5h 加班 = 130.67
        self.assertAlmostEqual(payroll.weekday_ot(8.5, 196), 0.5 * 196 * 4 / 3, places=2)
        self.assertEqual(payroll.weekday_ot(8, 200), 0)         # 未超過 8h 無加班

    def test_restday_ot_full(self):
        # 10h 休息日：前2×4/3、3~8(6h)×5/3、9~10(2h)×8/3
        self.assertAlmostEqual(payroll.restday_ot(10, 200),
                               200 * (2 * 4 / 3 + 6 * 5 / 3 + 2 * 8 / 3), places=2)

    def test_holiday_ot(self):
        # 月薪 8h 國定假日 → 加發一日日薪
        self.assertAlmostEqual(payroll.holiday_ot(8, 150, 1200, True), 1200, places=2)
        # 時薪 8h → 加倍
        self.assertAlmostEqual(payroll.holiday_ot(8, 196, 0, False), 8 * 196 * 2, places=2)


class PayrollViewTest(TestCase):
    """特休結算頁 / 國定假日管理 / 薪資含加班費"""

    def setUp(self):
        admin = User.objects.create_user(
            username='boss7', password='pass12345', is_staff=True, is_superuser=True)
        self.client.login(username='boss7', password='pass12345')
        u = User.objects.create_user('emp_al', password='x', first_name='特', last_name='休')
        self.emp = Employee.objects.create(
            user=u, employee_id='AL1', department='x',
            employment_type='monthly', monthly_salary=30000, hire_date=date(2020, 1, 1))

    def test_annual_leave_settlement_page(self):
        resp = self.client.get(f'/dashboard/annual-leave/?employee_id={self.emp.pk}&as_of=2024-06-01')
        self.assertEqual(resp.status_code, 200)
        s = resp.context['settlement']
        self.assertTrue(s['has_hire_date'])
        self.assertEqual(s['days'], 14)        # 2020→2024 滿4年 = 14 天
        self.assertEqual(s['daily_wage'], 1000)  # 30000/30
        self.assertEqual(s['payout'], 14000)     # 14 × 1000

    def test_holiday_add(self):
        from attendance.models import Holiday
        resp = self.client.post('/dashboard/holidays/', {
            'action': 'add', 'dates': '2026-01-01\n2026-02-28', 'name': '測試'})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(Holiday.objects.count(), 2)

    def test_holiday_import_year(self):
        """一鍵匯入：只收 isHoliday 且有節日名稱者，並補上勞動節。"""
        from attendance.models import Holiday
        from attendance.dashboard_views import payroll_views
        fake = [
            {'date': '20260101', 'isHoliday': True,  'description': '開國紀念日'},
            {'date': '20260103', 'isHoliday': True,  'description': ''},          # 一般週末 → 跳過
            {'date': '20260105', 'isHoliday': False, 'description': ''},          # 上班日 → 跳過
        ]
        with patch.object(payroll_views.requests, 'get') as g:
            g.return_value.json.return_value = fake
            g.return_value.raise_for_status.return_value = None
            resp = self.client.post('/dashboard/holidays/',
                                    {'action': 'import', 'import_year': '2026'})
        self.assertEqual(resp.status_code, 302)
        dates = set(Holiday.objects.values_list('date', flat=True))
        self.assertIn(date(2026, 1, 1), dates)     # 國定假日
        self.assertIn(date(2026, 5, 1), dates)     # 勞動節自動補
        self.assertNotIn(date(2026, 1, 3), dates)  # 無名稱的週末不匯入
        self.assertEqual(len(dates), 2)

    def test_holiday_import_uses_selected_year(self):
        """匯入年度由下拉決定：選 2027 就抓 2027，且勞動節補在該年。"""
        from attendance.models import Holiday
        from attendance.dashboard_views import payroll_views
        with patch.object(payroll_views, '_import_taiwan_holidays',
                          wraps=payroll_views._import_taiwan_holidays) as spy, \
             patch.object(payroll_views.requests, 'get') as g:
            g.return_value.json.return_value = [
                {'date': '20270101', 'isHoliday': True, 'description': '開國紀念日'},
            ]
            g.return_value.raise_for_status.return_value = None
            self.client.post('/dashboard/holidays/',
                             {'action': 'import', 'import_year': '2027'})
        spy.assert_called_once_with(2027)
        self.assertIn('2027', g.call_args[0][0])          # 取用 2027 年度資料
        dates = set(Holiday.objects.values_list('date', flat=True))
        self.assertIn(date(2027, 1, 1), dates)
        self.assertIn(date(2027, 5, 1), dates)            # 勞動節補在所選年度

    def test_holiday_import_failure_shows_error(self):
        """外部資料抓不到時不得 500，應提示錯誤並轉址。"""
        from attendance.dashboard_views import payroll_views
        with patch.object(payroll_views.requests, 'get', side_effect=Exception('boom')):
            resp = self.client.post('/dashboard/holidays/',
                                    {'action': 'import', 'import_year': '2026'})
        self.assertEqual(resp.status_code, 302)

    def test_salary_page_renders_without_computing(self):
        """薪資頁應先秒開（只帶員工名單），計算交給 API。"""
        resp = self.client.get('/dashboard/salary/')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('employees', resp.context)
        self.assertNotIn('results', resp.context)

    def test_salary_calc_api(self):
        resp = self.client.get(
            f'/dashboard/salary/api/calc/?employee_id={self.emp.pk}&year=2024&month=6')
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data['ok'])
        for key in ('base', 'overtime', 'deduction', 'total', 'name'):
            self.assertIn(key, data)

    def test_salary_calc_api_bad_params(self):
        resp = self.client.get('/dashboard/salary/api/calc/?employee_id=999999&year=2024&month=6')
        self.assertEqual(resp.status_code, 400)

    def test_salary_row_has_overtime_key(self):
        from attendance.dashboard_views.salary_views import _salary_row
        r = _salary_row(self.emp, 2024, 6)
        self.assertIn('overtime', r)
        self.assertIn('overtime_tiers', r)

    def test_monthly_overtime_returns_tiers(self):
        ot = payroll.monthly_overtime(self.emp, 2024, 6)
        self.assertIn('tiers', ot)
        self.assertEqual(
            set(ot['tiers'].keys()),
            {'weekday_1_2', 'weekday_3plus', 'restday_1_2', 'restday_3_8', 'restday_9_12', 'holiday'},
        )

    def test_salary_detail_page(self):
        resp = self.client.get(f'/dashboard/salary/{self.emp.pk}/detail/?year=2024&month=6')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('weekday_tiers', resp.context)
        self.assertIn('restday_tiers', resp.context)


class LeaveKindModelTest(TestCase):
    """排休／請假的判定與標示"""

    def setUp(self):
        u = User.objects.create_user(username='lk1', password='x', first_name='假', last_name='測')
        self.emp = Employee.objects.create(user=u, employee_id='LK1', department='外送')

    def test_rest_is_always_full_day(self):
        lr = LeaveRecord.objects.create(employee=self.emp, date=date(2026, 9, 1))
        self.assertTrue(lr.is_rest)
        self.assertTrue(lr.is_full_day)
        self.assertEqual(lr.short_label, '休')
        self.assertEqual(lr.hours_label, '整天')

    def test_full_day_leave(self):
        lr = LeaveRecord.objects.create(
            employee=self.emp, date=date(2026, 9, 2),
            kind=LeaveRecord.KIND_LEAVE, leave_type='sick', hours=8,
        )
        self.assertFalse(lr.is_rest)
        self.assertTrue(lr.is_full_day)
        self.assertEqual(lr.short_label, '假')
        self.assertEqual(lr.hours_label, '整天')

    def test_partial_leave_is_not_full_day(self):
        lr = LeaveRecord.objects.create(
            employee=self.emp, date=date(2026, 9, 3),
            kind=LeaveRecord.KIND_LEAVE, leave_type='personal', hours=2,
        )
        self.assertFalse(lr.is_full_day)
        self.assertEqual(lr.short_label, '2h')
        self.assertEqual(lr.hours_label, '2 小時')

    def test_half_day_label(self):
        lr = LeaveRecord.objects.create(
            employee=self.emp, date=date(2026, 9, 4),
            kind=LeaveRecord.KIND_LEAVE, hours=4,
        )
        self.assertEqual(lr.hours_label, '半天')


class LeaveAddApiTest(TestCase):
    """後台月曆拖曳 → 新增／修改排休或請假"""

    def setUp(self):
        User.objects.create_user(username='boss_lv', password='pass12345',
                                 is_staff=True, is_superuser=True)
        self.client.login(username='boss_lv', password='pass12345')
        u = User.objects.create_user(username='lv1', password='x', first_name='甲', last_name='陳')
        self.emp = Employee.objects.create(user=u, employee_id='LV1', department='外送')

    def _post(self, payload):
        import json as _json
        return self.client.post('/dashboard/leave/api/add/', data=_json.dumps(payload),
                                content_type='application/json')

    def test_add_rest(self):
        resp = self._post({'employee_id': self.emp.pk, 'date': '2026-09-10'})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data['ok'])
        self.assertEqual(data['kind'], 'rest')
        self.assertEqual(data['label'], '休')
        lr = LeaveRecord.objects.get(pk=data['id'])
        self.assertIsNone(lr.hours)
        self.assertEqual(lr.leave_type, '')

    def test_add_partial_leave(self):
        resp = self._post({'employee_id': self.emp.pk, 'date': '2026-09-11',
                           'kind': 'leave', 'hours': 2, 'leave_type': 'sick'})
        data = resp.json()
        self.assertTrue(data['ok'])
        self.assertEqual(data['label'], '2h')
        lr = LeaveRecord.objects.get(pk=data['id'])
        self.assertEqual(lr.hours, 2)
        self.assertEqual(lr.leave_type, 'sick')

    def test_leave_requires_hours(self):
        resp = self._post({'employee_id': self.emp.pk, 'date': '2026-09-12', 'kind': 'leave'})
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(resp.json()['ok'])

    def test_resubmit_updates_same_day(self):
        """同一員工同一天再送一次 = 老闆修改，不會重複建立"""
        first = self._post({'employee_id': self.emp.pk, 'date': '2026-09-13'}).json()
        second = self._post({'employee_id': self.emp.pk, 'date': '2026-09-13',
                             'kind': 'leave', 'hours': 4, 'leave_type': 'annual'}).json()
        self.assertEqual(first['id'], second['id'])
        self.assertEqual(LeaveRecord.objects.filter(employee=self.emp,
                                                    date=date(2026, 9, 13)).count(), 1)
        lr = LeaveRecord.objects.get(pk=second['id'])
        self.assertEqual(lr.kind, LeaveRecord.KIND_LEAVE)
        self.assertEqual(lr.hours, 4)

    def test_hours_capped_at_full_day(self):
        data = self._post({'employee_id': self.emp.pk, 'date': '2026-09-14',
                           'kind': 'leave', 'hours': 12}).json()
        self.assertEqual(LeaveRecord.objects.get(pk=data['id']).hours, 8)

    def test_bad_kind_rejected(self):
        resp = self._post({'employee_id': self.emp.pk, 'date': '2026-09-15', 'kind': 'nope'})
        self.assertEqual(resp.status_code, 400)


class ReportLeaveDisplayTest(TestCase):
    """出勤報表要顯示休假／請假，且不再算成缺勤"""

    def setUp(self):
        User.objects.create_user(username='boss_rp', password='pass12345',
                                 is_staff=True, is_superuser=True)
        self.client.login(username='boss_rp', password='pass12345')
        u = User.objects.create_user(username='rp1', password='x', first_name='乙', last_name='林')
        self.emp = Employee.objects.create(user=u, employee_id='RP1', department='外送')
        # 2026/9：1(二) 排休、2(三) 整天請假、3(四) 請假 2 小時
        LeaveRecord.objects.create(employee=self.emp, date=date(2026, 9, 1))
        LeaveRecord.objects.create(employee=self.emp, date=date(2026, 9, 2),
                                   kind=LeaveRecord.KIND_LEAVE, leave_type='sick', hours=8)
        LeaveRecord.objects.create(employee=self.emp, date=date(2026, 9, 3),
                                   kind=LeaveRecord.KIND_LEAVE, leave_type='personal', hours=2)

    def _days(self):
        resp = self.client.get(f'/reports/?employee_id={self.emp.pk}&year=2026&month=9')
        self.assertEqual(resp.status_code, 200)
        return resp, {d['date'].day: d for d in resp.context['month_data']}

    def test_statuses(self):
        _, days = self._days()
        self.assertEqual(days[1]['status'], 'rest')
        self.assertEqual(days[2]['status'], 'leave')
        # 部分時數請假、當天沒打卡 → 仍是缺勤
        self.assertEqual(days[3]['status'], 'absent')
        self.assertEqual(days[3]['leave_hours'], 2)
        self.assertFalse(days[3]['leave_is_full'])

    def test_stats_count_leave_not_absent(self):
        resp, _ = self._days()
        stats = resp.context['stats']
        self.assertEqual(stats['rest'], 1)
        self.assertEqual(stats['leave'], 1)
        self.assertEqual(stats['off_total'], 2)
        self.assertEqual(stats['partial_leave_hours'], 2)

    def test_page_shows_leave_labels(self):
        resp, _ = self._days()
        html = resp.content.decode()
        self.assertIn('休假', html)
        self.assertIn('請假', html)
        # 隱私：報表不顯示假別與原因
        self.assertNotIn('病假', html)
        self.assertNotIn('事假', html)

    def test_csv_export_has_leave_columns(self):
        resp = self.client.get('/reports/export/csv/'
                               f'?employee_id={self.emp.pk}&year_from=2026&month_from=9'
                               '&year_to=2026&month_to=9')
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode('utf-8-sig')
        self.assertIn('請假時數', body)


class LeaveFullDayComplianceTest(TestCase):
    """一例一休只採計整天休假"""

    def setUp(self):
        User.objects.create_user(username='boss_fc', password='pass12345',
                                 is_staff=True, is_superuser=True)
        self.client.login(username='boss_fc', password='pass12345')
        u = User.objects.create_user(username='fc1', password='x', first_name='丙', last_name='吳')
        self.emp = Employee.objects.create(user=u, employee_id='FC1', department='外送',
                                           work_days='0,1,2,3,4,5')

    def test_partial_leave_does_not_satisfy_weekly_rest(self):
        # 2026/9 整個月每週只請 2 小時 → 都不算有休到
        for d in (1, 8, 15, 22, 29):
            LeaveRecord.objects.create(employee=self.emp, date=date(2026, 9, d),
                                       kind=LeaveRecord.KIND_LEAVE, hours=2)
        resp = self.client.get('/dashboard/leave/?year=2026&month=9')
        row = {r['employee'].pk: r for r in resp.context['week_compliance']}[self.emp.pk]
        self.assertEqual(row['miss_count'], len(row['cells']))

    def test_full_day_leave_satisfies_weekly_rest(self):
        for d in (1, 8, 15, 22, 29):
            LeaveRecord.objects.create(employee=self.emp, date=date(2026, 9, d),
                                       kind=LeaveRecord.KIND_LEAVE, hours=8)
        resp = self.client.get('/dashboard/leave/?year=2026&month=9')
        row = {r['employee'].pk: r for r in resp.context['week_compliance']}[self.emp.pk]
        # 9/1, 9/8, 9/15, 9/22, 9/29 皆為週二 → 涵蓋的各週都有整天休
        self.assertLess(row['miss_count'], len(row['cells']))


class LineLeaveFlowTest(TestCase):
    """LINE 員工端：排休與請假是兩個入口，全程按鈕、不需打字"""

    def setUp(self):
        from attendance.models import LeaveRequest
        cache.clear()
        self.LeaveRequest = LeaveRequest
        u = User.objects.create_user(username='ln1', password='x', first_name='丁', last_name='黃')
        self.emp = Employee.objects.create(user=u, employee_id='LN1', department='外送',
                                           line_user_id='U_line_1')
        self.uid = 'U_line_1'

    def _pb(self, action, params=None, postback_params=None):
        from attendance import line_leave
        return line_leave.handle_postback(
            self.emp, self.uid, action, params or {}, postback_params or {})

    # ── 排休 ──────────────────────────────────────────
    def test_rest_flow_collects_multiple_days(self):
        from attendance import line_leave
        line_leave.start_rest(self.uid)
        self._pb('lv_date', postback_params={'date': '2026-10-05'})
        self._pb('lv_date', postback_params={'date': '2026-10-06'})
        self._pb('lv_submit')

        req = self.LeaveRequest.objects.get(employee=self.emp)
        self.assertEqual(req.kind, LeaveRecord.KIND_REST)
        self.assertEqual(req.dates, ['2026-10-05', '2026-10-06'])
        self.assertIsNone(req.hours)
        self.assertEqual(req.leave_type, '')

    def test_rest_rejects_duplicate_date(self):
        from attendance import line_leave
        line_leave.start_rest(self.uid)
        self._pb('lv_date', postback_params={'date': '2026-10-05'})
        self._pb('lv_date', postback_params={'date': '2026-10-05'})
        self._pb('lv_submit')
        self.assertEqual(self.LeaveRequest.objects.get(employee=self.emp).dates, ['2026-10-05'])

    def test_submit_without_date_creates_nothing(self):
        from attendance import line_leave
        line_leave.start_rest(self.uid)
        self._pb('lv_submit')
        self.assertFalse(self.LeaveRequest.objects.exists())

    # ── 請假 ──────────────────────────────────────────
    def test_leave_flow_date_hours_type(self):
        from attendance import line_leave
        line_leave.start_leave(self.uid)
        self._pb('lv_date', postback_params={'date': '2026-10-07'})
        self._pb('lv_hours', {'h': '2'})
        self._pb('lv_type', {'t': 'sick'})
        self._pb('lv_submit')

        req = self.LeaveRequest.objects.get(employee=self.emp)
        self.assertEqual(req.kind, LeaveRecord.KIND_LEAVE)
        self.assertEqual(req.dates, ['2026-10-07'])
        self.assertEqual(req.hours, 2)
        self.assertEqual(req.leave_type, 'sick')
        self.assertEqual(req.hours_label, '2 小時')

    def test_leave_is_single_day(self):
        """請假有時數，一次只處理一天；再選日期是換日期不是加天"""
        from attendance import line_leave
        line_leave.start_leave(self.uid)
        self._pb('lv_date', postback_params={'date': '2026-10-07'})
        self._pb('lv_date', postback_params={'date': '2026-10-08'})
        self._pb('lv_hours', {'h': '8'})
        self._pb('lv_type', {'t': 'personal'})
        self._pb('lv_submit')
        self.assertEqual(self.LeaveRequest.objects.get(employee=self.emp).dates, ['2026-10-08'])

    def test_employee_cannot_pick_annual_leave(self):
        """特休要跟老闆談，員工端不開放選"""
        from attendance import line_leave
        line_leave.start_leave(self.uid)
        self._pb('lv_date', postback_params={'date': '2026-10-09'})
        self._pb('lv_hours', {'h': '8'})
        self._pb('lv_type', {'t': 'annual'})
        self._pb('lv_submit')
        req = self.LeaveRequest.objects.get(employee=self.emp)
        self.assertEqual(req.leave_type, '')   # 沒被設進去

    # ── 共通 ──────────────────────────────────────────
    def test_cancel_clears_draft(self):
        from attendance import line_leave
        line_leave.start_rest(self.uid)
        self._pb('lv_date', postback_params={'date': '2026-10-05'})
        self._pb('lv_cancel')
        self._pb('lv_submit')
        self.assertFalse(self.LeaveRequest.objects.exists())

    def test_expired_draft_is_handled(self):
        msgs = self._pb('lv_date', postback_params={'date': '2026-10-05'})
        self.assertTrue(msgs)
        self.assertFalse(self.LeaveRequest.objects.exists())

    def test_non_leave_action_passes_through(self):
        self.assertIsNone(self._pb('query'))

    def test_text_entries_are_separate(self):
        from attendance.views import _process_message
        self.assertTrue(_process_message('排休', self.uid))
        from attendance import line_leave
        self.assertEqual(line_leave._get_draft(self.uid)['kind'], LeaveRecord.KIND_REST)
        self.assertTrue(_process_message('請假', self.uid))
        self.assertEqual(line_leave._get_draft(self.uid)['kind'], LeaveRecord.KIND_LEAVE)


class LeaveRequestApprovalTest(TestCase):
    """核准申請要依類別寫成正確的休假紀錄"""

    def setUp(self):
        from attendance.models import LeaveRequest
        self.LeaveRequest = LeaveRequest
        User.objects.create_user(username='boss_ap', password='pass12345',
                                 is_staff=True, is_superuser=True)
        self.client.login(username='boss_ap', password='pass12345')
        u = User.objects.create_user(username='ap1', password='x', first_name='戊', last_name='張')
        self.emp = Employee.objects.create(user=u, employee_id='AP1', department='外送')

    def test_approve_rest_creates_rest_records(self):
        req = self.LeaveRequest.objects.create(
            employee=self.emp, dates=['2026-10-05', '2026-10-06'],
            kind=LeaveRecord.KIND_REST,
        )
        resp = self.client.post(f'/dashboard/leave/requests/{req.pk}/approve/')
        self.assertEqual(resp.status_code, 302)
        records = LeaveRecord.objects.filter(employee=self.emp).order_by('date')
        self.assertEqual(records.count(), 2)
        self.assertTrue(all(r.is_rest and r.is_full_day for r in records))

    def test_approve_leave_carries_hours_and_type(self):
        req = self.LeaveRequest.objects.create(
            employee=self.emp, dates=['2026-10-07'],
            kind=LeaveRecord.KIND_LEAVE, leave_type='sick', hours=2,
        )
        self.client.post(f'/dashboard/leave/requests/{req.pk}/approve/')
        lr = LeaveRecord.objects.get(employee=self.emp, date=date(2026, 10, 7))
        self.assertEqual(lr.kind, LeaveRecord.KIND_LEAVE)
        self.assertEqual(lr.hours, 2)
        self.assertEqual(lr.leave_type, 'sick')
        self.assertFalse(lr.is_full_day)

    def test_deny_creates_no_records(self):
        req = self.LeaveRequest.objects.create(
            employee=self.emp, dates=['2026-10-08'], kind=LeaveRecord.KIND_REST,
        )
        self.client.post(f'/dashboard/leave/requests/{req.pk}/deny/')
        req.refresh_from_db()
        self.assertEqual(req.status, 'denied')
        self.assertFalse(LeaveRecord.objects.filter(employee=self.emp).exists())

    def test_approve_twice_is_idempotent(self):
        req = self.LeaveRequest.objects.create(
            employee=self.emp, dates=['2026-10-09'], kind=LeaveRecord.KIND_REST,
        )
        self.client.post(f'/dashboard/leave/requests/{req.pk}/approve/')
        self.client.post(f'/dashboard/leave/requests/{req.pk}/approve/')
        self.assertEqual(LeaveRecord.objects.filter(employee=self.emp).count(), 1)

    def test_summary_label(self):
        rest = self.LeaveRequest.objects.create(
            employee=self.emp, dates=['2026-10-10'], kind=LeaveRecord.KIND_REST)
        self.assertEqual(rest.summary_label, '排休・整天')
        leave = self.LeaveRequest.objects.create(
            employee=self.emp, dates=['2026-10-11'],
            kind=LeaveRecord.KIND_LEAVE, leave_type='personal', hours=4)
        self.assertEqual(leave.summary_label, '請假・半天・事假')


class HolidayCalendarDisplayTest(TestCase):
    """國定假日要在日曆見紅，且不算缺勤"""

    def setUp(self):
        from attendance.models import Holiday
        self.Holiday = Holiday
        User.objects.create_user(username='boss_hd', password='pass12345',
                                 is_staff=True, is_superuser=True)
        self.client.login(username='boss_hd', password='pass12345')
        u = User.objects.create_user(username='hd1', password='x', first_name='己', last_name='蔡')
        self.emp = Employee.objects.create(user=u, employee_id='HD1', department='外送',
                                           work_days='0,1,2,3,4,5')
        # 2026/10/10（六）國慶日、10/9（五）補假
        Holiday.objects.create(date=date(2026, 10, 9), name='國慶日補假')
        Holiday.objects.create(date=date(2026, 10, 10), name='國慶日')

    def _days(self):
        resp = self.client.get(f'/reports/?employee_id={self.emp.pk}&year=2026&month=10')
        self.assertEqual(resp.status_code, 200)
        return resp, {d['date'].day: d for d in resp.context['month_data']}

    def test_holiday_is_not_absent(self):
        _, days = self._days()
        self.assertEqual(days[9]['status'], 'holiday')
        self.assertTrue(days[9]['is_holiday'])
        self.assertEqual(days[9]['holiday_name'], '國慶日補假')
        self.assertFalse(days[9]['holiday_worked'])

    def test_non_holiday_weekday_still_absent(self):
        _, days = self._days()
        self.assertEqual(days[8]['status'], 'absent')
        self.assertFalse(days[8]['is_holiday'])

    def test_holiday_worked_is_flagged(self):
        AttendanceRecord.objects.create(
            employee=self.emp, record_type='clock_in',
            timestamp=timezone.make_aware(datetime(2026, 10, 10, 9, 0)),
            latitude=0, longitude=0, is_valid=True, distance_meters=0)
        AttendanceRecord.objects.create(
            employee=self.emp, record_type='clock_out',
            timestamp=timezone.make_aware(datetime(2026, 10, 10, 18, 0)),
            latitude=0, longitude=0, is_valid=True, distance_meters=0)
        resp, days = self._days()
        self.assertTrue(days[10]['holiday_worked'])
        self.assertEqual(days[10]['status'], 'normal')   # 有打卡仍是正常出勤
        self.assertEqual(resp.context['stats']['holiday_worked'], 1)

    def test_holiday_does_not_count_as_absent_in_stats(self):
        resp, _ = self._days()
        stats = resp.context['stats']
        self.assertEqual(stats['holiday'], 2)
        # 10/9、10/10 不應被算進缺勤
        self.assertEqual(stats['absent'],
                         sum(1 for d in resp.context['month_data'] if d['status'] == 'absent'))
        self.assertNotIn('holiday', [d['status'] for d in resp.context['month_data']
                                     if d['status'] == 'absent'])

    def test_report_page_shows_holiday_name(self):
        resp, _ = self._days()
        self.assertIn('國慶日', resp.content.decode())

    def test_csv_has_holiday_column(self):
        resp = self.client.get('/reports/export/csv/'
                               f'?employee_id={self.emp.pk}&year_from=2026&month_from=10'
                               '&year_to=2026&month_to=10')
        body = resp.content.decode('utf-8-sig')
        self.assertIn('國定假日', body)

    def test_leave_calendar_has_holidays(self):
        resp = self.client.get('/dashboard/leave/?year=2026&month=10')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['holiday_by_day'][10], '國慶日')
        self.assertIn('國慶日', resp.content.decode())

    def test_holiday_without_name_falls_back(self):
        self.Holiday.objects.create(date=date(2026, 10, 20))
        _, days = self._days()
        self.assertEqual(days[20]['holiday_name'], '國定假日')

    def test_leave_on_holiday_still_shows_red(self):
        """國定假日當天有排休 → 狀態仍是休假，但日曆要見紅"""
        LeaveRecord.objects.create(employee=self.emp, date=date(2026, 10, 9))
        _, days = self._days()
        self.assertEqual(days[9]['status'], 'rest')
        self.assertTrue(days[9]['is_holiday'])


class DictGetFilterTest(TestCase):
    def test_dict_get(self):
        from attendance.templatetags.attendance_extras import dict_get
        self.assertEqual(dict_get({1: 'a'}, 1), 'a')
        self.assertIsNone(dict_get({1: 'a'}, 2))
        self.assertIsNone(dict_get(None, 1))


class HourlyMinuteBasedPayrollTest(TestCase):
    """時薪制改為分鐘制：工時不進位，金額逐日四捨五入"""

    def setUp(self):
        from datetime import time as _time
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='mp1', password='x',
                                          first_name='庚', last_name='許'),
            employee_id='MP1', department='外送',
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_days='0,1,2,3,4,5',
        )

    def _punch(self, d, in_hm, out_hm, break_hm=None):
        def mk(kind, hm):
            AttendanceRecord.objects.create(
                employee=self.emp, record_type=kind,
                timestamp=timezone.make_aware(datetime(d.year, d.month, d.day, *hm)),
                latitude=0, longitude=0, is_valid=True, distance_meters=0)
        mk('clock_in', in_hm)
        if break_hm:
            mk('break_start', break_hm[0])
            mk('break_end', break_hm[1])
        mk('clock_out', out_hm)

    def _approve_ot(self, d, minutes=None):
        """核准某天的加班（加班要申請核准才有加成）。"""
        from attendance.models import OvertimeRequest
        from attendance.utils import payroll as _pr
        cls, actual = _pr.overtime_minutes(self.emp, d)
        return OvertimeRequest.objects.create(
            employee=self.emp, date=d, day_class=cls,
            detected_minutes=actual,
            minutes=actual if minutes is None else minutes,
            status=OvertimeRequest.STATUS_APPROVED, source='admin')

    def _minutes(self, d):
        from attendance.dashboard_views.base import get_work_minutes
        return get_work_minutes(self.emp, d)

    # ── 工時不再進位 ──────────────────────────────────
    def test_no_half_hour_rounding_on_clock_out(self):
        """9:00–17:50 → 530 分，不會被進位成 9 小時"""
        d = date(2026, 11, 3)   # 週二
        self._punch(d, (9, 0), (17, 50))
        self.assertEqual(self._minutes(d), 530)

    def test_odd_minutes_are_kept(self):
        d = date(2026, 11, 4)
        self._punch(d, (9, 0), (17, 7))
        self.assertEqual(self._minutes(d), 487)

    def test_break_is_deducted_by_minute(self):
        d = date(2026, 11, 5)
        self._punch(d, (9, 0), (18, 0), break_hm=[(12, 10), (12, 55)])
        self.assertEqual(self._minutes(d), 540 - 45)

    # ── 早到 / 遲到 ───────────────────────────────────
    def test_early_arrival_does_not_add_time(self):
        """8:30 到，仍從排班 9:00 起算"""
        d = date(2026, 11, 6)
        self._punch(d, (8, 30), (18, 0))
        self.assertEqual(self._minutes(d), 540)

    def test_late_within_grace_starts_from_schedule(self):
        """9:08 到（寬限內）→ 仍從 9:00 起算，不扣"""
        d = date(2026, 11, 9)
        self._punch(d, (9, 8), (18, 0))
        self.assertEqual(self._minutes(d), 540)

    def test_late_beyond_grace_starts_from_actual(self):
        """9:20 到 → 從 9:20 起算，只少 20 分，不是罰半小時"""
        d = date(2026, 11, 10)
        self._punch(d, (9, 20), (18, 0))
        self.assertEqual(self._minutes(d), 520)

    def test_late_minutes_reported(self):
        from attendance.dashboard_views.base import get_late_minutes
        d = date(2026, 11, 11)
        self._punch(d, (9, 20), (18, 0))
        self.assertEqual(get_late_minutes(self.emp, d), 20)
        self.assertEqual(get_late_minutes(self.emp, date(2026, 11, 12)), 0)

    def test_late_within_grace_is_not_counted_as_late(self):
        from attendance.dashboard_views.base import get_late_minutes
        d = date(2026, 11, 13)
        self._punch(d, (9, 8), (18, 0))
        self.assertEqual(get_late_minutes(self.emp, d), 0)

    # ── 金額 ─────────────────────────────────────────
    def test_amount_rounds_per_day(self):
        """9:00–17:50 = 530 分。核准加班後，超過 8h 的 50 分才套 ×4/3。"""
        d = date(2026, 11, 3)
        self._punch(d, (9, 0), (17, 50))
        self._approve_ot(d)
        work = payroll.monthly_work_detail(self.emp, 2026, 11)
        self.assertEqual(len(work['detail']), 1)
        row = work['detail'][0]
        self.assertEqual(row['minutes'], 530)
        self.assertEqual(row['base_amount'], 8 * 200)
        self.assertEqual(row['ot_amount'], round(200 * (50 / 60) * 4 / 3))
        self.assertEqual(row['amount'], row['base_amount'] + row['ot_amount'])

    def test_unapplied_overtime_is_paid_at_single_rate(self):
        """沒申請加班 → 那 50 分照 ×1 併進底薪，沒有加成，但不是不給"""
        d = date(2026, 11, 3)
        self._punch(d, (9, 0), (17, 50))
        work = payroll.monthly_work_detail(self.emp, 2026, 11)
        row = work['detail'][0]
        self.assertEqual(row['ot_amount'], 0)
        self.assertEqual(row['ot_unapplied_minutes'], 50)
        self.assertEqual(row['base_amount'], round(530 / 60 * 200))
        self.assertEqual(work['unapplied_overtime_days'], [d])

    def test_short_day_is_all_base(self):
        """未滿 8 小時全部算底薪，金額四捨五入到元：287 分 × 200/60 = 956.67 → 957"""
        d = date(2026, 11, 4)
        self._punch(d, (9, 0), (13, 47))
        work = payroll.monthly_work_detail(self.emp, 2026, 11)
        row = work['detail'][0]
        self.assertEqual(row['minutes'], 287)
        self.assertEqual(row['ot_amount'], 0)
        self.assertEqual(row['base_amount'], 957)

    def test_detail_sums_to_total(self):
        """明細逐日相加要剛好等於底薪與加班費總額"""
        self._punch(date(2026, 11, 3), (9, 0), (17, 50))
        self._punch(date(2026, 11, 4), (9, 0), (17, 7))
        self._punch(date(2026, 11, 5), (9, 0), (19, 23))
        work = payroll.monthly_work_detail(self.emp, 2026, 11)
        self.assertEqual(sum(x['base_amount'] for x in work['detail']), work['base'])
        self.assertEqual(sum(x['ot_amount'] for x in work['detail']), work['overtime'])

    def test_overtime_uses_minutes(self):
        """9:00–19:30 = 630 分 = 10.5h → 平日加班 2.5h（前 2h ×4/3、0.5h ×5/3）"""
        d = date(2026, 11, 3)
        self._punch(d, (9, 0), (19, 30))
        self._approve_ot(d)
        work = payroll.monthly_work_detail(self.emp, 2026, 11)
        row = work['detail'][0]
        self.assertEqual(row['minutes'], 630)
        self.assertEqual(row['normal_hours'], 8.0)
        self.assertEqual(row['ot_hours'], 2.5)
        expected = round(200 * (2 * 4 / 3 + 0.5 * 5 / 3))
        self.assertEqual(row['ot_amount'], expected)
        self.assertAlmostEqual(work['tiers']['weekday_1_2'], 2.0)
        self.assertAlmostEqual(work['tiers']['weekday_3plus'], 0.5)

    def test_salary_total_matches_parts(self):
        from attendance.dashboard_views.base import calculate_salary
        self._punch(date(2026, 11, 3), (9, 0), (17, 50))
        self._punch(date(2026, 11, 4), (9, 20), (18, 0))
        r = calculate_salary(self.emp, 2026, 11)
        self.assertEqual(
            r['total'],
            r['base'] + r['maintenance'] + r['allowance'] + r['overtime'] - r['deduction'])
        self.assertEqual(r['late_days'], 1)
        self.assertEqual(r['late_minutes'], 20)

    def test_late_does_not_reduce_pay_beyond_missing_time(self):
        """遲到 20 分只少 20 分鐘的錢，沒有額外懲罰"""
        on_time = date(2026, 11, 3)
        self._punch(on_time, (9, 0), (18, 0))
        self._approve_ot(on_time)
        w = payroll.monthly_work_detail(self.emp, 2026, 11)
        pay_on_time = w['base'] + w['overtime']

        AttendanceRecord.objects.all().delete()
        from attendance.models import OvertimeRequest
        OvertimeRequest.objects.all().delete()
        late = date(2026, 11, 4)
        self._punch(late, (9, 20), (18, 0))
        self._approve_ot(late)
        w = payroll.monthly_work_detail(self.emp, 2026, 11)
        pay_late = w['base'] + w['overtime']

        # 少的 20 分鐘落在第 9 小時（加班區），所以以 4/3 計，且沒有額外懲罰
        self.assertEqual(pay_on_time - pay_late, round(200 * (20 / 60) * 4 / 3))

    def test_fmt_hm(self):
        self.assertEqual(payroll.fmt_hm(530), '8小時50分')
        self.assertEqual(payroll.fmt_hm(480), '8小時')
        self.assertEqual(payroll.fmt_hm(45), '45分')

    def test_maintenance_uses_minutes_threshold(self):
        from attendance.dashboard_views.base import calculate_salary
        self._punch(date(2026, 11, 3), (9, 0), (13, 0))    # 240 分 → 100
        self._punch(date(2026, 11, 4), (9, 0), (12, 30))   # 210 分 → 50
        r = calculate_salary(self.emp, 2026, 11)
        self.assertEqual(r['maintenance'], 150)

    def test_salary_detail_page_renders(self):
        User.objects.create_user(username='boss_mp', password='pass12345',
                                 is_staff=True, is_superuser=True)
        self.client.login(username='boss_mp', password='pass12345')
        self._punch(date(2026, 11, 3), (9, 0), (17, 50))
        resp = self.client.get(f'/dashboard/salary/{self.emp.pk}/detail/?year=2026&month=11')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('day_detail', resp.context)
        self.assertIn('8小時50分', resp.content.decode())


class ClockOutGraceTest(TestCase):
    """下班後 10 分鐘內收尾不算加班"""

    def setUp(self):
        from datetime import time as _time
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='og1', password='x',
                                          first_name='辛', last_name='鄭'),
            employee_id='OG1', department='外送',
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4,5',
        )

    def _punch(self, d, in_hm, out_hm):
        for kind, hm in (('clock_in', in_hm), ('clock_out', out_hm)):
            AttendanceRecord.objects.create(
                employee=self.emp, record_type=kind,
                timestamp=timezone.make_aware(datetime(d.year, d.month, d.day, *hm)),
                latitude=0, longitude=0, is_valid=True, distance_meters=0)

    def _minutes(self, d):
        from attendance.dashboard_views.base import get_work_minutes
        return get_work_minutes(self.emp, d)

    def test_within_grace_counts_to_scheduled_end(self):
        """18:07 下班 → 算到 18:00，不多給 7 分鐘"""
        d = date(2026, 11, 3)
        self._punch(d, (9, 0), (18, 7))
        self.assertEqual(self._minutes(d), 540)

    def test_exactly_at_grace_edge(self):
        """18:10 剛好在寬限內"""
        d = date(2026, 11, 4)
        self._punch(d, (9, 0), (18, 10))
        self.assertEqual(self._minutes(d), 540)

    def test_beyond_grace_counts_fully(self):
        """18:25 → 超過寬限，25 分鐘全部照算（不是只算超出寬限的 15 分）"""
        d = date(2026, 11, 5)
        self._punch(d, (9, 0), (18, 25))
        self.assertEqual(self._minutes(d), 565)

    def test_early_leave_is_not_padded(self):
        """17:40 早退 → 照實際算，寬限不會把時間補回去"""
        d = date(2026, 11, 6)
        self._punch(d, (9, 0), (17, 40))
        self.assertEqual(self._minutes(d), 520)

    def test_grace_removes_trivial_overtime(self):
        """8 小時班（9:00–17:00）拖到 17:07 下班，不會因此產生加班費"""
        from datetime import time as _time
        self.emp.work_end_time = _time(17, 0)
        self.emp.save()
        d = date(2026, 11, 3)
        self._punch(d, (9, 0), (17, 7))
        work = payroll.monthly_work_detail(self.emp, 2026, 11)
        self.assertEqual(work['detail'][0]['minutes'], 480)
        self.assertEqual(work['overtime'], 0)
        self.assertEqual(work['detail'][0]['ot_hours'], 0)

    def test_beyond_grace_does_produce_overtime(self):
        """同樣是 8 小時班，拖到 17:25 就確實有加班費"""
        from datetime import time as _time
        self.emp.work_end_time = _time(17, 0)
        self.emp.save()
        from attendance.models import OvertimeRequest
        d = date(2026, 11, 4)
        self._punch(d, (9, 0), (17, 25))
        OvertimeRequest.objects.create(
            employee=self.emp, date=d, day_class='平日',
            detected_minutes=25, minutes=25,
            status=OvertimeRequest.STATUS_APPROVED, source='admin')
        work = payroll.monthly_work_detail(self.emp, 2026, 11)
        self.assertEqual(work['detail'][0]['minutes'], 505)
        self.assertEqual(work['overtime'], round(200 * (25 / 60) * 4 / 3))

    def test_no_work_end_time_means_no_grace(self):
        """沒設下班時間的員工不套用寬限"""
        self.emp.work_end_time = None
        self.emp.save()
        d = date(2026, 11, 3)
        self._punch(d, (9, 0), (18, 7))
        self.assertEqual(self._minutes(d), 547)


class MissedPunchTest(TestCase):
    """漏打卡：上下班卡沒打齊就記一次，每月上限 5 次"""

    def setUp(self):
        from datetime import time as _time
        from attendance.models import MissedPunch
        self.MissedPunch = MissedPunch
        cache.clear()
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='mpx', password='x',
                                          first_name='壬', last_name='何'),
            employee_id='MPX', department='外送',
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4,5', line_user_id='U_mp',
        )

    def _mk(self, d, kind, hm):
        AttendanceRecord.objects.create(
            employee=self.emp, record_type=kind,
            timestamp=timezone.make_aware(datetime(d.year, d.month, d.day, *hm)),
            latitude=0, longitude=0, is_valid=True, distance_meters=0)

    def _past(self, days_ago=1):
        return timezone.localdate() - timedelta(days=days_ago)

    # ── 判定 ──────────────────────────────────────────
    def test_missing_clock_out_is_detected(self):
        from attendance.utils import punch_check
        d = self._past()
        self._mk(d, 'clock_in', (9, 0))
        self.assertEqual(punch_check.detect(self.emp, d), self.MissedPunch.MISSING_CLOCK_OUT)

    def test_missing_clock_in_is_detected(self):
        from attendance.utils import punch_check
        d = self._past()
        self._mk(d, 'clock_out', (18, 0))
        self.assertEqual(punch_check.detect(self.emp, d), self.MissedPunch.MISSING_CLOCK_IN)

    def test_complete_day_is_not_missed(self):
        from attendance.utils import punch_check
        d = self._past()
        self._mk(d, 'clock_in', (9, 0))
        self._mk(d, 'clock_out', (18, 0))
        self.assertIsNone(punch_check.detect(self.emp, d))

    def test_no_punch_at_all_is_not_missed(self):
        """完全沒打卡是缺勤或休假，不是漏打卡"""
        from attendance.utils import punch_check
        self.assertIsNone(punch_check.detect(self.emp, self._past()))

    def test_half_break_is_counted(self):
        """午休只打一張也算漏打卡（分鐘計薪後午休會影響金額）"""
        from attendance.utils import punch_check
        d = self._past()
        self._mk(d, 'clock_in', (9, 0))
        self._mk(d, 'break_start', (12, 0))
        self._mk(d, 'clock_out', (18, 0))
        self.assertEqual(punch_check.detect(self.emp, d), self.MissedPunch.MISSING_BREAK)

    def test_no_break_punch_is_not_counted(self):
        """午休兩張都沒打 → 視為沒休息，不算漏打卡"""
        from attendance.utils import punch_check
        d = self._past()
        self._mk(d, 'clock_in', (9, 0))
        self._mk(d, 'clock_out', (18, 0))
        self.assertIsNone(punch_check.detect(self.emp, d))

    def test_half_day_shift_is_not_missed_punch(self):
        """只上半天、中午就下班 → 中途本來就不會有午休卡，不該算漏打"""
        from attendance.dashboard_views.base import get_work_minutes
        from attendance.utils import punch_check
        d = self._past()
        self._mk(d, 'clock_in', (9, 0))
        self._mk(d, 'clock_out', (13, 0))
        self.assertIsNone(punch_check.detect(self.emp, d))
        self.assertEqual(get_work_minutes(self.emp, d), 240)   # 也不會被扣午休

    def test_today_is_not_judged(self):
        """今天還沒結束，不判定"""
        from attendance.utils import punch_check
        today = timezone.localdate()
        self._mk(today, 'clock_in', (9, 0))
        self.assertIsNone(punch_check.detect(self.emp, today))

    def test_full_day_leave_is_not_missed(self):
        from attendance.utils import punch_check
        d = self._past()
        LeaveRecord.objects.create(employee=self.emp, date=d)
        self._mk(d, 'clock_in', (9, 0))
        self.assertIsNone(punch_check.detect(self.emp, d))

    # ── 計次 ──────────────────────────────────────────
    def test_record_is_idempotent(self):
        from attendance.utils import punch_check
        d = self._past()
        self._mk(d, 'clock_in', (9, 0))
        _, first = punch_check.record_for_day(self.emp, d)
        _, second = punch_check.record_for_day(self.emp, d)
        self.assertTrue(first)
        self.assertFalse(second)
        self.assertEqual(self.MissedPunch.objects.filter(employee=self.emp).count(), 1)

    def test_count_survives_admin_backfill(self):
        """老闆補登下班卡後，漏打卡紀錄仍保留計次"""
        from attendance.utils import punch_check
        d = self._past()
        self._mk(d, 'clock_in', (9, 0))
        punch_check.record_for_day(self.emp, d)
        self._mk(d, 'clock_out', (18, 0))      # 老闆補登
        self.assertEqual(punch_check.monthly_count(self.emp, d.year, d.month), 1)

    def test_voided_is_not_counted(self):
        from attendance.utils import punch_check
        d = self._past()
        self._mk(d, 'clock_in', (9, 0))
        mp, _ = punch_check.record_for_day(self.emp, d)
        mp.voided = True
        mp.save()
        self.assertEqual(punch_check.monthly_count(self.emp, d.year, d.month), 0)

    def test_over_limit_flag(self):
        from attendance.utils import punch_check
        today = timezone.localdate()
        base = date(today.year, today.month, 1)
        for i in range(6):
            self.MissedPunch.objects.create(
                employee=self.emp, date=base + timedelta(days=i),
                missing=self.MissedPunch.MISSING_CLOCK_OUT)
        stats = punch_check.monthly_stats(self.emp, today.year, today.month)
        self.assertEqual(stats['count'], 6)
        self.assertEqual(stats['limit'], 5)
        self.assertTrue(stats['over_limit'])

    def test_at_limit_is_not_over(self):
        from attendance.utils import punch_check
        today = timezone.localdate()
        base = date(today.year, today.month, 1)
        for i in range(5):
            self.MissedPunch.objects.create(
                employee=self.emp, date=base + timedelta(days=i),
                missing=self.MissedPunch.MISSING_CLOCK_OUT)
        self.assertFalse(
            punch_check.monthly_stats(self.emp, today.year, today.month)['over_limit'])

    # ── 通知訊息 ──────────────────────────────────────
    def test_message_changes_tone_over_limit(self):
        from attendance.management.commands.remind_attendance import _missed_message
        mp = self.MissedPunch(employee=self.emp, date=date(2026, 11, 3),
                              missing=self.MissedPunch.MISSING_CLOCK_OUT)
        self.assertIn('第 2 次', _missed_message(mp, 2, 5))
        self.assertIn('⚠️', _missed_message(mp, 6, 5))
        self.assertIn('超過', _missed_message(mp, 6, 5))

    # ── 指令 ──────────────────────────────────────────
    @patch('attendance.management.commands.remind_attendance.send_line_push')
    def test_command_creates_and_notifies(self, mock_push):
        from django.core.management import call_command
        d = self._past()
        self._mk(d, 'clock_in', (9, 0))
        call_command('remind_attendance')
        mp = self.MissedPunch.objects.get(employee=self.emp, date=d)
        self.assertEqual(mp.missing, self.MissedPunch.MISSING_CLOCK_OUT)
        if timezone.localtime().hour >= 8:
            self.assertIsNotNone(mp.notified_at)
            self.assertTrue(mock_push.called)

    @patch('attendance.management.commands.remind_attendance.send_line_push')
    def test_command_does_not_notify_twice(self, mock_push):
        from django.core.management import call_command
        d = self._past()
        self._mk(d, 'clock_in', (9, 0))
        call_command('remind_attendance')
        first = mock_push.call_count
        call_command('remind_attendance')
        self.assertEqual(mock_push.call_count, first)

    @patch('attendance.management.commands.remind_attendance.send_line_push')
    def test_command_no_longer_sends_shift_reminders(self, mock_push):
        """上班前／下班前提醒已移除"""
        from django.core.management import call_command
        call_command('remind_attendance')
        for call in mock_push.call_args_list:
            self.assertNotIn('打卡時間快到了', str(call))

    # ── 後台顯示 ──────────────────────────────────────
    def test_pending_items_lists_missed_punch(self):
        User.objects.create_user(username='boss_mpx', password='pass12345',
                                 is_staff=True, is_superuser=True)
        self.client.login(username='boss_mpx', password='pass12345')
        today = timezone.localdate()
        self.MissedPunch.objects.create(
            employee=self.emp, date=date(today.year, today.month, 1),
            missing=self.MissedPunch.MISSING_CLOCK_OUT)
        resp = self.client.get('/dashboard/pending/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.context['missed_punches']), 1)
        self.assertIn('漏打卡', resp.content.decode())

    def test_void_view(self):
        User.objects.create_user(username='boss_mpv', password='pass12345',
                                 is_staff=True, is_superuser=True)
        self.client.login(username='boss_mpv', password='pass12345')
        today = timezone.localdate()
        mp = self.MissedPunch.objects.create(
            employee=self.emp, date=date(today.year, today.month, 2),
            missing=self.MissedPunch.MISSING_CLOCK_OUT)
        resp = self.client.get(f'/dashboard/missed-punch/{mp.pk}/void/')
        self.assertEqual(resp.status_code, 302)
        mp.refresh_from_db()
        self.assertTrue(mp.voided)

    def test_salary_includes_missed_punch(self):
        from attendance.dashboard_views.base import calculate_salary
        today = timezone.localdate()
        self.MissedPunch.objects.create(
            employee=self.emp, date=date(today.year, today.month, 3),
            missing=self.MissedPunch.MISSING_CLOCK_OUT)
        r = calculate_salary(self.emp, today.year, today.month)
        self.assertEqual(r['missed_punch'], 1)
        self.assertEqual(r['missed_punch_limit'], 5)
        self.assertFalse(r['missed_punch_over'])

    def test_report_marks_missed_punch(self):
        User.objects.create_user(username='boss_mpr', password='pass12345',
                                 is_staff=True, is_superuser=True)
        self.client.login(username='boss_mpr', password='pass12345')
        today = timezone.localdate()
        d = date(today.year, today.month, 4)
        self.MissedPunch.objects.create(
            employee=self.emp, date=d, missing=self.MissedPunch.MISSING_CLOCK_OUT)
        resp = self.client.get(
            f'/reports/?employee_id={self.emp.pk}&year={today.year}&month={today.month}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['missed']['count'], 1)
        days = {x['date'].day: x for x in resp.context['month_data']}
        self.assertTrue(days[4]['missed_punch'])


class BreakPunchTest(TestCase):
    """午休只打一張卡：扣預設長度，並記一筆漏打卡"""

    def setUp(self):
        from datetime import time as _time
        cache.clear()
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='bk1', password='x',
                                          first_name='癸', last_name='周'),
            employee_id='BK1', department='外送',
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4,5',
        )

    def _mk(self, d, kind, hm):
        AttendanceRecord.objects.create(
            employee=self.emp, record_type=kind,
            timestamp=timezone.make_aware(datetime(d.year, d.month, d.day, *hm)),
            latitude=0, longitude=0, is_valid=True, distance_meters=0)

    def _minutes(self, d):
        from attendance.dashboard_views.base import get_work_minutes
        return get_work_minutes(self.emp, d)

    def _past(self, days_ago=1):
        return timezone.localdate() - timedelta(days=days_ago)

    def test_complete_break_deducts_actual(self):
        d = date(2026, 11, 3)
        self._mk(d, 'clock_in', (9, 0))
        self._mk(d, 'break_start', (12, 0))
        self._mk(d, 'break_end', (12, 45))
        self._mk(d, 'clock_out', (18, 0))
        self.assertEqual(self._minutes(d), 540 - 45)

    def test_missing_break_end_does_not_guess(self):
        """12:00 打午休、忘記打回來 → 不猜長度也不扣，標記待校對"""
        d = date(2026, 11, 4)
        self._mk(d, 'clock_in', (9, 0))
        self._mk(d, 'break_start', (12, 0))
        self._mk(d, 'clock_out', (18, 0))
        self.assertEqual(self._minutes(d), 540)
        row = payroll.monthly_work_detail(self.emp, 2026, 11)['detail'][0]
        self.assertTrue(row['half_break'])

    def test_missing_break_start_also_does_not_guess(self):
        d = date(2026, 11, 5)
        self._mk(d, 'clock_in', (9, 0))
        self._mk(d, 'break_end', (12, 45))
        self._mk(d, 'clock_out', (18, 0))
        self.assertEqual(self._minutes(d), 540)

    def test_complete_break_is_not_flagged(self):
        d = date(2026, 11, 6)
        self._mk(d, 'clock_in', (9, 0))
        self._mk(d, 'break_start', (12, 0))
        self._mk(d, 'break_end', (12, 45))
        self._mk(d, 'clock_out', (18, 0))
        work = payroll.monthly_work_detail(self.emp, 2026, 11)
        self.assertFalse(work['detail'][0]['half_break'])
        self.assertEqual(work['half_break_days'], [])

    def test_half_break_day_is_listed_for_review(self):
        d = date(2026, 11, 4)
        self._mk(d, 'clock_in', (9, 0))
        self._mk(d, 'break_start', (12, 0))
        self._mk(d, 'clock_out', (18, 0))
        self.assertEqual(
            payroll.monthly_work_detail(self.emp, 2026, 11)['half_break_days'], [d])

    def test_no_break_punch_deducts_nothing(self):
        d = date(2026, 11, 6)
        self._mk(d, 'clock_in', (9, 0))
        self._mk(d, 'clock_out', (18, 0))
        self.assertEqual(self._minutes(d), 540)

    def test_half_break_counts_as_missed_punch(self):
        from attendance.utils import punch_check
        from attendance.models import MissedPunch
        d = self._past()
        self._mk(d, 'clock_in', (9, 0))
        self._mk(d, 'break_start', (12, 0))
        self._mk(d, 'clock_out', (18, 0))
        self.assertEqual(punch_check.detect(self.emp, d), MissedPunch.MISSING_BREAK)

    def test_missing_clock_out_takes_priority_over_break(self):
        """同一天兩種都漏，只記一次，以上下班卡為準"""
        from attendance.utils import punch_check
        from attendance.models import MissedPunch
        d = self._past()
        self._mk(d, 'clock_in', (9, 0))
        self._mk(d, 'break_start', (12, 0))
        self.assertEqual(punch_check.detect(self.emp, d), MissedPunch.MISSING_CLOCK_OUT)
        punch_check.record_for_day(self.emp, d)
        self.assertEqual(MissedPunch.objects.filter(employee=self.emp, date=d).count(), 1)


class LinePushDedupeTest(TestCase):
    """LINE 推播去重：同一個 key 在期限內只送一次"""

    def setUp(self):
        cache.clear()

    @patch('attendance.utils.line_push.push')
    def test_push_once_sends_only_once(self, mock_push):
        from attendance.utils import line_push
        self.assertTrue(line_push.push_once('U1', 'hi', 'key-a'))
        self.assertFalse(line_push.push_once('U1', 'hi', 'key-a'))
        self.assertEqual(mock_push.call_count, 1)

    @patch('attendance.utils.line_push.push')
    def test_different_keys_both_send(self, mock_push):
        from attendance.utils import line_push
        line_push.push_once('U1', 'hi', 'key-a')
        line_push.push_once('U1', 'hi', 'key-b')
        self.assertEqual(mock_push.call_count, 2)

    @patch('attendance.utils.line_push.push', side_effect=Exception('LINE 500'))
    def test_failed_push_releases_lock_for_retry(self, mock_push):
        from attendance.utils import line_push
        self.assertFalse(line_push.push_once('U1', 'hi', 'key-c'))
        self.assertFalse(line_push.already_sent('key-c'))
        mock_push.side_effect = None
        self.assertTrue(line_push.push_once('U1', 'hi', 'key-c'))

    @patch('attendance.utils.line_push.push')
    def test_no_recipient_is_noop(self, mock_push):
        from attendance.utils import line_push
        self.assertFalse(line_push.push_once('', 'hi', 'key-d'))
        self.assertFalse(line_push.push_once(None, 'hi', 'key-e'))
        self.assertEqual(mock_push.call_count, 0)

    @patch('attendance.utils.line_push.push')
    def test_leave_approval_notifies_employee_once(self, mock_push):
        from attendance.models import LeaveRequest
        from attendance import line_leave
        emp = Employee.objects.create(
            user=User.objects.create_user(username='dp1', password='x',
                                          first_name='甲', last_name='林'),
            employee_id='DP1', department='外送', line_user_id='U_dp')
        req = LeaveRequest.objects.create(employee=emp, dates=['2026-11-03'],
                                          kind=LeaveRecord.KIND_REST)
        line_leave.notify_employee(req, approved=True)
        line_leave.notify_employee(req, approved=True)
        self.assertEqual(mock_push.call_count, 1)

    @patch('attendance.utils.line_push.push')
    def test_double_submit_creates_one_request(self, mock_push):
        from attendance.models import LeaveRequest
        from attendance import line_leave
        emp = Employee.objects.create(
            user=User.objects.create_user(username='dp2', password='x',
                                          first_name='乙', last_name='王'),
            employee_id='DP2', department='外送', line_user_id='U_dp2')
        draft = {'kind': LeaveRecord.KIND_REST, 'dates': ['2026-11-05']}
        line_leave._set_draft('U_dp2', draft)
        line_leave._submit(emp, 'U_dp2', dict(draft))
        line_leave._submit(emp, 'U_dp2', dict(draft))
        self.assertEqual(LeaveRequest.objects.filter(employee=emp).count(), 1)


class SalaryDetailReconciliationTest(TestCase):
    """薪資明細要能直接看到打卡時間並補登，不用切到出勤報表"""

    def setUp(self):
        from datetime import time as _time
        cache.clear()
        User.objects.create_user(username='boss_rc', password='pass12345',
                                 is_staff=True, is_superuser=True)
        self.client.login(username='boss_rc', password='pass12345')
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='rc1', password='x',
                                          first_name='丙', last_name='葉'),
            employee_id='RC1', department='外送',
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4,5',
        )

    def _mk(self, d, kind, hm):
        return AttendanceRecord.objects.create(
            employee=self.emp, record_type=kind,
            timestamp=timezone.make_aware(datetime(d.year, d.month, d.day, *hm)),
            latitude=0, longitude=0, is_valid=True, distance_meters=0)

    def _detail(self):
        return payroll.monthly_work_detail(self.emp, 2026, 11)

    def test_incomplete_day_still_appears(self):
        """缺下班卡的那天以前整天不見，現在要列出來讓老闆補登"""
        d = date(2026, 11, 3)
        self._mk(d, 'clock_in', (9, 0))
        work = self._detail()
        self.assertEqual(len(work['detail']), 1)
        row = work['detail'][0]
        self.assertTrue(row['incomplete'])
        self.assertFalse(row['worked'])
        self.assertEqual(row['minutes'], 0)
        self.assertEqual(row['amount'], 0)
        self.assertEqual(work['incomplete_days'], [d])

    def test_day_with_only_clock_out_appears(self):
        d = date(2026, 11, 4)
        self._mk(d, 'clock_out', (18, 0))
        work = self._detail()
        self.assertEqual(len(work['detail']), 1)
        self.assertTrue(work['detail'][0]['incomplete'])

    def test_punch_times_are_included(self):
        d = date(2026, 11, 5)
        ci = self._mk(d, 'clock_in', (9, 0))
        co = self._mk(d, 'clock_out', (18, 0))
        row = self._detail()['detail'][0]
        self.assertEqual(row['punches']['clock_in']['time'], '09:00')
        self.assertEqual(row['punches']['clock_in']['id'], ci.pk)
        self.assertEqual(row['punches']['clock_out']['id'], co.pk)
        self.assertNotIn('break_start', row['punches'])

    def test_incomplete_day_earns_no_maintenance(self):
        from attendance.dashboard_views.base import calculate_salary
        self._mk(date(2026, 11, 3), 'clock_in', (9, 0))          # 不完整
        self._mk(date(2026, 11, 4), 'clock_in', (9, 0))          # 完整
        self._mk(date(2026, 11, 4), 'clock_out', (18, 0))
        r = calculate_salary(self.emp, 2026, 11)
        self.assertEqual(r['maintenance'], 100)                  # 只算完整那天

    def test_detail_page_shows_punches_and_add_buttons(self):
        d = date(2026, 11, 3)
        self._mk(d, 'clock_in', (9, 0))
        resp = self.client.get(f'/dashboard/salary/{self.emp.pk}/detail/?year=2026&month=11')
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn('09:00', html)          # 既有打卡可點擊修改
        self.assertIn('openAdd(', html)       # 缺的那張可補登
        self.assertIn('打卡不完整', html)
        self.assertIn('punch_slots', str(resp.context.keys()))

    def test_fixing_the_punch_restores_the_amount(self):
        """補上下班卡後，那天的金額就算得出來"""
        from attendance.dashboard_views.base import calculate_salary
        d = date(2026, 11, 3)
        self._mk(d, 'clock_in', (9, 0))
        self.assertEqual(calculate_salary(self.emp, 2026, 11)['base'], 0)

        self.client.post('/dashboard/attendance/add-record/', {
            'employee_id': self.emp.pk, 'date': '2026-11-03',
            'record_type': 'clock_out', 'time': '18:00',
            'next': f'/dashboard/salary/{self.emp.pk}/detail/',
        })
        r = calculate_salary(self.emp, 2026, 11)
        # 9:00–18:00 共 9 小時，未申請加班 → 全部照 ×1 計入底薪
        self.assertEqual(r['base'], round(540 / 60 * 200))
        self.assertEqual(r['incomplete_days'], [])


class PayrollSettleTest(TestCase):
    """結算鎖定：金額凍結，之後改打卡不影響已發的薪資"""

    def setUp(self):
        from datetime import time as _time
        from attendance.models import PayrollRecord
        cache.clear()
        self.PayrollRecord = PayrollRecord
        User.objects.create_user(username='boss_st', password='pass12345',
                                 is_staff=True, is_superuser=True)
        self.client.login(username='boss_st', password='pass12345')
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='st1', password='x',
                                          first_name='丁', last_name='蘇'),
            employee_id='ST1', department='外送',
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4,5',
        )

    def _mk(self, d, kind, hm):
        AttendanceRecord.objects.create(
            employee=self.emp, record_type=kind,
            timestamp=timezone.make_aware(datetime(d.year, d.month, d.day, *hm)),
            latitude=0, longitude=0, is_valid=True, distance_meters=0)

    def _settle(self):
        return self.client.post('/dashboard/salary/settle/', {'year': 2026, 'month': 11})

    def test_settle_creates_locked_record(self):
        self._mk(date(2026, 11, 3), 'clock_in', (9, 0))
        self._mk(date(2026, 11, 3), 'clock_out', (18, 0))
        resp = self._settle()
        self.assertEqual(resp.status_code, 302)
        rec = self.PayrollRecord.objects.get(employee=self.emp, year=2026, month=11)
        self.assertTrue(rec.locked)
        # 9 小時班但沒申請加班 → 超時的 1 小時照 ×1 併進底薪
        self.assertEqual(rec.base, round(540 / 60 * 200))
        self.assertEqual(rec.work_minutes, 540)

    def test_locked_amount_does_not_change_after_punch_edit(self):
        from attendance.dashboard_views.base import calculate_salary
        self._mk(date(2026, 11, 3), 'clock_in', (9, 0))
        self._mk(date(2026, 11, 3), 'clock_out', (18, 0))
        self._settle()
        frozen = calculate_salary(self.emp, 2026, 11)['total']

        # 事後又補了一天班
        self._mk(date(2026, 11, 4), 'clock_in', (9, 0))
        self._mk(date(2026, 11, 4), 'clock_out', (18, 0))

        self.assertEqual(calculate_salary(self.emp, 2026, 11)['total'], frozen)
        # 但即時試算看得到新的數字
        self.assertGreater(calculate_salary(self.emp, 2026, 11, live=True)['total'], frozen)

    def test_unlock_returns_to_live_calculation(self):
        from attendance.dashboard_views.base import calculate_salary
        self._mk(date(2026, 11, 3), 'clock_in', (9, 0))
        self._mk(date(2026, 11, 3), 'clock_out', (18, 0))
        self._settle()
        rec = self.PayrollRecord.objects.get(employee=self.emp)

        self._mk(date(2026, 11, 4), 'clock_in', (9, 0))
        self._mk(date(2026, 11, 4), 'clock_out', (18, 0))
        self.client.get(f'/dashboard/salary/settle/{rec.pk}/unlock/')

        rec.refresh_from_db()
        self.assertFalse(rec.locked)
        live = calculate_salary(self.emp, 2026, 11, live=True)['total']
        self.assertEqual(calculate_salary(self.emp, 2026, 11)['total'], live)

    def test_resettle_overwrites(self):
        self._mk(date(2026, 11, 3), 'clock_in', (9, 0))
        self._mk(date(2026, 11, 3), 'clock_out', (18, 0))
        self._settle()
        first = self.PayrollRecord.objects.get(employee=self.emp).total

        self._mk(date(2026, 11, 4), 'clock_in', (9, 0))
        self._mk(date(2026, 11, 4), 'clock_out', (18, 0))
        self._settle()

        self.assertEqual(self.PayrollRecord.objects.filter(employee=self.emp).count(), 1)
        self.assertGreater(self.PayrollRecord.objects.get(employee=self.emp).total, first)

    def test_settle_snapshots_attendance_stats(self):
        from attendance.models import MissedPunch
        MissedPunch.objects.create(employee=self.emp, date=date(2026, 11, 2),
                                   missing=MissedPunch.MISSING_CLOCK_OUT)
        self._mk(date(2026, 11, 3), 'clock_in', (9, 20))
        self._mk(date(2026, 11, 3), 'clock_out', (18, 0))
        self._settle()
        rec = self.PayrollRecord.objects.get(employee=self.emp)
        self.assertEqual(rec.missed_punch, 1)
        self.assertEqual(rec.late_days, 1)
        self.assertEqual(rec.late_minutes, 20)

    def test_salary_page_shows_settle_state(self):
        resp = self.client.get('/dashboard/salary/?year=2026&month=11')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['settled_count'], 0)
        self.assertIn('結算並鎖定', resp.content.decode())

        self._mk(date(2026, 11, 3), 'clock_in', (9, 0))
        self._mk(date(2026, 11, 3), 'clock_out', (18, 0))
        self._settle()
        resp = self.client.get('/dashboard/salary/?year=2026&month=11')
        self.assertEqual(resp.context['settled_count'], 1)


class PayslipTest(TestCase):
    """薪資條：A4 一頁一人，含出勤統計與簽名欄"""

    def setUp(self):
        from datetime import time as _time
        cache.clear()
        User.objects.create_user(username='boss_ps', password='pass12345',
                                 is_staff=True, is_superuser=True)
        self.client.login(username='boss_ps', password='pass12345')
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='ps1', password='x',
                                          first_name='戊', last_name='呂'),
            employee_id='PS1', department='外送',
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4,5',
        )
        AttendanceRecord.objects.create(
            employee=self.emp, record_type='clock_in',
            timestamp=timezone.make_aware(datetime(2026, 11, 3, 9, 0)),
            latitude=0, longitude=0, is_valid=True, distance_meters=0)
        AttendanceRecord.objects.create(
            employee=self.emp, record_type='clock_out',
            timestamp=timezone.make_aware(datetime(2026, 11, 3, 18, 0)),
            latitude=0, longitude=0, is_valid=True, distance_meters=0)

    def test_payslip_renders(self):
        resp = self.client.get('/dashboard/salary/payslip/?year=2026&month=11')
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn('薪資明細表', html)
        self.assertIn('員工簽名', html)
        self.assertIn('保養費（車油錢）', html)
        self.assertIn('漏打卡', html)
        self.assertIn('page-break-after', html)

    def test_payslip_single_employee(self):
        other = Employee.objects.create(
            user=User.objects.create_user(username='ps2', password='x',
                                          first_name='己', last_name='邱'),
            employee_id='PS2', department='業務')
        resp = self.client.get(
            f'/dashboard/salary/payslip/?year=2026&month=11&employee_id={self.emp.pk}')
        self.assertEqual(len(resp.context['slips']), 1)
        self.assertEqual(resp.context['slips'][0]['emp'], self.emp)

    def test_payslip_marks_unsettled(self):
        resp = self.client.get('/dashboard/salary/payslip/?year=2026&month=11')
        self.assertIn('尚未結算', resp.content.decode())
        self.client.post('/dashboard/salary/settle/', {'year': 2026, 'month': 11})
        resp = self.client.get('/dashboard/salary/payslip/?year=2026&month=11')
        self.assertIn('結算於', resp.content.decode())


class DisciplineAnalyticsTest(TestCase):
    """出勤分析頁要有漏打卡與遲到統計"""

    def setUp(self):
        from datetime import time as _time
        cache.clear()
        User.objects.create_user(username='boss_da', password='pass12345',
                                 is_staff=True, is_superuser=True)
        self.client.login(username='boss_da', password='pass12345')
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='da1', password='x',
                                          first_name='庚', last_name='洪'),
            employee_id='DA1', department='外送',
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4,5')

    def test_discipline_in_context(self):
        from attendance.models import MissedPunch
        today = timezone.localdate()
        MissedPunch.objects.create(
            employee=self.emp, date=date(today.year, today.month, 1),
            missing=MissedPunch.MISSING_CLOCK_OUT)
        resp = self.client.get('/dashboard/analytics/attendance/')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('discipline', resp.context)
        rows = {r['name']: r for r in resp.context['discipline']}
        name = self.emp.user.get_full_name()
        self.assertEqual(rows[name]['missed'], 1)
        self.assertIn('本月打卡紀律', resp.content.decode())


class LocationCheckTest(TestCase):
    """定位驗證：留下精度與距離，分得出「人沒到」還是「定位飄了」"""

    def setUp(self):
        from attendance.models import LocationCheckLog, Customer, DeliverySession, DeliveryTask
        cache.clear()
        self.LocationCheckLog = LocationCheckLog
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='gp1', password='x',
                                          first_name='辛', last_name='曾'),
            employee_id='GP1', department='外送', line_user_id='U_gps')
        # 客戶座標：台北車站
        self.cust = Customer.objects.create(
            customer_id='C1', name='測試客戶', address='台北市',
            lat=25.047924, lng=121.517081)
        session = DeliverySession.objects.create(
            employee=self.emp, date=timezone.localdate(), trip_number=1)
        self.task = DeliveryTask.objects.create(
            employee=self.emp, customer=self.cust, order=1,
            date=timezone.localdate(),
            customer_name=self.cust.name, address=self.cust.address, session=session)

    def _arrive(self, lat, lng, accuracy=None):
        import json as _json
        payload = {'task_id': self.task.pk, 'lat': lat, 'lng': lng,
                   'line_user_id': 'U_gps'}
        if accuracy is not None:
            payload['accuracy'] = accuracy
        return self.client.post('/liff/delivery/complete/',
                                data=_json.dumps(payload),
                                content_type='application/json').json()

    def test_pass_is_logged_with_accuracy(self):
        data = self._arrive(25.047924, 121.517081, accuracy=12)
        self.assertTrue(data['ok'])
        log = self.LocationCheckLog.objects.get()
        self.assertEqual(log.result, self.LocationCheckLog.RESULT_PASS)
        self.assertEqual(log.accuracy, 12)
        self.assertEqual(log.accuracy_level, 'good')
        self.assertLess(log.distance_meters, 10)

    def test_far_with_good_accuracy_is_too_far(self):
        """精度好卻距離遠 → 人真的不在現場"""
        data = self._arrive(25.10, 121.60, accuracy=15)
        self.assertFalse(data['ok'])
        self.assertTrue(data['too_far'])
        log = self.LocationCheckLog.objects.get()
        self.assertEqual(log.result, self.LocationCheckLog.RESULT_TOO_FAR)

    def test_far_with_bad_accuracy_is_low_accuracy(self):
        """精度爛又距離遠 → 多半是定位飄了，不該說人沒到"""
        data = self._arrive(25.10, 121.60, accuracy=1500)
        self.assertFalse(data['ok'])
        self.assertTrue(data.get('low_accuracy'))
        self.assertNotIn('too_far', data)
        log = self.LocationCheckLog.objects.get()
        self.assertEqual(log.result, self.LocationCheckLog.RESULT_LOW_ACCURACY)
        self.assertEqual(log.accuracy_level, 'poor')

    def test_near_with_bad_accuracy_still_passes(self):
        """精度爛但距離本來就在範圍內 → 照樣放行，不刁難"""
        data = self._arrive(25.047924, 121.517081, accuracy=1500)
        self.assertTrue(data['ok'])

    def test_failure_is_logged_too(self):
        """失敗也要留紀錄，否則事後無從追查"""
        self._arrive(25.10, 121.60, accuracy=15)
        self.assertEqual(self.LocationCheckLog.objects.count(), 1)

    def test_accuracy_levels(self):
        log = self.LocationCheckLog(accuracy=20)
        self.assertEqual(log.accuracy_level, 'good')
        log.accuracy = 80
        self.assertEqual(log.accuracy_level, 'fair')
        log.accuracy = 500
        self.assertEqual(log.accuracy_level, 'poor')
        log.accuracy = None
        self.assertEqual(log.accuracy_level, 'unknown')

    def test_log_page(self):
        User.objects.create_user(username='boss_gp', password='pass12345',
                                 is_staff=True, is_superuser=True)
        self.client.login(username='boss_gp', password='pass12345')
        self._arrive(25.10, 121.60, accuracy=1500)
        resp = self.client.get('/dashboard/location-checks/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.context['logs']), 1)
        self.assertEqual(resp.context['poor'], 1)
        self.assertIn('定位不準', resp.content.decode())

    def test_log_page_filter_by_result(self):
        User.objects.create_user(username='boss_gp2', password='pass12345',
                                 is_staff=True, is_superuser=True)
        self.client.login(username='boss_gp2', password='pass12345')
        self._arrive(25.047924, 121.517081, accuracy=10)
        resp = self.client.get('/dashboard/location-checks/?result=too_far')
        self.assertEqual(len(resp.context['logs']), 0)


class DeleteRecordTest(TestCase):
    """刪除誤打的打卡紀錄，並留下稽核痕跡"""

    def setUp(self):
        from datetime import time as _time
        from attendance.models import AuditLog
        cache.clear()
        self.AuditLog = AuditLog
        User.objects.create_user(username='boss_dl', password='pass12345',
                                 is_staff=True, is_superuser=True)
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='dl1', password='x',
                                          first_name='壬', last_name='盧'),
            employee_id='DL1', department='外送',
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4,5')
        self.rec = AttendanceRecord.objects.create(
            employee=self.emp, record_type='break_start',
            timestamp=timezone.make_aware(datetime(2026, 11, 3, 12, 0)),
            latitude=0, longitude=0, is_valid=True, distance_meters=0)

    def _login(self):
        self.client.login(username='boss_dl', password='pass12345')

    def test_delete_removes_record(self):
        self._login()
        resp = self.client.post(f'/reports/record/{self.rec.pk}/delete/')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()['ok'])
        self.assertFalse(AttendanceRecord.objects.filter(pk=self.rec.pk).exists())

    def test_delete_writes_audit_log(self):
        self._login()
        self.client.post(f'/reports/record/{self.rec.pk}/delete/')
        log = self.AuditLog.objects.get(action='delete')
        self.assertEqual(log.target_model, 'AttendanceRecord')
        self.assertEqual(log.target_id, self.rec.pk)
        self.assertEqual(log.changes['time'], '12:00')
        self.assertEqual(log.changes['record_type'], 'break_start')
        self.assertEqual(log.actor.username, 'boss_dl')

    def test_edit_also_writes_audit_log(self):
        self._login()
        self.client.post(f'/reports/record/{self.rec.pk}/edit/', {'time': '12:30'})
        log = self.AuditLog.objects.get(action='update')
        self.assertEqual(log.changes['from'], '12:00')
        self.assertEqual(log.changes['to'], '12:30')

    def test_delete_requires_admin(self):
        self.client.login(username='dl1', password='x')
        resp = self.client.post(f'/reports/record/{self.rec.pk}/delete/')
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(AttendanceRecord.objects.filter(pk=self.rec.pk).exists())

    def test_delete_requires_post(self):
        self._login()
        resp = self.client.get(f'/reports/record/{self.rec.pk}/delete/')
        self.assertEqual(resp.status_code, 405)

    def test_deleting_stray_break_clears_the_review_flag(self):
        """誤打的午休開始讓當天被標成待校對，刪掉就乾淨了"""
        from attendance.utils import payroll as _pr
        d = date(2026, 11, 3)
        for kind, hm in (('clock_in', (9, 0)), ('clock_out', (18, 0))):
            AttendanceRecord.objects.create(
                employee=self.emp, record_type=kind,
                timestamp=timezone.make_aware(datetime(d.year, d.month, d.day, *hm)),
                latitude=0, longitude=0, is_valid=True, distance_meters=0)

        self.assertEqual(_pr.monthly_work_detail(self.emp, 2026, 11)['half_break_days'], [d])
        self._login()
        self.client.post(f'/reports/record/{self.rec.pk}/delete/')
        self.assertEqual(_pr.monthly_work_detail(self.emp, 2026, 11)['half_break_days'], [])

    def test_delete_button_on_both_pages(self):
        self._login()
        resp = self.client.get(
            f'/reports/?employee_id={self.emp.pk}&year=2026&month=11')
        self.assertIn('刪除這筆打卡', resp.content.decode())
        resp = self.client.get(
            f'/dashboard/salary/{self.emp.pk}/detail/?year=2026&month=11')
        self.assertIn('刪除這筆打卡', resp.content.decode())


class ShiftOverrideTest(TestCase):
    """當日班別：排下半天的人不該被算成遲到"""

    def setUp(self):
        from datetime import time as _time
        from attendance.models import ShiftOverride
        cache.clear()
        self.ShiftOverride = ShiftOverride
        User.objects.create_user(username='boss_sf', password='pass12345',
                                 is_staff=True, is_superuser=True)
        self.client.login(username='boss_sf', password='pass12345')
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='sf1', password='x',
                                          first_name='癸', last_name='方'),
            employee_id='SF1', department='外送',
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4,5')
        self.d = date(2026, 11, 3)

    def _mk(self, kind, hm):
        AttendanceRecord.objects.create(
            employee=self.emp, record_type=kind,
            timestamp=timezone.make_aware(datetime(self.d.year, self.d.month, self.d.day, *hm)),
            latitude=0, longitude=0, is_valid=True, distance_meters=0)

    def _shift(self, start, end):
        from datetime import time as _time
        return self.ShiftOverride.objects.create(
            employee=self.emp, date=self.d,
            start_time=_time(*start), end_time=_time(*end))

    def test_afternoon_shift_is_not_late(self):
        """排 13:00–18:00，13:00 打卡 → 不是遲到 240 分"""
        from attendance.dashboard_views.base import get_late_minutes
        self._shift((13, 0), (18, 0))
        self._mk('clock_in', (13, 0))
        self._mk('clock_out', (18, 0))
        self.assertEqual(get_late_minutes(self.emp, self.d), 0)

    def test_without_override_it_is_counted_as_late(self):
        """沒排班別時仍以員工預設判定（原行為不變）"""
        from attendance.dashboard_views.base import get_late_minutes
        self._mk('clock_in', (13, 0))
        self._mk('clock_out', (18, 0))
        self.assertEqual(get_late_minutes(self.emp, self.d), 240)

    def test_afternoon_shift_hours(self):
        from attendance.dashboard_views.base import get_work_minutes
        self._shift((13, 0), (18, 0))
        self._mk('clock_in', (13, 0))
        self._mk('clock_out', (18, 0))
        self.assertEqual(get_work_minutes(self.emp, self.d), 300)

    def test_early_arrival_on_shift_does_not_add_time(self):
        """排 13:00 但 12:40 就到 → 仍從 13:00 起算"""
        from attendance.dashboard_views.base import get_work_minutes
        self._shift((13, 0), (18, 0))
        self._mk('clock_in', (12, 40))
        self._mk('clock_out', (18, 0))
        self.assertEqual(get_work_minutes(self.emp, self.d), 300)

    def test_late_within_shift_is_still_late(self):
        """排 13:00、13:25 才到 → 照樣算遲到 25 分"""
        from attendance.dashboard_views.base import get_late_minutes, get_work_minutes
        self._shift((13, 0), (18, 0))
        self._mk('clock_in', (13, 25))
        self._mk('clock_out', (18, 0))
        self.assertEqual(get_late_minutes(self.emp, self.d), 25)
        self.assertEqual(get_work_minutes(self.emp, self.d), 275)

    def test_clock_out_grace_uses_shift_end(self):
        """排到 17:00，17:07 下班 → 算到 17:00，不算加班"""
        from attendance.dashboard_views.base import get_work_minutes
        self._shift((13, 0), (17, 0))
        self._mk('clock_in', (13, 0))
        self._mk('clock_out', (17, 7))
        self.assertEqual(get_work_minutes(self.emp, self.d), 240)

    def test_report_does_not_mark_shift_as_late(self):
        self._shift((13, 0), (18, 0))
        self._mk('clock_in', (13, 0))
        self._mk('clock_out', (18, 0))
        resp = self.client.get(
            f'/reports/?employee_id={self.emp.pk}&year=2026&month=11')
        day = {x['date'].day: x for x in resp.context['month_data']}[3]
        self.assertEqual(day['status'], 'normal')

    # ── API ──────────────────────────────────────────
    def _post(self, payload):
        import json as _json
        return self.client.post('/dashboard/leave/api/add/',
                                data=_json.dumps(payload),
                                content_type='application/json')

    def test_create_shift_via_api(self):
        resp = self._post({'employee_id': self.emp.pk, 'date': '2026-11-03',
                           'kind': 'shift', 'start': '13:00', 'end': '18:00'})
        data = resp.json()
        self.assertTrue(data['ok'])
        self.assertEqual(data['obj'], 'shift')
        self.assertEqual(data['label'], '13:00–18:00')
        self.assertEqual(self.ShiftOverride.objects.count(), 1)

    def test_shift_does_not_create_leave_record(self):
        """班別不能污染休假與一例一休"""
        self._post({'employee_id': self.emp.pk, 'date': '2026-11-03',
                    'kind': 'shift', 'start': '13:00', 'end': '18:00'})
        self.assertFalse(LeaveRecord.objects.exists())

    def test_shift_rejects_bad_times(self):
        resp = self._post({'employee_id': self.emp.pk, 'date': '2026-11-03',
                           'kind': 'shift', 'start': '18:00', 'end': '13:00'})
        self.assertEqual(resp.status_code, 400)

    def test_resubmit_updates_shift(self):
        self._post({'employee_id': self.emp.pk, 'date': '2026-11-03',
                    'kind': 'shift', 'start': '13:00', 'end': '18:00'})
        self._post({'employee_id': self.emp.pk, 'date': '2026-11-03',
                    'kind': 'shift', 'start': '09:00', 'end': '12:00'})
        self.assertEqual(self.ShiftOverride.objects.count(), 1)
        self.assertEqual(self.ShiftOverride.objects.get().label, '09:00–12:00')

    def test_delete_shift(self):
        so = self._shift((13, 0), (18, 0))
        resp = self.client.post(f'/dashboard/shift/api/{so.pk}/delete/')
        self.assertTrue(resp.json()['ok'])
        self.assertFalse(self.ShiftOverride.objects.exists())

    def test_calendar_shows_shift(self):
        self._shift((13, 0), (18, 0))
        resp = self.client.get('/dashboard/leave/?year=2026&month=11')
        entries = resp.context['leave_by_day'][3]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]['kind'], 'shift')
        self.assertEqual(entries[0]['label'], '13:00–18:00')

    def test_shift_clears_rest_on_same_day(self):
        """排休是整天不來，與班別互斥"""
        LeaveRecord.objects.create(employee=self.emp, date=self.d)
        self._post({'employee_id': self.emp.pk, 'date': '2026-11-03',
                    'kind': 'shift', 'start': '13:00', 'end': '18:00'})
        self.assertFalse(LeaveRecord.objects.filter(date=self.d).exists())
        self.assertTrue(self.ShiftOverride.objects.filter(date=self.d).exists())

    def test_rest_clears_shift_on_same_day(self):
        self._shift((13, 0), (18, 0))
        self._post({'employee_id': self.emp.pk, 'date': '2026-11-03', 'kind': 'rest'})
        self.assertFalse(self.ShiftOverride.objects.filter(date=self.d).exists())
        self.assertTrue(LeaveRecord.objects.filter(date=self.d).exists())

    def test_leave_and_shift_can_coexist(self):
        """排了下午班又請其中 2 小時，是合理的組合"""
        self._shift((13, 0), (18, 0))
        self._post({'employee_id': self.emp.pk, 'date': '2026-11-03',
                    'kind': 'leave', 'hours': 2, 'leave_type': 'personal'})
        self.assertTrue(self.ShiftOverride.objects.filter(date=self.d).exists())
        self.assertTrue(LeaveRecord.objects.filter(date=self.d).exists())


class IdleSessionTimeoutTest(TestCase):
    """管理後台閒置逾時自動登出"""

    def setUp(self):
        cache.clear()
        User.objects.create_user(username='boss_idle', password='pass12345',
                                 is_staff=True, is_superuser=True)
        self.client.login(username='boss_idle', password='pass12345')

    def _set_last_activity(self, seconds_ago):
        import time as _time
        from attendance.middleware import SESSION_KEY
        session = self.client.session
        session[SESSION_KEY] = int(_time.time()) - seconds_ago
        session.save()

    def test_active_session_passes_through(self):
        resp = self.client.get('/dashboard/')
        self.assertEqual(resp.status_code, 200)

    def test_last_activity_is_recorded(self):
        from attendance.middleware import SESSION_KEY
        self.client.get('/dashboard/')
        self.assertIn(SESSION_KEY, self.client.session)

    def test_idle_beyond_limit_logs_out(self):
        self._set_last_activity(1801)
        resp = self.client.get('/dashboard/')
        self.assertEqual(resp.status_code, 302)
        self.assertIn('timeout=1', resp['Location'])
        # 確實登出了：再打一次仍被擋
        resp2 = self.client.get('/dashboard/')
        self.assertEqual(resp2.status_code, 302)
        self.assertIn('/accounts/login/', resp2['Location'])

    def test_idle_within_limit_is_fine(self):
        self._set_last_activity(1700)
        resp = self.client.get('/dashboard/')
        self.assertEqual(resp.status_code, 200)

    def test_activity_resets_the_clock(self):
        import time as _time
        from attendance.middleware import SESSION_KEY
        self._set_last_activity(1700)
        self.client.get('/dashboard/')
        # 剛才那次請求把時間推回現在，所以不會再被判逾時
        self.assertGreater(self.client.session[SESSION_KEY], int(_time.time()) - 10)
        self.assertEqual(self.client.get('/dashboard/').status_code, 200)

    @override_settings(ADMIN_SESSION_IDLE_SECONDS=60)
    def test_limit_is_configurable(self):
        self._set_last_activity(61)
        resp = self.client.get('/dashboard/')
        self.assertEqual(resp.status_code, 302)
        self.assertIn('timeout=1', resp['Location'])

    def test_login_page_shows_timeout_notice(self):
        self.client.logout()
        resp = self.client.get('/accounts/login/?timeout=1')
        self.assertIn('已自動登出', resp.content.decode())
        resp = self.client.get('/accounts/login/')
        self.assertNotIn('閒置過久', resp.content.decode())

    def test_unauthenticated_line_webhook_is_unaffected(self):
        """LINE webhook 沒有登入 session，不該被中介層碰到"""
        self.client.logout()
        resp = self.client.post('/attendance/webhook/', data='{}',
                                content_type='application/json')
        self.assertNotEqual(resp.status_code, 302)


class OvertimeRequestPayrollTest(TestCase):
    """加班要申請核准才有加成；未申請的仍照 ×1 給，不是不給"""

    def setUp(self):
        from datetime import time as _time
        from attendance.models import OvertimeRequest
        cache.clear()
        self.OvertimeRequest = OvertimeRequest
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='ot1', password='x',
                                          first_name='加', last_name='班'),
            employee_id='OT1', department='外送',
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4',       # 週一~週五，週六為休息日
        )

    def _punch(self, d, in_hm, out_hm):
        for kind, hm in (('clock_in', in_hm), ('clock_out', out_hm)):
            AttendanceRecord.objects.create(
                employee=self.emp, record_type=kind,
                timestamp=timezone.make_aware(datetime(d.year, d.month, d.day, *hm)),
                latitude=0, longitude=0, is_valid=True, distance_meters=0)

    def _approve(self, d, minutes=None):
        cls, actual = payroll.overtime_minutes(self.emp, d)
        return self.OvertimeRequest.objects.create(
            employee=self.emp, date=d, day_class=cls, detected_minutes=actual,
            minutes=actual if minutes is None else minutes,
            status=self.OvertimeRequest.STATUS_APPROVED, source='admin')

    def _work(self):
        return payroll.monthly_work_detail(self.emp, 2026, 11)

    # ── 金額不變量（最重要）──────────────────────────
    def test_detail_sums_to_total_with_unapplied_overtime(self):
        self._punch(date(2026, 11, 3), (9, 0), (19, 23))    # 未申請
        self._punch(date(2026, 11, 4), (9, 0), (20, 7))
        self._approve(date(2026, 11, 4))                    # 已核准
        self._punch(date(2026, 11, 5), (9, 0), (13, 47))    # 未滿 8h
        w = self._work()
        self.assertEqual(sum(x['base_amount'] for x in w['detail']), w['base'])
        self.assertEqual(sum(x['ot_amount'] for x in w['detail']), w['overtime'])
        self.assertEqual(sum(x['amount'] for x in w['detail']),
                         w['base'] + w['overtime'])

    # ── 平日 ────────────────────────────────────────
    def test_weekday_unapplied_is_single_rate(self):
        d = date(2026, 11, 3)
        self._punch(d, (9, 0), (19, 0))     # 10 小時 → 超時 2 小時
        row = self._work()['detail'][0]
        self.assertEqual(row['ot_actual_minutes'], 120)
        self.assertEqual(row['ot_paid_minutes'], 0)
        self.assertEqual(row['ot_unapplied_minutes'], 120)
        self.assertEqual(row['ot_amount'], 0)
        self.assertEqual(row['base_amount'], round(600 / 60 * 200))

    def test_weekday_approved_gets_premium(self):
        d = date(2026, 11, 3)
        self._punch(d, (9, 0), (19, 0))
        self._approve(d)
        row = self._work()['detail'][0]
        self.assertEqual(row['ot_paid_minutes'], 120)
        self.assertEqual(row['ot_unapplied_minutes'], 0)
        self.assertEqual(row['base_amount'], 8 * 200)
        self.assertEqual(row['ot_amount'], round(200 * 2 * 4 / 3))

    def test_approved_more_than_actual_is_capped(self):
        """申請灌水不會多領：以當天實際超時為上限"""
        d = date(2026, 11, 3)
        self._punch(d, (9, 0), (19, 0))     # 實際超時 120 分
        self._approve(d, minutes=600)       # 申請 10 小時
        row = self._work()['detail'][0]
        self.assertEqual(row['ot_paid_minutes'], 120)
        self.assertEqual(row['ot_amount'], round(200 * 2 * 4 / 3))

    def test_partial_approval_rest_is_single_rate(self):
        """只核准一部分 → 剩下的照 ×1，兩段相加仍是全額工時"""
        d = date(2026, 11, 3)
        self._punch(d, (9, 0), (19, 0))     # 超時 120 分
        self._approve(d, minutes=60)        # 只核准 60 分
        row = self._work()['detail'][0]
        self.assertEqual(row['ot_paid_minutes'], 60)
        self.assertEqual(row['ot_unapplied_minutes'], 60)
        self.assertEqual(row['base_amount'], round((480 + 60) / 60 * 200))
        self.assertEqual(row['ot_amount'], round(200 * 1 * 4 / 3))

    def test_pending_request_is_not_paid_as_overtime(self):
        """待審核不等於核准"""
        d = date(2026, 11, 3)
        self._punch(d, (9, 0), (19, 0))
        self.OvertimeRequest.objects.create(
            employee=self.emp, date=d, day_class='平日',
            detected_minutes=120, minutes=120,
            status=self.OvertimeRequest.STATUS_PENDING)
        row = self._work()['detail'][0]
        self.assertEqual(row['ot_amount'], 0)
        self.assertEqual(row['ot_unapplied_minutes'], 120)

    def test_denied_request_is_not_paid_as_overtime(self):
        d = date(2026, 11, 3)
        self._punch(d, (9, 0), (19, 0))
        self.OvertimeRequest.objects.create(
            employee=self.emp, date=d, day_class='平日',
            detected_minutes=120, minutes=120,
            status=self.OvertimeRequest.STATUS_DENIED)
        self.assertEqual(self._work()['detail'][0]['ot_amount'], 0)

    # ── 休息日 ──────────────────────────────────────
    def test_restday_unapplied_is_whole_day_single_rate(self):
        """休息日整日都是加班，沒申請就整日沒加成（但照 ×1 給）"""
        d = date(2026, 11, 7)               # 2026-11-07 是週六
        self.assertEqual(d.weekday(), 5)
        self._punch(d, (9, 0), (15, 0))     # 6 小時
        row = self._work()['detail'][0]
        self.assertEqual(row['cls'], '休息日')
        self.assertEqual(row['ot_actual_minutes'], 360)
        self.assertEqual(row['ot_amount'], 0)
        self.assertEqual(row['base_amount'], round(360 / 60 * 200))

    def test_restday_approved_gets_tiered_premium(self):
        d = date(2026, 11, 7)
        self._punch(d, (9, 0), (15, 0))     # 6 小時
        self._approve(d)
        row = self._work()['detail'][0]
        expected = round(200 * (2 * 4 / 3 + 4 * 5 / 3))
        self.assertEqual(row['ot_amount'], expected)
        self.assertEqual(row['base_amount'], 0)

    # ── 分級時數 ────────────────────────────────────
    def test_tiers_only_count_approved(self):
        self._punch(date(2026, 11, 3), (9, 0), (19, 0))     # 未申請
        self._punch(date(2026, 11, 4), (9, 0), (19, 0))
        self._approve(date(2026, 11, 4))                     # 已核准
        tiers = self._work()['tiers']
        self.assertAlmostEqual(tiers['weekday_1_2'], 2.0)    # 只有一天進來
        self.assertAlmostEqual(tiers['weekday_3plus'], 0.0)

    def test_unapplied_summary(self):
        self._punch(date(2026, 11, 3), (9, 0), (19, 0))
        self._punch(date(2026, 11, 4), (9, 0), (18, 0))
        w = self._work()
        self.assertEqual(w['unapplied_overtime_days'],
                         [date(2026, 11, 3), date(2026, 11, 4)])
        self.assertEqual(w['unapplied_overtime_minutes'], 120 + 60)

    def test_no_overtime_day_is_not_flagged(self):
        self._punch(date(2026, 11, 3), (9, 0), (17, 0))     # 剛好 8 小時
        w = self._work()
        self.assertEqual(w['unapplied_overtime_days'], [])
        self.assertEqual(w['detail'][0]['ot_actual_minutes'], 0)


class OvertimeFilingWindowTest(TestCase):
    """可申請範圍：當月的加班可以申請到次月 5 號，過期要老闆開窗

    期限綁在發薪流程上 —— 10 號發薪，5 號截止，中間留給審核與結算。
    """

    def setUp(self):
        from datetime import time as _time
        from attendance.models import OvertimeFilingWindow, OvertimeRequest
        cache.clear()
        self.Window = OvertimeFilingWindow
        self.OvertimeRequest = OvertimeRequest
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='ow1', password='x',
                                          first_name='窗', last_name='口'),
            employee_id='OW1', department='外送',
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4,5')
        self.today = timezone.localdate()

    def _can(self, days_ago):
        from attendance.utils import overtime
        return overtime.can_file(self.emp, self.today - timedelta(days=days_ago),
                                 self.today)

    def _on(self, year, month, day):
        """把某一天拿去問，today 由測試自己指定，不看真實日期。"""
        from attendance.utils import overtime
        return overtime.can_file(self.emp, date(year, month, day),
                                 date(*self._today))

    def test_the_whole_month_is_filable_until_the_5th_of_the_next_one(self):
        self._today = (2026, 12, 5)                 # 截止當天
        self.assertTrue(self._on(2026, 11, 1)[0])   # 11 月的第一天也還來得及
        self.assertTrue(self._on(2026, 11, 30)[0])

    def test_the_6th_is_too_late_for_last_month(self):
        self._today = (2026, 12, 6)
        ok, reason = self._on(2026, 11, 30)
        self.assertFalse(ok)
        self.assertIn('12/5 截止', reason)           # 講得出哪一天截止

    def test_this_month_is_always_still_open(self):
        self._today = (2026, 12, 28)                # 月底
        self.assertTrue(self._on(2026, 12, 1)[0])   # 月初那天照樣可以申請

    def test_december_rolls_over_to_january(self):
        self._today = (2027, 1, 5)
        self.assertTrue(self._on(2026, 12, 31)[0])
        self._today = (2027, 1, 6)
        self.assertFalse(self._on(2026, 12, 31)[0])

    def test_open_window_allows_a_month_past_its_deadline(self):
        self._today = (2026, 12, 20)
        self.assertFalse(self._on(2026, 11, 10)[0])
        self.Window.objects.create(year=2026, month=11, is_open=True)
        self.assertTrue(self._on(2026, 11, 10)[0])

    def test_closed_window_does_not_allow(self):
        self._today = (2026, 12, 20)
        self.Window.objects.create(year=2026, month=11, is_open=False)
        self.assertFalse(self._on(2026, 11, 10)[0])

    def test_future_date_is_rejected(self):
        from attendance.utils import overtime
        ok, reason = overtime.can_file(
            self.emp, self.today + timedelta(days=1), self.today)
        self.assertFalse(ok)
        self.assertIn('還沒到', reason)

    def test_settled_month_is_rejected(self):
        from attendance.models import PayrollRecord
        from attendance.utils import overtime
        PayrollRecord.objects.create(
            employee=self.emp, year=self.today.year, month=self.today.month,
            locked=True)
        ok, reason = overtime.can_file(self.emp, self.today, self.today)
        self.assertFalse(ok)
        self.assertIn('解鎖', reason)

    def _recent_weekday(self):
        """最近一個平日（避開週日例假與週六休息日，那兩天整日都算加班）"""
        d = self.today - timedelta(days=1)
        while d.weekday() >= 5:
            d -= timedelta(days=1)
        return d

    def _punch_overtime(self, d):
        for kind, hm in (('clock_in', (9, 0)), ('clock_out', (19, 0))):
            AttendanceRecord.objects.create(
                employee=self.emp, record_type=kind,
                timestamp=timezone.make_aware(datetime(d.year, d.month, d.day, *hm)),
                latitude=0, longitude=0, is_valid=True, distance_meters=0)

    
    def test_filable_days_lists_overtime_days_only(self):
        from attendance.utils import overtime
        d = self._recent_weekday()
        self._punch_overtime(d)
        days = overtime.filable_days(self.emp, self.today)
        self.assertEqual(len(days), 1)
        self.assertEqual(days[0]['date'], d)
        self.assertEqual(days[0]['cls'], '平日')
        self.assertEqual(days[0]['minutes'], 120)       # 10 小時 → 超時 2 小時

    
    def test_already_filed_day_is_excluded(self):
        from attendance.utils import overtime
        d = self._recent_weekday()
        self._punch_overtime(d)
        self.OvertimeRequest.objects.create(
            employee=self.emp, date=d, detected_minutes=120, minutes=120)
        self.assertEqual(overtime.filable_days(self.emp, self.today), [])


@override_settings(LIFF_OVERTIME_ID='liff-ot-test')
class LineOvertimeEntryTest(TestCase):
    """LINE 的「加班」只剩一個入口 —— 申請全部在網頁上做

    原本逐日按鈕的流程移除了，所以這組測試守兩件事：
    卡片要帶得出網頁按鈕，而且 LINE 這條路再也建立不了申請。
    """

    def setUp(self):
        from datetime import time as _time
        from attendance.models import OvertimeRequest
        cache.clear()
        self.OvertimeRequest = OvertimeRequest
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='lo1', password='x',
                                          first_name='林', last_name='加'),
            employee_id='LO1', department='外送',
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4,5', line_user_id='U_ot')
        self.uid = 'U_ot'
        self.today = timezone.localdate()
        self.d = self.today - timedelta(days=1)
        while self.d.weekday() >= 5:
            self.d -= timedelta(days=1)

    def _punch(self, out_hm=(19, 0)):
        for kind, hm in (('clock_in', (9, 0)), ('clock_out', out_hm)):
            AttendanceRecord.objects.create(
                employee=self.emp, record_type=kind,
                timestamp=timezone.make_aware(
                    datetime(self.d.year, self.d.month, self.d.day, *hm)),
                latitude=0, longitude=0, is_valid=True, distance_meters=0)

    def _pb(self, action, params=None):
        from attendance import line_overtime
        return line_overtime.handle_postback(
            self.emp, self.uid, action, params or {}, {})

    def _card(self, msgs):
        """把 Flex 卡片攤成字串，好檢查按鈕與文字。"""
        self.assertEqual(len(msgs), 1)
        return str(msgs[0])

    # --- 入口卡片 ---

    
    def test_entry_card_opens_the_web_page(self):
        from attendance import line_overtime
        self._punch()
        card = self._card(line_overtime.start(self.emp, self.uid))
        self.assertIn('liff.line.me/liff-ot-test', card)
        # 舊流程的逐日按鈕不該再出現
        self.assertNotIn('ot_pick', card)
        self.assertNotIn('ot_submit', card)

    
    def test_entry_card_says_how_much_is_waiting(self):
        """點開網頁前就知道有沒有事情要做"""
        from attendance import line_overtime
        self._punch()
        card = self._card(line_overtime.start(self.emp, self.uid))
        self.assertIn('1 天', card)
        self.assertIn('2小時', card)

    
    def test_no_overtime_days_still_offers_the_web_page(self):
        from attendance import line_overtime
        card = self._card(line_overtime.start(self.emp, self.uid))
        self.assertIn('沒有可以申請的加班', card)
        self.assertIn('liff.line.me', card)   # 整月狀態還是看得到

    @override_settings(LIFF_OVERTIME_ID='')
    def test_without_liff_id_it_says_so_instead_of_a_dead_button(self):
        from attendance import line_overtime
        self._punch()
        msgs = line_overtime.start(self.emp, self.uid)
        self.assertIn('聯絡管理員', msgs[0].text)

    # --- 舊卡片的按鈕 ---

    
    def test_old_buttons_cannot_create_a_request_any_more(self):
        """聊天室往上滑按得到舊卡片 —— 不能靜靜沒反應，更不能真的送出"""
        from attendance import line_ui
        self._punch()
        line_ui.set_draft('ot', self.uid, {
            'date': str(self.d), 'cls': '平日', 'minutes': 120, 'hm': '2小時'})
        msgs = self._pb('ot_submit')
        self.assertIn('改到網頁', msgs[0].text)
        self.assertFalse(self.OvertimeRequest.objects.exists())
        self.assertIsNone(line_ui.get_draft('ot', self.uid))

    
    def test_old_day_button_points_at_the_web_page(self):
        self._punch()
        msgs = self._pb('ot_pick', {'date': str(self.d)})
        self.assertIn('改到網頁', msgs[0].text)
        self.assertIn('liff.line.me', str(msgs[-1]))
        self.assertFalse(self.OvertimeRequest.objects.exists())

    def test_cancel_clears_draft(self):
        from attendance import line_overtime, line_ui
        self._punch()
        line_overtime.start(self.emp, self.uid)
        line_ui.set_draft('ot', self.uid, {'date': str(self.d)})
        self._pb('ot_cancel')
        self.assertIsNone(line_ui.get_draft('ot', self.uid))

    def test_non_overtime_action_passes_through(self):
        self.assertIsNone(self._pb('lv_start'))

    # --- 文字入口 ---

    
    def test_text_entry(self):
        from attendance.views import _process_message
        self._punch()
        msgs = _process_message('加班', self.uid)
        self.assertIn('liff.line.me', self._card(msgs))


class OvertimeManagerViewTest(TestCase):
    """老闆端：待處理事項審核、薪資明細逐筆決定、補申請窗口開關"""

    def setUp(self):
        from datetime import time as _time
        from attendance.models import OvertimeRequest, OvertimeFilingWindow
        cache.clear()
        self.OvertimeRequest = OvertimeRequest
        self.Window = OvertimeFilingWindow
        User.objects.create_user(username='boss_ov', password='pass12345',
                                 is_staff=True, is_superuser=True)
        self.client.login(username='boss_ov', password='pass12345')
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='ov1', password='x',
                                          first_name='甲', last_name='歐'),
            employee_id='OV1', department='外送',
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4,5',
        )
        # 2026/11/3（週二）平日，9:00-19:00 共 10 小時 → 超時 120 分
        self.d = date(2026, 11, 3)
        for kind, hm in (('clock_in', (9, 0)), ('clock_out', (19, 0))):
            AttendanceRecord.objects.create(
                employee=self.emp, record_type=kind,
                timestamp=timezone.make_aware(
                    datetime(self.d.year, self.d.month, self.d.day, *hm)),
                latitude=0, longitude=0, is_valid=True, distance_meters=0)

    def _pending(self):
        return self.OvertimeRequest.objects.create(
            employee=self.emp, date=self.d, day_class='平日',
            detected_minutes=60, minutes=60,
            status=self.OvertimeRequest.STATUS_PENDING, source='line')

    # --- 申請了 vs 沒人申請，要分得出來 ---

    def test_a_filed_day_is_not_counted_as_unapplied(self):
        """員工送出之後，那天就不該再算進「未申請」"""
        from attendance.dashboard_views.base import calculate_salary
        before = calculate_salary(self.emp, 2026, 11, live=True)
        self.assertEqual(before['unapplied_overtime_days'], [self.d])
        self.assertEqual(before['pending_overtime_days'], [])

        self._pending()
        after = calculate_salary(self.emp, 2026, 11, live=True)
        self.assertEqual(after['unapplied_overtime_days'], [])
        self.assertEqual(after['pending_overtime_days'], [self.d])

    def test_salary_detail_says_who_applied_instead_of_未申請(self):
        self._pending()
        html = self.client.get(
            f'/dashboard/salary/{self.emp.pk}/detail/?year=2026&month=11'
        ).content.decode()
        self.assertIn('員工已申請', html)
        self.assertIn('待你審核', html)
        self.assertNotIn('未申請', html)

    def test_salary_detail_still_flags_a_day_nobody_applied_for(self):
        html = self.client.get(
            f'/dashboard/salary/{self.emp.pk}/detail/?year=2026&month=11'
        ).content.decode()
        self.assertIn('未申請', html)
        self.assertIn('代為核准', html)        # 不是在審誰的申請，講清楚
        self.assertNotIn('員工已申請', html)

    def test_nav_badge_counts_overtime_and_disputes(self):
        """紅點不動的話，老闆不會知道有人送了東西進來"""
        from attendance.models import AttendanceDispute
        resp = self.client.get('/dashboard/pending/')
        self.assertEqual(resp.context['pending_counts']['total'], 0)

        self._pending()
        AttendanceDispute.objects.create(
            employee=self.emp, date=self.d, message='那天忘記打下班卡')
        counts = self.client.get('/dashboard/pending/').context['pending_counts']
        self.assertEqual(counts['overtime_requests'], 1)
        self.assertEqual(counts['disputes'], 1)
        self.assertEqual(counts['total'], 2)

    # --- 待處理事項 ---

    def test_pending_items_points_at_the_overtime_review_page(self):
        """加班與異議搬去專屬頁了，這裡只留一張帶數字的入口卡"""
        self._pending()
        resp = self.client.get('/dashboard/pending/')
        self.assertEqual(resp.status_code, 200)
        self.assertIn(self.emp, [r.employee for r in resp.context['pending_overtime']])
        self.assertContains(resp, '/dashboard/overtime/')
        self.assertContains(resp, '待審核 1')

    def test_approve_marks_it_approved_and_pays_the_premium(self):
        from attendance.dashboard_views.base import calculate_salary
        req = self._pending()
        before = calculate_salary(self.emp, 2026, 11, live=True)['overtime']
        self.assertEqual(before, 0)

        resp = self.client.post(f'/dashboard/overtime/{req.pk}/approve/')
        self.assertEqual(resp.status_code, 302)
        req.refresh_from_db()
        self.assertEqual(req.status, self.OvertimeRequest.STATUS_APPROVED)
        self.assertIsNotNone(req.processed_at)

        after = calculate_salary(self.emp, 2026, 11, live=True)['overtime']
        self.assertEqual(after, round(200 * 1 * 4 / 3))

    def test_deny_keeps_the_single_rate_pay(self):
        from attendance.dashboard_views.base import calculate_salary
        req = self._pending()
        self.client.post(f'/dashboard/overtime/{req.pk}/deny/')
        req.refresh_from_db()
        self.assertEqual(req.status, self.OvertimeRequest.STATUS_DENIED)

        r = calculate_salary(self.emp, 2026, 11, live=True)
        self.assertEqual(r['overtime'], 0)
        # 10 小時工時全部照 ×1 給，不是只給 8 小時
        self.assertEqual(r['base'], round(600 / 60 * 200))

    def test_approve_on_locked_month_is_refused_not_silently_stored(self):
        """鎖定月份的金額是凍結的，存下去只會讓人以為改好了。"""
        from attendance.models import PayrollRecord
        PayrollRecord.objects.create(employee=self.emp, year=2026, month=11,
                                     locked=True)
        req = self._pending()
        resp = self.client.post(f'/dashboard/overtime/{req.pk}/approve/',
                                follow=True)
        msgs = [str(m) for m in resp.context['messages']]
        self.assertTrue(any('解鎖' in m for m in msgs), msgs)
        req.refresh_from_db()
        self.assertEqual(req.status, self.OvertimeRequest.STATUS_PENDING)

    # --- 薪資明細逐筆決定 ---

    def test_salary_detail_flags_the_unapplied_overtime(self):
        resp = self.client.get(
            f'/dashboard/salary/{self.emp.pk}/detail/?year=2026&month=11')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['unapplied_overtime_days'], [self.d])
        self.assertContains(resp, '未申請')

    def test_decide_approve_creates_an_admin_sourced_request(self):
        from attendance.dashboard_views.base import calculate_salary
        resp = self.client.post(
            f'/dashboard/salary/{self.emp.pk}/overtime/decide/',
            {'date': '2026-11-03', 'action': 'approve'})
        self.assertEqual(resp.status_code, 302)
        req = self.OvertimeRequest.objects.get(employee=self.emp, date=self.d)
        self.assertEqual(req.status, self.OvertimeRequest.STATUS_APPROVED)
        self.assertEqual(req.source, 'admin')
        self.assertEqual(req.minutes, 120)
        # 前 2 小時 ×4/3
        self.assertEqual(calculate_salary(self.emp, 2026, 11, live=True)['overtime'],
                         round(200 * 2 * 4 / 3))

    def test_decide_deny_stops_the_red_flag_without_touching_the_money(self):
        from attendance.dashboard_views.base import calculate_salary
        before = calculate_salary(self.emp, 2026, 11, live=True)
        self.client.post(f'/dashboard/salary/{self.emp.pk}/overtime/decide/',
                         {'date': '2026-11-03', 'action': 'deny'})
        resp = self.client.get(
            f'/dashboard/salary/{self.emp.pk}/detail/?year=2026&month=11')
        self.assertEqual(resp.context['unapplied_overtime_days'], [])

        # 「不計」只是不再標紅，10 小時工時仍照 ×1 全額給付
        after = calculate_salary(self.emp, 2026, 11, live=True)
        self.assertEqual(after['base'], before['base'])
        self.assertEqual(after['total'], before['total'])
        self.assertEqual(after['base'], round(600 / 60 * 200))

    def test_decide_rejects_a_day_without_overtime(self):
        resp = self.client.post(
            f'/dashboard/salary/{self.emp.pk}/overtime/decide/',
            {'date': '2026-11-10', 'action': 'approve'}, follow=True)
        self.assertFalse(self.OvertimeRequest.objects.filter(
            employee=self.emp, date=date(2026, 11, 10)).exists())
        msgs = [str(m) for m in resp.context['messages']]
        self.assertTrue(any('沒有超時' in m for m in msgs), msgs)

    def test_decide_rejects_a_bad_date(self):
        resp = self.client.post(
            f'/dashboard/salary/{self.emp.pk}/overtime/decide/',
            {'date': 'oops', 'action': 'approve'})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.OvertimeRequest.objects.count(), 0)

    # --- 補申請窗口 ---

    def test_window_toggle_opens_then_closes(self):
        self.client.post('/dashboard/overtime/window/toggle/',
                         {'year': 2026, 'month': 11})
        win = self.Window.objects.get(year=2026, month=11)
        self.assertTrue(win.is_open)

        self.client.post('/dashboard/overtime/window/toggle/',
                         {'year': 2026, 'month': 11})
        win.refresh_from_db()
        self.assertFalse(win.is_open)
        self.assertIsNotNone(win.closed_at)

    def test_salary_page_shows_the_window_state(self):
        resp = self.client.get('/dashboard/salary/?year=2026&month=11')
        self.assertFalse(resp.context['overtime_window_open'])
        self.assertContains(resp, '開放本月補申請')

        self.Window.objects.create(year=2026, month=11, is_open=True)
        resp = self.client.get('/dashboard/salary/?year=2026&month=11')
        self.assertTrue(resp.context['overtime_window_open'])
        self.assertContains(resp, '關閉補申請')

    def test_window_toggle_needs_admin_or_finance(self):
        self.client.logout()
        User.objects.create_user(username='plain_ov', password='pass12345')
        self.client.login(username='plain_ov', password='pass12345')
        resp = self.client.post('/dashboard/overtime/window/toggle/',
                                {'year': 2026, 'month': 11})
        self.assertNotEqual(resp.status_code, 302)
        self.assertEqual(self.Window.objects.count(), 0)


class LoginPageTest(TestCase):
    """登入頁：改版後表單仍要能用"""

    def setUp(self):
        cache.clear()
        User.objects.create_user(username='boss_login', password='pass12345',
                                 is_staff=True, is_superuser=True)

    def test_page_renders(self):
        resp = self.client.get('/accounts/login/')
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, 'registration/login.html')
        # 欄位名稱是 Django AuthenticationForm 認的那兩個，改版不能動到
        self.assertContains(resp, 'name="username"')
        self.assertContains(resp, 'name="password"')
        self.assertContains(resp, 'csrfmiddlewaretoken')

    def test_branding_is_present(self):
        resp = self.client.get('/accounts/login/')
        self.assertContains(resp, 'aria-label="ZX"')      # 內嵌的 ZX 字標
        self.assertContains(resp, 'img/zx.svg')           # favicon
        self.assertContains(resp, '政旭汽車材料行')
        # 背景照片：桌機橫幅、手機直幅各一張
        self.assertContains(resp, 'img/car-wide.webp')
        self.assertContains(resp, 'img/car-tall.webp')

    def test_timeout_notice_only_shows_with_the_flag(self):
        self.assertNotContains(self.client.get('/accounts/login/'), '已自動登出')
        self.assertContains(self.client.get('/accounts/login/?timeout=1'), '已自動登出')

    def test_timeout_notice_quotes_the_configured_limit(self):
        # 文案裡的分鐘數是從 ADMIN_SESSION_IDLE_SECONDS 算的，改設定不會說謊
        from django.conf import settings as _s
        minutes = _s.ADMIN_SESSION_IDLE_SECONDS // 60
        resp = self.client.get('/accounts/login/?timeout=1')
        self.assertContains(resp, f'閒置超過 {minutes} 分鐘')
        self.assertEqual(resp.context['idle_minutes'], minutes)

    def test_valid_credentials_log_in(self):
        resp = self.client.post('/accounts/login/',
                                {'username': 'boss_login', 'password': 'pass12345'})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp['Location'], '/dashboard/')
        self.assertEqual(self.client.get('/dashboard/').status_code, 200)

    def test_bad_credentials_show_the_error(self):
        resp = self.client.post('/accounts/login/',
                                {'username': 'boss_login', 'password': 'nope'})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, '帳號或密碼錯誤')


class LiffOvertimeTest(TestCase):
    """LIFF 加班頁：整月一覽、勾選後一次送出"""

    def setUp(self):
        from datetime import time as _time
        from attendance.models import OvertimeRequest
        cache.clear()
        self.OvertimeRequest = OvertimeRequest
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='lo1', password='x',
                                          first_name='甲', last_name='李'),
            employee_id='LO1', department='外送', line_user_id='Uliff001',
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4,5')
        self.today = timezone.localdate()

    def _weekday_back(self, n):
        """往回第 n 個平日（避開週六日，那兩天日別不同）"""
        d, found = self.today, 0
        while True:
            d -= timedelta(days=1)
            if d.weekday() < 5:
                found += 1
                if found == n:
                    return d

    def _punch(self, d, out_h):
        """四張卡都打。只打上下班的話午休不會扣，工時就不是實際情境。"""
        for kind, hm in (('clock_in', (9, 0)), ('break_start', (12, 0)),
                         ('break_end', (13, 0)), ('clock_out', (out_h, 0))):
            AttendanceRecord.objects.create(
                employee=self.emp, record_type=kind,
                timestamp=timezone.make_aware(datetime(d.year, d.month, d.day, *hm)),
                latitude=0, longitude=0, is_valid=True, distance_meters=0)

    def _list(self, **kw):
        body = {'line_user_id': 'Uliff001', **kw}
        return self.client.post('/liff/overtime/list/', json.dumps(body),
                                content_type='application/json').json()

    def _submit(self, dates, uid='Uliff001'):
        return self.client.post(
            '/liff/overtime/submit/',
            json.dumps({'line_user_id': uid, 'dates': dates}),
            content_type='application/json').json()

    # --- 頁面 ---

    def test_page_renders(self):
        resp = self.client.get('/liff/overtime/')
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, 'liff/overtime.html')

    # --- 一覽 ---

    def test_unknown_line_user_is_rejected(self):
        r = self._list()
        self.assertTrue(r['ok'])
        r2 = self.client.post('/liff/overtime/list/',
                              json.dumps({'line_user_id': 'Unobody'}),
                              content_type='application/json').json()
        self.assertFalse(r2['ok'])
        self.assertIn('查無此員工', r2['error'])

    def test_list_only_returns_days_with_overtime(self):
        d1 = self._weekday_back(1)
        self._punch(d1, 20)            # 9-20 扣午休 = 10 小時 → 超時 2 小時
        d2 = self._weekday_back(2)
        self._punch(d2, 18)            # 9-18 扣午休 = 8 小時 → 沒有超時
        r = self._list(year=d1.year, month=d1.month)
        dates = [x['date'] for x in r['days']]
        self.assertIn(d1.isoformat(), dates)
        self.assertNotIn(d2.isoformat(), dates)

    
    def test_each_day_carries_status_and_whether_it_can_be_filed(self):
        d = self._weekday_back(1)
        self._punch(d, 20)
        row = [x for x in self._list(year=d.year, month=d.month)['days']
               if x['date'] == d.isoformat()][0]
        self.assertEqual(row['status'], 'none')
        self.assertTrue(row['can_file'])
        self.assertEqual(row['hm'], '2小時')

    def test_days_outside_the_window_are_listed_but_not_filable(self):
        # 70 天前一定過期：期限是次月 5 號，不管今天幾號都隔了兩個月以上。
        # 原本寫 20 天，月初跑會落在上個月（已過期）、月底跑落在當月
        # （還能申請），同一個測試會隨日期忽綠忽紅。
        d = self._weekday_back(70)
        self._punch(d, 20)
        rows = {x['date']: x for x in self._list(year=d.year, month=d.month)['days']}
        row = rows.get(d.isoformat())
        self.assertIsNotNone(row, rows)
        self.assertFalse(row['can_file'])
        self.assertIn('補申請', row['reason'])

    def test_settled_month_is_flagged_as_locked(self):
        from attendance.models import PayrollRecord
        d = self._weekday_back(1)
        self._punch(d, 20)
        PayrollRecord.objects.create(employee=self.emp, year=d.year,
                                     month=d.month, locked=True)
        r = self._list(year=d.year, month=d.month)
        self.assertTrue(r['locked'])
        self.assertFalse(r['days'][0]['can_file'])

    # --- 送出 ---

    def test_submitting_several_days_creates_one_request_each(self):
        d1, d2 = self._weekday_back(1), self._weekday_back(2)
        for d in (d1, d2):
            self._punch(d, 20)
        r = self._submit([d1.isoformat(), d2.isoformat()])
        self.assertTrue(r['ok'])
        self.assertEqual(len(r['created']), 2)
        self.assertEqual(self.OvertimeRequest.objects.count(), 2)
        self.assertEqual(
            set(self.OvertimeRequest.objects.values_list('source', flat=True)),
            {'line'})

    
    def test_minutes_come_from_the_punches_not_the_browser(self):
        d = self._weekday_back(1)
        self._punch(d, 20)                       # 打卡算出來是 2 小時
        r = self._submit([d.isoformat()])
        self.assertEqual(r['created'][0]['hm'], '2小時')
        self.assertEqual(self.OvertimeRequest.objects.get().minutes, 120)

    def test_out_of_range_days_are_rejected_with_a_reason(self):
        d = self._weekday_back(70)          # 一定過期，理由見上一個測試
        self._punch(d, 20)
        r = self._submit([d.isoformat()])
        self.assertEqual(r['created'], [])
        self.assertIn('補申請', r['rejected'][0]['reason'])
        self.assertEqual(self.OvertimeRequest.objects.count(), 0)

    
    def test_days_without_overtime_are_rejected(self):
        d = self._weekday_back(1)
        self._punch(d, 18)                       # 扣午休剛好 8 小時
        r = self._submit([d.isoformat()])
        self.assertEqual(r['created'], [])
        self.assertIn('沒有加班時數', r['rejected'][0]['reason'])

    
    def test_resubmitting_the_same_day_is_rejected(self):
        d = self._weekday_back(1)
        self._punch(d, 20)
        self._submit([d.isoformat()])
        r = self._submit([d.isoformat()])
        self.assertEqual(r['created'], [])
        self.assertIn('已經申請過', r['rejected'][0]['reason'])
        self.assertEqual(self.OvertimeRequest.objects.count(), 1)

    def test_empty_selection_is_rejected(self):
        self.assertFalse(self._submit([])['ok'])

    
    def test_submit_from_unknown_line_user_creates_nothing(self):
        d = self._weekday_back(1)
        self._punch(d, 20)
        r = self._submit([d.isoformat()], uid='Unobody')
        self.assertFalse(r['ok'])
        self.assertEqual(self.OvertimeRequest.objects.count(), 0)


class OvertimeBatchNotifyTest(TestCase):
    """一次送多天時，老闆只收到一張彙總卡，而且可以一鍵全部同意"""

    def setUp(self):
        from datetime import time as _time
        from attendance.models import OvertimeRequest
        cache.clear()
        self.OvertimeRequest = OvertimeRequest
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='bn1', password='x',
                                          first_name='乙', last_name='吳'),
            employee_id='BN1', department='外送', line_user_id='Ubatch1',
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4,5')

    def _reqs(self, n):
        from attendance.models import OvertimeRequest
        base = date(2026, 11, 2)
        return [OvertimeRequest.objects.create(
            employee=self.emp, date=base + timedelta(days=i), day_class='平日',
            detected_minutes=120, minutes=120, source='line') for i in range(n)]

    @override_settings(MANAGER_LINE_USER_ID='Uboss')
    @patch('attendance.utils.line_push.push')
    def test_several_days_send_one_card_not_many(self, mock_push):
        from attendance import line_overtime
        line_overtime.notify_manager_batch(self._reqs(3))
        self.assertEqual(mock_push.call_count, 1)

    @override_settings(MANAGER_LINE_USER_ID='Uboss')
    @patch('attendance.utils.line_push.push')
    def test_single_day_still_uses_the_plain_card(self, mock_push):
        from attendance import line_overtime
        reqs = self._reqs(1)
        line_overtime.notify_manager_batch(reqs)
        self.assertEqual(mock_push.call_count, 1)
        # 單筆走原本那張附同意／拒絕的卡，postback 會帶 pk
        sent = str(mock_push.call_args)
        self.assertIn(f'ot_approve&pk={reqs[0].pk}', sent)

    @override_settings(MANAGER_LINE_USER_ID='Uboss')
    @patch('attendance.utils.line_push.push')
    def test_batch_key_resolves_back_to_every_request(self, mock_push):
        from attendance import line_overtime
        reqs = self._reqs(4)
        key = line_overtime.stash_batch(reqs)
        self.assertEqual(sorted(line_overtime.pop_batch(key)),
                         sorted(r.pk for r in reqs))

    @override_settings(MANAGER_LINE_USER_ID='Uboss')
    @patch('attendance.line_overtime.notify_employee')
    @patch('attendance.utils.line_push.push')
    def test_approve_all_postback_approves_every_pending_one(self, mock_push, mock_notify):
        from attendance import line_overtime
        from attendance.models import OvertimeRequest
        reqs = self._reqs(3)
        # 其中一筆先被拒絕，全部同意不該把它翻回來
        reqs[2].status = OvertimeRequest.STATUS_DENIED
        reqs[2].save(update_fields=['status'])
        key = line_overtime.stash_batch(reqs)

        with patch('attendance.views.ApiClient'), patch('attendance.views.MessagingApi'):
            from attendance.views import handle_postback
            ev = type('E', (), {
                'source': type('S', (), {'user_id': 'Uboss'})(),
                'postback': type('P', (), {'data': f'action=ot_approve_all&b={key}',
                                           'params': {}})(),
                'reply_token': 'tok',
            })()
            handle_postback(ev)

        reqs[0].refresh_from_db(); reqs[1].refresh_from_db(); reqs[2].refresh_from_db()
        self.assertEqual(reqs[0].status, OvertimeRequest.STATUS_APPROVED)
        self.assertEqual(reqs[1].status, OvertimeRequest.STATUS_APPROVED)
        self.assertEqual(reqs[2].status, OvertimeRequest.STATUS_DENIED)
        self.assertEqual(mock_notify.call_count, 2)


class AttendanceDisputeTest(TestCase):
    """工時異議：員工反映打卡不對，老闆去補正"""

    def setUp(self):
        from datetime import time as _time
        from attendance.models import AttendanceDispute
        cache.clear()
        self.Dispute = AttendanceDispute
        User.objects.create_user(username='boss_dp', password='pass12345',
                                 is_staff=True, is_superuser=True)
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='dp1', password='x',
                                          first_name='丙', last_name='張'),
            employee_id='DP1', department='外送', line_user_id='Udisp1',
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4,5')
        self.today = timezone.localdate()
        self.d = self.today - timedelta(days=2)

    def _send(self, **kw):
        body = {'line_user_id': 'Udisp1', 'date': self.d.isoformat(),
                'message': '那天做到 21:00 才走，但忘記打下班卡', **kw}
        return self.client.post('/liff/overtime/dispute/', json.dumps(body),
                                content_type='application/json').json()

    # --- 員工端 ---

    def test_dispute_is_recorded(self):
        r = self._send()
        self.assertTrue(r['ok'])
        dp = self.Dispute.objects.get()
        self.assertEqual(dp.employee, self.emp)
        self.assertEqual(dp.date, self.d)
        self.assertEqual(dp.status, self.Dispute.STATUS_PENDING)

    def test_a_day_with_no_punches_can_still_be_disputed(self):
        """忘記打下班卡那天工時算 0、不會出現在加班清單上，正是最需要反映的"""
        self.assertFalse(AttendanceRecord.objects.filter(employee=self.emp).exists())
        self.assertTrue(self._send()['ok'])

    def test_too_short_a_message_is_rejected(self):
        r = self._send(message='錯了')
        self.assertFalse(r['ok'])
        self.assertEqual(self.Dispute.objects.count(), 0)

    def test_future_date_is_rejected(self):
        r = self._send(date=(self.today + timedelta(days=1)).isoformat())
        self.assertFalse(r['ok'])
        self.assertIn('還沒到', r['error'])

    def test_very_old_date_is_rejected(self):
        r = self._send(date=(self.today - timedelta(days=200)).isoformat())
        self.assertFalse(r['ok'])
        self.assertIn('三個月', r['error'])

    def test_second_pending_dispute_on_the_same_day_is_rejected(self):
        self._send()
        r = self._send()
        self.assertFalse(r['ok'])
        self.assertIn('已經提過', r['error'])
        self.assertEqual(self.Dispute.objects.count(), 1)

    def test_resolved_day_can_be_disputed_again(self):
        self._send()
        dp = self.Dispute.objects.get()
        dp.status = self.Dispute.STATUS_RESOLVED
        dp.save(update_fields=['status'])
        self.assertTrue(self._send()['ok'])
        self.assertEqual(self.Dispute.objects.count(), 2)

    def test_unknown_line_user_cannot_file(self):
        r = self._send(line_user_id='Unobody')
        self.assertFalse(r['ok'])
        self.assertEqual(self.Dispute.objects.count(), 0)

    def test_month_view_carries_the_employees_disputes(self):
        from attendance.utils import overtime
        self._send()
        v = overtime.month_view(self.emp, self.d.year, self.d.month)
        self.assertEqual(len(v['disputes']), 1)
        self.assertEqual(v['disputes'][0]['status'], 'pending')

    # --- 老闆端 ---

    def test_pending_items_lists_it_with_that_days_punches(self):
        self._send()
        AttendanceRecord.objects.create(
            employee=self.emp, record_type='clock_in',
            timestamp=timezone.make_aware(datetime(self.d.year, self.d.month, self.d.day, 9, 0)),
            latitude=0, longitude=0, is_valid=True, distance_meters=0)
        self.client.login(username='boss_dp', password='pass12345')
        resp = self.client.get('/dashboard/pending/')
        self.assertEqual(resp.status_code, 200)
        dp = resp.context['pending_disputes'][0]
        slots = {p['key']: p['time'] for p in dp.punches}
        self.assertEqual(slots['clock_in'], '09:00')
        self.assertIsNone(slots['clock_out'])        # 缺的那張要看得出來
        self.assertContains(resp, '工時異議')

    @patch('attendance.utils.line_push.push')
    def test_resolving_notifies_the_employee_with_the_reply(self, mock_push):
        self._send()
        dp = self.Dispute.objects.get()
        self.client.login(username='boss_dp', password='pass12345')
        resp = self.client.post(f'/dashboard/dispute/{dp.pk}/handle/',
                                {'action': 'resolve', 'reply': '已補上下班卡'})
        self.assertEqual(resp.status_code, 302)
        dp.refresh_from_db()
        self.assertEqual(dp.status, self.Dispute.STATUS_RESOLVED)
        self.assertEqual(dp.reply, '已補上下班卡')
        self.assertIsNotNone(dp.handled_at)
        self.assertIn('已補上下班卡', str(mock_push.call_args))

    @patch('attendance.utils.line_push.push')
    def test_dismissing_works_and_cannot_be_redone(self, mock_push):
        self._send()
        dp = self.Dispute.objects.get()
        self.client.login(username='boss_dp', password='pass12345')
        self.client.post(f'/dashboard/dispute/{dp.pk}/handle/', {'action': 'dismiss'})
        dp.refresh_from_db()
        self.assertEqual(dp.status, self.Dispute.STATUS_DISMISSED)

        resp = self.client.post(f'/dashboard/dispute/{dp.pk}/handle/',
                                {'action': 'resolve'}, follow=True)
        dp.refresh_from_db()
        self.assertEqual(dp.status, self.Dispute.STATUS_DISMISSED)
        self.assertTrue(any('處理過' in str(m) for m in resp.context['messages']))

    def test_handling_needs_admin_or_finance(self):
        self._send()
        dp = self.Dispute.objects.get()
        User.objects.create_user(username='plain_dp', password='pass12345')
        self.client.login(username='plain_dp', password='pass12345')
        resp = self.client.post(f'/dashboard/dispute/{dp.pk}/handle/',
                                {'action': 'resolve'})
        self.assertNotEqual(resp.status_code, 302)
        dp.refresh_from_db()
        self.assertEqual(dp.status, self.Dispute.STATUS_PENDING)


class OvertimeFilingThresholdTest(TestCase):
    """申請門檻：超過 30 分鐘才值得走申請流程。

    門檻以下不是不給錢 —— 時數照樣 ×1 計入底薪，只是不能申請加成、
    薪資明細也不標紅。這組測試最重要的是守住「錢不能少給」。
    """

    def setUp(self):
        from datetime import time as _time
        from attendance.models import OvertimeRequest
        cache.clear()
        self.OvertimeRequest = OvertimeRequest
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='th1', password='x',
                                          first_name='丁', last_name='黃'),
            employee_id='TH1', department='外送', line_user_id='Uthr1',
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4,5')
        self.today = timezone.localdate()

    def _weekday_back(self, n):
        d, found = self.today, 0
        while True:
            d -= timedelta(days=1)
            if d.weekday() < 5:
                found += 1
                if found == n:
                    return d

    def _work(self, d, out_h, out_m=0):
        """打滿四張卡。9:00 上班、午休一小時，所以超時 = 下班 − 18:00。"""
        for kind, hm in (('clock_in', (9, 0)), ('break_start', (12, 0)),
                         ('break_end', (13, 0)), ('clock_out', (out_h, out_m))):
            AttendanceRecord.objects.create(
                employee=self.emp, record_type=kind,
                timestamp=timezone.make_aware(datetime(d.year, d.month, d.day, *hm)),
                latitude=0, longitude=0, is_valid=True, distance_meters=0)

    # --- 邊界 ---

    def test_boundary_is_strictly_more_than_thirty(self):
        from attendance.utils import payroll as pr
        self.assertFalse(pr.worth_filing(29))
        self.assertFalse(pr.worth_filing(30))      # 「超過」半小時，30 分整不算
        self.assertTrue(pr.worth_filing(31))

    def test_thirty_one_minutes_is_offered_but_thirty_is_not(self):
        from attendance.utils import overtime
        d31 = self._weekday_back(1)
        self._work(d31, 18, 31)
        d30 = self._weekday_back(2)
        self._work(d30, 18, 30)
        offered = {x['date'] for x in overtime.filable_days(self.emp)}
        self.assertIn(d31, offered)
        self.assertNotIn(d30, offered)

    @override_settings(OVERTIME_MIN_MINUTES=0)
    def test_threshold_can_be_turned_off(self):
        from attendance.utils import overtime
        d = self._weekday_back(1)
        self._work(d, 18, 20)
        self.assertIn(d, {x['date'] for x in overtime.filable_days(self.emp)})

    # --- 錢不能少給（最關鍵）---

    def test_below_threshold_minutes_are_still_paid_at_single_rate(self):
        from attendance.dashboard_views.base import calculate_salary
        d = date(2026, 11, 3)                      # 週二，平日
        self._work(d, 18, 20)                      # 超時 20 分，未達門檻
        r = calculate_salary(self.emp, 2026, 11, live=True)

        self.assertEqual(r['overtime'], 0)                     # 沒有加成
        # 但 8 小時 20 分一分鐘都沒少：500 分 × (200/60)
        self.assertEqual(r['base'], round(500 / 60 * 200))
        self.assertEqual(r['work_minutes'], 500)

    def test_amount_invariant_still_holds_below_threshold(self):
        from attendance.dashboard_views.base import calculate_salary
        self._work(date(2026, 11, 3), 18, 20)      # 未達門檻
        self._work(date(2026, 11, 4), 20, 0)       # 超時 2 小時，達門檻
        r = calculate_salary(self.emp, 2026, 11, live=True)
        self.assertEqual(sum(x['amount'] for x in r['day_detail']),
                         r['base'] + r['overtime'])

    def test_below_threshold_days_are_not_flagged_for_the_boss(self):
        from attendance.dashboard_views.base import calculate_salary
        small, big = date(2026, 11, 3), date(2026, 11, 4)
        self._work(small, 18, 20)
        self._work(big, 20, 0)
        r = calculate_salary(self.emp, 2026, 11, live=True)
        self.assertEqual(r['unapplied_overtime_days'], [big])

        rows = {x['date']: x for x in r['day_detail']}
        self.assertFalse(rows[small]['ot_flagged'])
        self.assertEqual(rows[small]['ot_unapplied_minutes'], 20)  # 數字仍在
        self.assertTrue(rows[big]['ot_flagged'])

    def test_leftover_after_partial_approval_stops_being_flagged(self):
        from attendance.dashboard_views.base import calculate_salary
        d = date(2026, 11, 3)
        self._work(d, 20, 0)                       # 超時 120 分
        self.OvertimeRequest.objects.create(
            employee=self.emp, date=d, day_class='平日',
            detected_minutes=120, minutes=95, source='admin',
            status=self.OvertimeRequest.STATUS_APPROVED,
            processed_at=timezone.now())           # 只核准 95 分，剩 25 分
        r = calculate_salary(self.emp, 2026, 11, live=True)
        row = r['day_detail'][0]
        self.assertEqual(row['ot_unapplied_minutes'], 25)
        self.assertFalse(row['ot_flagged'])
        self.assertEqual(r['unapplied_overtime_days'], [])

    # --- 送出端 ---

    
    def test_liff_submit_is_blocked_with_a_reason(self):
        d = self._weekday_back(1)
        self._work(d, 18, 20)
        r = self.client.post(
            '/liff/overtime/submit/',
            json.dumps({'line_user_id': 'Uthr1', 'dates': [d.isoformat()]}),
            content_type='application/json').json()
        self.assertEqual(r['created'], [])
        reason = r['rejected'][0]['reason']
        self.assertIn('未滿 30 分鐘', reason)
        # 擋下來的理由一定要講「還是會給錢」，否則員工會以為時數被吃掉
        self.assertIn('仍會照常計薪', reason)
        self.assertEqual(self.OvertimeRequest.objects.count(), 0)

    @override_settings(LIFF_OVERTIME_ID='liff-thr')
    def test_line_cannot_submit_at_all_any_more(self):
        """申請搬到網頁後，LINE 這條路不該還能建立申請（含繞過門檻）"""
        from attendance import line_overtime, line_ui
        d = self._weekday_back(1)
        self._work(d, 20, 0)                       # 超時 120 分，門檻擋不住
        line_ui.set_draft('ot', 'Uthr1', {'date': d.isoformat()})
        msgs = line_overtime.handle_postback(
            self.emp, 'Uthr1', 'ot_submit', {}, {})
        self.assertIn('改到網頁', msgs[0].text)
        self.assertEqual(self.OvertimeRequest.objects.count(), 0)

    # --- 員工看得到原因 ---

    
    def test_month_view_still_lists_it_with_the_reason(self):
        from attendance.utils import overtime
        d = self._weekday_back(1)                  # 要在期限內，否則先擋在期限那關
        self._work(d, 18, 20)
        row = [x for x in overtime.month_view(self.emp, d.year, d.month)['days']
               if x['date'] == d.isoformat()][0]
        self.assertFalse(row['can_file'])
        self.assertIn('未滿 30 分鐘', row['reason'])
        self.assertIn('照常計薪', row['reason'])       # 別讓員工以為被吃掉

    def test_expiry_reason_wins_over_the_threshold_one(self):
        """過期又未達門檻時，先講過期 —— 那是員工比較需要知道的。"""
        from attendance.utils import overtime
        d = self._weekday_back(45)          # 兩個月前，次月 5 號早就過了
        self._work(d, 18, 20)
        row = [x for x in overtime.month_view(self.emp, d.year, d.month)['days']
               if x['date'] == d.isoformat()][0]
        self.assertIn('截止', row['reason'])

    def test_no_days_reason_explains_the_threshold(self):
        from attendance.utils import overtime
        self._work(self.today - timedelta(days=1), 18, 20)
        self.assertIn('未滿 30 分鐘', overtime.no_days_reason(self.emp))


class HolidayShiftTest(TestCase):
    """國定假日調移（§37）：假日挪到別天，錢跟著日別走

    2026/11 的設定：11/12（四）是國定假日，員工週一到週五上班。
    調到 11/19（四）放。
    """

    def setUp(self):
        from datetime import time as _time
        from attendance.models import Holiday
        cache.clear()
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='hs1', first_name='移', last_name='調'),
            employee_id='HS1', department='內勤',
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4')
        self.src = date(2026, 11, 12)          # 週四，國定假日
        self.dst = date(2026, 11, 19)          # 週四，一般工作日
        Holiday.objects.create(date=self.src, name='測試假日')
        self.today = date(2026, 11, 2)

    def _work(self, d, out_h=18, out_m=0):
        for kind, hm in (('clock_in', (9, 0)), ('break_start', (12, 0)),
                         ('break_end', (13, 0)), ('clock_out', (out_h, out_m))):
            AttendanceRecord.objects.create(
                employee=self.emp, record_type=kind,
                timestamp=timezone.make_aware(datetime(d.year, d.month, d.day, *hm)),
                latitude=0, longitude=0, is_valid=True, distance_meters=0)

    def _approve(self):
        from attendance.utils import holiday_shift as hs
        shift, msg = hs.apply_for(self.emp, self.src, self.dst, today=self.today)
        self.assertIsNotNone(shift, msg)
        ok, _m = hs.decide(shift, True, actor=None)
        self.assertTrue(ok)
        return shift

    def _cls(self, d):
        from attendance.utils import payroll
        return payroll.overtime_minutes(self.emp, d)[0]

    # --- 日別 ---

    def test_before_approval_nothing_moves(self):
        self.assertEqual(self._cls(self.src), '國定假日')
        self.assertEqual(self._cls(self.dst), '平日')

    def test_after_approval_the_two_days_swap(self):
        self._approve()
        self.assertEqual(self._cls(self.src), '平日')
        self.assertEqual(self._cls(self.dst), '國定假日')

    def test_a_pending_request_does_not_move_anything_yet(self):
        from attendance.utils import holiday_shift as hs
        hs.apply_for(self.emp, self.src, self.dst, today=self.today)
        self.assertEqual(self._cls(self.src), '國定假日')
        self.assertEqual(self._cls(self.dst), '平日')

    def test_denied_leaves_the_holiday_alone(self):
        from attendance.utils import holiday_shift as hs
        shift, _ = hs.apply_for(self.emp, self.src, self.dst, today=self.today)
        hs.decide(shift, False, actor=None)
        self.assertEqual(self._cls(self.src), '國定假日')

    # --- 錢 ---

    def test_working_the_moved_holiday_is_paid_as_a_normal_day(self):
        """調移之後那天就是平日：8 小時沒有加班費"""
        from attendance.dashboard_views.base import calculate_salary
        self._approve()
        self._work(self.src)                      # 9-18，扣午休 8 小時
        r = calculate_salary(self.emp, 2026, 11, live=True)
        row = [x for x in r['day_detail'] if x['date'] == self.src][0]
        self.assertEqual(row['cls'], '平日')
        self.assertEqual(row['base_amount'], 1600)
        self.assertEqual(row['ot_amount'], 0)

    def test_without_the_shift_the_same_day_would_be_doubled(self):
        """對照：沒調移的話同樣 8 小時是 §39 加倍"""
        from attendance.dashboard_views.base import calculate_salary
        from attendance.models import OvertimeRequest
        from attendance.utils import payroll
        self._work(self.src)
        cls, minutes = payroll.overtime_minutes(self.emp, self.src)
        OvertimeRequest.objects.create(
            employee=self.emp, date=self.src, day_class=cls,
            detected_minutes=minutes, minutes=minutes, source='admin',
            status=OvertimeRequest.STATUS_APPROVED, processed_at=timezone.now())
        r = calculate_salary(self.emp, 2026, 11, live=True)
        row = [x for x in r['day_detail'] if x['date'] == self.src][0]
        self.assertEqual(row['cls'], '國定假日')
        self.assertEqual(row['ot_amount'], 8 * 200 * 2)

    def test_working_the_swap_day_is_doubled(self):
        """調休日被排班的話是 §39 加倍 —— 錢沒少，但假沒放到"""
        from attendance.models import OvertimeRequest
        from attendance.utils import payroll
        self._approve()
        self._work(self.dst)
        cls, minutes = payroll.overtime_minutes(self.emp, self.dst)
        self.assertEqual(cls, '國定假日')
        self.assertEqual(minutes, 480)            # 整日都算加班時數

    # --- 規則 ---

    def test_target_must_be_a_working_day(self):
        from attendance.utils import holiday_shift as hs
        sat = date(2026, 11, 21)
        ok, reason = hs.can_target(self.emp, self.src, sat, self.today)
        self.assertFalse(ok)
        self.assertIn('本來就不用上班', reason)

    def test_target_cannot_be_past_the_deadline(self):
        from attendance.utils import holiday_shift as hs
        ok, reason = hs.can_target(self.emp, self.src, date(2027, 3, 4), self.today)
        self.assertFalse(ok)
        self.assertIn('最晚', reason)

    def test_deadline_is_two_months_out(self):
        from attendance.utils import holiday_shift as hs
        self.assertEqual(hs.deadline_for(self.src), date(2027, 1, 12))
        # 月底要收斂，不能跑出 2/31
        self.assertEqual(hs.deadline_for(date(2026, 12, 31)), date(2027, 2, 28))

    def test_cannot_move_a_holiday_twice(self):
        from attendance.utils import holiday_shift as hs
        self._approve()
        shift, msg = hs.apply_for(self.emp, self.src, date(2026, 11, 26),
                                  today=self.today)
        self.assertIsNone(shift)
        self.assertIn('已經申請過', msg)

    def test_a_locked_month_blocks_it(self):
        from attendance.models import PayrollRecord
        from attendance.utils import holiday_shift as hs
        PayrollRecord.objects.create(employee=self.emp, year=2026, month=11, locked=True)
        shift, msg = hs.apply_for(self.emp, self.src, self.dst, today=self.today)
        self.assertIsNone(shift)
        self.assertIn('鎖定', msg)

    def test_changing_the_swap_day_moves_the_holiday_with_it(self):
        from attendance.utils import holiday_shift as hs
        shift = self._approve()
        ok, _msg = hs.change_target(shift, date(2026, 11, 26), today=self.today)
        self.assertTrue(ok)
        self.assertEqual(self._cls(self.dst), '平日')
        self.assertEqual(self._cls(date(2026, 11, 26)), '國定假日')

    def test_a_swap_day_that_already_passed_cannot_be_changed(self):
        from attendance.utils import holiday_shift as hs
        shift = self._approve()
        ok, reason = hs.change_target(shift, date(2026, 11, 26),
                                      today=date(2026, 11, 20))
        self.assertFalse(ok)
        self.assertIn('已經過了', reason)

    def test_eligible_list_skips_holidays_on_a_day_off(self):
        """假日落在他本來就不上班的日子，沒有班可以調"""
        from attendance.models import Holiday
        from attendance.utils import holiday_shift as hs
        Holiday.objects.create(date=date(2026, 11, 22), name='週日假日')   # 週日
        got = {x['date'] for x in hs.eligible_holidays(self.emp, self.today)}
        self.assertIn(self.src, got)
        self.assertNotIn(date(2026, 11, 22), got)


class HolidayShiftLineEntryTest(TestCase):
    """員工怎麼走到調休頁

    功能做完了但沒有入口，員工就只有在老闆核准的那一瞬間摸得到按鈕。
    這裡釘住「打『調休』會拿到一張開得了網頁的卡」，以及卡片上那句話
    講的是他現在該知道的事。
    """

    def setUp(self):
        from datetime import time as _time
        cache.clear()
        self.uid = 'Uhs_entry'
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='hse1', first_name='口', last_name='入'),
            employee_id='HSE1', department='內勤', line_user_id=self.uid,
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4')
        self.today = timezone.localdate()

    def _weekday_ahead(self, n):
        d, found = self.today, 0
        while True:
            d += timedelta(days=1)
            if d.weekday() < 5:
                found += 1
                if found == n:
                    return d

    def _msg(self):
        from attendance.views import _process_message
        msgs = _process_message('調休', self.uid)
        self.assertEqual(len(msgs), 1)
        return str(msgs[0])

    @override_settings(LIFF_HOLIDAY_ID='2000000000-hs')
    def test_text_command_hands_over_a_link_to_the_page(self):
        self.assertIn('liff.line.me/2000000000-hs', self._msg())

    @override_settings(LIFF_HOLIDAY_ID='2000000000-hs')
    def test_card_counts_the_holidays_he_could_still_move(self):
        from attendance.models import Holiday
        Holiday.objects.create(date=self._weekday_ahead(10), name='測試假日')
        self.assertIn('1 天國定假日可以申請調移', self._msg())

    @override_settings(LIFF_HOLIDAY_ID='2000000000-hs')
    def test_card_warns_about_a_credit_he_has_not_taken(self):
        """手上有假沒休掉才是真正會過期的東西，卡片上要看得到到期日。"""
        from attendance.models import Holiday, HolidayShift
        src = self._weekday_ahead(3)
        Holiday.objects.create(date=src, name='測試假日')
        due = src + timedelta(days=60)
        HolidayShift.objects.create(
            employee=self.emp, source_date=src, target_date=None,
            deadline=due, status=HolidayShift.STATUS_APPROVED)
        text = self._msg()
        self.assertIn('手上有 1 天假還沒休', text)
        self.assertIn(f'{due.month}/{due.day} 到期', text)

    @override_settings(LIFF_HOLIDAY_ID='2000000000-hs')
    def test_nothing_to_do_still_opens_the_page(self):
        """沒事可做也讓他開得了網頁 —— 整月狀態在那邊看得到。"""
        text = self._msg()
        self.assertIn('沒有可以調移的國定假日', text)
        self.assertIn('liff.line.me', text)

    @override_settings(LIFF_HOLIDAY_ID='')
    def test_without_a_liff_id_it_says_so_instead_of_a_dead_button(self):
        self.assertIn('還沒設定好', self._msg())

    @override_settings(SITE_URL='https://example.com')
    def test_manager_card_links_straight_to_the_backend(self):
        """老闆那張卡原本掛 hs_open_pending，沒有人接，按了沒反應。"""
        from attendance import line_holiday
        from attendance.models import Holiday, HolidayShift
        src = self._weekday_ahead(3)
        Holiday.objects.create(date=src, name='測試假日')
        shift = HolidayShift.objects.create(
            employee=self.emp, source_date=src, target_date=self._weekday_ahead(8),
            deadline=src + timedelta(days=60))
        with override_settings(MANAGER_LINE_USER_ID='Uboss'), \
                patch('attendance.utils.line_push.push') as mock_push:
            line_holiday.notify_manager(shift)
        self.assertIn('https://example.com/dashboard/pending/',
                      str(mock_push.call_args))

    @override_settings(SITE_URL='http://localhost:8000')
    def test_no_button_rather_than_a_localhost_link(self):
        from attendance import line_holiday
        self.assertEqual(line_holiday._manager_footer(), [])

    @override_settings(SITE_URL='https://example.com')
    def test_stale_hs_button_in_the_chat_history_still_answers(self):
        """舊卡片翻得到，按下去不能毫無反應。"""
        sent = []
        with patch('attendance.views.ApiClient'), \
                patch('attendance.views.MessagingApi') as mock_api:
            mock_api.return_value.reply_message.side_effect = \
                lambda req: sent.append(str(req))
            from attendance.views import handle_postback
            handle_postback(type('E', (), {
                'source': type('S', (), {'user_id': 'Uboss'})(),
                'postback': type('P', (), {'data': 'action=hs_open_pending',
                                           'params': {}})(),
                'reply_token': 'tok',
            })())
        self.assertEqual(len(sent), 1)
        self.assertIn('https://example.com/dashboard/pending/', sent[0])


class HolidayShiftCreditTest(TestCase):
    """調休是一天「扣打」，不是預約

    期限內自由排、自由改、也可以先不排。真正要防的是「排定那天又來上班」：
    那天已經照 §39 加倍，錢沒少，但假沒放到 —— 不自動還、也不自動加錢，
    標出來讓老闆決定。
    """

    def setUp(self):
        from datetime import time as _time
        from attendance.models import Holiday
        cache.clear()
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='hc1', first_name='打', last_name='扣'),
            employee_id='HC1', department='內勤',
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4')
        self.src = date(2026, 11, 12)          # 週四，國定假日
        Holiday.objects.create(date=self.src, name='測試假日')
        self.today = date(2026, 11, 2)

    def _credit(self, target=None):
        from attendance.utils import holiday_shift as hs
        shift, msg = hs.apply_for(self.emp, self.src, target, today=self.today)
        self.assertIsNotNone(shift, msg)
        hs.decide(shift, True, actor=None)
        shift.refresh_from_db()
        return shift

    def _punch(self, d):
        for kind, hm in (('clock_in', (9, 0)), ('clock_out', (18, 0))):
            AttendanceRecord.objects.create(
                employee=self.emp, record_type=kind,
                timestamp=timezone.make_aware(datetime(d.year, d.month, d.day, *hm)),
                latitude=0, longitude=0, is_valid=True, distance_meters=0)

    # --- 扣打本身 ---

    def test_approving_an_unscheduled_credit_notifies_without_crashing(self):
        """沒排日期時通知不能去讀 target_date —— 綁了 LINE 的員工會炸"""
        from attendance.utils import holiday_shift as hs
        self.emp.line_user_id = 'Uhc'
        self.emp.save(update_fields=['line_user_id'])
        shift, _m = hs.apply_for(self.emp, self.src, None, today=self.today)
        with patch('attendance.utils.line_push.push') as pushed:
            ok, _msg = hs.decide(shift, True, actor=None)
        self.assertTrue(ok)
        text = str(pushed.call_args)
        self.assertIn('有一天假可以放', text)
        self.assertIn('1/12', text)            # 期限要講出來

    def test_a_credit_can_exist_without_a_date(self):
        shift = self._credit()
        self.assertIsNone(shift.target_date)
        self.assertEqual(shift.state(self.today), 'unscheduled')
        self.assertTrue(shift.is_open)

    def test_an_unscheduled_credit_does_not_make_any_day_a_holiday(self):
        """只有原本那天變上班日，還沒排的扣打不會讓別天變假日"""
        from attendance.utils import payroll
        self._credit()
        self.assertEqual(payroll.overtime_minutes(self.emp, self.src)[0], '平日')
        self.assertEqual(
            payroll.overtime_minutes(self.emp, date(2026, 11, 19))[0], '平日')

    def test_placing_it_later_makes_that_day_a_holiday(self):
        from attendance.utils import holiday_shift as hs, payroll
        shift = self._credit()
        ok, _m = hs.change_target(shift, date(2026, 11, 19), today=self.today)
        self.assertTrue(ok)
        self.assertEqual(
            payroll.overtime_minutes(self.emp, date(2026, 11, 19))[0], '國定假日')

    def test_it_can_be_unplaced_again(self):
        from attendance.utils import holiday_shift as hs, payroll
        shift = self._credit(date(2026, 11, 19))
        ok, _m = hs.change_target(shift, None, today=self.today)
        self.assertTrue(ok)
        shift.refresh_from_db()
        self.assertIsNone(shift.target_date)
        self.assertEqual(
            payroll.overtime_minutes(self.emp, date(2026, 11, 19))[0], '平日')

    def test_the_whole_two_month_window_is_available(self):
        from attendance.utils import holiday_shift as hs
        shift = self._credit()
        # 期限是 2027/1/12，1/7（週四）在範圍內
        ok, _m = hs.change_target(shift, date(2027, 1, 7), today=self.today)
        self.assertTrue(ok)
        # 1/14 已經超過
        ok2, reason = hs.change_target(shift, date(2027, 1, 14), today=self.today)
        self.assertFalse(ok2)
        self.assertIn('最晚', reason)

    # --- 排定日過了之後 ---

    def test_resting_on_the_day_closes_the_credit(self):
        from attendance.utils import holiday_shift as hs
        shift = self._credit(date(2026, 11, 19))
        rested, worked = hs.settle_elapsed(today=date(2026, 11, 20))
        self.assertEqual([s.pk for s in rested], [shift.pk])
        self.assertEqual(worked, [])
        shift.refresh_from_db()
        self.assertEqual(shift.used_on, date(2026, 11, 19))
        self.assertEqual(shift.state(date(2026, 11, 20)), 'used')
        self.assertFalse(shift.is_open)

    def test_working_that_day_leaves_it_open_for_the_boss(self):
        """不自動還、也不自動加錢 —— 標出來給老闆決定"""
        from attendance.utils import holiday_shift as hs
        shift = self._credit(date(2026, 11, 19))
        self._punch(date(2026, 11, 19))
        rested, worked = hs.settle_elapsed(today=date(2026, 11, 20))
        self.assertEqual(rested, [])
        self.assertEqual([s.pk for s in worked], [shift.pk])
        shift.refresh_from_db()
        self.assertIsNone(shift.used_on)       # 沒被自動結掉
        self.assertTrue(shift.is_open)
        self.assertIn(shift.pk,
                      [x.pk for x in hs.worked_on_swap_day(date(2026, 11, 20))])

    def test_boss_can_hand_the_day_back(self):
        from attendance.utils import holiday_shift as hs
        shift = self._credit(date(2026, 11, 19))
        self._punch(date(2026, 11, 19))
        hs.settle_elapsed(today=date(2026, 11, 20))
        ok, _m = hs.release(shift, actor=None)
        self.assertTrue(ok)
        shift.refresh_from_db()
        self.assertIsNone(shift.target_date)
        self.assertEqual(shift.state(date(2026, 11, 20)), 'unscheduled')

    def test_boss_can_call_it_taken(self):
        from attendance.utils import holiday_shift as hs
        shift = self._credit(date(2026, 11, 19))
        self._punch(date(2026, 11, 19))
        hs.settle_elapsed(today=date(2026, 11, 20))
        ok, _m = hs.mark_used(shift, actor=None)
        self.assertTrue(ok)
        shift.refresh_from_db()
        self.assertFalse(shift.is_open)

    # --- 逾期 ---

    def test_an_unused_credit_does_not_vanish_at_the_deadline(self):
        """期限過了也不會消失，也不會自動折現 —— 一直留著吵老闆"""
        from attendance.utils import holiday_shift as hs
        shift = self._credit()
        after = date(2027, 1, 20)              # 期限 1/12 之後
        self.assertEqual(shift.state(after), 'overdue')
        self.assertTrue(shift.is_open)
        overdue = hs.open_credits(after, overdue_only=True)
        self.assertEqual([s.pk for s in overdue], [shift.pk])

    def test_a_used_credit_stops_showing_up(self):
        from attendance.utils import holiday_shift as hs
        shift = self._credit(date(2026, 11, 19))
        hs.settle_elapsed(today=date(2026, 11, 20))
        self.assertEqual(hs.open_credits(date(2027, 1, 20), overdue_only=True), [])


class PunchEditPermissionTest(TestCase):
    """改打卡只有 superuser，其他人看得到改不了

    打卡是算錢的源頭 —— 改一個時間就改掉工時、加班、薪水。原本這些端點
    只有 @login_required，任何有帳號的員工都能改自己或別人的打卡。
    """

    def setUp(self):
        from datetime import time as _time
        from django.contrib.auth.models import Group
        cache.clear()
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='pe1', first_name='卡', last_name='打'),
            employee_id='PE1', department='內勤',
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4')
        self.d = date(2026, 11, 3)
        self.rec = AttendanceRecord.objects.create(
            employee=self.emp, record_type='clock_in',
            timestamp=timezone.make_aware(datetime(2026, 11, 3, 9, 0)),
            latitude=0, longitude=0, is_valid=True, distance_meters=0)

        User.objects.create_user('root', password='pass12345',
                                 is_staff=True, is_superuser=True)
        boss = User.objects.create_user('mgr', password='pass12345', is_staff=True)
        g, _ = Group.objects.get_or_create(name='admin')
        boss.groups.add(g)
        User.objects.create_user('worker', password='pass12345')

    def _as(self, who):
        c = Client()
        self.assertTrue(c.login(username=who, password='pass12345'))
        return c

    def _time_now(self):
        self.rec.refresh_from_db()
        return timezone.localtime(self.rec.timestamp).strftime('%H:%M')

    # --- 改 ---

    def test_superuser_can_edit(self):
        r = self._as('root').post(f'/reports/record/{self.rec.pk}/edit/', {'time': '10:30'})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()['ok'])
        self.assertEqual(self._time_now(), '10:30')

    def test_admin_group_cannot_edit(self):
        """admin 群組看得到薪資、審得了加班，但改不了打卡"""
        r = self._as('mgr').post(f'/reports/record/{self.rec.pk}/edit/', {'time': '10:30'})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self._time_now(), '09:00')

    def test_a_plain_employee_account_cannot_edit(self):
        r = self._as('worker').post(f'/reports/record/{self.rec.pk}/edit/', {'time': '10:30'})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self._time_now(), '09:00')

    def test_anonymous_is_redirected_not_allowed(self):
        r = Client().post(f'/reports/record/{self.rec.pk}/edit/', {'time': '10:30'})
        self.assertIn(r.status_code, (302, 403))
        self.assertEqual(self._time_now(), '09:00')

    # --- 刪 ---

    def test_admin_group_cannot_delete(self):
        r = self._as('mgr').post(f'/reports/record/{self.rec.pk}/delete/')
        self.assertEqual(r.status_code, 403)
        self.assertTrue(AttendanceRecord.objects.filter(pk=self.rec.pk).exists())

    def test_superuser_can_delete(self):
        r = self._as('root').post(f'/reports/record/{self.rec.pk}/delete/')
        self.assertEqual(r.status_code, 200)
        self.assertFalse(AttendanceRecord.objects.filter(pk=self.rec.pk).exists())

    # --- 補登 ---

    def test_admin_group_cannot_open_the_add_page(self):
        self.assertEqual(self._as('mgr').get('/dashboard/attendance/add-record/').status_code, 403)

    def test_admin_group_cannot_post_a_new_punch(self):
        before = AttendanceRecord.objects.count()
        r = self._as('mgr').post('/dashboard/attendance/add-record/', {
            'employee_id': self.emp.pk, 'date': '2026-11-03',
            'record_type': 'clock_out', 'time': '18:00'})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(AttendanceRecord.objects.count(), before)

    def test_admin_group_cannot_save_the_daily_sheet(self):
        """一次補四張的那頁：看得到，但存不進去"""
        c = self._as('mgr')
        self.assertEqual(
            c.get('/dashboard/attendance/daily-records/',
                  {'employee_id': self.emp.pk, 'date': '2026-11-03'}).status_code, 200)
        before = AttendanceRecord.objects.count()
        c.post('/dashboard/attendance/daily-records/', {
            'employee_id': self.emp.pk, 'date': '2026-11-03', 'clock_out': '18:00'})
        self.assertEqual(AttendanceRecord.objects.count(), before)

    # --- 畫面 ---

    def test_non_superuser_sees_the_times_but_no_edit_buttons(self):
        html = self._as('mgr').get(
            f'/dashboard/salary/{self.emp.pk}/detail/?year=2026&month=11').content.decode()
        self.assertIn('09:00', html)          # 看得到
        self.assertNotIn('openEdit(', html)   # 但沒有按鈕

    def test_superuser_still_gets_the_buttons(self):
        html = self._as('root').get(
            f'/dashboard/salary/{self.emp.pk}/detail/?year=2026&month=11').content.decode()
        self.assertIn('openEdit(', html)

    def test_the_weekly_grid_is_read_only_without_superuser(self):
        """週表的格子點得開（要看打卡），但存／刪的機關不能給他"""
        html = self._as('mgr').get('/reports/weekly/').content.decode()
        self.assertIn('const CAN_EDIT   = false', html)
        # 不解釋為什麼不能改 —— 沒有按鈕本來就看得出來
        self.assertNotIn('唯讀', html)

    def test_the_weekly_grid_is_editable_for_superuser(self):
        html = self._as('root').get('/reports/weekly/').content.decode()
        self.assertIn('const CAN_EDIT   = true', html)

    def test_the_report_page_hides_the_pencils(self):
        # 要選到人跟月份，逐日列表才會出現
        q = {'employee_id': self.emp.pk, 'year': 2026, 'month': 11}
        self.assertNotIn('onclick="openEdit(',
                         self._as('mgr').get('/reports/', q).content.decode())
        self.assertIn('onclick="openEdit(',
                      self._as('root').get('/reports/', q).content.decode())


class IdleTimeoutScopeTest(TestCase):
    """閒置逾時只能踢後台，不能波及員工端與刷卡機

    判斷依據是「這個瀏覽器有沒有帶後台 session」，不是「這個網址要不要
    登入」。老闆在店內電腦登過後台，半小時後那台機器上的刷卡全部變成
    302，而且是靜靜失敗的 —— 沒有人會發現打卡沒進去。
    """

    def setUp(self):
        cache.clear()
        User.objects.create_user('boss_it', password='pass12345',
                                 is_staff=True, is_superuser=True)

    def _stale_client(self):
        """登入後把 last_activity 調到很久以前。"""
        import time as _time
        from attendance.middleware import SESSION_KEY
        c = Client()
        self.assertTrue(c.login(username='boss_it', password='pass12345'))
        s = c.session
        s[SESSION_KEY] = int(_time.time()) - 99999
        s.save()
        return c

    def test_the_dashboard_still_gets_kicked_out(self):
        r = self._stale_client().get('/dashboard/')
        self.assertEqual(r.status_code, 302)
        self.assertIn('timeout=1', r['Location'])

    def test_liff_pages_are_not_redirected(self):
        self.assertEqual(
            self._stale_client().get('/liff/delivery/?task_id=1').status_code, 200)

    def test_liff_apis_are_not_redirected(self):
        r = self._stale_client().post(
            '/liff/delivery/complete/', json.dumps({}),
            content_type='application/json')
        self.assertEqual(r.status_code, 200)

    def test_the_rfid_kiosk_keeps_working(self):
        """店內電腦登過後台也不能讓刷卡變成 302"""
        r = self._stale_client().post('/dashboard/rfid/checkin/',
                                      {'rfid_uid': 'ABC123'})
        self.assertEqual(r.status_code, 200)

    def test_healthz_is_never_redirected(self):
        self.assertEqual(self._stale_client().get('/healthz').status_code, 200)

    def test_an_exempt_path_does_not_keep_the_session_alive(self):
        """看板一直輪詢的話，不能因此把老闆的 session 永遠續命"""
        import time as _time
        from attendance.middleware import SESSION_KEY
        c = self._stale_client()
        before = c.session[SESSION_KEY]
        c.get('/healthz')
        self.assertEqual(c.session.get(SESSION_KEY), before)
        # 後台一碰就該被踢
        self.assertEqual(c.get('/dashboard/').status_code, 302)


class DayTypePayDifferenceTest(TestCase):
    """四種日別的加班費差異 —— 工時一樣，金額差在日別。

    這等於「四種日別該給多少」的規格。任何一個數字變了都要能說出法源，
    所以金額寫死在這裡，不從程式反推。
    tools/sql/seed_daytype_demo.sql 產生的就是這組情境。
    """

    def setUp(self):
        from datetime import time as _time
        cache.clear()
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='dt1', first_name='型', last_name='日'),
            employee_id='DT1', department='外送',
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4')
        # 固定用 2026/11：平日 11/13(五)、休息日 11/14(六)、例假 11/15(日)、
        # 國定假日 11/12(四)、對照組 11/7(六)。寫死日期，測試才不會隨今天飄。
        self.year, self.month = 2026, 11
        self.days = {
            '平日':     date(2026, 11, 13),
            '國定假日': date(2026, 11, 12),
            '休息日':   date(2026, 11, 14),
            '例假':     date(2026, 11, 15),
            '對照組':   date(2026, 11, 7),
        }

    def _seed(self):
        """每天都 09:00–20:00（扣午休 1 小時 = 10 小時），只有日別不同。"""
        from attendance.models import Holiday, OvertimeRequest
        from attendance.utils import payroll

        Holiday.objects.create(date=self.days['國定假日'], name='示範國定假日')
        for d in self.days.values():
            for kind, hm in (('clock_in', (9, 0)), ('break_start', (12, 0)),
                             ('break_end', (13, 0)), ('clock_out', (20, 0))):
                AttendanceRecord.objects.create(
                    employee=self.emp, record_type=kind,
                    timestamp=timezone.make_aware(
                        datetime(d.year, d.month, d.day, *hm)),
                    latitude=0, longitude=0, is_valid=True, distance_meters=0)
        # 對照組刻意不核准：同樣 10 小時，沒核准就只有 ×1
        for key, d in self.days.items():
            if key == '對照組':
                continue
            cls, minutes = payroll.overtime_minutes(self.emp, d)
            OvertimeRequest.objects.create(
                employee=self.emp, date=d, day_class=cls,
                detected_minutes=minutes, minutes=minutes, source='admin',
                status=OvertimeRequest.STATUS_APPROVED,
                processed_at=timezone.now())

    def _rows(self):
        from attendance.dashboard_views.base import calculate_salary
        r = calculate_salary(self.emp, self.year, self.month, live=True)
        return r, {x['date']: x for x in r['day_detail'] if x['worked']}

    def test_same_hours_different_day_class_different_money(self):
        self._seed()
        _r, rows = self._rows()
        self.assertEqual(len(rows), 5)
        for x in rows.values():
            self.assertEqual(x['hm'], '10小時')          # 工時完全一樣

        def money(key):
            x = rows[self.days[key]]
            return x['cls'], x['base_amount'], x['ot_amount']

        # 平日：前 8 小時算底薪，只有超過的 2 小時有加成（§24 前 2h ×4/3）
        self.assertEqual(money('平日'), ('平日', 1600, 533))
        # 休息日：整日皆加班，2h×4/3 + 6h×5/3 + 2h×8/3 = 18 工時當量
        self.assertEqual(money('休息日'), ('休息日', 0, 3600))
        # 例假（§40）與國定假日（§39）：整日加倍
        self.assertEqual(money('例假'), ('例假', 0, 4000))
        self.assertEqual(money('國定假日'), ('國定假日', 0, 4000))
        # 對照組：沒核准就沒有加成，但時數照 ×1 計入底薪 —— 錢沒有少給
        self.assertEqual(money('對照組'), ('休息日', 2000, 0))

    def test_unapproved_is_not_unpaid(self):
        """未核准 10 小時仍有 2,000 元，只是沒有加成"""
        self._seed()
        _r, rows = self._rows()
        x = rows[self.days['對照組']]
        self.assertTrue(x['ot_flagged'])                # 畫面要標紅請老闆處理
        self.assertEqual(x['amount'], 10 * 200)         # 但錢一毛沒少

    def test_the_invariant_still_holds(self):
        """明細逐日相加 == base + overtime"""
        self._seed()
        r, rows = self._rows()
        self.assertEqual(sum(x['amount'] for x in rows.values()),
                         r['base'] + r['overtime'])



class OvertimeFilingReminderTest(TestCase):
    """截止前一天提醒員工還有加班沒申請

    申請有期限、審核沒有 —— 會吃虧的只有忘記申請的員工，而且他不會知道。
    所以這支排程是在補那個資訊落差，時間點與對象都要準。
    """

    def setUp(self):
        from datetime import time as _time
        cache.clear()
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='rm1', first_name='明', last_name='陳'),
            employee_id='RM1', department='外送',
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4', line_user_id='Urm1', remind_enabled=True)
        # 2026/11 有三天加班，期限是 12/5
        self.days = [date(2026, 11, 3), date(2026, 11, 10), date(2026, 11, 17)]
        for d in self.days:
            for kind, hm in (('clock_in', (9, 0)), ('break_start', (12, 0)),
                             ('break_end', (13, 0)), ('clock_out', (20, 0))):
                AttendanceRecord.objects.create(
                    employee=self.emp, record_type=kind,
                    timestamp=timezone.make_aware(
                        datetime(d.year, d.month, d.day, *hm)),
                    latitude=0, longitude=0, is_valid=True, distance_meters=0)

    def _run(self, when, *args):
        """把「現在」撥到指定時刻再跑，否則測試會隨今天幾號而飄。

        只攔沒帶參數的 localtime()（＝「現在幾點」）；帶著 timestamp 呼叫的
        要原樣放行，那是把打卡換算成當地日期用的，換掉的話工時全錯。
        """
        from io import StringIO
        from django.core.management import call_command
        real = timezone.localtime
        out = StringIO()
        with patch('django.utils.timezone.localtime',
                   side_effect=lambda *a, **k: when if not a else real(*a, **k)):
            with patch('attendance.utils.line_push.push') as pushed:
                call_command('remind_overtime_filing', *args, stdout=out, stderr=out)
        return out.getvalue(), pushed

    def _at(self, y, m, d, h=10):
        return timezone.make_aware(datetime(y, m, d, h, 0))

    # --- 時間點 ---

    def test_fires_on_the_day_before_the_deadline(self):
        out, pushed = self._run(self._at(2026, 12, 4))
        self.assertEqual(pushed.call_count, 1)
        self.assertIn('通知 1 位', out)

    def test_silent_on_any_other_day(self):
        for when in (self._at(2026, 12, 3), self._at(2026, 12, 5),
                     self._at(2026, 12, 13)):
            _out, pushed = self._run(when)
            self.assertEqual(pushed.call_count, 0, when)

    def test_too_early_in_the_morning_waits(self):
        _out, pushed = self._run(self._at(2026, 12, 4, h=6))
        self.assertEqual(pushed.call_count, 0)

    def test_only_once_a_month_even_if_the_cron_runs_every_five_minutes(self):
        self._run(self._at(2026, 12, 4))
        _out, again = self._run(self._at(2026, 12, 4, h=11))
        self.assertEqual(again.call_count, 0)

    # --- 對象與內容 ---

    def test_the_message_is_just_the_count_and_the_deadline(self):
        """員工只需要知道「還有幾天、哪天截止」，細節留在網頁上"""
        _out, pushed = self._run(self._at(2026, 12, 4))
        msg = str(pushed.call_args)
        self.assertIn('3 天沒申請', msg)
        self.assertIn('12/5 截止', msg)
        self.assertNotIn('11/3', msg)          # 不逐日列出來
        self.assertNotIn('倍率', msg)

    def test_days_already_filed_are_not_counted(self):
        from attendance.models import OvertimeRequest
        OvertimeRequest.objects.create(
            employee=self.emp, date=self.days[0], day_class='平日',
            detected_minutes=120, minutes=120, source='line')
        _out, pushed = self._run(self._at(2026, 12, 4))
        self.assertIn('2 天沒申請', str(pushed.call_args))

    def test_nobody_is_pinged_when_there_is_nothing_to_file(self):
        AttendanceRecord.objects.all().delete()
        _out, pushed = self._run(self._at(2026, 12, 4))
        self.assertEqual(pushed.call_count, 0)

    def test_employees_who_turned_push_off_are_skipped(self):
        self.emp.remind_enabled = False
        self.emp.save(update_fields=['remind_enabled'])
        _out, pushed = self._run(self._at(2026, 12, 4))
        self.assertEqual(pushed.call_count, 0)

    def test_dry_run_sends_nothing(self):
        out, pushed = self._run(self._at(2026, 12, 4), '--dry-run')
        self.assertEqual(pushed.call_count, 0)
        self.assertIn('RM1', out)
        self.assertIn('3 天未申請', out)

    def test_force_ignores_the_calendar(self):
        _out, pushed = self._run(self._at(2026, 12, 2), '--force')
        self.assertEqual(pushed.call_count, 1)

    @override_settings(LIFF_OVERTIME_ID='liff-rm')
    def test_with_the_web_page_set_up_the_card_carries_a_button(self):
        _out, pushed = self._run(self._at(2026, 12, 4))
        self.assertIn('liff.line.me/liff-rm', str(pushed.call_args))

    @override_settings(LIFF_OVERTIME_ID='')
    def test_without_the_web_page_it_falls_back_to_plain_text(self):
        """按不了的卡片不如一句話"""
        _out, pushed = self._run(self._at(2026, 12, 4))
        msg = str(pushed.call_args)
        self.assertIn('聯絡管理員', msg)
        self.assertNotIn('uri', msg)


class OvertimeReviewPageTest(TestCase):
    """加班審核頁：一頁處理完一個月的加班與工時異議"""

    def setUp(self):
        from datetime import time as _time
        from attendance.models import OvertimeRequest
        cache.clear()
        self.OvertimeRequest = OvertimeRequest
        User.objects.create_user(username='boss_ov2', password='pass12345',
                                 is_staff=True, is_superuser=True)
        self.client.login(username='boss_ov2', password='pass12345')
        self.today = timezone.localdate()
        self.d = self._weekday_back(1)
        self.emps = [self._emp('OR1', '外送'), self._emp('OR2', '內勤')]

    def _emp(self, code, dept):
        from datetime import time as _time
        return Employee.objects.create(
            user=User.objects.create_user(username=code.lower(),
                                          first_name=code, last_name='王'),
            employee_id=code, department=dept,
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4')

    def _weekday_back(self, n):
        d = self.today - timedelta(days=n)
        while d.weekday() >= 5:
            d -= timedelta(days=1)
        return d

    def _work(self, emp, d, out_h=20, out_m=0):
        for kind, hm in (('clock_in', (9, 0)), ('break_start', (12, 0)),
                         ('break_end', (13, 0)), ('clock_out', (out_h, out_m))):
            AttendanceRecord.objects.create(
                employee=emp, record_type=kind,
                timestamp=timezone.make_aware(
                    datetime(d.year, d.month, d.day, *hm)),
                latitude=0, longitude=0, is_valid=True, distance_meters=0)

    def _get(self, **kw):
        kw.setdefault('year', self.d.year)
        kw.setdefault('month', self.d.month)
        return self.client.get('/dashboard/overtime/', kw)

    def _item(self, emp, d=None):
        return f'{emp.pk}:{(d or self.d).isoformat()}'

    # --- 一頁看完 ---

    def test_shows_both_filed_and_nobody_filed(self):
        """這頁的重點就是兩種都在：員工申請的，和忘了申請的"""
        self._work(self.emps[0], self.d)
        self._work(self.emps[1], self.d)
        self.OvertimeRequest.objects.create(
            employee=self.emps[0], date=self.d, day_class='平日',
            detected_minutes=120, minutes=120, source='line')

        groups = self._get().context['groups']
        got = {g['emp'].employee_id: g['items'][0]['status'] for g in groups}
        self.assertEqual(got, {'OR1': 'pending', 'OR2': 'none'})

    def test_rows_carry_the_punches_the_decision_is_based_on(self):
        """審核依據是幾點上下班 —— 打卡一定要在那一列上"""
        self._work(self.emps[0], self.d)
        item = self._get().context['groups'][0]['items'][0]
        times = {p['key']: p['time'] for p in item['punches']}
        self.assertEqual(times['clock_in'], '09:00')
        self.assertEqual(times['clock_out'], '20:00')
        self.assertEqual(item['ot_hm'], '2小時')

    def test_below_threshold_days_stay_out_of_the_queue(self):
        self._work(self.emps[0], self.d, out_h=18, out_m=20)   # 只超時 20 分
        self.assertEqual(self._get().context['groups'], [])

    def test_done_tab_shows_what_todo_hides(self):
        self._work(self.emps[0], self.d)
        self.OvertimeRequest.objects.create(
            employee=self.emps[0], date=self.d, day_class='平日',
            detected_minutes=120, minutes=120, source='line',
            status=self.OvertimeRequest.STATUS_APPROVED,
            processed_at=timezone.now())
        self.assertEqual(self._get(show='todo').context['groups'], [])
        self.assertEqual(len(self._get(show='done').context['groups']), 1)

    def test_older_pending_is_surfaced_so_it_does_not_sink(self):
        old = self.d - timedelta(days=70)
        self.OvertimeRequest.objects.create(
            employee=self.emps[0], date=old, day_class='平日',
            detected_minutes=120, minutes=120, source='line')
        self.assertEqual(self._get().context['older'], 1)

    def test_disputes_show_up_here_too(self):
        from attendance.models import AttendanceDispute
        AttendanceDispute.objects.create(
            employee=self.emps[1], date=self.d, message='忘記打下班卡')
        dps = self._get().context['disputes']
        self.assertEqual(len(dps), 1)
        self.assertEqual(len(dps[0].punch_list), 4)        # 四張打卡要在卡上

    # --- 批次 ---

    def test_batch_approve_handles_several_people_at_once(self):
        from attendance.dashboard_views.base import calculate_salary
        for e in self.emps:
            self._work(e, self.d)
        resp = self.client.post('/dashboard/overtime/batch/', {
            'action': 'approve',
            'item': [self._item(e) for e in self.emps],
        })
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            self.OvertimeRequest.objects.filter(
                status=self.OvertimeRequest.STATUS_APPROVED).count(), 2)
        for e in self.emps:
            r = calculate_salary(e, self.d.year, self.d.month, live=True)
            self.assertGreater(r['overtime'], 0)

    def test_batch_creates_the_request_for_days_nobody_filed(self):
        """忘了申請不代表那天沒加班，老闆要處理得了"""
        self._work(self.emps[0], self.d)
        self.client.post('/dashboard/overtime/batch/', {
            'action': 'approve', 'item': [self._item(self.emps[0])]})
        req = self.OvertimeRequest.objects.get()
        self.assertEqual(req.source, 'admin')
        self.assertEqual(req.status, self.OvertimeRequest.STATUS_APPROVED)

    def test_batch_deny_keeps_the_single_rate_pay(self):
        from attendance.dashboard_views.base import calculate_salary
        self._work(self.emps[0], self.d)
        before = calculate_salary(self.emps[0], self.d.year, self.d.month,
                                  live=True)['base']
        self.client.post('/dashboard/overtime/batch/', {
            'action': 'deny', 'item': [self._item(self.emps[0])]})
        after = calculate_salary(self.emps[0], self.d.year, self.d.month, live=True)
        self.assertEqual(after['overtime'], 0)
        self.assertEqual(after['base'], before)            # 時數照 ×1 給，沒少

    # --- 改時數 ---

    def test_approving_with_fewer_hours_trims_the_premium(self):
        self._work(self.emps[0], self.d, out_h=20, out_m=30)   # 超時 150 分
        self.client.post('/dashboard/overtime/batch/', {
            'action': 'approve', 'item': [self._item(self.emps[0])],
            'minutes': '2'})                                   # 只認 2 小時
        req = self.OvertimeRequest.objects.get()
        self.assertEqual(req.detected_minutes, 150)
        self.assertEqual(req.minutes, 120)

    def test_cannot_approve_more_than_the_punches_show(self):
        """核准不能無中生有 —— 要加時數得先補正打卡"""
        self._work(self.emps[0], self.d)                       # 超時 120 分
        resp = self.client.post('/dashboard/overtime/batch/', {
            'action': 'approve', 'item': [self._item(self.emps[0])],
            'minutes': '5'}, follow=True)
        req = self.OvertimeRequest.objects.get()
        self.assertEqual(req.status, self.OvertimeRequest.STATUS_PENDING)
        self.assertContains(resp, '不能超過')

    def test_trimmed_hours_are_written_to_the_audit_log(self):
        from attendance.models import AuditLog
        self._work(self.emps[0], self.d, out_h=20, out_m=30)
        self.client.post('/dashboard/overtime/batch/', {
            'action': 'approve', 'item': [self._item(self.emps[0])],
            'minutes': '2'})
        log = AuditLog.objects.filter(target_model='OvertimeRequest').latest('id')
        self.assertEqual(log.changes['minutes'], {'from': 150, 'to': 120})

    # --- 安全與效能 ---

    def test_next_cannot_be_used_to_redirect_off_site(self):
        self._work(self.emps[0], self.d)
        resp = self.client.post('/dashboard/overtime/batch/', {
            'action': 'approve', 'item': [self._item(self.emps[0])],
            'next': 'https://evil.example.com/'})
        self.assertEqual(resp['Location'], '/dashboard/overtime/')

    def test_query_count_does_not_grow_with_headcount(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        for e in self.emps:
            self._work(e, self.d)
        with CaptureQueriesContext(connection) as small:
            self._get()
        base = len(small)
        for i in range(3, 12):
            e = self._emp(f'OR{i}', '外送')
            self._work(e, self.d)
        with CaptureQueriesContext(connection) as big:
            resp = self._get()
        self.assertEqual(len(resp.context['groups']), 11)
        self.assertLessEqual(len(big), base + 3,
                             f'查詢次數從 {base} 變成 {len(big)}，像是 N+1')


class WeeklyAttendanceReportTest(TestCase):
    """出勤週表：一週一頁，橫向看完所有人"""

    def setUp(self):
        from datetime import time as _time
        cache.clear()
        User.objects.create_user(username='boss_wk', password='pass12345',
                                 is_staff=True, is_superuser=True)
        self.client.login(username='boss_wk', password='pass12345')
        self.today = timezone.localdate()
        self.monday = self.today - timedelta(days=self.today.weekday())
        self.emps = [self._emp(f'WK{i}', '外送' if i % 2 else '內勤')
                     for i in range(1, 4)]

    def _emp(self, code, dept):
        from datetime import time as _time
        return Employee.objects.create(
            user=User.objects.create_user(username=code.lower(),
                                          first_name=code, last_name='王'),
            employee_id=code, department=dept,
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4')

    def _punch(self, emp, d, kind, h, m=0):
        AttendanceRecord.objects.create(
            employee=emp, record_type=kind,
            timestamp=timezone.make_aware(datetime(d.year, d.month, d.day, h, m)),
            latitude=0, longitude=0, is_valid=True, distance_meters=0)

    def _full_day(self, emp, d, out_h=18, out_m=0, in_m=0):
        self._punch(emp, d, 'clock_in', 9, in_m)
        self._punch(emp, d, 'break_start', 12)
        self._punch(emp, d, 'break_end', 13)
        self._punch(emp, d, 'clock_out', out_h, out_m)

    def _get(self, **kw):
        kw.setdefault('week', self.monday.isoformat())
        return self.client.get('/reports/weekly/', kw)

    def _cells(self, resp, emp):
        row = [r for r in resp.context['rows'] if r['emp'] == emp][0]
        return {c['date']: c for c in row['cells']}

    def _workday(self, n=0):
        """本週第 n 個已經過去（或今天）的平日。"""
        for i in range(7):
            d = self.monday + timedelta(days=i)
            if d.weekday() < 5 and d <= self.today:
                if n == 0:
                    return d
                n -= 1
        return None

    # --- 基本 ---

    def test_page_renders_a_row_per_employee_and_seven_columns(self):
        resp = self._get()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.context['rows']), 3)
        self.assertEqual(len(resp.context['days']), 7)
        self.assertEqual(resp.context['days'][0], self.monday)
        self.assertEqual(resp.context['days'][0].weekday(), 0)   # 週一起算

    def test_week_parameter_snaps_to_that_weeks_monday(self):
        wed = self.monday - timedelta(days=5)                    # 上週某天
        resp = self.client.get('/reports/weekly/', {'week': wed.isoformat()})
        self.assertEqual(resp.context['monday'], wed - timedelta(days=wed.weekday()))

    def test_bad_week_parameter_falls_back_to_this_week(self):
        resp = self.client.get('/reports/weekly/', {'week': '亂寫'})
        self.assertEqual(resp.context['monday'], self.monday)

    # --- 格子狀態 ---

    def test_statuses(self):
        d = self._workday(0)
        if d is None:
            self.skipTest('本週還沒有過去的平日')
        self._full_day(self.emps[0], d)                           # 正常
        self._full_day(self.emps[1], d, in_m=40)                  # 遲到 40 分
        self._punch(self.emps[2], d, 'clock_in', 9)               # 缺下班卡

        cells = [self._cells(self._get(), e)[d] for e in self.emps]
        self.assertEqual(cells[0]['status'], 'normal')
        self.assertEqual(cells[1]['status'], 'late')
        self.assertEqual(cells[1]['late_minutes'], 40)
        self.assertEqual(cells[2]['status'], 'missing')

    def test_full_day_leave_is_not_absence(self):
        d = self._workday(0)
        if d is None:
            self.skipTest('本週還沒有過去的平日')
        LeaveRecord.objects.create(employee=self.emps[0], date=d,
                                   kind='leave', hours=8)
        self.assertEqual(self._cells(self._get(), self.emps[0])[d]['status'], 'leave')

    def test_future_days_are_blank_not_absent(self):
        future = self.monday + timedelta(days=6)
        if future <= self.today:
            self.skipTest('本週已經過完')
        self.assertEqual(
            self._cells(self._get(), self.emps[0])[future]['status'], 'future')

    # --- 加班狀態 ---

    def test_overtime_shows_whether_it_was_filed(self):
        from attendance.models import OvertimeRequest
        from attendance.utils import payroll
        d = self._workday(0)
        if d is None:
            self.skipTest('本週還沒有過去的平日')
        for e in self.emps[:2]:
            self._full_day(e, d, out_h=20)                        # 超時 2 小時
        cls, m = payroll.overtime_minutes(self.emps[0], d)
        OvertimeRequest.objects.create(
            employee=self.emps[0], date=d, day_class=cls,
            detected_minutes=m, minutes=m, source='line',
            status=OvertimeRequest.STATUS_APPROVED, processed_at=timezone.now())

        resp = self._get()
        self.assertEqual(self._cells(resp, self.emps[0])[d]['ot_state'], 'approved')
        self.assertEqual(self._cells(resp, self.emps[1])[d]['ot_state'], 'none')

    def test_overtime_below_the_filing_threshold_is_not_tagged(self):
        d = self._workday(0)
        if d is None:
            self.skipTest('本週還沒有過去的平日')
        self._full_day(self.emps[0], d, out_h=18, out_m=20)       # 只超時 20 分
        cell = self._cells(self._get(), self.emps[0])[d]
        self.assertEqual(cell['ot_state'], '')                    # 不標，免得變噪音
        self.assertEqual(cell['minutes'], 500)                    # 但時數照算

    # --- 合計 ---

    def test_row_and_column_totals(self):
        d = self._workday(0)
        if d is None:
            self.skipTest('本週還沒有過去的平日')
        self._full_day(self.emps[0], d)                           # 8 小時
        self._full_day(self.emps[1], d)                           # 8 小時
        resp = self._get()
        row = [r for r in resp.context['rows'] if r['emp'] == self.emps[0]][0]
        self.assertEqual(row['total_minutes'], 480)
        idx = (d - self.monday).days
        self.assertEqual(resp.context['day_hours'][idx], 16.0)
        self.assertEqual(resp.context['grand_hours'], 16.0)

    def test_future_columns_have_no_total(self):
        future = self.monday + timedelta(days=6)
        if future <= self.today:
            self.skipTest('本週已經過完')
        self.assertIsNone(self._get().context['day_hours'][6])

    # --- 篩選 ---

    def test_department_filter(self):
        resp = self._get(dept='內勤')
        self.assertTrue(all(r['emp'].department == '內勤' for r in resp.context['rows']))
        self.assertTrue(resp.context['rows'])

    def _clean_week(self, emp, **kw):
        """把本週已過去的平日全部打滿，這個人才算「沒狀況」。

        只打一天的話，其他平日會被判成缺勤 —— 那本來就是該被看見的狀況。
        """
        for i in range(7):
            d = self.monday + timedelta(days=i)
            if d.weekday() < 5 and d <= self.today:
                self._full_day(emp, d, **kw)

    def test_only_issues_hides_the_people_with_nothing_wrong(self):
        if self._workday(0) is None:
            self.skipTest('本週還沒有過去的平日')
        self._clean_week(self.emps[0])                            # 整週正常
        self._clean_week(self.emps[1], in_m=40)                   # 整週遲到
        self._clean_week(self.emps[2])                            # 整週正常
        rows = self._get(issues='1').context['rows']
        self.assertEqual([r['emp'] for r in rows], [self.emps[1]])

    def test_a_weekday_with_no_punches_at_all_counts_as_absent(self):
        d = self._workday(0)
        if d is None:
            self.skipTest('本週還沒有過去的平日')
        self.assertEqual(self._cells(self._get(), self.emps[0])[d]['status'],
                         'absent')

    # --- 匯出：整月 Excel ---

    def _month_workday(self):
        """本月已經過去（含今天）的最後一個平日；整段都是週末就回 None。"""
        d = self.today
        while d.month == self.today.month:
            if d.weekday() < 5:
                return d
            d -= timedelta(days=1)
        return None

    def _xlsx(self, **kw):
        """下載匯出檔並用 openpyxl 打開。"""
        import io
        import openpyxl
        kw.setdefault('year', self.today.year)
        kw.setdefault('month', self.today.month)
        resp = self.client.get('/reports/weekly/export/xlsx/', kw)
        self.assertEqual(resp.status_code, 200)
        self.assertIn('spreadsheetml', resp['Content-Type'])
        return resp, openpyxl.load_workbook(io.BytesIO(resp.content))

    def test_export_is_an_xlsx_named_after_the_month(self):
        resp, wb = self._xlsx()
        self.assertIn(f'attendance-{self.today.year}-{self.today.month:02d}.xlsx',
                      resp['Content-Disposition'])
        self.assertEqual(wb.sheetnames, ['出勤總表', '逐日明細'])

    def test_export_covers_the_whole_month_not_just_the_week(self):
        import calendar
        _resp, wb = self._xlsx()
        ws = wb['出勤總表']
        last = calendar.monthrange(self.today.year, self.today.month)[1]
        # 第 3 列是表頭：工號/姓名/部門 + 當月每一天 + 三個合計欄
        self.assertEqual(ws.max_column, 3 + last + 3)
        day_numbers = [ws.cell(3, 4 + i).value.split('\n')[0] for i in range(last)]
        self.assertEqual(day_numbers, [str(i) for i in range(1, last + 1)])

    def test_export_writes_hours_as_a_number_so_excel_can_sum_them(self):
        d = self._month_workday()
        if d is None:
            self.skipTest('本月還沒有過去的平日')
        self._full_day(self.emps[0], d)                           # 8 小時
        _resp, wb = self._xlsx()
        ws = wb['出勤總表']
        row = [r for r in range(4, ws.max_row + 1)
               if ws.cell(r, 1).value == 'WK1'][0]
        self.assertEqual(ws.cell(row, 3 + d.day).value, 8.0)

    def test_detail_sheet_has_the_punch_times(self):
        d = self._month_workday()
        if d is None:
            self.skipTest('本月還沒有過去的平日')
        self._full_day(self.emps[0], d)
        _resp, wb = self._xlsx()
        ws = wb['逐日明細']
        head = [c.value for c in ws[2]]
        line = [[c.value for c in r] for r in ws.iter_rows(min_row=3)
                if r[2].value == 'WK1' and r[0].value.date() == d][0]
        got = dict(zip(head, line))
        self.assertEqual(got['上班'], '09:00')
        self.assertEqual(got['下班'], '18:00')
        self.assertEqual(got['工時(小時)'], 8.0)
        self.assertEqual(got['狀態'], '正常')

    def test_detail_sheet_leaves_out_days_that_have_not_happened(self):
        import calendar
        last = calendar.monthrange(self.today.year, self.today.month)[1]
        if self.today.day == last:
            self.skipTest('今天是月底，沒有未來的日子')
        _resp, wb = self._xlsx()
        dates = [r[0].value.date() for r in wb['逐日明細'].iter_rows(min_row=3)]
        self.assertTrue(dates)
        self.assertLessEqual(max(dates), self.today)

    def test_export_says_unfiled_overtime_is_still_paid(self):
        """未申請不等於不給錢 —— 匯出檔上要寫明，這是會被拿去對帳的東西"""
        _resp, wb = self._xlsx()
        text = '\n'.join(str(c.value) for row in wb['出勤總表'].iter_rows()
                         for c in row if c.value)
        self.assertIn('×1 計入工資', text)

    def test_export_respects_the_department_filter(self):
        _resp, wb = self._xlsx(dept='內勤')
        ws = wb['出勤總表']
        depts = {ws.cell(r, 3).value for r in range(4, ws.max_row + 1)
                 if str(ws.cell(r, 1).value or '').startswith('WK')}
        self.assertEqual(depts, {'內勤'})

    def test_export_falls_back_to_this_month_on_a_bad_parameter(self):
        resp, _wb = self._xlsx(year='亂寫', month='13')
        self.assertIn(f'attendance-{self.today.year}-{self.today.month:02d}.xlsx',
                      resp['Content-Disposition'])

    def test_export_can_pick_another_month(self):
        resp, wb = self._xlsx(year=2026, month=2)
        self.assertIn('attendance-2026-02.xlsx', resp['Content-Disposition'])
        self.assertEqual(wb['出勤總表'].max_column, 3 + 28 + 3)

    def test_page_offers_a_month_picker_defaulting_to_the_month_on_screen(self):
        html = self._get().content.decode()
        self.assertIn('/reports/weekly/export/xlsx/', html)
        self.assertIn(f'<option value="{self.today.month}" selected>', html)
        self.assertIn(f'<option value="{self.today.year}" selected>', html)

    def test_export_query_count_does_not_grow_with_headcount(self):
        """整月 × 全員是最容易變慢的一條路 —— 查詢數必須是固定的"""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        d = self._month_workday()
        if d is None:
            self.skipTest('本月還沒有過去的平日')
        for e in self.emps:
            self._full_day(e, d)
        with CaptureQueriesContext(connection) as small:
            self._xlsx()
        base = len(small)

        for i in range(4, 12):
            e = self._emp(f'WK{i}', '外送')
            self._full_day(e, d)
        with CaptureQueriesContext(connection) as big:
            self._xlsx()
        self.assertLessEqual(len(big), base + 3,
                             f'查詢次數從 {base} 變成 {len(big)}，像是 N+1')

    # --- 效能：查詢次數不能隨人數成長 ---

    def test_query_count_does_not_grow_with_headcount(self):
        d = self._workday(0)
        if d is None:
            self.skipTest('本週還沒有過去的平日')
        for e in self.emps:
            self._full_day(e, d)

        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as small:
            self._get()
        base = len(small)

        for i in range(4, 12):                                    # 再加八個人
            e = self._emp(f'WK{i}', '外送')
            self._full_day(e, d)
        with CaptureQueriesContext(connection) as big:
            resp = self._get()
        self.assertEqual(len(resp.context['rows']), 11)
        # 容許少數幾次差異（部門清單之類），但不能是 N+1
        self.assertLessEqual(len(big), base + 3,
                             f'查詢次數從 {base} 變成 {len(big)}，像是 N+1')


class WorkMinutesBatchingTest(TestCase):
    """get_work_minutes 餵進預撈資料時，結果必須跟自己查完全一樣"""

    def setUp(self):
        from datetime import time as _time
        cache.clear()
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='bt1', first_name='批', last_name='次'),
            employee_id='BT1', department='外送',
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4')
        self.d = date(2026, 11, 3)

    def _punch(self, kind, h, m=0):
        AttendanceRecord.objects.create(
            employee=self.emp, record_type=kind,
            timestamp=timezone.make_aware(datetime(2026, 11, 3, h, m)),
            latitude=0, longitude=0, is_valid=True, distance_meters=0)

    def _both_ways(self):
        from attendance.dashboard_views.base import get_work_minutes, scheduled_times
        punches = {}
        for r in AttendanceRecord.objects.filter(
                employee=self.emp, timestamp__date=self.d).order_by('timestamp'):
            punches.setdefault(r.record_type, r)
        plain = get_work_minutes(self.emp, self.d)
        fed = get_work_minutes(self.emp, self.d, punches=punches,
                               sched=scheduled_times(self.emp, self.d))
        return plain, fed

    def test_same_for_a_normal_day(self):
        for k, h in (('clock_in', 9), ('break_start', 12),
                     ('break_end', 13), ('clock_out', 18)):
            self._punch(k, h)
        plain, fed = self._both_ways()
        self.assertEqual(plain, 480)
        self.assertEqual(fed, plain)

    def test_same_when_the_clock_out_is_missing(self):
        self._punch('clock_in', 9)
        plain, fed = self._both_ways()
        self.assertEqual(plain, 0)
        self.assertEqual(fed, plain)

    def test_same_with_overtime_and_only_one_break_card(self):
        self._punch('clock_in', 9)
        self._punch('break_start', 12)          # 午休只打一張 → 不扣
        self._punch('clock_out', 20)
        plain, fed = self._both_ways()
        self.assertEqual(plain, 660)
        self.assertEqual(fed, plain)

    def test_same_when_a_shift_override_applies(self):
        from attendance.models import ShiftOverride
        from datetime import time as _time
        ShiftOverride.objects.create(employee=self.emp, date=self.d,
                                     start_time=_time(13, 0), end_time=_time(18, 0))
        self._punch('clock_in', 13)
        self._punch('clock_out', 18)
        plain, fed = self._both_ways()
        self.assertEqual(plain, 300)
        self.assertEqual(fed, plain)

    def test_feeding_no_punches_means_no_punches(self):
        from attendance.dashboard_views.base import get_work_minutes
        self._punch('clock_in', 9)
        self._punch('clock_out', 18)
        self.assertEqual(get_work_minutes(self.emp, self.d, punches={},
                                          sched=(None, None)), 0)


class MaintenanceWindowTest(TestCase):
    """維護時段：預告橫幅、維護畫面、誰進得來"""

    def setUp(self):
        from attendance.models import MaintenanceWindow
        from django.contrib.auth.models import Group
        cache.clear()
        self.W = MaintenanceWindow
        self.admin_group = Group.objects.create(name='admin')
        self.boss = User.objects.create_user(username='boss_mt', password='pass12345',
                                             is_staff=True, is_superuser=True)
        self.clerk = User.objects.create_user(username='clerk_mt', password='pass12345')
        self.now = timezone.now()

    def _window(self, start_h, end_h, **kw):
        return self.W.objects.create(
            starts_at=self.now + timedelta(hours=start_h),
            ends_at=self.now + timedelta(hours=end_h),
            reason=kw.pop('reason', '系統更新'), **kw)

    # --- 狀態是算出來的，不是開關 ---

    def test_states(self):
        active = self._window(-1, 1)
        soon = self._window(2, 3, notice_hours=24)
        far = self._window(100, 101, notice_hours=24)

        self.assertTrue(active.is_active())
        self.assertFalse(active.is_upcoming())
        self.assertFalse(soon.is_active())
        self.assertTrue(soon.is_upcoming())
        self.assertFalse(far.is_upcoming())          # 還沒進預告期間

        self.assertEqual(self.W.current(), active)
        self.assertEqual(self.W.upcoming(), soon)

    def test_a_window_that_already_ended_is_not_active(self):
        self._window(-5, -4)
        self.assertIsNone(self.W.current())

    def test_cancelled_window_is_ignored(self):
        w = self._window(-1, 1, cancelled=True)
        self.assertFalse(w.is_active())
        self.assertIsNone(self.W.current())

    def test_forgetting_to_end_it_still_recovers_by_itself(self):
        """狀態從時間推算，所以不會因為沒人按下結束就一直卡住。"""
        w = self._window(-2, -1)
        self.assertFalse(w.is_active())
        self.assertIsNone(self.W.current())

    # --- 擋人 ---

    def test_without_a_window_everything_is_normal(self):
        self.client.login(username='clerk_mt', password='pass12345')
        self.assertNotEqual(self.client.get('/dashboard/').status_code, 503)

    def test_during_maintenance_ordinary_users_get_the_page(self):
        self._window(-1, 1)
        self.client.login(username='clerk_mt', password='pass12345')
        resp = self.client.get('/dashboard/')
        self.assertEqual(resp.status_code, 503)
        self.assertTemplateUsed(resp, 'maintenance.html')
        self.assertContains(resp, '系統維護中', status_code=503)
        self.assertIn('Retry-After', resp)

    def test_superuser_passes_through(self):
        self._window(-1, 1)
        self.client.login(username='boss_mt', password='pass12345')
        self.assertNotEqual(self.client.get('/dashboard/').status_code, 503)

    def test_admin_group_passes_through(self):
        self._window(-1, 1)
        self.clerk.groups.add(self.admin_group)
        self.client.login(username='clerk_mt', password='pass12345')
        self.assertNotEqual(self.client.get('/dashboard/').status_code, 503)

    def test_login_page_stays_open(self):
        """擋掉登入頁的話，維護完就沒人進得來了。"""
        self._window(-1, 1)
        self.assertEqual(self.client.get('/accounts/login/').status_code, 200)

    def test_the_maintenance_admin_page_stays_open(self):
        self._window(-1, 1)
        self.client.login(username='boss_mt', password='pass12345')
        self.assertEqual(self.client.get('/dashboard/maintenance/').status_code, 200)

    def test_punching_is_stopped_too(self):
        """這次選的是全部停掉，RFID 打卡也要擋。"""
        self._window(-1, 1)
        resp = self.client.post('/dashboard/rfid/checkin/', {'rfid_uid': 'X'})
        self.assertEqual(resp.status_code, 503)
        self.assertFalse(resp.json()['ok'])
        self.assertTrue(resp.json()['maintenance'])
        # 讀卡機彈窗讀的是 message，沒帶的話刷卡的人會看到「打卡完成」
        self.assertIn('維護', resp.json()['message'])

    def test_liff_endpoints_answer_json_not_html(self):
        """回 HTML 的話前端會噴解析錯誤，使用者只看到一片空白。"""
        self._window(-1, 1)
        resp = self.client.post('/liff/overtime/list/', '{}',
                                content_type='application/json')
        self.assertEqual(resp.status_code, 503)
        self.assertIn('維護', resp.json()['error'])

    @patch('linebot.v3.messaging.MessagingApi.reply_message')
    def test_line_webhook_answers_200_so_line_does_not_retry(self, mock_reply):
        """回 503 的話 LINE 會一直重試，維護結束再一次全部灌進來。"""
        self._window(-1, 1)
        resp = self.client.post(
            '/attendance/webhook/',
            json.dumps({'events': [{'replyToken': 'tok', 'type': 'message'}]}),
            content_type='application/json', HTTP_X_LINE_SIGNATURE='x')
        self.assertEqual(resp.status_code, 200)

    # --- 後台橫幅 ---

    def test_upcoming_window_shows_the_banner(self):
        self._window(2, 3, notice_hours=24)
        self.client.login(username='boss_mt', password='pass12345')
        resp = self.client.get('/dashboard/')
        self.assertContains(resp, '系統將於')
        self.assertIsNotNone(resp.context['maintenance_upcoming'])

    def test_no_banner_outside_the_notice_window(self):
        self._window(100, 101, notice_hours=24)
        self.client.login(username='boss_mt', password='pass12345')
        resp = self.client.get('/dashboard/')
        self.assertIsNone(resp.context.get('maintenance_upcoming'))

    def test_active_window_shows_the_in_progress_banner_to_admins(self):
        self._window(-1, 1)
        self.client.login(username='boss_mt', password='pass12345')
        resp = self.client.get('/dashboard/')
        self.assertContains(resp, '維護進行中')

    # --- 排定與結束 ---

    def test_scheduling_from_the_dashboard(self):
        self.client.login(username='boss_mt', password='pass12345')
        start = (self.now + timedelta(days=1)).astimezone(
            timezone.get_current_timezone())
        resp = self.client.post('/dashboard/maintenance/', {
            'starts_at': start.strftime('%Y-%m-%dT%H:%M'),
            'ends_at': (start + timedelta(hours=2)).strftime('%Y-%m-%dT%H:%M'),
            'reason': '資料庫維護', 'notice_hours': '6',
        })
        self.assertEqual(resp.status_code, 302)
        w = self.W.objects.get()
        self.assertEqual(w.reason, '資料庫維護')
        self.assertEqual(w.notice_hours, 6)
        self.assertEqual(w.created_by, self.boss)

    def test_end_time_must_be_after_start(self):
        self.client.login(username='boss_mt', password='pass12345')
        start = (self.now + timedelta(days=1)).astimezone(
            timezone.get_current_timezone())
        resp = self.client.post('/dashboard/maintenance/', {
            'starts_at': start.strftime('%Y-%m-%dT%H:%M'),
            'ends_at': (start - timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M'),
        }, follow=True)
        self.assertEqual(self.W.objects.count(), 0)
        self.assertTrue(any('晚於' in str(m) for m in resp.context['messages']))

    def test_ending_early_keeps_the_record(self):
        w = self._window(-1, 1)
        self.client.login(username='boss_mt', password='pass12345')
        self.client.post('/dashboard/maintenance/',
                         {'action': 'end_now', 'pk': w.pk})
        w.refresh_from_db()
        self.assertFalse(w.is_active())
        self.assertFalse(w.cancelled)        # 做過的維護要留著，不是取消
        self.assertIsNone(self.W.current())

    def test_cancelling_a_scheduled_one(self):
        w = self._window(5, 6)
        self.client.login(username='boss_mt', password='pass12345')
        self.client.post('/dashboard/maintenance/', {'action': 'cancel', 'pk': w.pk})
        w.refresh_from_db()
        self.assertTrue(w.cancelled)

    def test_only_admins_can_schedule(self):
        self.client.login(username='clerk_mt', password='pass12345')
        resp = self.client.get('/dashboard/maintenance/')
        self.assertNotEqual(resp.status_code, 200)

    def test_only_one_query_per_request_when_nothing_is_scheduled(self):
        """沒排維護也會每個請求查一次，所以不能讓它變成三次。"""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        self.client.login(username='boss_mt', password='pass12345')
        self.client.get('/dashboard/')          # 暖機
        with CaptureQueriesContext(connection) as ctx:
            self.client.get('/dashboard/')
        hits = [q for q in ctx if 'maintenancewindow' in q['sql'].lower()]
        self.assertEqual(len(hits), 1, [q['sql'] for q in hits])


class MapTileRefererTest(TestCase):
    """地圖圖磚要有 Referer 才看得到

    Django 預設 Referrer-Policy 是 same-origin —— 跨網域請求一律不帶
    Referer。圖磚伺服器就是靠它認出哪個網站在用：OSM 會回一張
    「Access blocked」把整張地圖蓋掉，CARTO 則蓋 API KEY REQUIRED。

    這是個看不見的設定，改壞了要等有人打開地圖才會發現，所以釘住它。
    """

    def test_referrer_policy_lets_tile_servers_see_who_we_are(self):
        from django.conf import settings
        self.assertEqual(settings.SECURE_REFERRER_POLICY,
                         'strict-origin-when-cross-origin')

    def test_header_is_actually_sent(self):
        resp = self.client.get('/healthz')
        self.assertEqual(resp.headers.get('Referrer-Policy'),
                         'strict-origin-when-cross-origin')

    def test_only_the_origin_goes_out_never_the_path(self):
        """路徑裡有員工編號、月份這些東西，不能跟著送到第三方。"""
        from django.conf import settings
        self.assertNotIn(settings.SECURE_REFERRER_POLICY,
                         ('unsafe-url', 'no-referrer-when-downgrade', 'origin-when-cross-origin'))

    def test_map_pages_do_not_hardcode_tile_urls(self):
        """圖磚網址只能有一份 —— 散在各頁的話，下次要換又得改三個地方。"""
        import pathlib
        base = pathlib.Path(__file__).parent / 'templates' / 'attendance'
        for name in ('delivery_plan.html', 'customer_edit.html',
                     'location_correction_list.html'):
            text = (base / name).read_text()
            self.assertNotIn('L.tileLayer(', text, name)
            self.assertIn('addBaseLayer(map', text, name)

    def test_osm_subdomain_form_is_not_used_anywhere(self):
        """a./b./c.tile.openstreetmap.org 已被 OSM 廢棄，用了會被擋。"""
        import pathlib
        root = pathlib.Path(__file__).parent.parent
        for path in list(root.glob('*/templates/**/*.html')) + list(root.glob('templates/**/*.html')):
            self.assertNotIn('{s}.tile.openstreetmap.org', path.read_text(), str(path))


class HealthCheckTest(TestCase):
    """健康檢查：Railway 靠它決定新容器能不能接流量"""

    def test_returns_ok_when_the_database_answers(self):
        resp = self.client.get('/healthz')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()['ok'])

    def test_needs_no_login(self):
        """要登入的話 Railway 會拿到 302，判定新容器不健康。"""
        resp = self.client.get('/healthz')
        self.assertEqual(resp.status_code, 200)

    def test_reports_503_when_the_database_is_down(self):
        """行程活著不代表能服務 —— 資料庫連不上就要說實話。"""
        from unittest.mock import patch as _patch
        with _patch('attendance.health.connection') as conn:
            conn.cursor.side_effect = Exception('connection refused')
            resp = self.client.get('/healthz')
        self.assertEqual(resp.status_code, 503)
        self.assertFalse(resp.json()['ok'])

    def test_stays_open_during_maintenance(self):
        """擋掉的話維護期間的部署會被判定失敗。"""
        from attendance.models import MaintenanceWindow
        now = timezone.now()
        MaintenanceWindow.objects.create(starts_at=now - timedelta(hours=1),
                                         ends_at=now + timedelta(hours=1))
        self.assertEqual(self.client.get('/healthz').status_code, 200)


class RichMenuBindTimeoutTest(TestCase):
    """綁 Rich Menu 排在 gunicorn 之前，它卡住就等於網站起不來"""

    def setUp(self):
        from datetime import time as _time
        cache.clear()
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='rm1', first_name='選', last_name='單'),
            employee_id='RM1', department='外送', line_user_id='Urm1',
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0))

    @override_settings(RICHMENU_DELIVERY='r1', RICHMENU_STAFF='r2',
                       LINE_CHANNEL_ACCESS_TOKEN='t')
    @patch('attendance.management.commands.bind_richmenu.requests.post')
    def test_every_request_carries_a_timeout(self, mock_post):
        from django.core.management import call_command
        call_command('bind_richmenu', verbosity=0)
        self.assertTrue(mock_post.called)
        self.assertIn('timeout', mock_post.call_args.kwargs,
                      '沒有 timeout 的話 LINE 卡住就永遠起不來')
        self.assertGreater(mock_post.call_args.kwargs['timeout'], 0)

    @override_settings(RICHMENU_DELIVERY='r1', RICHMENU_STAFF='r2',
                       LINE_CHANNEL_ACCESS_TOKEN='t')
    @patch('attendance.management.commands.bind_richmenu.requests.post',
           side_effect=Exception('LINE 掛了'))
    def test_line_being_down_does_not_fail_the_command(self, mock_post):
        from django.core.management import call_command
        call_command('bind_richmenu', verbosity=0)      # 不該拋例外

    @override_settings(RICHMENU_DELIVERY='r1', RICHMENU_STAFF='r2',
                       LINE_CHANNEL_ACCESS_TOKEN='t')
    def test_gives_up_once_the_total_budget_is_spent(self):
        from django.core.management import call_command
        from attendance.management.commands import bind_richmenu as cmd
        from datetime import time as _time
        for i in range(2, 6):
            Employee.objects.create(
                user=User.objects.create_user(username=f'rm{i}'),
                employee_id=f'RM{i}', department='外送', line_user_id=f'Urm{i}',
                employment_type='hourly', hourly_rate=200,
                work_start_time=_time(9, 0), work_end_time=_time(18, 0))

        calls = []
        with patch.object(cmd, 'TOTAL_BUDGET', 0), \
             patch.object(cmd.requests, 'post', side_effect=lambda *a, **k: calls.append(1)):
            call_command('bind_richmenu', verbosity=0)
        self.assertEqual(calls, [], '預算用完就不該再打 LINE')


class JobAllowanceTest(TestCase):
    """職務津貼：設在員工資料上，每月自動帶入，不用逐月補登"""

    def setUp(self):
        from datetime import time as _time
        cache.clear()
        User.objects.create_user(username='boss_ja', password='pass12345',
                                 is_staff=True, is_superuser=True)
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='ja1', first_name='津', last_name='貼'),
            employee_id='JA1', department='外送',
            employment_type='hourly', hourly_rate=200, job_allowance=3000,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4,5')

    def _work(self, d):
        for kind, hm in (('clock_in', (9, 0)), ('break_start', (12, 0)),
                         ('break_end', (13, 0)), ('clock_out', (18, 0))):
            AttendanceRecord.objects.create(
                employee=self.emp, record_type=kind,
                timestamp=timezone.make_aware(datetime(d.year, d.month, d.day, *hm)),
                latitude=0, longitude=0, is_valid=True, distance_meters=0)

    def test_it_lands_in_the_salary_without_anyone_adding_it(self):
        from attendance.dashboard_views.base import calculate_salary
        self._work(date(2026, 11, 3))
        r = calculate_salary(self.emp, 2026, 11, live=True)
        self.assertEqual(r['allowance'], 3000)
        self.assertEqual(r['job_allowance'], 3000)
        self.assertEqual(r['extra_allowance'], 0)

    def test_it_applies_every_month_not_just_one(self):
        from attendance.dashboard_views.base import calculate_salary
        for m in (9, 10, 11):
            self.assertEqual(
                calculate_salary(self.emp, 2026, m, live=True)['job_allowance'], 3000)

    def test_one_off_allowances_add_on_top(self):
        from attendance.dashboard_views.base import calculate_salary
        from attendance.models import MonthlyAllowance
        MonthlyAllowance.objects.create(employee=self.emp, year=2026, month=11,
                                        amount=1500, note='年終獎金')
        r = calculate_salary(self.emp, 2026, 11, live=True)
        self.assertEqual(r['allowance'], 4500)
        self.assertEqual(r['job_allowance'], 3000)
        self.assertEqual(r['extra_allowance'], 1500)

    def test_zero_allowance_changes_nothing(self):
        from attendance.dashboard_views.base import calculate_salary
        self.emp.job_allowance = 0
        self.emp.save(update_fields=['job_allowance'])
        self.assertEqual(
            calculate_salary(self.emp, 2026, 11, live=True)['allowance'], 0)

    def test_it_is_in_the_total(self):
        from attendance.dashboard_views.base import calculate_salary
        self.emp.job_allowance = 0
        self.emp.save(update_fields=['job_allowance'])
        self._work(date(2026, 11, 3))
        without = calculate_salary(self.emp, 2026, 11, live=True)['total']
        self.emp.job_allowance = 3000
        self.emp.save(update_fields=['job_allowance'])
        with_it = calculate_salary(self.emp, 2026, 11, live=True)['total']
        self.assertEqual(with_it - without, 3000)

    def test_settling_freezes_the_amount_so_a_later_raise_does_not_change_it(self):
        from attendance.dashboard_views.base import calculate_salary
        from attendance.models import PayrollRecord
        self._work(date(2026, 11, 3))
        self.client.login(username='boss_ja', password='pass12345')
        self.client.post('/dashboard/salary/settle/', {'year': 2026, 'month': 11})

        rec = PayrollRecord.objects.get(employee=self.emp, year=2026, month=11)
        self.assertEqual(rec.job_allowance, 3000)

        self.emp.job_allowance = 8000              # 之後調薪
        self.emp.save(update_fields=['job_allowance'])
        r = calculate_salary(self.emp, 2026, 11)   # 已鎖定的月份
        self.assertEqual(r['allowance'], 3000)
        self.assertEqual(r['job_allowance'], 3000)

    def test_editing_an_employee_saves_it(self):
        self.client.login(username='boss_ja', password='pass12345')
        resp = self.client.post(f'/dashboard/employees/{self.emp.pk}/edit/', {
            'employee_id': 'JA1', 'department': '外送', 'first_name': '津',
            'last_name': '貼', 'employment_type': 'hourly', 'hourly_rate': '200',
            'job_allowance': '5500', 'work_days': '0,1,2,3,4,5',
        })
        self.assertIn(resp.status_code, (200, 302))
        self.emp.refresh_from_db()
        self.assertEqual(int(self.emp.job_allowance), 5500)

    def test_employee_list_shows_it(self):
        self.client.login(username='boss_ja', password='pass12345')
        resp = self.client.get('/dashboard/employees/')
        self.assertContains(resp, '職務津貼')
        self.assertContains(resp, '3000')


class OvertimeDecisionRollbackTest(TestCase):
    """審核錯了要退得回來，而且要留得下痕跡"""

    def setUp(self):
        from datetime import time as _time
        from attendance.models import OvertimeRequest
        cache.clear()
        self.OR = OvertimeRequest
        self.boss = User.objects.create_user(username='boss_rb', password='pass12345',
                                             is_staff=True, is_superuser=True)
        self.emp = Employee.objects.create(
            user=User.objects.create_user(username='rb1', first_name='退', last_name='回'),
            employee_id='RB1', department='外送', line_user_id='Urb1',
            employment_type='hourly', hourly_rate=200,
            work_start_time=_time(9, 0), work_end_time=_time(18, 0),
            work_days='0,1,2,3,4,5')
        self.d = date(2026, 11, 3)
        for k, hm in (('clock_in', (9, 0)), ('break_start', (12, 0)),
                      ('break_end', (13, 0)), ('clock_out', (20, 0))):
            AttendanceRecord.objects.create(
                employee=self.emp, record_type=k,
                timestamp=timezone.make_aware(datetime(2026, 11, 3, *hm)),
                latitude=0, longitude=0, is_valid=True, distance_meters=0)
        self.client.login(username='boss_rb', password='pass12345')
        # 預設把推播擋掉，不然每次決定都會真的去打 LINE（慢又吵）
        self._push = patch('attendance.utils.line_push.push').start()
        self.addCleanup(patch.stopall)

    def _decide(self, action, follow=False):
        return self.client.post(
            f'/dashboard/salary/{self.emp.pk}/overtime/decide/',
            {'date': '2026-11-03', 'action': action}, follow=follow)

    def _salary(self):
        from attendance.dashboard_views.base import calculate_salary
        return calculate_salary(self.emp, 2026, 11, live=True)

    # --- 退得回來，而且金額跟著回來 ---

    def test_approve_then_roll_back_restores_the_money(self):
        self._decide('approve')
        after = self._salary()
        self.assertEqual(after['overtime'], round(200 * 2 * 4 / 3))
        self.assertEqual(after['base'], round(480 / 60 * 200))

        self._decide('deny')                       # 退回
        back = self._salary()
        self.assertEqual(back['overtime'], 0)
        self.assertEqual(back['base'], round(600 / 60 * 200))   # 10 小時全部 ×1
        self.assertEqual(self.OR.objects.get().status, self.OR.STATUS_DENIED)

    def test_deny_then_approve_also_works(self):
        self._decide('deny')
        self.assertEqual(self._salary()['overtime'], 0)
        self._decide('approve')
        self.assertEqual(self._salary()['overtime'], round(200 * 2 * 4 / 3))

    def test_the_buttons_are_still_there_after_a_decision(self):
        """之前核准完按鈕就消失了，等於沒有退回的入口。"""
        self._decide('approve')
        resp = self.client.get(
            f'/dashboard/salary/{self.emp.pk}/detail/?year=2026&month=11')
        row = [x for x in resp.context['day_detail'] if x['date'] == self.d][0]
        self.assertEqual(row['ot_status'], 'approved')
        self.assertContains(resp, '改為不計')

    # --- 一定要有回饋 ---

    def test_changing_a_decision_says_what_changed(self):
        self._decide('approve')
        resp = self._decide('deny', follow=True)
        msgs = [str(m) for m in resp.context['messages']]
        self.assertTrue(any('改判' in m for m in msgs), msgs)

    def test_deciding_the_same_way_twice_says_nothing_changed(self):
        self._decide('approve')
        resp = self._decide('approve', follow=True)
        msgs = [str(m) for m in resp.context['messages']]
        self.assertTrue(any('已經是' in m for m in msgs), msgs)

    def test_pending_items_path_also_gives_feedback(self):
        """以前按了拒絕完全沒反應，老闆會以為成功了。"""
        self._decide('approve')
        req = self.OR.objects.get()
        resp = self.client.post(f'/dashboard/overtime/{req.pk}/deny/', follow=True)
        msgs = [str(m) for m in resp.context['messages']]
        self.assertTrue(msgs, '不能默默跳轉，一定要說發生了什麼')
        req.refresh_from_db()
        self.assertEqual(req.status, self.OR.STATUS_DENIED)

    # --- 留痕 ---

    def test_every_decision_is_audited(self):
        from attendance.models import AuditLog
        self._decide('approve')
        self._decide('deny')
        logs = AuditLog.objects.filter(target_model='OvertimeRequest').order_by('pk')
        self.assertEqual(len(logs), 2)
        self.assertEqual(logs[1].actor, self.boss)
        self.assertEqual(logs[1].changes['status'],
                         {'from': 'approved', 'to': 'denied'})
        self.assertEqual(logs[1].changes['date'], '2026-11-03')
        self.assertEqual(logs[1].changes['minutes'], 120)

    def test_revision_counts_the_decisions(self):
        self._decide('approve')
        self._decide('deny')
        self._decide('approve')
        self.assertEqual(self.OR.objects.get().revision, 3)

    def test_the_employee_is_told_every_time_even_when_flipping_back(self):
        """去重是以 24 小時為期，沒有版本號的話改回原狀態就通知不到。"""
        self._decide('approve')
        self._decide('deny')
        self._decide('approve')
        self.assertEqual(self._push.call_count, 3)

    # --- 鎖定月份 ---

    def test_a_locked_month_refuses_the_change(self):
        from attendance.models import PayrollRecord
        self._decide('approve')
        PayrollRecord.objects.create(employee=self.emp, year=2026, month=11,
                                     locked=True)
        resp = self._decide('deny', follow=True)
        msgs = [str(m) for m in resp.context['messages']]
        self.assertTrue(any('解鎖' in m for m in msgs), msgs)
        self.assertEqual(self.OR.objects.get().status, self.OR.STATUS_APPROVED)

    # --- LINE 卡片不給改判 ---

    def test_line_card_will_not_flip_an_existing_decision(self):
        """翻到舊卡片誤觸就改掉金額太危險，要改判得到後台。"""
        from attendance.utils import overtime as ot
        self._decide('approve')
        req = self.OR.objects.get()
        ok, msg = ot.decide(req, False, actor=None, allow_change=False)
        self.assertFalse(ok)
        self.assertIn('已經處理過', msg)
        self.assertIn('加班審核頁', msg)        # 要改判去哪裡，講得出來
        req.refresh_from_db()
        self.assertEqual(req.status, self.OR.STATUS_APPROVED)
