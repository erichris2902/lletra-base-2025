import os
import re
import imaplib
import email
from email.header import decode_header, make_header
from datetime import datetime, timedelta, timezone as dt_timezone
from typing import List, Tuple, Optional, Dict
from decimal import Decimal, ROUND_HALF_UP

from django.core.management.base import BaseCommand, CommandError
from django.conf import settings
from django.db import transaction
from django.core.files.base import ContentFile
from django.utils import timezone
from django.core.mail import EmailMessage

from core.admin_panel.models.purchase_order import PurchaseOrder, PurchaseOrderOperation
from core.operations_panel.models import Operation
from core.admin_panel.models.email_inbox import InvoiceEmail, InvoiceEmailAttachment


FOLIO_REGEX = re.compile(r"\bG\d{4,}\b", re.IGNORECASE)


def _decode_mime_words(s: str) -> str:
    try:
        return str(make_header(decode_header(s or "")))
    except Exception:
        return s or ""


def _imap_connect():
    host = os.environ.get("EMAIL_IMAP_HOST", os.environ.get("IMAP_HOST", "imap.gmail.com"))
    port = int(os.environ.get("EMAIL_IMAP_PORT", os.environ.get("IMAP_PORT", "993")))
    use_ssl = os.environ.get("EMAIL_IMAP_SSL", os.environ.get("IMAP_SSL", "true")).lower() in ("1", "true", "yes")

    user = os.environ.get("EMAIL_IMAP_USER") or getattr(settings, "EMAIL_HOST_USER", None)
    password = os.environ.get("EMAIL_IMAP_PASSWORD") or getattr(settings, "EMAIL_HOST_PASSWORD", None)

    if not user or not password:
        raise CommandError("No email IMAP credentials found. Set EMAIL_IMAP_USER/EMAIL_IMAP_PASSWORD or EMAIL_HOST_USER/EMAIL_HOST_PASSWORD.")

    if use_ssl:
        M = imaplib.IMAP4_SSL(host, port)
    else:
        M = imaplib.IMAP4(host, port)
    M.login(user, password)
    return M


def _iter_attachments(msg: email.message.Message) -> List[Tuple[str, bytes, Optional[str]]]:
    files: List[Tuple[str, bytes, Optional[str]]] = []
    for part in msg.walk():
        if part.get_content_maintype() == 'multipart':
            continue
        if part.get('Content-Disposition') is None and not part.get_filename():
            continue
        filename = part.get_filename()
        if filename:
            filename = _decode_mime_words(filename)
        payload = part.get_payload(decode=True)
        if filename and payload is not None:
            files.append((filename, payload, part.get_content_type()))
    return files


def _extract_folios(text: str) -> List[str]:
    if not text:
        return []
    return sorted(set(m.group(0).upper() for m in FOLIO_REGEX.finditer(text)))


def _resolve_po_and_ops(folios: List[str]) -> Tuple[Optional[PurchaseOrder], List[Operation]]:
    if not folios:
        return None, []
    ops = list(Operation.objects.filter(folio__in=folios))
    if not ops:
        return None, []
    # Map operations to a purchase order via PurchaseOrderOperation
    po_ids = (
        PurchaseOrderOperation.objects
        .filter(operation_id__in=[o.id for o in ops])
        .values_list('purchase_order_id', flat=True)
        .distinct()
    )
    po: Optional[PurchaseOrder] = None
    if po_ids:
        po = PurchaseOrder.objects.filter(id__in=list(po_ids)).first()
    return po, ops


def _pair_xml_pdf(attachments: List[Tuple[str, bytes, Optional[str]]]) -> Optional[Tuple[Tuple[str, bytes, Optional[str]], Tuple[str, bytes, Optional[str]]]]:
    if not attachments:
        return None
    xmls = [(n, b, ct) for (n, b, ct) in attachments if n.lower().endswith('.xml')]
    pdfs = [(n, b, ct) for (n, b, ct) in attachments if n.lower().endswith('.pdf')]
    if not xmls or not pdfs:
        return None
    # Try to match by base name
    xml_map = {os.path.splitext(os.path.basename(n))[0].lower(): (n, b, ct) for (n, b, ct) in xmls}
    pdf_map = {os.path.splitext(os.path.basename(n))[0].lower(): (n, b, ct) for (n, b, ct) in pdfs}
    for base, x in xml_map.items():
        if base in pdf_map:
            return x, pdf_map[base]
    # Fallback: if only one xml and one pdf
    if len(xmls) == 1 and len(pdfs) == 1:
        return xmls[0], pdfs[0]
    return None


