import uuid
from datetime import date as date_cls, timedelta
from django.db import models
from django.contrib.auth.models import User
from django.utils import timezone


class ActiveEmployeeManager(models.Manager):
    """只回傳在職員工（供員工列表 / 綁定等名單使用）。"""
    def get_queryset(self):
        return super().get_queryset().filter(is_active=True)


class TrackedEmployeeManager(models.Manager):
    """在職且列入出勤/報表（排除離職者與純管理帳號）。供出勤、薪資、請假、分析等報表使用。"""
    def get_queryset(self):
        return super().get_queryset().filter(is_active=True, is_report_visible=True)


class Employee(models.Model):
    EMPLOYMENT_TYPE_CHOICES = [
        ('monthly', '月薪制'),
        ('hourly', '時薪制'),
    ]

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='employee')
    employee_id = models.CharField('工號', max_length=20, unique=True)
    department = models.CharField('部門', max_length=50)
    phone = models.CharField('電話', max_length=20, blank=True)
    line_user_id = models.CharField('LINE User ID', max_length=50, unique=True, null=True, blank=True)
    rfid_uid = models.CharField('RFID 卡號', max_length=20, unique=True, null=True, blank=True)
    employment_type = models.CharField('薪資類型', max_length=10, choices=EMPLOYMENT_TYPE_CHOICES, default='monthly')
    hire_date = models.DateField('到職日', null=True, blank=True,
                                 help_text='用於週年制特休與年資計算')
    monthly_salary = models.DecimalField('月薪', max_digits=10, decimal_places=2, null=True, blank=True)
    hourly_rate = models.DecimalField('時薪', max_digits=8, decimal_places=2, null=True, blank=True)
    job_allowance = models.DecimalField(
        '職務津貼（每月固定）', max_digits=10, decimal_places=2, default=0,
        help_text='每個月自動加進薪資，不用逐月補登。臨時性的加給仍走「特殊加給」')
    fuel_daily_allowance = models.DecimalField('每日油費補貼', max_digits=8, decimal_places=2, default=0)
    is_delivery = models.BooleanField('是否為送貨員', default=False)
    labor_insurance_amount = models.DecimalField('勞保自負月額', max_digits=8, decimal_places=2, null=True, blank=True)
    health_insurance_amount = models.DecimalField('健保自負月額', max_digits=8, decimal_places=2, null=True, blank=True)
    work_start_time = models.TimeField('上班時間', null=True, blank=True)
    work_end_time = models.TimeField('下班時間', null=True, blank=True)
    work_days = models.CharField(
        '工作日（0=週一…6=週日，逗號分隔）',
        max_length=20,
        default='0,1,2,3,4',
        help_text='例：0,1,2,3,4 代表週一至週五',
    )
    remind_enabled = models.BooleanField('啟用打卡提醒', default=True)
    is_active = models.BooleanField('在職', default=True,
                                    help_text='取消勾選＝停用（離職）；資料保留，但不在各列表顯示')
    is_report_visible = models.BooleanField('列入出勤/報表', default=True,
                                            help_text='取消勾選＝純管理帳號，不列入出勤、薪資、請假、分析等報表')

    created_at = models.DateTimeField(auto_now_add=True)

    objects = models.Manager()          # 預設：全部（含停用 / 純管理），供編輯、復職、查舊資料
    active = ActiveEmployeeManager()    # 只在職，供員工列表 / 綁定名單
    tracked = TrackedEmployeeManager()  # 在職且列報表，供出勤 / 薪資 / 請假 / 分析等

    class Meta:
        verbose_name = '員工'
        verbose_name_plural = '員工'

    def __str__(self):
        return f"{self.employee_id} - {self.user.get_full_name() or self.user.username}"


class OfficeLocation(models.Model):
    name = models.CharField('地點名稱', max_length=100)
    latitude = models.DecimalField('緯度', max_digits=9, decimal_places=6)
    longitude = models.DecimalField('經度', max_digits=9, decimal_places=6)
    radius_meters = models.IntegerField('有效半徑（公尺）', default=100)
    is_active = models.BooleanField('啟用', default=True)

    class Meta:
        verbose_name = '公司地點'
        verbose_name_plural = '公司地點'

    def __str__(self):
        return self.name


