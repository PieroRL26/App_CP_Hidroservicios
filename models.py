"""
models.py - Catálogos, constantes de negocio y esquemas de validación (Pydantic).

ERP ACQUA Nova · Planta Embotelladora de Agua de Mesa 300 LPH · Ancón, Lima Norte
Régimen MYPE Tributario (RMT) - SUNAT Perú.

Aquí se centralizan TODAS las reglas parametrizables:
  * Presentaciones de producto y Lista de Materiales (BOM)
  * Rangos fisicoquímicos por punto de muestreo (bloqueo sanitario)
  * Límites microbiológicos y VMA de descargas
  * Tipos de documento tributario y su tratamiento IGV / Renta
  * Categorías de gasto (COGS / OPEX) con su cuenta PCGE
"""
from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from pydantic import BaseModel, Field

# =============================================================================
# PARÁMETROS TRIBUTARIOS GENERALES Y VERSIÓN
# =============================================================================
APP_VERSION = "8.3.0"
IGV_RATE = 0.18
CAPACIDAD_LPH = 300.0                 # Capacidad nominal planta OI
ENCARGADOS_CALIDAD = (
    "Supervisor Piero Rondan Lopez",
    "Gerente Cristian Del Rio",
)
CATEGORIAS_PRODUCTO = (
    ("AGUA", "Agua Embotellada", "💧"),
    ("HIELO", "Hielo en Cubos", "🧊"),
    ("FILTROS", "Filtros y Membranas", "🧩"),
    ("INSUMOS_TRATAMIENTO", "Insumos Tratamiento de Agua", "🧪"),
    ("EQUIPOS", "Equipos y Dispensadores", "⚙️"),
    ("ACCESORIOS", "Accesorios y Repuestos", "🔧"),
    ("SERVICIOS", "Servicios y Asesorías", "🛠️"),
    ("OTROS", "Otros Productos", "📦"),
)
CATEGORIAS_PRODUCTO_MAP: Dict[str, Dict[str, str]] = {
    cod: {"nombre": nom, "icono": ic} for cod, nom, ic in CATEGORIAS_PRODUCTO
}
ORIGENES_PRODUCTO: Tuple[Tuple[str, str], ...] = (
    ("PRODUCIDO", "Producido en planta"),
    ("MAQUILA", "Maquila (marca propia)"),
    ("REVENTA", "Reventa / Comercialización"),
    ("SERVICIO", "Servicio técnico / Asesoría"),
)
SUBCATEGORIAS_QUIMICOS: Tuple[Tuple[str, str], ...] = (
    ("PRETRATAMIENTO", "Pretratamiento (Ablandadores / OI)"),
    ("CALDEROS", "Calderos"),
    ("TORRES_ENFRIAMIENTO", "Torres de Enfriamiento"),
    ("CHILLERS", "Chillers (Circuitos Cerrados)"),
    ("CONTROL_MONITOREO", "Control y Monitoreo"),
)
UBICACIONES_HIELO: Tuple[Tuple[str, str], ...] = (
    ("CONGELADORA", "Congeladora 339L"),
    ("CAMARA_FRIO", "Cámara de Frío (Planificada)"),
    ("MAQUINA", "Máquina de Hielo"),
    ("MOVILIDAD", "Movilidad Refrigerada"),
    ("PLANTA", "Planta / Local"),
)
TIPOS_EQUIPO_HIELO: Tuple[Tuple[str, str], ...] = (
    ("MAQUINA_HIELO", "Máquina de Hielo"),
    ("CONGELADORA", "Congeladora / Freezer"),
    ("CAMARA_FRIO", "Cámara de Frío"),
    ("MOVILIDAD_FRIO", "Movilidad Refrigerada"),
    ("FILTRACION_AGUA", "Sistema de Filtración / Pretratamiento"),
    ("OTRO", "Otro equipo de frío"),
)
TIPOS_ADQ_EQUIPO: Tuple[Tuple[str, str], ...] = (
    ("PREOPERATIVO_SIN_FACTURA", "Preoperativo (sin factura)"),
    ("CON_FACTURA_RUC", "Con Factura RUC (crédito fiscal)"),
    ("APORTE_CAPITAL", "Aporte de capital"),
)
ESTADOS_PORTAL_SUNAT: Tuple[str, ...] = ("PENDIENTE_PORTAL", "EMITIDO_PORTAL", "NO_APLICA")
UNIDADES_PRODUCTO = ("und", "bolsa", "bidón", "botella", "kg", "L", "gal", "kit", "caja", "m")
SKU_DEFAULT_MAP: Dict[str, str] = {
    "AGUA10": "AQN-AGUA-10L",
    "BID20C": "AQN-BID-20C",
    "BID20R": "AQN-BID-20R",
    "ICE15KG": "AQN-HIE-15K",
    "ICE3KG": "AQN-HIE-3K",
    "ACC": "AQN-ACC-001",
}
PRODUCTOS_HIELO = ("ICE15KG", "ICE3KG")
GRUPOS_EGRESO: Tuple[Tuple[str, str, str], ...] = (
    ("COGS", "Costos Directos (Producción)", "⚙️"),
    ("OPEX", "Gastos Operativos (Reparto y Admin.)", "🏢"),
    ("INVENTARIO", "Insumos y Almacén", "📦"),
    ("ACTIVO", "Inversiones / Equipos", "🏗️"),
    ("OTROS", "Otros / No Deducible", "📌"),
)
GRUPOS_EGRESO_MAP: Dict[str, Dict[str, str]] = {
    cod: {"nombre": nom, "icono": ic} for cod, nom, ic in GRUPOS_EGRESO
}
CATEGORIAS_GASTO_HIELO_GRUPOS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("COGS", (
        "Energía / Congeladora",
        "Agua / Insumos Producción",
        "Compra de Hielo",
        "Reparto / Mano de Obra",
    )),
    ("OPEX", (
        "Combustible / Movilidad",
        "Publicidad y Marketing",
        "Alquiler / Local",
        "Mantenimiento / Repuestos",
        "Administración / Contabilidad",
    )),
    ("INVENTARIO", (
        "Bolsas y Precintos",
    )),
    ("ACTIVO", (
        "Equipos / Maquinaria / Filtración",
    )),
    ("OTROS", (
        "Otros",
    )),
)
CATEGORIAS_GASTO_HIELO = (
    "Energía / Congeladora",
    "Agua / Insumos Producción",
    "Compra de Hielo",
    "Reparto / Mano de Obra",
    "Combustible / Movilidad",
    "Publicidad y Marketing",
    "Alquiler / Local",
    "Mantenimiento / Repuestos",
    "Administración / Contabilidad",
    "Bolsas y Precintos",
    "Equipos / Maquinaria / Filtración",
    "Otros",
)


