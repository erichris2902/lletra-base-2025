import json

from celery.utils.time import make_aware
from django.contrib.auth.mixins import LoginRequiredMixin
from django.shortcuts import render, get_object_or_404, redirect
from django.http import JsonResponse, HttpResponse
from django.contrib import messages
from django.db.models import Q
from django.urls import reverse
from django.views.decorators.http import require_http_methods
from django.views import View
from django.utils import timezone
from django import forms

from core.admin_panel.models.purchase_order import (
    PurchaseOrder,
    PurchaseOrderOperation,
    PurchaseOrderAccessory,
    PurchaseOrderStatus,
    AccessoryType
)
from core.operations_panel.models import Operation, Client, Driver, Supplier
from apps.telegram_bots.models import TelegramUser
from core.system.views import AdminListView


class EditOperationForm(forms.Form):
    total = forms.DecimalField(max_digits=12, decimal_places=2, label='Costo de la operación')


class EditAccessoryForm(forms.Form):
    type = forms.ChoiceField(choices=AccessoryType.choices, label='Tipo')
    description = forms.CharField(max_length=255, required=False, label='Descripción')
    quantity = forms.DecimalField(max_digits=8, decimal_places=2, label='Cantidad')
    unit_price = forms.DecimalField(max_digits=10, decimal_places=2, label='Precio unitario')


class PurchaseOrderListView(AdminListView):
    """Vista principal del listado de órdenes de compra"""
    template_name = 'admin_panel/purchase_order_management.html'
    model = PurchaseOrder

    def post(self, request):
        if request.POST.get('action') == 'searchdata':
            return self._search_data(request)
        return JsonResponse({'error': 'Acción no válida'})

    def _search_data(self, request):
        """Maneja la búsqueda para DataTables"""
        search = request.POST.get('search', '')
        start = int(request.POST.get('start', 0))
        length = int(request.POST.get('length', 10))

        queryset = PurchaseOrder.objects.select_related('supplier', 'driver').prefetch_related('operations__operation').all()

        if search:
            queryset = queryset.filter(
                Q(folio__icontains=search) |
                Q(supplier__business_name__icontains=search) |
                Q(driver__name__icontains=search) |
                Q(operations__operation__folio__icontains=search) |
                Q(operations__operation__pre_folio__icontains=search)
            ).distinct()

        total = queryset.count()
        orders = queryset[start:start + length]

        data = []
        for order in orders:
            order.calculate_totals()
            # Construir folios de servicio (operaciones relacionadas)
            op_folios = []
            for po_op in order.operations.all():
                op = po_op.operation
                fol = getattr(op, 'folio', None) or getattr(op, 'pre_folio', None) or str(op.id)
                if fol:
                    op_folios.append(fol)
            service_folio = ', '.join(op_folios) if op_folios else 'N/A'

            data.append({
                'id': order.id,
                'folio': order.folio,
                'service_folio': service_folio,
                'client': order.supplier.business_name if order.supplier else 'N/A',
                'driver': order.driver.name if order.driver else 'N/A',
                'status': order.get_status_display(),
                'total': f'${order.total:,.2f}',
                'created_at': order.created_at.strftime('%d/%m/%Y'),
            })

        return JsonResponse({
            'recordsTotal': PurchaseOrder.objects.count(),
            'recordsFiltered': total,
            'data': data
        })

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'Órdenes de Compra'
        context['datatable_keys'] = [
                'folio', 'clients', 'driver', 'status',
                'total', 'created_at'
            ]
        context['datatable_actions'] = True
        return context

