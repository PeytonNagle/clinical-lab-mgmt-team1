from django.contrib.auth.views import LoginView
from django.urls import path

from . import views
from .forms import PatientLoginForm, ProviderLoginForm, StaffLoginForm

urlpatterns = [
    path("", views.home, name="home"),
    path("home/<str:role>/", views.role_home, name="role_home"),
    path(
        "accounts/login/",
        LoginView.as_view(authentication_form=StaffLoginForm, redirect_authenticated_user=True),
        name="login",
    ),
    # Patient and provider tabs post here (SXFT-126). Same page; extra_context picks the open tab.
    path(
        "accounts/login/patient/",
        LoginView.as_view(
            authentication_form=PatientLoginForm, redirect_authenticated_user=True,
            extra_context={"active_tab": "patient"},
        ),
        name="patient_login",
    ),
    path(
        "accounts/login/provider/",
        LoginView.as_view(
            authentication_form=ProviderLoginForm, redirect_authenticated_user=True,
            extra_context={"active_tab": "provider"},
        ),
        name="provider_login",
    ),
    path("accounts/logout/", views.StaffLogoutView.as_view(), name="logout"),
    path("accounts/password/set/", views.SetFirstPasswordView.as_view(), name="set_password"),
    path("accounts/password/change/", views.ChangePasswordView.as_view(), name="change_password"),
    path("staff/register/", views.register_staff, name="register_staff"),
    path("lab-info/", views.lab_info, name="lab_info"),
    path("accounts/locked/", views.locked_accounts, name="locked_accounts"),
    path("accounts/locked/unlock/", views.unlock_account, name="unlock_account"),
]
