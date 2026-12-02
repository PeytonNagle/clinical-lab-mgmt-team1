"""Two-step result validation (SXFT-119): the technician validates first, then the pathologist.

Only a Validated order is released, so the patient portal (SXFT-128) shows status "validated" only.
"""

from django.db import transaction
from django.utils import timezone

from core.models import User
from core.utils import log_event

from .models import TestOrder


class CannotValidate(Exception):
    """The order isn't at the right step for this user. The message says why."""


def mark_completed_if_done(order):
    """Move a pending order to Completed once every test on it has a result."""
    if order.status == TestOrder.Status.PENDING and order.has_all_results():
        TestOrder.objects.filter(pk=order.pk, status=TestOrder.Status.PENDING).update(
            status=TestOrder.Status.COMPLETED
        )


def validate_results(order, user):
    """Record this user's validation step on the order and log it.

    Technician: Completed -> Technician validated.
    Pathologist: Technician validated -> Validated.
    Raises CannotValidate when the order isn't at that user's step.
    """
    if user.role == User.Role.TECHNICIAN:
        step_from = TestOrder.Status.COMPLETED
        step_to = TestOrder.Status.TECH_VALIDATED
        fields = {"tech_validated_by": user, "tech_validated_at": timezone.now()}
        action = "results_tech_validated"
    elif user.role == User.Role.PATHOLOGIST:
        step_from = TestOrder.Status.TECH_VALIDATED
        step_to = TestOrder.Status.VALIDATED
        fields = {"validated_by": user, "validated_at": timezone.now()}
        action = "results_validated"
    else:
        raise CannotValidate("Only a technician or a pathologist can validate results.")

    if order.status != step_from:
        raise CannotValidate(_wrong_step_message(order, user))
    if not order.has_all_results():
        raise CannotValidate(f"Order #{order.pk} is still missing results.")

    with transaction.atomic():
        # Only matches while the order is still at this step, so a double click can't validate twice.
        updated = TestOrder.objects.filter(pk=order.pk, status=step_from).update(status=step_to, **fields)
        if updated == 0:
            raise CannotValidate(f"Order #{order.pk} was already validated.")
        details = f"Order #{order.pk}"
        criticals = [
            f"{analyte.test_id} {value} {analyte.units}"
            for result in order.panel_results()
            for analyte, value, _ in result.critical_rows()
        ]
        if criticals:
            details += f", critical: {', '.join(criticals)}"
        log_event(user, action, patient=order.patient, details=details)
    order.refresh_from_db()
    return order


def _wrong_step_message(order, user):
    if order.status == TestOrder.Status.VALIDATED:
        return f"Order #{order.pk} is already validated."
    if user.role == User.Role.PATHOLOGIST:
        if order.status == TestOrder.Status.COMPLETED:
            return f"Order #{order.pk} needs the technician to validate it first."
        return f"Order #{order.pk} doesn't have all its results yet."
    if order.status == TestOrder.Status.TECH_VALIDATED:
        return f"Order #{order.pk} is already validated by a technician."
    return f"Order #{order.pk} doesn't have all its results yet."