def clasificar_grupo_egreso(
    categoria: str = "",
    grupo_compra: str = "",
    item_id: Optional[int] = None,
) -> str:
    """Clasifica cualquier gasto rápido o compra SUNAT en los 5 grupos gerenciales estándar."""
    g_raw = (grupo_compra or "").strip().upper()
    if g_raw:
        if g_raw == "NO_DEDUCIBLE":
            return "OTROS"
        if g_raw in GRUPOS_EGRESO_MAP:
            return g_raw
    if item_id:
        return "INVENTARIO"
    cat = (categoria or "").strip().lower()
    if any(k in cat for k in ("bolsa", "precinto", "envase", "empaque", "inventario", "almac")):
        return "INVENTARIO"
    if any(k in cat for k in ("energ", "luz", "agua / insumo", "compra de hielo", "cogs", "producci", "mano de obra")):
        if "publicidad" not in cat and "admin" not in cat and "planilla administrativa" not in cat:
            return "COGS"
    if any(k in cat for k in ("equipo", "maquin", "cámara", "camara", "congeladora", "activo", "filtraci")):
        return "ACTIVO"
    if any(k in cat for k in ("combustible", "movilidad", "publicidad", "marketing", "alquiler", "local", "mantenimiento", "repuesto", "admin", "contab", "honorario", "licencia", "opex", "seguro", "banco", "servicio")):
        if "publicidad y otros" in cat:
            return "OPEX"
        return "OPEX"
    return "OTROS"
