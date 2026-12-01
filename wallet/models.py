import uuid
from decimal import Decimal
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.contrib.auth.hashers import make_password, check_password

from .sms_service import send_cash_topup_receipt_sms, send_refund_receipt_sms


class School(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=150)
    code_prefix = models.CharField(
        max_length=5,
        unique=True,
        help_text="Short 3-letter school prefix, e.g. YMB or ARG",
    )
    subaccount_id = models.CharField(
        max_length=100,
        blank=True,
        help_text="Aggregator Split Subaccount ID (e.g., Flutterwave RS_xxxx) so funds go straight to the school.",
    )
    settlement_account_details = models.CharField(
        max_length=200,
        blank=True,
        help_text="School Bank Name & Account Number or Official MoMo Merchant Code",
    )
    momo_merchant_code = models.CharField(max_length=50, blank=True)
    daily_spend_limit = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("5000.00")
    )
    low_balance_threshold = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("2000.00"),
        help_text="Send a low-balance SMS alert when a student's balance drops at or below this UGX amount (0 disables).",
    )
    sms_on_purchase = models.BooleanField(
        default=True,
        help_text="Send SMS receipts to parents after canteen purchases.",
    )
    sms_purchase_min_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
        help_text="Only send purchase SMS when order amount reaches at least this UGX threshold (0 = every purchase).",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        self.code_prefix = (self.code_prefix or "").strip().upper()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


def allocate_student_reg_no(school):
    """
    Next globally unique code for this school: PREFIX-0001, PREFIX-0002, ...
    The school row is locked so two imports cannot issue the same serial.
    """
    prefix = (school.code_prefix or "").strip().upper()
    if not prefix:
        raise ValueError("Set the school code prefix before issuing CanteenPay codes.")

    with transaction.atomic():
        locked = School.objects.select_for_update().get(pk=school.pk)
        prefix = locked.code_prefix.strip().upper()
        stem = f"{prefix}-"
        max_serial = 0
        existing = Student.objects.filter(student_reg_no__startswith=stem).values_list(
            "student_reg_no", flat=True
        )
        for reg_no in existing:
            suffix = reg_no[len(stem):]
            if suffix.isdigit():
                max_serial = max(max_serial, int(suffix))

        serial = max_serial + 1
        while True:
            candidate = f"{prefix}-{serial:04d}"
            if not Student.objects.filter(student_reg_no=candidate).exists():
                return candidate
            serial += 1


class Student(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    school = models.ForeignKey(School, on_delete=models.CASCADE, related_name="students")
    student_reg_no = models.CharField(
        max_length=50,
        unique=True,
        blank=True,
        help_text="Leave blank on create to auto-issue PREFIX-0001. Unique across every school.",
    )
    full_name = models.CharField(max_length=120)
    class_stream = models.CharField(
        max_length=40,
        blank=True,
        default="",
        help_text="e.g. S.1 East, S.4 A",
    )
    parent_phone = models.CharField(max_length=20, blank=True, default="")
    pin_hash = models.CharField(max_length=255)
    wallet_balance = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    daily_spend_limit = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Optional daily spend cap in UGX for this student. Leave blank to use the school's default limit.",
    )
    low_balance_threshold = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Optional low-balance SMS threshold in UGX (0 disables alerts). Leave blank to use the school default.",
    )
    low_balance_alert_sent = models.BooleanField(default=False)
    parent_frozen = models.BooleanField(
        default=False,
        help_text="Parents can temporarily freeze a lost card from the Parent Portal.",
    )
    failed_pin_attempts = models.PositiveSmallIntegerField(default=0)
    pin_locked_until = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(default=True)

    def effective_daily_spend_limit(self) -> Decimal:
        if self.daily_spend_limit is not None:
            return self.daily_spend_limit
        return self.school.daily_spend_limit

    def effective_low_balance_threshold(self) -> Decimal:
        if self.low_balance_threshold is not None:
            return self.low_balance_threshold
        return self.school.low_balance_threshold

    def maybe_reset_low_balance_flag(self):
        """Resets low_balance_alert_sent once balance rises above threshold."""
        if self.low_balance_alert_sent and self.wallet_balance > self.effective_low_balance_threshold():
            self.low_balance_alert_sent = False
            return True
        return False

    def set_pin(self, raw_pin: str):
        self.pin_hash = make_password(raw_pin)

    def verify_pin(self, raw_pin: str) -> bool:
        return check_password(raw_pin, self.pin_hash)

    def save(self, *args, **kwargs):
        reg_no = (self.student_reg_no or "").strip().upper()
        if reg_no:
            self.student_reg_no = reg_no
            super().save(*args, **kwargs)
            return
        if not self.school_id:
            raise ValueError("A school is required before a CanteenPay code can be issued.")
        # Hold the school row lock until this insert commits so two creates
        # cannot be handed the same PREFIX-serial.
        with transaction.atomic():
            self.student_reg_no = allocate_student_reg_no(self.school)
            super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.full_name} ({self.student_reg_no})"