class AttendanceRecord(models.Model):
    RECORD_TYPE_CHOICES = [
        ('clock_in', '上班打卡'),
        ('break_start', '午休開始'),
        ('break_end', '午休結束'),
        ('clock_out', '下班打卡'),
    ]
    SOURCE_CHOICES = [
        ('line',  'LINE Bot'),
        ('rfid',  'RFID'),
        ('admin', '管理員確認'),
    ]

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='records', verbose_name='員工')
    record_type = models.CharField('打卡類型', max_length=15, choices=RECORD_TYPE_CHOICES)
    timestamp = models.DateTimeField('打卡時間', default=timezone.now)
    latitude = models.DecimalField('緯度', max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField('經度', max_digits=9, decimal_places=6, null=True, blank=True)
    is_valid = models.BooleanField('GPS 驗證通過', default=True)
    distance_meters = models.IntegerField('距公司距離（公尺）', null=True, blank=True)
    source = models.CharField('打卡來源', max_length=10, choices=SOURCE_CHOICES, default='line')

    class Meta:
        verbose_name = '打卡紀錄'
        verbose_name_plural = '打卡紀錄'
        ordering = ['-timestamp']
        indexes = [
            models.Index(fields=['employee', 'timestamp']),
        ]

    def __str__(self):
        return f"{self.employee} - {self.get_record_type_display()} - {self.timestamp:%Y/%m/%d %H:%M}"

    @classmethod
    def get_today_records(cls, employee):
        today = timezone.localdate()
        return cls.objects.filter(employee=employee, timestamp__date=today)


class BindingToken(models.Model):
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='binding_tokens', verbose_name='員工')
    token = models.CharField('綁定碼', max_length=64, unique=True, default=uuid.uuid4)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField('有效期限')
    used = models.BooleanField('已使用', default=False)

    class Meta:
        verbose_name = '綁定 Token'
        verbose_name_plural = '綁定 Token'

    def __str__(self):
        return f"{self.employee} - {'已使用' if self.used else '未使用'}"

    def is_valid_token(self):
        return not self.used and timezone.now() < self.expires_at

    def save(self, *args, **kwargs):
        if not self.pk and not self.expires_at:
            self.expires_at = timezone.now() + timezone.timedelta(hours=24)
        super().save(*args, **kwargs)


class MonthlyAllowance(models.Model):
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='allowances', verbose_name='員工')
    year = models.IntegerField('年')
    month = models.IntegerField('月')
    amount = models.DecimalField('加給金額', max_digits=10, decimal_places=2)
    note = models.TextField('備註', blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, verbose_name='建立者')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = '特殊加給'
        verbose_name_plural = '特殊加給'
        unique_together = [['employee', 'year', 'month']]

    def __str__(self):
        return f"{self.employee} - {self.year}/{self.month:02d} +${self.amount}"


class Holiday(models.Model):
    """國定假日（供加班費「假日加倍」判定）。"""
    date = models.DateField('日期', unique=True)
    name = models.CharField('名稱', max_length=50, blank=True)

    class Meta:
        verbose_name = '國定假日'
        verbose_name_plural = '國定假日'
        ordering = ['date']

    def __str__(self):
        return f"{self.date} {self.name}".strip()



