from django.urls import path

from . import views

urlpatterns = [
    path('check-in/settings/', views.CheckInSettingsView.as_view(), name='check_in_settings'),
    path('check-in/kiosks/add/', views.KioskAddView.as_view(), name='kiosk_add'),
    path('check-in/kiosks/<int:pk>/remove/', views.KioskRemoveView.as_view(), name='kiosk_remove'),
    path('members/<int:pk>/check-in-pin/', views.MemberPinView.as_view(), name='member_check_in_pin'),
]
