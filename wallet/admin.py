import uuid

from django import forms
from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import User
from django.core.mail import send_mail
from django.shortcuts import render
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html

from .import_service import build_pin_slip, import_students_csv, mint_pin
from .kyc_service import make_stage2_token
from .models import (
    AuditLog,
    BursarCashTopUp,
    CanteenMenuItem,
    CanteenOrder,
    CanteenRefund,
    School,
    SchoolOnboardingRequest,
    StaffProfile,
    Student,
    WalletTopUp,
)
from .sms_service import is_valid_phone, send_welcome_pin_sms
from .views import _user_scoped_school, wallet_card_pages


class CsvImportForm(forms.Form):
    school = forms.ModelChoiceField(queryset=School.objects.all())
    csv_file = forms.FileField(
        help_text=(
            "Required columns: full_name, class_stream. "
            "Optional: parent_phone, pin, student_reg_no. "
            "School admission-number columns are ignored."
        )
    )


class StudentAdminForm(forms.ModelForm):
    pin = forms.CharField(
        max_length=10,
        required=False,
        help_text="Enter a new PIN to set or change it. Leave blank to keep the existing PIN.",
    )

    class Meta:
        model = Student
        fields = "__all__"

    def save(self, commit=True):
        instance = super().save(commit=False)
        raw_pin = self.cleaned_data.get("pin")
        if raw_pin:
            instance.pin_hash = make_password(raw_pin)
        if commit:
            instance.save()
        return instance


class _SchoolScopedAdminMixin:
    """Restricts admin changelists and foreign-key choices to StaffProfile.school."""

    school_filter_field = "school"

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        scoped_school = _user_scoped_school(request.user)
        if scoped_school is not None:
            return qs.filter(**{self.school_filter_field: scoped_school.pk})
        return qs

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        scoped_school = _user_scoped_school(request.user)
        if scoped_school is not None:
            if db_field.name == "school":
                kwargs["queryset"] = School.objects.filter(pk=scoped_school.pk)
            elif db_field.name == "student":
                kwargs["queryset"] = Student.objects.filter(school=scoped_school)
            elif db_field.name == "order":
                kwargs["queryset"] = CanteenOrder.objects.filter(student__school=scoped_school)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


class CanteenMenuItemInline(admin.TabularInline):
    """Inline editor for a school's canteen menu items in School admin."""
    model = CanteenMenuItem
    extra = 1
    fields = ("name", "default_price", "sort_order", "is_active")


@admin.register(School)
class SchoolAdmin(_SchoolScopedAdminMixin, admin.ModelAdmin):
    school_filter_field = "pk"
    list_display = ("name", "code_prefix", "daily_spend_limit", "created_at")
    search_fields = ("name", "code_prefix")
    inlines = [CanteenMenuItemInline]

    def get_readonly_fields(self, request, obj=None):
        readonly = list(super().get_readonly_fields(request, obj=obj))
        if not request.user.is_superuser:
            if "subaccount_id" not in readonly:
                readonly.append("subaccount_id")
            if obj is not None and "code_prefix" not in readonly:
                readonly.append("code_prefix")
        return tuple(readonly)


@admin.register(CanteenMenuItem)
class CanteenMenuItemAdmin(_SchoolScopedAdminMixin, admin.ModelAdmin):
    list_display = ("name", "school", "default_price", "sort_order", "is_active")
    list_filter = ("school", "is_active")
    search_fields = ("name", "school__name")
    ordering = ("school", "sort_order", "name")