class LeaveRecord(models.Model):
    """員工當天不上班的紀錄，分兩種：
    - 排休：整天不來，滿足一例一休，不需原因、沒有時數。
    - 請假：原本要上班但臨時有事，有假別與時數（整天／半天／小時）。
    兩者在月曆與出勤報表一起顯示，但看得出差別。
    """
    KIND_REST = 'rest'
    KIND_LEAVE = 'leave'
    KIND_CHOICES = [
        (KIND_REST,  '排休'),
        (KIND_LEAVE, '請假'),
    ]
    # 特休僅供老闆後台標記，員工端不開放選擇
    LEAVE_TYPE_CHOICES = [
        ('annual',   '特休'),
        ('personal', '事假'),
        ('sick',     '病假'),
        ('funeral',  '喪假'),
    ]
    # 員工在 LINE 上可以自己選的假別（不含特休，特休要跟老闆談）
    EMPLOYEE_LEAVE_TYPES = ['personal', 'sick', 'funeral']
    FULL_DAY_HOURS = 8.0
    HALF_DAY_HOURS = 4.0

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='leave_records', verbose_name='員工')
    date = models.DateField('日期')
    kind = models.CharField('類別', max_length=10, choices=KIND_CHOICES, default=KIND_REST)
    leave_type = models.CharField('假別', max_length=10, choices=LEAVE_TYPE_CHOICES, blank=True,
                                  help_text='僅請假需要；排休留空')
    hours = models.FloatField('請假時數', null=True, blank=True,
                              help_text='排休為整天（留空）；請假填時數，整天為 8、半天為 4')
    reason = models.CharField('備註', max_length=100, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = '休假紀錄'
        verbose_name_plural = '休假紀錄'
        unique_together = [['employee', 'date']]
        ordering = ['-date']

    def __str__(self):
        return f"{self.employee} - {self.date}（{self.get_kind_display()}）"

    @property
    def is_rest(self):
        return self.kind == self.KIND_REST

    @property
    def is_full_day(self):
        """整天不來。排休一律整天；請假需時數達整天。
        一例一休只採計整天，請 2 小時不算「有休到」。"""
        if self.is_rest:
            return True
        return (self.hours or 0) >= self.FULL_DAY_HOURS

    @property
    def short_label(self):
        """月曆標籤用的簡短標示：排休→休、整天請假→假、部分時數→2h"""
        if self.is_rest:
            return '休'
        if self.is_full_day:
            return '假'
        return f'{self.hours or 0:g}h'

    @property
    def hours_label(self):
        """人看的時數說法：整天 / 半天 / 2 小時"""
        if self.is_rest:
            return '整天'
        h = self.hours or 0
        if h >= self.FULL_DAY_HOURS:
            return '整天'
        if h == self.HALF_DAY_HOURS:
            return '半天'
        return f'{h:g} 小時'


class LeaveRequest(models.Model):
    """員工從 LINE 送出的休假申請，核准後才會變成 LeaveRecord。

    與 LeaveRecord 一樣分排休（整天不來、可一次選多天）與請假
    （單天、有時數與假別）。員工端不開放選特休。
    """
    STATUS_CHOICES = [
        ('pending',  '待審核'),
        ('approved', '已核准'),
        ('denied',   '已拒絕'),
    ]
    employee     = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='leave_requests', verbose_name='員工')
    dates        = models.JSONField('日期')              # ['2026-05-01', '2026-05-02']
    kind         = models.CharField('類別', max_length=10, choices=LeaveRecord.KIND_CHOICES,
                                    default=LeaveRecord.KIND_REST)
    leave_type   = models.CharField('假別', max_length=10, choices=LeaveRecord.LEAVE_TYPE_CHOICES,
                                    blank=True, help_text='僅請假需要；排休留空')
    hours        = models.FloatField('請假時數', null=True, blank=True,
                                     help_text='排休為整天（留空）；請假填時數，整天為 8、半天為 4')
    status       = models.CharField('狀態', max_length=10, choices=STATUS_CHOICES, default='pending')
    requested_at = models.DateTimeField('申請時間', auto_now_add=True)
    processed_at = models.DateTimeField('處理時間', null=True, blank=True)

    class Meta:
        verbose_name = '休假申請'
        verbose_name_plural = '休假申請'
        ordering = ['-requested_at']

    def __str__(self):
        return f"{self.employee} - {','.join(self.dates)} ({self.get_status_display()})"

    @property
    def is_rest(self):
        return self.kind == LeaveRecord.KIND_REST

    @property
    def hours_label(self):
        """整天 / 半天 / 2 小時"""
        if self.is_rest:
            return '整天'
        h = self.hours or 0
        if h >= LeaveRecord.FULL_DAY_HOURS:
            return '整天'
        if h == LeaveRecord.HALF_DAY_HOURS:
            return '半天'
        return f'{h:g} 小時'

    @property
    def summary_label(self):
        """一行說明：排休・整天 ／ 請假・2 小時・病假"""
        parts = [self.get_kind_display(), self.hours_label]
        if self.leave_type:
            parts.append(self.get_leave_type_display())
        return '・'.join(parts)

    def apply_to_records(self):
        """核准後寫入實際休假紀錄；同一天已有紀錄則以這次核准的內容為準。"""
        from datetime import datetime as _dt
        records = []
        for raw in self.dates:
            d = raw if isinstance(raw, date_cls) else _dt.strptime(str(raw), '%Y-%m-%d').date()
            lr, _ = LeaveRecord.objects.update_or_create(
                employee=self.employee, date=d,
                defaults={'kind': self.kind, 'leave_type': self.leave_type,
                          'hours': self.hours},
            )
            records.append(lr)
        return records


class OvertimeRequest(models.Model):
    """加班申請：有核准才套加成倍率。

    時數由系統從打卡算出（detected_minutes），員工在網頁上勾選要申請的日子
    即可，不用自己填數字。老闆核准時可以改小（minutes），但不會超過實際超時。

    未申請或未核准的超時時數仍照 ×1 計入底薪 —— 只要出勤紀錄顯示有加班
    事實，雇主就有給付義務，「沒申請」只能等於「沒有加成」。
    """
    STATUS_PENDING = 'pending'
    STATUS_APPROVED = 'approved'
    STATUS_DENIED = 'denied'
    STATUS_CHOICES = [
        (STATUS_PENDING,  '待審核'),
        (STATUS_APPROVED, '已核准'),
        (STATUS_DENIED,   '已拒絕'),
    ]
    SOURCE_CHOICES = [
        ('line',  '員工申請'),
        ('admin', '老闆代登'),
    ]

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE,
                                 related_name='overtime_requests', verbose_name='員工')
    date = models.DateField('日期')
    day_class = models.CharField('日別', max_length=10, blank=True,
                                 help_text='申請當下的日別快照：平日／休息日／例假／國定假日')
    detected_minutes = models.IntegerField('系統偵測加班分鐘', default=0)
    minutes = models.IntegerField('核准加班分鐘', default=0,
                                  help_text='預設等於偵測值；實際計薪時仍以當天真實超時為上限')
    status = models.CharField('狀態', max_length=10, choices=STATUS_CHOICES,
                              default=STATUS_PENDING)
    source = models.CharField('來源', max_length=10, choices=SOURCE_CHOICES, default='line')
    requested_at = models.DateTimeField('申請時間', auto_now_add=True)
    revision = models.PositiveIntegerField(
        '已決定次數', default=0,
        help_text='每次核准／拒絕都加一。通知的去重鍵帶著它，改判才通知得到員工')
    processed_at = models.DateTimeField('處理時間', null=True, blank=True)
    processed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='processed_overtime', verbose_name='處理者')

    class Meta:
        verbose_name = '加班申請'
        verbose_name_plural = '加班申請'
        unique_together = [['employee', 'date']]
        ordering = ['-date']

    def __str__(self):
        return f"{self.employee} {self.date} 加班 {self.minutes} 分（{self.get_status_display()}）"

    @property
    def hours(self):
        return round(self.minutes / 60, 2)

    @property
    def hm(self):
        h, m = divmod(int(self.minutes), 60)
        if h and m:
            return f'{h}小時{m}分'
        return f'{h}小時' if h else f'{m}分'


