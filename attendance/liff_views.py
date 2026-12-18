import json
import math
from django.shortcuts import render
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.conf import settings
from .models import (
    Employee, DeliveryTask, DeliverySession, Customer,
    LocationCorrectionRequest, GpsConsentLog, LocationCheckLog,
)


def _haversine_meters(lat1, lng1, lat2, lng2):
    R = 6371000
    p = math.pi / 180
    a = (math.sin((lat2 - lat1) * p / 2) ** 2 +
         math.cos(lat1 * p) * math.cos(lat2 * p) *
         math.sin((lng2 - lng1) * p / 2) ** 2)
    return 2 * R * math.asin(math.sqrt(a))


def liff_delivery_page(request):
    """LIFF 頁面：送貨到站 GPS 驗證（舊版單站）"""
    return render(request, 'liff/delivery.html', {
        'liff_id': settings.LIFF_DELIVERY_ID,
    })


@csrf_exempt
def liff_delivery_start(request):
    """POST API：員工按下「出發」，寫入趟次出發時間"""
    if request.method != 'POST':
        return JsonResponse({'ok': False}, status=405)

    from django.utils import timezone as tz
    data         = json.loads(request.body)
    session_id   = data.get('session_id')
    line_user_id = data.get('line_user_id', '').strip()

    session = None
    if session_id:
        session = DeliverySession.objects.filter(pk=session_id).first()
    if not session and line_user_id:
        emp = Employee.objects.filter(line_user_id=line_user_id).first()
        if emp:
            session = DeliverySession.objects.filter(
                employee=emp, finished_at__isnull=True
            ).order_by('-trip_number').first()

    if not session:
        return JsonResponse({'ok': False, 'error': '找不到送貨趟次'})

    if not session.started_at:
        session.started_at = tz.now()
        session.save(update_fields=['started_at'])

    return JsonResponse({'ok': True})


@csrf_exempt
def liff_delivery_finish(request):
    """POST API：完成本次運送，寫入整趟結束時間"""
    if request.method != 'POST':
        return JsonResponse({'ok': False}, status=405)

    from django.utils import timezone as tz
    data         = json.loads(request.body)
    session_id   = data.get('session_id')
    line_user_id = data.get('line_user_id', '').strip()

    session = None
    if session_id:
        session = DeliverySession.objects.filter(pk=session_id).first()
    if not session and line_user_id:
        # fallback：找最新未完成趟次
        emp = Employee.objects.filter(line_user_id=line_user_id).first()
        if emp:
            session = DeliverySession.objects.filter(
                employee=emp, finished_at__isnull=True
            ).order_by('-trip_number').first()

    if not session:
        return JsonResponse({'ok': False, 'error': '找不到送貨趟次'})

    if not session.finished_at:
        session.finished_at = tz.now()
        session.save(update_fields=['finished_at'])

    total     = session.tasks.count()
    completed = session.tasks.filter(status='completed').count()

    return JsonResponse({
        'ok':        True,
        'total':     total,
        'completed': completed,
        'duration':  session.duration_minutes(),
    })


def liff_delivery_route_page(request):
    """LIFF 頁面：完整路線管理（開始送貨入口）"""
    return render(request, 'liff/delivery_route.html', {
        'liff_route_id': settings.LIFF_DELIVERY_ROUTE_ID,
    })


@csrf_exempt
def liff_delivery_tasks_api(request):
    """GET API：回傳今日任務清單"""
    from django.utils import timezone
    line_user_id = request.GET.get('line_user_id', '').strip()
    date_str     = request.GET.get('date', str(timezone.localdate()))

    if not line_user_id:
        return JsonResponse({'ok': False, 'error': '缺少 line_user_id'})

    emp = Employee.objects.filter(line_user_id=line_user_id).first()
    if not emp:
        return JsonResponse({'ok': False, 'error': '找不到對應員工，請先綁定 LINE'})

    # 抓最新未完成的趟次
    from django.utils import timezone as tz
    session = DeliverySession.objects.filter(
        employee=emp, date=date_str, finished_at__isnull=True
    ).order_by('-trip_number').first()

    if not session:
        return JsonResponse({'ok': True, 'tasks': [], 'session_id': None})

    tasks = DeliveryTask.objects.filter(session=session).order_by('order')

    return JsonResponse({
        'ok':          True,
        'session_id':  session.pk,
        'trip_number': session.trip_number,
        'started':     session.started_at is not None,   # 是否已出發
        'tasks': [
            {
                'id':            t.pk,
                'order':         t.order,
                'customer_name': t.customer_name,
                'address':       t.address,
                'status':        t.status,
            }
            for t in tasks
        ],
    })


