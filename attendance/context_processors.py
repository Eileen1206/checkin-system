def user_permissions(request):
    is_admin_or_finance = (
        request.user.is_authenticated and (
            request.user.is_superuser or
            request.user.groups.filter(name__in=['admin', 'finance']).exists()
        )
    )

    pending_counts = {}
    if is_admin_or_finance:
        # 待處理事項頁面上有幾個區塊，這裡就要數幾個 —— 少數一個，
        # 員工送出的東西就不會讓導覽列的紅點動，老闆根本不知道有事情進來。
        from .models import (AttendanceDispute, HolidayShift, LeaveRequest,
                             LocationCorrectionRequest, OvertimeRequest)
        pending_counts = {
            'leave_requests':        LeaveRequest.objects.filter(status='pending').count(),
            'location_corrections':  LocationCorrectionRequest.objects.filter(status='pending').count(),
            'overtime_requests':     OvertimeRequest.objects.filter(
                status=OvertimeRequest.STATUS_PENDING).count(),
            'disputes':              AttendanceDispute.objects.filter(
                status=AttendanceDispute.STATUS_PENDING).count(),
            'holiday_shifts':        HolidayShift.objects.filter(
                status=HolidayShift.STATUS_PENDING).count(),
        }
        pending_counts['total'] = sum(pending_counts.values())

    return {
        'is_admin_or_finance': is_admin_or_finance,
        'pending_counts': pending_counts,
    }

def maintenance_banner(request):
    """後台每一頁的維護預告／進行中橫幅。

    只對登入後台的人查 —— LINE webhook、LIFF 這些不會進到樣板，
    不要白白多一次查詢。
    """
    user = getattr(request, 'user', None)
    if not (user and user.is_authenticated):
        return {}

    # 中介層已經查過了，這裡只負責取用
    if hasattr(request, 'maintenance_active'):
        active, soon = request.maintenance_active, request.maintenance_upcoming
    else:
        from .models import MaintenanceWindow
        active, soon = MaintenanceWindow.relevant()

    if active:
        return {'maintenance_active': active}
    return {'maintenance_upcoming': soon}