class OvertimeFilingWindow(models.Model):
    """補申請窗口：人資開放某個月份讓員工補登漏掉的加班申請。

    某個月的加班，平常只能申請到次月 5 號（OVERTIME_FILING_DEADLINE_DAY）；
    過了期限就得開窗，開啟後該月任一天都能補。
    """
    year = models.IntegerField('年')
    month = models.IntegerField('月')
    is_open = models.BooleanField('開放中', default=True)
    note = models.CharField('備註', max_length=100, blank=True)
    opened_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                  verbose_name='開放者')
    opened_at = models.DateTimeField('開放時間', auto_now_add=True)
    closed_at = models.DateTimeField('關閉時間', null=True, blank=True)

    class Meta:
        verbose_name = '補申請窗口'
        verbose_name_plural = '補申請窗口'
        unique_together = [['year', 'month']]
        ordering = ['-year', '-month']

    def __str__(self):
        state = '開放中' if self.is_open else '已關閉'
        return f"{self.year}/{self.month:02d} 補申請（{state}）"


class ShiftOverride(models.Model):
    """當日班別：某天排的上下班時間與員工預設不同（例如只排半天）。

    只影響「幾點到幾點算正常班」——也就是遲到判定與計薪起訖，
    不影響休假與一例一休，那是 LeaveRecord 的事。
    """
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE,
                                 related_name='shift_overrides', verbose_name='員工')
    date = models.DateField('日期')
    start_time = models.TimeField('上班時間')
    end_time = models.TimeField('下班時間')
    note = models.CharField('備註', max_length=50, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = '當日班別'
        verbose_name_plural = '當日班別'
        unique_together = [['employee', 'date']]
        ordering = ['-date']

    def __str__(self):
        return f"{self.employee} {self.date} {self.label}"

    @property
    def label(self):
        return f"{self.start_time:%H:%M}–{self.end_time:%H:%M}"


class LocationCheckLog(models.Model):
    """每次到站定位驗證的紀錄，成功與失敗都留。

    定位飄掉時最難查的是「人真的不在現場」還是「這次定位不準」，
    所以連同 GPS 精度（accuracy）一起存下來供事後追查。
    """
    RESULT_PASS = 'pass'
    RESULT_TOO_FAR = 'too_far'
    RESULT_LOW_ACCURACY = 'low_accuracy'
    RESULT_CHOICES = [
        (RESULT_PASS,         '通過'),
        (RESULT_TOO_FAR,      '距離過遠'),
        (RESULT_LOW_ACCURACY, '定位精度不足'),
    ]

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE,
                                 related_name='location_checks', verbose_name='員工')
    task = models.ForeignKey('DeliveryTask', on_delete=models.SET_NULL, null=True, blank=True,
                             verbose_name='送貨任務')
    customer = models.ForeignKey('Customer', on_delete=models.SET_NULL, null=True, blank=True,
                                 verbose_name='客戶')

    lat = models.DecimalField('緯度', max_digits=9, decimal_places=6, null=True, blank=True)
    lng = models.DecimalField('經度', max_digits=9, decimal_places=6, null=True, blank=True)
    accuracy = models.IntegerField('定位精度（公尺）', null=True, blank=True,
                                   help_text='瀏覽器回報的誤差半徑，數字越大越不準')
    distance_meters = models.IntegerField('距客戶距離（公尺）', null=True, blank=True)
    allowed_meters = models.IntegerField('允許範圍（公尺）', null=True, blank=True)
    result = models.CharField('結果', max_length=15, choices=RESULT_CHOICES)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = '定位驗證紀錄'
        verbose_name_plural = '定位驗證紀錄'
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.employee} {self.created_at:%m/%d %H:%M} {self.get_result_display()}"

    @property
    def accuracy_level(self):
        """good / fair / poor：判斷這次定位可不可信。"""
        if self.accuracy is None:
            return 'unknown'
        if self.accuracy <= 30:
            return 'good'
        if self.accuracy <= 100:
            return 'fair'
        return 'poor'