@csrf_exempt
def liff_delivery_complete(request):
    """AJAX API：驗證 GPS 並標記送貨完成"""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'Method not allowed'}, status=405)

    data = json.loads(request.body)
    task_id     = data.get('task_id')
    lat         = data.get('lat')
    lng         = data.get('lng')
    accuracy    = data.get('accuracy')      # 瀏覽器回報的誤差半徑（公尺）
    line_user_id = data.get('line_user_id')

    # 查任務
    try:
        task = DeliveryTask.objects.select_related('customer', 'employee__user').get(pk=task_id)
    except DeliveryTask.DoesNotExist:
        return JsonResponse({'ok': False, 'error': '找不到此送貨任務'})

    # 驗證是否為該員工的任務
    if task.employee.line_user_id != line_user_id:
        return JsonResponse({'ok': False, 'error': '無權限操作此任務'})

    if task.status == 'completed':
        return JsonResponse({'ok': False, 'error': '此站已標記完成'})

    from django.utils import timezone as tz

    # 客戶沒有座標 → 直接完成，不驗證
    cust = task.customer
    if not cust or not cust.lat or not cust.lng:
        from django.utils import timezone
        task.status = 'completed'
        task.completed_at = timezone.localtime()
        task.save()
        return JsonResponse({'ok': True, 'message': f'✅ 第 {task.order} 站（{task.customer_name}）完成！', 'validated': False})

    # 計算距離
    distance = _haversine_meters(float(lat), float(lng), float(cust.lat), float(cust.lng))
    allowed = getattr(settings, 'DELIVERY_ARRIVAL_METERS', 500)
    max_accuracy = getattr(settings, 'GPS_MAX_ACCURACY_METERS', 200)
    acc = int(accuracy) if accuracy is not None else None

    def _log(result):
        LocationCheckLog.objects.create(
            employee=task.employee, task=task, customer=cust,
            lat=lat, lng=lng, accuracy=acc,
            distance_meters=int(distance), allowed_meters=allowed,
            result=result,
        )

    # 定位本身就不可信時，不要誤判成「距離太遠」——那是兩回事
    if acc is not None and acc > max_accuracy and distance > allowed:
        _log(LocationCheckLog.RESULT_LOW_ACCURACY)
        return JsonResponse({
            'ok': False,
            'error': (f'⚠️ 定位精度不足（誤差約 {acc} 公尺）\n'
                      f'請走到戶外或遠離建築物再試一次'),
            'accuracy': acc,
            'low_accuracy': True,
        })

    if distance <= allowed:
        from django.utils import timezone
        task.status = 'completed'
        task.completed_at = timezone.localtime()
        task.save()
        _log(LocationCheckLog.RESULT_PASS)
        return JsonResponse({
            'ok': True,
            'message': f'✅ 位置驗證通過（距客戶 {int(distance)} 公尺）\n第 {task.order} 站（{task.customer_name}）完成！',
            'validated': True,
            'distance': int(distance),
            'accuracy': acc,
        })

    _log(LocationCheckLog.RESULT_TOO_FAR)
    return JsonResponse({
        'ok': False,
        'error': f'❌ 距離客戶 {int(distance)} 公尺，需在 {allowed} 公尺內',
        'distance': int(distance),
        'accuracy': acc,
        'too_far': True,
        'customer_id': task.customer_id,
    })


@csrf_exempt
def liff_report_location(request):
    """員工回報客戶座標錯誤"""
    if request.method != 'POST':
        return JsonResponse({'ok': False}, status=405)

    line_user_id = request.POST.get('line_user_id', '').strip()
    customer_id  = request.POST.get('customer_id', '').strip()
    new_lat      = request.POST.get('lat', '').strip()
    new_lng      = request.POST.get('lng', '').strip()
    note         = request.POST.get('note', '').strip()
    distance     = request.POST.get('distance', '').strip()

    emp = Employee.objects.filter(line_user_id=line_user_id).first()
    if not emp:
        return JsonResponse({'ok': False, 'error': '找不到員工'})

    customer = Customer.objects.filter(pk=customer_id).first()
    if not customer:
        return JsonResponse({'ok': False, 'error': '找不到客戶'})

    try:
        LocationCorrectionRequest.objects.create(
            customer=customer,
            requested_by=emp,
            old_lat=customer.lat,
            old_lng=customer.lng,
            new_lat=new_lat,
            new_lng=new_lng,
            note=note,
            distance_at_report=int(distance) if distance.isdigit() else None,
        )
        return JsonResponse({'ok': True, 'message': '已送出申請，待管理員審核'})
    except Exception as e:
        return JsonResponse({'ok': False, 'error': str(e)})


