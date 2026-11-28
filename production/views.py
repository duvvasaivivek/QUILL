from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from core.models import AuditEvent, record_event
from inventory.models import MovementType, StockMovement
from masters.models import BOM
from production.forms import ConsumptionForm, NewRunForm, ReversalForm, RunActualsForm, RunFilter
from production.models import ProductionRun, RunStatus
from production.services import (bom_requirements, create_production_run, estimate_run, post_production_run,
                                 posting_review_token, reverse_production_run, run_movements)

VIEW = "production.view_productionrun"
ADD = "production.add_productionrun"
CHANGE = "production.change_productionrun"
EDIT_LINES = "production.change_productionconsumption"
REVERSE = "production.add_productionreversal"


def run_query():
    return ProductionRun.objects.select_related("finished_item__base_unit", "posted_by", "reversal__created_by")


@login_required
@permission_required(VIEW, raise_exception=True)
@require_http_methods(["GET", "HEAD"])
def runs(request):
    filters = RunFilter(request.GET or None)
    records = run_query().annotate(run_date=Coalesce("posted_at", "created_at")).order_by("-pk")
    if filters.is_valid():
        data = filters.cleaned_data
        if data["search"]:
            records = records.filter(Q(reference__icontains=data["search"]) | Q(finished_item__name__icontains=data["search"])
                                     | Q(finished_item__sku__icontains=data["search"]))
        if data["product"]:
            records = records.filter(finished_item_id=data["product"].item_id)
        if data["status"] == "REVERSED":
            records = records.filter(reversal__isnull=False)
        elif data["status"]:
            records = records.filter(status=data["status"], reversal__isnull=True)
        if data["variance"]:
            records = records.filter(status=RunStatus.POSTED, has_variance_alert=data["variance"] == "flagged")
        if data["start"]:
            records = records.filter(run_date__date__gte=data["start"])
        if data["end"]:
            records = records.filter(run_date__date__lte=data["end"])
    page = Paginator(records, 25).get_page(request.GET.get("page"))
    return render(request, "production/runs.html", {"page": page, "filters": filters})


@login_required
@permission_required((VIEW, ADD), raise_exception=True)
@require_http_methods(["GET", "HEAD", "POST"])
def new_run(request):
    form = NewRunForm(request.POST if request.method == "POST" else None, label_suffix="")
    requirements = None
    if form.is_valid():
        data = form.cleaned_data
        try:
            if request.POST.get("action") == "create":
                run = create_production_run(reference=data["reference"], bom=data["bom"], planned_output=data["planned_output"], user=request.user)
                messages.success(request, "Draft created. Enter actual usage and output.")
                return redirect("production_run", run_id=run.pk)
            requirements = bom_requirements(data["bom"], data["planned_output"])
        except ValidationError as error:
            form.add_error(None, error.messages)
        except BOM.DoesNotExist:
            form.add_error("bom", "This BOM is no longer available. Choose another version.")
        except IntegrityError:
            form.add_error("reference", "This reference is already in use.")
    return render(request, "production/new_run.html", {"form": form, "requirements": requirements})


def save_actuals(run, form, consumption_forms, actor):
    if form.changed_data:
        form.save()
        changes = {field: {"from": form.initial[field], "to": form.cleaned_data[field]} for field in form.changed_data}
        record_event(actor, run, "draft_edited", reference=run.reference, changes=changes)
    for line_form in consumption_forms:
        if line_form.has_changed():
            line = line_form.save()
            record_event(actor, run, "consumption_edited", reference=run.reference, item=line.item.sku,
                         previous=line_form.initial["actual_quantity"], actual=line.actual_quantity,
                         previous_damage=line_form.initial.get("damaged_quantity"), damaged=line.damaged_quantity)