class PayrollRecord(models.Model):
    """結算後凍結的薪資快照。

    結算前不存在，薪資頁看到的都是即時試算；按下「結算」後金額凍結，
    之後有人補登或修改打卡都不會動到已經發出去的薪資條。
    要修改得先解鎖，改完再重新結算。
    """
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE,
                                related_name='payroll_records', verbose_name='員工')
    year = models.IntegerField('年')
    month = models.IntegerField('月')

    # 金額（結算當下的數字，一律整數元）
    base = models.IntegerField('底薪', default=0)
    maintenance = models.IntegerField('保養費（車油錢）', default=0)
    allowance = models.IntegerField('加給合計', default=0)
    job_allowance = models.IntegerField('其中：職務津貼', default=0,
                                        help_text='結算當下的固定職務津貼，之後改薪資不影響已結算的月份')
    overtime = models.IntegerField('加班費', default=0)
    deduction = models.IntegerField('勞健保扣除', default=0)
    total = models.IntegerField('實領', default=0)

    # 出勤摘要（薪資條與統計用）
    work_minutes = models.IntegerField('工時（分鐘）', default=0)
    late_days = models.IntegerField('遲到次數', default=0)
    late_minutes = models.IntegerField('遲到分鐘', default=0)
    missed_punch = models.IntegerField('漏打卡次數', default=0)

    locked = models.BooleanField('已鎖定', default=True,
                                 help_text='解鎖後可修改打卡，重新結算會覆蓋金額')
    settled_at = models.DateTimeField('結算時間', auto_now=True)
    settled_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   verbose_name='結算者')

    class Meta:
        verbose_name = '薪資結算'
        verbose_name_plural = '薪資結算'
        unique_together = [['employee', 'year', 'month']]
        ordering = ['-year', '-month', 'employee__employee_id']

    def __str__(self):
        state = '已鎖定' if self.locked else '已解鎖'
        return f"{self.employee} {self.year}/{self.month:02d} 實領 {self.total}（{state}）"

    @property
    def work_hm(self):
        h, m = divmod(self.work_minutes, 60)
        if h and m:
            return f'{h}小時{m}分'
        return f'{h}小時' if h else f'{m}分'


class MissedPunch(models.Model):
    """漏打卡：當天有出勤事實，但該有的卡沒打齊。

    判定規則：
    - 上班與下班：有其中一張、缺另一張 → 漏打。兩張都沒有是缺勤或休假，不算。
    - 午休：只打了開始或只打了結束 → 漏打（改用分鐘計薪後午休會影響金額）。
      兩張都沒打視為當天沒休息，不算漏打 —— 半天班中途本來就不會有午休卡。

    一天最多記一次，不會因為同時漏兩張就算兩次。

    由每日檢查產生，隔天早上通知員工。老闆事後補登打卡不會抹掉這筆
    （否則計次就失去意義），誤判的可以「註銷」。
    """
    MISSING_CLOCK_IN = 'clock_in'
    MISSING_CLOCK_OUT = 'clock_out'
    MISSING_BREAK = 'break'
    MISSING_CHOICES = [
        (MISSING_CLOCK_IN,  '上班卡'),
        (MISSING_CLOCK_OUT, '下班卡'),
        (MISSING_BREAK,     '午休卡'),
    ]

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE,
                                 related_name='missed_punches', verbose_name='員工')
    date = models.DateField('日期')
    missing = models.CharField('漏打', max_length=10, choices=MISSING_CHOICES)
    notified_at = models.DateTimeField('已通知時間', null=True, blank=True)
    voided = models.BooleanField('已註銷', default=False,
                                 help_text='誤判或特殊情況，註銷後不列入計次')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = '漏打卡'
        verbose_name_plural = '漏打卡'
        unique_together = [['employee', 'date']]
        ordering = ['-date']

    def __str__(self):
        return f"{self.employee} - {self.date} 漏{self.get_missing_display()}"


class AuditLog(models.Model):
    ACTION_CHOICES = [
        ('create', '新增'),
        ('update', '修改'),
        ('delete', '刪除'),
    ]

    actor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, verbose_name='操作者')
    action = models.CharField('動作', max_length=10, choices=ACTION_CHOICES)
    target_model = models.CharField('目標 Model', max_length=50)
    target_id = models.IntegerField('目標 ID')
    changes = models.JSONField('變更內容', default=dict)
    timestamp = models.DateTimeField('操作時間', auto_now_add=True)

    class Meta:
        verbose_name = '稽核日誌'
        verbose_name_plural = '稽核日誌'
        ordering = ['-timestamp']

    def __str__(self):
        return f"{self.actor} - {self.get_action_display()} {self.target_model}#{self.target_id}"


class DeliveryTask(models.Model):
    STATUS_CHOICES = [
        ('pending', '待出發'),
        ('arrived', '已到達'),
        ('completed', '已完成'),
    ]

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='delivery_tasks', verbose_name='送貨員')
    date = models.DateField('任務日期')
    order = models.IntegerField('第幾站')
    customer_name = models.CharField('客戶名稱', max_length=100)
    address = models.CharField('地址', max_length=200)
    status = models.CharField('狀態', max_length=15, choices=STATUS_CHOICES, default='pending')
    arrived_at = models.DateTimeField('到達時間', null=True, blank=True)
    completed_at = models.DateTimeField('完成時間', null=True, blank=True)
    is_urgent = models.BooleanField('急單', default=False)
    note = models.TextField('備註', blank=True)
    customer = models.ForeignKey(
        'Customer',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        verbose_name='客戶'
    )
    session = models.ForeignKey(
        'DeliverySession',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='tasks',
        verbose_name='所屬趟次'
    )


    class Meta:
        verbose_name = '送貨任務'
        verbose_name_plural = '送貨任務'
        ordering = ['date', 'order']

    def __str__(self):
        return f"{self.employee} - {self.date} 第{self.order}站：{self.customer_name}"
    
    



    