def liff_check_consent(request):
    """
    GET API：確認員工是否已同意目前版本的 GPS 使用條款。
    回傳 { consented: true/false, version: "v1.0" }
    """
    from django.conf import settings
    line_user_id = request.GET.get('line_user_id', '').strip()
    version      = settings.GPS_CONSENT_VERSION

    if not line_user_id:
        return JsonResponse({'ok': False, 'error': '缺少 line_user_id'}, status=400)

    emp = Employee.objects.filter(line_user_id=line_user_id).first()
    if not emp:
        return JsonResponse({'ok': False, 'error': '找不到對應員工'}, status=404)

    consented = GpsConsentLog.objects.filter(
        employee=emp, consent_version=version
    ).exists()

    return JsonResponse({'ok': True, 'consented': consented, 'version': version})


@csrf_exempt
def liff_gps_consent(request):
    """
    POST API：員工按下「我同意」，寫入同意紀錄。
    Body JSON: { line_user_id, device_info (optional) }
    """
    if request.method != 'POST':
        return JsonResponse({'ok': False}, status=405)

    from django.conf import settings
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'ok': False, 'error': '格式錯誤'}, status=400)

    line_user_id = data.get('line_user_id', '').strip()
    device_info  = data.get('device_info', '').strip()[:255]
    version      = settings.GPS_CONSENT_VERSION

    if not line_user_id:
        return JsonResponse({'ok': False, 'error': '缺少 line_user_id'}, status=400)

    emp = Employee.objects.filter(line_user_id=line_user_id).first()
    if not emp:
        return JsonResponse({'ok': False, 'error': '找不到對應員工'}, status=404)

    # 取得 IP（考慮 proxy）
    ip = (request.META.get('HTTP_X_FORWARDED_FOR', '') or '').split(',')[0].strip() \
         or request.META.get('REMOTE_ADDR')

    GpsConsentLog.objects.get_or_create(
        employee=emp,
        consent_version=version,
        defaults={
            'ip_address':  ip or None,
            'device_info': device_info,
        }
    )

    return JsonResponse({'ok': True, 'version': version})


# ═══════════════════ 加班申請（整月一覽，勾選後一起送出）═══════════════════

def _employee_from_line(data):
    """LIFF 的身分來源與既有端點一致：LINE profile 的 userId。"""
    uid = (data.get('line_user_id') or '').strip()
    if not uid:
        return None, uid
    return Employee.objects.filter(line_user_id=uid).first(), uid


def liff_overtime_page(request):
    """LIFF 頁面：這個月的加班一覽，勾選要申請的日子一次送出。"""
    return render(request, 'liff/overtime.html', {
        'liff_id': settings.LIFF_OVERTIME_ID,
    })


@csrf_exempt
def liff_overtime_list(request):
    """POST：回傳某月的加班一覽。不帶年月就給當月。"""
    if request.method != 'POST':
        return JsonResponse({'ok': False}, status=405)

    from django.utils import timezone as tz
    from .utils import overtime as ot

    data = json.loads(request.body or '{}')
    emp, uid = _employee_from_line(data)
    if not emp:
        return JsonResponse({'ok': False, 'error': '查無此員工，請先綁定 LINE。'})

    today = tz.localdate()
    try:
        year = int(data.get('year') or today.year)
        month = int(data.get('month') or today.month)
    except (TypeError, ValueError):
        year, month = today.year, today.month
    if not 1 <= month <= 12:
        year, month = today.year, today.month

    view = ot.month_view(emp, year, month, today)
    view.update({
        'ok': True,
        'name': emp.user.get_full_name() or emp.user.username,
        'is_current_month': (year, month) == (today.year, today.month),
    })
    return JsonResponse(view)


