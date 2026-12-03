import logging
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils.dateparse import parse_date, parse_datetime

from apps.facturapi.models import FacturapiInvoice
from apps.facturapi.services import get_invoice

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = (
        "Descarga facturas de FacturAPI por rango de fechas y actualiza "
        "las facturas locales existentes mediante facturapi_id."
    )

    def handle(self, *args, **options):
        uuids = [
            "65D03251-93ED-4629-AC49-DE5EABB86FF5",
            "9E3E46B1-F6A6-445A-95DF-CEDA0C15F9BC",
        ]

        #invoices = FacturapiInvoice.objects.filter(cancellation_status='verifying')
        for uuid in uuids:
            invoice = FacturapiInvoice.objects.get(uuid=uuid)
            print("---------------------")
            print(invoice)
            print(invoice.status)
            print(invoice.cancellation_status)
            s = get_invoice(invoice.facturapi_id)
            invoice.status = s.get('status') or invoice.status  # 'valid' | 'canceled' | 'pending' | 'draft'
            invoice.cancellation_status = s.get('cancellation_status') or invoice.cancellation_status
            invoice.save()
            print(invoice.status)
            print(invoice.cancellation_status)

