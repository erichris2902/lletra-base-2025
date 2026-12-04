import os
from datetime import datetime
from typing import Optional
from decimal import Decimal, ROUND_HALF_UP

from django.core.management.base import BaseCommand
from django.conf import settings
from django.urls import reverse
from django.db.models import Prefetch

from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, PatternFill

from core.admin_panel.models.purchase_order import (
    PurchaseOrder,
    PurchaseOrderOperation,
    AccessoryType,
)

TWO_PLACES = Decimal("0.01")

class Command(BaseCommand):
    help = (
        "Genera un archivo Excel con todas las órdenes de compra cuyo proveedor "
        "tiene régimen fiscal RESICO ('626'). Incluye folio de la OC, folios de operaciones, "
        "montos y un enlace para descargar el PDF."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--output",
            dest="output",
            default=None,
            help=(
                "Ruta del archivo de salida (.xlsx). Si se omite, se guardará en ikigai2025/csv/ "
                "con un nombre basado en la fecha."
            ),
        )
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

    def handle(self, *args, **options):
        out_path: Optional[str] = options.get("output")
        from_date: Optional[str] = options.get("from_date")
        to_date: Optional[str] = options.get("to_date")
        status: Optional[str] = options.get("status")

        qs = (
            PurchaseOrder.objects
            .select_related("supplier", "driver")
            .prefetch_related(
                "accessories",
                Prefetch(
                    "operations",
                    queryset=PurchaseOrderOperation.objects.select_related("operation"),
                ),
            )
            .filter(supplier__tax_regime="626")
        )

        # Filtros de fecha
        if from_date:
            try:
                dt_from = datetime.strptime(from_date, "%Y-%m-%d")
                qs = qs.filter(created_at__date__gte=dt_from.date())
            except ValueError:
                self.stderr.write(self.style.ERROR(f"--from inválido: {from_date}. Formato esperado YYYY-MM-DD"))
                return
        if to_date:
            try:
                dt_to = datetime.strptime(to_date, "%Y-%m-%d")
                qs = qs.filter(created_at__date__lte=dt_to.date())
            except ValueError:
                self.stderr.write(self.style.ERROR(f"--to inválido: {to_date}. Formato esperado YYYY-MM-DD"))
                return

        if status:
            qs = qs.filter(status=status)

        count = qs.count()
        if count == 0:
            self.stdout.write(self.style.WARNING("No se encontraron órdenes de compra para RESICO (626) con los filtros dados."))

        # Preparar ruta por omisión
        if not out_path:
            base_dir = getattr(settings, "BASE_DIR", None)
            # Por convención del proyecto, hay una carpeta ikigai2025/csv
            default_dir = os.path.join(base_dir or os.getcwd(), "ikigai2025", "csv")
            os.makedirs(default_dir, exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            out_path = os.path.join(default_dir, f"purchase_orders_resico_{ts}.xlsx")

        wb = Workbook()
        ws = wb.active
        ws.title = "OC RESICO"

        header = [
            "Folio OC",
            "Estatus",
            "Proveedor",
            "RFC Proveedor",
            "Régimen Fiscal",
            "Driver",
            "Fecha creación",
            "Notas",
            "# Operaciones",
            "Folios de Operaciones",
            "Accesorios (detalle)",
            "Subtotal operación",
            "Subtotal accesorios",
            "Subtotal otros",
            "Subtotal",
            "IVA (16%)",
            "Retención 4% (solo operaciones)",
            "RESICO 1.25%",
            "Total",
            "URL PDF OC",
        ]

        # Estilos para encabezado
        bold = Font(bold=True)
        fill = PatternFill(start_color="FFEFEFEF", end_color="FFEFEFEF", fill_type="solid")
        center = Alignment(horizontal="center")

        ws.append(header)
        for col_idx in range(1, len(header) + 1):
            cell = ws.cell(row=1, column=col_idx)
            cell.font = bold
            cell.fill = fill
            cell.alignment = center

        base_url = getattr(settings, "WEBHOOK_BASE_URL", None) or getattr(settings, "BASE_URL", None) or ""

        for order in qs.iterator(chunk_size=1000):
            supplier = getattr(order, "supplier", None)
            supplier_name = getattr(supplier, "business_name", "") if supplier else ""
            supplier_rfc = getattr(supplier, "rfc", "") if supplier else ""
            supplier_tax = getattr(supplier, "tax_regime", "") if supplier else ""
            driver_name = getattr(order.driver, "name", "") if getattr(order, "driver", None) else ""

            # Folios de operaciones (usa helper del modelo)
            op_folios = order.get_operations_folios_csv()
            op_count = order.operations.count()

            # Calcular desgloses y totales siguiendo la lógica del PDF
            ops_subtotal = Decimal(order.get_operations_total() or 0)
            # Accesorios (prefetched): separar 'OTROS'
            accessories = list(order.accessories.all()) if hasattr(order, 'accessories') else []
            accessories_total = sum(Decimal(getattr(acc, 'subtotal', 0) or 0) for acc in accessories)
            otros_total = sum(Decimal(getattr(acc, 'subtotal', 0) or 0) for acc in accessories if getattr(acc, 'type', None) == AccessoryType.OTROS)
            acc_subtotal = accessories_total - otros_total

            subtotal = (ops_subtotal + acc_subtotal + otros_total).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            iva = (subtotal * Decimal('0.16')).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            retention = (ops_subtotal * Decimal('0.04')).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            resico_amount = (subtotal * Decimal('0.0125')).quantize(TWO_PLACES, rounding=ROUND_HALF_UP) if supplier_tax == '626' else Decimal('0.00')
            total_calc = (subtotal + iva - retention - resico_amount).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

            # URL al PDF: usar reverse con path relativo; si base_url está definido, construir absoluto
            pdf_url = ""
            try:
                rel = reverse("admin_panel:purchase_order_pdf", kwargs={"order_id": order.id})
                pdf_url = f"{base_url.rstrip('/')}{rel}" if base_url else rel
            except Exception:
                # Fallback: si hay archivo cargado, usar su URL de storage
                try:
                    if order.pdf_file:
                        pdf_url = getattr(order.pdf_file, "url", "") or str(order.pdf_file)
                except Exception:
                    pdf_url = ""

            # Construir detalle de accesorios en una sola columna
            if accessories:
                parts = []
                for acc in accessories:
                    try:
                        type_label = acc.get_type_display()
                    except Exception:
                        type_label = getattr(acc, 'type', '') or ''
                    desc = (getattr(acc, 'description', '') or '').strip()
                    qty = getattr(acc, 'quantity', 0) or 0
                    unit = getattr(acc, 'unit_price', 0) or 0
                    sub = getattr(acc, 'subtotal', 0) or 0
                    try:
                        unit_s = f"{Decimal(unit):.2f}"
                    except Exception:
                        unit_s = f"{unit}"
                    try:
                        sub_s = f"{Decimal(sub):.2f}"
                    except Exception:
                        sub_s = f"{sub}"
                    parts.append(f"{type_label} — {desc} (cant: {qty}, unit: {unit_s}, sub: {sub_s})")
                accessories_detail = " | ".join(parts)
            else:
                accessories_detail = "Sin accesorios"

            row = [
                order.folio,
                order.get_status_display(),
                supplier_name,
                supplier_rfc,
                supplier_tax,
                driver_name,
                order.created_at.strftime("%Y-%m-%d %H:%M"),
                (order.notes or "").strip(),
                op_count,
                op_folios,
                accessories_detail,
                float(ops_subtotal or 0),
                float(acc_subtotal or 0),
                float(otros_total or 0),
                float(subtotal or 0),
                float(iva or 0),
                float(retention or 0),
                float(resico_amount or 0),
                float(total_calc or 0),
                pdf_url,
            ]
            ws.append(row)

        # Auto-anchos aproximados
        for column_cells in ws.columns:
            max_length = 0
            col_letter = column_cells[0].column_letter
            for cell in column_cells:
                try:
                    val = str(cell.value) if cell.value is not None else ""
                except Exception:
                    val = ""
                if len(val) > max_length:
                    max_length = len(val)
            ws.column_dimensions[col_letter].width = min(max(10, max_length + 2), 80)

        # Congelar fila de encabezado
        ws.freeze_panes = "A2"

        # Guardar
        out_dir = os.path.dirname(out_path)
        if out_dir and not os.path.exists(out_dir):
            os.makedirs(out_dir, exist_ok=True)
        wb.save(out_path)

        self.stdout.write(
            self.style.SUCCESS(
                f"Archivo generado: {out_path} (registros: {count})"
            )
        )
