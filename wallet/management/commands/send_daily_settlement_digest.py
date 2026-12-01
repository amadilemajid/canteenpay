from datetime import datetime
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import send_mail
from django.core.management.base import BaseCommand
from django.db.models import Sum
from django.utils import timezone

from wallet.aggregator_service import reconcile_pending_topups
from wallet.models import (
    BursarCashTopUp,
    CanteenOrder,
    CanteenRefund,
    School,
    StaffProfile,
    WalletTopUp,
)


class Command(BaseCommand):
    help = (
        "Reconciles pending top-ups and emails daily settlement digests to "
        "each school's Bursar/Headteacher and platform superusers."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--date",
            type=str,
            default="",
            help="Target report date YYYY-MM-DD (defaults to today in Africa/Kampala).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Compute and print digest summary without sending emails.",
        )

    def handle(self, *args, **options):
        reconcile_summary = reconcile_pending_topups()
        raw_date = (options.get("date") or "").strip()
        if raw_date:
            report_date = datetime.strptime(raw_date, "%Y-%m-%d").date()
        else:
            report_date = timezone.localdate()
        dry_run = bool(options.get("dry_run"))
        from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@canteenpay.ug")

        platform_lines = []
        emails_sent = 0

        for school in School.objects.order_by("name"):
            online_total = (
                WalletTopUp.objects.filter(
                    student__school=school,
                    status="SUCCESSFUL",
                    created_at__date=report_date,
                ).aggregate(total=Sum("amount"))["total"]
                or Decimal("0.00")
            )
            cash_total = (
                BursarCashTopUp.objects.filter(
                    student__school=school,
                    created_at__date=report_date,
                ).aggregate(total=Sum("amount"))["total"]
                or Decimal("0.00")
            )
            gross_sales = (
                CanteenOrder.objects.filter(
                    student__school=school,
                    created_at__date=report_date,
                ).aggregate(total=Sum("amount"))["total"]
                or Decimal("0.00")
            )
            refund_total = (
                CanteenRefund.objects.filter(
                    order__student__school=school,
                    order__created_at__date=report_date,
                ).aggregate(total=Sum("amount"))["total"]
                or Decimal("0.00")
            )
            net_sales = max(gross_sales - refund_total, Decimal("0.00"))

            platform_lines.append(
                f"- {school.name} ({school.code_prefix}): Online UGX {int(online_total):,}, "
                f"Cash UGX {int(cash_total):,}, Net Sales UGX {int(net_sales):,}, Refunds UGX {int(refund_total):,}"
            )

            recipients = list(
                StaffProfile.objects.filter(
                    school=school,
                    role__in=["BURSAR", "HEADTEACHER"],
                    user__is_active=True,
                )
                .exclude(user__email="")
                .values_list("user__email", flat=True)
            )
            if recipients and not dry_run:
                send_mail(
                    subject=f"CanteenPay Daily Digest — {school.name} ({report_date:%d %b %Y})",
                    message=(
                        f"Daily Settlement Summary for {school.name} on {report_date:%Y-%m-%d}\n\n"
                        f"Online Mobile Money Top-Ups: UGX {int(online_total):,}\n"
                        f"Bursar Desk Cash Top-Ups:    UGX {int(cash_total):,}\n"
                        f"Net Canteen Sales:           UGX {int(net_sales):,}\n"
                        f"Order Refunds:               UGX {int(refund_total):,}\n\n"
                        f"View full breakdown & CSV export in /report/daily/."
                    ),
                    from_email=from_email,
                    recipient_list=recipients,
                    fail_silently=True,
                )
                emails_sent += 1

        UserModel = get_user_model()
        admin_emails = list(
            UserModel.objects.filter(is_superuser=True, is_active=True)
            .exclude(email="")
            .values_list("email", flat=True)
        )
        if admin_emails and platform_lines and not dry_run:
            send_mail(
                subject=f"CanteenPay Platform Settlement Digest ({report_date:%d %b %Y})",
                message=(
                    f"Reconciled pending top-ups: {reconcile_summary['credited']} credited, "
                    f"{reconcile_summary['failed']} failed, {reconcile_summary['still_pending']} pending.\n\n"
                    f"School Breakdown ({report_date:%Y-%m-%d}):\n"
                    + "\n".join(platform_lines)
                ),
                from_email=from_email,
                recipient_list=admin_emails,
                fail_silently=True,
            )
            emails_sent += 1

        self.stdout.write(
            self.style.SUCCESS(
                f"Digest {report_date:%Y-%m-%d}: {len(platform_lines)} school(s), "
                f"{emails_sent} email batch(es) sent (dry_run={dry_run})."
            )
        )
