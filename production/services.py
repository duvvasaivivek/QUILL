from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP, localcontext
from hashlib import sha256

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from core.models import record_event
from inventory.models import MovementType, StockMovement
from inventory.services import lock_items, reverse_movements
from masters.models import ItemCategory
from production.models import ProductionConsumption, ProductionReversal, ProductionRun, RunStatus

QTY = Decimal("0.001")
MONEY = Decimal("0.0001")
ZERO = Decimal("0")


def money(amount):
    with localcontext() as context:
        context.prec = 60
        return amount.quantize(MONEY, rounding=ROUND_HALF_UP)


def variance(actual, expected):
    return ((actual - expected) / expected * 100).quantize(QTY) if expected else None


@dataclass
class MaterialEstimate:
    line: ProductionConsumption
    available: Decimal
    unit_cost: Decimal
    issue_value: Decimal
    variance: Decimal | None
    over_tolerance: bool
    shortage: bool


@dataclass
class RunEstimate:
    materials: list[MaterialEstimate]
    material_cost: Decimal
    total_cost: Decimal
    unit_cost: Decimal | None
    yield_variance: Decimal | None
    over_tolerance: bool
    problems: list[str]


def estimate_run(run, lines):
    balances = {
        row["item_id"]: (row["quantity"], row["value"])
        for row in StockMovement.objects.filter(item_id__in=[line.item_id for line in lines]).order_by().values("item_id").annotate(
            quantity=Sum("quantity"), value=Sum("value"),
        )
    }
    materials, problems = [], []
    total_material = ZERO
    if run.good_output <= 0:
        problems.append("Enter a positive good output before posting.")
    if not lines:
        problems.append("The production run has no snapshotted BOM lines.")
    for line in lines:
        quantity, value = balances.get(line.item_id, (ZERO, ZERO))
        cost = value / quantity if quantity else ZERO
        change = variance(line.actual_quantity, line.expected_quantity)
        raw_value = line.actual_quantity * cost
        total_material += raw_value
        row = MaterialEstimate(line, quantity, money(cost), money(raw_value), change,
                               change is not None and abs(change) > run.variance_tolerance_percent,
                               quantity < line.actual_quantity)
        materials.append(row)
        if row.shortage:
            problems.append(f"Insufficient stock for {line.item.sku}: {quantity} available, {line.actual_quantity} required.")
        elif cost < 0 or row.issue_value > (value if quantity else ZERO):
            problems.append(f"Insufficient stock value for {line.item.sku}.")
    yield_change = variance(run.good_output, run.planned_output)
    total = money(total_material + run.allocated_overhead)
    return RunEstimate(materials, money(total_material), total, money(total / run.good_output) if run.good_output else None,
                       yield_change, (yield_change is not None and abs(yield_change) > run.variance_tolerance_percent)
                       or any(row.over_tolerance for row in materials), problems)


def posting_review_token(run, estimate):
    rows = sorted(estimate.materials, key=lambda row: row.line.pk)
    snapshot = (
        run.pk, run.good_output, run.wastage, run.allocated_overhead, run.variance_tolerance_percent,
        estimate.total_cost, estimate.unit_cost,
        [(row.line.pk, row.line.actual_quantity, row.line.damaged_quantity, row.available, row.unit_cost, row.issue_value) for row in rows],
    )
    return sha256(repr(snapshot).encode()).hexdigest()


def bom_requirements(bom, planned_output):
    if not (bom.is_active and bom.product.is_active and bom.product.item.is_active) or bom.expected_output_quantity <= 0:
        raise ValidationError("Choose an active product and BOM with a positive expected output.")
    ratio = planned_output / bom.expected_output_quantity
    requirements = []
    for line in bom.lines.select_related("item__base_unit", "unit"):
        if not line.item.base_unit.conversion_to_base:
            raise ValidationError(f"The base unit for {line.item.sku} has an invalid conversion.")
        with localcontext() as context:
            context.prec = 60
            expected = (line.quantity * line.unit.conversion_to_base * ratio / line.item.base_unit.conversion_to_base).quantize(QTY, rounding=ROUND_HALF_UP)
        try:
            ProductionConsumption._meta.get_field("expected_quantity").run_validators(expected)
        except ValidationError as error:
            raise ValidationError(f"The expected quantity for {line.item.sku} exceeds the supported limit.") from error
        requirements.append((line.item, expected))
    if not requirements:
        raise ValidationError("Choose a BOM with material lines.")
    return requirements


