from django.urls import path

from . import kiosk_views

urlpatterns = [
    path('', kiosk_views.KioskHomeView.as_view(), name='kiosk_home'),
    path('class/<int:session_pk>/', kiosk_views.KioskClassView.as_view(), name='kiosk_class'),
    path('class/<int:session_pk>/<int:member_pk>/', kiosk_views.KioskPinView.as_view(), name='kiosk_pin'),
    path('scan/', kiosk_views.KioskScanView.as_view(), name='kiosk_scan'),
]