class DeliverySession(models.Model):
    """一趟送貨行程（一次推播 + 後續臨時加站 = 一趟）"""
    employee    = models.ForeignKey(Employee, on_delete=models.CASCADE,
                                    related_name='delivery_sessions', verbose_name='送貨員')
    date        = models.DateField('任務日期')
    trip_number = models.PositiveSmallIntegerField('趟次', default=1)
    pushed_at            = models.DateTimeField('推播時間', null=True, blank=True)
    started_at           = models.DateTimeField('出發時間', null=True, blank=True)
    finished_at          = models.DateTimeField('完成時間', null=True, blank=True)
    auto_closed          = models.BooleanField('系統自動關閉', default=False)
    planned_drive_minutes = models.FloatField('ORS預估行車分鐘', null=True, blank=True)

    class Meta:
        verbose_name        = '送貨行程'
        verbose_name_plural = '送貨行程'
        unique_together     = ('employee', 'date', 'trip_number')
        ordering            = ['-date', 'trip_number']

    def duration_minutes(self):
        if self.started_at and self.finished_at:
            return int((self.finished_at - self.started_at).total_seconds() / 60)
        return None

    def is_active(self):
        return self.started_at is not None and self.finished_at is None

    def __str__(self):
        return f"{self.employee} {self.date} 第{self.trip_number}趟"


class Customer(models.Model):
    customer_id = models.CharField('客戶編號', max_length=20, unique=True)
    name        = models.CharField('客戶名稱', max_length=100)
    address     = models.CharField('地址', max_length=200)
    phone       = models.CharField('電話', max_length=50, blank=True)
    lat         = models.DecimalField('緯度', max_digits=9, decimal_places=6, null=True, blank=True)
    lng         = models.DecimalField('經度', max_digits=9, decimal_places=6, null=True, blank=True)
    is_active   = models.BooleanField('啟用', default=True)
    updated_at  = models.DateTimeField('更新時間', auto_now=True)


