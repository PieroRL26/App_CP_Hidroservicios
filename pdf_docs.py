"""
pdf_docs.py - Generador PDF 1.4 puro Python (cero dependencias externas).

Soporta:
  * Nota de Pedido / Boleta / Factura (Referencial Preoperativo u Oficial) para Hielo
  * Documentos Comerciales oficiales: Boleta (03), Factura (01) y Cotizaciones (COT-*)

Utiliza fuentes base PDF Type1 (/Helvetica y /Helvetica-Bold) con /WinAnsiEncoding
(CP1252) para renderizar tildes, eñes y símbolos comunes en español sin fuentes externas.
"""
from __future__ import annotations

import textwrap
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

IGV_RATE = 0.18


def codigo_nota_pedido_hielo(venta: Dict[str, Any]) -> str:
    """Genera el código identificador mensual YYYYMM-00000# para Notas de Pedido de Hielo."""
    raw_fecha = str(venta.get("fecha") or "").strip()
    digits = "".join(ch for ch in raw_fecha if ch.isdigit())
    if len(digits) >= 6:
        ym = digits[:6]
    else:
        ym = date.today().strftime("%Y%m")
    try:
        vid = int(venta.get("id") or 0)
    except (TypeError, ValueError):
        vid = 0
    return f"{ym}-{vid:06d}"


def _fmt_tel_pe(raw: Any) -> str:
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    if len(digits) == 9:
        return f"{digits[:3]} {digits[3:6]} {digits[6:]}"
    return str(raw or "").strip()


def metodos_pago_lineas(cfg: Dict[str, Any]) -> List[Tuple[str, str]]:
    """Devuelve lista ordenada de (etiqueta, detalle) para Yape, Plin y Cuenta Bancaria."""
    lineas: List[Tuple[str, str]] = []
    yape_num = _fmt_tel_pe(cfg.get("pago_yape_numero") or "")
    yape_tit = str(cfg.get("pago_yape_titular") or "").strip()
    if yape_num:
        lineas.append(("Yape", f"{yape_num} ({yape_tit})" if yape_tit else yape_num))

    plin_num = _fmt_tel_pe(cfg.get("pago_plin_numero") or "")
    plin_tit = str(cfg.get("pago_plin_titular") or "").strip()
    if plin_num:
        lineas.append(("Plin", f"{plin_num} ({plin_tit})" if plin_tit else plin_num))

    banco_nom = str(cfg.get("pago_banco_nombre") or "").strip()
    banco_cta = str(cfg.get("pago_banco_cuenta") or "").strip()
    banco_cci = str(cfg.get("pago_banco_cci") or "").strip()
    banco_tit = str(cfg.get("pago_banco_titular") or "").strip()
    if banco_cta or banco_cci:
        partes: List[str] = []
        if banco_cta:
            partes.append(f"Cta: {banco_cta}")
        if banco_cci:
            partes.append(f"CCI: {banco_cci}")
        if banco_tit:
            partes.append(f"({banco_tit})")
        etiq = f"Banco ({banco_nom})" if banco_nom else "Cuenta Bancaria"
        lineas.append((etiq, " | ".join(partes)))

    if not lineas:
        fallback = str(cfg.get("doc_cuentas_pago") or "").strip()
        if fallback:
            lineas.append(("Cuentas de pago", fallback))
    return lineas


def resumen_metodos_pago_texto(cfg: Dict[str, Any]) -> str:
    """Resumen en una línea de los métodos de pago configurados."""
    lineas = metodos_pago_lineas(cfg)
    return " · ".join(f"{lbl}: {det}" for lbl, det in lineas)

# Mapa seguro de caracteres Unicode fuera de CP1252 hacia texto imprimible WinAnsi
_SAFE_CHAR_MAP = {
    "\u2013": "-",   # en-dash
    "\u2014": "--",  # em-dash
    "\u2018": "'",
    "\u2019": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u2022": "*",   # bullet
    "\u2026": "...",
    "\u00a0": " ",
    "\u200b": "",
    "\ufe0f": "",
}


def _pdf_text(val: Any) -> str:
    """Convierte cualquier texto a cadena segura para PDF literal string (CP1252 + escape)."""
    s = str(val if val is not None else "")
    out_chars: List[str] = []
    for ch in s:
        if ch in _SAFE_CHAR_MAP:
            out_chars.append(_SAFE_CHAR_MAP[ch])
        elif ord(ch) < 32:
            if ch in ("\t",):
                out_chars.append(" ")
            elif ch == "\n":
                out_chars.append(" ")
        else:
            out_chars.append(ch)
    cleaned = "".join(out_chars)
    raw = cleaned.encode("cp1252", errors="replace")
    # Escapar \, (, ) y bytes no imprimibles si hubiese alguno
    buf = bytearray()
    for b in raw:
        if b in (ord("\\"), ord("("), ord(")")):
            buf.append(ord("\\"))
            buf.append(b)
        elif b < 32:
            continue
        else:
            buf.append(b)
    return buf.decode("latin-1")


def _hex_to_rgb(hex_color: str, default: Tuple[float, float, float] = (0.059, 0.161, 0.259)) -> Tuple[float, float, float]:
    h = (hex_color or "").strip().lstrip("#")
    if len(h) == 6:
        try:
            r = int(h[0:2], 16) / 255.0
            g = int(h[2:4], 16) / 255.0
            b = int(h[4:6], 16) / 255.0
            return (round(r, 3), round(g, 3), round(b, 3))
        except ValueError:
            pass
    return default


def _fmt_soles(n: Any) -> str:
    try:
        v = float(n or 0.0)
    except (TypeError, ValueError):
        v = 0.0
    return f"S/ {v:,.2f}"