@transaction.atomic
def create_production_run(*, reference, bom, planned_output, user, allocated_overhead=Decimal("0")):
    """Create a run with a base-unit snapshot of its current BOM."""
    bom = type(bom).objects.select_for_update(of=("self",)).select_related("product__item").get(pk=bom.pk)
    planned_output = Decimal(planned_output)
    if planned_output <= 0:
        raise ValidationError("Planned output must be positive.")
    run = ProductionRun.objects.create(
        reference=reference, bom=bom, planned_output=planned_output,
        allocated_overhead=allocated_overhead,
    )
    snapshot_consumption(run, user)
    return run


def snapshot_consumption(run, user):
    for item, expected in bom_requirements(run.bom, run.planned_output):
        ProductionConsumption.objects.create(
            run=run, item=item, expected_quantity=expected,
            actual_quantity=expected,
        )
    record_event(user, run, "draft_created", reference=run.reference, planned_output=run.planned_output,
                 bom_id=run.bom_id, bom_version=run.bom_version)


@transaction.atomic
def post_production_run(run, user, *, review_token=None):
    run = ProductionRun.objects.select_for_update(of=("self",)).select_related("finished_item").get(pk=run.pk)
    if run.status != RunStatus.DRAFT:
        raise ValidationError("Production run has already been posted.")
    if run.good_output <= 0:
        raise ValidationError("Good output must be positive before posting.")
    lines = list(run.consumptions.select_related("item__base_unit"))
    if not lines:
        raise ValidationError("The production run has no snapshotted BOM lines.")
    lock_items([line.item_id for line in lines] + [run.finished_item_id])
    estimate = estimate_run(run, lines)
    if estimate.problems:
        raise ValidationError(estimate.problems)
    if review_token is not None and review_token != posting_review_token(run, estimate):
        raise ValidationError("The draft or stock changed after review. Check the updated quantities and costs before posting.")
    movements = []
    for row in estimate.materials:
        line = row.line
        line.unit_cost = row.unit_cost
        line.variance_percent = row.variance
        line.save(update_fields=("unit_cost", "variance_percent"))
        if not line.actual_quantity:
            continue
        movements.append(StockMovement(
            item=line.item, item_category=line.item.category, quantity=-line.actual_quantity,
            unit=line.item.base_unit, movement_type=MovementType.PRODUCTION_ISSUE,
            source_reference=run.reference, unit_cost=line.unit_cost,
            value=-row.issue_value, created_by=user,
        ))

    output_item = run.finished_item
    movements.append(StockMovement(
        item=output_item, item_category=ItemCategory.FINISHED_GOOD, quantity=run.good_output,
        unit=output_item.base_unit, movement_type=MovementType.PRODUCTION_OUTPUT,
        source_reference=run.reference, unit_cost=estimate.unit_cost,
        value=money(estimate.unit_cost * run.good_output), created_by=user,
    ))
    for movement in movements:
        movement.clean_fields(exclude=("item", "unit", "created_by", "reverses", "receipt_line", "opening_line"))
        movement.save()
    run.status = RunStatus.POSTED
    run.posted_at = timezone.now()
    run.posted_by = user
    run.material_cost = estimate.material_cost
    run.total_cost = estimate.total_cost
    run.cost_per_good_unit = estimate.unit_cost
    run.yield_variance_percent = estimate.yield_variance
    run.has_variance_alert = estimate.over_tolerance
    run.save(update_fields=("status", "posted_at", "posted_by", "material_cost", "total_cost", "cost_per_good_unit", "yield_variance_percent", "has_variance_alert"))
    record_event(user, run, "posted", reference=run.reference, good_output=run.good_output, total_cost=run.total_cost)
    return run


@transaction.atomic
def reverse_production_run(run, user, reason):
    run = ProductionRun.objects.select_for_update().get(pk=run.pk)
    reason = reason.strip()
    if not reason or len(reason) > 250:
        raise ValidationError("Enter a reversal reason of 1 to 250 characters.")
    if run.status != RunStatus.POSTED or hasattr(run, "reversal"):
        raise ValidationError("Only posted runs that have not been reversed can be reversed.")
    movements = list(run_movements(run))
    if not any(movement.movement_type == MovementType.PRODUCTION_OUTPUT for movement in movements):
        raise ValidationError("The run has no finished goods movement to reverse.")
    reversal = ProductionReversal.objects.create(
        run=run, reference=f"PROD-REV/{run.pk}", reason=reason, created_by=user,
    )
    reverse_movements(movements, reference=reversal.reference, movement_type=MovementType.ADJUSTMENT, user=user,
                      require_balanced_zero=True)
    record_event(user, run, "reversed", reference=run.reference, reversal=reversal.reference, reason=reason)
    return reversal


def run_movements(run):
    return StockMovement.objects.filter(source_reference=run.reference, movement_type__in=(
        MovementType.PRODUCTION_ISSUE, MovementType.PRODUCTION_OUTPUT,
    )).select_related("item", "unit")