class LocationCorrectionRequest(models.Model):
    STATUS_CHOICES = [
        ('pending',  '待審核'),
        ('approved', '已核准'),
        ('rejected', '已拒絕'),
    ]
    customer           = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name='correction_requests', verbose_name='客戶')
    requested_by       = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='correction_requests', verbose_name='申請員工')
    requested_at       = models.DateTimeField('申請時間', auto_now_add=True)
    old_lat            = models.DecimalField('原緯度', max_digits=9, decimal_places=6, null=True, blank=True)
    old_lng            = models.DecimalField('原經度', max_digits=9, decimal_places=6, null=True, blank=True)
    new_lat            = models.DecimalField('新緯度', max_digits=9, decimal_places=6)
    new_lng            = models.DecimalField('新經度', max_digits=9, decimal_places=6)
    note               = models.TextField('備註', blank=True)
    distance_at_report = models.IntegerField('回報時距離(公尺)', null=True, blank=True)
    status             = models.CharField('狀態', max_length=10, choices=STATUS_CHOICES, default='pending')
    reviewed_by        = models.ForeignKey('auth.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='reviewed_corrections', verbose_name='審核人')
    reviewed_at        = models.DateTimeField('審核時間', null=True, blank=True)

    class Meta:
        ordering = ['-requested_at']
        verbose_name = '座標修正申請'

    def __str__(self):
        return f'{self.customer.name} — {self.get_status_display()} ({self.requested_at.date()})'


class AttendanceAnomalyDismissal(models.Model):
    """
    管理員標記某員工某天某類型的異常為「正常，不需補打卡」。
    被標記後，該筆異常不再出現在儀表板提醒中。
    """
    ANOMALY_TYPE_CHOICES = [
        ('clock_out',   '缺下班打卡'),
        ('break_start', '缺午休紀錄'),
        ('break_end',   '缺午休結束'),
    ]
    employee     = models.ForeignKey(Employee, on_delete=models.CASCADE,
                                     related_name='anomaly_dismissals', verbose_name='員工')
    date         = models.DateField('日期')
    anomaly_type = models.CharField('異常類型', max_length=20, choices=ANOMALY_TYPE_CHOICES)
    dismissed_by = models.ForeignKey('auth.User', on_delete=models.SET_NULL,
                                     null=True, verbose_name='標記人')
    dismissed_at = models.DateTimeField('標記時間', auto_now_add=True)
    note         = models.CharField('備註', max_length=100, blank=True)

    class Meta:
        unique_together = ('employee', 'date', 'anomaly_type')
        ordering = ['-dismissed_at']
        verbose_name = '出勤異常標記'

    def __str__(self):
        return f'{self.employee} {self.date} {self.get_anomaly_type_display()}'


class GpsConsentLog(models.Model):
    """
    員工對 GPS 定位使用說明的同意紀錄。
    每次條款改版（consent_version 遞增）時，員工需重新同意。
    """
    employee        = models.ForeignKey(Employee, on_delete=models.CASCADE,
                                        related_name='gps_consents', verbose_name='員工')
    consented_at    = models.DateTimeField('同意時間', auto_now_add=True)
    consent_version = models.CharField('條款版本', max_length=20)   # 例：'v1.0'
    ip_address      = models.GenericIPAddressField('IP 位址', null=True, blank=True)
    device_info     = models.CharField('裝置資訊', max_length=255, blank=True)

    class Meta:
        # 一位員工對同一版本只需同意一次
        unique_together = ('employee', 'consent_version')
        ordering = ['-consented_at']
        verbose_name = 'GPS 同意紀錄'

    def __str__(self):
        return f'{self.employee} 同意 {self.consent_version} @ {self.consented_at.strftime("%Y-%m-%d %H:%M")}'


class AttendanceDispute(models.Model):
    """員工對某天的工時／加班有異議。

    系統的時數全部從打卡算出來，所以打卡本身錯了（最常見是忘記打下班卡，
    那天工時直接算 0、也不會出現在加班清單上）員工就沒有別的管道反映。
    這張表就是那個管道：指定日期、寫清楚實際狀況，老闆去把打卡補正。

    不直接改金額 —— 更正打卡之後時數自然就對了，這樣稽核軌跡才完整。
    """
    STATUS_PENDING = 'pending'
    STATUS_RESOLVED = 'resolved'
    STATUS_DISMISSED = 'dismissed'
    STATUS_CHOICES = [
        (STATUS_PENDING, '待處理'),
        (STATUS_RESOLVED, '已處理'),
        (STATUS_DISMISSED, '不受理'),
    ]

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE,
                                 related_name='disputes', verbose_name='員工')
    date = models.DateField('日期')
    message = models.TextField('員工說明')
    status = models.CharField('狀態', max_length=10,
                              choices=STATUS_CHOICES, default=STATUS_PENDING)
    created_at = models.DateTimeField('提出時間', auto_now_add=True)
    reply = models.TextField('回覆', blank=True)
    handled_at = models.DateTimeField('處理時間', null=True, blank=True)
    handled_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True,
                                   blank=True, related_name='handled_disputes',
                                   verbose_name='處理人')

    class Meta:
        verbose_name = '工時異議'
        verbose_name_plural = '工時異議'
        ordering = ['-created_at']
        indexes = [models.Index(fields=['employee', 'date'])]

    def __str__(self):
        return f'{self.employee.employee_id} {self.date} {self.get_status_display()}'