TIPOS_MOV_HIELO = (
    "PRODUCCION",
    "COMPRA_STOCK",
    "AJUSTE_ENTRADA",
    "MERMA",
    "AJUSTE_SALIDA",
)
UMBRAL_BANCARIZACION_PEN = 2000.0     # Ley 28194 (modif. DL 1529): desde S/ 2,000
UMBRAL_BANCARIZACION_USD = 500.0      # o US$ 500
UMBRAL_RETENCION_4TA = 1500.0         # RxH: retención 8% si el recibo supera S/ 1,500
TASA_RETENCION_4TA = 0.08
TASA_1RA_CATEGORIA = 0.05             # Arrendamiento PN (FV 1683): 5% efectivo
UMBRAL_BOLETA_DNI = 700.0             # Boletas > S/ 700 deben identificar al adquirente
LIMITE_BOLETAS_RUS_PCT = 0.06         # Art. 37 LIR: gastos con boletas RUS hasta 6% de compras con factura
LIMITE_BOLETAS_RUS_UIT = 200

# Reglas de pedido mínimo por distrito / sector (7 opciones simplificadas + Recojo en planta)
# Todos son envíos programados; recargo_movilidad = delivery aparte hasta alcanzar minimo_inmediato (envío gratis)
ZONAS_ENTREGA_DEFAULT: List[Tuple[int, str, str, float, float, float]] = [
    # orden, zona, distrito, minimo_ruta (mín. envío prog.), minimo_inmediato (envío gratis desde), recargo_movilidad (delivery aparte)
    (1, "Zona 1 (Local)", "Ancón", 30.00, 50.00, 5.00),
    (2, "Zona 1 (Local)", "Villas de Ancón", 30.00, 50.00, 5.00),
    (3, "Zona 1 (Local)", "Miramar", 30.00, 50.00, 5.00),
    (4, "Zona 2 (Cercana)", "Santa Rosa", 40.00, 70.00, 7.00),
    (5, "Zona 2 (Cercana)", "Arboleda", 40.00, 70.00, 7.00),
    (6, "Zona 3 (Intermedia)", "Puente Piedra", 80.00, 150.00, 12.00),
    (7, "Zona 4 (Consultar)", "Otros distritos (Consultar)", 0.00, 0.00, 0.00),
]

ZONAS = [d for _, _, d, _, _, _ in ZONAS_ENTREGA_DEFAULT] + ["General"]
TURNOS = ["Mañana", "Tarde", "Noche"]
MEDIOS_PAGO_VENTA = ["EFECTIVO", "YAPE", "PLIN", "TRANSFERENCIA", "CREDITO"]
MEDIOS_PAGO_COMPRA = ["TRANSFERENCIA", "DEPOSITO", "YAPE", "PLIN", "TARJETA", "CHEQUE", "EFECTIVO"]
MEDIOS_BANCARIZADOS = {"TRANSFERENCIA", "DEPOSITO", "YAPE", "PLIN", "YAPE_PLIN", "TARJETA", "CHEQUE"}

# =============================================================================
# PRODUCTOS / PRESENTACIONES
# =============================================================================
PRODUCTOS: Dict[str, Dict] = {
    "AGUA10": {"nombre": "Botella Agua 10L", "litros": 10.0, "producible": True, "cuenta_bidones": True,
               "requiere_lote": True, "orden": 1},
    "BID20C": {"nombre": "Bidón 20L Completo (Envase + Recarga)", "litros": 20.0, "producible": True,
               "cuenta_bidones": True, "requiere_lote": True, "orden": 2},
    "BID20R": {"nombre": "Bidón 20L Solo Recarga", "litros": 20.0, "producible": True, "cuenta_bidones": True,
               "requiere_lote": True, "orden": 3},
    "ICE15KG": {"nombre": "Hielo bolsa 1.5 kg", "litros": 0.0, "producible": False,
                "cuenta_bidones": False, "requiere_lote": False, "orden": 4},
    "ICE3KG": {"nombre": "Hielo bolsa 3 kg", "litros": 0.0, "producible": False,
               "cuenta_bidones": False, "requiere_lote": False, "orden": 5},
    "ACC":    {"nombre": "Accesorios (dispensadores / caños)", "litros": 0.0, "producible": False,
               "cuenta_bidones": False, "requiere_lote": False, "orden": 6},
}