@admin.register(Student)
class StudentAdmin(_SchoolScopedAdminMixin, admin.ModelAdmin):
    form = StudentAdminForm
    list_display = (
        "student_reg_no",
        "full_name",
        "class_stream",
        "school",
        "wallet_balance",
        "is_active",
    )
    search_fields = ("student_reg_no", "full_name", "class_stream", "parent_phone")
    list_filter = ("school", "is_active")
    exclude = ("pin_hash",)
    readonly_fields = ("wallet_balance", "failed_pin_attempts", "pin_locked_until")
    actions = ["print_wallet_cards", "reset_pin_and_print_slip"]
    change_list_template = "admin/wallet/student_changelist.html"

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                "import-csv/",
                self.admin_site.admin_view(self.import_csv),
                name="wallet_student_import_csv",
            ),
        ]
        return custom_urls + urls

    def import_csv(self, request):
        scoped_school = _user_scoped_school(request.user)
        if request.method == "POST":
            form = CsvImportForm(request.POST, request.FILES)
            if scoped_school is not None:
                form.fields["school"].queryset = School.objects.filter(pk=scoped_school.pk)
            if form.is_valid():
                school = scoped_school or form.cleaned_data["school"]
                try:
                    decoded_file = request.FILES["csv_file"].read().decode("utf-8-sig")
                except UnicodeDecodeError:
                    self.message_user(
                        request,
                        "Could not read that file as UTF-8. Save the CSV as UTF-8 and try again.",
                        level=messages.ERROR,
                    )
                    return render(
                        request,
                        "admin/wallet/csv_form.html",
                        {
                            **self.admin_site.each_context(request),
                            "form": form,
                            "title": "Bulk Import Students via CSV",
                        },
                    )

                result = import_students_csv(
                    school, decoded_file, send_sms_fn=send_welcome_pin_sms
                )
                if result["header_error"]:
                    self.message_user(
                        request,
                        result["header_error"],
                        level=messages.ERROR,
                    )
                    return render(
                        request,
                        "admin/wallet/csv_form.html",
                        {
                            **self.admin_site.each_context(request),
                            "form": form,
                            "title": "Bulk Import Students via CSV",
                        },
                    )

                return self._render_pin_slips(
                    request,
                    title="One-Time Take-Home PIN Slips",
                    slips=result["slips"],
                    errors=result["errors"],
                    created_count=result["created_count"],
                    updated_count=result["updated_count"],
                    single=False,
                )
        else:
            form = CsvImportForm()
            if scoped_school is not None:
                form.fields["school"].queryset = School.objects.filter(pk=scoped_school.pk)
                form.fields["school"].initial = scoped_school

        context = {
            **self.admin_site.each_context(request),
            "form": form,
            "title": "Bulk Import Students via CSV",
        }
        return render(request, "admin/wallet/csv_form.html", context)

    @admin.action(description="Print CanteenPay Wallet Cards")
    def print_wallet_cards(self, request, queryset):
        students = queryset.select_related("school")
        return render(
            request,
            "wallet/wallet_cards.html",
            {"pages": wallet_card_pages(students)},
        )

    def _render_pin_slips(
        self,
        request,
        *,
        title: str,
        slips: list,
        errors: list,
        created_count: int,
        updated_count: int,
        single: bool,
    ):
        return render(
            request,
            "wallet/pin_slip.html",
            {
                **self.admin_site.each_context(request),
                "title": title,
                "slips": slips,
                "errors": errors,
                "created_count": created_count,
                "updated_count": updated_count,
                "single": single,
            },
        )

    @admin.action(description="Reset PIN & Print Single PIN Slip")
    def reset_pin_and_print_slip(self, request, queryset):
        slips = []
        for student in queryset.select_related("school"):
            minted_pin = mint_pin()
            student.set_pin(minted_pin)
            student.failed_pin_attempts = 0
            student.pin_locked_until = None
            student.save(
                update_fields=["pin_hash", "failed_pin_attempts", "pin_locked_until"]
            )
            if is_valid_phone(student.parent_phone):
                send_welcome_pin_sms(
                    parent_phone=student.parent_phone,
                    student_name=student.full_name,
                    class_stream=student.class_stream,
                    code=student.student_reg_no,
                    pin=minted_pin,
                )
            slips.append(build_pin_slip(student, minted_pin))

        return self._render_pin_slips(
            request,
            title="One-Time PIN Slip",
            slips=slips,
            errors=[],
            created_count=len(slips),
            updated_count=0,
            single=True,
        )


