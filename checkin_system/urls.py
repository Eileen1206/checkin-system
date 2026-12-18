from django.conf import settings
from django.contrib import admin
from django.contrib.auth.views import LoginView
from django.urls import path, include
from django.views.generic import RedirectView
from attendance import health, liff_views

handler404 = 'django.views.defaults.page_not_found'
handler500 = 'django.views.defaults.server_error'

# 逾時提示要講出實際幾分鐘，所以把設定值餵給樣板，改設定時文案才不會說謊
_idle_minutes = max(getattr(settings, 'ADMIN_SESSION_IDLE_SECONDS', 1800) // 60, 1)

urlpatterns = [
    # 健康檢查要排在最前面，而且不經過任何需要登入／維護判斷的東西
    path('healthz', health.healthz, name='healthz'),
    path('admin/', admin.site.urls),
    # 擺在 auth.urls 之前蓋掉內建的 login，名稱仍是 'login'
    path('accounts/login/',
         LoginView.as_view(extra_context={'idle_minutes': _idle_minutes}),
         name='login'),
    path('accounts/', include('django.contrib.auth.urls')),
    path('attendance/', include('attendance.urls', namespace='attendance')),
    path('reports/', include('reports.urls', namespace='reports')),
    path('dashboard/', include('attendance.dashboard_urls', namespace='dashboard')),
    path('liff/delivery/', liff_views.liff_delivery_page, name='liff_delivery'),
    path('liff/delivery/complete/', liff_views.liff_delivery_complete, name='liff_delivery_complete'),
    path('liff/delivery/route/', liff_views.liff_delivery_route_page, name='liff_delivery_route'),
    path('liff/delivery/tasks/', liff_views.liff_delivery_tasks_api, name='liff_delivery_tasks'),
    path('liff/delivery/start/',  liff_views.liff_delivery_start,  name='liff_delivery_start'),
    path('liff/delivery/finish/', liff_views.liff_delivery_finish, name='liff_delivery_finish'),
    path('liff/delivery/report-location/', liff_views.liff_report_location, name='liff_report_location'),
    path('liff/overtime/', liff_views.liff_overtime_page, name='liff_overtime'),
    path('liff/overtime/list/', liff_views.liff_overtime_list, name='liff_overtime_list'),
    path('liff/overtime/submit/', liff_views.liff_overtime_submit, name='liff_overtime_submit'),
    path('liff/overtime/dispute/', liff_views.liff_dispute_submit, name='liff_dispute_submit'),
    path('liff/holiday/', liff_views.liff_holiday_page, name='liff_holiday'),
    path('liff/holiday/list/', liff_views.liff_holiday_list, name='liff_holiday_list'),
    path('liff/holiday/submit/', liff_views.liff_holiday_submit, name='liff_holiday_submit'),
    path('liff/holiday/change/', liff_views.liff_holiday_change, name='liff_holiday_change'),
    path('liff/gps/check-consent/',  liff_views.liff_check_consent, name='liff_check_consent'),
    path('liff/gps/consent/',        liff_views.liff_gps_consent,   name='liff_gps_consent'),
    path('', RedirectView.as_view(url='/dashboard/', permanent=False)),
]