# Tarifario BICANAL (26 filas exactas: 5 minoristas + 21 mayoristas CON IGV + bonificación).
# Hielo topado a 50 unid. (1.5 kg) y 25 unid. (3 kg) sin infinito.
TARIFAS_DEFAULT: List[Tuple[str, int, Optional[int], float, int, str]] = [
    # Botella Agua 10L (8 tramos: 1 minorista + 7 mayoristas)
    ("AGUA10", 1, 9, 5.50, 0, ""),
    ("AGUA10", 10, 14, 4.00, 0, ""),
    ("AGUA10", 15, 19, 3.90, 1, "AGUA10"),
    ("AGUA10", 20, 39, 3.80, 1, "AGUA10"),
    ("AGUA10", 40, 59, 3.80, 3, "AGUA10"),
    ("AGUA10", 60, 99, 3.80, 5, "AGUA10"),
    ("AGUA10", 100, 199, 3.80, 9, "AGUA10"),
    ("AGUA10", 200, None, 3.80, 18, "AGUA10"),
    # Bidón 20L Completo (4 tramos: 1 minorista + 3 mayoristas)
    ("BID20C", 1, 4, 25.00, 0, ""),
    ("BID20C", 5, 9, 22.00, 0, ""),
    ("BID20C", 10, 19, 20.00, 1, "AGUA10"),
    ("BID20C", 20, None, 19.50, 2, "AGUA10"),
    # Bidón 20L Solo Recarga (6 tramos: 1 minorista + 5 mayoristas)
    ("BID20R", 1, 4, 11.00, 0, ""),
    ("BID20R", 5, 11, 7.00, 0, ""),
    ("BID20R", 12, 15, 6.50, 0, ""),
    ("BID20R", 16, 19, 6.20, 0, ""),
    ("BID20R", 20, 39, 6.00, 1, "AGUA10"),
    ("BID20R", 40, None, 6.00, 2, "AGUA10"),
    # Hielo bolsa 1.5 kg (4 tramos: 1 minorista + 3 mayoristas, tope 50 unid.)
    ("ICE15KG", 1, 9, 3.50, 0, ""),
    ("ICE15KG", 10, 24, 2.50, 0, ""),
    ("ICE15KG", 25, 49, 2.00, 0, ""),
    ("ICE15KG", 50, 50, 2.00, 1, "ICE15KG"),
    # Hielo bolsa 3 kg (4 tramos: 1 minorista + 3 mayoristas, tope 25 unid. equivalente)
    ("ICE3KG", 1, 4, 6.50, 0, ""),
    ("ICE3KG", 5, 14, 5.00, 0, ""),
    ("ICE3KG", 15, 24, 4.00, 0, ""),
    ("ICE3KG", 25, 25, 4.00, 1, "ICE3KG"),
    # Accesorios
    ("ACC", 1, None, 50.00, 0, ""),
]