class WalletTopUp(models.Model):
    STATUS_CHOICES = [
        ("PENDING", "Pending"),
        ("SUCCESSFUL", "Successful"),
        ("FAILED", "Failed"),
    ]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    student = models.ForeignKey(Student, on_delete=models.CASCADE, related_name="topups")
    momo_reference_id = models.UUIDField(unique=True, default=uuid.uuid4)
    payer_phone = models.CharField(max_length=20)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    platform_fee = models.DecimalField(max_digits=10, decimal_places=2)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="PENDING")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.student.student_reg_no} - UGX {self.amount} ({self.status})"


class CanteenOrder(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    student = models.ForeignKey(Student, on_delete=models.CASCADE, related_name="orders")
    attendant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="canteen_orders",
    )
    idempotency_key = models.CharField(max_length=64, unique=True, null=True, blank=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    items_note = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.student.full_name} - UGX {self.amount}"


class CanteenRefund(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    order = models.OneToOneField(
        CanteenOrder, on_delete=models.CASCADE, related_name="refund"
    )
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    reason = models.CharField(max_length=255)
    refunded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="canteen_refunds",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def clean(self):
        if self.amount is None or self.amount <= 0:
            raise ValidationError({"amount": "Refund amount must be greater than zero."})
        if self.order_id and self.amount > self.order.amount:
            raise ValidationError(
                {"amount": "Refund amount cannot exceed the original order amount."}
            )

    def save(self, *args, **kwargs):
        if not self._state.adding:
            super().save(*args, **kwargs)
            return

        self.clean()
        with transaction.atomic():
            student = (
                Student.objects.select_for_update()
                .select_related("school")
                .get(pk=self.order.student_id)
            )
            student.wallet_balance += self.amount
            update_fields = ["wallet_balance"]
            if student.maybe_reset_low_balance_flag():
                update_fields.append("low_balance_alert_sent")
            student.save(update_fields=update_fields)
            super().save(*args, **kwargs)

            parent_phone = student.parent_phone
            student_name = student.full_name
            student_reg = student.student_reg_no
            school_obj = student.school
            refund_amount_str = str(self.amount)
            refund_int = int(self.amount)
            new_balance_str = str(student.wallet_balance)
            reason_copy = self.reason
            order_ref = str(self.order_id)[:8].upper()

            def _after_refund():
                send_refund_receipt_sms(
                    parent_phone=parent_phone,
                    student_name=student_name,
                    amount_refunded=refund_amount_str,
                    new_balance=new_balance_str,
                    reason=reason_copy,
                    order_ref=order_ref,
                    school=school_obj,
                    student=student,
                )
                Notification.objects.create(
                    school=school_obj,
                    target_role="BURSAR_HEAD",
                    category="REFUND",
                    title=f"Refund Issued: UGX {refund_int:,} ({student_name})",
                    body=(
                        f"Refunded UGX {refund_int:,} for {student_name} ({student_reg}), "
                        f"order {order_ref}. Reason: {reason_copy or '—'}"
                    ),
                    link_url="/report/daily/",
                )

            transaction.on_commit(_after_refund)

    def __str__(self):
        return f"Refund {self.order.student.student_reg_no} - UGX {self.amount}"


class BursarCashTopUp(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    student = models.ForeignKey(
        Student, on_delete=models.CASCADE, related_name="cash_topups"
    )
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    receipt_note = models.CharField(max_length=255, blank=True)
    received_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="received_cash_topups",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def clean(self):
        if self.amount is None or self.amount <= 0:
            raise ValidationError({"amount": "Cash top-up amount must be greater than zero."})

    def save(self, *args, **kwargs):
        if not self._state.adding:
            super().save(*args, **kwargs)
            return

        self.clean()
        with transaction.atomic():
            student = (
                Student.objects.select_for_update()
                .select_related("school")
                .get(pk=self.student_id)
            )
            student.wallet_balance += self.amount
            update_fields = ["wallet_balance"]
            if student.maybe_reset_low_balance_flag():
                update_fields.append("low_balance_alert_sent")
            student.save(update_fields=update_fields)
            super().save(*args, **kwargs)

            parent_phone = student.parent_phone
            student_name = student.full_name
            student_reg = student.student_reg_no
            school_obj = student.school
            amount_str = str(self.amount)
            amount_int = int(self.amount)
            receipt_note_copy = self.receipt_note
            new_balance_str = str(student.wallet_balance)
            recorded_by = (
                (self.received_by.get_full_name() or self.received_by.username)
                if self.received_by_id
                else ""
            )
            cash_ref = f"CASH-{str(self.id)[:8].upper()}"

            def _after_cash():
                send_cash_topup_receipt_sms(
                    parent_phone=parent_phone,
                    student_name=student_name,
                    amount_deposited=amount_str,
                    receipt_note=receipt_note_copy,
                    new_balance=new_balance_str,
                    recorded_by=recorded_by,
                    tx_ref=cash_ref,
                    school=school_obj,
                    student=student,
                )
                by_label = f" by {recorded_by}" if recorded_by else ""
                Notification.objects.create(
                    school=school_obj,
                    target_role="HEADTEACHER",
                    category="CASH_TOPUP",
                    title=f"Cash Deposit: UGX {amount_int:,} ({student_name})",
                    body=(
                        f"{student_name} ({student_reg}) received UGX {amount_int:,} "
                        f"at the bursar desk{by_label}. Ref: {cash_ref}."
                    ),
                    link_url="/report/daily/",
                )

            transaction.on_commit(_after_cash)

    def __str__(self):
        return f"Cash {self.student.student_reg_no} - UGX {self.amount}"


class StaffProfile(models.Model):
    ROLE_CHOICES = [
        ("CANTEEN", "Canteen Attendant"),
        ("BURSAR", "School Bursar"),
        ("HEADTEACHER", "Headteacher / Auditor"),
    ]
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="staff_profile",
    )
    school = models.ForeignKey(
        School,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="staff_members",
        help_text="Assign a school to restrict this staff account strictly to that school's students and reports.",
    )
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default="CANTEEN")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        school_label = self.school.name if self.school_id else "All Schools (Global)"
        return f"{self.user.username} - {school_label} ({self.role})"