@csrf_exempt
def liff_overtime_submit(request):
    """POST：一次送出多天的加班申請。

    每一天都重新驗一次範圍與時數，不信前端送來的數字。
    """
    if request.method != 'POST':
        return JsonResponse({'ok': False}, status=405)

    from datetime import datetime as _dt
    from .models import OvertimeRequest
    from .utils import overtime as ot, payroll
    from . import line_overtime

    data = json.loads(request.body or '{}')
    emp, uid = _employee_from_line(data)
    if not emp:
        return JsonResponse({'ok': False, 'error': '查無此員工，請先綁定 LINE。'})

    dates = data.get('dates') or []
    if not isinstance(dates, list) or not dates:
        return JsonResponse({'ok': False, 'error': '沒有選擇任何日期。'})
    if len(dates) > 31:
        return JsonResponse({'ok': False, 'error': '一次最多 31 天。'})

    created, rejected = [], []
    for raw in dates:
        try:
            d = _dt.strptime(str(raw), '%Y-%m-%d').date()
        except ValueError:
            rejected.append({'date': str(raw), 'reason': '日期格式錯誤'})
            continue

        ok, reason = ot.can_file(emp, d)
        if not ok:
            rejected.append({'date': str(d), 'reason': reason})
            continue

        cls, minutes = payroll.overtime_minutes(emp, d)
        if not payroll.worth_filing(minutes):
            # 「不需要申請」不等於「不給錢」—— 訊息一定要帶出仍會計薪，
            # 不然員工會以為這段時間被吃掉了
            reason = ('這天沒有加班時數' if minutes <= 0 else
                      f'超時未滿 {payroll.filing_threshold_minutes()} 分鐘，'
                      f'不需要申請（時數仍會照常計薪，只是沒有加成）')
            rejected.append({'date': str(d), 'reason': reason})
            continue

        req, is_new = OvertimeRequest.objects.get_or_create(
            employee=emp, date=d,
            defaults={'day_class': cls, 'detected_minutes': minutes,
                      'minutes': minutes, 'source': 'line'},
        )
        if is_new:
            created.append(req)
        else:
            rejected.append({'date': str(d), 'reason': '已經申請過了'})

    if created:
        line_overtime.notify_manager_batch(created)

    return JsonResponse({
        'ok': True,
        'created': [{'date': str(r.date), 'hm': r.hm} for r in created],
        'rejected': rejected,
    })


@csrf_exempt
def liff_dispute_submit(request):
    """POST：對某天的工時提出異議。

    日期不限於有加班的那幾天 —— 忘記打下班卡的話那天工時算 0、
    根本不會出現在清單上，那正是最需要反映的情況。
    """
    from datetime import datetime as _dt
    from django.utils import timezone as tz
    from .models import AttendanceDispute
    from .utils import overtime as ot

    if request.method != 'POST':
        return JsonResponse({'ok': False}, status=405)

    data = json.loads(request.body or '{}')
    emp, uid = _employee_from_line(data)
    if not emp:
        return JsonResponse({'ok': False, 'error': '查無此員工，請先綁定 LINE。'})

    message = (data.get('message') or '').strip()
    if len(message) < 5:
        return JsonResponse({'ok': False, 'error': '請多寫一點，讓老闆知道實際狀況。'})
    if len(message) > 500:
        return JsonResponse({'ok': False, 'error': '說明太長了，請精簡到 500 字以內。'})

    try:
        d = _dt.strptime(str(data.get('date', '')), '%Y-%m-%d').date()
    except ValueError:
        return JsonResponse({'ok': False, 'error': '請選擇日期。'})

    today = tz.localdate()
    if d > today:
        return JsonResponse({'ok': False, 'error': '還沒到的日子沒辦法提異議。'})
    if (today - d).days > 92:
        return JsonResponse({'ok': False, 'error': '只能反映最近三個月內的日子。'})

    if AttendanceDispute.objects.filter(
            employee=emp, date=d,
            status=AttendanceDispute.STATUS_PENDING).exists():
        return JsonResponse({'ok': False,
                             'error': f'{d} 已經提過異議，老闆還在處理中。'})

    dispute = AttendanceDispute.objects.create(
        employee=emp, date=d, message=message)
    _notify_manager_dispute(dispute, locked=ot.is_locked(emp, d.year, d.month))
    return JsonResponse({'ok': True, 'date': str(d)})