@login_required
@permission_required(VIEW, raise_exception=True)
@require_http_methods(["GET", "HEAD", "POST"])
def run_detail(request, run_id):
    data = request.POST if request.method == "POST" else None
    can_edit = request.user.has_perms((CHANGE, EDIT_LINES))
    if data is not None and not can_edit:
        raise PermissionDenied
    with transaction.atomic():
        queryset = run_query().select_for_update(of=("self",)) if data is not None else run_query()
        run = get_object_or_404(queryset, pk=run_id)
        draft = run.status == RunStatus.DRAFT
        if data is not None and not draft:
            messages.error(request, "This run is already posted.")
            return redirect("production_run", run_id=run.pk)
        lines = list(run.consumptions.select_related("item__base_unit"))
        estimate = estimate_run(run, lines) if draft else None
        editable = can_edit and draft
        form = RunActualsForm(data, instance=run, label_suffix="") if editable else None
        consumption_forms = [ConsumptionForm(data, instance=line, prefix=f"line-{line.pk}", label_suffix="") for line in lines] if editable else []
        line_forms = dict(zip((line.pk for line in lines), consumption_forms))
        if data is not None:
            form_valid = form.is_valid()
            lines_valid = all([line_form.is_valid() for line_form in consumption_forms])
            if form_valid and lines_valid:
                try:
                    with transaction.atomic():
                        save_actuals(run, form, consumption_forms, request.user)
                except ValidationError as error:
                    form.add_error(None, error.messages)
                else:
                    messages.success(request, "Draft saved.")
                    return redirect("production_run_post", run_id=run.pk)

    events = AuditEvent.objects.filter(entity=ProductionRun._meta.model_name, object_id=run.pk).select_related("actor")
    audit_query = events.order_by("-created_at", "-pk")
    audit_page = Paginator(audit_query, 25).get_page(request.GET.get("page")) if not draft else None
    reversal = getattr(run, "reversal", None)
    reversal_movements = StockMovement.objects.filter(source_reference=reversal.reference, movement_type=MovementType.ADJUSTMENT,
                                                      reverses__isnull=False).select_related("item", "unit") if reversal else ()
    return render(request, "production/run_detail.html", {
        "run": run, "draft": draft, "form": form, "lines": lines, "estimate": estimate,
        "rows": [(row, line_forms.get(row.line.pk)) for row in estimate.materials] if estimate else (),
        "can_post": draft and request.user.has_perm(CHANGE), "reversal": reversal,
        "can_reverse": not draft and not reversal and request.user.has_perm(REVERSE),
        "movements": run_movements(run) if not draft else (), "reversal_movements": reversal_movements,
        "audit_page": audit_page,
    })


@login_required
@permission_required((VIEW, CHANGE), raise_exception=True)
@require_http_methods(["GET", "HEAD", "POST"])
def post_run(request, run_id):
    run = get_object_or_404(run_query(), pk=run_id)
    if run.status != RunStatus.DRAFT:
        messages.error(request, "Production run has already been posted.")
        return redirect("production_run", run_id=run.pk)
    if request.method == "POST":
        try:
            post_production_run(run, request.user, review_token=request.POST.get("review", ""))
        except ValidationError as error:
            for problem in error.messages:
                messages.error(request, problem)
            return redirect("production_run_post", run_id=run.pk)
        messages.success(request, f"Posted {run.reference}. Stock updated.")
        return redirect("production_run", run_id=run.pk)
    estimate = estimate_run(run, list(run.consumptions.select_related("item__base_unit")))
    return render(request, "production/post_run.html", {
        "run": run, "estimate": estimate, "review_token": posting_review_token(run, estimate),
    })


@login_required
@permission_required((VIEW, REVERSE), raise_exception=True)
@require_http_methods(["GET", "HEAD", "POST"])
def reverse_run(request, run_id):
    run = get_object_or_404(run_query(), pk=run_id)
    if run.status != RunStatus.POSTED or hasattr(run, "reversal"):
        messages.error(request, "Only a posted run can be reversed, and it can be reversed once.")
        return redirect("production_run", run_id=run.pk)
    form = ReversalForm(request.POST if request.method == "POST" else None, label_suffix="")
    if form.is_valid():
        try:
            reversal = reverse_production_run(run, request.user, form.cleaned_data["reason"])
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, f"Recorded {reversal.reference}. Stock updated.")
            return redirect("production_run", run_id=run.pk)
    movements = list(run_movements(run))
    for movement in movements:
        movement.undo_quantity = -movement.quantity
        movement.undo_value = -movement.value
    return render(request, "production/reverse_run.html", {"run": run, "form": form, "movements": movements})