class SchoolOnboardingRequest(models.Model):
    STATUS_CHOICES = [
        ("PENDING", "Pending Review"),
        ("CONTACTED", "Contacted"),
        ("APPROVED", "Onboarded"),
        ("DECLINED", "Declined"),
    ]
    SCHOOL_TYPE_CHOICES = [
        ("PRIVATE", "Private School"),
        ("GOVERNMENT", "Government / UPE / USE School"),
        ("COMMUNITY", "Community / Faith-Based School"),
    ]
    NIN_STATUS_CHOICES = [
        ("PENDING", "Pending"),
        ("FORMAT_VALID", "Format Valid — Pending ID Review"),
        ("NIRA_VERIFIED", "Verified via NIRA"),
        ("REJECTED", "NIN Rejected"),
    ]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    school_name = models.CharField(max_length=150)
    school_type = models.CharField(
        max_length=20, choices=SCHOOL_TYPE_CHOICES, default="PRIVATE"
    )
    moe_reg_no = models.CharField(
        max_length=60,
        blank=True,
        default="",
        help_text="Ministry of Education & Sports registration / EMIS number",
    )
    district = models.CharField(max_length=80)
    approx_students = models.PositiveIntegerField(default=300)
    contact_name = models.CharField(max_length=120)
    contact_role = models.CharField(max_length=60, default="Bursar / Headteacher")
    contact_nid = models.CharField(
        max_length=30,
        blank=True,
        default="",
        help_text="Uganda National ID (NIN) of authorized school contact",
    )
    nin_verification_status = models.CharField(
        max_length=20, choices=NIN_STATUS_CHOICES, default="PENDING"
    )
    contact_phone = models.CharField(max_length=20)
    phone_verified = models.BooleanField(default=False)
    contact_email = models.EmailField(blank=True, default="")
    consent_accepted_at = models.DateTimeField(null=True, blank=True)
    consent_version = models.CharField(max_length=20, blank=True, default="2026-v1")
    notes = models.TextField(blank=True, default="")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="PENDING")
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="reviewed_onboarding_requests",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_notes = models.TextField(blank=True, default="")
    bank_name = models.CharField(max_length=100, blank=True, default="")
    bank_account_name = models.CharField(max_length=150, blank=True, default="")
    bank_account_number = models.CharField(max_length=60, blank=True, default="")
    bank_branch = models.CharField(max_length=100, blank=True, default="")
    momo_merchant_code = models.CharField(max_length=50, blank=True, default="")
    licence_doc = models.FileField(
        upload_to="kyc_docs/licences/", blank=True, null=True
    )
    bank_proof_doc = models.FileField(
        upload_to="kyc_docs/bank_proofs/", blank=True, null=True
    )
    stage2_completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.school_name} ({self.district}) - {self.status}"


