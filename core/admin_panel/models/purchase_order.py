from django.db import models, IntegrityError
from django.utils import timezone
from decimal import Decimal

from apps.facturapi.choices import TaxRegime
from core.system.models import BaseModel
from core.operations_panel.models import Client, Operation, Driver, Supplier
from apps.telegram_bots.models import TelegramUser


class PurchaseOrderStatus(models.TextChoices):
    BORRADOR = 'BORRADOR', 'Borrador'
    PUBLICADA = 'PUBLICADA', 'Publicada'
    ENVIADA = 'ENVIADA', 'Enviada'
    EN_ESPERA = 'EN_ESPERA', 'En Espera'
    APROBADA = 'APROBADA', 'Aprobada'
    PAGADA = 'PAGADA', 'Pagada'


class AccessoryType(models.TextChoices):
    CASETAS = 'CASETAS', 'Casetas'
    GASOLINA = 'GASOLINA', 'Gasolina'
    MANIOBRAS = 'MANIOBRAS', 'Maniobras'
    OTROS = 'OTROS', 'Otros'


class PurchaseOrder(BaseModel):
    """Orden de compra generada a partir de operaciones seleccionadas"""

    # Información básica
    folio = models.CharField(max_length=50, unique=True, verbose_name="Folio")
    supplier = models.ForeignKey(
        Supplier,
        on_delete=models.PROTECT,
        verbose_name="Cliente",
        related_name="purchase_orders",
        null=True,
    )
    driver = models.ForeignKey(
        Driver,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name="Driver",
        related_name="purchase_orders"
    )

    # Estado y fechas
    status = models.CharField(
        max_length=20,
        choices=PurchaseOrderStatus.choices,
        default=PurchaseOrderStatus.BORRADOR,
        verbose_name="Estado"
    )

    # Totales
    subtotal = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
        verbose_name="Subtotal"
    )
    tax_amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
        verbose_name="IVA"
    )
    total = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
        verbose_name="Total"
    )

    # Archivos
    pdf_file = models.FileField(
        upload_to='purchase_orders/pdf/',
        null=True,
        blank=True,
        verbose_name="PDF"
    )
    invoice_file = models.FileField(
        upload_to='purchase_orders/invoices/',
        null=True,
        blank=True,
        verbose_name="Factura del cliente"
    )
    # Archivos de factura cargados por el proveedor (portal)
    supplier_invoice_pdf = models.FileField(
        upload_to='purchase_orders/supplier_invoices/pdf/',
        null=True,
        blank=True,
        verbose_name="Factura del proveedor (PDF)"
    )
    supplier_invoice_xml = models.FileField(
        upload_to='purchase_orders/supplier_invoices/xml/',
        null=True,
        blank=True,
        verbose_name="Factura del proveedor (XML)"
    )

    supplier_invoice_payment_pdf = models.FileField(
        upload_to='purchase_orders/supplier_invoices/pdf/',
        null=True,
        blank=True,
        verbose_name="Complemento de pago (PDF)"
    )
    supplier_invoice_payment_xml = models.FileField(
        upload_to='purchase_orders/supplier_invoices/xml/',
        null=True,
        blank=True,
        verbose_name="Complemento de pago (XML)"
    )

    # Observaciones
    notes = models.TextField(blank=True, null=True, verbose_name="Observaciones")

    # Control de fechas
    sent_date = models.DateTimeField(null=True, blank=True, verbose_name="Fecha de envío")
    waiting_date = models.DateTimeField(null=True, blank=True, verbose_name="Fecha en espera")
    approved_date = models.DateTimeField(null=True, blank=True, verbose_name="Fecha de aprobación")
    paid_date = models.DateTimeField(null=True, blank=True, verbose_name="Fecha de pago")

    def get_operations_folios_csv(self):
        """Devuelve un string con los folios de todas las operaciones relacionadas, separados por coma.
        Si una operación no tiene `folio`, intenta `pre_folio`; como último recurso usa el `id`.
        """
        qs = self.operations.select_related("operation").all()
        folios = []
        for po_op in qs:
            op = getattr(po_op, "operation", None)
            if not op:
                continue
            folio = getattr(op, "folio", None) or getattr(op, "pre_folio", None) or (str(op.id) if getattr(op, "id", None) else None)
            if folio:
                folios.append(folio)
        return ", ".join(folios)

    @property
    def operations_folios(self):
        """Atajo tipo propiedad para acceder al CSV de folios de operaciones."""
        return self.get_operations_folios_csv()

    def to_display_dict(self, keys=None):
        from django.db.models.fields.related import ForeignKey, OneToOneField, ManyToManyField
        from django.db.models.fields.reverse_related import ManyToOneRel, ManyToManyRel

        result = {}
        # Usar keys, o todos los campos (excluyendo relaciones reversas)
        all_fields = [f for f in self._meta.get_fields() if not isinstance(f, (ManyToOneRel, ManyToManyRel))]
        for field in all_fields:
            name = field.name
            if keys and name not in keys:
                continue
            value = getattr(self, name, None)
            if isinstance(field, (ForeignKey, OneToOneField)):
                result[name] = str(value) if value else ""
            elif isinstance(field, ManyToManyField):
                result[name] = [str(obj) for obj in value.all()]
            else:
                result[name] = value
        # Siempre agrega el id si está en keys
        result["id"] = str(self.id)
        result["operations"] = str(self.operations_folios)

        return result

    def save(self, *args, **kwargs):
        if self.folio:
            return super().save(*args, **kwargs)

        year = timezone.now().year
        prefix = f"OC-{year}-"

        for _ in range(10):
            last_order = PurchaseOrder.objects.filter(
                folio__startswith=prefix
            ).order_by('-folio').first()

            last_number = 0
            if last_order and last_order.folio:
                try:
                    last_number = int(last_order.folio.split('-')[-1])
                except (ValueError, IndexError):
                    last_number = 0

            self.folio = f"{prefix}{last_number + 1:04d}"

            try:
                return super().save(*args, **kwargs)
            except IntegrityError:
                self.folio = None

        raise IntegrityError("No se pudo generar un folio único para la orden de compra.")

    def calculate_totals(self):
        """Calcula totales con IVA 16% sobre subtotal y retención 4% solo sobre operaciones.
        Fórmula: total = (ops + acc) + 16%*(ops + acc) - 4%*ops
        """
        # operations_total = sum(
        #     (item.operation.total or Decimal('0.00'))
        #     for item in self.operations.all()
        # )
        # accessories_total = sum(
        #     (acc.subtotal or Decimal('0.00')) for acc in self.accessories.all()
        # )
        #
        # subtotal = operations_total + accessories_total
        # iva = subtotal * Decimal('0.16')  # 16% IVA sobre todo el subtotal
        # retention = operations_total * Decimal('0.04')  # 4% solo sobre operaciones
        #
        # self.subtotal = subtotal
        # self.tax_amount = iva  # mantenemos tax_amount como IVA para compatibilidad
        # self.total = subtotal + iva - retention
        # self.save()
        self.get_total()

    def get_total(self):
        """Calcula y devuelve el total de la orden.
        Reglas actuales:
        - IVA 12% sobre el subtotal (operaciones + accesorios) almacenado en `tax_amount`.
        - Si el proveedor es RESICO (régimen fiscal '626'), aplicar un impuesto adicional de -1.25% sobre el subtotal.
        - Total = subtotal + IVA - 1.25% (solo si aplica RESICO).
        También actualiza y guarda los campos `subtotal`, `tax_amount` y `total` en la instancia.
        """
        operations_total = sum(
            (item.operation.total or Decimal('0.00'))
            for item in self.operations.all()
        )
        accessories_total = sum(
            (acc.subtotal or Decimal('0.00')) for acc in self.accessories.all()
        )

        subtotal = operations_total + accessories_total
        iva = subtotal * Decimal('0.12')

        # Ajuste RESICO (-1.25%) si el proveedor tiene régimen 626
        resico_adjustment = Decimal('0.00')
        try:
            tax_regime = getattr(self.supplier, 'tax_regime', None)
            if tax_regime == '626':
                resico_adjustment = subtotal * Decimal('0.0125')
        except Exception:
            # Si no hay proveedor o algún otro error, no aplicar ajuste
            resico_adjustment = Decimal('0.00')

        self.subtotal = subtotal
        self.tax_amount = iva  # mantenemos `tax_amount` como IVA solamente
        self.total = subtotal + iva - resico_adjustment
        self.save()
        return self.total

    # Helpers para plantillas y reportes (no requieren migración)
    def get_operations_total(self):
        return sum(
            (item.operation.total or Decimal('0.00'))
            for item in self.operations.all()
        )

    def get_accessories_total(self):
        return sum(
            (acc.subtotal or Decimal('0.00')) for acc in self.accessories.all()
        )

    def get_retention_amount(self):
        return self.get_operations_total() * Decimal('0.04')

    @property
    def operations_total(self):
        return self.get_operations_total()

    @property
    def accessories_total(self):
        return self.get_accessories_total()

    @property
    def retention_amount(self):
        return self.get_operations_total() * Decimal('0.04')

    def __str__(self):
        return f"{self.folio} - {self.supplier.business_name} - {self.get_status_display()}"

    class Meta:
        verbose_name = "Orden de Compra"
        verbose_name_plural = "Órdenes de Compra"
        ordering = ['-created_at']


