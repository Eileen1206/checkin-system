from .base import (
    require_group, get_today_status, get_work_hours, WORK_DAY_CHOICES, calculate_salary,
)
from .attendance_views import (
    index, add_record, daily_records, dismiss_anomaly, rfid_page, rfid_checkin,
)
from .employee_views import (
    binding_list, generate_token, employee_list, employee_add, employee_edit,
    employee_toggle_active,
)
from .customer_views import (
    import_customers, search_customer, customer_list, customer_edit, geocode_customers, parse_gmaps_url,
    location_correction_list, location_correction_review,
)
from .delivery_views import (
    delivery_push, delivery_add_task, delivery_delete_task, delivery_reorder, delivery_plan, delivery_today,
    approve_clockout, location_check_log,
)
from .salary_views import (
    salary, add_allowance, export_salary_excel, salary_detail, salary_calc_api,
    salary_settle, salary_unlock, payslip, overtime_decide,
)
from .maintenance_views import maintenance
from .overtime_views import overtime_review, overtime_batch
from .leave_views import (
    leave_calendar, leave_add_api, leave_delete_api, leave_add, leave_delete,
    leave_request_list, leave_request_approve, leave_request_deny,
    pending_items, missed_punch_void, shift_delete_api,
    overtime_approve, overtime_deny, overtime_window_toggle, dispute_handle,
    holiday_shift_decide, holiday_shift_change, holiday_shift_resolve,
)
from .analytics_views import (
    analytics_attendance, analytics_delivery, analytics_customer,
)
from .payroll_views import (
    annual_leave, holiday_list,
)

__all__ = [
    'require_group', 'get_today_status', 'get_work_hours', 'WORK_DAY_CHOICES', 'calculate_salary',
    'index', 'add_record', 'daily_records', 'dismiss_anomaly', 'rfid_page', 'rfid_checkin',
    'binding_list', 'generate_token', 'employee_list', 'employee_add', 'employee_edit',
    'employee_toggle_active',
    'import_customers', 'search_customer', 'customer_list', 'customer_edit', 'geocode_customers', 'parse_gmaps_url',
    'location_correction_list', 'location_correction_review', 'location_check_log',
    'delivery_push', 'delivery_add_task', 'delivery_delete_task', 'delivery_reorder', 'delivery_plan', 'delivery_today', 'approve_clockout',
    'salary', 'add_allowance', 'export_salary_excel', 'salary_detail', 'salary_calc_api',
    'leave_calendar', 'leave_add_api', 'leave_delete_api', 'leave_add', 'leave_delete',
    'leave_request_list', 'leave_request_approve', 'leave_request_deny', 'pending_items',
    'missed_punch_void', 'shift_delete_api',
    'overtime_approve', 'overtime_deny', 'overtime_window_toggle', 'dispute_handle',
    'overtime_review', 'overtime_batch',
    'holiday_shift_decide', 'holiday_shift_change', 'holiday_shift_resolve',
    'maintenance',
    'salary_settle', 'salary_unlock', 'payslip', 'overtime_decide',
    'analytics_attendance', 'analytics_delivery', 'analytics_customer',
    'annual_leave', 'holiday_list',
]