def purchase_order_create(request):
    """Vista para crear nueva orden de compra"""

    if request.method == 'GET':
        clients = Supplier.objects.all()
        drivers = Driver.objects.all()

        context = {
            'title': 'Nueva Orden de Compra',
            'clients': clients,
            'drivers': drivers,
            'accessory_types': AccessoryType.choices,
        }
        return render(request, 'admin_panel/purchase_order_form.html', context)

    elif request.method == 'POST':
        try:
            data = json.loads(request.body)

            order = PurchaseOrder.objects.create(
                supplier_id=data['client_id'],
                driver_id=data.get('driver_id') or None,
                notes=data.get('notes', ''),
            )

            # Agregar operaciones
            for op_data in data.get('operations', []):
                op_id = op_data.get('id') if isinstance(op_data, dict) else op_data

                operation = get_object_or_404(Operation, id=op_id)

                # Si quieres actualizar el costo base de la operación
                if isinstance(op_data, dict) and 'cost' in op_data:
                    operation.total = op_data.get('cost') or 0
                    operation.save(update_fields=['total'])

                PurchaseOrderOperation.objects.create(
                    purchase_order=order,
                    operation=operation
                )

            # Agregar accesorios
            for acc_data in data.get('accessories', []):
                operation_id = acc_data.get('operation_id')

                operation = get_object_or_404(Operation, id=operation_id)

                PurchaseOrderAccessory.objects.create(
                    purchase_order=order,
                    operation=operation,
                    type=acc_data.get('type'),
                    description=acc_data.get('description', ''),
                    quantity=acc_data.get('quantity') or 0,
                    unit_price=acc_data.get('unit_price') or 0
                )

            # Impuestos manuales
            if hasattr(order, 'tax'):
                order.tax = data.get('tax') or 0
                order.save(update_fields=['tax'])

            order.calculate_totals()

            return JsonResponse({
                'success': True,
                'redirect': reverse('admin_panel:purchase_order_detail', args=[order.id])
            })

        except Exception as e:
            return JsonResponse({
                'success': False,
                'error': str(e)
            })


def get_operations_by_filter(request):
    """API para obtener operaciones filtradas por cliente y opcionalmente por folio"""
    supplier_id = request.GET.get('client_id')
    folio_search = request.GET.get('folio_search', '').strip()

    if not supplier_id:
        return JsonResponse({'operations': []})

    queryset = Operation.objects.filter(supplier_id=supplier_id).order_by('-folio')

    # Filtrar por folio si se proporciona
    if folio_search:
        queryset = queryset.filter(
            Q(folio__icontains=folio_search) if hasattr(Operation, 'folio')
            else Q(id__icontains=folio_search)
        )

    operations = []
    for op in queryset[:10]:  # Limitar a 50 resultados
        print(op.folio)
        print(op.total)
        operations.append({
            'id': str(op.id),
            'origin': str(op.route.initial_location) if op.route and op.route.initial_location else 'N/A',
            'destination': str(op.route.destination_location) if op.route and op.route.destination_location else 'N/A',
            'cost': float(getattr(op, 'total', 0) or 0),
            'date': op.operation_date.strftime('%d/%m/%Y') if op.operation_date else 'N/A',
            'folio': getattr(op, 'folio', f'OP-{op.id}')
        })

    return JsonResponse({'operations': operations})


def purchase_order_detail(request, order_id):
    """Vista de detalle de orden de compra y carga de archivos del proveedor"""
    order = get_object_or_404(PurchaseOrder, id=order_id)

    # Asegurar que los totales estén actualizados al cargar la vista
    try:
        order.calculate_totals()
    except Exception:
        pass

    if request.method == 'POST':
        updated_fields = []

        # Manejar carga de factura del cliente (soporte existente)
        client_invoice = request.FILES.get('invoice_file')
        if client_invoice:
            order.invoice_file = client_invoice
            updated_fields.append('Factura del cliente')

        # Manejar archivos del proveedor
        mapping = {
            'supplier_invoice_pdf': 'Factura del proveedor (PDF)',
            'supplier_invoice_xml': 'Factura del proveedor (XML)',
            'supplier_invoice_payment_pdf': 'Complemento de pago (PDF)',
            'supplier_invoice_payment_xml': 'Complemento de pago (XML)',
        }
        for field_name, label in mapping.items():
            f = request.FILES.get(field_name)
            if f:
                setattr(order, field_name, f)
                updated_fields.append(label)

        if updated_fields:
            order.save()
            messages.success(
                request,
                'Se cargaron correctamente: ' + ', '.join(updated_fields)
            )
        else:
            messages.info(request, 'No se seleccionaron archivos para subir.')

        return redirect('admin_panel:purchase_order_detail', order_id)

    context = {
        'title': f'Orden de Compra {order.folio}',
        'order': order,
        'operations': order.operations.select_related('operation').all(),
        'accessories': order.accessories.select_related('operation').all(),
        'status_choices': PurchaseOrderStatus.choices,
    }
    return render(request, 'admin_panel/purchase_order_details.html', context)