class PurchaseOrderOperation(BaseModel):
    """Relación entre orden de compra y operaciones"""

    purchase_order = models.ForeignKey(
        PurchaseOrder,
        on_delete=models.CASCADE,
        related_name="operations",
        verbose_name="Orden de Compra"
    )
    operation = models.ForeignKey(
        Operation,
        on_delete=models.CASCADE,
        verbose_name="Operación"
    )

    class Meta:
        verbose_name = "Operación en Orden"
        verbose_name_plural = "Operaciones en Orden"
        unique_together = ['purchase_order', 'operation']


class PurchaseOrderAccessory(BaseModel):
    """Accesorios adicionales de la orden de compra ligados a una operación específica"""

    purchase_order = models.ForeignKey(
        PurchaseOrder,
        on_delete=models.CASCADE,
        related_name="accessories",
        verbose_name="Orden de Compra"
    )
    operation = models.ForeignKey(
        Operation,
        on_delete=models.CASCADE,
        verbose_name="Operación relacionada",
        help_text="Operación a la cual está ligado este accesorio"
    )
    type = models.CharField(
        max_length=20,
        choices=AccessoryType.choices,
        verbose_name="Tipo"
    )
    description = models.CharField(max_length=255, verbose_name="Descripción")
    quantity = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        default=Decimal('1.00'),
        verbose_name="Cantidad"
    )
    unit_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        verbose_name="Precio Unitario"
    )
    subtotal = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        verbose_name="Subtotal"
    )

    def save(self, *args, **kwargs):
        self.subtotal = self.quantity * self.unit_price
        super().save(*args, **kwargs)
        # Recalcular totales de la orden
        self.purchase_order.calculate_totals()

    def __str__(self):
        return f"{self.get_type_display()} - {self.description} - ${self.subtotal} (Op: {self.operation.folio if hasattr(self.operation, 'folio') else self.operation.id})"

    class Meta:
        verbose_name = "Accesorio"
        verbose_name_plural = "Accesorios"