def _parse_cfdi_fields(xml_bytes: bytes):
    """Extrae campos clave del CFDI 3.3/4.0.
    Returns dict with: total (Decimal or None), metodo (str or None), emisor_rfc (str or None), emisor_nombre (str or None), receptor_rfc (str or None)
    """
    from decimal import Decimal, InvalidOperation
    import xml.etree.ElementTree as ET

    def local(tag: str) -> str:
        return tag.split('}', 1)[-1] if '}' in tag else tag

    out = {
        'total': None,
        'metodo': None,
        'emisor_rfc': None,
        'emisor_nombre': None,
        'receptor_rfc': None,
    }
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return out

    # Root Comprobante
    if local(root.tag).lower() == 'comprobante':
        # Total
        for key in ('Total', 'total'):
            if key in root.attrib:
                try:
                    out['total'] = Decimal(root.attrib[key])
                except (InvalidOperation, KeyError):
                    pass
        # MetodoPago
        for key in ('MetodoPago', 'metodoPago', 'MetodoDePago', 'metodoDePago'):
            if key in root.attrib:
                out['metodo'] = (root.attrib[key] or '').upper()
                break
        # Hijos para Emisor/Receptor
        for el in root.iter():
            lt = local(el.tag).lower()
            if lt == 'emisor':
                out['emisor_rfc'] = (el.attrib.get('Rfc') or el.attrib.get('RFC') or el.attrib.get('rfc') or '').upper() or None
                out['emisor_nombre'] = (el.attrib.get('Nombre') or el.attrib.get('nombre') or '').strip() or None
            elif lt == 'receptor':
                out['receptor_rfc'] = (el.attrib.get('Rfc') or el.attrib.get('RFC') or el.attrib.get('rfc') or '').upper() or None
    return out


def _norm_name(s: Optional[str]) -> Optional[str]:
    if not s:
        return None
    # Normaliza: mayúsculas, espacios colapsados
    return re.sub(r"\s+", " ", s).strip().upper()


def _send_validation_email(subject: str, from_email: str, reason: str, folios: List[str], po: Optional[PurchaseOrder]):
    to_addr = os.environ.get('INVOICE_VALIDATION_EMAIL', 'erichris2902@gmail.com')
    po_str = po.folio if po else 'N/D'
    body = (
        f"No se validó una factura entrante.\n\n"
        f"Motivo: {reason}\n\n"
        f"De: {from_email or '-'}\n"
        f"Asunto: {subject or '-'}\n"
        f"FOLIOS detectados: {', '.join(folios) if folios else '-'}\n"
        f"OC asociada: {po_str}\n"
    )
    msg = EmailMessage(
        subject=f"[Validación Factura] Rechazada - {po_str}",
        body=body,
        from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', None) or getattr(settings, 'EMAIL_HOST_USER', None) or None,
        to=[to_addr],
    )
    try:
        msg.send(fail_silently=True)
    except Exception:
        pass


