from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.roles import Role, provision_role_groups
from core.models import AuditEvent
from inventory.models import PurchaseReceipt, PurchaseReceiptLine, StockMovement, stock_balance
from inventory.services import post_document
from masters.models import BOM, Item, Supplier, Unit
from production.models import ProductionRun
from production.services import post_production_run, reverse_production_run


@override_settings(STORAGES={"staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}})
class ProductionAuditTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        provision_role_groups()
        users = get_user_model().objects
        cls.supervisor = users.create_user(username="floor", is_staff=True)
        cls.supervisor.groups.add(Group.objects.get(name=Role.PRODUCTION_SUPERVISOR.value))
        cls.admin_user = users.create_user(username="factory", is_staff=True)
        cls.admin_user.groups.add(Group.objects.get(name=Role.ADMIN.value))
        cls.auditor = users.create_user(username="auditor", is_staff=True)
        cls.auditor.groups.add(Group.objects.get(name=Role.AUDITOR.value))
        call_command("seed_benchmark_reports", username="factory", opening_only=True)
        cls.bom = BOM.objects.get()
        flour_line = cls.bom.lines.get(item__sku="RM-FLOUR")
        flour_line.quantity = Decimal("40000")
        flour_line.unit = Unit.objects.get(code="g")
        flour_line.save()

    def test_supervisor_creates_and_edits_bom_snapshot_in_admin(self):
        self.client.force_login(self.supervisor)
        response = self.client.post(reverse("admin:production_productionrun_add"), {
            "reference": "FLOOR-1", "bom": self.bom.pk, "planned_output": "100",
            "good_output": "94", "wastage": "6", "allocated_overhead": "200",
            "variance_tolerance_percent": "3", "_save": "Save",
            "consumptions-TOTAL_FORMS": 0, "consumptions-INITIAL_FORMS": 0,
        })
        self.assertEqual(response.status_code, 302, response.context["errors"] if response.context else "")
        run = ProductionRun.objects.get(reference="FLOOR-1")
        self.assertEqual(run.consumptions.get(item__sku="RM-FLOUR").expected_quantity, 20)
        self.assertEqual(run.consumptions.count(), 5)
        self.assertFalse(self.supervisor.has_perm("production.add_productionreversal"))

        lines = list(run.consumptions.all())
        payload = {
            "good_output": "93", "wastage": "7", "allocated_overhead": "200",
            "variance_tolerance_percent": "3", "_save": "Save",
            "consumptions-TOTAL_FORMS": len(lines), "consumptions-INITIAL_FORMS": len(lines),
        }
        for number, line in enumerate(lines):
            payload[f"consumptions-{number}-id"] = line.pk
            payload[f"consumptions-{number}-actual_quantity"] = "5.5" if line.item.sku == "RM-OIL" else str(line.actual_quantity)
        response = self.client.post(reverse("admin:production_productionrun_change", args=(run.pk,)), payload)
        self.assertEqual(response.status_code, 302, response.context["errors"] if response.context else "")
        self.assertEqual(AuditEvent.objects.get(action="draft_edited").details["changes"]["good_output"]["to"], "93")
        self.assertEqual(AuditEvent.objects.get(action="consumption_edited").details["actual"], "5.5")

        posted = post_production_run(run, self.supervisor)
        self.assertEqual(posted.yield_variance_percent, -7)
        self.assertEqual(posted.consumptions.get(item__sku="RM-OIL").variance_percent, 10)
        self.assertTrue(posted.has_variance_alert)

        self.client.force_login(self.auditor)
        self.assertEqual(self.client.get(reverse("admin:core_auditevent_changelist")).status_code, 200)
        self.assertEqual(self.client.post(reverse("admin:production_productionrun_add")).status_code, 403)

        flour = Item.objects.get(sku="RM-FLOUR")
        self.assertEqual(stock_balance(flour)[0], 80)
        reversal = reverse_production_run(posted, self.admin_user, "Batch recorded under wrong date")
        self.assertEqual(stock_balance(flour)[0], 100)
        reversed_entries = StockMovement.objects.filter(source_reference=reversal.reference).select_related("reverses")
        self.assertEqual(reversed_entries.count(), 6)
        for entry in reversed_entries:
            self.assertEqual(entry.quantity, -entry.reverses.quantity)
            self.assertEqual(entry.value, -entry.reverses.value)
        with self.assertRaises(ValidationError):
            reverse_production_run(posted, self.admin_user, "Duplicate")

    def create_workspace_draft(self):
        self.client.force_login(self.supervisor)
        url = reverse("production_run_new")
        data = {"reference": "FLOOR-WEB", "bom": self.bom.pk, "planned_output": "200"}
        preview = self.client.post(url, {**data, "action": "preview"})
        self.assertContains(preview, "40 kg")
        self.assertFalse(ProductionRun.objects.exists())
        self.assertEqual(self.client.post(url, {**data, "action": "create"}).status_code, 302)
        return ProductionRun.objects.get(reference=data["reference"])

    def record_actuals(self, run, *, damaged="6"):
        data = {"good_output": "188", "wastage": "12", "allocated_overhead": "1800", "variance_tolerance_percent": "3"}
        actuals = {"RM-OIL": "10.5", "PK-POUCH-200G": "194", "PK-CARTON-20": "9"}
        for line in run.consumptions.select_related("item"):
            data[f"line-{line.pk}-actual_quantity"] = actuals.get(line.item.sku, str(line.actual_quantity))
            if line.item.sku == "PK-POUCH-200G":
                data[f"line-{line.pk}-damaged_quantity"] = damaged
        return self.client.post(reverse("production_run", args=[run.pk]), data, follow=True)

    def buy_flour(self, reference, quantity):
        receipt = PurchaseReceipt.objects.create(reference=reference, supplier=Supplier.objects.get(code="SUPPLIER-RAW"))
        PurchaseReceiptLine.objects.create(document=receipt, item=Item.objects.get(sku="RM-FLOUR"), quantity=quantity, unit_cost=45)
        post_document(receipt, self.supervisor)

    def test_workspace_posts_benchmark_and_preserves_reversal_history(self):
        self.buy_flour("FLOUR-1", 60)
        run = self.create_workspace_draft()
        run_url = reverse("production_run", args=[run.pk])
        post_url = reverse("production_run_post", args=[run.pk])
        reverse_url = reverse("production_run_reverse", args=[run.pk])
        flour_line = self.bom.lines.get(item__sku="RM-FLOUR")
        flour_line.quantity = Decimal("45000")
        flour_line.save()
        self.bom.version = 2
        self.bom.save(update_fields=("version",))
        self.assertEqual(run.consumptions.get(item__sku="RM-FLOUR").expected_quantity, 40)
        self.assertContains(self.client.get(run_url), "Version 1")
        invalid = self.record_actuals(run, damaged="195")
        self.assertContains(invalid, "between zero and actual consumption")
        self.assertContains(invalid, 'value="195"')
        run.refresh_from_db()
        self.assertEqual(run.good_output, 0)
        review = self.record_actuals(run)
        for visible in ("-6%", "5%", "31.1436", "194", "Over tolerance"):
            self.assertContains(review, visible)
        token = review.context["review_token"]
        self.assertContains(self.client.post(post_url, {"review": token}, follow=True), "Stock updated.")
        run.refresh_from_db()
        self.assertEqual(run.cost_per_good_unit, Decimal("31.1436"))
        self.assertEqual(run.good_output, 188)
        self.assertEqual(run.consumptions.get(item__sku="RM-OIL").variance_percent, 5)
        self.assertEqual(run.consumptions.get(item__sku="PK-POUCH-200G").damaged_quantity, 6)
        self.assertEqual(run.consumptions.get(item__sku="PK-CARTON-20").actual_quantity, 9)
        self.assertEqual(StockMovement.objects.get(source_reference=run.reference, item__sku="PK-POUCH-200G").quantity, -194)
        self.assertEqual(stock_balance(run.bom.product.item)[0], 238)
        self.assertContains(self.client.post(post_url, {"review": token}, follow=True), "already been posted")
        self.assertEqual(StockMovement.objects.filter(source_reference=run.reference).count(), 6)
        self.assertContains(self.client.get(reverse("item_ledger", args=[run.bom.product.item_id])), run_url)
        self.assertEqual(self.client.post(reverse_url, {"reason": "Duplicate batch"}).status_code, 403)
        self.client.force_login(self.auditor)
        self.assertContains(self.client.get(run_url), "Run history")
        self.assertEqual(self.client.post(post_url, {"review": token}).status_code, 403)
        self.client.force_login(self.admin_user)
        preview = self.client.get(reverse_url)
        self.assertContains(preview, "Reversal stock effect")
        self.assertContains(preview, "-188")
        self.assertContains(self.client.post(reverse_url, {"reason": "Duplicate batch"}, follow=True), "Duplicate batch")
        self.assertEqual(stock_balance(run.bom.product.item)[0], 50)
        self.assertEqual(StockMovement.objects.filter(source_reference=run.reference).count(), 6)
        matches = self.client.get(reverse("production_runs"), {"status": "REVERSED", "search": "floor", "variance": "flagged"})
        self.assertContains(matches, run.reference)

    def test_changed_stock_requires_a_new_posting_review(self):
        run = self.create_workspace_draft()
        post_url = reverse("production_run_post", args=[run.pk])
        review = self.record_actuals(run)
        self.buy_flour("AFTER-REVIEW", 1)
        result = self.client.post(post_url, {"review": review.context["review_token"]}, follow=True)
        self.assertContains(result, "stock changed after review")
        self.assertFalse(StockMovement.objects.filter(source_reference=run.reference).exists())
        self.assertContains(self.client.post(post_url, {"review": result.context["review_token"]}, follow=True), "Stock updated.")