# =============================================================================
# INVENTARIO: INSUMOS / ENVASES DE CONSUMO (se gastan o se venden)
# (los bienes durables -flota retornable, dispensadores en comodato, palets-
#  son ACTIVOS FIJOS y viven en la tabla `activos`)
# =============================================================================
ITEMS_DEFAULT = [
    # codigo, nombre, tipo, unidad, stock_minimo, cuenta PCGE
    ("BOT10", "Botella PET 10L (envase nuevo)", "ENVASE", "und", 100, "2611"),
    ("TAPA10", "Tapa Botella 10L (Tapa 2)", "ENVASE", "und", 300, "2611"),
    ("PREC10", "Precinto seguridad Botella 10L (Precinto 2)", "ENVASE", "und", 300, "2611"),
    ("ETIQ10", "Etiqueta Botella 10L DIGESA (Etiqueta 2)", "ENVASE", "und", 300, "2611"),
    ("BID20N", "Bidón policarbonato 20L nuevo (para venta)", "ENVASE", "und", 30, "2611"),
    ("TAPA20", "Tapa Bidón 20L 55mm (Tapa 1)", "ENVASE", "und", 300, "2611"),
    ("PREC20", "Precinto seguridad Bidón 20L (Precinto 1)", "ENVASE", "und", 300, "2611"),
    ("ETIQ20", "Etiqueta Bidón 20L DIGESA (Etiqueta 1)", "ENVASE", "und", 300, "2611"),
    ("CANO20", "Caño / válvula para Bidón 20L", "ENVASE", "und", 50, "2611"),
    ("DET", "Detergente alcalino grado alimentario", "QUIMICO", "L", 5, "2521"),
    ("SAN", "Sanitizante (ácido peracético / cloro grado alim.)", "QUIMICO", "L", 5, "2521"),
    ("AI", "Anti-incrustante para membrana OI", "QUIMICO", "gal", 1, "2521"),
    ("CART2", "Cartucho pulidor 2.5x20 - 2 micras", "REPUESTO", "und", 2, "2524"),
    ("DISPV", "Dispensador / caño para venta (mercadería)", "MERCADERIA", "und", 5, "2011"),
    ("BOLSA_15KG", "Bolsa Hielo 1.5 kg", "EMPAQUE_HIELO", "und", 200, "2611"),
    ("BOLSA_3KG", "Bolsa Hielo 3 kg", "EMPAQUE_HIELO", "und", 100, "2611"),
    ("PRECINTO_HIELO", "Precinto / Zunchillo Hielo", "EMPAQUE_HIELO", "und", 300, "2611"),
]

# BOM: unidades de insumo por unidad producida (diferenciado 20L vs 10L)
BOM: Dict[str, List[Tuple[str, float]]] = {
    "AGUA10": [("BOT10", 1), ("TAPA10", 1), ("PREC10", 1), ("ETIQ10", 1)],
    "BID20C": [("BID20N", 1), ("TAPA20", 1), ("PREC20", 1), ("ETIQ20", 1), ("CANO20", 1)],
    "BID20R": [("TAPA20", 1), ("PREC20", 1), ("ETIQ20", 1)],   # 0 bidones nuevos + lavado obligatorio
}
VENTA_DIRECTA_ITEM = {"ACC": "DISPV"}   # productos vendidos directamente desde inventario

# =============================================================================
# CALIDAD FISICOQUÍMICA: rangos por punto de muestreo
#   param: (min, max) ; None = sin límite en ese lado
#   requeridos: parámetros obligatorios para considerar el punto "completo"
# =============================================================================
PARAMETROS_QC = {
    "ph": ("pH", ""),
    "tds": ("STD / TDS", "ppm"),
    "conductividad": ("Conductividad", "µS/cm"),
    "dureza": ("Dureza total", "mg/L CaCO3"),
    "cloro": ("Cloro libre", "mg/L"),
    "ozono": ("Ozono residual", "ppm"),
    "turbiedad": ("Turbiedad", "NTU"),
}

PUNTOS_MUESTREO: Dict[str, Dict] = {
    "AGUA_CRUDA": {
        "nombre": "Agua Cruda / Red (abastecimiento)",
        "limites": {"ph": (6.5, 8.5), "cloro": (0.5, None), "turbiedad": (None, 5.0), "tds": (None, 1000.0)},
        "requeridos": ["ph", "cloro"],
    },
    "POST_FILTROS": {
        "nombre": "Post-Filtros Zeolita / Carbón Activado",
        "limites": {"cloro": (None, 0.0), "dureza": (None, 50.0), "turbiedad": (None, 1.0)},
        "requeridos": ["cloro", "dureza"],
    },
    "PERMEADO_OI": {
        "nombre": "Permeado Ósmosis Inversa 300 LPH",
        "limites": {"tds": (None, 150.0), "conductividad": (None, 300.0), "dureza": (None, 50.0), "cloro": (None, 0.0)},
        "requeridos": ["tds", "conductividad"],
    },
    "POST_UV_OZONO": {
        "nombre": "Post-UV / Ozono (punto de llenado)",
        "limites": {"ozono": (0.1, 0.4), "cloro": (None, 0.0), "turbiedad": (None, 1.0)},
        "requeridos": ["ozono"],
    },
    "PRODUCTO_TERMINADO": {
        "nombre": "Producto Terminado",
        "limites": {"ph": (6.5, 8.5), "tds": (None, 500.0), "cloro": (None, 0.0), "turbiedad": (None, 1.0),
                    "ozono": (None, 0.4)},
        "requeridos": ["ph", "tds", "cloro", "turbiedad"],
        "optimos": {"tds": (None, 150.0)},
    },
}