@require_http_methods(["POST"])
def purchase_order_update_status(request, order_id):
    """Actualizar el estado de una orden de compra"""
    order = get_object_or_404(PurchaseOrder, id=order_id)
    new_status = request.POST.get('status')

    if new_status in dict(PurchaseOrderStatus.choices):
        old_status = order.status
        order.status = new_status

        # Actualizar fechas según el estado
        if new_status == PurchaseOrderStatus.ENVIADA:
            order.sent_date = timezone.now()
        elif new_status == PurchaseOrderStatus.EN_ESPERA:
            order.waiting_date = timezone.now()
        elif new_status == PurchaseOrderStatus.APROBADA:
            order.approved_date = timezone.now()
        elif new_status == PurchaseOrderStatus.PAGADA:
            order.paid_date = timezone.now()

        order.save()

        messages.success(
            request,
            f'Estado actualizado de {old_status} a {order.get_status_display()}'
        )
    else:
        messages.error(request, 'Estado no válido')

    return redirect('admin_panel:purchase_order_detail', order_id)


def purchase_order_edit_operation(request, order_id, po_op_id):
    """Editar el costo total de una Operación ligada a la OC (campo Operation.total)."""
    order = get_object_or_404(PurchaseOrder, id=order_id)
    rel = get_object_or_404(PurchaseOrderOperation, id=po_op_id, purchase_order=order)
    op = rel.operation

    if request.method == 'POST':
        form = EditOperationForm(request.POST)
        if form.is_valid():
            op.total = form.cleaned_data['total']
            op.save(update_fields=['total'])
            # Recalcular totales de la OC
            order.calculate_totals()
            messages.success(request, 'Operación actualizada correctamente.')
            return redirect('admin_panel:purchase_order_detail', order_id=order.id)
    else:
        form = EditOperationForm(initial={'total': getattr(op, 'total', 0) or 0})

    context = {
        'title': f'Editar operación {getattr(op, "folio", "OP-")+str(op.id)}',
        'order': order,
        'rel': rel,
        'operation': op,
        'form': form,
    }
    return render(request, 'admin_panel/purchase_order_edit_operation.html', context)


def purchase_order_edit_accessory(request, order_id, accessory_id):
    """Editar un accesorio de la OC."""
    order = get_object_or_404(PurchaseOrder, id=order_id)
    accessory = get_object_or_404(PurchaseOrderAccessory, id=accessory_id, purchase_order=order)

    if request.method == 'POST':
        form = EditAccessoryForm(request.POST)
        if form.is_valid():
            accessory.type = form.cleaned_data['type']
            accessory.description = form.cleaned_data['description']
            accessory.quantity = form.cleaned_data['quantity']
            accessory.unit_price = form.cleaned_data['unit_price']
            accessory.save()
            # save() de Accessory ya recalcula subtotal y totales de la OC
            messages.success(request, 'Accesorio actualizado correctamente.')
            return redirect('admin_panel:purchase_order_detail', order_id=order.id)
    else:
        form = EditAccessoryForm(initial={
            'type': accessory.type,
            'description': accessory.description,
            'quantity': accessory.quantity,
            'unit_price': accessory.unit_price,
        })

    context = {
        'title': f'Editar accesorio',
        'order': order,
        'accessory': accessory,
        'form': form,
    }
    return render(request, 'admin_panel/purchase_order_edit_accessory.html', context)