@admin.register(WalletTopUp)
class WalletTopUpAdmin(_SchoolScopedAdminMixin, admin.ModelAdmin):
    school_filter_field = "student__school"
    list_display = ("student", "amount", "platform_fee", "status", "created_at")
    list_filter = ("status",)
    readonly_fields = (
        "student",
        "momo_reference_id",
        "payer_phone",
        "amount",
        "platform_fee",
        "status",
        "created_at",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(CanteenOrder)
class CanteenOrderAdmin(_SchoolScopedAdminMixin, admin.ModelAdmin):
    school_filter_field = "student__school"
    list_display = ("student", "amount", "items_note", "attendant", "created_at")
    search_fields = ("student__student_reg_no", "student__full_name", "attendant__username")
    readonly_fields = ("student", "attendant", "idempotency_key", "amount", "items_note", "created_at")


@admin.register(CanteenRefund)
class CanteenRefundAdmin(_SchoolScopedAdminMixin, admin.ModelAdmin):
    school_filter_field = "order__student__school"
    list_display = ("order", "amount", "reason", "refunded_by", "created_at")
    readonly_fields = ("refunded_by", "created_at")

    def save_model(self, request, obj, form, change):
        if not change and not obj.refunded_by:
            obj.refunded_by = request.user
        super().save_model(request, obj, form, change)

    def has_module_permission(self, request):
        return (
            request.user.is_active
            and request.user.is_staff
            and super().has_module_permission(request)
        )

    def has_view_permission(self, request, obj=None):
        return (
            request.user.is_active
            and request.user.is_staff
            and super().has_view_permission(request, obj=obj)
        )

    def has_add_permission(self, request):
        return (
            request.user.is_active
            and request.user.is_staff
            and super().has_add_permission(request)
        )

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(BursarCashTopUp)
class BursarCashTopUpAdmin(_SchoolScopedAdminMixin, admin.ModelAdmin):
    school_filter_field = "student__school"
    list_display = ("student", "amount", "receipt_note", "received_by", "created_at")
    search_fields = ("student__student_reg_no", "student__full_name", "receipt_note")
    readonly_fields = ("received_by", "created_at")

    def save_model(self, request, obj, form, change):
        if not change and not obj.received_by:
            obj.received_by = request.user
        super().save_model(request, obj, form, change)

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


def _allocate_school_prefix(school_name: str) -> str:
    """Derives a unique 3-to-5-char school prefix from the school's name."""
    letters = "".join(ch for ch in (school_name or "").upper() if ch.isalpha())
    base = (letters[:3] or "SCH").ljust(3, "X")
    if not School.objects.filter(code_prefix=base).exists():
        return base
    for idx in range(1, 100):
        candidate = f"{base[:2]}{idx % 10}" if idx < 10 else f"{base[0]}{idx:02d}"
        if not School.objects.filter(code_prefix=candidate).exists():
            return candidate
    return f"S{uuid.uuid4().hex[:4].upper()}"


@admin.register(SchoolOnboardingRequest)
class SchoolOnboardingRequestAdmin(admin.ModelAdmin):
    list_display = (
        "school_name",
        "school_type",
        "moe_reg_no",
        "district",
        "contact_name",
        "contact_nid",
        "nin_verification_status",
        "contact_phone",
        "phone_verified",
        "status_badge",
        "stage2_completed_at",
        "created_at",
    )
    list_filter = ("status", "nin_verification_status", "school_type", "phone_verified", "district")
    search_fields = (
        "school_name",
        "moe_reg_no",
        "district",
        "contact_name",
        "contact_nid",
        "contact_phone",
        "contact_email",
    )
    readonly_fields = (
        "phone_verified",
        "consent_accepted_at",
        "consent_version",
        "reviewed_by",
        "reviewed_at",
        "stage2_link",
        "stage2_completed_at",
        "created_at",
    )
    actions = ["approve_and_create_school", "mark_declined"]

    @admin.display(description="Stage 2 Bank & Docs Link")
    def stage2_link(self, obj):
        if obj.status != "APPROVED":
            return "Available after approval."
        path_url = reverse("school_stage2_page", args=[make_stage2_token(obj.id)])
        return format_html('<a href="{}" target="_blank">{}</a>', path_url, path_url)

    @admin.display(description="Status", ordering="status")
    def status_badge(self, obj):
        colors = {
            "APPROVED": ("#065f46", "#d1fae5"),
            "DECLINED": ("#991b1b", "#fef2f2"),
            "CONTACTED": ("#1e40af", "#dbeafe"),
            "PENDING": ("#92400e", "#fef3c7"),
        }
        fg, bg = colors.get(obj.status, ("#374151", "#f3f4f6"))
        return format_html(
            '<span style="padding:2px 8px;border-radius:999px;font-weight:700;'
            'font-size:11px;color:{};background:{};">{}</span>',
            fg,
            bg,
            obj.get_status_display(),
        )

    @admin.action(description="Approve KYC & Create School Record")
    def approve_and_create_school(self, request, queryset):
        from django.conf import settings as django_settings

        created_schools = 0
        approved_count = 0
        last_stage2_url = ""
        now = timezone.now()
        for req in queryset:
            school = School.objects.filter(name__iexact=req.school_name).first()
            if school is None:
                school = School.objects.create(
                    name=req.school_name,
                    code_prefix=_allocate_school_prefix(req.school_name),
                )
                created_schools += 1
            req.status = "APPROVED"
            req.reviewed_by = request.user
            req.reviewed_at = now
            req.save(update_fields=["status", "reviewed_by", "reviewed_at"])
            token = make_stage2_token(req.id)
            stage2_path = f"/schools/onboarding/stage2/{token}/"
            try:
                stage2_url = request.build_absolute_uri(stage2_path)
            except Exception:
                stage2_url = stage2_path
            last_stage2_url = stage2_url
            if req.contact_email:
                send_mail(
                    subject=f"CanteenPay Uganda — {req.school_name} Approved (Complete Stage 2 Bank Setup)",
                    message=(
                        f"Hello {req.contact_name},\n\n"
                        f"Your school onboarding request for {req.school_name} has been approved.\n"
                        f"Assigned CanteenPay Code Prefix: {school.code_prefix}\n\n"
                        f"Please complete Stage 2 KYC (settlement bank account & school licence upload) "
                        f"within 14 days using this secure link:\n{stage2_url}\n\n"
                        f"Thank you,\nCanteenPay Uganda Onboarding Team"
                    ),
                    from_email=getattr(django_settings, "DEFAULT_FROM_EMAIL", "noreply@canteenpay.ug"),
                    recipient_list=[req.contact_email],
                    fail_silently=True,
                )
            AuditLog.objects.create(
                actor=request.user,
                school=school,
                action="KYC_APPROVED",
                target_ref=str(req.id)[:8].upper(),
                details=f"Approved onboarding for {req.school_name} (MoE {req.moe_reg_no}, NIN {req.contact_nid}).",
            )
            approved_count += 1
        extra_msg = f" Stage 2 link: {last_stage2_url}" if approved_count == 1 and last_stage2_url else ""
        self.message_user(
            request,
            f"Approved {approved_count} onboarding request(s) ({created_schools} new School record(s) created).{extra_msg}",
            level=messages.SUCCESS,
        )

    @admin.action(description="Decline selected onboarding requests")
    def mark_declined(self, request, queryset):
        now = timezone.now()
        updated = 0
        for req in queryset:
            req.status = "DECLINED"
            req.reviewed_by = request.user
            req.reviewed_at = now
            req.save(update_fields=["status", "reviewed_by", "reviewed_at"])
            AuditLog.objects.create(
                actor=request.user,
                action="KYC_DECLINED",
                target_ref=str(req.id)[:8].upper(),
                details=f"Declined onboarding for {req.school_name}.",
            )
            updated += 1
        self.message_user(
            request,
            f"Marked {updated} onboarding request(s) as Declined.",
            level=messages.WARNING,
        )


@admin.register(AuditLog)
class AuditLogAdmin(_SchoolScopedAdminMixin, admin.ModelAdmin):
    list_display = ("created_at", "action", "actor", "school", "target_ref", "ip_address")
    list_filter = ("action", "school")
    search_fields = ("action", "target_ref", "details", "actor__username")
    readonly_fields = ("actor", "school", "action", "target_ref", "details", "ip_address", "created_at")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(StaffProfile)
class StaffProfileAdmin(admin.ModelAdmin):
    list_display = ("user", "school", "role", "created_at")
    list_filter = ("role", "school")
    search_fields = ("user__username", "school__name", "school__code_prefix")
    readonly_fields = ("created_at",)


class StaffProfileInline(admin.StackedInline):
    model = StaffProfile
    can_delete = True
    extra = 0


try:
    admin.site.unregister(User)
except admin.sites.NotRegistered:
    pass


@admin.register(User)
class CanteenPayUserAdmin(BaseUserAdmin):
    inlines = (StaffProfileInline,)