class PurchaseOrderSupplierPayment(BaseModel):
    """Pagos realizados al proveedor contra una Orden de Compra.
    Registrados desde layouts externos por folio de operación (control vehicular).
    Idempotencia basada en (purchase_order, supplier_invoice_number, payment_date, amount).
    """
    purchase_order = models.ForeignKey(
        PurchaseOrder,
        on_delete=models.CASCADE,
        related_name="payments",
        verbose_name="Orden de Compra"
    )
    operation = models.ForeignKey(
        Operation,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="purchase_order_payments",
        verbose_name="Operación"
    )
    external_reference = models.CharField(
        max_length=120,
        blank=True,
        null=True,
        verbose_name="Referencia externa"
    )
    payment_date = models.DateField(verbose_name="Fecha de pago", blank=True, null=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2, verbose_name="Monto")
    currency = models.CharField(max_length=8, default="MXN", verbose_name="Moneda")

    supplier_invoice_number = models.CharField(
        max_length=120,
        blank=True,
        null=True,
        verbose_name="Factura del proveedor"
    )
    supplier_invoice_date = models.DateField(blank=True, null=True, verbose_name="Fecha factura proveedor")
    notes = models.TextField(blank=True, null=True, verbose_name="Notas")
    source_row = models.JSONField(blank=True, null=True, verbose_name="Fila origen (depuración)")

    class Meta:
        verbose_name = "Pago a proveedor (OC)"
        verbose_name_plural = "Pagos a proveedor (OC)"
        ordering = ["-payment_date", "-created_at"]
        unique_together = (
            ("purchase_order", "supplier_invoice_number", "payment_date", "amount"),
        )
        indexes = [
            models.Index(fields=["payment_date"]),
            models.Index(fields=["supplier_invoice_number"]),
        ]

    def __str__(self):
        return f"Pago OC {self.purchase_order.folio if self.purchase_order_id else '-'} - ${self.amount}"