def purchase_order_generate_pdf(request, order_id):
    """Genera el PDF de la OC. Prioriza usar una plantilla PDF base (core/templates/admin_panel_PlantillaOC.pdf)
    como fondo y sobreponer el contenido con ReportLab para máxima fidelidad. Si no está disponible o falla,
    hace fallback al motor xhtml2pdf existente.
    """
    from io import BytesIO
    import os
    from decimal import Decimal as _D
    from django.conf import settings
    from django.template.loader import render_to_string
    from xhtml2pdf import pisa

    # Librerías para el backend de "PDF base + overlay"
    from reportlab.pdfgen import canvas
    from reportlab.lib.units import mm
    try:
        # pypdf 4+
        from pypdf import PdfReader, PdfWriter
    except Exception:  # pragma: no cover
        PdfReader = None
        PdfWriter = None

    order = get_object_or_404(PurchaseOrder, id=order_id)

    # Asegurar totales actualizados
    try:
        order.calculate_totals()
    except Exception:
        pass

    # Recolectar datos necesarios (mismo criterio que DOCX/xhtml2pdf)
    operations_rel = order.operations.select_related('operation', 'operation__route').all()
    accessories = list(order.accessories.select_related('operation').all())

    # Mapear accesorios por operación
    acc_by_op = {}
    for acc in accessories:
        op_id = getattr(acc.operation, 'id', None)
        if op_id:
            acc_by_op.setdefault(op_id, []).append(acc)

    subtotal_operations = _D('0.00')
    subtotal_accessories = _D('0.00')

    ops_data = []
    for rel in operations_rel:
        op = rel.operation
        op_base_total = _D(getattr(op, 'total', 0) or 0)
        op_accessories = acc_by_op.get(op.id, [])
        op_acc_total = sum(_D(getattr(a, 'subtotal', 0) or 0) for a in op_accessories)
        total_op = op_base_total + op_acc_total

        subtotal_operations += op_base_total
        subtotal_accessories += op_acc_total

        ops_data.append({
            'op': op,
            'route': getattr(op, 'route', None),
            'accessories': op_accessories,
            'op_base_total': op_base_total,
            'op_acc_total': op_acc_total,
            'total_op': total_op,
        })

    subtotal = subtotal_operations + subtotal_accessories
    # IVA conforme a la regla vigente (12%)
    iva = subtotal * _D('0.12')
    # Retención 4% (nota: el renglón del PDF indica "solo operaciones", pero
    # aquí históricamente se ha aplicado sobre el subtotal total). Mantener por compatibilidad.
    retention = subtotal * _D('0.04')
    # Ajuste RESICO (-1.25%) solo si el proveedor está en régimen 626
    resico_amount = _D('0.00')
    try:
        if getattr(order.supplier, 'tax_regime', None) == '626':
            resico_amount = subtotal * _D('0.0125')
    except Exception:
        resico_amount = _D('0.00')

    total = subtotal + iva - retention - resico_amount

    # 1) Intentar backend: Plantilla PDF base + overlay
    try:
        base_pdf_path = os.path.join(settings.BASE_DIR, 'core', 'templates', 'admin_panel_PlantillaOC.pdf')
        use_overlay_backend = os.path.isfile(base_pdf_path) and PdfReader is not None and PdfWriter is not None

        if use_overlay_backend:
            # Cargar plantilla base para conocer tamaño de página
            with open(base_pdf_path, 'rb') as f:
                base_reader = PdfReader(f)
                base_pages = base_reader.pages
                # Asumimos tamaño de la primera página para todas
                media_box = base_pages[0].mediabox
                page_width = float(media_box.width)
                page_height = float(media_box.height)

            # Crear overlay dinámico con ReportLab (mismo tamaño que la base)
            overlay_buffer = BytesIO()
            c = canvas.Canvas(overlay_buffer, pagesize=(page_width, page_height))

            # Márgenes y posiciones base (en puntos). Ajustables según la plantilla.
            left = 20 * mm
            right = page_width - 20 * mm
            top = page_height - 20 * mm
            y = top
            line_h = 5.5 * mm

            # Encabezado datos clave (ajustar X/Y para tu plantilla concreta)
            c.setFont('Helvetica-Bold', 11)
            c.drawRightString(right, y, f"Orden de Compra • Folio: {order.folio}")
            y -= line_h
            c.setFont('Helvetica', 10)
            c.drawRightString(right, y, f"Fecha: {order.created_at.strftime('%d/%m/%Y')}")
            y -= (line_h * 1.2)

            # Bloque proveedor/driver/estatus
            c.setFont('Helvetica-Bold', 10)
            c.drawString(left, y, 'Proveedor:')
            c.setFont('Helvetica', 10)
            c.drawString(left + 28 * mm, y, f"{getattr(order.supplier, 'business_name', 'N/A')}")
            y -= line_h
            c.setFont('Helvetica-Bold', 10)
            c.drawString(left, y, 'Driver:')
            c.setFont('Helvetica', 10)
            c.drawString(left + 28 * mm, y, f"{getattr(order.driver, 'name', 'N/A') or 'N/A'}")
            y -= line_h
            c.setFont('Helvetica-Bold', 10)
            c.drawString(left, y, 'Estatus:')
            c.setFont('Helvetica', 10)
            c.drawString(left + 28 * mm, y, f"{order.get_status_display()}")
            y -= (line_h * 1.5)

            # Título detalle
            c.setFont('Helvetica-Bold', 11)
            c.drawString(left, y, 'Detalle de Operaciones')
            y -= (line_h * 1.2)

            # Encabezados de tabla
            headers = [
                ('Folio', 28*mm),
                ('Origen', 45*mm),
                ('Destino', 45*mm),
                ('Fecha', 20*mm),
                ('Base', 20*mm),
                ('Accs.', 20*mm),
                ('Total', 20*mm),
            ]
            c.setFont('Helvetica-Bold', 9)
            x = left
            for text, w in headers:
                c.drawString(x, y, text)
                x += w
            y -= (line_h * 0.9)
            c.setLineWidth(0.5)
            c.line(left, y, right, y)
            y -= (line_h * 0.4)

            # Filas de operaciones con paginación simple
            c.setFont('Helvetica', 9)
            def ensure_space(row_height= line_h):
                nonlocal y, c
                if y < 25*mm:  # pie de página: 25mm
                    # Resumen parcial o salto de página
                    c.showPage()
                    # Reset de coordenadas en nueva página
                    new_top = page_height - 20*mm
                    y = new_top

            for item in ops_data:
                op = item['op']
                route = item['route']
                op_folio = getattr(op, 'folio', None) or f"OP-{op.id}"
                origin = str(getattr(route, 'initial_location', '') or 'N/A')
                dest = str(getattr(route, 'destination_location', '') or 'N/A')
                date_str = op.cargo_appointment.strftime('%d/%m/%Y') if getattr(op, 'cargo_appointment', None) else 'N/A'

                ensure_space()
                x = left
                cols = [
                    (op_folio, 28*mm),
                    (origin, 45*mm),
                    (dest, 45*mm),
                    (date_str, 20*mm),
                    (f"$ {item['op_base_total']:.2f}", 20*mm),
                    (f"$ {item['op_acc_total']:.2f}", 20*mm),
                    (f"$ {item['total_op']:.2f}", 20*mm),
                ]
                for text, w in cols:
                    c.drawString(x, y, str(text))
                    x += w
                y -= (line_h * 0.9)

                # Accesorios (si deseas listarlos en detalle debajo de cada operación)
                accs = item['accessories'] or []
                for acc in accs:
                    ensure_space()
                    x = left + 10*mm
                    c.setFont('Helvetica-Oblique', 8)
                    c.drawString(x, y, f"• {acc.get_type_display()} | {acc.description} | Cant: {acc.quantity} | PU: $ {acc.unit_price or 0:.2f} | Sub: $ {acc.subtotal or 0:.2f}")
                    c.setFont('Helvetica', 9)
                    y -= (line_h * 0.8)

            # Línea y resumen financiero global al final
            ensure_space()
            c.setLineWidth(0.5)
            c.line(left, y, right, y)
            y -= (line_h * 0.8)

            c.setFont('Helvetica-Bold', 10)
            labels = [
                ('Subtotal operaciones', subtotal_operations),
                ('Subtotal accesorios', subtotal_accessories),
                ('Subtotal', subtotal),
                ('IVA (12%)', iva),
                ('Retención 4% (solo operaciones)', -retention),
            ]
            # Agregar RESICO (1.25%) si aplica
            try:
                if getattr(order.supplier, 'tax_regime', None) == '626' and resico_amount:
                    labels.append(('RESICO (1.25%)', -resico_amount))
            except Exception:
                pass
            labels.append(('Total', total))
            for name, val in labels:
                ensure_space()
                c.drawRightString(right - 40*mm, y, name + ':')
                c.drawRightString(right, y, f"$ {val:.2f}")
                y -= (line_h * 0.9)

            c.save()
            overlay_buffer.seek(0)

            overlay_reader = PdfReader(overlay_buffer)
            writer = PdfWriter()

            # Si el overlay tiene más páginas de contenido que la base, repetimos la primera página base.
            base_first_page = None
            with open(base_pdf_path, 'rb') as f2:
                base_reader2 = PdfReader(f2)
                base_first_page = base_reader2.pages[0]

            total_pages = max(len(overlay_reader.pages), len(base_pages))
            for i in range(total_pages):
                if i < len(base_pages):
                    base_page = base_pages[i]
                else:
                    base_page = base_first_page
                # Clonar la página para no mutar el buffer original (pypdf maneja internamente)
                page = base_page
                if i < len(overlay_reader.pages):
                    page.merge_page(overlay_reader.pages[i])
                writer.add_page(page)

            out = BytesIO()
            writer.write(out)
            out.seek(0)

            filename = f"orden-pago-{order.folio}.pdf"
            response = HttpResponse(out.getvalue(), content_type='application/pdf')
            response['Content-Disposition'] = f'attachment; filename="{filename}"'
            return response
    except Exception as _e:
        # Si algo falla en el backend de overlay, seguimos al fallback HTML.
        pass

    # 2) Fallback: xhtml2pdf con la plantilla HTML existente
    # Preparar contexto y renderizar HTML
    context = {
        'order': order,
        'ops_data': ops_data,
        'subtotal_operations': subtotal_operations,
        'subtotal_accessories': subtotal_accessories,
        'subtotal': subtotal,
        'iva': iva,
        'retention': retention,
        'resico_amount': resico_amount,
        'show_resico': (getattr(order.supplier, 'tax_regime', None) == '626') if getattr(order, 'supplier', None) else False,
        'total': total,
        # logo_url se resuelve dentro de la plantilla si se requiere; mantenemos el enfoque anterior si necesario.
    }

    html = render_to_string('admin_panel/purchase_order/pdf_template.html', context)

    def link_callback(uri, rel):
        # MEDIA
        if uri.startswith(settings.MEDIA_URL):
            path = os.path.join(settings.MEDIA_ROOT, uri.replace(settings.MEDIA_URL, '').replace('/', os.sep))
            if os.path.isfile(path):
                return path
        # STATIC
        if uri.startswith(settings.STATIC_URL):
            if getattr(settings, 'STATIC_ROOT', None):
                path = os.path.join(settings.STATIC_ROOT, uri.replace(settings.STATIC_URL, '').replace('/', os.sep))
                if os.path.isfile(path):
                    return path
            alt_path = os.path.join(settings.BASE_DIR, 'static', uri.replace(settings.STATIC_URL, '').replace('/', os.sep))
            if os.path.isfile(alt_path):
                return alt_path
        return uri

    result = BytesIO()
    pdf_status = pisa.CreatePDF(src=html, dest=result, encoding='utf-8', link_callback=link_callback)

    if pdf_status.err:
        return HttpResponse(html)

    filename = f"orden-pago-{order.folio}.pdf"
    response = HttpResponse(result.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response



import os
from decimal import Decimal
from django.conf import settings
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from docx import Document
from docx.shared import Pt
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

def set_table_borders(table):
    tbl = table._tbl
    tblPr = tbl.tblPr

    borders = OxmlElement('w:tblBorders')

    for border_name in [
        'top',
        'left',
        'bottom',
        'right',
        'insideH',
        'insideV'
    ]:
        border = OxmlElement(f'w:{border_name}')
        border.set(qn('w:val'), 'single')
        border.set(qn('w:sz'), '8')
        border.set(qn('w:space'), '0')
        border.set(qn('w:color'), '000000')
        borders.append(border)

    tblPr.append(borders)

def money(value):
    return f"{Decimal(value or 0):,.2f}"


def replace_all(document, replacements):
    for paragraph in document.paragraphs:
        for key, value in replacements.items():
            if key in paragraph.text:
                paragraph.text = paragraph.text.replace(key, str(value))

    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                for paragraph in cell.paragraphs:
                    for key, value in replacements.items():
                        if key in paragraph.text:
                            paragraph.text = paragraph.text.replace(key, str(value))


def insert_after(anchor_xml, block):
    element = block._element
    anchor_xml.addnext(element)
    return element

def apply_table_style(table):
    try:
        table.style = "Table Grid"
    except KeyError:
        try:
            table.style = "Tabla con cuadrícula"
        except KeyError:
            pass


def purchase_order_generate_docx(request, order_id):
    order = get_object_or_404(PurchaseOrder, id=order_id)

    template_path = os.path.join(
        settings.BASE_DIR,
        "static",
        "templates",
        "PlantillaOC.docx"
    )

    document = Document(template_path)

    operations_rel = PurchaseOrderOperation.objects.filter(
        purchase_order=order
    ).select_related("operation", "operation__route")

    accessories = PurchaseOrderAccessory.objects.filter(
        purchase_order=order
    ).select_related("operation")

    subtotal_operations = Decimal("0")
    subtotal_accessories = Decimal("0")

    for rel in operations_rel:
        subtotal_operations += Decimal(getattr(rel.operation, "total", 0) or 0)

    for acc in accessories:
        subtotal_accessories += Decimal(acc.subtotal or 0)

    subtotal = subtotal_operations + subtotal_accessories
    iva = subtotal * Decimal("0.16")
    retention = subtotal * Decimal("0.04")
    total = subtotal + iva - retention

    replacements = {
        "<FOLIO>": order.folio,
        "<FECHA_EXP>": order.created_at.strftime("%d/%m/%Y"),
        "<NOMBRE_CLIENTE>": str(order.supplier),
        "<CLIENTE_ID>": str(order.supplier_id),
        "<DRIVER>": str(order.driver) if order.driver else "N/A",
        "<ESTATUS>": getattr(order, "status", "N/A"),
        "<NOTAS>": order.notes or "Sin notas",
        "<SUBTOTAL_OPERACIONES>": money(subtotal_operations),
        "<SUBTOTAL_ACCESORIOS>": money(subtotal_accessories),
        "<SUBTOTAL>": money(subtotal),
        "<IVA_16>": money(iva),
        "<RETENCION_4>": money(retention),
        "<IMPUESTOS>": money(iva),
        "<TOTAL>": money(total),
    }

    replace_all(document, replacements)

    marker_paragraph = None
    for paragraph in document.paragraphs:
        if "<DETALLE_OPERACIONES>" in paragraph.text:
            marker_paragraph = paragraph
            paragraph.text = ""
            break

    anchor = marker_paragraph._p

    for index, rel in enumerate(operations_rel, start=1):
        op = rel.operation
        route = getattr(op, "route", None)

        op_accessories = accessories.filter(operation=op)
        op_base_total = Decimal(getattr(op, "total", 0) or 0)
        op_accessories_total = sum(
            Decimal(acc.subtotal or 0)
            for acc in op_accessories
        )
        op_total = op_base_total + op_accessories_total

        title = document.add_paragraph()
        title_run = title.add_run(
            f"Folio: {getattr(op, 'folio', f'OP-{op.id}')}"
        )
        title_run.bold = True
        title_run.font.size = Pt(11)
        anchor = insert_after(anchor, title)

        info_table = document.add_table(rows=4, cols=2)
        set_table_borders(info_table)

        info_rows = [
            ("Origen", str(route.initial_location) if route and route.initial_location else "N/A"),
            ("Destino", str(route.destination_location) if route and route.destination_location else "N/A"),
            ("Fecha", op.cargo_appointment.strftime("%d/%m/%Y") if getattr(op, "cargo_appointment", None) else "N/A"),
            ("Costo base", f"${money(op_base_total)}"),
        ]

        for row, (label, value) in zip(info_table.rows, info_rows):
            row.cells[0].text = label
            row.cells[1].text = value

        anchor = insert_after(anchor, info_table)

        acc_title = document.add_paragraph()
        acc_title.add_run("Accesorios").bold = True
        anchor = insert_after(anchor, acc_title)

        acc_table = document.add_table(rows=1, cols=5)
        set_table_borders(acc_table)

        headers = ["Tipo", "Descripcion", "Cantidad", "Costo", "Subtotal"]
        for cell, header in zip(acc_table.rows[0].cells, headers):
            cell.text = header

        if op_accessories.exists():
            for acc in op_accessories:
                row = acc_table.add_row().cells
                row[0].text = acc.type
                row[1].text = acc.description
                row[2].text = str(acc.quantity)
                row[3].text = f"${money(acc.unit_price)}"
                row[4].text = f"${money(acc.subtotal)}"
        else:
            row = acc_table.add_row().cells
            row[0].text = "Sin accesorios"
            row[1].text = ""
            row[2].text = ""
            row[3].text = ""
            row[4].text = "$0.00"

        anchor = insert_after(anchor, acc_table)

        total_table = document.add_table(rows=3, cols=2)
        set_table_borders(total_table)

        totals = [
            ("Subtotal operacion", f"${money(op_base_total)}"),
            ("Subtotal accesorios", f"${money(op_accessories_total)}"),
            ("Total operacion", f"${money(op_total)}"),
        ]

        for row, (label, value) in zip(total_table.rows, totals):
            row.cells[0].text = label
            row.cells[1].text = value

        anchor = insert_after(anchor, total_table)

        spacer = document.add_paragraph("")
        anchor = insert_after(anchor, spacer)

        for row in acc_table.rows:
            for cell in row.cells:
                for paragraph in cell.paragraphs:
                    paragraph.paragraph_format.space_after = Pt(0)
                    paragraph.paragraph_format.space_before = Pt(0)

        for cell in acc_table.rows[0].cells:
            for paragraph in cell.paragraphs:
                for run in paragraph.runs:
                    run.bold = True

    filename = f"orden-pago-{order.folio}.docx"
    output_path = os.path.join(settings.BASE_DIR, "static", filename)
    document.save(output_path)

    with open(output_path, "rb") as doc_file:
        response = HttpResponse(
            doc_file.read(),
            content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        )
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response