class Command(BaseCommand):
    help = (
        "Lee los correos de las últimas 24 horas del buzón IMAP y almacena el correo y sus adjuntos "
        "únicamente si incluyen una factura (XML y PDF). Además, el asunto almacenado debe incluir el folio "
        "de la orden de compra o los folios de las operaciones asociadas. Sin parámetros; usa settings/env."
    )

    def handle(self, *args, **options):
        since_dt = timezone.now() - timedelta(hours=320)
        mailbox = os.environ.get('EMAIL_IMAP_MAILBOX', 'INBOX')
        verbose = os.environ.get('INBOX_LOG_VERBOSE', 'false').lower() in ('1', 'true', 'yes')

        def _log(level: str, msg: str):
            try:
                text = f"[{level}] {msg}"
                if level in ("ERROR", "WARN"):
                    self.stderr.write(text)
                else:
                    self.stdout.write(text)
            except Exception:
                # Evitar que un fallo de logging detenga el proceso
                pass

        _log('INFO', f"Inicio importación de correos. Buzón='{mailbox}', ventana=últimas 24h desde {since_dt.astimezone(dt_timezone.utc):%Y-%m-%d %H:%M:%S %Z}")

        M = _imap_connect()
        try:
            _log('INFO', f"Conectado a IMAP. Seleccionando buzón '{mailbox}' ...")
            M.select(mailbox)
            # IMAP SINCE usa fecha (no hora). Usamos ayer si corresponde; filtramos por fecha/hora después.
            since_date = (since_dt.astimezone(dt_timezone.utc)).strftime('%d-%b-%Y')
            typ, data = M.search(None, '(SINCE {date})'.format(date=since_date))
            if typ != 'OK':
                raise CommandError(f"IMAP search failed: {typ}")

            ids = data[0].split()
            total = len(ids)
            self.stdout.write(f"Encontrados {total} mensajes desde {since_date} en {mailbox}.")

            processed = 0
            saved_ok = 0
            skipped_duplicate = 0
            skipped_outside_window = 0
            skipped_no_pair = 0
            rejected_validation = 0

            for idx, num in enumerate(reversed(ids), start=1):  # más recientes primero
                typ, msg_data = M.fetch(num, '(RFC822 INTERNALDATE)')
                if typ != 'OK' or not msg_data:
                    _log('WARN', f"[{idx}/{total}] No se pudo leer mensaje id={num!r} (fetch no OK)")
                    continue
                # msg_data puede incluir pares (bytes, flags)
                raw = None
                internal_date: Optional[datetime] = None
                for part in msg_data:
                    if isinstance(part, tuple) and b'RFC822' in part[0]:
                        raw = part[1]
                    if isinstance(part, tuple) and b'INTERNALDATE' in part[0]:
                        # Alternativamente usar imaplib.Internaldate2tuple
                        try:
                            internal_date = email.utils.parsedate_to_datetime(part[0].decode(errors='ignore'))
                        except Exception:
                            internal_date = None
                if raw is None:
                    _log('WARN', f"[{idx}/{total}] Mensaje sin contenido RFC822; se omite")
                    continue
                if internal_date and timezone.is_naive(internal_date):
                    internal_date = internal_date.replace(tzinfo=dt_timezone.utc)
                if internal_date and internal_date < since_dt:
                    skipped_outside_window += 1
                    if verbose:
                        _log('DEBUG', f"[{idx}/{total}] Mensaje fuera de ventana 24h (fecha: {internal_date})")
                    continue  # fuera de la ventana de 24h

                msg: email.message.Message = email.message_from_bytes(raw)

                # Message-ID para idempotencia
                message_id = (msg.get('Message-ID') or msg.get('Message-Id') or '').strip()
                if not message_id:
                    # Generar un pseudo id a partir de subject+date para evitar duplicados obvios
                    message_id = f"no-id::{_decode_mime_words(msg.get('Subject') or '')}::{msg.get('Date') or ''}"

                subject = _decode_mime_words(msg.get('Subject') or '')
                from_email = email.utils.parseaddr(msg.get('From') or '')[1]
                short_subj = (subject[:120] + '…') if len(subject) > 120 else subject
                _log('INFO', f"[{idx}/{total}] Procesando mensaje id={message_id or '-'} de={from_email or '-'} subj='{short_subj or '-'}'")

                if InvoiceEmail.objects.filter(message_id=message_id).exists():
                    skipped_duplicate += 1
                    _log('INFO', f"[{idx}/{total}] Omitido: ya fue procesado (message_id duplicado)")
                    continue  # ya almacenado

                to_emails = ','.join([addr for name, addr in email.utils.getaddresses([msg.get('To') or '']) if addr]) or None
                cc_emails = ','.join([addr for name, addr in email.utils.getaddresses([msg.get('Cc') or '']) if addr]) or None

                # Extraer texto simple (pequeño snippet)
                snippet = None
                if msg.is_multipart():
                    for part in msg.walk():
                        ctype = part.get_content_type()
                        disp = (part.get('Content-Disposition') or '').lower()
                        if ctype == 'text/plain' and 'attachment' not in disp:
                            try:
                                payload = part.get_payload(decode=True) or b''
                                snippet = (payload.decode(part.get_content_charset() or 'utf-8', errors='ignore') or '').strip()
                                if snippet:
                                    snippet = snippet[:1000]
                                    break
                            except Exception:
                                pass
                else:
                    try:
                        payload = msg.get_payload(decode=True) or b''
                        snippet = (payload.decode(msg.get_content_charset() or 'utf-8', errors='ignore') or '').strip()
                        if snippet:
                            snippet = snippet[:1000]
                    except Exception:
                        snippet = None

                # Reunir adjuntos
                atts = _iter_attachments(msg)
                if verbose:
                    _log('DEBUG', f"[{idx}/{total}] Adjuntos detectados: {len(atts)}")
                pair = _pair_xml_pdf(atts)
                if not pair:
                    skipped_no_pair += 1
                    _log('INFO', f"[{idx}/{total}] Omitido: no se encontró pareja XML+PDF")
                    continue

                # Resolver folios/PO
                text_for_folios = f"{subject}\n{snippet or ''}"
                folios = _extract_folios(text_for_folios)
                if verbose:
                    _log('DEBUG', f"[{idx}/{total}] Folios detectados: {', '.join(folios) if folios else '-'}")
                po, ops = _resolve_po_and_ops(folios)
                if po:
                    _log('INFO', f"[{idx}/{total}] OC resuelta: {po.folio}; OPs: {', '.join(sorted({o.folio for o in ops if o.folio})) if ops else '-'}")
                else:
                    _log('INFO', f"[{idx}/{total}] No se pudo resolver una OC a partir de los folios detectados")

                # Armar asunto enriquecido
                subject_with_folios = subject
                extra_bits = []
                if po:
                    extra_bits.append(f"OC:{po.folio}")
                if ops:
                    extra_bits.append("OPs:" + ",".join(sorted({o.folio for o in ops if o.folio})))
                if extra_bits:
                    subject_with_folios = f"{subject} [" + "; ".join(extra_bits) + "]"

                # Validaciones de negocio previas al guardado
                (xml_name, xml_bytes, xml_ct), (pdf_name, pdf_bytes, pdf_ct) = pair
                fields = _parse_cfdi_fields(xml_bytes)
                folios_list = folios or []

                # Reglas: requiere OC encontrada
                if not po:
                    reason = 'No se detectó una Orden de Compra a partir de los folios del asunto/cuerpo.'
                    _log('WARN', f"[{idx}/{total}] Rechazado: {reason}")
                    _send_validation_email(subject, from_email, reason, folios_list, None)
                    rejected_validation += 1
                    continue

                # Solo una factura PPD por OC (si ya hay una en nuestro sistema, saltar)
                already = InvoiceEmail.objects.filter(purchase_order=po).exists()
                if already or po.supplier_invoice_xml or po.supplier_invoice_pdf:
                    reason = f'La OC {po.folio} ya tiene una factura registrada previamente.'
                    _log('WARN', f"[{idx}/{total}] Rechazado: {reason}")
                    _send_validation_email(subject, from_email, reason, folios_list, po)
                    rejected_validation += 1
                    continue

                # Metodo de pago
                metodo = (fields.get('metodo') or '').upper()
                if metodo != 'PPD':
                    reason = f"Método de pago no permitido: '{metodo or '-'}' (se requiere PPD)."
                    _log('WARN', f"[{idx}/{total}] Rechazado: {reason}")
                    _send_validation_email(subject, from_email, reason, folios_list, po)
                    rejected_validation += 1
                    continue

                # Total exacto a 2 decimales
                total_xml = fields.get('total')
                if total_xml is None:
                    reason = 'El XML no contiene Total legible.'
                    _log('WARN', f"[{idx}/{total}] Rechazado: {reason}")
                    _send_validation_email(subject, from_email, reason, folios_list, po)
                    rejected_validation += 1
                    continue
                total_xml_q = total_xml.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                po_total_q = (po.total or Decimal('0.00')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                if total_xml_q != po_total_q:
                    reason = f"Total del XML {total_xml_q} difiere del total de la OC {po_total_q}."
                    _log('WARN', f"[{idx}/{total}] Rechazado: {reason}")
                    _send_validation_email(subject, from_email, reason, folios_list, po)
                    rejected_validation += 1
                    continue

                # RFC/Nombre del emisor deben coincidir con el proveedor de la OC
                supplier = po.supplier
                if not supplier:
                    reason = 'La OC no tiene proveedor asociado.'
                    _log('WARN', f"[{idx}/{total}] Rechazado: {reason}")
                    _send_validation_email(subject, from_email, reason, folios_list, po)
                    rejected_validation += 1
                    continue
                xml_emisor_rfc = (fields.get('emisor_rfc') or '').upper()
                if not xml_emisor_rfc or xml_emisor_rfc != (supplier.rfc or '').upper():
                    reason = f"RFC del emisor '{xml_emisor_rfc or '-'}' no coincide con proveedor '{(supplier.rfc or '').upper()}'."
                    _log('WARN', f"[{idx}/{total}] Rechazado: {reason}")
                    _send_validation_email(subject, from_email, reason, folios_list, po)
                    rejected_validation += 1
                    continue
                xml_emisor_nombre = _norm_name(fields.get('emisor_nombre'))
                supplier_name_norm = _norm_name(supplier.business_name)
                if supplier_name_norm and xml_emisor_nombre and supplier_name_norm != xml_emisor_nombre:
                    reason = f"Razón social del emisor no coincide ('{xml_emisor_nombre}' vs '{supplier_name_norm}')."
                    _log('WARN', f"[{idx}/{total}] Rechazado: {reason}")
                    _send_validation_email(subject, from_email, reason, folios_list, po)
                    rejected_validation += 1
                    continue

                # Si todo válido, guardar en DB
                with transaction.atomic():
                    inv_email = InvoiceEmail.objects.create(
                        message_id=message_id,
                        from_email=from_email or None,
                        to_emails=to_emails,
                        cc_emails=cc_emails,
                        subject_original=subject,
                        subject_with_folios=subject_with_folios,
                        body_snippet=snippet,
                        date=internal_date or timezone.now(),
                        purchase_order=po,
                        raw_headers='\n'.join([f"{k}: {v}" for k, v in msg.items()]),
                    )
                    if ops:
                        inv_email.operations.add(*ops)

                    xml_att = InvoiceEmailAttachment(
                        email=inv_email,
                        filename=xml_name,
                        content_type=xml_ct or 'application/xml',
                        size=len(xml_bytes),
                        is_xml=True,
                        is_pdf=False,
                    )
                    xml_att.file.save(xml_name, ContentFile(xml_bytes), save=False)
                    xml_att.save()

                    pdf_att = InvoiceEmailAttachment(
                        email=inv_email,
                        filename=pdf_name,
                        content_type=pdf_ct or 'application/pdf',
                        size=len(pdf_bytes),
                        is_xml=False,
                        is_pdf=True,
                    )
                    pdf_att.file.save(pdf_name, ContentFile(pdf_bytes), save=False)
                    pdf_att.save()

                saved_ok += 1
                processed += 1
                self.stdout.write(f"Guardado correo {inv_email.id} con factura validada para OC {po.folio}.")

            _log('INFO', (
                "Resumen: "
                f"total={total}, guardados={saved_ok}, duplicados={skipped_duplicate}, "
                f"fuera_ventana={skipped_outside_window}, sin_par_XML_PDF={skipped_no_pair}, rechazados={rejected_validation}"
            ))

        finally:
            try:
                M.logout()
            except Exception:
                pass