# Microbiología (DS 031-2010-SA / NTS DIGESA agua de consumo): ausencia = 0
LIMITES_MICRO = {
    "coliformes_totales": ("Coliformes totales", "UFC/100mL", 0),
    "coliformes_termotolerantes": ("Coliformes termotolerantes", "UFC/100mL", 0),
    "e_coli": ("Escherichia coli", "UFC/100mL", 0),
    "pseudomonas": ("Pseudomonas aeruginosa", "UFC/100mL", 0),
    "heterotrofos": ("Bacterias heterotróficas", "UFC/mL", 500),
}

# Valores Máximos Admisibles - descargas al alcantarillado (DS 010-2019-VIVIENDA)
LIMITES_VMA = {
    "ph": (6.0, 9.0),
    "temperatura": (None, 35.0),
    "sst": (None, 500.0),
    "aceites": (None, 100.0),
    "dbo": (None, 500.0),
}

# =============================================================================
# ACTIVOS FIJOS
# =============================================================================
CATEGORIAS_ACTIVO = {
    "MAQUINARIA": ("Maquinaria y equipo de planta", 0.10, "3336"),
    "TANQUES": ("Tanques y estructuras", 0.10, "3336"),
    "VEHICULO": ("Vehículos y transporte de reparto", 0.20, "3341"),
    "MOBILIARIO": ("Muebles y enseres", 0.10, "3351"),
    "COMPUTO": ("Equipos de cómputo", 0.25, "3361"),
    "MEJORAS_LOCAL": ("Mejoras en local arrendado", 0.10, "3391"),
    "PALETS": ("Palets / parihuelas durables", 0.10, "3369"),
    "FLOTA_BIDONES": ("Flota retornable de bidones (comodato)", 0.10, "3369"),
    "DISPENSADORES": ("Dispensadores en comodato", 0.10, "3369"),
    "INSTRUMENTOS": ("Instrumentos de medición (menor cuantía)", 0.0, "6569"),
}

# =============================================================================
# COMPRAS Y GASTOS: tipos de documento
#   igv: genera crédito fiscal ; registro_compras: va al RCE/PLE 8.1
# =============================================================================
TIPOS_DOC_COMPRA = {
    "01": {"nombre": "Factura (01)", "igv": True, "registro_compras": True},
    "03": {"nombre": "Boleta de Venta (03)", "igv": False, "registro_compras": True},
    "02": {"nombre": "Recibo por Honorarios (02)", "igv": False, "registro_compras": False},
    "14": {"nombre": "Recibo Servicios Públicos (14) - luz/agua/teléfono", "igv": True, "registro_compras": True},
    "1683": {"nombre": "Formulario Virtual 1683 - Arrendamiento PN", "igv": False, "registro_compras": False},
    "PLA": {"nombre": "Planilla (PLAME)", "igv": False, "registro_compras": False},
    "TAS": {"nombre": "Tasa municipal / DIGESA / Tributo", "igv": False, "registro_compras": False},
    "BCO": {"nombre": "Estado de Cuenta / Nota Bancaria (ITF, comisiones)", "igv": False, "registro_compras": False},
    "00": {"nombre": "Recibo Interno / Sin Comprobante SUNAT (No Deducible)", "igv": False, "registro_compras": False},
}

