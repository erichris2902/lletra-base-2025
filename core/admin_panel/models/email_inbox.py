import os
import re
from django.db import models
from django.utils import timezone
from django.core.validators import validate_email

from core.system.models import BaseModel
from core.admin_panel.models.purchase_order import PurchaseOrder, PurchaseOrderOperation
from core.operations_panel.models import Operation


FOLIO_REGEX = re.compile(r"\bG\d{4,}\b", re.IGNORECASE)


def inbox_attachment_upload_to(instance, filename: str) -> str:
    base = instance.email.message_id or "no-message-id"
    safe_mid = re.sub(r"[^A-Za-z0-9_.-]", "_", base)
    return os.path.join("purchase_orders", "supplier_inbox", safe_mid, filename)


class InvoiceEmail(BaseModel):
    """Email almacenado desde la bandeja de entrada para facturas de proveedor."""

    message_id = models.CharField(max_length=512, unique=True)
    from_email = models.EmailField(blank=True, null=True)
    to_emails = models.TextField(blank=True, null=True, help_text="Lista separada por comas")
    cc_emails = models.TextField(blank=True, null=True, help_text="Lista separada por comas")

    subject_original = models.TextField(blank=True, null=True)
    subject_with_folios = models.TextField(blank=True, null=True)
    body_snippet = models.TextField(blank=True, null=True)

    date = models.DateTimeField(blank=True, null=True)

    purchase_order = models.ForeignKey(
        PurchaseOrder,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="inbox_emails",
    )
    operations = models.ManyToManyField(Operation, blank=True, related_name="inbox_emails")

    raw_headers = models.TextField(blank=True, null=True)

    class Meta:
        verbose_name = "Correo de factura (inbox)"
        verbose_name_plural = "Correos de factura (inbox)"
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.date or ''} | {self.from_email or ''} | {self.subject_original or ''}"


class InvoiceEmailAttachment(BaseModel):
    email = models.ForeignKey(InvoiceEmail, on_delete=models.CASCADE, related_name="attachments")
    file = models.FileField(upload_to=inbox_attachment_upload_to)
    filename = models.CharField(max_length=512)
    content_type = models.CharField(max_length=256, blank=True, null=True)
    size = models.PositiveIntegerField(default=0)

    is_xml = models.BooleanField(default=False)
    is_pdf = models.BooleanField(default=False)

    class Meta:
        verbose_name = "Adjunto de correo (inbox)"
        verbose_name_plural = "Adjuntos de correo (inbox)"
        indexes = [
            models.Index(fields=["is_xml", "is_pdf"]),
        ]

    def __str__(self) -> str:
        return self.filename or "adjunto"
