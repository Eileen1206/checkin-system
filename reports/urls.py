from django.urls import path
from . import views, weekly

app_name = 'reports'

urlpatterns = [
    path('', views.report, name='report'),
    path('weekly/', weekly.weekly, name='weekly'),
    path('weekly/export/xlsx/', weekly.monthly_xlsx, name='weekly_monthly_xlsx'),
    path('record/<int:pk>/edit/', views.edit_record, name='edit_record'),
    path('record/<int:pk>/delete/', views.delete_record, name='delete_record'),
    path('export/csv/', views.export_attendance_csv, name='export_attendance_csv'),
]