class CanteenMenuItem(models.Model):
    """School-configurable canteen menu item shown on the POS page."""

    school = models.ForeignKey(
        School, on_delete=models.CASCADE, related_name="menu_items"
    )
    name = models.CharField(max_length=100)
    default_price = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Suggested price in UGX (attendant can override at POS).",
    )
    is_active = models.BooleanField(default=True)
    sort_order = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["sort_order", "name"]

    def __str__(self):
        price = f" (UGX {int(self.default_price):,})" if self.default_price else ""
        return f"{self.name}{price}"


class AuditLog(models.Model):
    """Immutable compliance & security audit trail for KYC, refunds, cash-in, and controls."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="audit_logs",
    )
    school = models.ForeignKey(
        School,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="audit_logs",
    )
    action = models.CharField(max_length=60)
    target_ref = models.CharField(max_length=80, blank=True, default="")
    details = models.TextField(blank=True, default="")
    ip_address = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.action} ({self.target_ref or '-'})"


class Notification(models.Model):
    """In-app operational notification for school staff and platform superusers."""

    TARGET_ROLE_CHOICES = [
        ("ALL_SCHOOL", "All School Staff"),
        ("BURSAR_HEAD", "Bursar & Headteacher"),
        ("HEADTEACHER", "Headteacher Only"),
        ("PLATFORM_ADMIN", "Platform Admin"),
    ]
    CATEGORY_CHOICES = [
        ("TOPUP", "Mobile Money Top-Up"),
        ("CASH_TOPUP", "Bursar Cash Deposit"),
        ("REFUND", "Order Refund"),
        ("PIN_LOCKOUT", "PIN Security Lockout"),
        ("WALLET_CONTROL", "Parent Wallet Control"),
        ("KYC_SUBMITTED", "New School KYC"),
        ("KYC_STAGE2", "Stage 2 Bank/Licence"),
        ("SYSTEM", "System Alert"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    school = models.ForeignKey(
        School,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="notifications",
        help_text="Null for platform-wide superuser notifications.",
    )
    target_role = models.CharField(
        max_length=24, choices=TARGET_ROLE_CHOICES, default="BURSAR_HEAD"
    )
    category = models.CharField(
        max_length=24, choices=CATEGORY_CHOICES, default="SYSTEM"
    )
    title = models.CharField(max_length=140)
    body = models.TextField(blank=True, default="")
    link_url = models.CharField(max_length=240, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"[{self.category}] {self.title}"


class NotificationRead(models.Model):
    """Tracks per-user read status so multi-staff schools do not dismiss alerts for each other."""

    notification = models.ForeignKey(
        Notification, on_delete=models.CASCADE, related_name="reads"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notification_reads",
    )
    read_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("notification", "user")]


class SmsDeliveryLog(models.Model):
    """Audit log of every outbound SMS attempt (SENT / FAILED / SKIPPED) for troubleshooting & cost tracking."""

    STATUS_CHOICES = [
        ("SENT", "Sent"),
        ("FAILED", "Failed"),
        ("SKIPPED", "Skipped (Dev/Unconfigured)"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    school = models.ForeignKey(
        School,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="sms_logs",
    )
    student = models.ForeignKey(
        Student,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="sms_logs",
    )
    event_type = models.CharField(max_length=40, default="GENERAL")
    recipient_phone = models.CharField(max_length=32)
    message = models.TextField()
    mode = models.CharField(max_length=20, default="LOCAL")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="SENT")
    provider_response = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.event_type} -> {self.recipient_phone} ({self.status})"
