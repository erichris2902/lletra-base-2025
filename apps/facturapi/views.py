import json
import re
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation

from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import Q
from django.shortcuts import render, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse

from django.utils.safestring import mark_safe

from core.operations_panel.models import Client, Operation
from core.system.views import AdminListView, AdminTemplateView, PopupView
from . import services
from .choices import PAYMENT_METHOD_CHOICES, CFDIRelationType
from .forms import FacturapiTaxForm, FacturapiInvocieForm, SelectItemForm, FacturapiProductForm, \
    FacturapiInvoicePaymentForm, FacturapiCancelInvoiceForm, FacturapiInvoiceConglomerado3BPaymentForm
from .models import FacturapiInvoice, FacturapiTax, FacturapiInvoicePayment
from .models import FacturapiProduct, FacturapiInvoiceItem

PRODUCT_KEY_RE = re.compile(r'^products\[(\d+)\]\[(\w+)\]$')
PAYMENT_KEY_RE = re.compile(r'^payments\[(\d+)\]\[(\w+)\]$')


def _to_decimal(val, q='0.00'):
    """Convierte a Decimal de forma segura."""
    try:
        return Decimal(str(val)).quantize(Decimal(q), rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        return Decimal('0.00').quantize(Decimal(q), rounding=ROUND_HALF_UP)

def extract_payments_from_post(post):
    grouped = defaultdict(dict)

    # Usamos .lists() para conservar arrays (p.ej. tax_ids con múltiples valores)
    for key, values in post.lists():
        m = PAYMENT_KEY_RE.match(key)
        if not m:
            continue
        idx, field = m.groups()
        idx = int(idx)

        if field == 'tax_ids':
            # Mantén orden y elimina duplicados/vacíos
            seen, arr = set(), []
            for v in values:
                if v and v not in seen:
                    seen.add(v)
                    arr.append(v)
            grouped[idx][field] = arr
        else:
            grouped[idx][field] = values[-1] if values else None

    # Normaliza y ordena por índice
    payments = []
    for idx in sorted(grouped.keys()):
        d = grouped[idx]

        uuid_val = (d.get('uuid') or '').strip()
        if not uuid_val:
            raise Exception(f"No hay Folio fiscal en alguno de los pagos (índice {idx}).")

        # Numéricos seguros
        amount = _to_decimal(d.get('amount', '0.00'), '0.00')
        last_balance = _to_decimal(d.get('previous_balance', '0.00'), '0.00')
        try:
            installment = int(d.get('number') or 1)
        except (TypeError, ValueError):
            installment = 1

        payments.append({
            'uuid': uuid_val.upper(),
            'amount': amount,
            'installment': installment,
            'last_balance': last_balance,
            'tax_ids': d.get('tax_ids', []),
        })

    return payments

def extract_products_from_post(post):
    """
    post: request.POST (QueryDict)
    Devuelve una lista ordenada por índice: [{'id':..., 'product':..., 'description':..., 'price':..., 'quantity':..., 'discount':..., 'tax':..., 'total':...}, ...]
    """
    grouped = defaultdict(dict)

    # Agrupa por índice: products[<idx>][<field>]
    for key, value in post.items():
        m = PRODUCT_KEY_RE.match(key)
        if not m:
            continue
        idx, field = m.groups()
        grouped[int(idx)][field] = value

    # Normaliza y ordena por índice
    items = []
    for idx in sorted(grouped.keys()):
        d = grouped[idx]
        # Saltar si no hay id de producto
        if not d.get('id'):
            continue

        # Normaliza numéricos
        d['price'] = _to_decimal(d.get('price', '0.00'), '0.00')
        d['quantity'] = _to_decimal(d.get('quantity', '0'), '0.00')
        d['discount'] = _to_decimal(d.get('discount', '0.00'), '0.00')
        d['tax'] = _to_decimal(d.get('tax', '0.0000'), '0.0000')

        # Recalcula total en servidor (no confíes en el que viene del cliente)
        base = d['price'] * d['quantity'] - d['discount']
        if base < 0:
            base = Decimal('0.00')
        total = (base + (base * d['tax'])).quantize(Decimal('0.00'), rounding=ROUND_HALF_UP)
        d['total'] = total

        items.append(d)

    return items


# Invoice Download Views
@login_required
def download_invoice_pdf(request, invoice_id):
    invoice = get_object_or_404(FacturapiInvoice, id=invoice_id)
    try:
        pdf_content = services.download_invoice_pdf(invoice.facturapi_id)
        response = HttpResponse(pdf_content, content_type='application/pdf')

        operations = Operation.objects.filter(shipment_invoice=invoice)
        if operations.exists():
            file_name = f"{operations.first().folio}-{invoice.series}{invoice.folio_number}.pdf"
        else:
            file_name = f"{invoice.series}-{invoice.folio_number}.pdf"

        response['Content-Disposition'] = f'attachment; filename="{file_name}"'
        return response
    except Exception as e:
        print(f"Error downloading invoice PDF: {str(e)}")
        return render(request, 'facturapi/error.html', {
            'error_message': f"Error downloading invoice PDF: {str(e)}"
        })

@login_required
def download_invoice_acuse(request, invoice_id):
    invoice = get_object_or_404(FacturapiInvoice, id=invoice_id)
    try:
        pdf_content = services.download_invoice_cancellation_pdf(invoice.facturapi_id)
        response = HttpResponse(pdf_content, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{invoice.series}-{invoice.folio_number} - ACUSE CANCELACION.pdf"'
        return response
    except Exception as e:
        print(f"Error downloading invoice PDF: {str(e)}")
        return render(request, 'facturapi/error.html', {
            'error_message': f"Error downloading invoice PDF: {str(e)}"
        })


@login_required
def download_invoice_xml(request, invoice_id):
    invoice = get_object_or_404(FacturapiInvoice, id=invoice_id)
    try:
        xml_content, filename = services.download_invoice_xml(invoice.facturapi_id)
        response = HttpResponse(xml_content, content_type='application/xml')

        operations = Operation.objects.filter(shipment_invoice=invoice)
        if operations.exists():
            file_name = f"{operations.first().folio}-{invoice.series}{invoice.folio_number}.xml"
        else:
            file_name = f"{invoice.series}-{invoice.folio_number}.xml"

        response['Content-Disposition'] = f'attachment; filename="{file_name}"'
        return response
    except Exception as e:
        print(f"Error downloading invoice XML: {str(e)}")
        return render(request, 'facturapi/error.html', {
            'error_message': f"Error downloading invoice XML: {str(e)}"
        })


@login_required
def download_invoice_zip(request, invoice_id):
    invoice = get_object_or_404(FacturapiInvoice, id=invoice_id)
    try:
        zip_content = services.download_invoice_zip(invoice.facturapi_id)
        response = HttpResponse(zip_content, content_type='application/zip')

        operations = Operation.objects.filter(shipment_invoice=invoice)
        if operations.exists():
            file_name = f"{operations.first().folio}-{invoice.series}{invoice.folio_number}.zip"
        else:
            file_name = f"{invoice.series}-{invoice.folio_number}.zip"

        response['Content-Disposition'] = f'attachment; filename="{file_name}"'
        return response
    except Exception as e:
        print(f"Error downloading invoice ZIP: {str(e)}")
        return render(request, 'facturapi/error.html', {
            'error_message': f"Error downloading invoice ZIP: {str(e)}"
        })


class InvoiceFormView(AdminTemplateView):
    template_name = 'facturapi/invoice_form.html'

    form_action = "GenerateInvoice"
    form_type = "vertical"
    title = "Facturacion MX"
    section = "Facturacion MX"
    category = "Facturacion MX"

    catalogs = [
        {
            'id': 'id_product_key',
            'service': 'ProductAndServiceCatalog',
            'placeholder': '',
        },
    ]

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        data = {}
        print(request.POST)
        try:
            action = request.POST.get('action', '').lower()
            handler = getattr(self, f'handle_{action}', None)
            if callable(handler):
                result = handler(request, data)
                # Si el handler devuelve una respuesta HTTP (por ejemplo, un PDF), la devolvemos tal cual
                if isinstance(result, HttpResponse):
                    return result
                if result is not None:
                    data = result
            else:
                data['error'] = f'Acción "{action}" no reconocida'

        except Exception as e:
            print(e)
            data['error'] = str(e)
        return JsonResponse(data, safe=False)

    @transaction.atomic
    def handle_generateinvoice(self, request, data, operation=None):
        form = FacturapiInvocieForm(request.POST, request.FILES)
        if not form.is_valid():
            print(form.errors)
            raise Exception("Los datos ingresados no son validos")
        invoice = FacturapiInvoice()
        invoice.customer = Client.objects.get(pk=request.POST['customer'])
        invoice.payment_form = request.POST['payment_form']
        invoice.payment_method = request.POST['payment_method']
        invoice.type = request.POST['type']
        invoice.use = request.POST['use']
        invoice.currency = request.POST['currency']
        invoice.pdf_custom_section = request.POST['pdf_custom_section']
        invoice.relation_type = request.POST['relation_type']
        raw_value = request.POST.get("related_uuids", "")
        #related_uuids = [u.strip() for u in raw_value.split(",") if u.strip()]
        if raw_value:
            related_uuids = [uuid.strip() for uuid in raw_value.split(",") if uuid.strip()]
        else:
            related_uuids = None
        invoice.related_uuids = related_uuids or None
        invoice.save()

        products = extract_products_from_post(request.POST)
        for p in products:
            try:
                product_obj = FacturapiProduct.objects.get(pk=p['id'])
            except FacturapiProduct.DoesNotExist:
                # Puedes decidir: saltar, o lanzar una excepción
                continue

            invoice_item = FacturapiInvoiceItem(
                invoice=invoice,
                product=product_obj,
                description=p.get('description', ''),
                quantity=p['quantity'],  # Decimal
                discount=p['discount'],  # Decimal
                unit_price=p['price'],  # Decimal
            )
            subtotal = (p['price'] * p['quantity']).quantize(Decimal('0.00'))
            invoice_item.subtotal = subtotal
            invoice_item.save()
        payments = extract_payments_from_post(request.POST)
        for p in payments:
            payment_item = FacturapiInvoicePayment(
                invoice=invoice,
                uuid=p.get('uuid', ''),
                amount=p['amount'],  # Decimal
                installment=p['installment'],  # Int
                last_balance=p['last_balance'],  # Decimal
                payment_day=request.POST["payment_day"],  # Date
            )
            payment_item.save()
            if p['tax_ids']:
                payment_item.taxes.set(FacturapiTax.objects.filter(pk__in=p['tax_ids']))
            payment_item.save()
        invoice.idempotency_key = invoice.pk
        invoice.status = "pending"
        invoice.is_ready_to_stamp = True
        invoice.save()

        invoice.bill()

        if operation:
            operation.invoices.add(invoice)
            operation.save()

    def handle_previewinvoice(self, request, data):
        """
        Genera una vista previa en PDF (sin timbrar) para facturas de tipo I/E, abriendo en nueva pestaña.
        No persiste nada ni altera flujos actuales.
        """
        # Validación mínima
        inv_type = request.POST.get('type')
        if inv_type not in ('I', 'E'):
            raise Exception('La vista previa por ahora solo está disponible para facturas de Ingreso (I) o Egreso (E).')
        customer_id = request.POST.get('customer')
        if not customer_id:
            raise Exception('Debe seleccionar un cliente para generar la vista previa.')

        customer = get_object_or_404(Client, pk=customer_id)

        # Construcción del payload similar a bill_type_i/e
        payload = {
            "type": inv_type,
            "customer": {
                "legal_name": customer.business_name,
                "email": (customer.email or '').split(',')[0],
                "tax_id": customer.rfc,
                "tax_system": customer.tax_regime,
                "address": {"zip": getattr(getattr(customer, 'address', None), 'zip_code', '')},
            },
            # Mantener el mapeo histórico usado en bill_type_i/e
            "payment_form": request.POST.get('payment_method'),
            "payment_method": request.POST.get('payment_form'),
            "use": request.POST.get('use'),
            "currency": request.POST.get('currency', 'MXN'),
            "items": [],
            "pdf_custom_section": request.POST.get('pdf_custom_section', ''),
        }

        # CFDI Relation (opcional)
        relation_type = request.POST.get('relation_type')
        raw_value = request.POST.get('related_uuids', '')
        if relation_type and raw_value:
            related_uuids = [u.strip() for u in raw_value.split(',') if u.strip()]
            if related_uuids:
                payload["related_documents"] = [{
                    "documents": related_uuids,
                    "relationship": relation_type,
                }]

        # Items desde el POST (sin tocar BD de factura)
        items = extract_products_from_post(request.POST)
        if not items:
            raise Exception('Debe agregar al menos un concepto para la vista previa.')

        for it in items:
            # it: {'id','description','price','quantity','discount','tax','total'}
            try:
                product_obj = FacturapiProduct.objects.get(pk=it['id'])
            except FacturapiProduct.DoesNotExist:
                raise Exception(f"Producto con id {it['id']} no encontrado.")

            item_data = {
                "quantity": float(it['quantity']),
                "discount": str(it['discount']),
                "product": {
                    "description": it.get('description') or product_obj.description,
                    "product_key": product_obj.product_key,
                    "price": float(it['price']),
                    "sku": product_obj.sku,
                    "unit_key": product_obj.unit_key,
                    "tax_included": False,
                }
            }

            taxes = []
            for tax in product_obj.taxes.all():
                taxes.append({
                    'type': tax.type,
                    'factor': tax.factor,
                    'withholding': tax.withholding,
                    'rate': float(tax.rate),
                })
            if taxes:
                item_data['product']['taxes'] = taxes

            payload['items'].append(item_data)

        # Llamada a Facturapi preview y regreso de PDF inline
        try:
            content, filename = services.preview_invoice_pdf(payload)
        except Exception as e:
            # Bubble up readable error
            raise

        response = HttpResponse(content, content_type='application/pdf')
        response['Content-Disposition'] = f'inline; filename="{filename}"'
        return response


    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        print("b")
        context['pages'] = []

        context["form_action"] = self.form_action
        context["form_invoice"] = FacturapiInvocieForm()
        context["form_product"] = SelectItemForm()
        context["payment_form"] = FacturapiInvoicePaymentForm()
        context["tax_form"] = FacturapiProductForm()
        context['add_form_layout'] = getattr(FacturapiInvocieForm, 'layout', []),

        taxes = list(FacturapiTax.objects.values('id', 'name', 'type', 'rate', 'factor', 'withholding'))
        context['taxes_json'] = mark_safe(json.dumps(taxes, cls=DjangoJSONEncoder))

        #ppds = list(FacturapiInvoice.objects.filter(payment_form="PPD"))
        #context['ppds_json'] = mark_safe(json.dumps(ppds, cls=DjangoJSONEncoder))

        context.update({
            'title': self.title,
            'category': self.category,
            'section': self.section,
            'form_type': self.form_type,
            'add_form_layout': getattr(context["form_invoice"], 'layout', []),
            'add_form_fields': {name: context["form_invoice"][name] for name in context["form_invoice"].fields},
        })

        return context


class TaxListView(AdminListView):
    model = FacturapiTax
    form = FacturapiTaxForm
    template_name = 'base/elements/views/datatable_list.html'
    datatable_headers = ["Nombre"]
    datatable_keys = ["name"]
    datatable_actions = True
    title = model._meta.verbose_name_plural.title()
    form_path = 'base/elements/forms/form.html'
    section = 'Impuestos'
    category = 'Facturacion MX'


class ProductListView(AdminListView):
    model = FacturapiProduct
    form = FacturapiProductForm
    template_name = 'base/elements/views/datatable_list.html'
    datatable_headers = ["Nombre"]
    datatable_keys = ["name"]
    datatable_actions = True
    title = model._meta.verbose_name_plural.title()
    form_path = 'base/elements/forms/form.html'
    section = 'Productos'
    category = 'Facturacion MX'
    catalogs = [
        {
            'id': 'id_product_key',
            'service': 'ProductAndServiceCatalog',
            'placeholder': '',
        },
        {
            'id': 'id_unit_key',
            'service': 'UnitSat',
            'placeholder': '',
        },
    ]


class InvoiceListView(AdminListView):
    model = FacturapiInvoice
    template_name = 'base/elements/views/datatable_list.html'
    datatable_headers = ["Fecha", "Folio", "Status", "Cancelacion", "Folio fiscal", "Receptor", "Total", "Tipo"]
    datatable_keys = ["stamp_date", "folio_number", "status", "cancellation_status", "uuid", "customer", "total", "type"]
    datatable_actions = True
    title = model._meta.verbose_name_plural.title()
    section = 'Facturas Vigentes'
    category = 'Facturacion MX'
    action_headers = False
    search_fields = ['type', 'use', 'uuid', 'folio_number', 'customer']

    static_path = 'facturapi/invoice/base.html'

    def handle_searchdata(self, request, data):
        # DataTables manda esto
        draw = int(request.POST.get("draw", 1))
        start = int(request.POST.get("start", 0))
        length = int(request.POST.get("length", 50))
        search = (request.POST.get("search", "") or "").strip()

        # 1) queryset base
        qs = self.get_queryset()
        records_total = qs.count()

        # 2) filtro por búsqueda
        if search:
            search_fields = getattr(self, "search_fields", self.search_fields)
            search_fields = self._safe_search_fields(search_fields)

            q_obj = Q()
            for field in search_fields:
                q_obj |= Q(**{f"{field}__icontains": search})
            qs = qs.filter(q_obj)

        records_filtered = qs.count()

        # 3) orden (opcional, pero recomendado)
        order_col = request.POST.get("order_col") or '0'
        order_dir = request.POST.get("order_dir", "asc")
        if order_col is not None and order_col != "":
            try:
                col_idx = int(order_col)
                col_key = self.datatable_keys[col_idx]  # ej: "name"

                # si es columna virtual, se anota
                if col_key in self.virtual_search:
                    qs = qs.annotate(**{col_key: self.virtual_search[col_key]})
                    order_field = col_key
                else:
                    order_field = self.datatable_keys[col_idx]

                order_field = f"-{order_field}"

                qs = qs.order_by(order_field)
            except (ValueError, IndexError):
                pass

        # 4) paginación
        qs_page = qs[start:start + length]

        # 5) data
        data = [obj.to_display_dict(keys=self.datatable_keys) for obj in qs_page]

        return {
            "draw": draw,
            "recordsTotal": records_total,
            "recordsFiltered": records_filtered,
            "data": data
        }

    def get_queryset(self):
        qs = self.model.objects.all()
        return qs

    def handle_getcancelinvoice(self, request, data):
        obj_id = request.POST.get('id')
        instance = get_object_or_404(self.model, pk=obj_id)
        self.form_action = "Update"
        data['id'] = str(instance.id)
        data['form'] = self.render_cancel_form(request, instance, FacturapiCancelInvoiceForm, "cancelinvoice")
        return data

    def handle_cancelinvoice(self, request, data):
        obj_id = request.POST.get('id')
        instance = get_object_or_404(self.model, pk=obj_id)
        instance.cancel(request.POST["issue"], request.POST["substitute"])

    def render_cancel_form(self, request, instance, form, action):
        form_instance = form
        context = {
            'form': form_instance,
            'form_action': action,
            'form_type': self.form_type,
            'id': instance.id if instance else None,
        }
        html = render(request, self.form_path, context)
        return html.content.decode("utf-8")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        context.update({
            'custom_action_headers': 'facturapi/invoice_reports.html',
        })

        return context


class CanceledInvoiceListView(InvoiceListView):
    section = 'Facturas Canceladas'

    def get_queryset(self):
        qs = self.model.objects.filter(status="canceled").prefetch_related("customer")
        search_term = self.request.GET.get('q')
        if search_term:
            search_fields = getattr(self, 'search_fields', ['name'])
            q = Q()
            for field in search_fields:
                q |= Q(**{f"{field}__icontains": search_term})
            qs = qs.filter(q)
        return qs


class IncomeInvoiceListView(InvoiceListView):
    section = 'Facturas de Ingreso'

    def get_queryset(self):
        qs = self.model.objects.filter(type="I").prefetch_related("customer")
        search_term = self.request.GET.get('q')
        if search_term:
            search_fields = getattr(self, 'search_fields', ['name'])
            q = Q()
            for field in search_fields:
                q |= Q(**{f"{field}__icontains": search_term})
            qs = qs.filter(q)
        return qs


class PaymentInvoiceListView(InvoiceListView):
    section = 'Complementos de pago'

    def get_queryset(self):
        qs = self.model.objects.filter(type="P").prefetch_related("customer")
        search_term = self.request.GET.get('q')
        if search_term:
            search_fields = getattr(self, 'search_fields', ['name'])
            q = Q()
            for field in search_fields:
                q |= Q(**{f"{field}__icontains": search_term})
            qs = qs.filter(q)
        return qs


class OutcomeInvoiceListView(InvoiceListView):
    section = 'Facturas de Egreso'

    def get_queryset(self):
        qs = self.model.objects.filter(type="E").prefetch_related("customer")
        search_term = self.request.GET.get('q')
        if search_term:
            search_fields = getattr(self, 'search_fields', ['name'])
            q = Q()
            for field in search_fields:
                q |= Q(**{f"{field}__icontains": search_term})
            qs = qs.filter(q)
        return qs


class TranslateInvoiceListView(InvoiceListView):
    section = 'Facturas de Egreso'

    def get_queryset(self):
        qs = self.model.objects.filter(type="E").prefetch_related("customer")
        search_term = self.request.GET.get('q')
        if search_term:
            search_fields = getattr(self, 'search_fields', ['name'])
            q = Q()
            for field in search_fields:
                q |= Q(**{f"{field}__icontains": search_term})
            qs = qs.filter(q)
        return qs


class Report(PopupView):
    section = 'Facturas de Egreso'


class Conglomerados3BView(InvoiceFormView):
    template_name = 'facturapi/invoice_form_conglomerado.html'

    def get_context_data(self, **kwargs):
        context = super(InvoiceFormView, self).get_context_data(**kwargs)
        context['pages'] = []

        context["form_action"] = self.form_action

        client = Client.objects.get(rfc="TTB040915CY9")
        invoice = FacturapiInvoice()
        invoice.customer = client
        invoice.relation_type = CFDIRelationType.FACTURA_TRASLADO

        context["form_invoice"] = FacturapiInvocieForm(instance=invoice)
        context["form_product"] = SelectItemForm()
        context["payment_form"] = FacturapiInvoiceConglomerado3BPaymentForm()
        context["tax_form"] = FacturapiProductForm()
        context['add_form_layout'] = getattr(FacturapiInvocieForm, 'layout', []),

        taxes = list(FacturapiTax.objects.values('id', 'name', 'type', 'rate', 'factor', 'withholding'))
        context['taxes_json'] = mark_safe(json.dumps(taxes, cls=DjangoJSONEncoder))

        # ppds = list(FacturapiInvoice.objects.filter(payment_form="PPD"))
        # context['ppds_json'] = mark_safe(json.dumps(ppds, cls=DjangoJSONEncoder))

        context.update({
            'title': self.title,
            'category': self.category,
            'section': self.section,
            'form_type': self.form_type,
            'add_form_layout': getattr(context["form_invoice"], 'layout', []),
            'add_form_fields': {name: context["form_invoice"][name] for name in context["form_invoice"].fields},
        })

        return context

class ConglomeradosE2EView(InvoiceFormView):
    template_name = 'facturapi/invoice_form_conglomerado_e2e.html'

    def get_context_data(self, **kwargs):
        context = super(InvoiceFormView, self).get_context_data(**kwargs)
        context['pages'] = []

        context["form_action"] = self.form_action

        client = Client.objects.get(name="E2E")
        invoice = FacturapiInvoice()
        invoice.customer = client
        invoice.relation_type = CFDIRelationType.FACTURA_TRASLADO

        context["form_invoice"] = FacturapiInvocieForm(instance=invoice)
        context["form_product"] = SelectItemForm()
        context["payment_form"] = FacturapiInvoiceConglomerado3BPaymentForm()
        context["tax_form"] = FacturapiProductForm()
        context['add_form_layout'] = getattr(FacturapiInvocieForm, 'layout', []),

        taxes = list(FacturapiTax.objects.values('id', 'name', 'type', 'rate', 'factor', 'withholding'))
        context['taxes_json'] = mark_safe(json.dumps(taxes, cls=DjangoJSONEncoder))

        context.update({
            'title': self.title,
            'category': self.category,
            'section': self.section,
            'form_type': self.form_type,
            'add_form_layout': getattr(context["form_invoice"], 'layout', []),
            'add_form_fields': {name: context["form_invoice"][name] for name in context["form_invoice"].fields},
        })

        return context