class SimplePDF:
    """Constructor minimalista PDF 1.4 multipágina (A4: 595 x 842 pt)."""

    PAGE_W = 595.0
    PAGE_H = 842.0
    MARGIN_X = 40.0
    MARGIN_BOTTOM = 42.0

    def __init__(self) -> None:
        self._pages: List[List[str]] = [[]]
        self.y = self.PAGE_H - 40.0

    @property
    def _cmds(self) -> List[str]:
        return self._pages[-1]

    def new_page(self) -> None:
        self._pages.append([])
        self.y = self.PAGE_H - 40.0

    def ensure_space(self, height: float) -> None:
        if self.y - height < self.MARGIN_BOTTOM:
            self.new_page()

    def rect(
        self,
        x: float,
        y: float,
        w: float,
        h: float,
        fill_rgb: Optional[Tuple[float, float, float]] = None,
        stroke_rgb: Optional[Tuple[float, float, float]] = None,
        line_w: float = 0.8,
    ) -> None:
        parts = ["q"]
        if fill_rgb is not None:
            parts.append(f"{fill_rgb[0]:.3f} {fill_rgb[1]:.3f} {fill_rgb[2]:.3f} rg")
        if stroke_rgb is not None:
            parts.append(f"{line_w:.2f} w {stroke_rgb[0]:.3f} {stroke_rgb[1]:.3f} {stroke_rgb[2]:.3f} RG")
        op = "B" if (fill_rgb is not None and stroke_rgb is not None) else ("f" if fill_rgb is not None else "S")
        parts.append(f"{x:.2f} {y:.2f} {w:.2f} {h:.2f} re {op}")
        parts.append("Q")
        self._cmds.append(" ".join(parts))

    def line(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        stroke_rgb: Tuple[float, float, float] = (0.80, 0.84, 0.88),
        line_w: float = 0.7,
        dashed: bool = False,
    ) -> None:
        dash = "[3 2] 0 d " if dashed else ""
        self._cmds.append(
            f"q {line_w:.2f} w {dash}{stroke_rgb[0]:.3f} {stroke_rgb[1]:.3f} {stroke_rgb[2]:.3f} RG "
            f"{x1:.2f} {y1:.2f} m {x2:.2f} {y2:.2f} l S Q"
        )

    @staticmethod
    def _approx_width(text: str, size: float, bold: bool = False) -> float:
        factor = 0.54 if bold else 0.50
        return len(text) * size * factor

    def text(
        self,
        x: float,
        y: float,
        txt: Any,
        size: float = 9.5,
        bold: bool = False,
        rgb: Tuple[float, float, float] = (0.06, 0.09, 0.16),
        align: str = "left",
    ) -> None:
        s = _pdf_text(txt)
        if not s:
            return
        draw_x = x
        # Aproximación rápida de ancho para alineación derecha / centro
        plain = str(txt if txt is not None else "")
        w_est = self._approx_width(plain, size, bold=bold)
        if align == "right":
            draw_x = x - w_est
        elif align == "center":
            draw_x = x - (w_est / 2.0)
        font_name = "/F2" if bold else "/F1"
        self._cmds.append(
            f"q {rgb[0]:.3f} {rgb[1]:.3f} {rgb[2]:.3f} rg BT {font_name} {size:.2f} Tf "
            f"1 0 0 1 {draw_x:.2f} {y:.2f} Tm ({s}) Tj ET Q"
        )

    def wrap_text(
        self,
        x: float,
        y_top: float,
        txt: Any,
        max_w: float,
        size: float = 8.5,
        line_h: float = 11.5,
        bold: bool = False,
        rgb: Tuple[float, float, float] = (0.15, 0.20, 0.27),
    ) -> float:
        raw = str(txt or "").strip()
        if not raw:
            return y_top
        chars_per_line = max(16, int(max_w / max(3.5, size * (0.54 if bold else 0.49))))
        y = y_top
        for paragraph in raw.splitlines():
            p = paragraph.strip()
            if not p:
                y -= line_h * 0.55
                continue
            for ln in textwrap.wrap(p, width=chars_per_line, break_long_words=True):
                self.ensure_space(line_h + 4)
                if y < self.MARGIN_BOTTOM + line_h:
                    self.new_page()
                    y = self.y
                self.text(x, y, ln, size=size, bold=bold, rgb=rgb)
                y -= line_h
        self.y = y
        return y

    def to_bytes(self) -> bytes:
        # Objetos fijos:
        # 1: Catalog
        # 2: Pages
        # 3: Font Helvetica (/F1)
        # 4: Font Helvetica-Bold (/F2)
        objs: List[bytes] = []

        def add_obj(body: bytes) -> int:
            objs.append(body)
            return len(objs)

        add_obj(b"<< /Type /Catalog /Pages 2 0 R >>")
        add_obj(b"<< /Type /Pages /Kids [] /Count 0 >>")  # placeholder
        add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
        add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")

        page_ids: List[int] = []
        for cmds in self._pages:
            stream_data = ("\n".join(cmds)).encode("latin-1", errors="replace")
            content_id = add_obj(
                f"<< /Length {len(stream_data)} >>\nstream\n".encode("ascii")
                + stream_data
                + b"\nendstream"
            )
            page_id = add_obj(
                (
                    f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {self.PAGE_W:.0f} {self.PAGE_H:.0f}] "
                    f"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> "
                    f"/Contents {content_id} 0 R >>"
                ).encode("ascii")
            )
            page_ids.append(page_id)

        kids = " ".join(f"{pid} 0 R" for pid in page_ids)
        objs[1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("ascii")

        out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets: List[int] = [0]
        for idx, body in enumerate(objs, start=1):
            offsets.append(len(out))
            out.extend(f"{idx} 0 obj\n".encode("ascii"))
            out.extend(body)
            out.extend(b"\nendobj\n")

        xref_pos = len(out)
        out.extend(f"xref\n0 {len(objs) + 1}\n".encode("ascii"))
        out.extend(b"0000000000 65535 f \n")
        for off in offsets[1:]:
            out.extend(f"{off:010d} 00000 n \n".encode("ascii"))

        out.extend(
            (
                f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\n"
                f"startxref\n{xref_pos}\n%%EOF\n"
            ).encode("ascii")
        )
        return bytes(out)


def generar_pdf_nota_pedido_hielo(
    cfg: Dict[str, Any],
    venta: Dict[str, Any],
    formato: str = "NOTA",
    oficial_codigo: str = "",
) -> bytes:
    """Genera PDF A4 profesional para Nota de Pedido, Boleta o Factura de Hielo."""
    fmt = (formato or venta.get("tipo_comprobante") or "NOTA").strip().upper()
    if fmt in ("01", "FACTURA"):
        fmt = "FACTURA"
    elif fmt in ("03", "BOLETA"):
        fmt = "BOLETA"
    else:
        fmt = "NOTA"

    pdf = SimplePDF()
    w_content = pdf.PAGE_W - 2 * pdf.MARGIN_X
    brand_rgb = _hex_to_rgb(str(cfg.get("doc_color") or "#0f2942"))
    slate = (0.06, 0.09, 0.16)
    muted = (0.39, 0.45, 0.55)
    soft_bg = (0.96, 0.97, 0.99)
    border = (0.80, 0.84, 0.88)

    es_anul = int(venta.get("anulada") or 0) == 1
    es_prog = (not es_anul) and ((venta.get("estado_entrega") or "ENTREGADO").upper() == "PROGRAMADO")
    es_preop = (venta.get("periodo_contable") or "PREOPERATIVO").upper() != "OPERATIVO"
    tiene_oficial = bool(oficial_codigo)

    # Cabecera
    hdr_h = 84.0
    hdr_y = pdf.PAGE_H - 36.0 - hdr_h
    pdf.rect(pdf.MARGIN_X, hdr_y, w_content, hdr_h, fill_rgb=brand_rgb)

    pdf.text(pdf.MARGIN_X + 16, hdr_y + 58, cfg.get("nombre_comercial") or "ACQUA Nova", size=17, bold=True, rgb=(1, 1, 1))
    pdf.text(pdf.MARGIN_X + 16, hdr_y + 42, f"{cfg.get('razon_social') or ''}  |  RUC {cfg.get('ruc') or ''}", size=8.5, rgb=(0.90, 0.94, 0.98))
    dir_txt = cfg.get("direccion") or ""
    wa_txt = cfg.get("whatsapp_empresa") or cfg.get("telefono") or "981190707"
    pdf.text(pdf.MARGIN_X + 16, hdr_y + 29, f"{dir_txt}", size=8.0, rgb=(0.82, 0.88, 0.95))
    pdf.text(pdf.MARGIN_X + 16, hdr_y + 16, f"WhatsApp: {wa_txt}  |  Reg. Sanit.: {cfg.get('registro_sanitario') or '-'}", size=7.8, rgb=(0.82, 0.88, 0.95))

    # Caja código derecha
    box_w = 178.0
    box_h = 62.0
    box_x = pdf.MARGIN_X + w_content - box_w - 12
    box_y = hdr_y + 11.0
    pdf.rect(box_x, box_y, box_w, box_h, fill_rgb=(1, 1, 1), stroke_rgb=border, line_w=0.8)

    cod_np = codigo_nota_pedido_hielo(venta)
    if fmt == "FACTURA":
        titulo_doc = "FACTURA ELECTRONICA" if tiene_oficial else "FACTURA (REFERENCIAL)"
        codigo_doc = oficial_codigo or f"PRE-F-{cod_np}"
    elif fmt == "BOLETA":
        titulo_doc = "BOLETA DE VENTA" if tiene_oficial else "BOLETA (REFERENCIAL)"
        codigo_doc = oficial_codigo or f"PRE-B-{cod_np}"
    else:
        titulo_doc = "NOTA DE PEDIDO HIELO"
        codigo_doc = cod_np

    cx = box_x + box_w / 2.0
    pdf.text(cx, box_y + 44, titulo_doc, size=8.2, bold=True, rgb=brand_rgb, align="center")
    pdf.text(cx, box_y + 27, codigo_doc, size=11.5, bold=True, rgb=slate, align="center")
    pdf.text(cx, box_y + 12, f"Fecha: {venta.get('fecha') or ''}", size=8.0, rgb=muted, align="center")

    y = hdr_y - 16.0

    # Cinta de estado
    if es_anul:
        badge_bg, badge_fg, badge_txt = (0.99, 0.92, 0.92), (0.70, 0.11, 0.11), "ESTADO: ANULADA"
    elif es_prog:
        badge_bg, badge_fg, badge_txt = (0.99, 0.95, 0.78), (0.57, 0.25, 0.05), "PEDIDO PROGRAMADO - PENDIENTE DE ENTREGA"
    else:
        badge_bg, badge_fg, badge_txt = (0.86, 0.99, 0.91), (0.02, 0.47, 0.34), "ESTADO: ENTREGADO"

    pdf.rect(pdf.MARGIN_X, y - 16, w_content, 20, fill_rgb=badge_bg, stroke_rgb=badge_fg, line_w=0.6)
    pdf.text(pdf.MARGIN_X + 10, y - 9.5, badge_txt, size=8.0, bold=True, rgb=badge_fg)
    if fmt in ("BOLETA", "FACTURA") and not tiene_oficial and es_preop:
        pdf.text(pdf.MARGIN_X + w_content - 10, y - 9.5, "REFERENCIAL PREOPERATIVO (SIN EFECTO TRIBUTARIO)", size=7.2, bold=True, rgb=badge_fg, align="right")
    y -= 30.0

    # Bloque cliente
    cli_h = 68.0
    pdf.rect(pdf.MARGIN_X, y - cli_h + 10, w_content, cli_h, fill_rgb=soft_bg, stroke_rgb=border, line_w=0.6)
    lx = pdf.MARGIN_X + 12
    rx = pdf.MARGIN_X + w_content * 0.54
    dni_raw = str(venta.get("dni") or "").strip()
    doc_lbl = "RUC" if len(dni_raw) == 11 and dni_raw.isdigit() else "DNI/Doc."

    pdf.text(lx, y - 4, f"Cliente: {venta.get('cliente_nombre') or 'Clientes varios'}", size=9.0, bold=True, rgb=slate)
    pdf.text(rx, y - 4, f"{doc_lbl}: {dni_raw or '-'}", size=8.8, bold=(fmt == "FACTURA"), rgb=slate)

    sede_txt = str(venta.get("sede_nombre") or "").strip()
    dist_txt = str(venta.get("distrito") or "Ancón").strip()
    entrega_loc = f"{dist_txt} - {sede_txt}" if sede_txt else dist_txt
    pdf.text(lx, y - 20, f"Distrito / Sede: {entrega_loc}", size=8.5, rgb=slate)
    pdf.text(rx, y - 20, f"Telefono: {venta.get('telefono') or '-'}", size=8.5, rgb=slate)

    if es_prog:
        fp = f"{venta.get('fecha_entrega_programada') or venta.get('fecha') or ''} {venta.get('hora_entrega_programada') or ''}".strip()
        pdf.text(lx, y - 36, f"Entrega programada: {fp}", size=8.5, bold=True, rgb=(0.57, 0.25, 0.05))
    else:
        pdf.text(lx, y - 36, f"Fecha entrega: {venta.get('fecha_entrega_real') or venta.get('fecha') or ''}", size=8.5, rgb=slate)
    pdf.text(rx, y - 36, f"Medio de pago: {venta.get('medio_pago') or 'EFECTIVO'}", size=8.5, rgb=slate)

    pdf.text(lx, y - 51, "Moneda: Soles (PEN)", size=8.0, rgb=muted)
    maps_url = str(venta.get("ubicacion_maps") or "").strip()
    if maps_url:
        pdf.text(rx, y - 51, f"Ref./Ubic.: {maps_url[:44]}", size=7.6, rgb=muted)

    y -= (cli_h + 10.0)

    # Tabla detalle
    tbl_hdr_h = 22.0
    pdf.rect(pdf.MARGIN_X, y - tbl_hdr_h + 6, w_content, tbl_hdr_h, fill_rgb=(0.93, 0.95, 0.98), stroke_rgb=border, line_w=0.6)
    col_cant = pdf.MARGIN_X + 10
    col_desc = pdf.MARGIN_X + 60
    col_pu = pdf.MARGIN_X + w_content - 110
    col_sub = pdf.MARGIN_X + w_content - 10
    pdf.text(col_cant, y - 8, "CANT.", size=8.0, bold=True, rgb=slate)
    pdf.text(col_desc, y - 8, "DESCRIPCION", size=8.0, bold=True, rgb=slate)
    pdf.text(col_pu, y - 8, "P. UNIT.", size=8.0, bold=True, rgb=slate, align="right")
    pdf.text(col_sub, y - 8, "IMPORTE", size=8.0, bold=True, rgb=slate, align="right")
    y -= (tbl_hdr_h + 8.0)

    prod_cod = str(venta.get("producto") or "")
    prod_lbl = (
        "Hielo bolsa 1.5 kg (cubos cristalinos)"
        if prod_cod == "ICE15KG"
        else ("Hielo bolsa 3 kg (cubos cristalinos)" if prod_cod == "ICE3KG" else prod_cod)
    )
    qty = int(venta.get("cantidad") or 0)
    pu = float(venta.get("precio_unit") or 0.0)
    sub = float(venta.get("subtotal") or (qty * pu))
    bono = int(venta.get("bonificacion") or 0)
    deliv = float(venta.get("delivery_cobrado") or 0.0)
    total = float(venta.get("total") or (sub + deliv))
    pagado = float(venta.get("pagado") or 0.0)
    saldo = 0.0 if es_anul else max(0.0, total - pagado)

    # Fila principal
    pdf.text(col_cant, y, str(qty), size=9.2, bold=True, rgb=slate)
    pdf.text(col_desc, y, prod_lbl, size=9.2, bold=True, rgb=slate)
    pdf.text(col_pu, y, _fmt_soles(pu), size=9.0, rgb=slate, align="right")
    pdf.text(col_sub, y, _fmt_soles(sub), size=9.2, bold=True, rgb=slate, align="right")
    y -= 18.0
    pdf.line(pdf.MARGIN_X, y + 6, pdf.MARGIN_X + w_content, y + 6, stroke_rgb=border, line_w=0.4)

    # Fila bonificación
    if bono > 0:
        pdf.rect(pdf.MARGIN_X, y - 10, w_content, 20, fill_rgb=(0.93, 0.99, 0.95))
        pdf.text(col_cant, y - 3, str(bono), size=8.8, bold=True, rgb=(0.02, 0.47, 0.34))
        pdf.text(col_desc, y - 3, f"BONIFICACION: {prod_lbl} (Gratis por volumen)", size=8.5, bold=True, rgb=(0.02, 0.47, 0.34))
        pdf.text(col_pu, y - 3, "S/ 0.00", size=8.5, rgb=(0.02, 0.47, 0.34), align="right")
        pdf.text(col_sub, y - 3, "S/ 0.00", size=8.5, bold=True, rgb=(0.02, 0.47, 0.34), align="right")
        y -= 22.0
        pdf.line(pdf.MARGIN_X, y + 6, pdf.MARGIN_X + w_content, y + 6, stroke_rgb=border, line_w=0.4)

    # Fila delivery
    if deliv > 0:
        pdf.text(col_cant, y, "1", size=9.0, rgb=slate)
        pdf.text(col_desc, y, f"Servicio de entrega / delivery ({dist_txt})", size=9.0, rgb=slate)
        pdf.text(col_pu, y, _fmt_soles(deliv), size=9.0, rgb=slate, align="right")
        pdf.text(col_sub, y, _fmt_soles(deliv), size=9.0, rgb=slate, align="right")
        y -= 18.0
        pdf.line(pdf.MARGIN_X, y + 6, pdf.MARGIN_X + w_content, y + 6, stroke_rgb=border, line_w=0.4)

    y -= 12.0

    # Resumen de totales (con desglose IGV 18% en BOLETA y FACTURA)
    tot_w = 230.0
    tot_x = pdf.MARGIN_X + w_content - tot_w
    if fmt in ("BOLETA", "FACTURA"):
        op_grav = round(total / (1.0 + IGV_RATE), 2)
        igv = round(total - op_grav, 2)
        pdf.text(tot_x, y, "Op. Gravada (Base):", size=8.8, rgb=muted)
        pdf.text(tot_x + tot_w - 6, y, _fmt_soles(op_grav), size=8.8, rgb=slate, align="right")
        y -= 14.0
        pdf.text(tot_x, y, "IGV (18%):", size=8.8, rgb=muted)
        pdf.text(tot_x + tot_w - 6, y, _fmt_soles(igv), size=8.8, rgb=slate, align="right")
        y -= 15.0

    pdf.rect(tot_x - 4, y - 6, tot_w + 4, 22, fill_rgb=soft_bg, stroke_rgb=brand_rgb, line_w=0.9)
    pdf.text(tot_x + 4, y + 2, "TOTAL:", size=10.5, bold=True, rgb=brand_rgb)
    pdf.text(tot_x + tot_w - 6, y + 2, _fmt_soles(total), size=11.0, bold=True, rgb=brand_rgb, align="right")
    y -= 24.0

    pag_lbl = "Adelanto pagado:" if es_prog else "Monto pagado:"
    pdf.text(tot_x, y, pag_lbl, size=8.8, rgb=slate)
    pdf.text(tot_x + tot_w - 6, y, _fmt_soles(pagado), size=8.8, bold=True, rgb=slate, align="right")
    y -= 14.0

    saldo_rgb = (0.70, 0.11, 0.11) if saldo > 0.01 else (0.02, 0.47, 0.34)
    pdf.text(tot_x, y, "Saldo pendiente:" if saldo > 0.01 else "Estado pago:", size=9.0, bold=True, rgb=saldo_rgb)
    pdf.text(tot_x + tot_w - 6, y, _fmt_soles(saldo) if saldo > 0.01 else "CANCELADO", size=9.0, bold=True, rgb=saldo_rgb, align="right")
    y -= 24.0

    # Notas
    obs = str(venta.get("observaciones") or "").strip()
    if obs:
        pdf.text(pdf.MARGIN_X, y, "Observaciones:", size=8.4, bold=True, rgb=slate)
        y -= 12.0
        y = pdf.wrap_text(pdf.MARGIN_X, y, obs, w_content, size=8.2, line_h=11.0, rgb=muted)
        y -= 8.0

    # Leyenda legal en Boleta/Factura referencial
    if fmt in ("BOLETA", "FACTURA") and not tiene_oficial and es_preop:
        pdf.rect(pdf.MARGIN_X, y - 28, w_content, 30, fill_rgb=(1.0, 0.98, 0.92), stroke_rgb=(0.85, 0.65, 0.13), line_w=0.6)
        pdf.text(pdf.MARGIN_X + 10, y - 10, "DOCUMENTO REFERENCIAL PREOPERATIVO", size=7.8, bold=True, rgb=(0.57, 0.25, 0.05))
        pdf.text(
            pdf.MARGIN_X + 10, y - 21,
            "Esta venta corresponde a la etapa preoperativa. El comprobante tributario oficial se emite en SUNAT al iniciar operaciones.",
            size=7.4, rgb=(0.57, 0.25, 0.05),
        )
        y -= 40.0

    # Recuadro de Métodos de Pago (Yape / Plin / Cuenta Bancaria editable)
    mp_lineas = metodos_pago_lineas(cfg)
    if mp_lineas:
        mp_box_h = 20.0 + (len(mp_lineas) * 13.0)
        if y - mp_box_h < 68.0:
            pdf.new_page()
            y = pdf.y
        pdf.rect(pdf.MARGIN_X, y - mp_box_h + 6.0, w_content, mp_box_h, fill_rgb=soft_bg, stroke_rgb=border, line_w=0.6)
        pdf.text(pdf.MARGIN_X + 10.0, y - 6.0, "METODOS DE PAGO:", size=7.8, bold=True, rgb=brand_rgb)
        mp_y = y - 19.0
        for lbl, det in mp_lineas:
            pdf.text(pdf.MARGIN_X + 12.0, mp_y, f"{lbl}: {det}"[:105], size=8.0, bold=False, rgb=slate)
            mp_y -= 13.0
        y -= (mp_box_h + 8.0)

    # Pie de página
    y_line = min(y, 72.0) if y >= 72.0 else y
    if y_line < 54.0:
        pdf.new_page()
        y_line = 72.0
    pdf.line(pdf.MARGIN_X, y_line, pdf.MARGIN_X + w_content, y_line, stroke_rgb=border, line_w=0.6, dashed=True)
    y_foot = y_line - 14.0
    pie = str(cfg.get("doc_pie_pagina") or "Gracias por su preferencia.").strip()
    pdf.text(pdf.MARGIN_X, y_foot, pie[:110], size=7.8, rgb=muted)
    pdf.text(
        pdf.MARGIN_X + w_content, 24.0,
        f"Generado por {cfg.get('nombre_comercial') or 'ACQUA Nova'} ERP",
        size=7.0, rgb=muted, align="right",
    )

    return pdf.to_bytes()


def generar_pdf_documento_comercial(cfg: Dict[str, Any], det: Dict[str, Any]) -> bytes:
    """Genera PDF A4 para documentos oficiales: Boleta (03), Factura (01) o Cotización (COT-*)."""
    doc = det["doc"]
    items = det.get("items") or []
    bonos = det.get("items_bonificacion") or []
    tipo_vista = str(det.get("tipo_vista") or "DOCUMENTO").upper()
    total_op_gratuitas = float(det.get("total_op_gratuitas") or 0.0)

    pdf = SimplePDF()
    w_content = pdf.PAGE_W - 2 * pdf.MARGIN_X
    brand_rgb = _hex_to_rgb(str(cfg.get("doc_color") or "#0f2942"))
    slate = (0.06, 0.09, 0.16)
    muted = (0.39, 0.45, 0.55)
    soft_bg = (0.96, 0.97, 0.99)
    border = (0.80, 0.84, 0.88)

    # Cabecera
    hdr_h = 84.0
    hdr_y = pdf.PAGE_H - 36.0 - hdr_h
    pdf.rect(pdf.MARGIN_X, hdr_y, w_content, hdr_h, fill_rgb=brand_rgb)

    pdf.text(pdf.MARGIN_X + 16, hdr_y + 58, cfg.get("nombre_comercial") or "ACQUA Nova", size=17, bold=True, rgb=(1, 1, 1))
    pdf.text(pdf.MARGIN_X + 16, hdr_y + 42, f"{cfg.get('razon_social') or ''}  |  RUC {cfg.get('ruc') or ''}", size=8.5, rgb=(0.90, 0.94, 0.98))
    pdf.text(pdf.MARGIN_X + 16, hdr_y + 29, f"{cfg.get('direccion') or ''}", size=8.0, rgb=(0.82, 0.88, 0.95))
    sub_hdr = str(cfg.get("doc_subtitulo") or "").strip()
    if sub_hdr:
        pdf.text(pdf.MARGIN_X + 16, hdr_y + 16, sub_hdr[:80], size=7.8, rgb=(0.82, 0.88, 0.95))

    box_w = 178.0
    box_h = 62.0
    box_x = pdf.MARGIN_X + w_content - box_w - 12
    box_y = hdr_y + 11.0
    pdf.rect(box_x, box_y, box_w, box_h, fill_rgb=(1, 1, 1), stroke_rgb=border, line_w=0.8)
    cx = box_x + box_w / 2.0
    pdf.text(cx, box_y + 44, tipo_vista, size=8.8, bold=True, rgb=brand_rgb, align="center")
    pdf.text(cx, box_y + 27, str(doc.get("codigo") or ""), size=11.5, bold=True, rgb=slate, align="center")
    pdf.text(cx, box_y + 12, f"Fecha: {doc.get('fecha') or ''}", size=8.0, rgb=muted, align="center")

    y = hdr_y - 18.0

    # Datos cliente
    cli_h = 56.0
    pdf.rect(pdf.MARGIN_X, y - cli_h + 10, w_content, cli_h, fill_rgb=soft_bg, stroke_rgb=border, line_w=0.6)
    lx = pdf.MARGIN_X + 12
    rx = pdf.MARGIN_X + w_content * 0.56
    doc_num = str(doc.get("doc_num") or "").strip()
    doc_lbl = "RUC" if str(doc.get("doc_tipo") or "") == "6" else "DNI"
    pdf.text(lx, y - 4, f"Cliente: {doc.get('cliente') or '-'}", size=9.0, bold=True, rgb=slate)
    pdf.text(rx, y - 4, f"Documento: {doc_lbl + ' ' + doc_num if doc_num else '-'}", size=8.8, rgb=slate)
    entrega_txt = "Recojo en planta" if doc.get("es_recojo_planta") else f"{doc.get('direccion') or '-'} ({doc.get('zona') or 'General'})"
    pdf.text(lx, y - 20, f"Entrega: {entrega_txt[:56]}", size=8.4, rgb=slate)
    pdf.text(rx, y - 20, f"Telefono: {doc.get('telefono') or '-'}", size=8.4, rgb=slate)
    if tipo_vista == "COTIZACION":
        pdf.text(lx, y - 36, f"Vigencia: {doc.get('vigencia_dias') or 7} dias calendario", size=8.0, rgb=muted)
    elif doc.get("medio_pago"):
        pdf.text(lx, y - 36, f"Medio de pago: {doc.get('medio_pago')}", size=8.0, rgb=muted)

    y -= (cli_h + 10.0)

    # Tabla ítems
    tbl_hdr_h = 22.0
    col_cant = pdf.MARGIN_X + 10
    col_desc = pdf.MARGIN_X + 54
    col_afec = pdf.MARGIN_X + w_content - 196
    col_pu = pdf.MARGIN_X + w_content - 86
    col_sub = pdf.MARGIN_X + w_content - 10

    def draw_header_row(yy: float) -> float:
        pdf.rect(pdf.MARGIN_X, yy - tbl_hdr_h + 6, w_content, tbl_hdr_h, fill_rgb=(0.93, 0.95, 0.98), stroke_rgb=border, line_w=0.6)
        pdf.text(col_cant, yy - 8, "CANT.", size=7.8, bold=True, rgb=slate)
        pdf.text(col_desc, yy - 8, "DESCRIPCION", size=7.8, bold=True, rgb=slate)
        pdf.text(col_afec, yy - 8, "AFECTACION", size=7.5, bold=True, rgb=slate)
        pdf.text(col_pu, yy - 8, "P. UNIT.", size=7.8, bold=True, rgb=slate, align="right")
        pdf.text(col_sub, yy - 8, "SUBTOTAL", size=7.8, bold=True, rgb=slate, align="right")
        return yy - tbl_hdr_h - 8.0

    y = draw_header_row(y)
    pdf.y = y

    for it in items:
        if pdf.y < 140.0:
            pdf.new_page()
            pdf.y = draw_header_row(pdf.y)
        yy = pdf.y
        pdf.text(col_cant, yy, str(it.get("cantidad") or 0), size=8.8, bold=True, rgb=slate)
        nom = str(it.get("nombre_prod") or it.get("producto") or "")[:46]
        pdf.text(col_desc, yy, nom, size=8.8, bold=True, rgb=slate)
        pdf.text(col_afec, yy, "10 Gravado IGV", size=7.6, rgb=muted)
        pdf.text(col_pu, yy, _fmt_soles(it.get("precio_unit")), size=8.6, rgb=slate, align="right")
        pdf.text(col_sub, yy, _fmt_soles(it.get("subtotal")), size=8.8, bold=True, rgb=slate, align="right")
        row_h = 16.0
        if cfg.get("doc_mostrar_lotes") == "1" and it.get("lote_codigo"):
            pdf.text(col_desc, yy - 10, f"Lote: {it['lote_codigo']} (Venc: {it.get('lote_venc') or '-'})", size=7.2, rgb=muted)
            row_h = 24.0
        pdf.line(pdf.MARGIN_X, yy - row_h + 6, pdf.MARGIN_X + w_content, yy - row_h + 6, stroke_rgb=border, line_w=0.4)
        pdf.y = yy - row_h

    # Bonificaciones gratuitas (LEYENDA 1002)
    if cfg.get("doc_mostrar_bonos") == "1" and bonos:
        for b in bonos:
            if pdf.y < 140.0:
                pdf.new_page()
                pdf.y = draw_header_row(pdf.y)
            yy = pdf.y
            pdf.rect(pdf.MARGIN_X, yy - 14, w_content, 24, fill_rgb=(1.0, 0.98, 0.92))
            pdf.text(col_cant, yy - 2, str(b.get("cantidad") or 0), size=8.6, bold=True, rgb=(0.57, 0.25, 0.05))
            bnom = f"{b.get('nombre_prod') or ''} - BONIFICACION COMERCIAL"[:46]
            pdf.text(col_desc, yy - 2, bnom, size=8.2, bold=True, rgb=(0.57, 0.25, 0.05))
            pdf.text(col_desc, yy - 11, str(b.get("detalle_origen") or "")[:50], size=6.9, rgb=muted)
            pdf.text(col_afec, yy - 2, f"Cod. {b.get('tipo_afectacion_igv') or '15'} Gratuito", size=7.2, rgb=(0.57, 0.25, 0.05))
            pdf.text(col_pu, yy - 2, f"Ref {_fmt_soles(b.get('valor_ref_unit'))}", size=7.6, rgb=(0.57, 0.25, 0.05), align="right")
            pdf.text(col_sub, yy - 2, "S/ 0.00", size=8.4, bold=True, rgb=(0.57, 0.25, 0.05), align="right")
            pdf.y = yy - 26.0

    y = pdf.y - 12.0
    if y < 160.0:
        pdf.new_page()
        y = pdf.y

    # Leyenda 1002 + Totales
    if cfg.get("doc_mostrar_bonos") == "1" and bonos:
        pdf.rect(pdf.MARGIN_X, y - 34, w_content * 0.52, 40, fill_rgb=(1.0, 0.98, 0.92), stroke_rgb=(0.85, 0.65, 0.13), line_w=0.6)
        pdf.text(pdf.MARGIN_X + 8, y - 8, "LEYENDA 1002 (SUNAT UBL 2.1)", size=7.4, bold=True, rgb=(0.57, 0.25, 0.05))
        pdf.wrap_text(
            pdf.MARGIN_X + 8, y - 18,
            "TRANSFERENCIA GRATUITA DE UN BIEN Y/O SERVICIO PRESTADO GRATUITAMENTE.",
            w_content * 0.49, size=6.9, line_h=9.0, rgb=(0.57, 0.25, 0.05),
        )

    tot_w = 218.0
    tot_x = pdf.MARGIN_X + w_content - tot_w
    ty = y
    if float(doc.get("descuento_monto") or 0) > 0:
        pdf.text(tot_x, ty, "Descuento Fidelidad:", size=8.4, rgb=(0.71, 0.33, 0.04))
        pdf.text(tot_x + tot_w - 6, ty, f"- {_fmt_soles(doc['descuento_monto'])}", size=8.4, rgb=(0.71, 0.33, 0.04), align="right")
        ty -= 13.0
    pdf.text(tot_x, ty, "Op. Gravada (Base):", size=8.6, rgb=muted)
    pdf.text(tot_x + tot_w - 6, ty, _fmt_soles(doc.get("base")), size=8.6, rgb=slate, align="right")
    ty -= 13.0
    pdf.text(tot_x, ty, "IGV (18%):", size=8.6, rgb=muted)
    pdf.text(tot_x + tot_w - 6, ty, _fmt_soles(doc.get("igv")), size=8.6, rgb=slate, align="right")
    ty -= 13.0
    if cfg.get("doc_mostrar_bonos") == "1" and total_op_gratuitas > 0:
        pdf.text(tot_x, ty, "Op. Gratuitas (Ref.):", size=8.3, rgb=(0.57, 0.25, 0.05))
        pdf.text(tot_x + tot_w - 6, ty, _fmt_soles(total_op_gratuitas), size=8.3, rgb=(0.57, 0.25, 0.05), align="right")
        ty -= 14.0

    pdf.rect(tot_x - 4, ty - 7, tot_w + 4, 22, fill_rgb=soft_bg, stroke_rgb=brand_rgb, line_w=0.9)
    pdf.text(tot_x + 4, ty + 1, "TOTAL A PAGAR:", size=9.6, bold=True, rgb=brand_rgb)
    pdf.text(tot_x + tot_w - 6, ty + 1, _fmt_soles(doc.get("total")), size=10.2, bold=True, rgb=brand_rgb, align="right")

    y_foot = min(ty - 36.0, 96.0)
    y_foot = max(56.0, y_foot)
    pdf.line(pdf.MARGIN_X, y_foot + 14.0, pdf.MARGIN_X + w_content, y_foot + 14.0, stroke_rgb=border, line_w=0.6, dashed=True)
    cuentas_com = str(cfg.get("doc_cuentas_pago") or "").strip() or resumen_metodos_pago_texto(cfg)
    if cuentas_com:
        pdf.text(pdf.MARGIN_X, y_foot, f"Cuentas de Pago: {cuentas_com[:95]}", size=7.8, bold=True, rgb=slate)
        y_foot -= 12.0
    if tipo_vista == "COTIZACION" and cfg.get("doc_terminos_cot"):
        pdf.text(pdf.MARGIN_X, y_foot, f"Condiciones: {str(cfg['doc_terminos_cot'])[:95]}", size=7.6, rgb=muted)
        y_foot -= 12.0
    if doc.get("observaciones"):
        pdf.text(pdf.MARGIN_X, y_foot, f"Obs.: {str(doc['observaciones'])[:95]}", size=7.6, rgb=muted)
        y_foot -= 12.0
    if cfg.get("doc_pie_pagina"):
        pdf.text(pdf.MARGIN_X, max(28.0, y_foot), str(cfg["doc_pie_pagina"])[:105], size=7.5, rgb=muted)

    return pdf.to_bytes()


def construir_doc_data_hielo(
    cfg: Dict[str, Any],
    venta: Dict[str, Any],
    formato: str = "NOTA",
    oficial_codigo: str = "",
) -> Dict[str, Any]:
    """Estructura JSON unificada para renderizar Nota de Pedido / Boleta / Factura de Hielo a PNG."""
    fmt = (formato or venta.get("tipo_comprobante") or "NOTA").strip().upper()
    if fmt in ("01", "FACTURA"):
        fmt = "FACTURA"
    elif fmt in ("03", "BOLETA"):
        fmt = "BOLETA"
    else:
        fmt = "NOTA"

    es_anul = int(venta.get("anulada") or 0) == 1
    es_prog = (not es_anul) and ((venta.get("estado_entrega") or "ENTREGADO").upper() == "PROGRAMADO")
    es_preop = (venta.get("periodo_contable") or "PREOPERATIVO").upper() != "OPERATIVO"
    tiene_oficial = bool(oficial_codigo)
    cod_np = codigo_nota_pedido_hielo(venta)

    if fmt == "FACTURA":
        titulo_doc = "FACTURA ELECTRÓNICA" if tiene_oficial else "FACTURA (REFERENCIAL)"
        codigo_doc = oficial_codigo or f"PRE-F-{cod_np}"
    elif fmt == "BOLETA":
        titulo_doc = "BOLETA DE VENTA" if tiene_oficial else "BOLETA (REFERENCIAL)"
        codigo_doc = oficial_codigo or f"PRE-B-{cod_np}"
    else:
        titulo_doc = "NOTA DE PEDIDO HIELO"
        codigo_doc = cod_np

    if es_anul:
        estado_badge, estado_texto = "ANULADA", "ESTADO: ANULADA"
    elif es_prog:
        estado_badge, estado_texto = "PROGRAMADO", "PEDIDO PROGRAMADO · PENDIENTE DE ENTREGA"
    else:
        estado_badge, estado_texto = "ENTREGADO", "ESTADO: ENTREGADO"

    dni_raw = str(venta.get("dni") or "").strip()
    doc_label = "RUC" if len(dni_raw) == 11 and dni_raw.isdigit() else "DNI/Doc."
    sede_txt = str(venta.get("sede_nombre") or "").strip()
    dist_txt = str(venta.get("distrito") or "Ancón").strip()
    ubicacion = f"{dist_txt} — {sede_txt}" if sede_txt else dist_txt

    if es_prog:
        ent_lbl = "Entrega programada"
        ent_val = f"{venta.get('fecha_entrega_programada') or venta.get('fecha') or ''} {venta.get('hora_entrega_programada') or ''}".strip()
    else:
        ent_lbl = "Fecha entrega"
        ent_val = str(venta.get("fecha_entrega_real") or venta.get("fecha") or "")

    prod_cod = str(venta.get("producto") or "")
    prod_lbl = (
        "Hielo bolsa 1.5 kg (cubos cristalinos)"
        if prod_cod == "ICE15KG"
        else ("Hielo bolsa 3 kg (cubos cristalinos)" if prod_cod == "ICE3KG" else prod_cod)
    )
    qty = int(venta.get("cantidad") or 0)
    pu = float(venta.get("precio_unit") or 0.0)
    sub = float(venta.get("subtotal") or (qty * pu))
    bono = int(venta.get("bonificacion") or 0)
    deliv = float(venta.get("delivery_cobrado") or 0.0)
    total = float(venta.get("total") or (sub + deliv))
    pagado = float(venta.get("pagado") or 0.0)
    saldo = 0.0 if es_anul else max(0.0, round(total - pagado, 2))

    items_out: List[Dict[str, Any]] = [
        {"cantidad": qty, "descripcion": prod_lbl, "detalle": "", "p_unit": round(pu, 2), "importe": round(sub, 2), "es_bono": False}
    ]
    if bono > 0:
        items_out.append({
            "cantidad": bono,
            "descripcion": f"BONIFICACIÓN: {prod_lbl}",
            "detalle": "Gratis por volumen",
            "p_unit": 0.0,
            "importe": 0.0,
            "es_bono": True,
        })
    if deliv > 0:
        items_out.append({
            "cantidad": 1,
            "descripcion": f"Delivery / envío ({dist_txt})",
            "detalle": "",
            "p_unit": round(deliv, 2),
            "importe": round(deliv, 2),
            "es_bono": False,
        })

    mostrar_igv = fmt in ("BOLETA", "FACTURA")
    base = round(total / (1.0 + IGV_RATE), 2) if mostrar_igv else 0.0
    igv = round(total - base, 2) if mostrar_igv else 0.0
    es_ref_preop = bool(mostrar_igv and not tiene_oficial and es_preop)
    leyenda = (
        "DOCUMENTO REFERENCIAL PREOPERATIVO: Sin efecto tributario hasta el inicio oficial en SUNAT."
        if es_ref_preop else ""
    )

    return {
        "brand_color": str(cfg.get("doc_color") or "#0f2942"),
        "nombre_comercial": str(cfg.get("nombre_comercial") or "ACQUA Nova"),
        "razon_social": str(cfg.get("razon_social") or ""),
        "ruc": str(cfg.get("ruc") or ""),
        "direccion": str(cfg.get("direccion") or ""),
        "telefono": str(cfg.get("whatsapp_empresa") or cfg.get("telefono") or "981190707"),
        "registro_sanitario": str(cfg.get("registro_sanitario") or "-"),
        "titulo_doc": titulo_doc,
        "codigo_doc": codigo_doc,
        "fecha": str(venta.get("fecha") or ""),
        "estado_badge": estado_badge,
        "estado_texto": estado_texto,
        "es_referencial_preop": es_ref_preop,
        "cliente": str(venta.get("cliente_nombre") or "Clientes varios"),
        "doc_label": doc_label,
        "doc_num": dni_raw or "-",
        "ubicacion": ubicacion,
        "telefono_cliente": str(venta.get("telefono") or "-"),
        "entrega_label": ent_lbl,
        "entrega_valor": ent_val,
        "medio_pago": str(venta.get("medio_pago") or "EFECTIVO"),
        "items": items_out,
        "mostrar_igv": mostrar_igv,
        "descuento_monto": 0.0,
        "base": base,
        "igv": igv,
        "op_gratuitas": 0.0,
        "total": round(total, 2),
        "mostrar_pagos_venta": True,
        "pagado_label": "Adelanto pagado" if es_prog else "Monto pagado",
        "pagado": round(pagado, 2),
        "saldo": saldo,
        "observaciones": str(venta.get("observaciones") or "").strip(),
        "leyenda": leyenda,
        "metodos_pago": [{"label": lbl, "value": det} for lbl, det in metodos_pago_lineas(cfg)],
        "pie_pagina": str(cfg.get("doc_pie_pagina") or "Gracias por su preferencia.").strip(),
    }


def construir_doc_data_comercial(cfg: Dict[str, Any], det: Dict[str, Any]) -> Dict[str, Any]:
    """Estructura JSON unificada para renderizar Boleta / Factura / Cotización oficial a PNG."""
    doc = det["doc"]
    items = det.get("items") or []
    bonos = det.get("items_bonificacion") or []
    tipo_vista = str(det.get("tipo_vista") or "DOCUMENTO").upper()
    total_op_gratuitas = float(det.get("total_op_gratuitas") or 0.0)

    doc_num = str(doc.get("doc_num") or "").strip()
    doc_label = "RUC" if str(doc.get("doc_tipo") or "") == "6" else "DNI"
    entrega_val = "Recojo en planta" if doc.get("es_recojo_planta") else f"{doc.get('direccion') or '-'} ({doc.get('zona') or 'General'})"
    if tipo_vista == "COTIZACION":
        ent_lbl = "Vigencia"
        ent_info = f"{doc.get('vigencia_dias') or 7} días calendario"
        estado_badge, estado_texto = "COTIZACION", f"COTIZACIÓN · VIGENCIA {doc.get('vigencia_dias') or 7} DÍAS"
    else:
        ent_lbl = "Medio de pago"
        ent_info = str(doc.get("medio_pago") or "-")
        estado_badge, estado_texto = "ENTREGADO", f"{tipo_vista} EMITIDA"

    items_out: List[Dict[str, Any]] = []
    for it in items:
        det_ln = ""
        if cfg.get("doc_mostrar_lotes") == "1" and it.get("lote_codigo"):
            det_ln = f"Lote: {it['lote_codigo']} (Venc: {it.get('lote_venc') or '-'})"
        items_out.append({
            "cantidad": int(it.get("cantidad") or 0),
            "descripcion": str(it.get("nombre_prod") or it.get("producto") or ""),
            "detalle": det_ln,
            "p_unit": round(float(it.get("precio_unit") or 0.0), 2),
            "importe": round(float(it.get("subtotal") or 0.0), 2),
            "es_bono": False,
        })

    leyenda = ""
    if cfg.get("doc_mostrar_bonos") == "1" and bonos:
        for b in bonos:
            items_out.append({
                "cantidad": int(b.get("cantidad") or 0),
                "descripcion": f"{b.get('nombre_prod') or ''} — BONIFICACIÓN COMERCIAL",
                "detalle": str(b.get("detalle_origen") or f"Cód. {b.get('tipo_afectacion_igv') or '15'} Op. Gratuita"),
                "p_unit": round(float(b.get("valor_ref_unit") or 0.0), 2),
                "importe": 0.0,
                "es_bono": True,
            })
        leyenda = "LEYENDA 1002 (SUNAT UBL 2.1): TRANSFERENCIA GRATUITA DE UN BIEN Y/O SERVICIO PRESTADO GRATUITAMENTE."

    mp_list = [{"label": lbl, "value": det_mp} for lbl, det_mp in metodos_pago_lineas(cfg)]
    return {
        "brand_color": str(cfg.get("doc_color") or "#0f2942"),
        "nombre_comercial": str(cfg.get("nombre_comercial") or "ACQUA Nova"),
        "razon_social": str(cfg.get("razon_social") or ""),
        "ruc": str(cfg.get("ruc") or ""),
        "direccion": str(cfg.get("direccion") or ""),
        "telefono": str(cfg.get("whatsapp_empresa") or cfg.get("telefono") or "981190707"),
        "registro_sanitario": str(cfg.get("registro_sanitario") or "-"),
        "titulo_doc": tipo_vista,
        "codigo_doc": str(doc.get("codigo") or ""),
        "fecha": str(doc.get("fecha") or ""),
        "estado_badge": estado_badge,
        "estado_texto": estado_texto,
        "es_referencial_preop": False,
        "cliente": str(doc.get("cliente") or "-"),
        "doc_label": doc_label,
        "doc_num": doc_num or "-",
        "ubicacion": entrega_val,
        "telefono_cliente": str(doc.get("telefono") or "-"),
        "entrega_label": ent_lbl,
        "entrega_valor": ent_info,
        "medio_pago": str(doc.get("medio_pago") or "-"),
        "items": items_out,
        "mostrar_igv": True,
        "descuento_monto": round(float(doc.get("descuento_monto") or 0.0), 2),
        "base": round(float(doc.get("base") or 0.0), 2),
        "igv": round(float(doc.get("igv") or 0.0), 2),
        "op_gratuitas": round(total_op_gratuitas, 2) if cfg.get("doc_mostrar_bonos") == "1" else 0.0,
        "total": round(float(doc.get("total") or 0.0), 2),
        "mostrar_pagos_venta": False,
        "pagado_label": "",
        "pagado": 0.0,
        "saldo": 0.0,
        "observaciones": str(doc.get("observaciones") or "").strip(),
        "leyenda": leyenda,
        "metodos_pago": mp_list,
        "pie_pagina": str(cfg.get("doc_pie_pagina") or "Gracias por su preferencia.").strip(),
    }


def generar_pdf_resumen_mensual(datos: Dict[str, Any]) -> bytes:
    """Genera un Resumen Ejecutivo Mensual en PDF A4 (puro Python, cero dependencias)."""
    pdf = SimplePDF()
    emp = datos.get("empresa") or {}
    kp = datos.get("kpis") or {}
    cob = datos.get("cobros_por_medio") or {}
    st_h = datos.get("stock_hielo") or {}
    per = str(datos.get("periodo") or "")
    fase = str(datos.get("fase") or "TODOS")
    generado = str(datos.get("generado_en") or "")

    navy = (0.059, 0.161, 0.259)
    teal = (0.055, 0.455, 0.565)
    sky_bg = (0.941, 0.976, 1.000)
    slate_bg = (0.973, 0.980, 0.988)
    border = (0.800, 0.840, 0.880)
    green = (0.020, 0.588, 0.412)
    red = (0.741, 0.110, 0.110)
    amber = (0.706, 0.325, 0.035)
    muted = (0.392, 0.455, 0.545)
    dark = (0.060, 0.090, 0.160)

    x0 = pdf.MARGIN_X
    cw = pdf.PAGE_W - 2 * x0

    # Encabezado ejecutivo
    pdf.rect(x0, pdf.PAGE_H - 96, cw, 62, fill_rgb=navy)
    pdf.text(x0 + 14, pdf.PAGE_H - 54, f"RESUMEN EJECUTIVO MENSUAL  |  {emp.get('nombre_comercial', 'ACQUA Nova')}", size=13, bold=True, rgb=(1, 1, 1))
    pdf.text(
        x0 + 14, pdf.PAGE_H - 70,
        f"{emp.get('razon_social', '')}  ·  RUC {emp.get('ruc', '-')}  ·  Periodo: {per}  ·  Fase: {fase}",
        size=8.3, rgb=(0.82, 0.91, 0.99),
    )
    pdf.text(x0 + 14, pdf.PAGE_H - 83, f"Emitido: {generado}  ·  Modo actual: {emp.get('modo_operacion', 'PREOPERATIVO')}", size=7.5, rgb=(0.70, 0.84, 0.96))
    pdf.y = pdf.PAGE_H - 110

    # KPI Cards (2 filas x 3)
    pdf.text(x0, pdf.y, "1. INDICADORES PRINCIPALES DEL MES", size=9.5, bold=True, rgb=teal)
    pdf.y -= 10
    card_w = (cw - 16) / 3.0
    card_h = 42.0
    cards_row1 = [
        ("VENTAS HIELO (PEDIDOS)", _fmt_soles(kp.get("ventas_hielo_total", 0)), f"{kp.get('pedidos_count', 0)} pedido(s) activos", dark, sky_bg),
        ("INGRESOS COBRADOS", _fmt_soles(kp.get("total_ingresos_consolidado", 0)), f"Hielo: {_fmt_soles(kp.get('cobrado_hielo', 0))}", green, slate_bg),
        ("EGRESOS TOTALES", _fmt_soles(kp.get("total_egresos_consolidado", 0)), f"Hielo: {_fmt_soles(kp.get('gastos_hielo', 0))} · SUNAT: {_fmt_soles(kp.get('compras_oficiales', 0))}", red, slate_bg),
    ]
    neto = float(kp.get("flujo_neto_consolidado") or 0.0)
    cards_row2 = [
        ("FLUJO NETO DEL MES", _fmt_soles(neto), "Ingresos cobrados - Egresos", green if neto >= 0 else red, sky_bg),
        ("POR COBRAR (HIELO)", _fmt_soles(kp.get("por_cobrar_hielo", 0)), f"Saldo caja anual: {_fmt_soles(kp.get('saldo_caja_anual', 0))}", amber, slate_bg),
        ("BOLSAS VEND. / PROD.", f"{kp.get('bolsas_15kg_vend', 0)} / {kp.get('bolsas_15kg_prod', 0)} (1.5k)", f"3kg: {kp.get('bolsas_3kg_vend', 0)} vend. / {kp.get('bolsas_3kg_prod', 0)} prod.", teal, slate_bg),
    ]
    for row_cards in (cards_row1, cards_row2):
        y_top = pdf.y
        for i, (lbl, val, sub, col_rgb, bg_rgb) in enumerate(row_cards):
            cx = x0 + i * (card_w + 8)
            pdf.rect(cx, y_top - card_h, card_w, card_h, fill_rgb=bg_rgb, stroke_rgb=border, line_w=0.6)
            pdf.text(cx + 8, y_top - 12, lbl, size=6.6, bold=True, rgb=muted)
            pdf.text(cx + 8, y_top - 26, val, size=11.0, bold=True, rgb=col_rgb)
            pdf.text(cx + 8, y_top - 36.5, sub, size=6.5, rgb=muted)
        pdf.y -= (card_h + 7)

    # 2. Cobros por medio de pago
    pdf.y -= 6
    pdf.text(x0, pdf.y, "2. DESGLOSE DE COBROS POR MEDIO DE PAGO", size=9.5, bold=True, rgb=teal)
    pdf.y -= 8
    y_tb = pdf.y
    pdf.rect(x0, y_tb - 16, cw, 16, fill_rgb=navy)
    pdf.text(x0 + 8, y_tb - 11, "Medio de Pago", size=7.8, bold=True, rgb=(1, 1, 1))
    pdf.text(x0 + cw - 8, y_tb - 11, "Monto Cobrado (S/)", size=7.8, bold=True, rgb=(1, 1, 1), align="right")
    pdf.y -= 16
    medios_rows = [
        ("Efectivo", float(cob.get("EFECTIVO") or 0.0)),
        ("Yape", float(cob.get("YAPE") or 0.0)),
        ("Plin", float(cob.get("PLIN") or 0.0)),
        ("Transferencia Bancaria", float(cob.get("TRANSFERENCIA") or 0.0)),
    ]
    if float(cob.get("YAPE_PLIN") or 0.0) > 0:
        medios_rows.append(("Yape / Plin (histórico)", float(cob.get("YAPE_PLIN") or 0.0)))
    for idx, (m_lbl, m_val) in enumerate(medios_rows):
        pdf.ensure_space(16)
        bg = slate_bg if idx % 2 == 0 else (1, 1, 1)
        pdf.rect(x0, pdf.y - 14, cw, 14, fill_rgb=bg, stroke_rgb=border, line_w=0.4)
        pdf.text(x0 + 8, pdf.y - 10, m_lbl, size=8.0, rgb=dark)
        pdf.text(x0 + cw - 8, pdf.y - 10, _fmt_soles(m_val), size=8.0, bold=True, rgb=dark, align="right")
        pdf.y -= 14

    # 3. Stock actual y costos de producción
    pdf.y -= 14
    pdf.ensure_space(80)
    pdf.text(x0, pdf.y, "3. STOCK ACTUAL, CAPACIDAD Y COSTO TÉCNICO POR BOLSA", size=9.5, bold=True, rgb=teal)
    pdf.y -= 10
    s15 = st_h.get("ICE15KG") or {}
    s30 = st_h.get("ICE3KG") or {}
    info_lines = [
        f"Hielo 1.5 kg: {s15.get('stock_actual', 0)} físico  |  {s15.get('stock_reservado', 0)} reserv.  |  {s15.get('stock_disponible', 0)} libre  |  Costo est.: {_fmt_soles(kp.get('costo_tec_15', 0))}/bol.",
        f"Hielo 3.0 kg: {s30.get('stock_actual', 0)} físico  |  {s30.get('stock_reservado', 0)} reserv.  |  {s30.get('stock_disponible', 0)} libre  |  Costo est.: {_fmt_soles(kp.get('costo_tec_30', 0))}/bol.",
        f"Capacidad operativa: {kp.get('cap_real_kg_dia', 89)} kg/día  |  Uso estimado del mes: {kp.get('uso_capacidad_pct', 0):.1f}%  |  Tandas registradas: {kp.get('producciones_count', 0)}",
    ]
    for ln in info_lines:
        pdf.text(x0 + 4, pdf.y, f"- {ln}", size=8.0, rgb=dark)
        pdf.y -= 12

    alertas = datos.get("alertas_stock") or []
    if alertas:
        pdf.y -= 2
        for al in alertas[:3]:
            pdf.ensure_space(16)
            pdf.rect(x0, pdf.y - 14, cw, 14, fill_rgb=(0.996, 0.949, 0.949), stroke_rgb=red, line_w=0.4)
            pdf.text(x0 + 6, pdf.y - 10, f"ALERTA: {al.get('mensaje', '')[:95]}", size=7.5, bold=True, rgb=red)
            pdf.y -= 16

    # 4. Gastos por categoría (Top 8)
    top_g = (datos.get("top_categorias_gasto") or [])[:8]
    pdf.y -= 12
    pdf.ensure_space(50)
    pdf.text(x0, pdf.y, "4. PRINCIPALES CATEGORÍAS DE GASTO", size=9.5, bold=True, rgb=teal)
    pdf.y -= 8
    pdf.rect(x0, pdf.y - 15, cw, 15, fill_rgb=navy)
    pdf.text(x0 + 8, pdf.y - 10.5, "Categoría", size=7.8, bold=True, rgb=(1, 1, 1))
    pdf.text(x0 + cw - 8, pdf.y - 10.5, "Total (S/)", size=7.8, bold=True, rgb=(1, 1, 1), align="right")
    pdf.y -= 15
    if not top_g:
        pdf.rect(x0, pdf.y - 14, cw, 14, fill_rgb=(1, 1, 1), stroke_rgb=border, line_w=0.4)
        pdf.text(x0 + 8, pdf.y - 10, "Sin gastos registrados en este periodo.", size=7.8, rgb=muted)
        pdf.y -= 14
    else:
        for idx, cg in enumerate(top_g):
            pdf.ensure_space(15)
            bg = slate_bg if idx % 2 == 0 else (1, 1, 1)
            pdf.rect(x0, pdf.y - 14, cw, 14, fill_rgb=bg, stroke_rgb=border, line_w=0.4)
            pdf.text(x0 + 8, pdf.y - 10, str(cg.get("categoria") or "")[:65], size=7.8, rgb=dark)
            pdf.text(x0 + cw - 8, pdf.y - 10, _fmt_soles(cg.get("monto") or 0), size=7.8, bold=True, rgb=red, align="right")
            pdf.y -= 14

    # 5. Producciones con horario (últimas 10)
    prods = (datos.get("producciones") or [])[:10]
    pdf.y -= 12
    pdf.ensure_space(55)
    pdf.text(x0, pdf.y, f"5. PRODUCCIONES REGISTRADAS ({len(datos.get('producciones') or [])})", size=9.5, bold=True, rgb=teal)
    pdf.y -= 8
    pdf.rect(x0, pdf.y - 15, cw, 15, fill_rgb=navy)
    pdf.text(x0 + 6, pdf.y - 10.5, "Fecha", size=7.5, bold=True, rgb=(1, 1, 1))
    pdf.text(x0 + 68, pdf.y - 10.5, "Producto", size=7.5, bold=True, rgb=(1, 1, 1))
    pdf.text(x0 + 135, pdf.y - 10.5, "Cant.", size=7.5, bold=True, rgb=(1, 1, 1))
    pdf.text(x0 + 185, pdf.y - 10.5, "Horario (Inicio -> Fin)", size=7.5, bold=True, rgb=(1, 1, 1))
    pdf.text(x0 + cw - 6, pdf.y - 10.5, "Duración / Rend.", size=7.5, bold=True, rgb=(1, 1, 1), align="right")
    pdf.y -= 15
    if not prods:
        pdf.rect(x0, pdf.y - 14, cw, 14, fill_rgb=(1, 1, 1), stroke_rgb=border, line_w=0.4)
        pdf.text(x0 + 8, pdf.y - 10, "Sin tandas de producción registradas en este mes.", size=7.8, rgb=muted)
        pdf.y -= 14
    else:
        for idx, pm in enumerate(prods):
            pdf.ensure_space(15)
            bg = slate_bg if idx % 2 == 0 else (1, 1, 1)
            pdf.rect(x0, pdf.y - 14, cw, 14, fill_rgb=bg, stroke_rgb=border, line_w=0.4)
            prod_lbl = "1.5 kg" if pm.get("producto") == "ICE15KG" else ("3 kg" if pm.get("producto") == "ICE3KG" else str(pm.get("producto") or ""))
            if pm.get("tiene_horario"):
                hor = f"{pm.get('fecha_inicio') or pm.get('fecha')} {pm.get('hora_inicio') or '--:--'} -> {pm.get('fecha_fin') or pm.get('fecha')} {pm.get('hora_fin') or '--:--'}"
            else:
                hor = "Sin horario"
            rend = str(pm.get("duracion_texto") or "-")
            bph = float(pm.get("bolsas_por_hora") or 0.0)
            if bph > 0:
                rend = f"{rend} ({bph:.1f} b/h)"
            pdf.text(x0 + 6, pdf.y - 10, str(pm.get("fecha") or ""), size=7.4, rgb=dark)
            pdf.text(x0 + 68, pdf.y - 10, prod_lbl, size=7.4, rgb=dark)
            pdf.text(x0 + 135, pdf.y - 10, f"+{pm.get('cantidad', 0)}", size=7.4, bold=True, rgb=green)
            pdf.text(x0 + 185, pdf.y - 10, hor[:42], size=7.2, rgb=dark)
            pdf.text(x0 + cw - 6, pdf.y - 10, rend, size=7.2, rgb=muted, align="right")
            pdf.y -= 14

    # 6. Top pendientes de cobro
    cxc = (datos.get("por_cobrar") or [])[:10]
    if cxc:
        pdf.y -= 12
        pdf.ensure_space(55)
        pdf.text(x0, pdf.y, f"6. PENDIENTES DE COBRO ({len(datos.get('por_cobrar') or [])})", size=9.5, bold=True, rgb=teal)
        pdf.y -= 8
        pdf.rect(x0, pdf.y - 15, cw, 15, fill_rgb=navy)
        pdf.text(x0 + 6, pdf.y - 10.5, "Fecha", size=7.5, bold=True, rgb=(1, 1, 1))
        pdf.text(x0 + 68, pdf.y - 10.5, "Cliente", size=7.5, bold=True, rgb=(1, 1, 1))
        pdf.text(x0 + 250, pdf.y - 10.5, "Estado", size=7.5, bold=True, rgb=(1, 1, 1))
        pdf.text(x0 + cw - 6, pdf.y - 10.5, "Saldo (S/)", size=7.5, bold=True, rgb=(1, 1, 1), align="right")
        pdf.y -= 15
        for idx, item in enumerate(cxc):
            pdf.ensure_space(15)
            bg = slate_bg if idx % 2 == 0 else (1, 1, 1)
            pdf.rect(x0, pdf.y - 14, cw, 14, fill_rgb=bg, stroke_rgb=border, line_w=0.4)
            pdf.text(x0 + 6, pdf.y - 10, str(item.get("fecha") or ""), size=7.4, rgb=dark)
            pdf.text(x0 + 68, pdf.y - 10, str(item.get("cliente") or "")[:36], size=7.4, rgb=dark)
            pdf.text(x0 + 250, pdf.y - 10, str(item.get("estado_entrega") or ""), size=7.2, rgb=muted)
            pdf.text(x0 + cw - 6, pdf.y - 10, _fmt_soles(item.get("saldo") or 0), size=7.4, bold=True, rgb=amber, align="right")
            pdf.y -= 14

    # Pie de página en todas las páginas
    for idx_p, cmds in enumerate(pdf._pages, start=1):
        cmds.append(
            f"q 0.5 w 0.80 0.84 0.88 RG {x0:.2f} 28 m {x0 + cw:.2f} 28 l S Q"
        )
        foot = _pdf_text(f"ACQUA Nova ERP · Resumen Mensual {per} ({fase}) · Página {idx_p} de {len(pdf._pages)}")
        cmds.append(f"q 0.39 0.46 0.55 rg BT /F1 7.2 Tf 1 0 0 1 {x0:.2f} 17 Tm ({foot}) Tj ET Q")

    return pdf.to_bytes()