def _notify_manager_dispute(dispute, locked=False):
    from django.conf import settings as st
    from . import line_ui
    from .utils import line_push, payroll

    manager_id = getattr(st, 'MANAGER_LINE_USER_ID', '')
    if not manager_id:
        return

    emp = dispute.employee
    name = emp.user.get_full_name() or emp.user.username
    cls, minutes = payroll.overtime_minutes(emp, dispute.date)
    body = [
        line_ui.text(f'{name}　工時有異議', size='lg', weight='bold'),
        line_ui.text(f'{line_ui.fmt_date(dispute.date)}　{cls}',
                     size='sm', color=line_ui.COLOR_MUTED),
        {'type': 'separator', 'margin': 'md'},
        line_ui.text(f'系統目前算出的加班：{payroll.fmt_hm(minutes) if minutes else "0"}',
                     size='sm'),
        line_ui.text(f'員工說明：{dispute.message[:120]}', size='sm'),
    ]
    if locked:
        body.append(line_ui.text('⚠ 該月已結算鎖定，要改金額需先解鎖。',
                                 size='xs', color=line_ui.COLOR_OVERTIME))
    body.append(line_ui.text('請到後台的「待處理事項」處理。',
                             size='xs', color=line_ui.COLOR_MUTED))

    line_push.push_once(
        manager_id,
        [line_ui.flex(f'{name} 對 {dispute.date} 的工時有異議',
                      line_ui.bubble('工時異議', line_ui.COLOR_LEAVE, body, []))],
        dedupe_key=f'dispute_{dispute.pk}',
    )


# ───────────────────── 國定假日調移 ─────────────────────

def liff_holiday_page(request):
    """LIFF 頁面：可以調移的國定假日，以及自己已經調的。"""
    return render(request, 'liff/holiday.html', {
        'liff_id': settings.LIFF_HOLIDAY_ID,
    })


@csrf_exempt
def liff_holiday_list(request):
    """POST：可申請的國定假日 ＋ 我的調移紀錄。"""
    if request.method != 'POST':
        return JsonResponse({'ok': False}, status=405)

    from .utils import holiday_shift as hs

    data = json.loads(request.body or '{}')
    emp, _uid = _employee_from_line(data)
    if not emp:
        return JsonResponse({'ok': False, 'error': '查無此員工，請先綁定 LINE。'})

    view = hs.month_view(emp)
    view.update({
        'ok': True,
        'name': emp.user.get_full_name() or emp.user.username,
        'months': hs.window_months(),
    })
    return JsonResponse(view)


@csrf_exempt
def liff_holiday_submit(request):
    """POST：申請把某個國定假日調到另一天。"""
    if request.method != 'POST':
        return JsonResponse({'ok': False}, status=405)

    from datetime import datetime as _dt
    from . import line_holiday
    from .utils import holiday_shift as hs

    data = json.loads(request.body or '{}')
    emp, _uid = _employee_from_line(data)
    if not emp:
        return JsonResponse({'ok': False, 'error': '查無此員工，請先綁定 LINE。'})

    raw_target = (data.get('target') or '').strip()
    try:
        source = _dt.strptime(str(data.get('source', '')), '%Y-%m-%d').date()
        target = _dt.strptime(raw_target, '%Y-%m-%d').date() if raw_target else None
    except ValueError:
        return JsonResponse({'ok': False, 'error': '日期格式錯誤'})

    shift, msg = hs.apply_for(emp, source, target, source='line',
                              note=(data.get('note') or '')[:100])
    if not shift:
        return JsonResponse({'ok': False, 'error': msg})

    line_holiday.notify_manager(shift)
    return JsonResponse({'ok': True, 'message': msg})


@csrf_exempt
def liff_holiday_change(request):
    """POST：改調休日。只要那天還沒到就能改。"""
    if request.method != 'POST':
        return JsonResponse({'ok': False}, status=405)

    from datetime import datetime as _dt
    from .models import HolidayShift
    from .utils import holiday_shift as hs

    data = json.loads(request.body or '{}')
    emp, _uid = _employee_from_line(data)
    if not emp:
        return JsonResponse({'ok': False, 'error': '查無此員工，請先綁定 LINE。'})

    raw = (data.get('target') or '').strip()
    try:
        target = _dt.strptime(raw, '%Y-%m-%d').date() if raw else None
        shift = HolidayShift.objects.get(pk=int(data.get('pk', 0)), employee=emp)
    except (ValueError, HolidayShift.DoesNotExist):
        return JsonResponse({'ok': False, 'error': '找不到這筆調移'})

    ok, msg = hs.change_target(shift, target)
    return JsonResponse({'ok': ok, 'message' if ok else 'error': msg})
