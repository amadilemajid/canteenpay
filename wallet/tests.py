import json
import re
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib import admin as django_admin
from django.contrib.auth.hashers import check_password
from django.contrib.auth.models import Permission, User
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client, RequestFactory, TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from wallet import sms_service
from wallet.views import LOOKUP_RATE_LIMIT
from wallet.models import (
    BursarCashTopUp,
    CanteenOrder,
    CanteenRefund,
    School,
    Student,
    WalletTopUp,
)


class CanteenPayProductionTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.attendant = User.objects.create_user(
            username="canteen_staff", password="StrongPassword123!"
        )
        self.bursar = User.objects.create_user(
            username="school_bursar",
            password="StrongPassword123!",
            is_staff=True,
        )
        self.school = School.objects.create(
            name="Kampala High School",
            code_prefix="KHS",
            subaccount_id="RS_TEST_SUBACCOUNT",
            daily_spend_limit=Decimal("5000.00"),
        )
        self.student = Student.objects.create(
            school=self.school,
            student_reg_no="STD-2026-001",
            full_name="Namukasa Grace",
            class_stream="S.2 East",
            parent_phone="256772111222",
            wallet_balance=Decimal("10000.00"),
            is_active=True,
        )
        self.student.set_pin("1234")
        self.student.save()

    def test_6_wrong_pin_rejected(self):
        self.client.login(username="canteen_staff", password="StrongPassword123!")
        res = self.client.post(
            "/api/canteen/checkout/",
            data=json.dumps({
                "student_reg_no": "STD-2026-001",
                "amount": 1000,
                "pin": "9999",
            }),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 401)
        self.student.refresh_from_db()
        self.assertEqual(self.student.wallet_balance, Decimal("10000.00"))
        self.assertEqual(self.student.failed_pin_attempts, 1)

    def test_6_daily_limit_enforced(self):
        self.client.login(username="canteen_staff", password="StrongPassword123!")
        res = self.client.post(
            "/api/canteen/checkout/",
            data=json.dumps({
                "student_reg_no": "STD-2026-001",
                "amount": 6000,  # Exceeds 5,000 daily cap
                "pin": "1234",
            }),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn("Daily spending limit", res.json()["error"])

    def test_7_unauthenticated_pos_redirected(self):
        res = self.client.get("/pos/")
        self.assertEqual(res.status_code, 302)  # Redirects to login

    @patch("wallet.aggregator_service.send_topup_receipt_sms")
    @patch("wallet.aggregator_service.verify_flw_transaction_by_ref")
    def test_8_duplicate_webhook_idempotency(self, mock_verify, _mock_sms):
        """
        Verifies that crediting is idempotent: calling verify_and_credit_flw_topup
        twice only credits the student once (the legacy /api/momo/callback/ route
        has been removed; the aggregator service is tested directly).
        """
        from wallet.aggregator_service import verify_and_credit_flw_topup

        topup = WalletTopUp.objects.create(
            student=self.student,
            payer_phone="256772111222",
            amount=Decimal("5000.00"),
            platform_fee=Decimal("500.00"),
            status="PENDING",
        )
        mock_verify.return_value = {
            "status": "success",
            "data": {
                "status": "successful",
                "currency": "UGX",
                "amount": 5500,  # student_amount(5000) + platform_fee(500)
                "tx_ref": str(topup.momo_reference_id),
            },
        }

        # First call: should credit
        outcome1, _, _ = verify_and_credit_flw_topup(str(topup.momo_reference_id))
        self.assertEqual(outcome1, "CREDITED")

        # Second call: already processed
        outcome2, _, _ = verify_and_credit_flw_topup(str(topup.momo_reference_id))
        self.assertEqual(outcome2, "ALREADY_PROCESSED")

        self.student.refresh_from_db()
        self.assertEqual(self.student.wallet_balance, Decimal("15000.00"))

    def test_sms_placeholder_phones_skipped(self):
        for bad_phone in [None, "", "   ", "N/A", "n/a", "-", "none", "NONE"]:
            self.assertFalse(sms_service.is_valid_phone(bad_phone))
            self.assertIsNone(
                sms_service.send_topup_receipt_sms(
                    bad_phone, "Grace", "5000", "15000", tx_ref="ABCD1234"
                )
            )

    @override_settings(
        LIVE_PAYMENTS_ENABLED=True,
        FLW_SECRET_KEY="FLWSECK_TEST-YOUR-SECRET-KEY-HERE",
    )
    def test_live_payments_guard_blocks_test_key(self):
        res = self.client.post(
            "/api/parent/topup/",
            data=json.dumps({
                "student_reg_no": "STD-2026-001",
                "amount": 5000,
                "payer_phone": "0772111222",
            }),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 503)
        self.assertEqual(
            res.json()["error"], "Online payments are temporarily unavailable."
        )
        self.assertEqual(WalletTopUp.objects.count(), 0)

    def test_subaccount_required_blocks_unsplit_school(self):
        no_sub_school = School.objects.create(
            name="No Subaccount School",
            code_prefix="NSS",
            subaccount_id="",
        )
        other_student = Student.objects.create(
            school=no_sub_school,
            full_name="Okello Peter",
            class_stream="S.1 A",
        )
        other_student.set_pin("4321")
        other_student.save()

        res = self.client.post(
            "/api/parent/topup/",
            data=json.dumps({
                "student_reg_no": other_student.student_reg_no,
                "amount": 5000,
                "payer_phone": "0772111222",
            }),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 400)
        self.assertEqual(
            res.json()["error"],
            "This school is not yet accepting online pocket money.",
        )
        self.assertEqual(WalletTopUp.objects.count(), 0)

    @patch("wallet.aggregator_service.verify_flw_transaction_by_ref")
    def test_verify_requires_ugx_and_full_fee_amount(self, mock_verify):
        topup = WalletTopUp.objects.create(
            student=self.student,
            payer_phone="256772111222",
            amount=Decimal("5000.00"),
            platform_fee=Decimal("500.00"),
            status="PENDING",
        )

        # Wrong currency
        mock_verify.return_value = {
            "status": "success",
            "data": {"status": "successful", "currency": "USD", "amount": 5500},
        }
        res_usd = self.client.post(
            "/api/parent/topup/verify/",
            data=json.dumps({"reference_id": str(topup.momo_reference_id)}),
            content_type="application/json",
        )
        self.assertEqual(res_usd.status_code, 202)

        # Underpaid (missing UGX 500 fee)
        mock_verify.return_value = {
            "status": "success",
            "data": {"status": "successful", "currency": "UGX", "amount": 5000},
        }
        res_short = self.client.post(
            "/api/parent/topup/verify/",
            data=json.dumps({"reference_id": str(topup.momo_reference_id)}),
            content_type="application/json",
        )
        self.assertEqual(res_short.status_code, 202)

        self.student.refresh_from_db()
        topup.refresh_from_db()
        self.assertEqual(topup.status, "PENDING")
        self.assertEqual(self.student.wallet_balance, Decimal("10000.00"))

    @override_settings(FLW_WEBHOOK_HASH="secret-webhook-hash")
    @patch("wallet.aggregator_service.verify_flw_transaction_by_ref")
    def test_aggregator_webhook_verifies_server_side(self, mock_verify):
        topup = WalletTopUp.objects.create(
            student=self.student,
            payer_phone="256772111222",
            amount=Decimal("5000.00"),
            platform_fee=Decimal("500.00"),
            status="PENDING",
        )
        mock_verify.return_value = {
            "status": "success",
            "data": {"status": "successful", "currency": "UGX", "amount": 5500},
        }

        payload = json.dumps({
            "event": "charge.completed",
            "data": {
                "tx_ref": str(topup.momo_reference_id),
                "status": "successful",
            },
        })
        bad_sig = self.client.post(
            "/api/aggregator/callback/",
            data=payload,
            content_type="application/json",
            HTTP_VERIF_HASH="wrong-hash",
        )
        self.assertEqual(bad_sig.status_code, 401)

        ok_res = self.client.post(
            "/api/aggregator/callback/",
            data=payload,
            content_type="application/json",
            HTTP_VERIF_HASH="secret-webhook-hash",
        )
        self.assertEqual(ok_res.status_code, 200)
        self.student.refresh_from_db()
        self.assertEqual(self.student.wallet_balance, Decimal("15000.00"))

    @patch("wallet.aggregator_service.verify_flw_transaction_by_ref")
    def test_reconcile_pending_topups_command(self, mock_verify):
        now = timezone.now()
        old_paid = WalletTopUp.objects.create(
            student=self.student,
            payer_phone="256772111222",
            amount=Decimal("4000.00"),
            platform_fee=Decimal("500.00"),
            status="PENDING",
        )
        old_unpaid = WalletTopUp.objects.create(
            student=self.student,
            payer_phone="256772111222",
            amount=Decimal("3000.00"),
            platform_fee=Decimal("500.00"),
            status="PENDING",
        )
        fresh = WalletTopUp.objects.create(
            student=self.student,
            payer_phone="256772111222",
            amount=Decimal("2000.00"),
            platform_fee=Decimal("500.00"),
            status="PENDING",
        )
        WalletTopUp.objects.filter(pk=old_paid.pk).update(
            created_at=now - timedelta(minutes=5)
        )
        WalletTopUp.objects.filter(pk=old_unpaid.pk).update(
            created_at=now - timedelta(minutes=20)
        )
        WalletTopUp.objects.filter(pk=fresh.pk).update(
            created_at=now - timedelta(seconds=30)
        )

        def fake_verify(ref_id):
            if ref_id == str(old_paid.momo_reference_id):
                return {
                    "status": "success",
                    "data": {"status": "successful", "currency": "UGX", "amount": 4500},
                }
            return {"status": "error", "message": "not found"}

        mock_verify.side_effect = fake_verify
        call_command("reconcile_pending_topups")

        old_paid.refresh_from_db()
        old_unpaid.refresh_from_db()
        fresh.refresh_from_db()
        self.student.refresh_from_db()
        self.assertEqual(old_paid.status, "SUCCESSFUL")
        self.assertEqual(old_unpaid.status, "FAILED")
        self.assertEqual(fresh.status, "PENDING")
        self.assertEqual(self.student.wallet_balance, Decimal("14000.00"))

    def test_public_lookup_strips_balance_and_balance_requires_auth(self):
        lookup = self.client.get("/api/student/lookup/?reg_no=STD-2026-001")
        self.assertEqual(lookup.status_code, 200)
        lookup_data = lookup.json()
        self.assertEqual(
            set(lookup_data.keys()),
            {"full_name", "class_stream", "school"},
        )
        self.assertEqual(lookup_data["class_stream"], "S.2 East")

        parent_page = self.client.get("/").content.decode()
        self.assertIn("data.class_stream", parent_page)
        self.assertIn("${data.full_name}${cls}", parent_page)

        unauth_bal = self.client.post(
            "/api/student/balance/",
            data=json.dumps({"student_reg_no": "STD-2026-001", "pin": "1234"}),
            content_type="application/json",
        )
        self.assertEqual(unauth_bal.status_code, 302)

    def test_shared_pin_lockout_across_checkout_and_balance(self):
        self.client.login(username="canteen_staff", password="StrongPassword123!")

        for _ in range(3):
            res = self.client.post(
                "/api/canteen/checkout/",
                data=json.dumps({
                    "student_reg_no": "STD-2026-001",
                    "amount": 1000,
                    "pin": "0000",
                }),
                content_type="application/json",
            )
            self.assertEqual(res.status_code, 401)

        res4 = self.client.post(
            "/api/student/balance/",
            data=json.dumps({"student_reg_no": "STD-2026-001", "pin": "0000"}),
            content_type="application/json",
        )
        self.assertEqual(res4.status_code, 401)

        res5 = self.client.post(
            "/api/student/balance/",
            data=json.dumps({"student_reg_no": "STD-2026-001", "pin": "0000"}),
            content_type="application/json",
        )
        self.assertEqual(res5.status_code, 423)
        self.assertIn("locked", res5.json()["error"].lower())

        # Correct PIN is also blocked while locked
        res_locked_valid = self.client.post(
            "/api/canteen/checkout/",
            data=json.dumps({
                "student_reg_no": "STD-2026-001",
                "amount": 1000,
                "pin": "1234",
            }),
            content_type="application/json",
        )
        self.assertEqual(res_locked_valid.status_code, 423)

        # Once lockout expires, valid PIN works and resets counters
        Student.objects.filter(pk=self.student.pk).update(
            pin_locked_until=timezone.now() - timedelta(minutes=1)
        )
        res_unlocked = self.client.post(
            "/api/student/balance/",
            data=json.dumps({"student_reg_no": "STD-2026-001", "pin": "1234"}),
            content_type="application/json",
        )
        self.assertEqual(res_unlocked.status_code, 200)
        self.student.refresh_from_db()
        self.assertEqual(self.student.failed_pin_attempts, 0)
        self.assertIsNone(self.student.pin_locked_until)

    def test_csrf_enforced_on_browser_post_endpoints(self):
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.login(username="canteen_staff", password="StrongPassword123!")

        for url in [
            "/api/parent/topup/",
            "/api/parent/topup/verify/",
            "/api/canteen/checkout/",
            "/api/student/balance/",
        ]:
            res = csrf_client.post(
                url,
                data=json.dumps({}),
                content_type="application/json",
            )
            self.assertEqual(res.status_code, 403, f"Expected 403 CSRF check on {url}")

        page = csrf_client.get("/pos/")
        self.assertEqual(page.status_code, 200)
        token = csrf_client.cookies["csrftoken"].value
        ok_res = csrf_client.post(
            "/api/student/balance/",
            data=json.dumps({"student_reg_no": "STD-2026-001", "pin": "1234"}),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=token,
        )
        self.assertEqual(ok_res.status_code, 200)

    @patch("wallet.views.timezone")
    def test_pos_idempotency_double_tap_and_attendant_audit(self, mock_tz):
        from django.utils import timezone as real_tz

        # Use a fixed "now" so the double-tap 10-second window is deterministic
        fixed_now = real_tz.now()
        mock_tz.now.return_value = fixed_now
        mock_tz.localdate.return_value = fixed_now.date()

        self.client.login(username="canteen_staff", password="StrongPassword123!")
        payload = {
            "student_reg_no": "STD-2026-001",
            "amount": 1500,
            "items_note": "Chapati",
            "pin": "1234",
            "idempotency_key": "idem-key-1",
        }
        res1 = self.client.post(
            "/api/canteen/checkout/",
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(res1.status_code, 200)

        # Retry same idempotency_key -> safe duplicate response, no extra charge
        res2 = self.client.post(
            "/api/canteen/checkout/",
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(res2.status_code, 200)
        self.assertTrue(res2.json().get("duplicate"))

        # Different key, same student + amount within 10s -> blocked with 409
        payload["idempotency_key"] = "idem-key-2"
        res3 = self.client.post(
            "/api/canteen/checkout/",
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(res3.status_code, 409)

        self.student.refresh_from_db()
        self.assertEqual(self.student.wallet_balance, Decimal("8500.00"))
        order = CanteenOrder.objects.get(idempotency_key="idem-key-1")
        self.assertEqual(order.attendant, self.attendant)

    def test_canteen_refund_restores_balance(self):
        order = CanteenOrder.objects.create(
            student=self.student,
            attendant=self.attendant,
            amount=Decimal("2000.00"),
            items_note="Soda",
        )
        with self.assertRaises(ValidationError):
            CanteenRefund.objects.create(
                order=order,
                amount=Decimal("3000.00"),
                reason="Too much",
                refunded_by=self.bursar,
            )

        CanteenRefund.objects.create(
            order=order,
            amount=Decimal("2000.00"),
            reason="Out of stock",
            refunded_by=self.bursar,
        )
        self.student.refresh_from_db()
        self.assertEqual(self.student.wallet_balance, Decimal("12000.00"))

    def test_bursar_report_auth_and_cash_topup(self):
        anon_res = self.client.get("/report/daily/")
        self.assertEqual(anon_res.status_code, 302)

        self.client.login(username="canteen_staff", password="StrongPassword123!")
        non_staff_res = self.client.get("/report/daily/")
        self.assertEqual(non_staff_res.status_code, 302)

        self.client.login(username="school_bursar", password="StrongPassword123!")
        post_res = self.client.post(
            "/report/daily/",
            {
                "student_reg_no": "STD-2026-001",
                "amount": "5000",
                "receipt_note": "Visiting Day #12",
                "report_date": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )
        self.assertEqual(post_res.status_code, 302)
        self.student.refresh_from_db()
        self.assertEqual(self.student.wallet_balance, Decimal("15000.00"))
        cash = BursarCashTopUp.objects.get(student=self.student)
        self.assertEqual(cash.received_by, self.bursar)

        report = self.client.get("/report/daily/")
        self.assertEqual(report.status_code, 200)
        html = report.content.decode()
        self.assertIn("Online Top-Ups Settled to School Bank", html)
        self.assertIn("Cash Top-Ups Collected at Bursar Desk", html)
        self.assertIn("Canteen Sales (Vendor Payout Due)", html)
        self.assertIn("Visiting Day #12", html)
        self.assertIn("lookupCashStudent()", html)
        self.assertIn("/api/student/lookup/", html)

        # Cash top-up student must appear on the morning noticeboard without exposing amounts
        notice = self.client.get("/report/noticeboard/")
        self.assertEqual(notice.status_code, 200)
        notice_html = notice.content.decode()
        self.assertIn("STD-2026-001", notice_html)
        self.assertIn("Namukasa Grace", notice_html)
        self.assertNotIn("15000", notice_html)
        self.assertNotIn("5000", notice_html)

    @patch("wallet.aggregator_service.verify_flw_transaction_by_ref")
    def test_legacy_callback_routes_removed_and_inline_reconciliation(self, mock_verify):
        # Legacy MoMo & Airtel unsplit callback routes must remain disabled (404)
        self.assertEqual(
            self.client.post("/api/momo/callback/", data="{}", content_type="application/json").status_code,
            404,
        )
        self.assertEqual(
            self.client.post("/api/airtel/callback/", data="{}", content_type="application/json").status_code,
            404,
        )

        # Inline reconciliation on /report/daily/ and /report/noticeboard/ credits >2m PENDING top-ups
        self.client.login(username="school_bursar", password="StrongPassword123!")
        stale_topup = WalletTopUp.objects.create(
            student=self.student,
            payer_phone="256772111222",
            amount=Decimal("2500.00"),
            platform_fee=Decimal("500.00"),
            status="PENDING",
        )
        WalletTopUp.objects.filter(pk=stale_topup.pk).update(
            created_at=timezone.now() - timedelta(minutes=5)
        )
        mock_verify.return_value = {
            "status": "success",
            "data": {"status": "successful", "currency": "UGX", "amount": 3000},
        }

        report_res = self.client.get("/report/daily/")
        self.assertEqual(report_res.status_code, 200)
        stale_topup.refresh_from_db()
        self.student.refresh_from_db()
        self.assertEqual(stale_topup.status, "SUCCESSFUL")
        self.assertEqual(self.student.wallet_balance, Decimal("12500.00"))

        stale_topup_2 = WalletTopUp.objects.create(
            student=self.student,
            payer_phone="256772111222",
            amount=Decimal("1500.00"),
            platform_fee=Decimal("500.00"),
            status="PENDING",
        )
        WalletTopUp.objects.filter(pk=stale_topup_2.pk).update(
            created_at=timezone.now() - timedelta(minutes=5)
        )
        mock_verify.return_value = {
            "status": "success",
            "data": {"status": "successful", "currency": "UGX", "amount": 2000},
        }

        notice_res = self.client.get("/report/noticeboard/")
        self.assertEqual(notice_res.status_code, 200)
        stale_topup_2.refresh_from_db()
        self.student.refresh_from_db()
        self.assertEqual(stale_topup_2.status, "SUCCESSFUL")
        self.assertEqual(self.student.wallet_balance, Decimal("14000.00"))
        self.assertIn("Namukasa Grace", notice_res.content.decode())

    def test_pos_page_loads_local_qrcode_js(self):
        self.client.login(username="canteen_staff", password="StrongPassword123!")
        res = self.client.get("/pos/")
        self.assertEqual(res.status_code, 200)
        html = res.content.decode()
        self.assertIn("wallet/js/html5-qrcode.min.js", html)
        self.assertNotIn("unpkg.com", html)

    def test_pos_pwa_manifest_service_worker_and_meta_tags(self):
        self.client.login(username="canteen_staff", password="StrongPassword123!")
        pos_res = self.client.get("/pos/")
        self.assertEqual(pos_res.status_code, 200)
        html = pos_res.content.decode()
        self.assertIn('rel="manifest" href="/manifest.json"', html)
        self.assertIn('navigator.serviceWorker', html)
        self.assertIn('"/sw.js"', html)

        manifest_res = self.client.get("/manifest.json")
        self.assertEqual(manifest_res.status_code, 200)
        self.assertEqual(manifest_res["Content-Type"], "application/manifest+json")
        manifest = manifest_res.json()
        self.assertEqual(manifest["name"], "CanteenPay POS")
        self.assertEqual(manifest["start_url"], "/pos/")
        self.assertEqual(manifest["display"], "standalone")
        self.assertTrue(any(i["sizes"] == "192x192" for i in manifest["icons"]))
        self.assertTrue(any(i["sizes"] == "512x512" for i in manifest["icons"]))

        sw_res = self.client.get("/sw.js")
        self.assertEqual(sw_res.status_code, 200)
        self.assertEqual(sw_res["Content-Type"], "application/javascript")
        sw_body = sw_res.content.decode()
        self.assertIn("/static/wallet/", sw_body)
        self.assertIn("html5-qrcode.min.js", sw_body)

    def test_auto_code_allocation_csv_import_cards_noticeboard_and_pin_reset(self):
        school = School.objects.create(name="Yumbe Model", code_prefix="ymb")
        self.assertEqual(school.code_prefix, "YMB")
        s1 = Student(
            school=school,
            full_name="Amina Okello",
            class_stream="S.1 East",
            parent_phone="",
            failed_pin_attempts=4,
            pin_locked_until=timezone.now() + timedelta(minutes=10),
        )
        s1.set_pin("1111")
        s1.save()
        s2 = Student(
            school=school,
            full_name="Peter Drani",
            class_stream="S.4 A",
            parent_phone="",
        )
        s2.set_pin("2222")
        s2.save()
        self.assertEqual(s1.student_reg_no, "YMB-0001")
        self.assertEqual(s2.student_reg_no, "YMB-0002")

        # Parent top-up page stays code-only (no name search)
        parent_res = self.client.get("/")
        self.assertNotIn(b"nameSearch", parent_res.content)
        self.assertNotIn(b"pos/students/search", parent_res.content)

        # Unauthenticated POS search is redirected; authenticated POS search returns student
        self.assertEqual(self.client.get("/api/pos/students/search/?q=Amina").status_code, 302)
        self.client.login(username="canteen_staff", password="StrongPassword123!")
        search_res = self.client.get("/api/pos/students/search/?q=Amina")
        self.assertEqual(search_res.status_code, 200)
        results = search_res.json()["results"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["student_reg_no"], "YMB-0001")
        self.assertEqual(results[0]["class_stream"], "S.1 East")
        self.assertNotIn("pin", results[0])

        # CSV import updates existing student phone without altering PIN/code, skips invalid row, mints new PIN
        admin_user = User.objects.create_superuser("admin_bursar", "b@example.com", "StrongPassword123!")
        self.client.force_login(admin_user)
        csv_body = (
            "full_name,class_stream,parent_phone,admission_no,pin\n"
            "Amina Okello,S.1 East,0772000111,OLD-1,\n"
            "New Learner,S.3 West,,ADM-9,\n"
            ",S.1 East,0772,ADM-10,\n"
            "Zero Pad,S.2 North,,ADM-11,42\n"
        )
        upload = SimpleUploadedFile("class.csv", csv_body.encode("utf-8"), content_type="text/csv")
        with patch("wallet.admin.send_welcome_pin_sms") as mock_welcome_sms:
            imp_res = self.client.post(
                "/admin/wallet/student/import-csv/",
                {"school": str(school.id), "csv_file": upload},
            )
        self.assertEqual(imp_res.status_code, 200)
        imp_html = imp_res.content.decode()
        self.assertIn("One-time take-home PIN slip", imp_html)
        self.assertIn("Do not file these slips", imp_html)
        self.assertIn("Line 4", imp_html)
        self.assertIn("Yumbe Model", imp_html)
        self.assertIn("New Learner", imp_html)
        self.assertIn("S.3 West", imp_html)
        self.assertIn("YMB-0003", imp_html)
        self.assertIn("YMB-0004", imp_html)
        self.assertIn('<span class="pin">0042</span>', imp_html)
        s4 = Student.objects.get(student_reg_no="YMB-0004")
        self.assertTrue(check_password("0042", s4.pin_hash))
        mock_welcome_sms.assert_not_called()

        s1.refresh_from_db()
        self.assertTrue(check_password("1111", s1.pin_hash))
        self.assertEqual(s1.parent_phone, "0772000111")
        self.assertEqual(s1.student_reg_no, "YMB-0001")

        # Reset PIN & Print Single PIN Slip clears lockout and prints fresh PIN
        with patch("wallet.admin.send_welcome_pin_sms") as mock_reset_sms:
            reset_res = self.client.post(
                "/admin/wallet/student/",
                {
                    "action": "reset_pin_and_print_slip",
                    "_selected_action": [str(s1.pk)],
                },
            )
        self.assertEqual(reset_res.status_code, 200)
        reset_html = reset_res.content.decode()
        self.assertIn("One-time take-home PIN slip", reset_html)
        self.assertIn("Yumbe Model", reset_html)
        self.assertIn("Amina Okello", reset_html)
        self.assertIn("S.1 East", reset_html)
        self.assertIn("YMB-0001", reset_html)
        self.assertRegex(reset_html, r'<span class="pin">\d{4}</span>')
        mock_reset_sms.assert_called_once()
        s1.refresh_from_db()
        self.assertEqual(s1.failed_pin_attempts, 0)
        self.assertIsNone(s1.pin_locked_until)

        # 8-up cards & noticeboard
        cards_res = self.client.get("/report/cards/")
        self.assertEqual(cards_res.status_code, 200)
        cards_html = cards_res.content.decode()
        self.assertIn("YMB-0001", cards_html)
        self.assertIn("S.1 East", cards_html)
        self.assertNotIn("One-time PIN", cards_html)
        self.assertNotIn("school id", cards_html.lower())

        notice_res = self.client.get("/report/noticeboard/")
        self.assertEqual(notice_res.status_code, 200)
        self.assertIn(b"CanteenPay Card", notice_res.content)
        self.assertNotIn(b"School ID", notice_res.content)

    def test_admin_subaccount_lock_and_refund_staff_restrictions(self):
        rf = RequestFactory()
        school_admin = django_admin.site._registry[School]
        student_admin = django_admin.site._registry[Student]
        topup_admin = django_admin.site._registry[WalletTopUp]
        refund_admin = django_admin.site._registry[CanteenRefund]

        # Non-superuser bursar sees subaccount_id as read-only; superuser can edit it
        bursar_req = rf.get("/admin/wallet/school/")
        bursar_req.user = self.bursar
        self.assertIn(
            "subaccount_id",
            school_admin.get_readonly_fields(bursar_req, obj=self.school),
        )
        self.assertIn(
            "code_prefix",
            school_admin.get_readonly_fields(bursar_req, obj=self.school),
        )

        super_user = User.objects.create_superuser("owner", "owner@example.com", "StrongPassword123!")
        super_req = rf.get("/admin/wallet/school/")
        super_req.user = super_user
        self.assertNotIn(
            "subaccount_id",
            school_admin.get_readonly_fields(super_req, obj=self.school),
        )

        # Student wallet_balance stays strictly read-only in StudentAdmin
        self.assertIn("wallet_balance", student_admin.readonly_fields)

        # WalletTopUpAdmin is read-only audit log
        self.assertFalse(topup_admin.has_add_permission(super_req))
        self.assertFalse(topup_admin.has_change_permission(super_req))
        self.assertFalse(topup_admin.has_delete_permission(super_req))

        # Attendant (is_staff=False) cannot add/view CanteenRefund even if given model permissions
        add_refund_perm = Permission.objects.get(codename="add_canteenrefund")
        view_refund_perm = Permission.objects.get(codename="view_canteenrefund")
        self.attendant.user_permissions.add(add_refund_perm, view_refund_perm)
        self.attendant.refresh_from_db()
        attendant_req = rf.get("/admin/wallet/canteenrefund/")
        attendant_req.user = self.attendant
        self.assertFalse(refund_admin.has_module_permission(attendant_req))
        self.assertFalse(refund_admin.has_view_permission(attendant_req))
        self.assertFalse(refund_admin.has_add_permission(attendant_req))

        # Bursar (is_staff=True) with permission can add/view CanteenRefund, never change/delete
        self.bursar.user_permissions.add(add_refund_perm, view_refund_perm)
        self.bursar = User.objects.get(pk=self.bursar.pk)
        bursar_refund_req = rf.get("/admin/wallet/canteenrefund/")
        bursar_refund_req.user = self.bursar
        self.assertTrue(refund_admin.has_view_permission(bursar_refund_req))
        self.assertTrue(refund_admin.has_add_permission(bursar_refund_req))
        self.assertFalse(refund_admin.has_change_permission(bursar_refund_req))
        self.assertFalse(refund_admin.has_delete_permission(bursar_refund_req))

    def test_lookup_student_rate_limited(self):
        cache.clear()
        try:
            for _ in range(20):
                res = self.client.get(
                    "/api/student/lookup/?reg_no=STD-2026-001",
                    HTTP_X_FORWARDED_FOR="198.51.100.77, 10.0.0.1",
                )
                self.assertEqual(res.status_code, 200)
                self.assertEqual(
                    set(res.json().keys()),
                    {"full_name", "class_stream", "school"},
                )

            blocked = self.client.get(
                "/api/student/lookup/?reg_no=STD-2026-001",
                HTTP_X_FORWARDED_FOR="198.51.100.77",
            )
            self.assertEqual(blocked.status_code, 429)
            self.assertEqual(
                blocked.json()["error"],
                "Too many lookup attempts. Please wait a minute.",
            )

            # A different IP is still allowed
            other_ip = self.client.get(
                "/api/student/lookup/?reg_no=STD-2026-001",
                HTTP_X_FORWARDED_FOR="203.0.113.5",
            )
            self.assertEqual(other_ip.status_code, 200)
        finally:
            cache.clear()

    def test_pos_confirm_banner_and_bursar_cash_double_submit_guard(self):
        self.client.login(username="canteen_staff", password="StrongPassword123!")
        pos_res = self.client.get("/pos/")
        self.assertEqual(pos_res.status_code, 200)
        pos_html = pos_res.content.decode()
        self.assertIn("confirmChargeBanner", pos_html)
        self.assertIn("Confirm Charge: UGX ", pos_html)

        self.client.login(username="school_bursar", password="StrongPassword123!")
        cash_payload = {
            "student_reg_no": "STD-2026-001",
            "amount": "7000",
            "receipt_note": "Cash #77",
            "report_date": timezone.localdate().strftime("%Y-%m-%d"),
        }
        first = self.client.post("/report/daily/", cash_payload, follow=True)
        second = self.client.post("/report/daily/", cash_payload, follow=True)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertIn("Duplicate cash deposit detected", second.content.decode())
        self.student.refresh_from_db()
        self.assertEqual(self.student.wallet_balance, Decimal("17000.00"))

    # -------------------------------------------------------------------------
    # Per-student daily spend limit
    # -------------------------------------------------------------------------

    def test_per_student_daily_limit_overrides_school_default(self):
        """Student-level daily_spend_limit overrides school default."""
        self.student.daily_spend_limit = Decimal("2000.00")
        self.student.save(update_fields=["daily_spend_limit"])
        # School default is 5000; student cap is 2000.
        self.client.login(username="canteen_staff", password="StrongPassword123!")

        # UGX 2500 exceeds the student's 2000 cap
        res = self.client.post(
            "/api/canteen/checkout/",
            data=json.dumps(
                {"student_reg_no": self.student.student_reg_no, "amount": 2500, "pin": "1234"}
            ),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 400)
        body = res.json()
        self.assertIn("Daily spending limit exceeded", body["error"])
        self.assertIn("remaining_daily_limit", body)
        self.assertEqual(Decimal(body["remaining_daily_limit"]), Decimal("2000.00"))

        # UGX 1500 is within the 2000 cap — should succeed
        res2 = self.client.post(
            "/api/canteen/checkout/",
            data=json.dumps(
                {"student_reg_no": self.student.student_reg_no, "amount": 1500, "pin": "1234"}
            ),
            content_type="application/json",
        )
        self.assertEqual(res2.status_code, 200)
        self.student.refresh_from_db()
        self.assertEqual(self.student.wallet_balance, Decimal("8500.00"))

    # -------------------------------------------------------------------------
    # Whole-UGX enforcement
    # -------------------------------------------------------------------------

    def test_whole_ugx_enforcement_at_checkout(self):
        """Fractional amounts are rejected at POS checkout."""
        self.client.login(username="canteen_staff", password="StrongPassword123!")

        res = self.client.post(
            "/api/canteen/checkout/",
            data=json.dumps(
                {"student_reg_no": self.student.student_reg_no, "amount": 1500.50, "pin": "1234"}
            ),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn("whole UGX", res.json()["error"])

        # Exact integer amount should succeed
        res2 = self.client.post(
            "/api/canteen/checkout/",
            data=json.dumps(
                {"student_reg_no": self.student.student_reg_no, "amount": 1500, "pin": "1234"}
            ),
            content_type="application/json",
        )
        self.assertEqual(res2.status_code, 200)

    @patch("wallet.aggregator_service.requests.post")
    def test_whole_ugx_enforcement_at_topup(self, mock_post):
        """Fractional top-up amounts are rejected before hitting Flutterwave."""
        res = self.client.post(
            "/api/parent/topup/",
            data=json.dumps(
                {
                    "student_reg_no": self.student.student_reg_no,
                    "amount": 10000.50,
                    "payer_phone": "256772000001",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn("whole UGX", res.json()["error"])
        mock_post.assert_not_called()

    # -------------------------------------------------------------------------
    # Authenticated staff exempt from rate limit on lookup
    # -------------------------------------------------------------------------

    @override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
    def test_authenticated_staff_not_rate_limited_on_lookup(self):
        """Logged-in staff are never blocked by the lookup rate limiter."""
        cache.clear()
        url = f"/api/student/lookup/?reg_no={self.student.student_reg_no}"

        # Exhaust the anonymous rate limit from a spoofed IP
        for _ in range(LOOKUP_RATE_LIMIT + 2):
            self.client.get(url, HTTP_X_FORWARDED_FOR="10.0.0.1")

        # Anonymous request at the same IP should now be blocked
        anon_res = self.client.get(url, HTTP_X_FORWARDED_FOR="10.0.0.1")
        self.assertEqual(anon_res.status_code, 429)

        # Authenticated staff from the same IP must still get 200
        self.client.login(username="canteen_staff", password="StrongPassword123!")
        staff_res = self.client.get(url, HTTP_X_FORWARDED_FOR="10.0.0.1")
        self.assertEqual(staff_res.status_code, 200)
        body = staff_res.json()
        self.assertEqual(body["full_name"], self.student.full_name)
        self.assertNotIn("wallet_balance", body)

    # -------------------------------------------------------------------------
    # POS error includes remaining_daily_limit in JSON
    # -------------------------------------------------------------------------

    def test_pos_error_shows_remaining_daily_limit_in_json(self):
        """Daily-limit exceeded response carries remaining_daily_limit field."""
        self.client.login(username="canteen_staff", password="StrongPassword123!")

        # Spend exactly at the school limit first
        res = self.client.post(
            "/api/canteen/checkout/",
            data=json.dumps(
                {"student_reg_no": self.student.student_reg_no, "amount": 5000, "pin": "1234"}
            ),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200)

        # Next purchase must exceed the limit — remaining should be 0
        res2 = self.client.post(
            "/api/canteen/checkout/",
            data=json.dumps(
                {"student_reg_no": self.student.student_reg_no, "amount": 100, "pin": "1234"}
            ),
            content_type="application/json",
        )
        self.assertEqual(res2.status_code, 400)
        body = res2.json()
        self.assertIn("Daily spending limit exceeded", body["error"])
        self.assertIn("remaining_daily_limit", body)
        self.assertEqual(Decimal(body["remaining_daily_limit"]), Decimal("0.00"))

    @patch("wallet.aggregator_service.requests.post")
    def test_split_init_rejects_missing_or_placeholder_flw_key(self, mock_post):
        """Missing or placeholder FLW_SECRET_KEY returns a clear error without HTTP calls."""
        from wallet.aggregator_service import initiate_ug_mobile_money_split

        for bad_key in ("", "FLWSECK_TEST-YOUR-SECRET-KEY-HERE", "PLACEHOLDER_KEY"):
            with override_settings(FLW_SECRET_KEY=bad_key):
                res = initiate_ug_mobile_money_split(
                    tx_ref="ref-123",
                    payer_phone="256772000001",
                    student_amount=5000,
                    platform_fee=500,
                    school_subaccount_id="RS_TEST",
                    student_name="Namukasa Grace",
                )
            self.assertEqual(res["status"], "error")
            self.assertEqual(
                res["message"],
                "Flutterwave API key is not configured on the server.",
            )
        mock_post.assert_not_called()

    @override_settings(
        LIVE_PAYMENTS_ENABLED=True,
        FLW_SECRET_KEY="FLWSECK-LIVE-999999-X",
    )
    @patch("wallet.views.initiate_ug_mobile_money_split")
    def test_initiate_topup_logs_error_and_surfaces_gateway_message(self, mock_split):
        """Gateway failure logs via logger.error and returns 502 with gateway message."""
        mock_split.return_value = {
            "status": "error",
            "message": "Invalid subaccount id",
        }
        with self.assertLogs("wallet.views", level="ERROR") as logs:
            res = self.client.post(
                "/api/parent/topup/",
                data=json.dumps({
                    "student_reg_no": self.student.student_reg_no,
                    "amount": 5000,
                    "payer_phone": "0772111222",
                }),
                content_type="application/json",
            )
        self.assertEqual(res.status_code, 502)
        self.assertIn("Invalid subaccount id", res.json()["error"])
        self.assertTrue(any("Invalid subaccount id" in msg for msg in logs.output))

    @patch("wallet.aggregator_service.requests.get")
    @patch("wallet.aggregator_service.requests.post")
    def test_flutterwave_v3_urls_used_for_charge_and_verify(self, mock_post, mock_get):
        """Charge and verification calls always target Flutterwave /v3 endpoints."""
        from wallet.aggregator_service import (
            initiate_ug_mobile_money_split,
            verify_flw_transaction_by_ref,
        )

        mock_post.return_value.json.return_value = {"status": "success"}
        mock_get.return_value.json.return_value = {"status": "success"}

        for base_url in ("https://api.flutterwave.com", "https://api.flutterwave.com/v3/"):
            with override_settings(FLW_BASE_URL=base_url, FLW_SECRET_KEY="FLWSECK-LIVE-999"):
                initiate_ug_mobile_money_split(
                    tx_ref="tx-abc",
                    payer_phone="256772000001",
                    student_amount=5000,
                    platform_fee=500,
                    school_subaccount_id="RS_TEST",
                    student_name="Namukasa Grace",
                )
                verify_flw_transaction_by_ref("tx-abc")

            self.assertEqual(
                mock_post.call_args.args[0],
                "https://api.flutterwave.com/v3/charges?type=mobile_money_uganda",
            )
            self.assertEqual(
                mock_get.call_args.args[0],
                "https://api.flutterwave.com/v3/transactions/verify_by_reference?tx_ref=tx-abc",
            )

    @patch("wallet.views.initiate_ug_mobile_money_split")
    def test_phone_validation_rejects_invalid_and_accepts_valid_ug_numbers(self, mock_split):
        """Strict Uganda phone validation rejects short/long/unknown numbers and accepts valid MTN/Airtel formats."""
        mock_split.return_value = {"status": "success", "meta": {"authorization": {"redirect": "https://pay.test/otp"}}}

        # Too short
        res_short = self.client.post(
            "/api/parent/topup/",
            data=json.dumps({"student_reg_no": self.student.student_reg_no, "amount": "5000", "payer_phone": "077123"}),
            content_type="application/json",
        )
        self.assertEqual(res_short.status_code, 400)
        self.assertIn("too short", res_short.json()["error"].lower())

        # Too long
        res_long = self.client.post(
            "/api/parent/topup/",
            data=json.dumps({"student_reg_no": self.student.student_reg_no, "amount": "5000", "payer_phone": "077123456789"}),
            content_type="application/json",
        )
        self.assertEqual(res_long.status_code, 400)
        self.assertIn("too long", res_long.json()["error"].lower())

        # Invalid international length
        res_intl_bad = self.client.post(
            "/api/parent/topup/",
            data=json.dumps({"student_reg_no": self.student.student_reg_no, "amount": "5000", "payer_phone": "25677123"}),
            content_type="application/json",
        )
        self.assertEqual(res_intl_bad.status_code, 400)
        self.assertIn("international format", res_intl_bad.json()["error"].lower())

        # Unrecognised network prefix
        res_bad_net = self.client.post(
            "/api/parent/topup/",
            data=json.dumps({"student_reg_no": self.student.student_reg_no, "amount": "5000", "payer_phone": "0712345678"}),
            content_type="application/json",
        )
        self.assertEqual(res_bad_net.status_code, 400)
        self.assertIn("unrecognised network", res_bad_net.json()["error"].lower())
        mock_split.assert_not_called()

        # Valid local + international formats succeed (202 Accepted) and normalize to 256XXXXXXXXX
        for valid_phone, expected_norm in (
            ("0772123456", "256772123456"),
            ("+256752123456", "256752123456"),
            ("256 782 123 456", "256782123456"),
        ):
            res_ok = self.client.post(
                "/api/parent/topup/",
                data=json.dumps({"student_reg_no": self.student.student_reg_no, "amount": "5000", "payer_phone": valid_phone}),
                content_type="application/json",
            )
            self.assertEqual(res_ok.status_code, 202, f"Expected 202 for {valid_phone}: {res_ok.content}")
            topup = WalletTopUp.objects.get(momo_reference_id=res_ok.json()["reference_id"])
            self.assertEqual(topup.payer_phone, expected_norm)

    def test_parent_and_pos_ui_enhancements_rendered(self):
        """Parent top-up and POS pages render toasts, theme toggle, UGX formatting, and offline guards."""
        parent_html = self.client.get("/").content.decode()
        for snippet in ("toastContainer", "themeToggle", "validateUgPhone", "toLocaleString", "offlineBanner"):
            self.assertIn(snippet, parent_html)

        self.client.login(username="canteen_staff", password="StrongPassword123!")
        pos_html = self.client.get("/pos/").content.decode()
        for snippet in (
            "toastContainer",
            "themeToggle",
            "itemsCounter",
            "startAutoResetCountdown",
            "offlineBanner",
            "sessionBanner",
            "quickSetAmount",
            "quickAddItem",
            "recentSalesList",
            "torchBtn",
        ):
            self.assertIn(snippet, pos_html)

    @patch("wallet.aggregator_service.verify_flw_transaction_by_ref")
    def test_tier1_login_healthz_receipt_pos_shift_and_bursar_csv_export(self, mock_verify):
        """Verifies branded staff login, /healthz/, digital receipt payload, POS shift tracking, and CSV export."""
        # 1. Health check endpoint
        hz = self.client.get("/healthz/")
        self.assertEqual(hz.status_code, 200)
        self.assertEqual(hz.json(), {"status": "ok", "database": "ok"})

        # 2. Branded staff login & redirect to /pos/
        unauth_pos = self.client.get("/pos/")
        self.assertEqual(unauth_pos.status_code, 302)
        self.assertIn("/staff/login/", unauth_pos.url)
        login_page = self.client.get("/staff/login/")
        self.assertEqual(login_page.status_code, 200)
        self.assertIn("Staff &amp; Bursar Sign In", login_page.content.decode())

        login_res = self.client.post(
            "/staff/login/",
            {"username": "canteen_staff", "password": "StrongPassword123!"},
        )
        self.assertRedirects(login_res, "/pos/", fetch_redirect_response=False)

        # 3. POS checkout returns order_ref/amount and /pos/ displays shift summary & recent sale
        chk = self.client.post(
            "/api/canteen/checkout/",
            data=json.dumps({
                "student_reg_no": self.student.student_reg_no,
                "amount": 2000,
                "items_note": "Rolex",
                "pin": "1234",
            }),
            content_type="application/json",
        )
        self.assertEqual(chk.status_code, 200)
        chk_data = chk.json()
        self.assertIn("order_ref", chk_data)
        self.assertEqual(Decimal(chk_data["amount"]), Decimal("2000"))

        pos_html = self.client.get("/pos/").content.decode()
        self.assertIn('<span id="shiftTotal">2000</span>', pos_html)
        self.assertIn('<span id="shiftCount">1</span>', pos_html)
        self.assertIn("Rolex", pos_html)

        # 4. Parent top-up verification returns full digital receipt fields & parent UI renders receipt/chips
        parent_html = self.client.get("/").content.decode()
        for snippet in ("receiptCard", "quickPickAmount", "recentStudentBar", "copyReceiptText"):
            self.assertIn(snippet, parent_html)

        topup = WalletTopUp.objects.create(
            student=self.student,
            payer_phone="256772111222",
            amount=Decimal("10000.00"),
            platform_fee=Decimal("500.00"),
            status="PENDING",
        )
        mock_verify.return_value = {
            "status": "success",
            "data": {"status": "successful", "currency": "UGX", "amount": 10500},
        }
        v_res = self.client.post(
            "/api/parent/topup/verify/",
            data=json.dumps({"reference_id": str(topup.momo_reference_id)}),
            content_type="application/json",
        )
        self.assertEqual(v_res.status_code, 200)
        v_data = v_res.json()
        self.assertEqual(v_data["short_ref"], str(topup.momo_reference_id)[:8].upper())
        self.assertEqual(v_data["student_reg_no"], self.student.student_reg_no)
        self.assertEqual(Decimal(v_data["total_paid"]), Decimal("10500.00"))

        # 5. Bursar report attendant breakdown, comma-formatted cash submit, and CSV export
        self.client.login(username="school_bursar", password="StrongPassword123!")
        cash_post = self.client.post(
            "/report/daily/",
            {
                "student_reg_no": self.student.student_reg_no,
                "amount": "20,000",
                "receipt_note": "Term Cash #5",
                "report_date": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )
        self.assertEqual(cash_post.status_code, 302)

        report_html = self.client.get("/report/daily/").content.decode()
        self.assertIn("Per-Attendant Canteen Sales Breakdown", report_html)
        self.assertIn("canteen_staff", report_html)
        self.assertIn("export=csv", report_html)

        csv_res = self.client.get("/report/daily/?export=csv")
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn("text/csv", csv_res["Content-Type"])
        csv_text = csv_res.content.decode()
        self.assertIn("Per-Attendant Canteen Sales Breakdown", csv_text)
        self.assertIn("canteen_staff,1,2000", csv_text)
        self.assertIn("Term Cash #5", csv_text)

        # 6. Policies page includes fixed numbering & theme toggle
        pol_html = self.client.get("/policies/").content.decode()
        self.assertIn("4. Privacy Policy", pol_html)
        self.assertIn("themeToggle", pol_html)

    def test_dropdowns_school_onboarding_password_reset_parent_balance_and_bursar_refund(self):
        """Verifies dropdown presets, school onboarding, password reset, parent mini-statement, and bursar inline refunds."""
        from django.core import mail
        from wallet.models import SchoolOnboardingRequest

        # 1. Standardized dropdowns on Parent & POS pages
        parent_html = self.client.get("/").content.decode()
        for snippet in ("amountPreset", "networkSelect", "/parent/balance/", "/schools/register/"):
            self.assertIn(snippet, parent_html)

        self.client.login(username="canteen_staff", password="StrongPassword123!")
        pos_html = self.client.get("/pos/").content.decode()
        for snippet in ("itemPreset", "amountPreset", "/staff/password-change/"):
            self.assertIn(snippet, pos_html)

        # 2. School onboarding request validates Uganda phone, KYC Stage 1 fields, and SMS OTP
        bad_reg = self.client.post(
            "/schools/register/",
            {
                "school_name": "Yumbe High",
                "school_type": "PRIVATE",
                "moe_reg_no": "ME/22/9012",
                "district": "Yumbe",
                "approx_students": "350",
                "contact_name": "Bursar Ali",
                "contact_role": "School Bursar",
                "contact_nid": "CM90012104ABCD",
                "contact_phone": "07712",
                "otp_code": "123456",
                "consent_accepted": "on",
            },
        )
        self.assertEqual(bad_reg.status_code, 200)
        self.assertIn("too short", bad_reg.content.decode().lower())
        self.assertEqual(SchoolOnboardingRequest.objects.count(), 0)

        with patch("wallet.views.send_school_otp_sms") as mock_otp_sms:
            otp_res = self.client.post(
                "/api/schools/register/send-otp/",
                data=json.dumps({"contact_phone": "0772999888"}),
                content_type="application/json",
            )
            self.assertEqual(otp_res.status_code, 200)
            mock_otp_sms.assert_called_once()
            otp_sent = mock_otp_sms.call_args.args[1]

        ok_reg = self.client.post(
            "/schools/register/",
            {
                "school_name": "Yumbe High",
                "school_type": "PRIVATE",
                "moe_reg_no": "ME/22/9012",
                "district": "Yumbe",
                "approx_students": "750",
                "contact_name": "Bursar Ali",
                "contact_role": "School Bursar",
                "contact_nid": "CM90012104ABCD",
                "contact_phone": "0772999888",
                "contact_email": "bursar@yumbehigh.ug",
                "consent_accepted": "on",
                "otp_code": otp_sent,
            },
        )
        self.assertEqual(ok_reg.status_code, 200)
        self.assertIn("Application received", ok_reg.content.decode())
        req_obj = SchoolOnboardingRequest.objects.get(school_name="Yumbe High")
        self.assertEqual(req_obj.contact_phone, "256772999888")
        self.assertEqual(req_obj.moe_reg_no, "ME/22/9012")
        self.assertEqual(req_obj.contact_nid, "CM90012104ABCD")
        self.assertEqual(req_obj.nin_verification_status, "FORMAT_VALID")
        self.assertIsNotNone(req_obj.consent_accepted_at)
        self.assertTrue(req_obj.phone_verified)

        # 3. Password reset email flow
        self.bursar.email = "bursar@khs.ug"
        self.bursar.save(update_fields=["email"])
        with override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"):
            reset_res = self.client.post("/staff/password-reset/", {"email": "bursar@khs.ug"})
            self.assertRedirects(reset_res, "/staff/password-reset/done/")
            self.assertEqual(len(mail.outbox), 1)
            self.assertIn("/staff/reset/", mail.outbox[0].body)

        # 4. Parent balance & mini-statement lookup (requires valid PIN)
        bal_page = self.client.get("/parent/balance/")
        self.assertEqual(bal_page.status_code, 200)
        bad_pin = self.client.post(
            "/api/parent/balance/",
            data=json.dumps({"student_reg_no": self.student.student_reg_no, "pin": "0000"}),
            content_type="application/json",
        )
        self.assertEqual(bad_pin.status_code, 401)

        order = CanteenOrder.objects.create(
            student=self.student,
            attendant=self.attendant,
            amount=Decimal("1500.00"),
            items_note="Chapati",
        )
        self.student.wallet_balance = Decimal("8500.00")
        self.student.save(update_fields=["wallet_balance"])

        ok_bal = self.client.post(
            "/api/parent/balance/",
            data=json.dumps({"student_reg_no": self.student.student_reg_no, "pin": "1234"}),
            content_type="application/json",
        )
        self.assertEqual(ok_bal.status_code, 200)
        bal_json = ok_bal.json()
        self.assertEqual(Decimal(bal_json["wallet_balance"]), Decimal("8500.00"))
        self.assertTrue(any(a["title"] == "Chapati" for a in bal_json["recent_activity"]))

        # 5. Bursar report Top-Selling Items & in-page audited Refund action
        self.client.login(username="school_bursar", password="StrongPassword123!")
        rep_before = self.client.get("/report/daily/").content.decode()
        self.assertIn("Top-Selling Canteen Items", rep_before)
        self.assertIn("Chapati", rep_before)

        refund_res = self.client.post(
            "/report/daily/",
            {
                "action": "refund_order",
                "order_id": str(order.id),
                "refund_reason": "Wrong scan",
                "report_date": timezone.localdate().strftime("%Y-%m-%d"),
            },
            follow=True,
        )
        self.assertEqual(refund_res.status_code, 200)
        self.assertIn("Refunded UGX 1,500", refund_res.content.decode())
        self.student.refresh_from_db()
        self.assertEqual(self.student.wallet_balance, Decimal("10000.00"))
        self.assertTrue(CanteenRefund.objects.filter(order=order, refunded_by=self.bursar).exists())


class OnCommitSMSTests(TransactionTestCase):
    @patch("wallet.aggregator_service.send_topup_receipt_sms")
    @patch("wallet.aggregator_service.verify_flw_transaction_by_ref")
    def test_on_commit_sms_fires_with_short_ref(self, mock_verify, mock_sms):
        school = School.objects.create(
            name="Yumbe School",
            code_prefix="YMB",
            subaccount_id="RS_123",
        )
        student = Student.objects.create(
            school=school,
            full_name="Amina",
            parent_phone="0772111222",
            wallet_balance=Decimal("0.00"),
        )
        student.set_pin("1234")
        student.save()
        topup = WalletTopUp.objects.create(
            student=student,
            payer_phone="256772111222",
            amount=Decimal("5000.00"),
            platform_fee=Decimal("500.00"),
            status="PENDING",
        )
        mock_verify.return_value = {
            "status": "success",
            "data": {"status": "successful", "currency": "UGX", "amount": 5500},
        }

        res = self.client.post(
            "/api/parent/topup/verify/",
            data=json.dumps({"reference_id": str(topup.momo_reference_id)}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200)
        mock_sms.assert_called_once()
        kwargs = mock_sms.call_args.kwargs
        self.assertEqual(kwargs["tx_ref"], str(topup.momo_reference_id)[:8].upper())

    @patch("wallet.models.send_refund_receipt_sms")
    @patch("wallet.models.send_cash_topup_receipt_sms")
    @patch("wallet.views.send_canteen_purchase_sms")
    def test_on_commit_sms_for_sale_cash_deposit_and_refund(
        self, mock_sale_sms, mock_cash_sms, mock_refund_sms
    ):
        school = School.objects.create(
            name="Yumbe School",
            code_prefix="YMB",
            subaccount_id="RS_123",
            daily_spend_limit=Decimal("10000.00"),
        )
        attendant = User.objects.create_user(
            username="pos_user", password="StrongPassword123!"
        )
        bursar = User.objects.create_user(
            username="bursar_user", password="StrongPassword123!", is_staff=True
        )
        student = Student.objects.create(
            school=school,
            full_name="Amina Okello",
            class_stream="S.2 A",
            parent_phone="0772111222",
            wallet_balance=Decimal("0.00"),
        )
        student.set_pin("1234")
        student.save()

        # 1. Bursar Cash Deposit SMS
        self.client.login(username="bursar_user", password="StrongPassword123!")
        cash_res = self.client.post(
            "/report/daily/",
            {
                "student_reg_no": student.student_reg_no,
                "amount": "8000",
                "receipt_note": "Visiting Day #15",
            },
        )
        self.assertEqual(cash_res.status_code, 302)
        mock_cash_sms.assert_called_once()
        cash_kwargs = mock_cash_sms.call_args.kwargs
        self.assertEqual(cash_kwargs["student_name"], "Amina Okello")
        self.assertEqual(Decimal(cash_kwargs["amount_deposited"]), Decimal("8000"))
        self.assertEqual(cash_kwargs["receipt_note"], "Visiting Day #15")
        self.assertEqual(Decimal(cash_kwargs["new_balance"]), Decimal("8000"))
        self.assertEqual(cash_kwargs["recorded_by"], "bursar_user")

        # 2. Canteen Purchase SMS
        self.client.login(username="pos_user", password="StrongPassword123!")
        sale_res = self.client.post(
            "/api/canteen/checkout/",
            data=json.dumps({
                "student_reg_no": student.student_reg_no,
                "amount": 2500,
                "items_note": "Chapati + Soda",
                "pin": "1234",
            }),
            content_type="application/json",
        )
        self.assertEqual(sale_res.status_code, 200)
        mock_sale_sms.assert_called_once()
        sale_kwargs = mock_sale_sms.call_args.kwargs
        self.assertEqual(sale_kwargs["student_name"], "Amina Okello")
        self.assertEqual(Decimal(sale_kwargs["amount_spent"]), Decimal("2500"))
        self.assertEqual(sale_kwargs["items_note"], "Chapati + Soda")
        self.assertEqual(Decimal(sale_kwargs["new_balance"]), Decimal("5500"))
        order = CanteenOrder.objects.get(student=student)
        self.assertEqual(sale_kwargs["order_ref"], str(order.id)[:8].upper())

        # 3. Canteen Refund SMS
        CanteenRefund.objects.create(
            order=order,
            amount=Decimal("2500.00"),
            reason="Soda out of stock",
            refunded_by=bursar,
        )
        mock_refund_sms.assert_called_once()
        ref_kwargs = mock_refund_sms.call_args.kwargs
        self.assertEqual(ref_kwargs["student_name"], "Amina Okello")
        self.assertEqual(Decimal(ref_kwargs["amount_refunded"]), Decimal("2500"))
        self.assertEqual(ref_kwargs["reason"], "Soda out of stock")
        self.assertEqual(Decimal(ref_kwargs["new_balance"]), Decimal("8000"))
        self.assertEqual(ref_kwargs["order_ref"], str(order.id)[:8].upper())

        # 4. Placeholder/blank phone quietly skips all new SMS helpers
        no_phone_student = Student.objects.create(
            school=school,
            full_name="Peter Drani",
            parent_phone="N/A",
            wallet_balance=Decimal("5000.00"),
        )
        no_phone_student.set_pin("1234")
        no_phone_student.save()
        self.assertIsNone(
            sms_service.send_canteen_purchase_sms("N/A", "Peter Drani", "1000", "Tea", "4000", "ORD1")
        )
        self.assertIsNone(
            sms_service.send_cash_topup_receipt_sms("", "Peter Drani", "5000", "Cash", "9000", "bursar")
        )
        self.assertIsNone(
            sms_service.send_refund_receipt_sms("-", "Peter Drani", "1000", "5000", "Mistake", "ORD1")
        )


class NextGenFintechEnhancementTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.school_a = School.objects.create(
            name="Kampala Model School",
            code_prefix="KMS",
            subaccount_id="RS_KMS",
            daily_spend_limit=Decimal("5000.00"),
            low_balance_threshold=Decimal("2000.00"),
        )
        self.school_b = School.objects.create(
            name="Arua Academy",
            code_prefix="ARA",
            subaccount_id="RS_ARA",
            daily_spend_limit=Decimal("6000.00"),
            low_balance_threshold=Decimal("2000.00"),
        )
        self.student_a = Student.objects.create(
            school=self.school_a,
            student_reg_no="KMS-0001",
            full_name="Amina Hassan",
            class_stream="S.2 A",
            parent_phone="256772111222",
            wallet_balance=Decimal("4000.00"),
        )
        self.student_a.set_pin("1234")
        self.student_a.save()

        self.student_b = Student.objects.create(
            school=self.school_b,
            student_reg_no="ARA-0001",
            full_name="John Okello",
            class_stream="S.3 B",
            parent_phone="256752333444",
            wallet_balance=Decimal("8000.00"),
        )
        self.student_b.set_pin("5678")
        self.student_b.save()

    @patch("wallet.views.send_low_balance_alert_sms")
    @patch("wallet.views.send_canteen_purchase_sms")
    def test_low_balance_sms_triggers_once_and_resets_after_topup(self, mock_sale_sms, mock_low_sms):
        from wallet.models import StaffProfile

        attendant_a = User.objects.create_user(username="kms_pos", password="StrongPassword123!")
        StaffProfile.objects.create(user=attendant_a, school=self.school_a, role="CANTEEN")
        self.client.login(username="kms_pos", password="StrongPassword123!")

        with self.captureOnCommitCallbacks(execute=True):
            res1 = self.client.post(
                "/api/canteen/checkout/",
                data=json.dumps({
                    "student_reg_no": "KMS-0001",
                    "amount": 2500,
                    "items_note": "Lunch",
                    "pin": "1234",
                }),
                content_type="application/json",
            )
        self.assertEqual(res1.status_code, 200)
        self.assertTrue(res1.json()["low_balance_alert"])
        mock_low_sms.assert_called_once()
        self.student_a.refresh_from_db()
        self.assertEqual(self.student_a.wallet_balance, Decimal("1500.00"))
        self.assertTrue(self.student_a.low_balance_alert_sent)

        # Second purchase while still low must not spam parent again
        with self.captureOnCommitCallbacks(execute=True):
            res2 = self.client.post(
                "/api/canteen/checkout/",
                data=json.dumps({
                    "student_reg_no": "KMS-0001",
                    "amount": 500,
                    "items_note": "Water",
                    "pin": "1234",
                }),
                content_type="application/json",
            )
        self.assertEqual(res2.status_code, 200)
        self.assertFalse(res2.json()["low_balance_alert"])
        mock_low_sms.assert_called_once()

        # Bursar cash deposit above threshold clears low_balance_alert_sent flag
        BursarCashTopUp.objects.create(student=self.student_a, amount=Decimal("5000.00"))
        self.student_a.refresh_from_db()
        self.assertFalse(self.student_a.low_balance_alert_sent)

    def test_multi_school_isolation_for_pos_and_bursar(self):
        from wallet.models import StaffProfile

        attendant_a = User.objects.create_user(username="att_a", password="StrongPassword123!")
        StaffProfile.objects.create(user=attendant_a, school=self.school_a, role="CANTEEN")
        bursar_a = User.objects.create_user(
            username="bur_a", password="StrongPassword123!", is_staff=True
        )
        StaffProfile.objects.create(user=bursar_a, school=self.school_a, role="BURSAR")

        # POS attendant scoped to School A cannot search or charge School B
        self.client.login(username="att_a", password="StrongPassword123!")
        search_res = self.client.get("/api/pos/students/search/?q=Okello").json()
        self.assertEqual(search_res["results"], [])
        lookup_b = self.client.get("/api/student/lookup/?reg_no=ARA-0001")
        self.assertEqual(lookup_b.status_code, 404)
        charge_b = self.client.post(
            "/api/canteen/checkout/",
            data=json.dumps({
                "student_reg_no": "ARA-0001",
                "amount": 1000,
                "pin": "5678",
            }),
            content_type="application/json",
        )
        self.assertEqual(charge_b.status_code, 403)

        # Bursar scoped to School A sees only School A on report and cannot record School B cash
        self.client.login(username="bur_a", password="StrongPassword123!")
        rep_html = self.client.get("/report/daily/").content.decode()
        self.assertIn("Kampala Model School", rep_html)
        self.assertNotIn("Arua Academy", rep_html)

        cash_b = self.client.post(
            "/report/daily/",
            {"student_reg_no": "ARA-0001", "amount": "5000", "receipt_note": "Cross school"},
            follow=True,
        )
        self.assertIn("another school", cash_b.content.decode())
        self.student_b.refresh_from_db()
        self.assertEqual(self.student_b.wallet_balance, Decimal("8000.00"))

        # Django Admin querysets across School, Student, WalletTopUp, CanteenOrder, CanteenRefund, BursarCashTopUp
        ord_a = CanteenOrder.objects.create(student=self.student_a, amount=Decimal("500.00"))
        ord_b = CanteenOrder.objects.create(student=self.student_b, amount=Decimal("500.00"))
        CanteenRefund.objects.create(order=ord_a, amount=Decimal("500.00"), reason="Test A")
        CanteenRefund.objects.create(order=ord_b, amount=Decimal("500.00"), reason="Test B")
        BursarCashTopUp.objects.create(student=self.student_a, amount=Decimal("1000.00"))
        BursarCashTopUp.objects.create(student=self.student_b, amount=Decimal("1000.00"))
        WalletTopUp.objects.create(student=self.student_a, payer_phone="256772111222", amount=Decimal("2000.00"), platform_fee=Decimal("500.00"))
        WalletTopUp.objects.create(student=self.student_b, payer_phone="256752333444", amount=Decimal("2000.00"), platform_fee=Decimal("500.00"))

        rf = RequestFactory()
        req_a = rf.get("/admin/")
        req_a.user = bursar_a
        self.assertEqual(list(django_admin.site._registry[School].get_queryset(req_a)), [self.school_a])
        self.assertEqual(list(django_admin.site._registry[Student].get_queryset(req_a)), [self.student_a])
        self.assertEqual(django_admin.site._registry[CanteenOrder].get_queryset(req_a).count(), 1)
        self.assertEqual(django_admin.site._registry[CanteenRefund].get_queryset(req_a).count(), 1)
        self.assertEqual(django_admin.site._registry[BursarCashTopUp].get_queryset(req_a).count(), 1)
        self.assertEqual(django_admin.site._registry[WalletTopUp].get_queryset(req_a).count(), 1)

        # Parent mini-statement returns up to 10 recent activities
        for idx in range(10):
            CanteenOrder.objects.create(
                student=self.student_a, amount=Decimal("500.00"), items_note=f"Snack {idx}"
            )
        bal10 = self.client.post(
            "/api/parent/balance/",
            data=json.dumps({"student_reg_no": "KMS-0001", "pin": "1234"}),
            content_type="application/json",
        )
        self.assertEqual(bal10.status_code, 200)
        self.assertEqual(len(bal10.json()["recent_activity"]), 10)

    def test_parent_controls_limit_freeze_and_pin_change(self):
        # 1. Parent sets daily limit to 2000, freezes card, and updates PIN to 2468
        res_set = self.client.post(
            "/api/parent/settings/",
            data=json.dumps({
                "student_reg_no": "KMS-0001",
                "pin": "1234",
                "daily_spend_limit": "2000",
                "low_balance_threshold": "1000",
                "parent_frozen": True,
                "new_pin": "2468",
            }),
            content_type="application/json",
        )
        self.assertEqual(res_set.status_code, 200)
        set_data = res_set.json()
        self.assertTrue(set_data["parent_frozen"])
        self.assertTrue(set_data["pin_changed"])
        self.assertEqual(Decimal(set_data["daily_limit"]), Decimal("2000.00"))

        # 2. Canteen checkout rejects frozen card even with new PIN
        attendant = User.objects.create_user(username="pos_any", password="StrongPassword123!")
        self.client.login(username="pos_any", password="StrongPassword123!")
        frozen_res = self.client.post(
            "/api/canteen/checkout/",
            data=json.dumps({
                "student_reg_no": "KMS-0001",
                "amount": 1000,
                "pin": "2468",
            }),
            content_type="application/json",
        )
        self.assertEqual(frozen_res.status_code, 403)
        self.assertIn("frozen", frozen_res.json()["error"].lower())

        # 3. Parent unfreezes using new PIN, then checkout succeeds within 2000 cap
        unfreeze = self.client.post(
            "/api/parent/settings/",
            data=json.dumps({
                "student_reg_no": "KMS-0001",
                "pin": "2468",
                "parent_frozen": False,
            }),
            content_type="application/json",
        )
        self.assertEqual(unfreeze.status_code, 200)
        ok_res = self.client.post(
            "/api/canteen/checkout/",
            data=json.dumps({
                "student_reg_no": "KMS-0001",
                "amount": 1500,
                "pin": "2468",
            }),
            content_type="application/json",
        )
        self.assertEqual(ok_res.status_code, 200)

        bal_html = self.client.get("/parent/balance/").content.decode()
        for snippet in ("dailyLimitSelect", "lowBalSelect", "freezeSelect", "newPinInput"):
            self.assertIn(snippet, bal_html)

    @patch("wallet.views.send_welcome_pin_sms")
    def test_bursar_in_app_csv_import_offline_pos_queue_and_assetlinks(self, mock_welcome_sms):
        from wallet.models import StaffProfile

        bursar_a = User.objects.create_user(
            username="bur_csv", password="StrongPassword123!", is_staff=True
        )
        StaffProfile.objects.create(user=bursar_a, school=self.school_a, role="BURSAR")
        self.client.login(username="bur_csv", password="StrongPassword123!")

        tpl = self.client.get("/report/import-students/?template=csv")
        self.assertEqual(tpl.status_code, 200)
        self.assertIn("full_name,class_stream", tpl.content.decode())

        csv_upload = SimpleUploadedFile(
            "students.csv",
            b"full_name,class_stream,parent_phone,pin\nSarah Mutesi,S.1 North,0772888999,\n",
            content_type="text/csv",
        )
        res_imp = self.client.post(
            "/report/import-students/",
            {"csv_file": csv_upload},
        )
        self.assertEqual(res_imp.status_code, 200)
        html = res_imp.content.decode()
        self.assertIn("Sarah Mutesi", html)
        self.assertIn("KMS-0002", html)
        self.assertIn("/report/import-students/", html)
        mock_welcome_sms.assert_called_once()

        # POS offline queue + TWA assetlinks endpoint
        pos_html = self.client.get("/pos/").content.decode()
        for snippet in ("offlineQueueBar", "syncOfflineQueue", "enqueueOfflineCharge"):
            self.assertIn(snippet, pos_html)

        al_res = self.client.get("/.well-known/assetlinks.json")
        self.assertEqual(al_res.status_code, 200)
        self.assertEqual(al_res.json(), [])

    @patch("wallet.aggregator_service.requests.post")
    def test_sidebar_role_gating_and_parent_borne_fee_disclosure(self, mock_post):
        from wallet.aggregator_service import compute_flw_processing_fee
        from wallet.models import StaffProfile

        # 1. Parent page & API compute 1.4% MoMo processing fee on top of UGX 500 platform fee
        self.assertEqual(compute_flw_processing_fee(20000), 280)
        parent_html = self.client.get("/").content.decode()
        for snippet in ("computeFeeSummary", "MoMo processing fee (1.4%)", "You will be charged"):
            self.assertIn(snippet, parent_html)

        mock_post.return_value.json.return_value = {
            "status": "success",
            "meta": {"authorization": {"redirect": "https://pay.test/auth"}},
        }
        with override_settings(FLW_SECRET_KEY="FLWSECK-LIVE-999"):
            res = self.client.post(
                "/api/parent/topup/",
                data=json.dumps({
                    "student_reg_no": self.student_a.student_reg_no,
                    "amount": "20000",
                    "payer_phone": "0772111222",
                }),
                content_type="application/json",
            )
        self.assertEqual(res.status_code, 202)
        body = res.json()
        self.assertEqual(body["processing_fee"], 280)
        self.assertEqual(body["platform_fee"], 500)
        self.assertEqual(body["total_charged"], 20780)
        posted_payload = mock_post.call_args.kwargs["json"]
        self.assertEqual(posted_payload["amount"], 20780)
        self.assertEqual(posted_payload["subaccounts"][0]["transaction_charge"], 500)

        # 2. Sidebar role gating: CANTEEN sees POS + Noticeboard only; BURSAR sees all links
        canteen_user = User.objects.create_user(
            username="att_sidebar", password="StrongPassword123!", is_staff=True
        )
        StaffProfile.objects.create(user=canteen_user, school=self.school_a, role="CANTEEN")
        self.client.login(username="att_sidebar", password="StrongPassword123!")
        att_pos_html = self.client.get("/pos/").content.decode()
        self.assertIn('id="sidebar"', att_pos_html)
        self.assertIn("POS Checkout", att_pos_html)
        self.assertIn("Noticeboard", att_pos_html)
        self.assertNotIn("Daily Report", att_pos_html)
        self.assertNotIn("Manage Students", att_pos_html)
        self.assertNotIn("Import Students", att_pos_html)

        bursar_user = User.objects.create_user(
            username="bur_sidebar", password="StrongPassword123!", is_staff=True
        )
        StaffProfile.objects.create(user=bursar_user, school=self.school_a, role="BURSAR")
        self.client.login(username="bur_sidebar", password="StrongPassword123!")
        for url in ("/pos/", "/report/daily/", "/report/cards/", "/report/import-students/", "/report/noticeboard/"):
            page = self.client.get(url)
            self.assertEqual(page.status_code, 200, f"Expected 200 for {url}")
            html = page.content.decode()
            self.assertIn('id="sidebar"', html, f"Missing sidebar on {url}")
            self.assertIn("sidebar-identity", html, f"Missing sidebar identity header on {url}")
            self.assertIn(self.school_a.name, html, f"Missing school name in sidebar on {url}")
            self.assertIn("School Bursar", html, f"Missing role display in sidebar on {url}")
            self.assertIn("Daily Report", html, f"Missing Daily Report nav on {url}")
            self.assertIn("Manage Students", html, f"Missing Manage Students nav on {url}")

        # Public header & compliance pages
        parent_nav_html = self.client.get("/").content.decode()
        self.assertIn("Send Money", parent_nav_html)
        self.assertIn("Check Balance", parent_nav_html)
        self.assertIn("🏫 For Schools", parent_nav_html)
        pol_html = self.client.get("/policies/").content.decode()
        for snippet in ("NPSA 2020", "PDPA", "ROPA 2015", "FIA Standards"):
            self.assertIn(snippet, pol_html)

    def test_school_kyc_otp_lockout_validation_and_admin_approval(self):
        from django.contrib.admin.sites import AdminSite
        from wallet.admin import SchoolOnboardingRequestAdmin
        from wallet.models import AuditLog, School, SchoolOnboardingRequest

        # 0. 5-Step automated wizard + NIN API (no manual Verify NIN / Send SMS Code buttons)
        reg_get = self.client.get("/schools/register/").content.decode()
        for snippet in ('id="step-1"', 'id="step-2"', 'id="step-3"', 'id="step-4"', 'id="step-5"', "verifyNinCheck"):
            self.assertIn(snippet, reg_get)
        self.assertNotIn('id="verifyNinBtn"', reg_get)
        self.assertNotIn('id="sendOtpBtn"', reg_get)

        bad_nin_api = self.client.post(
            "/api/schools/register/verify-nin/",
            data=json.dumps({"contact_nid": "123", "contact_name": "Grace"}),
            content_type="application/json",
        )
        self.assertEqual(bad_nin_api.status_code, 400)
        self.assertEqual(bad_nin_api.json()["status"], "REJECTED")

        fmt_nin_api = self.client.post(
            "/api/schools/register/verify-nin/",
            data=json.dumps({"contact_nid": "CM90012104ABCD", "contact_name": "Grace"}),
            content_type="application/json",
        )
        self.assertEqual(fmt_nin_api.status_code, 200)
        self.assertEqual(fmt_nin_api.json()["status"], "FORMAT_VALID")
        self.assertFalse(fmt_nin_api.json()["verified"])

        with override_settings(NIRA_API_URL="https://nira.example.ug/verify", NIRA_API_KEY="nira-secret"):
            with patch("wallet.kyc_service.requests.post") as mock_nira_post:
                mock_nira_post.return_value.ok = True
                mock_nira_post.return_value.content = b'{"verified": true}'
                mock_nira_post.return_value.json.return_value = {"verified": True}
                live_nin = self.client.post(
                    "/api/schools/register/verify-nin/",
                    data=json.dumps({"contact_nid": "CM90012104ABCD", "contact_name": "Grace"}),
                    content_type="application/json",
                )
        self.assertEqual(live_nin.status_code, 200)
        self.assertEqual(live_nin.json()["status"], "NIRA_VERIFIED")
        self.assertTrue(live_nin.json()["verified"])

        # 1. Missing MoE reg / invalid NIN / missing PDPA consent rejected
        no_moe = self.client.post(
            "/schools/register/",
            {
                "school_name": "Arua Academy",
                "school_type": "PRIVATE",
                "moe_reg_no": "",
                "district": "Arua",
                "approx_students": "350",
                "contact_name": "Grace",
                "contact_role": "School Bursar",
                "contact_nid": "CM90012104ABCD",
                "consent_accepted": "on",
                "contact_phone": "0772333444",
                "otp_code": "123456",
            },
        )
        self.assertIn("ministry of education", no_moe.content.decode().lower())

        bad_nin = self.client.post(
            "/schools/register/",
            {
                "school_name": "Arua Academy",
                "school_type": "PRIVATE",
                "moe_reg_no": "ME/22/3333",
                "district": "Arua",
                "approx_students": "350",
                "contact_name": "Grace",
                "contact_role": "School Bursar",
                "contact_nid": "123",
                "consent_accepted": "on",
                "contact_phone": "0772333444",
                "otp_code": "123456",
            },
        )
        self.assertIn("invalid uganda nin", bad_nin.content.decode().lower())

        no_consent = self.client.post(
            "/schools/register/",
            {
                "school_name": "Arua Academy",
                "school_type": "PRIVATE",
                "moe_reg_no": "ME/22/3333",
                "district": "Arua",
                "approx_students": "350",
                "contact_name": "Grace",
                "contact_role": "School Bursar",
                "contact_nid": "CM90012104ABCD",
                "contact_phone": "0772333444",
                "otp_code": "123456",
            },
        )
        self.assertIn("pdpa privacy", no_consent.content.decode().lower())

        # 2. Send OTP (Sandbox vs Live gating), enforce cooldown, enforce 3 wrong attempts lockout
        with override_settings(AT_USERNAME="canteenpay_live", AT_API_KEY="live-at-key", LIVE_PAYMENTS_ENABLED=True):
            with patch("wallet.views.send_school_otp_sms", return_value=None):
                fail_gw = self.client.post(
                    "/api/schools/register/send-otp/",
                    data=json.dumps({"contact_phone": "0772333445"}),
                    content_type="application/json",
                )
                self.assertEqual(fail_gw.status_code, 502)
            with patch("wallet.views.send_school_otp_sms", return_value={"SMSMessageData": {}}) as mock_live:
                ok_gw = self.client.post(
                    "/api/schools/register/send-otp/",
                    data=json.dumps({"contact_phone": "0772333445"}),
                    content_type="application/json",
                )
                self.assertEqual(ok_gw.status_code, 200)
                self.assertEqual(ok_gw.json()["mode"], "LIVE")
                self.assertNotIn("sandbox_otp", ok_gw.json())
                mock_live.assert_called_once()

        with patch("wallet.views.send_school_otp_sms") as mock_sms:
            res1 = self.client.post(
                "/api/schools/register/send-otp/",
                data=json.dumps({"contact_phone": "0772333444"}),
                content_type="application/json",
            )
            self.assertEqual(res1.status_code, 200)
            self.assertEqual(res1.json()["mode"], "SANDBOX")
            res_cd = self.client.post(
                "/api/schools/register/send-otp/",
                data=json.dumps({"contact_phone": "0772333444"}),
                content_type="application/json",
            )
            self.assertEqual(res_cd.status_code, 429)
            real_otp = mock_sms.call_args.args[1]
            self.assertEqual(res1.json()["sandbox_otp"], real_otp)

        wrong_otp = "000000" if real_otp != "000000" else "999999"
        for expected_msg in ("2 attempt", "1 attempt", "too many incorrect otp"):
            fail_res = self.client.post(
                "/schools/register/",
                {
                    "school_name": "Arua Academy",
                    "school_type": "GOVERNMENT",
                    "moe_reg_no": "ME/22/3333",
                    "district": "Arua",
                    "approx_students": "350",
                    "contact_name": "Grace",
                    "contact_role": "School Bursar",
                    "contact_nid": "CM90012104ABCD",
                    "consent_accepted": "on",
                    "contact_phone": "0772333444",
                    "otp_code": wrong_otp,
                },
            )
            self.assertIn(expected_msg, fail_res.content.decode().lower())

        # 3. After 3 wrong attempts, OTP is cleared so even the old OTP fails until re-requested
        stale_res = self.client.post(
            "/schools/register/",
            {
                "school_name": "Arua Academy",
                "school_type": "GOVERNMENT",
                "moe_reg_no": "ME/22/3333",
                "district": "Arua",
                "approx_students": "350",
                "contact_name": "Grace",
                "contact_role": "School Bursar",
                "contact_nid": "CM90012104ABCD",
                "consent_accepted": "on",
                "contact_phone": "0772333444",
                "otp_code": real_otp,
            },
        )
        self.assertIn("request a 6-digit sms", stale_res.content.decode().lower())
        self.assertEqual(SchoolOnboardingRequest.objects.count(), 0)

        # 4. Admin approval action creates School record, records reviewer, and logs AuditLog
        req = SchoolOnboardingRequest.objects.create(
            school_name="Arua Academy",
            school_type="GOVERNMENT",
            moe_reg_no="ME/22/3333",
            district="Arua",
            contact_name="Grace",
            contact_nid="CM90012104ABCD",
            nin_verification_status="FORMAT_VALID",
            contact_phone="256772333444",
            phone_verified=True,
        )
        ma = SchoolOnboardingRequestAdmin(SchoolOnboardingRequest, AdminSite())
        fake_req = self.client.request().wsgi_request
        fake_req.user = User.objects.create_superuser("admin_kyc", "admin@canteenpay.ug", "StrongPass123!")
        fake_req._messages = []
        with patch.object(ma, "message_user"):
            ma.approve_and_create_school(fake_req, SchoolOnboardingRequest.objects.filter(pk=req.pk))
        req.refresh_from_db()
        self.assertEqual(req.status, "APPROVED")
        self.assertEqual(req.reviewed_by, fake_req.user)
        self.assertIsNotNone(req.reviewed_at)
        self.assertTrue(School.objects.filter(name="Arua Academy").exists())
        self.assertTrue(AuditLog.objects.filter(action="KYC_APPROVED").exists())

    def test_kyc_stage2_signed_link_upload_and_school_settlement_sync(self):
        import tempfile
        from django.contrib.admin.sites import AdminSite
        from django.core import mail
        from django.core.files.uploadedfile import SimpleUploadedFile
        from wallet.admin import SchoolOnboardingRequestAdmin
        from wallet.kyc_service import make_stage2_token
        from wallet.models import AuditLog, School, SchoolOnboardingRequest

        # Invalid/tampered Stage 2 token returns 400 cleanly
        bad_res = self.client.get("/schools/onboarding/stage2/bad-token-123/")
        self.assertEqual(bad_res.status_code, 400)
        self.assertIn("Invalid or Expired", bad_res.content.decode())

        req = SchoolOnboardingRequest.objects.create(
            school_name="Gulu Girls",
            school_type="PRIVATE",
            moe_reg_no="ME/22/8899",
            district="Gulu",
            contact_name="Bursar Apio",
            contact_nid="CF89010101ABCD",
            nin_verification_status="FORMAT_VALID",
            contact_phone="256772444555",
            contact_email="bursar@gulugirls.ug",
            phone_verified=True,
        )
        ma = SchoolOnboardingRequestAdmin(SchoolOnboardingRequest, AdminSite())
        fake_req = self.client.request().wsgi_request
        fake_req.user = User.objects.create_superuser("admin_s2", "ops@canteenpay.ug", "StrongPass123!")
        fake_req._messages = []
        with override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"):
            with patch.object(ma, "message_user"):
                ma.approve_and_create_school(fake_req, SchoolOnboardingRequest.objects.filter(pk=req.pk))
        self.assertEqual(len(mail.outbox), 1)
        m = re.search(r"/schools/onboarding/stage2/([^/]+)/", mail.outbox[0].body)
        self.assertIsNotNone(m, "Expected Stage 2 onboarding link in approval email")
        token = m.group(1)

        get_res = self.client.get(f"/schools/onboarding/stage2/{token}/")
        self.assertEqual(get_res.status_code, 200)
        self.assertIn("Gulu Girls", get_res.content.decode())

        with tempfile.TemporaryDirectory() as media_dir:
            with override_settings(MEDIA_ROOT=media_dir):
                bad_file_res = self.client.post(
                    f"/schools/onboarding/stage2/{token}/",
                    {
                        "bank_name": "Stanbic Bank",
                        "bank_account_name": "Gulu Girls Secondary School",
                        "bank_account_number": "9030099887766",
                        "licence_doc": SimpleUploadedFile("script.exe", b"MZ", content_type="application/octet-stream"),
                    },
                )
                self.assertEqual(bad_file_res.status_code, 200)
                self.assertIn("PDF, JPG, or PNG", bad_file_res.content.decode())

                ok_res = self.client.post(
                    f"/schools/onboarding/stage2/{token}/",
                    {
                        "bank_name": "Stanbic Bank Uganda",
                        "bank_account_name": "Gulu Girls Secondary School",
                        "bank_account_number": "9030099887766",
                        "bank_branch": "Gulu Branch",
                        "momo_merchant_code": "123456",
                        "licence_doc": SimpleUploadedFile("licence.pdf", b"%PDF-1.4 test", content_type="application/pdf"),
                        "bank_proof_doc": SimpleUploadedFile("bank.png", b"\x89PNG\r\n\x1a\n", content_type="image/png"),
                    },
                )
                self.assertEqual(ok_res.status_code, 200)
                self.assertIn("Settlement Details Received", ok_res.content.decode())

        req.refresh_from_db()
        self.assertIsNotNone(req.stage2_completed_at)
        self.assertEqual(req.bank_account_number, "9030099887766")
        school = School.objects.get(name="Gulu Girls")
        self.assertIn("9030099887766", school.settlement_account_details)
        self.assertEqual(school.momo_merchant_code, "123456")
        self.assertTrue(AuditLog.objects.filter(action="KYC_STAGE2_SUBMITTED", school=school).exists())

    def test_school_settings_staff_management_single_student_cards_and_404(self):
        from wallet.models import AuditLog, StaffProfile

        # 1. RBAC: CANTEEN and BURSAR blocked from /school/settings/ (403); HEADTEACHER allowed
        canteen = User.objects.create_user(username="set_canteen", password="StrongPassword123!", is_staff=True)
        StaffProfile.objects.create(user=canteen, school=self.school_a, role="CANTEEN")
        self.client.login(username="set_canteen", password="StrongPassword123!")
        self.assertEqual(self.client.get("/school/settings/").status_code, 403)
        self.assertEqual(self.client.post("/report/cards/", {"action": "create_student"}).status_code, 403)

        bursar = User.objects.create_user(username="set_bursar", password="StrongPassword123!", is_staff=True)
        StaffProfile.objects.create(user=bursar, school=self.school_a, role="BURSAR")
        self.client.login(username="set_bursar", password="StrongPassword123!")
        self.assertEqual(self.client.get("/school/settings/").status_code, 403)

        head = User.objects.create_user(username="set_head", password="StrongPassword123!", is_staff=True)
        StaffProfile.objects.create(user=head, school=self.school_a, role="HEADTEACHER")
        self.client.login(username="set_head", password="StrongPassword123!")
        head_get = self.client.get("/school/settings/")
        self.assertEqual(head_get.status_code, 200)
        self.assertIn("School Settings", head_get.content.decode())

        # 2. Headteacher updates school limits & creates/suspends scoped staff
        upd_res = self.client.post(
            "/school/settings/",
            {
                "action": "update_school",
                "daily_spend_limit": "8000",
                "low_balance_threshold": "1500",
                "settlement_account_details": "Centenary Bank - 3100011223",
                "momo_merchant_code": "MOMO99",
            },
        )
        self.assertRedirects(upd_res, "/school/settings/")
        self.school_a.refresh_from_db()
        self.assertEqual(self.school_a.daily_spend_limit, Decimal("8000.00"))
        self.assertEqual(self.school_a.low_balance_threshold, Decimal("1500.00"))
        self.assertTrue(AuditLog.objects.filter(action="SCHOOL_SETTINGS_UPDATED", school=self.school_a).exists())

        staff_res = self.client.post(
            "/school/settings/",
            {
                "action": "create_staff",
                "first_name": "Sarah",
                "last_name": "Namono",
                "username": "sarah_kiosk",
                "email": "sarah@schoola.ug",
                "role": "CANTEEN",
                "password": "TempPass123!",
            },
        )
        self.assertRedirects(staff_res, "/school/settings/")
        new_staff = User.objects.get(username="sarah_kiosk")
        self.assertTrue(new_staff.is_staff)
        self.assertEqual(new_staff.staff_profile.school, self.school_a)
        self.assertEqual(new_staff.staff_profile.role, "CANTEEN")

        toggle_res = self.client.post(
            "/school/settings/",
            {
                "action": "toggle_staff",
                "profile_id": str(new_staff.staff_profile.pk),
                "role": "BURSAR",
                "is_active": "",
            },
        )
        self.assertRedirects(toggle_res, "/school/settings/")
        new_staff.refresh_from_db()
        new_staff.staff_profile.refresh_from_db()
        self.assertFalse(new_staff.is_active)
        self.assertEqual(new_staff.staff_profile.role, "BURSAR")

        # 3. Single student creation, edit, and PIN reset in /report/cards/ (with cross-school isolation)
        other_stu = Student.objects.create(school=self.school_b, full_name="Other Kid", class_stream="P.1")
        other_stu.set_pin("1234")
        other_stu.save()

        self.client.login(username="set_bursar", password="StrongPassword123!")
        with patch("wallet.views.send_welcome_pin_sms") as mock_sms:
            create_res = self.client.post(
                "/report/cards/",
                {
                    "action": "create_student",
                    "full_name": "Okello Ivan",
                    "class_stream": "P.6 East",
                    "parent_phone": "0772666777",
                    "pin": "",
                    "daily_spend_limit": "6000",
                },
            )
            self.assertEqual(create_res.status_code, 200)
            self.assertIn("Okello Ivan", create_res.content.decode())
            mock_sms.assert_called_once()

        created_stu = Student.objects.get(full_name="Okello Ivan")
        self.assertEqual(created_stu.school, self.school_a)
        self.assertEqual(created_stu.daily_spend_limit, Decimal("6000.00"))

        with patch("wallet.views.send_welcome_pin_sms") as mock_reset_sms:
            reset_res = self.client.post(
                "/report/cards/",
                {"action": "reset_pin", "student_pk": str(created_stu.pk)},
            )
            self.assertEqual(reset_res.status_code, 200)
            self.assertRegex(reset_res.content.decode(), r'<span class="pin">\d{4}</span>')
            mock_reset_sms.assert_called_once()

        # Cross-school edit attempt is blocked
        self.client.post(
            "/report/cards/",
            {
                "action": "update_student",
                "student_pk": str(other_stu.pk),
                "full_name": "Hacked",
                "class_stream": "P.1",
                "is_active": "on",
            },
        )
        other_stu.refresh_from_db()
        self.assertEqual(other_stu.full_name, "Other Kid")

        # 4. Custom branded 404 page
        with override_settings(DEBUG=False, ALLOWED_HOSTS=["testserver"]):
            nf_res = self.client.get("/does-not-exist-404-check/")
        self.assertEqual(nf_res.status_code, 404)
        self.assertIn("Page Not Found", nf_res.content.decode())

    def test_canteen_menu_school_scoping_and_pos_integration(self):
        from wallet.models import AuditLog, CanteenMenuItem, StaffProfile

        head_a = User.objects.create_user(
            username="menu_head_a", password="StrongPassword123!", is_staff=True
        )
        StaffProfile.objects.create(user=head_a, school=self.school_a, role="HEADTEACHER")
        canteen_a = User.objects.create_user(
            username="menu_canteen_a", password="StrongPassword123!", is_staff=True
        )
        StaffProfile.objects.create(user=canteen_a, school=self.school_a, role="CANTEEN")
        canteen_b = User.objects.create_user(
            username="menu_canteen_b", password="StrongPassword123!", is_staff=True
        )
        StaffProfile.objects.create(user=canteen_b, school=self.school_b, role="CANTEEN")

        # 1. Headteacher adds custom menu items for school_a
        self.client.login(username="menu_head_a", password="StrongPassword123!")
        res1 = self.client.post(
            "/school/settings/",
            {
                "action": "add_menu_item",
                "item_name": "Rolex Special",
                "default_price": "2,500",
                "sort_order": "1",
            },
        )
        self.assertRedirects(res1, "/school/settings/")
        res2 = self.client.post(
            "/school/settings/",
            {
                "action": "add_menu_item",
                "item_name": "Cold Juice",
                "default_price": "1500",
                "sort_order": "2",
            },
        )
        self.assertRedirects(res2, "/school/settings/")
        self.assertEqual(CanteenMenuItem.objects.filter(school=self.school_a).count(), 2)
        self.assertTrue(
            AuditLog.objects.filter(action="MENU_ITEM_ADDED", school=self.school_a).exists()
        )

        # Duplicate item name rejected
        dup_res = self.client.post(
            "/school/settings/",
            {"action": "add_menu_item", "item_name": "rolex special", "default_price": "3000"},
            follow=True,
        )
        self.assertIn("already exists", dup_res.content.decode())
        self.assertEqual(CanteenMenuItem.objects.filter(school=self.school_a).count(), 2)

        # 2. Canteen attendant at school_a sees custom items (not system defaults)
        self.client.login(username="menu_canteen_a", password="StrongPassword123!")
        pos_a = self.client.get("/pos/").content.decode()
        self.assertIn("Rolex Special", pos_a)
        self.assertIn('data-price="2500"', pos_a)
        self.assertIn("Cold Juice", pos_a)
        self.assertNotIn("Cassava / Matooke", pos_a)

        # 3. Canteen attendant at school_b sees system defaults (cross-school isolation)
        self.client.login(username="menu_canteen_b", password="StrongPassword123!")
        pos_b = self.client.get("/pos/").content.decode()
        self.assertIn("Cassava / Matooke", pos_b)
        self.assertNotIn("Rolex Special", pos_b)

        # 4. Disable & delete item for school_a
        self.client.login(username="menu_head_a", password="StrongPassword123!")
        cold_juice = CanteenMenuItem.objects.get(school=self.school_a, name="Cold Juice")
        self.client.post(
            "/school/settings/",
            {"action": "toggle_menu_item", "item_id": str(cold_juice.pk)},
        )
        cold_juice.refresh_from_db()
        self.assertFalse(cold_juice.is_active)

        self.client.login(username="menu_canteen_a", password="StrongPassword123!")
        pos_a_after_toggle = self.client.get("/pos/").content.decode()
        self.assertIn("Rolex Special", pos_a_after_toggle)
        self.assertNotIn("Cold Juice", pos_a_after_toggle)

        self.client.login(username="menu_head_a", password="StrongPassword123!")
        self.client.post(
            "/school/settings/",
            {"action": "delete_menu_item", "item_id": str(cold_juice.pk)},
        )
        self.assertFalse(CanteenMenuItem.objects.filter(pk=cold_juice.pk).exists())
        self.assertTrue(
            AuditLog.objects.filter(action="MENU_ITEM_DELETED", school=self.school_a).exists()
        )

    def test_audit_log_viewer_rbac_filtering_and_csv(self):
        from wallet.models import AuditLog, StaffProfile

        canteen = User.objects.create_user(
            username="audit_canteen", password="StrongPassword123!", is_staff=True
        )
        StaffProfile.objects.create(user=canteen, school=self.school_a, role="CANTEEN")
        bursar = User.objects.create_user(
            username="audit_bursar", password="StrongPassword123!", is_staff=True
        )
        StaffProfile.objects.create(user=bursar, school=self.school_a, role="BURSAR")
        head_a = User.objects.create_user(
            username="audit_head_a", password="StrongPassword123!", is_staff=True
        )
        StaffProfile.objects.create(user=head_a, school=self.school_a, role="HEADTEACHER")

        AuditLog.objects.create(
            actor=head_a,
            school=self.school_a,
            action="PIN_RESET",
            target_ref=self.student_a.student_reg_no,
            details="Reset student PIN for parent request",
        )
        AuditLog.objects.create(
            actor=head_a,
            school=self.school_a,
            action="CASH_TOPUP",
            target_ref=self.student_a.student_reg_no,
            details="Desk cash top-up UGX 10000",
        )
        AuditLog.objects.create(
            actor=None,
            school=self.school_b,
            action="PIN_RESET",
            target_ref="BRG-9999",
            details="Secret School B audit entry",
        )

        # 1. RBAC: CANTEEN and BURSAR get 403
        self.client.login(username="audit_canteen", password="StrongPassword123!")
        self.assertEqual(self.client.get("/school/audit-log/").status_code, 403)
        self.client.login(username="audit_bursar", password="StrongPassword123!")
        self.assertEqual(self.client.get("/school/audit-log/").status_code, 403)

        # 2. HEADTEACHER sees only school_a entries and sidebar link
        self.client.login(username="audit_head_a", password="StrongPassword123!")
        today_str = timezone.localdate().strftime("%Y-%m-%d")
        res = self.client.get(f"/school/audit-log/?from_date={today_str}&to_date={today_str}")
        self.assertEqual(res.status_code, 200)
        html = res.content.decode()
        self.assertIn("Audit Log", html)
        self.assertIn("Reset student PIN for parent request", html)
        self.assertIn("Desk cash top-up UGX 10000", html)
        self.assertNotIn("Secret School B audit entry", html)

        # 3. Action filter narrows entries
        filt_res = self.client.get(
            f"/school/audit-log/?from_date={today_str}&to_date={today_str}&action_filter=PIN_RESET"
        )
        filt_html = filt_res.content.decode()
        self.assertIn("Reset student PIN for parent request", filt_html)
        self.assertNotIn("Desk cash top-up UGX 10000", filt_html)

        # 4. CSV export returns school_a filtered CSV only
        csv_res = self.client.get(
            f"/school/audit-log/?from_date={today_str}&to_date={today_str}&action_filter=PIN_RESET&export=csv"
        )
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn("text/csv", csv_res["Content-Type"])
        self.assertIn("audit-log-", csv_res["Content-Disposition"])
        csv_body = csv_res.content.decode()
        self.assertIn("Action,Actor,School,Target Ref,Details,IP Address", csv_body)
        self.assertIn("Reset student PIN for parent request", csv_body)
        self.assertNotIn("Secret School B audit entry", csv_body)

    def test_date_range_reconciliation_and_csv(self):
        from wallet.models import CanteenRefund, StaffProfile

        bursar_a = User.objects.create_user(
            username="range_bursar_a", password="StrongPassword123!", is_staff=True
        )
        StaffProfile.objects.create(user=bursar_a, school=self.school_a, role="BURSAR")

        today = timezone.localdate()
        ten_days_ago = timezone.now() - timedelta(days=10)
        old_date_str = ten_days_ago.astimezone(timezone.get_current_timezone()).strftime("%Y-%m-%d")
        today_str = today.strftime("%Y-%m-%d")

        # Day -10 order + refund for school_a
        old_order = CanteenOrder.objects.create(
            student=self.student_a,
            amount=Decimal("4000.00"),
            items_note="Lunch",
            attendant=bursar_a,
        )
        CanteenOrder.objects.filter(pk=old_order.pk).update(created_at=ten_days_ago)
        refund = CanteenRefund.objects.create(
            order=old_order,
            amount=Decimal("1000.00"),
            reason="Overcharged",
            refunded_by=bursar_a,
        )
        # Note: bursar_daily_report filters CanteenRefund by order__created_at__date
        self.assertIsNotNone(refund.pk)

        # Today order + online top-up + cash top-up for school_a
        CanteenOrder.objects.create(
            student=self.student_a,
            amount=Decimal("2500.00"),
            items_note="Rolex",
            attendant=bursar_a,
        )
        WalletTopUp.objects.create(
            student=self.student_a,
            amount=Decimal("15000.00"),
            platform_fee=Decimal("500.00"),
            payer_phone="0772000111",
            status="SUCCESSFUL",
        )
        BursarCashTopUp.objects.create(
            student=self.student_a,
            amount=Decimal("5000.00"),
            receipt_note="Desk #1",
            received_by=bursar_a,
        )

        # School B data should not leak into school_a scoped bursar report
        WalletTopUp.objects.create(
            student=self.student_b,
            amount=Decimal("99000.00"),
            platform_fee=Decimal("500.00"),
            payer_phone="0772000222",
            status="SUCCESSFUL",
        )

        # Net canteen sales = (4000 + 2500) - 1000 = 5500; Online = 15000; Cash = 5000; Platform = 500
        self.client.login(username="range_bursar_a", password="StrongPassword123!")
        res = self.client.get(
            f"/report/daily/?from_date={old_date_str}&to_date={today_str}"
        )
        self.assertEqual(res.status_code, 200)
        html = res.content.decode()
        self.assertIn("Date-Range Term Reconciliation", html)
        self.assertIn(f'value="{old_date_str}"', html)
        self.assertIn(f'value="{today_str}"', html)
        self.assertIn("UGX 5500", html)
        self.assertIn("UGX 15000", html)
        self.assertNotIn(self.school_b.name, html)

        # CSV export for date range
        csv_res = self.client.get(
            f"/report/daily/?from_date={old_date_str}&to_date={today_str}&export=range_csv"
        )
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn("text/csv", csv_res["Content-Type"])
        self.assertIn("canteenpay-reconciliation-", csv_res["Content-Disposition"])
        csv_body = csv_res.content.decode()
        self.assertIn(
            "School,Online Top-Ups (UGX),Top-Up Count,Cash Top-Ups (UGX),Cash Count,Net Canteen Sales (UGX),Order Count,Refunds (UGX),Platform Revenue (UGX)",
            csv_body,
        )
        self.assertIn(f"{self.school_a.name},15000,1,5000,1,5500,2,1000,500", csv_body)
        self.assertNotIn(self.school_b.name, csv_body)


class RealWorldValidationAndPlatformPortalTests(TestCase):
    """Covers real-world phone/email validation, SMS modes/sender ID, PIN slip fixes, password reset UI, and /platform/onboarding/."""

    def setUp(self):
        cache.clear()
        self.school = School.objects.create(
            name="Mengo Pilot SS",
            code_prefix="MPS",
            daily_spend_limit=Decimal("20000.00"),
            subaccount_id="RS_MPS_001",
        )
        self.head = User.objects.create_user(
            username="pilot_head",
            email="head@mengo.ac.ug",
            password="StrongPassword123!",
            is_staff=True,
        )
        from wallet.models import StaffProfile

        StaffProfile.objects.create(user=self.head, school=self.school, role="HEADTEACHER")
        self.superuser = User.objects.create_superuser(
            username="platform_admin",
            email="ops@canteenpay.ug",
            password="StrongPassword123!",
        )

    @patch("wallet.views.send_welcome_pin_sms")
    def test_create_single_student_and_repeated_reset_pin_succeed_without_500(self, mock_sms):
        self.client.login(username="pilot_head", password="StrongPassword123!")

        # 1. Invalid repeated-digit phone is rejected cleanly (no 500, no create)
        bad_res = self.client.post(
            "/report/cards/",
            {
                "action": "create_student",
                "full_name": "Bad Phone Student",
                "class_stream": "S.1 North",
                "parent_phone": "0777777777",
            },
            follow=True,
        )
        self.assertEqual(bad_res.status_code, 200)
        self.assertFalse(Student.objects.filter(full_name="Bad Phone Student").exists())

        # 2. Create Byaruhanga Paul (S.2 East, 0772888999)
        create_res = self.client.post(
            "/report/cards/",
            {
                "action": "create_student",
                "full_name": "Byaruhanga Paul",
                "class_stream": "S.2 East",
                "parent_phone": "0772888999",
            },
        )
        self.assertEqual(create_res.status_code, 200)
        html = create_res.content.decode()
        self.assertIn("Byaruhanga Paul", html)
        self.assertIn("S.2 East", html)
        paul = Student.objects.get(full_name="Byaruhanga Paul")
        self.assertEqual(paul.parent_phone, "256772888999")
        mock_sms.assert_called_once()
        self.assertEqual(mock_sms.call_args.kwargs["class_stream"], "S.2 East")
        self.assertEqual(mock_sms.call_args.kwargs["code"], paul.student_reg_no)

        # 3. Create a second student Nabirye Sarah and test repeated Reset PIN calls
        sarah = Student(
            school=self.school,
            full_name="Nabirye Sarah",
            class_stream="S.3 West",
            parent_phone="256752123456",
        )
        sarah.set_pin("1234")
        sarah.save()

        mock_sms.reset_mock()
        for target_student in (sarah, paul):
            reset_res = self.client.post(
                "/report/cards/",
                {"action": "reset_pin", "student_pk": str(target_student.pk)},
            )
            self.assertEqual(reset_res.status_code, 200)
            self.assertIn(target_student.full_name, reset_res.content.decode())
        self.assertEqual(mock_sms.call_count, 2)

    def test_ug_phone_validation_and_network_auto_detection(self):
        from wallet.views import _validate_ug_phone, detect_ug_network

        for raw, expected_norm, expected_net in [
            ("0772888999", "256772888999", "MTN"),
            ("+256 782 111 222", "256782111222", "MTN"),
            ("0761234567", "256761234567", "MTN"),
            ("0392123456", "256392123456", "MTN"),
            ("0701234567", "256701234567", "Airtel"),
            ("0740123456", "256740123456", "Airtel"),
            ("0752123456", "256752123456", "Airtel"),
        ]:
            norm, err = _validate_ug_phone(raw)
            self.assertIsNone(err, msg=f"Unexpected error for {raw}: {err}")
            self.assertEqual(norm, expected_norm)
            self.assertEqual(detect_ug_network(norm), expected_net)

        for bad in ["0777777777", "0712345678", "077212345", "abc1234567", "+254712345678"]:
            norm, err = _validate_ug_phone(bad)
            self.assertIsNone(norm)
            self.assertIsNotNone(err)

    def test_professional_email_validation_in_onboarding_and_staff_settings(self):
        from wallet.views import _validate_professional_email

        for bad_email in ["not-an-email", "bursar@school", "a..b@school.ac.ug", ".a@school.ac.ug"]:
            _, err = _validate_professional_email(bad_email, required=False)
            self.assertIsNotNone(err, msg=f"Expected rejection for {bad_email}")

        norm_email, err = _validate_professional_email("  Bursar@Mengo.ac.ug ", required=True)
        self.assertIsNone(err)
        self.assertEqual(norm_email, "bursar@mengo.ac.ug")

        # Onboarding wizard rejects invalid email on Step 3 server-side
        res = self.client.post(
            "/schools/register/",
            {
                "school_name": "Test Academy",
                "school_type": "PRIVATE",
                "moe_reg_no": "ME/22/9999",
                "district": "Kampala",
                "contact_name": "Kato John",
                "contact_nid": "CM90012345ABCD",
                "contact_phone": "0772888999",
                "contact_email": "invalid-email-no-domain",
                "consent_accepted": "on",
                "otp_code": "123456",
            },
        )
        self.assertEqual(res.status_code, 200)
        self.assertIn("valid email address", res.content.decode().lower())

        # Staff creation rejects invalid email cleanly and saves valid email
        self.client.login(username="pilot_head", password="StrongPassword123!")
        bad_staff = self.client.post(
            "/school/settings/",
            {
                "action": "create_staff",
                "username": "bad_email_bursar",
                "email": "wrong@nodot",
                "role": "BURSAR",
                "password": "StrongPassword123!",
            },
            follow=True,
        )
        self.assertEqual(bad_staff.status_code, 200)
        self.assertFalse(User.objects.filter(username="bad_email_bursar").exists())

    @patch("wallet.sms_service.SMSService")
    def test_sms_three_tier_modes_and_sender_id_passthrough(self, mock_sms_cls):
        mock_instance = mock_sms_cls.return_value
        mock_instance.send.return_value = {
            "SMSMessageData": {"Recipients": [{"statusCode": 101, "status": "Success"}]}
        }

        # Tier 1: Local dev mode (AT_API_KEY empty) -> exposes sandbox_otp
        with override_settings(AT_USERNAME="sandbox", AT_API_KEY="", AT_SENDER_ID="", LIVE_PAYMENTS_ENABLED=False):
            cache.clear()
            r1 = self.client.post(
                "/api/schools/register/send-otp/",
                data=json.dumps({"contact_phone": "0772888999"}),
                content_type="application/json",
            )
            self.assertEqual(r1.status_code, 200)
            b1 = r1.json()
            self.assertEqual(b1["mode"], "SANDBOX")
            self.assertEqual(b1["network"], "MTN")
            self.assertIn("sandbox_otp", b1)

            # Verify Step 4 auto-verify endpoint: rejects 5-digit & wrong 6-digit, accepts valid 6-digit
            bad_len = self.client.post(
                "/api/schools/register/verify-otp/",
                data=json.dumps({"contact_phone": "0772888999", "otp_code": "12345"}),
                content_type="application/json",
            )
            self.assertEqual(bad_len.status_code, 400)
            bad_code = self.client.post(
                "/api/schools/register/verify-otp/",
                data=json.dumps({"contact_phone": "0772888999", "otp_code": "000000"}),
                content_type="application/json",
            )
            self.assertEqual(bad_code.status_code, 400)
            self.assertIn("2 attempt(s) remaining", bad_code.json()["error"])
            good_code = self.client.post(
                "/api/schools/register/verify-otp/",
                data=json.dumps({"contact_phone": "0772888999", "otp_code": b1["sandbox_otp"]}),
                content_type="application/json",
            )
            self.assertEqual(good_code.status_code, 200)
            self.assertTrue(good_code.json()["ok"])

        # Tier 2: AT Sandbox configured (AT_USERNAME=sandbox + AT_API_KEY set) -> dispatches to AT Sandbox, hides OTP
        with override_settings(
            AT_USERNAME="sandbox",
            AT_API_KEY="atsk_sandbox_test_key",
            AT_SENDER_ID="",
            LIVE_PAYMENTS_ENABLED=False,
        ):
            cache.clear()
            r2 = self.client.post(
                "/api/schools/register/send-otp/",
                data=json.dumps({"contact_phone": "0752111222"}),
                content_type="application/json",
            )
            self.assertEqual(r2.status_code, 200)
            b2 = r2.json()
            self.assertEqual(b2["mode"], "AT_SANDBOX")
            self.assertEqual(b2["network"], "Airtel")
            self.assertNotIn("sandbox_otp", b2)
            mock_sms_cls.assert_called_with("sandbox", "atsk_sandbox_test_key")

        # Tier 3: Live AT credentials + Sender ID -> passes sender_id cleanly without code changes
        with override_settings(
            AT_USERNAME="canteenpay_ug",
            AT_API_KEY="atsk_live_test_key",
            AT_SENDER_ID="CanteenPay",
            LIVE_PAYMENTS_ENABLED=True,
        ):
            cache.clear()
            r3 = self.client.post(
                "/api/schools/register/send-otp/",
                data=json.dumps({"contact_phone": "0782333444"}),
                content_type="application/json",
            )
            self.assertEqual(r3.status_code, 200)
            b3 = r3.json()
            self.assertEqual(b3["mode"], "LIVE")
            mock_sms_cls.assert_called_with("canteenpay_ug", "atsk_live_test_key")
            _, kwargs = mock_instance.send.call_args
            self.assertEqual(kwargs["sender_id"], "CanteenPay")

    def test_platform_onboarding_portal_replaces_admin_kyc_workflow(self):
        from wallet.models import AuditLog, SchoolOnboardingRequest

        req1 = SchoolOnboardingRequest.objects.create(
            school_name="Nsambya Parents School",
            school_type="PRIVATE",
            moe_reg_no="ME/22/7711",
            district="Kampala",
            contact_name="Ssemakula Peter",
            contact_nid="CM88012345WXYZ",
            contact_phone="256772334455",
            phone_verified=True,
            contact_email="bursar@nsambya.ac.ug",
        )
        req2 = SchoolOnboardingRequest.objects.create(
            school_name="Duplicate School Req",
            school_type="PRIVATE",
            moe_reg_no="ME/22/7712",
            district="Wakiso",
            contact_name="Jane Doe",
            contact_nid="CF88012345WXYZ",
            contact_phone="256702334455",
            phone_verified=True,
        )

        # Non-superuser staff gets 403
        self.client.login(username="pilot_head", password="StrongPassword123!")
        self.assertEqual(self.client.get("/platform/onboarding/").status_code, 403)

        # Superuser loads portal & approves req1
        self.client.login(username="platform_admin", password="StrongPassword123!")
        portal = self.client.get("/platform/onboarding/")
        self.assertEqual(portal.status_code, 200)
        self.assertIn("Nsambya Parents School", portal.content.decode())

        app_res = self.client.post(
            "/platform/onboarding/",
            {
                "action": "approve_request",
                "req_id": str(req1.pk),
                "status_filter": "PENDING",
                "review_notes": "NIN & MoES checked",
            },
            follow=True,
        )
        self.assertEqual(app_res.status_code, 200)
        req1.refresh_from_db()
        self.assertEqual(req1.status, "APPROVED")
        self.assertEqual(req1.review_notes, "NIN & MoES checked")
        created_school = School.objects.get(name="Nsambya Parents School")
        self.assertIn("/schools/onboarding/stage2/", app_res.content.decode())

        # Superuser updates subaccount
        sub_res = self.client.post(
            "/platform/onboarding/",
            {
                "action": "update_subaccount",
                "school_id": str(created_school.pk),
                "subaccount_id": "RS_LIVE_9988",
                "settlement_account_details": "Stanbic Kampala 90300112233",
            },
            follow=True,
        )
        self.assertEqual(sub_res.status_code, 200)
        created_school.refresh_from_db()
        self.assertEqual(created_school.subaccount_id, "RS_LIVE_9988")

        # Superuser declines req2
        dec_res = self.client.post(
            "/platform/onboarding/",
            {
                "action": "decline_request",
                "req_id": str(req2.pk),
                "status_filter": "PENDING",
                "review_notes": "Invalid MoES doc",
            },
            follow=True,
        )
        self.assertEqual(dec_res.status_code, 200)
        req2.refresh_from_db()
        self.assertEqual(req2.status, "DECLINED")
        self.assertTrue(AuditLog.objects.filter(action="KYC_APPROVED").exists())
        self.assertTrue(AuditLog.objects.filter(action="KYC_DECLINED").exists())
        self.assertTrue(AuditLog.objects.filter(action="SCHOOL_SUBACCOUNT_UPDATED").exists())

    def test_staff_email_password_reset_form_visible(self):
        res = self.client.get("/staff/password-reset/")
        self.assertEqual(res.status_code, 200)
        html = res.content.decode()
        self.assertIn('type="email"', html)
        self.assertIn('name="email"', html)
        self.assertIn("Send Email Reset Link", html)


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class NotificationSmsRulesAndOpsTests(TransactionTestCase):
    """Covers in-app Bell Notifications, SmsDeliveryLog, SMS rules, KYC emails, daily digest, CSV preview, and parent statement."""

    def setUp(self):
        cache.clear()
        from wallet.models import StaffProfile

        self.school_a = School.objects.create(
            name="Kampala Pilot High",
            code_prefix="KPH",
            daily_spend_limit=Decimal("10000.00"),
            low_balance_threshold=Decimal("1000.00"),
            subaccount_id="RS_KPH_1",
        )
        self.school_b = School.objects.create(
            name="Entebbe Annex",
            code_prefix="ENA",
            daily_spend_limit=Decimal("10000.00"),
        )
        self.head_a = User.objects.create_user(
            username="notif_head_a",
            email="head@kph.ac.ug",
            password="StrongPassword123!",
            is_staff=True,
        )
        StaffProfile.objects.create(user=self.head_a, school=self.school_a, role="HEADTEACHER")
        self.bursar_a = User.objects.create_user(
            username="notif_bursar_a",
            email="bursar@kph.ac.ug",
            password="StrongPassword123!",
            is_staff=True,
        )
        StaffProfile.objects.create(user=self.bursar_a, school=self.school_a, role="BURSAR")
        self.canteen_a = User.objects.create_user(
            username="notif_canteen_a",
            email="canteen@kph.ac.ug",
            password="StrongPassword123!",
            is_staff=True,
        )
        StaffProfile.objects.create(user=self.canteen_a, school=self.school_a, role="CANTEEN")
        self.head_b = User.objects.create_user(
            username="notif_head_b",
            email="head@ena.ac.ug",
            password="StrongPassword123!",
            is_staff=True,
        )
        StaffProfile.objects.create(user=self.head_b, school=self.school_b, role="HEADTEACHER")
        self.superuser = User.objects.create_superuser(
            username="notif_super",
            email="ops@canteenpay.ug",
            password="StrongPassword123!",
        )

        self.student_a = Student(
            school=self.school_a,
            full_name="Okello Brian",
            class_stream="S.2 North",
            parent_phone="256772111222",
            wallet_balance=Decimal("20000.00"),
        )
        self.student_a.set_pin("1234")
        self.student_a.save()

    @patch("wallet.aggregator_service.verify_flw_transaction_by_ref")
    def test_notifications_created_and_scoped_across_money_security_and_kyc(self, mock_flw):
        from django.core import mail
        from wallet.kyc_service import decline_onboarding_request, make_stage2_token
        from wallet.models import Notification, SchoolOnboardingRequest, SmsDeliveryLog

        # 1. Parent MoMo top-up credited -> notifies school + logs TOPUP_RECEIPT SMS
        topup = WalletTopUp.objects.create(
            student=self.student_a,
            payer_phone="256772111222",
            amount=Decimal("10000.00"),
            platform_fee=Decimal("140.00"),
        )
        mock_flw.return_value = {
            "status": "success",
            "data": {"status": "successful", "currency": "UGX", "amount": 10140},
        }
        from wallet.aggregator_service import verify_and_credit_flw_topup

        outcome, _, _ = verify_and_credit_flw_topup(str(topup.momo_reference_id))
        self.assertEqual(outcome, "CREDITED")
        self.assertTrue(
            Notification.objects.filter(school=self.school_a, category="TOPUP").exists()
        )
        self.assertTrue(
            SmsDeliveryLog.objects.filter(
                school=self.school_a, event_type="TOPUP_RECEIPT", status="SKIPPED"
            ).exists()
        )

        # 2. Bursar Cash deposit (HEADTEACHER notification) & Refund (BURSAR_HEAD notification)
        BursarCashTopUp.objects.create(
            student=self.student_a,
            amount=Decimal("5000.00"),
            receipt_note="Desk receipt",
            received_by=self.bursar_a,
        )
        self.assertTrue(
            Notification.objects.filter(
                school=self.school_a, category="CASH_TOPUP", target_role="HEADTEACHER"
            ).exists()
        )
        order = CanteenOrder.objects.create(
            student=self.student_a,
            amount=Decimal("3000.00"),
            items_note="Lunch",
            attendant=self.canteen_a,
        )
        CanteenRefund.objects.create(
            order=order, amount=Decimal("3000.00"), reason="Cancelled", refunded_by=self.bursar_a
        )
        self.assertTrue(
            Notification.objects.filter(school=self.school_a, category="REFUND").exists()
        )

        # 3. Parent freezes wallet -> ALL_SCHOOL notification + WALLET_CONTROL SMS
        freeze_res = self.client.post(
            "/api/parent/settings/",
            data=json.dumps({
                "student_reg_no": self.student_a.student_reg_no,
                "pin": "1234",
                "parent_frozen": True,
            }),
            content_type="application/json",
        )
        self.assertEqual(freeze_res.status_code, 200)
        self.assertTrue(
            Notification.objects.filter(
                school=self.school_a, category="WALLET_CONTROL", target_role="ALL_SCHOOL"
            ).exists()
        )
        self.assertTrue(
            SmsDeliveryLog.objects.filter(
                school=self.school_a, event_type="WALLET_CONTROL"
            ).exists()
        )

        # 4. 5 wrong PIN attempts -> PIN_LOCKOUT notification
        self.client.login(username="notif_canteen_a", password="StrongPassword123!")
        for _ in range(5):
            self.client.post(
                "/api/canteen/checkout/",
                data=json.dumps({
                    "student_reg_no": self.student_a.student_reg_no,
                    "amount": 1000,
                    "pin": "9999",
                }),
                content_type="application/json",
            )
        self.assertTrue(
            Notification.objects.filter(school=self.school_a, category="PIN_LOCKOUT").exists()
        )

        # 5. KYC Stage 1 & Stage 2 notify platform admins via bell + email; decline emails applicant
        otp_r = self.client.post(
            "/api/schools/register/send-otp/",
            data=json.dumps({"contact_phone": "0772445566"}),
            content_type="application/json",
        )
        otp_code = otp_r.json()["sandbox_otp"]
        self.client.post(
            "/schools/register/",
            {
                "school_name": "Gulu Progressive SS",
                "school_type": "PRIVATE",
                "moe_reg_no": "ME/22/8811",
                "district": "Gulu",
                "contact_name": "Odong Moses",
                "contact_nid": "CM85012345ABCD",
                "contact_phone": "0772445566",
                "contact_email": "head@guluprog.ac.ug",
                "consent_accepted": "on",
                "otp_code": otp_code,
            },
        )
        self.assertTrue(
            Notification.objects.filter(
                target_role="PLATFORM_ADMIN", category="KYC_SUBMITTED"
            ).exists()
        )
        self.assertTrue(any("Gulu Progressive SS" in m.subject for m in mail.outbox))

        req = SchoolOnboardingRequest.objects.get(school_name="Gulu Progressive SS")
        req.status = "APPROVED"
        req.save(update_fields=["status"])
        token = make_stage2_token(req.id)
        mail.outbox.clear()
        self.client.post(
            f"/schools/onboarding/stage2/{token}/",
            {
                "bank_name": "Stanbic Bank",
                "bank_account_name": "Gulu Progressive SS",
                "bank_account_number": "90300998877",
            },
        )
        self.assertTrue(
            Notification.objects.filter(
                target_role="PLATFORM_ADMIN", category="KYC_STAGE2"
            ).exists()
        )
        self.assertTrue(any("ops@canteenpay.ug" in m.to for m in mail.outbox))
        self.assertTrue(any("head@guluprog.ac.ug" in m.to for m in mail.outbox))

        mail.outbox.clear()
        decline_onboarding_request(req, self.superuser, review_notes="Missing EMIS stamp")
        self.assertTrue(
            any("head@guluprog.ac.ug" in m.to and "Missing EMIS stamp" in m.body for m in mail.outbox)
        )

        # 6. Multi-school isolation & per-user NotificationRead tracking
        self.client.login(username="notif_head_b", password="StrongPassword123!")
        b_unread = self.client.get("/api/notifications/unread/").json()["unread_count"]
        self.assertEqual(b_unread, 0)

        self.client.login(username="notif_bursar_a", password="StrongPassword123!")
        bursar_unread = self.client.get("/api/notifications/unread/").json()["unread_count"]
        self.assertGreaterEqual(bursar_unread, 4)  # TOPUP, REFUND, WALLET_CONTROL, PIN_LOCKOUT
        self.client.post("/notifications/mark-read/", data=json.dumps({}), content_type="application/json")
        self.assertEqual(self.client.get("/api/notifications/unread/").json()["unread_count"], 0)

        # Headteacher A STILL has unread notifications (including CASH_TOPUP)
        self.client.login(username="notif_head_a", password="StrongPassword123!")
        head_unread = self.client.get("/api/notifications/unread/").json()["unread_count"]
        self.assertGreaterEqual(head_unread, 5)
        sms_page = self.client.get("/notifications/?tab=sms")
        self.assertEqual(sms_page.status_code, 200)
        self.assertIn("TOPUP_RECEIPT", sms_page.content.decode())

    @patch("wallet.sms_service.SMSService")
    def test_school_sms_purchase_rules_and_delivery_log(self, mock_sms_cls):
        from wallet.models import SmsDeliveryLog

        mock_sms_cls.return_value.send.return_value = {
            "SMSMessageData": {"Recipients": [{"statusCode": 101, "status": "Success"}]}
        }
        self.client.login(username="notif_head_a", password="StrongPassword123!")
        self.client.post(
            "/school/settings/",
            {
                "action": "update_school",
                "daily_spend_limit": "10000",
                "low_balance_threshold": "1000",
                "sms_on_purchase": "on",
                "sms_purchase_min_amount": "3000",
            },
        )
        self.school_a.refresh_from_db()
        self.assertTrue(self.school_a.sms_on_purchase)
        self.assertEqual(self.school_a.sms_purchase_min_amount, Decimal("3000.00"))

        self.client.login(username="notif_canteen_a", password="StrongPassword123!")
        with override_settings(AT_USERNAME="sandbox", AT_API_KEY="atsk_test_key"):
            # Purchase below min threshold (UGX 1,500) -> no PURCHASE_RECEIPT SMS
            r1 = self.client.post(
                "/api/canteen/checkout/",
                data=json.dumps({
                    "student_reg_no": self.student_a.student_reg_no,
                    "amount": 1500,
                    "pin": "1234",
                }),
                content_type="application/json",
            )
            self.assertEqual(r1.status_code, 200)
            self.assertFalse(
                SmsDeliveryLog.objects.filter(
                    school=self.school_a, event_type="PURCHASE_RECEIPT"
                ).exists()
            )

            # Purchase >= 3,000 (UGX 3,500) -> sends SMS and records SENT SmsDeliveryLog
            r2 = self.client.post(
                "/api/canteen/checkout/",
                data=json.dumps({
                    "student_reg_no": self.student_a.student_reg_no,
                    "amount": 3500,
                    "pin": "1234",
                }),
                content_type="application/json",
            )
            self.assertEqual(r2.status_code, 200)
            self.assertTrue(
                SmsDeliveryLog.objects.filter(
                    school=self.school_a,
                    event_type="PURCHASE_RECEIPT",
                    status="SENT",
                ).exists()
            )

    def test_daily_digest_command_csv_preview_and_parent_full_statement(self):
        from django.core import mail

        order = CanteenOrder.objects.create(
            student=self.student_a,
            amount=Decimal("2000.00"),
            items_note="Juice",
            attendant=self.canteen_a,
        )
        CanteenRefund.objects.create(
            order=order, amount=Decimal("500.00"), reason="Partial", refunded_by=self.bursar_a
        )
        mail.outbox.clear()
        call_command("send_daily_settlement_digest")
        self.assertTrue(any("bursar@kph.ac.ug" in m.to for m in mail.outbox))
        self.assertTrue(any("ops@canteenpay.ug" in m.to for m in mail.outbox))

        # CSV Preview validates phones without creating records, then confirm creates
        self.client.login(username="notif_bursar_a", password="StrongPassword123!")
        csv_text = (
            "full_name,class_stream,parent_phone,pin\n"
            "Akello Jane,S.1 East,0772555666,\n"
            "Bad Number Kid,S.1 West,0712000111,\n"
        )
        upload = SimpleUploadedFile("preview.csv", csv_text.encode("utf-8"), content_type="text/csv")
        prev_res = self.client.post(
            "/report/import-students/",
            {"action": "preview", "csv_file": upload},
        )
        self.assertEqual(prev_res.status_code, 200)
        prev_html = prev_res.content.decode()
        self.assertIn("CSV Validation Preview", prev_html)
        self.assertIn("MTN (256772555666)", prev_html)
        self.assertIn("ERROR", prev_html)
        self.assertFalse(Student.objects.filter(full_name="Akello Jane").exists())

        # Parent statement includes Refund + Purchase
        bal_res = self.client.post(
            "/api/parent/balance/",
            data=json.dumps({"student_reg_no": self.student_a.student_reg_no, "pin": "1234"}),
            content_type="application/json",
        )
        self.assertEqual(bal_res.status_code, 200)
        kinds = [item["kind"] for item in bal_res.json()["recent_activity"]]
        self.assertIn("PURCHASE", kinds)
        self.assertIn("REFUND", kinds)

    def test_canteen_rbac_blocked_on_bursar_routes_and_settings_edit_features(self):
        from wallet.models import AuditLog, CanteenMenuItem

        # 1. CANTEEN attendant gets 403 on all bursar GET/POST routes
        self.client.login(username="notif_canteen_a", password="StrongPassword123!")
        for path in ("/report/daily/", "/report/import-students/", "/report/cards/"):
            self.assertEqual(self.client.get(path).status_code, 403, f"Expected 403 GET {path}")
            self.assertEqual(self.client.post(path, {}).status_code, 403, f"Expected 403 POST {path}")

        # 2. BURSAR gets 200 and sees Bulk Import CSV shortcut inside /report/cards/
        self.client.login(username="notif_bursar_a", password="StrongPassword123!")
        cards_res = self.client.get("/report/cards/")
        self.assertEqual(cards_res.status_code, 200)
        self.assertIn("/report/import-students/", cards_res.content.decode())

        # 3. HEADTEACHER can edit existing menu items and staff profile/password in /school/settings/
        self.client.login(username="notif_head_a", password="StrongPassword123!")
        item = CanteenMenuItem.objects.create(
            school=self.school_a, name="Mandazi", default_price=Decimal("500.00"), sort_order=1
        )
        other_item = CanteenMenuItem.objects.create(
            school=self.school_a, name="Soda", default_price=Decimal("1500.00"), sort_order=2
        )

        # Duplicate rename blocked
        dup_res = self.client.post(
            "/school/settings/",
            {
                "action": "edit_menu_item",
                "item_id": str(item.pk),
                "item_name": "soda",
                "default_price": "700",
                "sort_order": "3",
            },
            follow=True,
        )
        self.assertEqual(dup_res.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.name, "Mandazi")

        # Valid menu edit updates name, price, sort_order & logs audit
        edit_res = self.client.post(
            "/school/settings/",
            {
                "action": "edit_menu_item",
                "item_id": str(item.pk),
                "item_name": "Big Mandazi",
                "default_price": "1000",
                "sort_order": "5",
            },
        )
        self.assertEqual(edit_res.status_code, 302)
        item.refresh_from_db()
        self.assertEqual(item.name, "Big Mandazi")
        self.assertEqual(item.default_price, Decimal("1000.00"))
        self.assertEqual(item.sort_order, 5)
        self.assertTrue(AuditLog.objects.filter(action="MENU_ITEM_UPDATED", school=self.school_a).exists())

        # Staff profile & temp password reset works
        bursar_profile = self.bursar_a.staff_profile
        prof_res = self.client.post(
            "/school/settings/",
            {
                "action": "update_staff_profile",
                "profile_id": str(bursar_profile.pk),
                "first_name": "Grace",
                "last_name": "Kato",
                "email": "grace.kato@kph.ac.ug",
                "new_password": "ResetPass2026!",
            },
        )
        self.assertEqual(prof_res.status_code, 302)
        self.bursar_a.refresh_from_db()
        self.assertEqual(self.bursar_a.first_name, "Grace")
        self.assertEqual(self.bursar_a.last_name, "Kato")
        self.assertEqual(self.bursar_a.email, "grace.kato@kph.ac.ug")
        self.assertTrue(self.bursar_a.check_password("ResetPass2026!"))
        self.assertTrue(AuditLog.objects.filter(action="STAFF_PROFILE_UPDATED", school=self.school_a).exists())

    def test_role_based_login_redirect_nav_polish_and_students_csv_export(self):
        # 1. Login page links to Onboard School instead of /admin/
        login_html = self.client.get("/staff/login/").content.decode()
        self.assertIn("Onboard School", login_html)
        self.assertNotIn('href="/admin/"', login_html)

        # 2. Role-aware login redirects & password-change-done nav scoping
        for uname, expected_dest in [
            ("notif_canteen_a", "/pos/"),
            ("notif_bursar_a", "/report/daily/"),
            ("notif_head_a", "/report/daily/"),
            ("notif_super", "/platform/onboarding/"),
        ]:
            self.client.logout()
            r = self.client.post(
                "/staff/login/",
                {"username": uname, "password": "StrongPassword123!"},
            )
            self.assertRedirects(r, expected_dest, fetch_redirect_response=False)

        self.client.login(username="notif_canteen_a", password="StrongPassword123!")
        done_canteen = self.client.get("/staff/password-change/done/").content.decode()
        self.assertNotIn("Daily Report", done_canteen)

        # 3. Student directory CSV export is scoped and excludes PIN hashes
        stu_b = Student(school=self.school_b, full_name="Entebbe Hidden Kid", class_stream="S.1")
        stu_b.set_pin("1234")
        stu_b.save()

        self.client.login(username="notif_bursar_a", password="StrongPassword123!")
        csv_res = self.client.get("/report/cards/?export=csv")
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn("text/csv", csv_res["Content-Type"])
        self.assertIn("canteenpay-students-kph.csv", csv_res["Content-Disposition"])
        body = csv_res.content.decode()
        self.assertIn("CanteenPay Code,Full Name,Class / Stream", body)
        self.assertIn(self.student_a.student_reg_no, body)
        self.assertNotIn("Entebbe Hidden Kid", body)
        self.assertNotIn("pbkdf2_", body)