class MaintenanceWindow(models.Model):
    """排定的系統維護時段。

    排定之後後台會出現預告橫幅；時間一到整個系統（含打卡）停掉，改顯示
    維護畫面。只有 admin 群組與超級使用者能照常進出，不然維護完沒人能把
    它關掉。

    不需要手動開關「維護中」—— 狀態一律從現在時間與起訖時間推算，
    萬一忘了關，時間到就自己結束。
    """
    starts_at = models.DateTimeField('開始時間')
    ends_at = models.DateTimeField('結束時間')
    reason = models.CharField('維護項目', max_length=100, blank=True,
                              help_text='例如：系統更新、資料庫維護')
    notice_hours = models.PositiveIntegerField(
        '提前幾小時預告', default=24,
        help_text='後台橫幅會在開始前這麼多小時出現')
    cancelled = models.BooleanField('已取消', default=False)
    created_at = models.DateTimeField('建立時間', auto_now_add=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True,
                                   blank=True, related_name='maintenance_windows',
                                   verbose_name='建立者')

    class Meta:
        verbose_name = '維護時段'
        verbose_name_plural = '維護時段'
        ordering = ['-starts_at']

    def __str__(self):
        return f'{self.starts_at:%Y-%m-%d %H:%M}–{self.ends_at:%H:%M} {self.reason}'

    def clean(self):
        from django.core.exceptions import ValidationError
        if self.ends_at and self.starts_at and self.ends_at <= self.starts_at:
            raise ValidationError({'ends_at': '結束時間要晚於開始時間。'})

    # ── 狀態一律算出來，不存欄位 ──

    def is_active(self, now=None):
        now = now or timezone.now()
        return not self.cancelled and self.starts_at <= now < self.ends_at

    def is_upcoming(self, now=None):
        """在預告期間內、還沒開始。"""
        now = now or timezone.now()
        if self.cancelled or now >= self.starts_at:
            return False
        return self.starts_at - now <= timedelta(hours=self.notice_hours)

    @property
    def minutes_long(self):
        return int((self.ends_at - self.starts_at).total_seconds() // 60)

    @classmethod
    def current(cls, now=None):
        """現在正在維護的那一筆，沒有就 None。"""
        return cls.relevant(now)[0]

    @classmethod
    def upcoming(cls, now=None):
        """下一筆在預告期間內的維護，沒有就 None。"""
        return cls.relevant(now)[1]

    @classmethod
    def relevant(cls, now=None):
        """回傳 (進行中的, 預告中的)。

        中介層與頂部橫幅都要這兩個，分開查就是每個請求三次。這裡一次撈完
        未結束的幾筆，剩下在記憶體裡判斷。
        """
        now = now or timezone.now()
        rows = list(cls.objects.filter(cancelled=False, ends_at__gt=now)
                    .order_by('starts_at')[:5])
        active = next((w for w in rows if w.starts_at <= now), None)
        soon = next((w for w in rows
                     if w.starts_at > now and w.is_upcoming(now)), None)
        return active, soon


class HolidayShift(models.Model):
    """國定假日調移（勞基法 §37）：把國定假日挪到其他工作日放。

    原本的國定假日變成正常工作日 —— 那天上班是平日工資，超過 8 小時才算
    加班；指定的那天變成國定假日 —— 不用上班、工資照給。

    期限（預設兩個月）限制的是「可以挪到多遠」，不是「過期作廢」。
    指定日一定在期限之內，所以日子一到義務就結束了，不會有扣打憑空消失
    這種事 —— 國定假日的工資是照給的，不能因為沒排到就不見。

    真正要防的是「調休日當天又被排班」：那天變成國定假日，來上班就是
    §39 加倍，錢不會少，但假還是沒放到。提醒排程盯的就是這件事。
    """
    STATUS_PENDING = 'pending'
    STATUS_APPROVED = 'approved'
    STATUS_DENIED = 'denied'
    STATUS_CANCELLED = 'cancelled'
    STATUS_CASHED = 'cashed'
    STATUS_CHOICES = [
        (STATUS_PENDING,   '待審核'),
        (STATUS_APPROVED,  '已核准'),
        (STATUS_DENIED,    '已拒絕'),
        (STATUS_CANCELLED, '已取消'),
        (STATUS_CASHED,    '已折現'),
    ]
    SOURCE_CHOICES = [
        ('line',  '員工申請'),
        ('admin', '老闆代登'),
    ]

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE,
                                 related_name='holiday_shifts', verbose_name='員工')
    source_date = models.DateField('原國定假日', help_text='這天改成正常上班')
    # 可以先不排 —— 這是一天「扣打」，不是預約。期限內隨時排、隨時改。
    target_date = models.DateField('調休日', null=True, blank=True,
                                   help_text='排定的那天改放假，工資照給；留空表示還沒排')
    used_on = models.DateField('實際休到的那天', null=True, blank=True,
                               help_text='調休日過了而且當天沒打卡，才算真的休到')
    deadline = models.DateField('最晚調到哪天',
                                help_text='申請當下算出來並凍結，之後改規則不影響已核准的')
    status = models.CharField('狀態', max_length=10, choices=STATUS_CHOICES,
                              default=STATUS_PENDING)
    source = models.CharField('來源', max_length=10, choices=SOURCE_CHOICES, default='line')
    note = models.CharField('備註', max_length=100, blank=True)

    requested_at = models.DateTimeField('申請時間', auto_now_add=True)
    processed_at = models.DateTimeField('處理時間', null=True, blank=True)
    processed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='processed_holiday_shifts', verbose_name='處理者')
    cashed_amount = models.IntegerField('折現金額', null=True, blank=True)

    class Meta:
        verbose_name = '國定假日調移'
        verbose_name_plural = '國定假日調移'
        # 一個國定假日只能調移一次
        unique_together = [['employee', 'source_date']]
        ordering = ['-source_date']

    def __str__(self):
        return f'{self.employee} {self.source_date} → {self.target_date}'

    @property
    def is_active(self):
        """有沒有在影響日別判定。排定了才會動到日別。"""
        return self.status == self.STATUS_APPROVED and self.target_date is not None

    @property
    def is_open(self):
        """扣打還在不在他手上（還沒休掉、也還沒折現）。"""
        return (self.status == self.STATUS_APPROVED
                and self.used_on is None)

    def state(self, today=None):
        """給人看的狀態：未排定 / 已排定 / 已使用 / 逾期未休。"""
        from django.utils import timezone as _tz
        today = today or _tz.localdate()
        if self.status != self.STATUS_APPROVED:
            return self.status
        if self.used_on:
            return 'used'
        if self.target_date and self.target_date > today:
            return 'scheduled'
        if self.deadline < today:
            return 'overdue'
        return 'unscheduled'

    def days_to_deadline(self, today=None):
        from django.utils import timezone as _tz
        today = today or _tz.localdate()
        return (self.deadline - today).days

    def days_left(self, today=None):
        from django.utils import timezone as _tz
        today = today or _tz.localdate()
        if not self.target_date:
            return None
        return (self.target_date - today).days
