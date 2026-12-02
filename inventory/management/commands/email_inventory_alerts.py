"""Email the lab managers a summary of low-stock and expiring supplies (SXFT-121).

Usage: python manage.py email_inventory_alerts
Meant to run once a day, e.g. from cron or Windows Task Scheduler.
"""

from django.core.management.base import BaseCommand

from inventory.alerts import alert_summary, email_alert_summary


class Command(BaseCommand):
    help = "Email every lab manager a summary of low-stock and expiring supplies."

    def handle(self, *args, **options):
        if not alert_summary():
            self.stdout.write("No inventory alerts. Nothing sent.")
            return
        sent = email_alert_summary()
        if sent:
            self.stdout.write(self.style.SUCCESS(f"Alert summary emailed to {sent} lab manager(s)."))
        else:
            self.stdout.write(self.style.WARNING("No email sent: no active lab manager has an email address, or sending failed (see the activity log)."))