# categoría -> (grupo, cuenta PCGE 2019)
CATEGORIAS_GASTO: Dict[str, Tuple[str, str]] = {
    # --- COGS: Costos Directos de Producción (Planta 300 LPH) ---
    "COGS - Agua cruda / SEDAPAL": ("COGS", "6363"),
    "COGS - Insumos filtrantes y químicos (sal, cartuchos, CIP)": ("COGS", "6563"),
    "COGS - Electricidad de planta": ("COGS", "6361"),
    "COGS - Mano de obra directa (planilla operarios)": ("COGS", "6211"),
    "COGS - Mantenimiento y repuestos de planta": ("COGS", "6343"),
    "COGS - Otros costos directos de producción": ("COGS", "6599"),
    # --- OPEX: Gastos Operativos, Reparto y Administración ---
    "OPEX - Alquiler de local (con recibo SUNAT / factura)": ("OPEX", "6352"),
    "OPEX - Arrendamiento vehículo de reparto (< 2 TON)": ("OPEX", "6354"),
    "OPEX - Servicios básicos (luz oficina, agua, internet, teléfono)": ("OPEX", "6364"),
    "OPEX - Planilla administrativa y reparto (sueldos, EsSalud, beneficios)": ("OPEX", "6211"),
    "OPEX - Servicios por terceros / Recibos por Honorarios (RxH)": ("OPEX", "6329"),
    "OPEX - Combustible, lubricantes y peajes": ("OPEX", "6591"),
    "OPEX - Mantenimiento y repuestos vehiculares": ("OPEX", "6344"),
    "OPEX - Fletes y transporte contratado (con factura)": ("OPEX", "6311"),
    "OPEX - Honorarios contables, legales y asesoría": ("OPEX", "6323"),
    "OPEX - Licencias, tasas, DIGESA y análisis de laboratorio": ("OPEX", "6431"),
    "OPEX - Seguros (SOAT, local, equipos)": ("OPEX", "6511"),
    "OPEX - Gastos bancarios y financieros (comisiones, ITF, intereses)": ("OPEX", "6391"),
    "OPEX - Publicidad, marketing, útiles y papelería (con factura)": ("OPEX", "6371"),
    "OPEX - Otros gastos operativos y administrativos (con sustento)": ("OPEX", "6599"),
    # --- INVENTARIO: Compras que ingresan a Almacén / Kardex ---
    "INVENTARIO - Envases, tapas, etiquetas y precintos (almacén)": ("INVENTARIO", "6041"),
    "INVENTARIO - Químicos y suministros con stock (almacén)": ("INVENTARIO", "6032"),
    "INVENTARIO - Otros insumos y mercadería (almacén)": ("INVENTARIO", "6011"),
    # --- ACTIVO FIJO: Inversiones Depreciables ---
    "ACTIVO FIJO - Maquinaria, equipos y flota": ("ACTIVO", "3336"),
    "ACTIVO FIJO - Vehículos y equipo de transporte": ("ACTIVO", "3341"),
    "ACTIVO FIJO - Muebles, enseres, cómputo y otros activos": ("ACTIVO", "3351"),
    # --- NO DEDUCIBLE: Gastos sin sustento tributario (Reparo DJ Anual) ---
    "NO DEDUCIBLE - Alquiler de local informal (sin sustento SUNAT)": ("NO_DEDUCIBLE", "6595"),
    "NO DEDUCIBLE - Pagos a personal informal (sin planilla ni RxH)": ("NO_DEDUCIBLE", "6595"),
    "NO DEDUCIBLE - Movilidad, pasajes y alimentación sin factura": ("NO_DEDUCIBLE", "6595"),
    "NO DEDUCIBLE - Multas, sanciones e intereses moratorios SUNAT": ("NO_DEDUCIBLE", "6592"),
    "NO DEDUCIBLE - Otros gastos sin sustento tributario": ("NO_DEDUCIBLE", "6595"),
}

