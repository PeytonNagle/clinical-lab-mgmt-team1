"""Patient and provider portal (SXFT-29): validated results only, and only their own."""

import secrets

from django.contrib import messages
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.text import slugify
from django.views.decorators.http import require_POST

from core.decorators import role_required
from core.models import PORTAL_ROLES, User
from core.utils import log_event

from .models import PANEL_MODELS, Patient, TestOrder


def portal_orders(user):
    """The validated orders this portal user may see, newest validation first.

    A patient sees the orders of the patient record linked to their account. A provider sees the
    orders that name their license ID as the ordering physician. Anything not validated stays hidden.
    """
    validated = TestOrder.objects.filter(status=TestOrder.Status.VALIDATED)
    if user.role == User.Role.PATIENT:
        orders = validated.filter(patient__user=user)
    elif user.role == User.Role.HEALTHCARE_PROVIDER and user.license_id:
        orders = validated.filter(physician_license_id=user.license_id)
    else:
        return validated.none()
    result_names = [model._meta.model_name for model in PANEL_MODELS.values()]
    return (
        orders.select_related("patient", *result_names)
        .prefetch_related("tests")
        .order_by("-validated_at", "-pk")
    )


@role_required(*PORTAL_ROLES)
def portal(request):
    user = request.user
    orders = list(portal_orders(user))
    result_names = [model._meta.model_name for model in PANEL_MODELS.values()]
    for order in orders:
        # A panel with no result raises on access, so getattr's default skips it.
        order.results = [r for r in (getattr(order, name, None) for name in result_names) if r]
    if user.role == User.Role.PATIENT:
        linked = Patient.objects.filter(user=user).exists()
    else:
        linked = bool(user.license_id)
    return render(request, "lab/portal.html", {"orders": orders, "linked": linked})


def portal_username(patient):
    """First initial plus last name, e.g. "jdoe", with a number added if that username is taken."""
    base = slugify(f"{patient.first_name[:1]}{patient.last_name}").replace("-", "") or "patient"
    username, n = base, 1
    while User.objects.filter(username=username).exists():
        n += 1
        username = f"{base}{n}"
    return username


@role_required(User.Role.LAB_MANAGER)
@require_POST
def create_portal_login(request, pk):
    """Give a patient a portal login with a temporary password, shown once (SXFT-126)."""
    patient = get_object_or_404(Patient, pk=pk, is_active=True)
    if patient.user_id:
        messages.info(request, f"{patient} already has a portal login: {patient.user.username}.")
        return redirect("patient_detail", patient.pk)

    temporary_password = secrets.token_urlsafe(12)
    with transaction.atomic():
        user = User(
            username=portal_username(patient), first_name=patient.first_name, last_name=patient.last_name,
            email=patient.email, role=User.Role.PATIENT, must_change_password=True,
        )
        user.set_password(temporary_password)
        user.save()
        patient.user = user
        patient.save(update_fields=["user"])
    log_event(request.user, "portal_login_created", patient=patient, details=f"Username {user.username}")
    return render(
        request,
        "lab/portal_login_created.html",
        {"patient": patient, "new_user": user, "temporary_password": temporary_password},
    )
