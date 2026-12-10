from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from django.core.management.base import BaseCommand
from django.db import transaction

from core.admin_panel.models.purchase_order import PurchaseOrder


TWO_PLACES = Decimal("0.01")


class Command(BaseCommand):
    help = (
        "Recalcula IVA y Total de las órdenes de compra con proveedor RESICO ('626'). "
        "Fórmula sobre el subtotal actual: total = subtotal + 16% - 4% - 1.25%. "
        "Guarda IVA (tax_amount=16%) y Total."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--from",
            dest="from_date",
            default=None,
            help="Fecha inicial (YYYY-MM-DD) para filtrar por created_at.",
        )
        parser.add_argument(
            "--to",
            dest="to_date",
            default=None,
            help="Fecha final (YYYY-MM-DD) para filtrar por created_at.",
        )
        parser.add_argument(
            "--status",
            dest="status",
            default=None,
            help=(
                "Opcional: filtra por estado exacto de la OC (BORRADOR, PUBLICADA, ENVIADA, EN_ESPERA, APROBADA, PAGADA)."
            ),
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            dest="dry_run",
            help="Muestra los cambios que se harían sin guardar en BD.",
        )

    def handle(self, *args, **options):
        from_date: Optional[str] = options.get("from_date")
        to_date: Optional[str] = options.get("to_date")
        status: Optional[str] = options.get("status")
        dry_run: bool = options.get("dry_run", False)

        qs = PurchaseOrder.objects.select_related("supplier").filter(supplier__tax_regime="626")

        # Filtros de fecha
        if from_date:
            try:
                dt_from = datetime.strptime(from_date, "%Y-%m-%d").date()
                qs = qs.filter(created_at__date__gte=dt_from)
            except ValueError:
                self.stderr.write(self.style.ERROR(f"--from inválido: {from_date}. Formato esperado YYYY-MM-DD"))
                return
        if to_date:
            try:
                dt_to = datetime.strptime(to_date, "%Y-%m-%d").date()
                qs = qs.filter(created_at__date__lte=dt_to)
            except ValueError:
                self.stderr.write(self.style.ERROR(f"--to inválido: {to_date}. Formato esperado YYYY-MM-DD"))
                return
        if status:
            qs = qs.filter(status=status)

        total_count = qs.count()
        if total_count == 0:
            self.stdout.write(self.style.WARNING("No se encontraron órdenes RESICO (626) con los filtros dados."))
            return

        updated = 0
        examples = []

        # Hacerlo en una transacción para consistencia; si es dry-run, no se guarda nada
        ctx = transaction.atomic if not dry_run else _nullcontext
        with ctx():
            for order in qs.iterator(chunk_size=1000):
                # Recalcular base de impuestos desde relaciones: operaciones + accesorios + otros
                ops_subtotal = Decimal(order.get_operations_total() or 0)
                acc_total = Decimal(order.get_accessories_total() or 0)
                subtotal = (ops_subtotal + acc_total).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

                # IVA 16% sobre todo el subtotal; Retención 4% sobre el total de la operación con accesorios y otros (subtotal);
                # RESICO 1.25% sobre el subtotal
                iva = (subtotal * Decimal("0.16")).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                retencion = (subtotal * Decimal("0.04")).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                resico = (subtotal * Decimal("0.0125")).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                nuevo_total = (subtotal + iva - retencion - resico).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

                # Detectar si cambian valores
                old_tax = Decimal(order.tax_amount or 0).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                old_total = Decimal(order.total or 0).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

                if old_tax != iva or old_total != nuevo_total:
                    if not dry_run:
                        order.tax_amount = iva
                        order.total = nuevo_total
                        order.save(update_fields=["tax_amount", "total", "updated_at"])
                    updated += 1
                    if len(examples) < 10:
                        examples.append(
                            f"{order.folio}: ops={ops_subtotal} acc={acc_total} subtotal={subtotal} "
                            f"IVA(old->{old_tax}, new->{iva}) RET={retencion} RESICO={resico} "
                            f"TOTAL(old->{old_total}, new->{nuevo_total})"
                        )

        if dry_run:
            self.stdout.write(self.style.WARNING(
                f"Dry-run: {updated} de {total_count} órdenes tendrían cambios. No se guardó nada."
            ))
        else:
            self.stdout.write(self.style.SUCCESS(
                f"Actualizadas {updated} de {total_count} órdenes RESICO."
            ))

        if examples:
            self.stdout.write("Ejemplos de cambios:")
            for line in examples:
                self.stdout.write(f"  - {line}")


class _nullcontext:
    """Context manager vacío para usar cuando --dry-run está activo."""
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False
