from django import forms
from django.db.models import Exists, OuterRef

from masters.models import BOM, BOMLine, ItemCategory, Product
from production.models import ProductionConsumption, ProductionRun, RunStatus


class RunFilter(forms.Form):
    search = forms.CharField(label="Search", max_length=120, required=False)
    product = forms.ModelChoiceField(queryset=Product.objects.select_related("item"), empty_label="All products", required=False)
    status = forms.ChoiceField(choices=[("", "All statuses"), *RunStatus.choices, ("REVERSED", "Reversed")], required=False)
    variance = forms.ChoiceField(choices=[("", "Any variance"), ("flagged", "Over tolerance"), ("within", "Within tolerance")], required=False)
    start = forms.DateField(label="From date", widget=forms.DateInput(attrs={"type": "date"}), required=False)
    end = forms.DateField(label="Through date", widget=forms.DateInput(attrs={"type": "date"}), required=False)

    def clean(self):
        data = super().clean()
        if data.get("start") and data.get("end") and data["start"] > data["end"]:
            self.add_error("end", "The through date must be on or after the from date.")
        return data


class BOMChoice(forms.ModelChoiceField):
    def label_from_instance(self, bom):
        item = bom.product.item
        return f"{item.name} · BOM v{bom.version} · output in {item.base_unit.code}"


class NewRunForm(forms.ModelForm):
    bom = BOMChoice(label="Product and BOM version", queryset=BOM.objects.filter(
        Exists(BOMLine.objects.filter(bom_id=OuterRef("pk"))), is_active=True, product__is_active=True,
        product__item__is_active=True, expected_output_quantity__gt=0,
    ).select_related("product__item__base_unit").order_by("product__item__name", "-version"))

    class Meta:
        model = ProductionRun
        fields = ("reference", "bom", "planned_output")


class RunActualsForm(forms.ModelForm):
    class Meta:
        model = ProductionRun
        fields = ("good_output", "wastage", "allocated_overhead", "variance_tolerance_percent")
        labels = {"wastage": "Waste", "allocated_overhead": "Run overhead (INR)",
                  "variance_tolerance_percent": "Variance tolerance (%)"}


class ConsumptionForm(forms.ModelForm):
    class Meta:
        model = ProductionConsumption
        fields = ("actual_quantity", "damaged_quantity")
        labels = {"actual_quantity": "Actual used", "damaged_quantity": "Damaged packaging"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.item.category != ItemCategory.PACKAGING:
            del self.fields["damaged_quantity"]
        else:
            self.fields["damaged_quantity"].help_text = "Include damage in Actual used above. Enter the damaged amount here for tracking."


class ReversalForm(forms.Form):
    reason = forms.CharField(label="Reversal reason", max_length=250, widget=forms.Textarea(attrs={"rows": 3}))