CATEGORIAS_GASTO_ALIAS: Dict[str, str] = {
    "COGS - Insumos filtrantes (sal, cartuchos, químicos CIP)": "COGS - Insumos filtrantes y químicos (sal, cartuchos, CIP)",
    "COGS - Mano de Obra Directa (planilla operarios)": "COGS - Mano de obra directa (planilla operarios)",
    "OPEX - Alquiler de local": "OPEX - Alquiler de local (con recibo SUNAT / factura)",
    "OPEX - Combustible de reparto": "OPEX - Combustible, lubricantes y peajes",
    "OPEX - Planilla administrativa y ventas": "OPEX - Planilla administrativa y reparto (sueldos, EsSalud, beneficios)",
    "OPEX - Honorarios contables y asesoría": "OPEX - Honorarios contables, legales y asesoría",
    "OPEX - Servicios básicos administrativos (luz, agua, internet)": "OPEX - Servicios básicos (luz oficina, agua, internet, teléfono)",
    "OPEX - Publicidad, útiles y otros gastos operativos": "OPEX - Publicidad, marketing, útiles y papelería (con factura)",
    "INVENTARIO - Envases, insumos y mercadería (almacén)": "INVENTARIO - Envases, tapas, etiquetas y precintos (almacén)",
    "ACTIVO FIJO - Muebles, enseres y otros activos": "ACTIVO FIJO - Muebles, enseres, cómputo y otros activos",
    "NO DEDUCIBLE - Pagos sin sustento tributario": "NO DEDUCIBLE - Otros gastos sin sustento tributario",
}


# =============================================================================
# ESQUEMAS PYDANTIC (API JSON)
# =============================================================================
class LineaLote(BaseModel):
    producto: str
    cantidad: int = Field(ge=0)
    merma: int = Field(default=0, ge=0)


class LavadoIn(BaseModel):
    recibidos: int = Field(ge=0)
    aptos: int = Field(ge=0)
    rechazados_contaminados: int = Field(default=0, ge=0)
    rechazados_deformados: int = Field(default=0, ge=0)
    detergente_l: float = Field(default=0, ge=0)
    sanitizante_l: float = Field(default=0, ge=0)
    concentracion_ppm: Optional[float] = None
    tiempo_contacto_min: Optional[float] = None
    enjuague_ozonizado: bool = True
    responsable: str = ""


class LoteIn(BaseModel):
    fecha: str
    hora_inicio: str
    hora_fin: str
    turno: str = "Mañana"
    operador: str
    registro_sanitario: Optional[str] = None
    agua_cruda_l: float = Field(gt=0)
    permeado_l: float = Field(gt=0)
    observaciones: str = ""
    lineas: List[LineaLote]
    lavado: Optional[LavadoIn] = None
    omitir_bloqueo_calidad: bool = False
    encargado_liberacion: str = ""


class VentaItemIn(BaseModel):
    producto: str
    cantidad: int = Field(gt=0)
    lote_linea_id: Optional[int] = None
    precio_manual: Optional[float] = None   # solo editable para accesorios


class VentaIn(BaseModel):
    fecha: str
    tipo_doc: str = "03"
    cliente_id: Optional[int] = None
    medio_pago: str = "EFECTIVO"
    monto_pagado: Optional[float] = None
    nro_operacion: str = ""
    items: List[VentaItemIn]
    bidones_prestados: int = Field(default=0, ge=0)
    bidones_devueltos: int = Field(default=0, ge=0)
    dispensadores_prestados: int = Field(default=0, ge=0)
    dispensadores_devueltos: int = Field(default=0, ge=0)
    aplicar_descuento: bool = False
    observaciones: str = ""
    # v2.8.0: soporte cotizaciones de prospecto + reglas de distrito / recojo
    es_cliente_nuevo: bool = False
    prospecto_nombre: str = ""
    prospecto_doc_tipo: str = "1"
    prospecto_doc_num: str = ""
    prospecto_telefono: str = ""
    prospecto_direccion: str = ""
    distrito: str = ""
    es_recojo_planta: bool = False
    # v2.16.0: modo rápido de cliente en Ventas (registrado | varios | nuevo)
    modo_cliente: str = ""
    prospecto_maps_url: str = ""
