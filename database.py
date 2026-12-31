"""
database.py - Conexión y esquema relacional SQLite del ERP (una sola base de datos).

Todas las tablas de los 8 módulos viven en `erp_acqua.db` y se relacionan por FK:
lotes -> lote_lineas -> venta_items -> ventas -> clientes -> envases_mov
compras -> items/activos ; lotes -> qc_lecturas / lavados ; activos -> mant_*
"""
from __future__ import annotations

import os
import shutil
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("ERP_DB_PATH", BASE_DIR / "erp_acqua.db"))
PROMOS_DIR = BASE_DIR / "static" / "promos"
DOCS_DIR = BASE_DIR / "uploads" / "documentos"
PRODUCTOS_IMG_DIR = BASE_DIR / "uploads" / "productos"
PRODUCTOS_SDS_DIR = BASE_DIR / "uploads" / "sds"
BACKUPS_DIR = BASE_DIR / "backups"
REPORTES_BACKUP_DIR = BACKUPS_DIR / "reportes"

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS config (
    clave TEXT PRIMARY KEY,
    valor TEXT
);

CREATE TABLE IF NOT EXISTS usuarios (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    usuario TEXT UNIQUE NOT NULL,
    nombre TEXT,
    hash TEXT NOT NULL,
    rol TEXT DEFAULT 'ADMIN',
    activo INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS tarifas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    producto TEXT NOT NULL,
    min_qty INTEGER NOT NULL,
    max_qty INTEGER,
    precio REAL NOT NULL,
    bonificacion_unidades INTEGER DEFAULT 0,
    bonificacion_producto TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS productos (
    codigo TEXT PRIMARY KEY,
    sku TEXT DEFAULT '',
    nombre TEXT NOT NULL,
    categoria TEXT DEFAULT 'AGUA',
    unidad TEXT DEFAULT 'und',
    descripcion_corta TEXT DEFAULT '',
    descripcion_web TEXT DEFAULT '',
    slug_web TEXT DEFAULT '',
    imagen_web TEXT DEFAULT '',
    imagen_hash TEXT DEFAULT '',
    sds_filename TEXT DEFAULT '',
    litros REAL DEFAULT 0,
    producible INTEGER DEFAULT 0,
    cuenta_bidones INTEGER DEFAULT 0,
    requiere_lote INTEGER DEFAULT 0,
    activo INTEGER DEFAULT 1,
    disponible_web INTEGER DEFAULT 1,
    publicar_web INTEGER DEFAULT 0,
    en_modulo_paralelo INTEGER DEFAULT 0,
    stock_actual REAL DEFAULT 0,
    stock_minimo REAL DEFAULT 0,
    control_stock_web INTEGER DEFAULT 0,
    origen_producto TEXT DEFAULT 'PRODUCIDO',
    registro_sanitario TEXT DEFAULT '',
    subcategoria TEXT DEFAULT '',
    es_fiscalizado INTEGER DEFAULT 0,
    orden INTEGER DEFAULT 99
);

CREATE TABLE IF NOT EXISTS producto_stock_mov (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fecha TEXT NOT NULL,
    producto_codigo TEXT NOT NULL,
    tipo TEXT NOT NULL,
    cantidad REAL NOT NULL,
    saldo_resultante REAL NOT NULL DEFAULT 0,
    referencia TEXT DEFAULT '',
    notas TEXT DEFAULT '',
    creado_por TEXT DEFAULT '',
    creado TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS catalogos_extra (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tipo TEXT NOT NULL,
    valor TEXT NOT NULL,
    UNIQUE(tipo, valor)
);

-- ============ MÓDULO 1: INVENTARIO DE INSUMOS / ENVASES DE CONSUMO ============
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    codigo TEXT UNIQUE NOT NULL,
    nombre TEXT NOT NULL,
    tipo TEXT NOT NULL,            -- ENVASE | QUIMICO | REPUESTO | MERCADERIA
    unidad TEXT DEFAULT 'und',
    stock REAL DEFAULT 0,
    costo_promedio REAL DEFAULT 0,
    stock_minimo REAL DEFAULT 0,
    cuenta_pcge TEXT
);

CREATE TABLE IF NOT EXISTS movimientos_inv (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fecha TEXT NOT NULL,
    item_id INTEGER NOT NULL REFERENCES items(id),
    tipo TEXT NOT NULL,            -- INGRESO | CONSUMO | MERMA | VENTA | AJUSTE
    cantidad REAL NOT NULL,        -- (+) ingreso / (-) salida
    costo_unit REAL DEFAULT 0,
    referencia TEXT,
    lote_id INTEGER REFERENCES lotes(id) ON DELETE CASCADE,
    compra_id INTEGER REFERENCES compras(id) ON DELETE CASCADE,
    venta_id INTEGER REFERENCES ventas(id) ON DELETE CASCADE
);

-- ============ MÓDULO 1: PRODUCCIÓN / LOTES ============
CREATE TABLE IF NOT EXISTS lotes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    codigo TEXT UNIQUE NOT NULL,
    fecha TEXT NOT NULL,
    hora_inicio TEXT, hora_fin TEXT, horas REAL DEFAULT 0,
    turno TEXT, operador TEXT,
    registro_sanitario TEXT,
    fecha_vencimiento TEXT,
    agua_cruda_l REAL DEFAULT 0,
    permeado_l REAL DEFAULT 0,
    rechazo_l REAL DEFAULT 0,
    litros_envasados REAL DEFAULT 0,
    envases_merma INTEGER DEFAULT 0,
    costo_materiales REAL DEFAULT 0,
    estado TEXT DEFAULT 'EN_ANALISIS',   -- EN_ANALISIS | LIBERADO | CUARENTENA | DESCARTADO
    qc_primera INTEGER,                  -- 1 aprobado a la primera, 0 falló en 1ra evaluación
    motivo_bloqueo TEXT,
    liberacion_manual TEXT,
    liberado_sin_qc INTEGER DEFAULT 0,
    encargado_liberacion TEXT DEFAULT '',
    observaciones TEXT,
    creado TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS lote_lineas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lote_id INTEGER NOT NULL REFERENCES lotes(id) ON DELETE CASCADE,
    producto TEXT NOT NULL,
    cantidad INTEGER NOT NULL,
    merma INTEGER DEFAULT 0,
    vendido INTEGER DEFAULT 0,
    costo_unit REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS lavados (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lote_id INTEGER NOT NULL REFERENCES lotes(id) ON DELETE CASCADE,
    fecha TEXT,
    recibidos INTEGER, aptos INTEGER,
    rechazados_contaminados INTEGER DEFAULT 0,
    rechazados_deformados INTEGER DEFAULT 0,
    detergente_l REAL DEFAULT 0, sanitizante_l REAL DEFAULT 0,
    concentracion_ppm REAL, tiempo_contacto_min REAL,
    enjuague_ozonizado INTEGER DEFAULT 1,
    responsable TEXT
);

-- ============ MÓDULO 2: CALIDAD ============
CREATE TABLE IF NOT EXISTS qc_lecturas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lote_id INTEGER NOT NULL REFERENCES lotes(id) ON DELETE CASCADE,
    punto TEXT NOT NULL,
    fecha TEXT NOT NULL, hora TEXT,
    ph REAL, tds REAL, conductividad REAL, dureza REAL, cloro REAL, ozono REAL, turbiedad REAL,
    conforme INTEGER NOT NULL,
    desviaciones TEXT,
    analista TEXT
);

CREATE TABLE IF NOT EXISTS micro_analisis (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lote_id INTEGER REFERENCES lotes(id) ON DELETE SET NULL,
    fecha TEXT NOT NULL,
    laboratorio TEXT, acreditado INTEGER DEFAULT 1, informe TEXT,
    coliformes_totales REAL, coliformes_termotolerantes REAL, e_coli REAL, pseudomonas REAL, heterotrofos REAL,
    conforme INTEGER NOT NULL,
    observaciones TEXT
);

CREATE TABLE IF NOT EXISTS descargas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fecha TEXT NOT NULL,
    lote_id INTEGER REFERENCES lotes(id) ON DELETE SET NULL,
    volumen_m3 REAL, destino TEXT,
    ph REAL, temperatura REAL, sst REAL, aceites REAL, dbo REAL,
    conforme INTEGER, observaciones TEXT
);

-- ============ MÓDULO 3: ACTIVOS Y MANTENIMIENTO ============
CREATE TABLE IF NOT EXISTS activos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    codigo TEXT UNIQUE,
    nombre TEXT NOT NULL,
    categoria TEXT NOT NULL,
    fecha_adquisicion TEXT NOT NULL,
    cantidad INTEGER DEFAULT 1,
    valor_total REAL DEFAULT 0,
    base REAL DEFAULT 0,
    igv REAL DEFAULT 0,
    tasa_depr REAL DEFAULT 0.10,
    depreciable INTEGER DEFAULT 1,
    proveedor TEXT, comprobante TEXT,
    horas_operacion REAL DEFAULT 0,
    en_linea INTEGER DEFAULT 0,          -- acumula horas con cada lote producido
    estado TEXT DEFAULT 'OPERATIVO',
    observaciones TEXT,
    compra_id INTEGER REFERENCES compras(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS mant_planes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    activo_id INTEGER NOT NULL REFERENCES activos(id) ON DELETE CASCADE,
    tarea TEXT NOT NULL,
    tipo TEXT DEFAULT 'PREVENTIVO',      -- PREVENTIVO | CALIBRACION | REEMPLAZO
    frecuencia_horas REAL,
    frecuencia_dias REAL,
    ultima_fecha TEXT,
    ultima_horas REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS mant_registros (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    activo_id INTEGER NOT NULL REFERENCES activos(id) ON DELETE CASCADE,
    plan_id INTEGER REFERENCES mant_planes(id) ON DELETE SET NULL,
    fecha TEXT NOT NULL,
    tipo TEXT NOT NULL,                  -- PREVENTIVO | CORRECTIVO | CALIBRACION
    descripcion TEXT,
    costo REAL DEFAULT 0,
    horas_parada REAL DEFAULT 0,
    horas_equipo REAL DEFAULT 0,
    tecnico TEXT
);

-- ============ MÓDULO 4: CLIENTES Y VENTAS ============
CREATE TABLE IF NOT EXISTS clientes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nombre TEXT NOT NULL,
    doc_tipo TEXT DEFAULT '1',           -- 0 sin doc | 1 DNI | 6 RUC | 4 CE
    doc_num TEXT,
    telefono TEXT,
    direccion TEXT,
    zona TEXT DEFAULT 'General',
    frecuencia_estimada_dias REAL,
    meta_mensual INTEGER,
    activo INTEGER DEFAULT 1,
    creado TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS ventas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fecha TEXT NOT NULL,
    tipo_doc TEXT NOT NULL,              -- 01 Factura | 03 Boleta
    serie TEXT NOT NULL,
    numero INTEGER NOT NULL,
    cliente_id INTEGER NOT NULL REFERENCES clientes(id),
    base REAL NOT NULL, igv REAL NOT NULL, total REAL NOT NULL,
    medio_pago TEXT,
    pagado REAL DEFAULT 0,
    estado_pago TEXT DEFAULT 'PAGADO',   -- PAGADO | PARCIAL | PENDIENTE
    descuento_fidelidad INTEGER DEFAULT 0,
    descuento_monto REAL DEFAULT 0,
    costo_total REAL DEFAULT 0,
    sunat_portal_estado TEXT DEFAULT 'PENDIENTE_PORTAL',
    sunat_portal_nro TEXT DEFAULT '',
    sunat_nota_credito TEXT DEFAULT '',
    periodo_contable TEXT DEFAULT 'OPERATIVO',
    observaciones TEXT,
    UNIQUE (serie, numero)
);

CREATE TABLE IF NOT EXISTS venta_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    venta_id INTEGER NOT NULL REFERENCES ventas(id) ON DELETE CASCADE,
    producto TEXT NOT NULL,
    lote_linea_id INTEGER REFERENCES lote_lineas(id),
    cantidad INTEGER NOT NULL,
    precio_lista REAL, precio_unit REAL, subtotal REAL,
    costo_unit REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS cobros (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    venta_id INTEGER NOT NULL REFERENCES ventas(id) ON DELETE CASCADE,
    fecha TEXT NOT NULL,
    monto REAL NOT NULL,
    medio TEXT,
    nro_operacion TEXT
);

CREATE TABLE IF NOT EXISTS envases_mov (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cliente_id INTEGER NOT NULL REFERENCES clientes(id) ON DELETE CASCADE,
    fecha TEXT NOT NULL,
    envase TEXT NOT NULL,                -- BIDON20 | DISPENSADOR
    tipo TEXT NOT NULL,                  -- PRESTAMO | DEVOLUCION
    cantidad INTEGER NOT NULL,
    venta_id INTEGER REFERENCES ventas(id) ON DELETE CASCADE,
    observaciones TEXT
);

-- ============ MÓDULO 5: COMPRAS, GASTOS Y CAPITAL ============
CREATE TABLE IF NOT EXISTS compras (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fecha TEXT NOT NULL,
    tipo_doc TEXT NOT NULL,
    serie TEXT, numero TEXT,
    prov_doc_tipo TEXT DEFAULT '6', prov_doc_num TEXT, prov_nombre TEXT,
    categoria TEXT NOT NULL,
    grupo TEXT,                          -- COGS | OPEX | INVENTARIO | ACTIVO | NO_DEDUCIBLE
    cuenta_pcge TEXT,
    descripcion TEXT,
    moneda TEXT DEFAULT 'PEN', tipo_cambio REAL DEFAULT 1,
    base REAL DEFAULT 0, igv REAL DEFAULT 0, no_gravado REAL DEFAULT 0, total REAL DEFAULT 0,
    retencion REAL DEFAULT 0,
    impuesto_1683 REAL DEFAULT 0,
    constancia TEXT,
    medio_pago TEXT, nro_operacion TEXT,
    bancarizacion_requerida INTEGER DEFAULT 0,
    bancarizado INTEGER DEFAULT 0,
    cumple_requisitos INTEGER DEFAULT 1,
    credito_fiscal REAL DEFAULT 0,
    costo_contable REAL DEFAULT 0,       -- importe que va a gasto/costo/activo (base o total si IGV no recuperable)
    tratamiento_renta TEXT,              -- DEDUCIBLE | LIMITADO_6PCT | NO_DEDUCIBLE
    motivo_observacion TEXT,
    periodo_contable TEXT DEFAULT 'OPERATIVO',
    item_id INTEGER REFERENCES items(id),
    item_cantidad REAL
);

CREATE TABLE IF NOT EXISTS capital (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fecha TEXT NOT NULL,
    concepto TEXT,
    monto REAL NOT NULL,
    medio TEXT, nro_operacion TEXT,
    periodo_contable TEXT DEFAULT 'OPERATIVO'
);

-- ============ V2.0: AUDITORÍA, CRM WHATSAPP, LOGÍSTICA Y FINANZAS ============
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fecha_hora TEXT NOT NULL,
    usuario TEXT NOT NULL,
    rol TEXT NOT NULL,
    modulo TEXT NOT NULL,
    accion TEXT NOT NULL,
    entidad TEXT NOT NULL,
    entidad_id TEXT,
    resumen TEXT NOT NULL,
    detalle TEXT
);

CREATE TABLE IF NOT EXISTS whatsapp_templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nombre TEXT NOT NULL,
    categoria TEXT NOT NULL,             -- OFRECER | NEGOCIAR | CONCRETAR
    cuerpo TEXT NOT NULL,
    activo INTEGER DEFAULT 1,
    creado TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS media_promos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    titulo TEXT NOT NULL,
    descripcion TEXT,
    filename TEXT NOT NULL,
    mime_type TEXT,
    tamano_bytes INTEGER DEFAULT 0,
    creado TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS hojas_ruta (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    codigo TEXT UNIQUE NOT NULL,
    fecha TEXT NOT NULL,
    chofer TEXT,
    vehiculo TEXT,
    zonas TEXT,
    estado TEXT DEFAULT 'PLANIFICADA',   -- PLANIFICADA | EN_RUTA | COMPLETADA
    observaciones TEXT,
    creado TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS hoja_ruta_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    hoja_id INTEGER NOT NULL REFERENCES hojas_ruta(id) ON DELETE CASCADE,
    cliente_id INTEGER NOT NULL REFERENCES clientes(id) ON DELETE CASCADE,
    bid20r INTEGER DEFAULT 0,
    bid20c INTEGER DEFAULT 0,
    agua10 INTEGER DEFAULT 0,
    acc INTEGER DEFAULT 0,
    monto_estimado REAL DEFAULT 0,
    entregado INTEGER DEFAULT 0,
    orden INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS prestamos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nombre TEXT NOT NULL,
    tipo TEXT DEFAULT 'BANCARIO',        -- BANCARIO | PERSONAL | LEASING
    entidad TEXT,
    fecha_desembolso TEXT NOT NULL,
    monto REAL NOT NULL,
    tasa_anual REAL DEFAULT 0,
    plazo_meses INTEGER NOT NULL,
    estado TEXT DEFAULT 'ACTIVO',
    observaciones TEXT
);

CREATE TABLE IF NOT EXISTS prestamo_cuotas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    prestamo_id INTEGER NOT NULL REFERENCES prestamos(id) ON DELETE CASCADE,
    nro_cuota INTEGER NOT NULL,
    fecha_vencimiento TEXT NOT NULL,
    saldo_inicial REAL NOT NULL,
    amortizacion REAL NOT NULL,
    interes REAL NOT NULL,
    cuota_total REAL NOT NULL,
    saldo_final REAL NOT NULL,
    estado TEXT DEFAULT 'PENDIENTE',     -- PENDIENTE | PAGADA
    fecha_pago TEXT,
    medio_pago TEXT
);

CREATE TABLE IF NOT EXISTS planilla_pagos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fecha_pago TEXT NOT NULL,
    periodo TEXT NOT NULL,
    empleado TEXT NOT NULL,
    dni TEXT,
    cargo TEXT,
    tipo_pago TEXT DEFAULT 'SALARIO',    -- SALARIO | BONIFICACION | GRATIFICACION | LIQUIDACION
    centro_costo TEXT DEFAULT 'PLANTA_COGS', -- PLANTA_COGS | ADMIN_VENTAS_OPEX
    monto_base REAL DEFAULT 0,
    bonificacion REAL DEFAULT 0,
    descuento REAL DEFAULT 0,
    neto_pagar REAL NOT NULL,
    medio_pago TEXT DEFAULT 'TRANSFERENCIA',
    nro_operacion TEXT,
    compra_id INTEGER REFERENCES compras(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS documentos_digitales (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fecha TEXT NOT NULL,
    categoria TEXT NOT NULL,             -- FACTURA_PROVEEDOR | CERT_SANITARIO | CONTRATO | OTRO
    titulo TEXT NOT NULL,
    filename TEXT NOT NULL,
    nombre_original TEXT,
    mime_type TEXT,
    tamano_bytes INTEGER DEFAULT 0,
    compra_id INTEGER REFERENCES compras(id) ON DELETE SET NULL,
    lote_id INTEGER REFERENCES lotes(id) ON DELETE SET NULL,
    notas TEXT,
    subido_por TEXT
);

CREATE TABLE IF NOT EXISTS cotizaciones (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    codigo TEXT UNIQUE NOT NULL,
    fecha TEXT NOT NULL,
    vigencia_dias INTEGER DEFAULT 7,
    cliente_id INTEGER REFERENCES clientes(id) ON DELETE SET NULL,
    base REAL NOT NULL,
    igv REAL NOT NULL,
    total REAL NOT NULL,
    descuento_monto REAL DEFAULT 0,
    estado TEXT DEFAULT 'PENDIENTE',
    venta_id INTEGER DEFAULT NULL,
    observaciones TEXT,
    prospecto_nombre TEXT DEFAULT '',
    prospecto_doc_tipo TEXT DEFAULT '1',
    prospecto_doc_num TEXT DEFAULT '',
    prospecto_telefono TEXT DEFAULT '',
    prospecto_direccion TEXT DEFAULT '',
    distrito TEXT DEFAULT '',
    es_recojo_planta INTEGER DEFAULT 0,
    creado TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS zonas_entrega (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    distrito TEXT UNIQUE NOT NULL,
    zona TEXT NOT NULL,
    minimo_ruta REAL NOT NULL DEFAULT 0,
    minimo_inmediato REAL NOT NULL DEFAULT 0,
    recargo_movilidad REAL NOT NULL DEFAULT 0,
    activo INTEGER NOT NULL DEFAULT 1,
    orden INTEGER NOT NULL DEFAULT 10
);

CREATE TABLE IF NOT EXISTS cotizacion_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cotizacion_id INTEGER NOT NULL REFERENCES cotizaciones(id) ON DELETE CASCADE,
    producto TEXT NOT NULL,
    cantidad INTEGER NOT NULL,
    precio_lista REAL,
    precio_unit REAL,
    subtotal REAL,
    bonificacion_unidades INTEGER DEFAULT 0,
    bonificacion_producto TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS producto_bom (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    producto_codigo TEXT NOT NULL,
    item_codigo TEXT NOT NULL,
    cantidad REAL NOT NULL DEFAULT 1,
    UNIQUE(producto_codigo, item_codigo)
);

CREATE TABLE IF NOT EXISTS producto_costos_config (
    producto_codigo TEXT PRIMARY KEY,
    costo_prod_estimado REAL DEFAULT 0,
    costo_venta_extra REAL DEFAULT 0,
    margen_objetivo_pct REAL DEFAULT 35.0,
    notas TEXT DEFAULT '',
    actualizado_en TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS producto_costos_historial (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    periodo TEXT NOT NULL,
    producto_codigo TEXT NOT NULL,
    unidades_producidas INTEGER DEFAULT 0,
    unidades_vendidas INTEGER DEFAULT 0,
    costo_materiales_unit REAL DEFAULT 0,
    costo_cif_unit REAL DEFAULT 0,
    costo_prod_unit REAL DEFAULT 0,
    costo_venta_unit REAL DEFAULT 0,
    costo_total_unit REAL DEFAULT 0,
    precio_neto_unit REAL DEFAULT 0,
    precio_bruto_unit REAL DEFAULT 0,
    margen_bruto_unit REAL DEFAULT 0,
    margen_neto_unit REAL DEFAULT 0,
    margen_neto_pct REAL DEFAULT 0,
    utilidad_total REAL DEFAULT 0,
    fuente TEXT DEFAULT 'ESTIMADO',
    actualizado_en TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(periodo, producto_codigo)
);

-- ============ MÓDULO INDEPENDIENTE: NEGOCIO HIELO (1.5 KG Y 3 KG) ============
-- Totalmente aislado de ventas/compras/flujo/tributos de la empresa.
CREATE TABLE IF NOT EXISTS hielo_ventas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fecha TEXT NOT NULL,
    cliente_id INTEGER REFERENCES clientes(id) ON DELETE SET NULL,
    sede_id INTEGER DEFAULT NULL,
    sede_nombre TEXT DEFAULT '',
    cliente_nombre TEXT NOT NULL DEFAULT 'Clientes varios',
    dni TEXT DEFAULT '',
    telefono TEXT DEFAULT '',
    distrito TEXT DEFAULT 'Ancón',
    ubicacion_maps TEXT DEFAULT '',
    producto TEXT NOT NULL,              -- ICE15KG | ICE3KG
    cantidad INTEGER NOT NULL,
    bonificacion INTEGER NOT NULL DEFAULT 0,
    precio_unit REAL NOT NULL,
    delivery_cobrado REAL NOT NULL DEFAULT 0,
    subtotal REAL NOT NULL,
    total REAL NOT NULL,
    medio_pago TEXT NOT NULL DEFAULT 'EFECTIVO',
    pagado REAL NOT NULL DEFAULT 0,
    estado_pago TEXT NOT NULL DEFAULT 'PAGADO', -- PAGADO | PARCIAL | PENDIENTE | ANULADA
    periodo_contable TEXT DEFAULT 'PREOPERATIVO',
    venta_oficial_id INTEGER DEFAULT NULL,
    tipo_comprobante TEXT DEFAULT '',
    anulada INTEGER NOT NULL DEFAULT 0,
    motivo_anulacion TEXT DEFAULT '',
    fecha_anulacion TEXT DEFAULT '',
    destino_devolucion TEXT DEFAULT '',
    monto_reembolso REAL NOT NULL DEFAULT 0,
    estado_entrega TEXT NOT NULL DEFAULT 'ENTREGADO', -- ENTREGADO | PROGRAMADO
    fecha_entrega_programada TEXT DEFAULT '',
    hora_entrega_programada TEXT DEFAULT '',
    fecha_entrega_real TEXT DEFAULT '',
    observaciones TEXT DEFAULT '',
    creado_por TEXT DEFAULT '',
    creado TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS hielo_cobros (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    venta_id INTEGER NOT NULL REFERENCES hielo_ventas(id) ON DELETE CASCADE,
    fecha TEXT NOT NULL,
    monto REAL NOT NULL,
    medio_pago TEXT NOT NULL DEFAULT 'EFECTIVO',
    tipo TEXT NOT NULL DEFAULT 'CONTADO', -- CONTADO | ADELANTO | SALDO
    notas TEXT DEFAULT '',
    creado_por TEXT DEFAULT '',
    creado TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS hielo_stock_mov (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fecha TEXT NOT NULL,
    producto TEXT NOT NULL,              -- ICE15KG | ICE3KG
    tipo TEXT NOT NULL,                  -- PRODUCCION | COMPRA_STOCK | AJUSTE_ENTRADA | VENTA | MERMA | AJUSTE_SALIDA
    cantidad INTEGER NOT NULL,
    venta_id INTEGER REFERENCES hielo_ventas(id) ON DELETE CASCADE,
    ubicacion TEXT DEFAULT 'CONGELADORA',
    maquina_id INTEGER DEFAULT NULL,
    fecha_inicio TEXT DEFAULT '',
    hora_inicio TEXT DEFAULT '',
    fecha_fin TEXT DEFAULT '',
    hora_fin TEXT DEFAULT '',
    notas TEXT DEFAULT '',
    creado_por TEXT DEFAULT '',
    creado TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS hielo_gastos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fecha TEXT NOT NULL,
    categoria TEXT NOT NULL,
    descripcion TEXT NOT NULL,
    proveedor TEXT DEFAULT '',
    monto REAL NOT NULL,
    medio_pago TEXT NOT NULL DEFAULT 'EFECTIVO',
    periodo_contable TEXT DEFAULT 'PREOPERATIVO',
    compra_oficial_id INTEGER DEFAULT NULL,
    observaciones TEXT DEFAULT '',
    creado_por TEXT DEFAULT '',
    creado TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS hielo_maquinas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nombre TEXT NOT NULL,
    tipo TEXT NOT NULL DEFAULT 'MAQUINA_HIELO',
    capacidad_nominal_kg REAL NOT NULL DEFAULT 0,
    capacidad_real_kg REAL NOT NULL DEFAULT 0,
    bolsas_15kg_dia REAL NOT NULL DEFAULT 0,
    potencia_kw REAL NOT NULL DEFAULT 0,
    horas_dia REAL NOT NULL DEFAULT 24,
    adquisicion_tipo TEXT NOT NULL DEFAULT 'PREOPERATIVO_SIN_FACTURA',
    costo_adquisicion REAL NOT NULL DEFAULT 0,
    vida_util_meses INTEGER NOT NULL DEFAULT 60,
    estado TEXT NOT NULL DEFAULT 'OPERATIVA',
    notas TEXT DEFAULT '',
    creado TEXT DEFAULT CURRENT_TIMESTAMP
);

-- ============ INSUMOS DE EMPAQUE DE HIELO (AISLADOS DE INVENTARIO OFICIAL) ============
CREATE TABLE IF NOT EXISTS hielo_insumos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    codigo TEXT UNIQUE NOT NULL,
    nombre TEXT NOT NULL,
    unidad TEXT NOT NULL DEFAULT 'und',
    stock_actual REAL NOT NULL DEFAULT 0,
    stock_minimo REAL NOT NULL DEFAULT 0,
    costo_unit REAL NOT NULL DEFAULT 0,
    activo INTEGER NOT NULL DEFAULT 1,
    notas TEXT DEFAULT '',
    creado TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS hielo_insumos_bom (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    producto_codigo TEXT NOT NULL,
    insumo_codigo TEXT NOT NULL,
    cantidad_por_bolsa REAL NOT NULL DEFAULT 1,
    UNIQUE(producto_codigo, insumo_codigo)
);

CREATE TABLE IF NOT EXISTS hielo_insumos_mov (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fecha TEXT NOT NULL,
    insumo_codigo TEXT NOT NULL,
    tipo TEXT NOT NULL,                  -- COMPRA | AJUSTE_ENTRADA | CONSUMO_VENTA | MERMA | AJUSTE_SALIDA
    cantidad REAL NOT NULL,
    venta_id INTEGER REFERENCES hielo_ventas(id) ON DELETE CASCADE,
    costo_total REAL NOT NULL DEFAULT 0,
    notas TEXT DEFAULT '',
    creado_por TEXT DEFAULT '',
    creado TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS cliente_sedes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cliente_id INTEGER NOT NULL REFERENCES clientes(id) ON DELETE CASCADE,
    nombre_sede TEXT NOT NULL,
    distrito TEXT DEFAULT 'Ancón',
    direccion TEXT DEFAULT '',
    maps_url TEXT DEFAULT '',
    telefono TEXT DEFAULT '',
    referencia TEXT DEFAULT '',
    es_principal INTEGER DEFAULT 0,
    activo INTEGER DEFAULT 1,
    creado TEXT DEFAULT (datetime('now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS ix_ventas_fecha ON ventas(fecha);
CREATE INDEX IF NOT EXISTS ix_ventas_cliente ON ventas(cliente_id);
CREATE INDEX IF NOT EXISTS ix_compras_fecha ON compras(fecha);
CREATE INDEX IF NOT EXISTS ix_lotes_fecha ON lotes(fecha);
CREATE INDEX IF NOT EXISTS ix_qc_lote ON qc_lecturas(lote_id);
CREATE INDEX IF NOT EXISTS ix_audit_fecha ON audit_log(fecha_hora);
CREATE INDEX IF NOT EXISTS ix_costos_hist_periodo ON producto_costos_historial(periodo);
CREATE INDEX IF NOT EXISTS ix_hielo_ventas_fecha ON hielo_ventas(fecha);
CREATE INDEX IF NOT EXISTS ix_hielo_gastos_fecha ON hielo_gastos(fecha);
CREATE INDEX IF NOT EXISTS ix_hielo_stock_fecha ON hielo_stock_mov(fecha);
CREATE INDEX IF NOT EXISTS ix_hielo_stock_venta ON hielo_stock_mov(venta_id);
"""

CONFIG_DEFAULT: Dict[str, str] = {
    "razon_social": "ACQUA NOVA HIDROSERVICIOS S.A.C.",
    "nombre_comercial": "ACQUA Nova",
    "ruc": "20617024960",
    "ruc_fecha_obtencion": "2026-09-15",
    "telefono": "981190707",
    "direccion": "Av. Industrial Mz. B Lt. 4, Ancón, Lima",
    "direccion_web": "",
    "web_auto_sync": "1",
    "web_sync_pendiente": "0",
    "web_sync_motivo": "",
    "web_sync_ultimo_ok": "",
    "web_sync_ultimo_estado": "",
    "web_sync_ultimo_detalle": "",
    "registro_sanitario": "DIGESA P1234526N-NAAQUA",
    "fecha_instalacion": "2026-10-05",
    "fecha_inicio_operaciones": "2026-10-10",
    "vida_util_dias": "180",
    "capacidad_lph": "300",
    "horas_planificadas_dia": "8",
    "uit": "5500",
    "tipo_cambio": "3.75",
    "meta_mensual_bidones": "4",
    "descuento_fidelidad_monto": "2.00",
    "serie_factura": "F001",
    "serie_boleta": "B001",
    "auth_requerida": "1",
    "backup_auto_activo": "1",
    "backup_auto_horas": "24",
    "backup_ultimo_auto": "",
    "doc_formato": "A4",
    "doc_color": "#0f2942",
    "doc_subtitulo": "Agua de Mesa Purificada por Ósmosis Inversa · 300 LPH",
    "doc_cuentas_pago": "Yape: 950 156 536 · Plin: 930 341 213",
    "pago_yape_numero": "950156536",
    "pago_yape_titular": "",
    "pago_plin_numero": "930341213",
    "pago_plin_titular": "",
    "pago_banco_nombre": "",
    "pago_banco_cuenta": "",
    "pago_banco_cci": "",
    "pago_banco_titular": "",
    "doc_pie_pagina": "Gracias por su preferencia. Conserve el envase en un lugar fresco y alejado del sol.",
    "doc_terminos_cot": "Validez: 7 días calendario. Precios incluyen IGV (18%).",
    "doc_mostrar_lotes": "1",
    "doc_mostrar_bonos": "1",
    "erp_inicializado": "0",
    "bloqueo_calidad_activo": "1",
    "modo_operacion": "PREOPERATIVO",
    "fecha_inicio_operativo": "",
    "linea_hielo_activa": "1",
    "linea_agua_reventa_activa": "1",
    "linea_planta_agua_activa": "0",
    "linea_quimicos_activa": "0",
    "linea_servicios_activa": "0",
    "hielo_tarifa_kwh": "0.78",
    "hielo_costo_agua_bolsa": "0.05",
    "hielo_costo_bolsa_15": "0.18",
    "hielo_costo_bolsa_30": "0.28",
    "hielo_costo_mo_bolsa": "0.20",
    "punto_restauracion_v60": "",
}


def get_conn(db_path: Path | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path or DB_PATH), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA busy_timeout = 15000")
    conn.execute("PRAGMA cache_size = -16000")
    conn.execute("PRAGMA mmap_size = 67108864")
    return conn


@contextmanager
def db_session(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    """Context manager transaccional: commit si todo OK, rollback ante cualquier error."""
    conn = get_conn(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _ensure_migrations(conn: sqlite3.Connection) -> None:
    def add_col(table: str, col: str, ddl: str) -> None:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if col not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")

    add_col("clientes", "maps_url", "TEXT DEFAULT ''")
    add_col("clientes", "comentario", "TEXT DEFAULT ''")
    add_col("usuarios", "session_version", "INTEGER DEFAULT 1")
    add_col("tarifas", "bonificacion_unidades", "INTEGER DEFAULT 0")
    add_col("tarifas", "bonificacion_producto", "TEXT DEFAULT ''")
    add_col("venta_items", "bonificacion_unidades", "INTEGER DEFAULT 0")
    add_col("venta_items", "bonificacion_producto", "TEXT DEFAULT ''")
    # v2.8.0: migrar cotizaciones para permitir cliente_id NULL (prospectos) y campos de distrito/recojo
    cot_info = conn.execute("PRAGMA table_info(cotizaciones)").fetchall()
    cot_cols = {r[1] for r in cot_info}
    cli_col = next((r for r in cot_info if r[1] == "cliente_id"), None)
    if cli_col and int(cli_col[3] or 0) == 1:
        # Rebuild seguro manteniendo PRAGMA foreign_keys = ON y preservando ids + cotizacion_items
        conn.execute("DROP TABLE IF EXISTS cotizacion_items_new")
        conn.execute("DROP TABLE IF EXISTS cotizaciones_new")
        conn.execute("""
            CREATE TABLE cotizaciones_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                codigo TEXT UNIQUE NOT NULL,
                fecha TEXT NOT NULL,
                vigencia_dias INTEGER DEFAULT 7,
                cliente_id INTEGER REFERENCES clientes(id) ON DELETE SET NULL,
                base REAL NOT NULL,
                igv REAL NOT NULL,
                total REAL NOT NULL,
                descuento_monto REAL DEFAULT 0,
                estado TEXT DEFAULT 'PENDIENTE',
                venta_id INTEGER DEFAULT NULL,
                observaciones TEXT,
                prospecto_nombre TEXT DEFAULT '',
                prospecto_doc_tipo TEXT DEFAULT '1',
                prospecto_doc_num TEXT DEFAULT '',
                prospecto_telefono TEXT DEFAULT '',
                prospecto_direccion TEXT DEFAULT '',
                distrito TEXT DEFAULT '',
                es_recojo_planta INTEGER DEFAULT 0,
                creado TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            INSERT INTO cotizaciones_new(
                id, codigo, fecha, vigencia_dias, cliente_id, base, igv, total,
                descuento_monto, estado, observaciones, creado
            )
            SELECT
                id, codigo, fecha, vigencia_dias, cliente_id, base, igv, total,
                descuento_monto, estado, observaciones, creado
            FROM cotizaciones
        """)
        conn.execute("""
            CREATE TABLE cotizacion_items_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cotizacion_id INTEGER NOT NULL REFERENCES cotizaciones_new(id) ON DELETE CASCADE,
                producto TEXT NOT NULL,
                cantidad INTEGER NOT NULL,
                precio_lista REAL,
                precio_unit REAL,
                subtotal REAL,
                bonificacion_unidades INTEGER DEFAULT 0,
                bonificacion_producto TEXT DEFAULT ''
            )
        """)
        conn.execute("""
            INSERT INTO cotizacion_items_new(
                id, cotizacion_id, producto, cantidad, precio_lista, precio_unit,
                subtotal, bonificacion_unidades, bonificacion_producto
            )
            SELECT
                id, cotizacion_id, producto, cantidad, precio_lista, precio_unit,
                subtotal, bonificacion_unidades, bonificacion_producto
            FROM cotizacion_items
        """)
        conn.execute("DROP TABLE cotizacion_items")
        conn.execute("DROP TABLE cotizaciones")
        conn.execute("ALTER TABLE cotizaciones_new RENAME TO cotizaciones")
        conn.execute("ALTER TABLE cotizacion_items_new RENAME TO cotizacion_items")
    else:
        for col, ddl in (
            ("prospecto_nombre", "TEXT DEFAULT ''"),
            ("prospecto_doc_tipo", "TEXT DEFAULT '1'"),
            ("prospecto_doc_num", "TEXT DEFAULT ''"),
            ("prospecto_telefono", "TEXT DEFAULT ''"),
            ("prospecto_direccion", "TEXT DEFAULT ''"),
            ("distrito", "TEXT DEFAULT ''"),
            ("es_recojo_planta", "INTEGER DEFAULT 0"),
            ("estado", "TEXT DEFAULT 'PENDIENTE'"),
            ("venta_id", "INTEGER DEFAULT NULL"),
        ):
            if col not in cot_cols:
                add_col("cotizaciones", col, ddl)
    # Asegurar columnas de estado/conversión en cotizaciones (v2.9)
    add_col("cotizaciones", "estado", "TEXT DEFAULT 'PENDIENTE'")
    add_col("cotizaciones", "venta_id", "INTEGER DEFAULT NULL")
    add_col("productos", "disponible_web", "INTEGER DEFAULT 1")
    add_col("productos", "sku", "TEXT DEFAULT ''")
    add_col("productos", "categoria", "TEXT DEFAULT 'AGUA'")
    add_col("productos", "unidad", "TEXT DEFAULT 'und'")
    add_col("productos", "descripcion_corta", "TEXT DEFAULT ''")
    add_col("productos", "descripcion_web", "TEXT DEFAULT ''")
    add_col("productos", "slug_web", "TEXT DEFAULT ''")
    add_col("productos", "imagen_web", "TEXT DEFAULT ''")
    add_col("productos", "imagen_hash", "TEXT DEFAULT ''")
    add_col("productos", "sds_filename", "TEXT DEFAULT ''")
    add_col("productos", "publicar_web", "INTEGER DEFAULT 0")
    add_col("productos", "en_modulo_paralelo", "INTEGER DEFAULT 0")
    add_col("productos", "stock_actual", "REAL DEFAULT 0")
    add_col("productos", "stock_minimo", "REAL DEFAULT 0")
    add_col("productos", "control_stock_web", "INTEGER DEFAULT 0")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS producto_stock_mov (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fecha TEXT NOT NULL,
            producto_codigo TEXT NOT NULL,
            tipo TEXT NOT NULL,
            cantidad REAL NOT NULL,
            saldo_resultante REAL NOT NULL DEFAULT 0,
            referencia TEXT DEFAULT '',
            notas TEXT DEFAULT '',
            creado_por TEXT DEFAULT '',
            creado TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    add_col("hielo_ventas", "dni", "TEXT DEFAULT ''")
    add_col("hielo_ventas", "ubicacion_maps", "TEXT DEFAULT ''")
    add_col("hielo_ventas", "cliente_id", "INTEGER REFERENCES clientes(id) ON DELETE SET NULL")
    add_col("hielo_stock_mov", "fecha_inicio", "TEXT DEFAULT ''")
    add_col("hielo_stock_mov", "hora_inicio", "TEXT DEFAULT ''")
    add_col("hielo_stock_mov", "fecha_fin", "TEXT DEFAULT ''")
    add_col("hielo_stock_mov", "hora_fin", "TEXT DEFAULT ''")
    add_col("lotes", "liberado_sin_qc", "INTEGER DEFAULT 0")
    add_col("lotes", "encargado_liberacion", "TEXT DEFAULT ''")
    # v4.0.0 Fase 1: columnas aditivas (cero pérdida de datos)
    add_col("productos", "origen_producto", "TEXT DEFAULT 'PRODUCIDO'")
    add_col("productos", "registro_sanitario", "TEXT DEFAULT ''")
    add_col("productos", "subcategoria", "TEXT DEFAULT ''")
    add_col("productos", "es_fiscalizado", "INTEGER DEFAULT 0")
    add_col("ventas", "sunat_portal_estado", "TEXT DEFAULT 'PENDIENTE_PORTAL'")
    add_col("ventas", "sunat_portal_nro", "TEXT DEFAULT ''")
    add_col("ventas", "sunat_nota_credito", "TEXT DEFAULT ''")
    add_col("ventas", "periodo_contable", "TEXT DEFAULT 'OPERATIVO'")
    add_col("compras", "periodo_contable", "TEXT DEFAULT 'OPERATIVO'")
    add_col("capital", "periodo_contable", "TEXT DEFAULT 'OPERATIVO'")
    add_col("hielo_ventas", "periodo_contable", "TEXT DEFAULT 'PREOPERATIVO'")
    add_col("hielo_ventas", "venta_oficial_id", "INTEGER DEFAULT NULL")
    add_col("hielo_ventas", "tipo_comprobante", "TEXT DEFAULT ''")
    add_col("hielo_ventas", "anulada", "INTEGER NOT NULL DEFAULT 0")
    add_col("hielo_ventas", "motivo_anulacion", "TEXT DEFAULT ''")
    add_col("hielo_ventas", "fecha_anulacion", "TEXT DEFAULT ''")
    add_col("hielo_ventas", "destino_devolucion", "TEXT DEFAULT ''")
    add_col("hielo_ventas", "monto_reembolso", "REAL NOT NULL DEFAULT 0")
    add_col("hielo_ventas", "estado_entrega", "TEXT NOT NULL DEFAULT 'ENTREGADO'")
    add_col("hielo_ventas", "fecha_entrega_programada", "TEXT DEFAULT ''")
    add_col("hielo_ventas", "hora_entrega_programada", "TEXT DEFAULT ''")
    add_col("hielo_ventas", "fecha_entrega_real", "TEXT DEFAULT ''")
    add_col("hielo_ventas", "sede_id", "INTEGER DEFAULT NULL")
    add_col("hielo_ventas", "sede_nombre", "TEXT DEFAULT ''")
    # v6.6.0: conexiones Hielo <-> Logística / Hoja de Ruta
    add_col("hoja_ruta_items", "ice15", "INTEGER DEFAULT 0")
    add_col("hoja_ruta_items", "ice30", "INTEGER DEFAULT 0")
    add_col("hoja_ruta_items", "sede_nombre", "TEXT DEFAULT ''")
    add_col("hoja_ruta_items", "maps_url", "TEXT DEFAULT ''")
    add_col("hoja_ruta_items", "hielo_venta_id", "INTEGER DEFAULT NULL")
    # v6.7.0: arqueo / cierre de caja diario
    conn.execute("""
        CREATE TABLE IF NOT EXISTS cierres_caja_diario (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fecha TEXT NOT NULL,
            esperado_efectivo REAL NOT NULL DEFAULT 0,
            esperado_yape_plin REAL NOT NULL DEFAULT 0,
            esperado_transferencia REAL NOT NULL DEFAULT 0,
            contado_efectivo REAL NOT NULL DEFAULT 0,
            contado_yape_plin REAL NOT NULL DEFAULT 0,
            contado_transferencia REAL NOT NULL DEFAULT 0,
            diferencia_efectivo REAL NOT NULL DEFAULT 0,
            diferencia_total REAL NOT NULL DEFAULT 0,
            estado TEXT NOT NULL DEFAULT 'CUADRADO',
            observaciones TEXT DEFAULT '',
            usuario TEXT DEFAULT '',
            creado TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cierres_caja_fecha ON cierres_caja_diario(fecha)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS cliente_sedes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            cliente_id INTEGER NOT NULL REFERENCES clientes(id) ON DELETE CASCADE,
            nombre_sede TEXT NOT NULL,
            distrito TEXT DEFAULT 'Ancón',
            direccion TEXT DEFAULT '',
            maps_url TEXT DEFAULT '',
            telefono TEXT DEFAULT '',
            referencia TEXT DEFAULT '',
            es_principal INTEGER DEFAULT 0,
            activo INTEGER DEFAULT 1,
            creado TEXT DEFAULT (datetime('now', 'localtime'))
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cliente_sedes_cli ON cliente_sedes(cliente_id)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS hielo_cobros (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            venta_id INTEGER NOT NULL REFERENCES hielo_ventas(id) ON DELETE CASCADE,
            fecha TEXT NOT NULL,
            monto REAL NOT NULL,
            medio_pago TEXT NOT NULL DEFAULT 'EFECTIVO',
            tipo TEXT NOT NULL DEFAULT 'CONTADO',
            notas TEXT DEFAULT '',
            creado_por TEXT DEFAULT '',
            creado TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_hielo_cobros_fecha ON hielo_cobros(fecha)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_hielo_cobros_venta ON hielo_cobros(venta_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_hielo_ventas_entrega ON hielo_ventas(estado_entrega, fecha_entrega_programada)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS hielo_insumos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            codigo TEXT UNIQUE NOT NULL,
            nombre TEXT NOT NULL,
            unidad TEXT NOT NULL DEFAULT 'und',
            stock_actual REAL NOT NULL DEFAULT 0,
            stock_minimo REAL NOT NULL DEFAULT 0,
            costo_unit REAL NOT NULL DEFAULT 0,
            activo INTEGER NOT NULL DEFAULT 1,
            notas TEXT DEFAULT '',
            creado TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS hielo_insumos_bom (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            producto_codigo TEXT NOT NULL,
            insumo_codigo TEXT NOT NULL,
            cantidad_por_bolsa REAL NOT NULL DEFAULT 1,
            UNIQUE(producto_codigo, insumo_codigo)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS hielo_insumos_mov (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fecha TEXT NOT NULL,
            insumo_codigo TEXT NOT NULL,
            tipo TEXT NOT NULL,
            cantidad REAL NOT NULL,
            venta_id INTEGER REFERENCES hielo_ventas(id) ON DELETE CASCADE,
            costo_total REAL NOT NULL DEFAULT 0,
            notas TEXT DEFAULT '',
            creado_por TEXT DEFAULT '',
            creado TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_hielo_insumos_mov_ins ON hielo_insumos_mov(insumo_codigo, fecha, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_hielo_insumos_mov_venta ON hielo_insumos_mov(venta_id)")
    add_col("hielo_gastos", "periodo_contable", "TEXT DEFAULT 'PREOPERATIVO'")
    add_col("hielo_gastos", "compra_oficial_id", "INTEGER DEFAULT NULL")
    add_col("hielo_gastos", "item_id", "INTEGER DEFAULT NULL")
    add_col("hielo_gastos", "item_cantidad", "REAL DEFAULT NULL")
    add_col("hielo_gastos", "item_codigo", "TEXT DEFAULT ''")
    add_col("hielo_gastos", "item_nombre", "TEXT DEFAULT ''")
    add_col("hielo_stock_mov", "ubicacion", "TEXT DEFAULT 'CONGELADORA'")
    add_col("hielo_stock_mov", "maquina_id", "INTEGER DEFAULT NULL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS hielo_maquinas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nombre TEXT NOT NULL,
            tipo TEXT NOT NULL DEFAULT 'MAQUINA_HIELO',
            capacidad_nominal_kg REAL NOT NULL DEFAULT 0,
            capacidad_real_kg REAL NOT NULL DEFAULT 0,
            bolsas_15kg_dia REAL NOT NULL DEFAULT 0,
            potencia_kw REAL NOT NULL DEFAULT 0,
            horas_dia REAL NOT NULL DEFAULT 24,
            adquisicion_tipo TEXT NOT NULL DEFAULT 'PREOPERATIVO_SIN_FACTURA',
            costo_adquisicion REAL NOT NULL DEFAULT 0,
            vida_util_meses INTEGER NOT NULL DEFAULT 60,
            estado TEXT NOT NULL DEFAULT 'OPERATIVA',
            notas TEXT DEFAULT '',
            creado TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("UPDATE cotizaciones SET estado='PENDIENTE' WHERE estado IS NULL OR TRIM(estado)='' OR UPPER(TRIM(estado))='EMITIDA'")
    # Índices de rendimiento (consultas frecuentes en dashboard, ventas, cotizaciones y auditoría)
    for idx_sql in (
        "CREATE INDEX IF NOT EXISTS idx_ventas_fecha ON ventas(fecha)",
        "CREATE INDEX IF NOT EXISTS idx_ventas_cliente ON ventas(cliente_id)",
        "CREATE INDEX IF NOT EXISTS idx_ventas_fase ON ventas(periodo_contable, fecha)",
        "CREATE INDEX IF NOT EXISTS idx_compras_fase ON compras(periodo_contable, fecha)",
        "CREATE INDEX IF NOT EXISTS idx_venta_items_venta ON venta_items(venta_id)",
        "CREATE INDEX IF NOT EXISTS idx_cotizaciones_fecha_estado ON cotizaciones(fecha, estado)",
        "CREATE INDEX IF NOT EXISTS idx_cot_items_cot ON cotizacion_items(cotizacion_id)",
        "CREATE INDEX IF NOT EXISTS idx_mov_inv_item_fecha ON movimientos_inv(item_id, fecha)",
        "CREATE INDEX IF NOT EXISTS idx_audit_modulo_id ON audit_log(modulo, id)",
        "CREATE INDEX IF NOT EXISTS idx_tarifas_prod_min ON tarifas(producto, min_qty)",
        "CREATE INDEX IF NOT EXISTS idx_hielo_ventas_prod_fecha ON hielo_ventas(producto, fecha)",
        "CREATE INDEX IF NOT EXISTS idx_hielo_ventas_fase ON hielo_ventas(periodo_contable, fecha)",
        "CREATE INDEX IF NOT EXISTS idx_hielo_gastos_fase ON hielo_gastos(periodo_contable, fecha)",
        "CREATE INDEX IF NOT EXISTS idx_hielo_stock_prod_fecha ON hielo_stock_mov(producto, fecha, id)",
        "CREATE INDEX IF NOT EXISTS idx_clientes_doc_num ON clientes(doc_num)",
        "CREATE INDEX IF NOT EXISTS idx_productos_sku ON productos(sku)",
        "CREATE INDEX IF NOT EXISTS idx_prod_stock_mov_cod ON producto_stock_mov(producto_codigo, fecha, id)",
    ):
        conn.execute(idx_sql)
    init_row = conn.execute("SELECT valor FROM config WHERE clave='erp_inicializado'").fetchone()
    if not init_row or init_row["valor"] != "1":
        ya_usado = any(
            conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0] > 0
            for tbl in ("activos", "ventas", "compras", "audit_log")
        )
        if ya_usado:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('erp_inicializado', '1')")


def init_db(db_path: Path | None = None) -> None:
    from models import BOM, ITEMS_DEFAULT, PRODUCTOS, TARIFAS_DEFAULT, ZONAS_ENTREGA_DEFAULT
    import security

    for d in (PROMOS_DIR, DOCS_DIR, PRODUCTOS_IMG_DIR, PRODUCTOS_SDS_DIR, BACKUPS_DIR, Path(db_path or DB_PATH).parent):
        d.mkdir(parents=True, exist_ok=True)

    with db_session(db_path) as conn:
        conn.executescript(SCHEMA)
        _ensure_migrations(conn)
        for k, v in CONFIG_DEFAULT.items():
            conn.execute("INSERT OR IGNORE INTO config(clave, valor) VALUES (?, ?)", (k, v))
        if conn.execute("SELECT COUNT(*) FROM productos").fetchone()[0] == 0:
            for cod, p in PRODUCTOS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO productos(codigo,nombre,litros,producible,cuenta_bidones,requiere_lote,activo,orden) "
                    "VALUES (?,?,?,?,?,?,1,?)",
                    (cod, p["nombre"], p["litros"], int(p["producible"]), int(p["cuenta_bidones"]),
                     int(p["requiere_lote"]), p["orden"]),
                )
        if conn.execute("SELECT COUNT(*) FROM tarifas").fetchone()[0] == 0:
            conn.executemany(
                "INSERT INTO tarifas(producto, min_qty, max_qty, precio, bonificacion_unidades, bonificacion_producto) "
                "VALUES (?,?,?,?,?,?)",
                TARIFAS_DEFAULT,
            )
        if conn.execute("SELECT COUNT(*) FROM zonas_entrega").fetchone()[0] == 0:
            conn.executemany(
                "INSERT OR IGNORE INTO zonas_entrega(orden, zona, distrito, minimo_ruta, minimo_inmediato, recargo_movilidad, activo) "
                "VALUES (?,?,?,?,?,?,1)",
                ZONAS_ENTREGA_DEFAULT,
            )
        for codigo, nombre, tipo, unidad, minimo, cuenta in ITEMS_DEFAULT:
            conn.execute(
                "INSERT OR IGNORE INTO items(codigo, nombre, tipo, unidad, stock_minimo, cuenta_pcge) "
                "VALUES (?,?,?,?,?,?)", (codigo, nombre, tipo, unidad, minimo, cuenta))
        if conn.execute("SELECT COUNT(*) FROM producto_bom").fetchone()[0] == 0:
            for prod_cod, bom_list in BOM.items():
                for item_cod, qty in bom_list:
                    conn.execute(
                        "INSERT OR IGNORE INTO producto_bom(producto_codigo, item_codigo, cantidad) VALUES (?,?,?)",
                        (prod_cod, item_cod, float(qty)),
                    )
        security.ensure_default_users(conn)
        _migrar_tarifario_v29(conn)
        _migrar_bid20r_v291(conn)
        _migrar_bicanal_v210(conn)
        _migrar_hielo_v211(conn)
        _migrar_v212_stock_distritos_hielo(conn)
        _migrar_v214_empresa_y_hielo(conn)
        _migrar_v216_clientes_y_hielo(conn)
        _migrar_v30_multilinea_sku_sync(conn)
        _asegurar_slugs_web(conn)
        _migrar_v40_fase1(conn)
        _migrar_v48_congeladora_y_sedes(conn)
        _migrar_v53_insumos_hielo(conn)
        _migrar_v53_metodos_pago(conn)
        _migrar_v60_erp_unificado(conn, db_path)
        _migrar_v61_insumos_y_bom_unificado(conn)
        _migrar_v66_conexiones(conn, db_path)
        _migrar_v70_fase_a(conn, db_path)
        _migrar_v80_fase_b(conn, db_path)
        _migrar_v81_horarios_notas(conn)


def _migrar_tarifario_v29(conn: sqlite3.Connection) -> None:
    """Migración idempotente al tarifario Minorista/Mayorista de 35 tramos (v2.9)."""
    from models import PRODUCTOS, TARIFAS_DEFAULT, ZONAS_ENTREGA_DEFAULT

    flag = conn.execute("SELECT valor FROM config WHERE clave='tarifario_estrategia_v29'").fetchone()
    if flag and flag["valor"] == "1":
        return
    # Asegurar existencia de productos de hielo/agua sin tocar productos personalizados
    for cod in ("AGUA10", "BID20C", "BID20R", "ICE15KG", "ICE3KG"):
        p = PRODUCTOS[cod]
        conn.execute(
            "INSERT OR IGNORE INTO productos(codigo,nombre,litros,producible,cuenta_bidones,requiere_lote,activo,orden) "
            "VALUES (?,?,?,?,?,?,1,?)",
            (cod, p["nombre"], p["litros"], int(p["producible"]), int(p["cuenta_bidones"]),
             int(p["requiere_lote"]), p["orden"]),
        )
    codigos_est = ("AGUA10", "BID20C", "BID20R", "ICE15KG", "ICE3KG")
    conn.execute(
        f"DELETE FROM tarifas WHERE producto IN ({','.join('?' * len(codigos_est))})",
        codigos_est,
    )
    nuevos_tramos = [t for t in TARIFAS_DEFAULT if t[0] in codigos_est]
    conn.executemany(
        "INSERT INTO tarifas(producto, min_qty, max_qty, precio, bonificacion_unidades, bonificacion_producto) "
        "VALUES (?,?,?,?,?,?)",
        nuevos_tramos,
    )
    for orden, zona, distrito, min_r, min_i, recargo in ZONAS_ENTREGA_DEFAULT:
        row_z = conn.execute(
            "SELECT id FROM zonas_entrega WHERE LOWER(TRIM(distrito))=LOWER(TRIM(?))",
            (distrito,),
        ).fetchone()
        if row_z:
            conn.execute(
                "UPDATE zonas_entrega SET orden=?, zona=?, minimo_ruta=?, minimo_inmediato=?, recargo_movilidad=?, activo=1 WHERE id=?",
                (orden, zona, min_r, min_i, recargo, row_z["id"]),
            )
        else:
            conn.execute(
                "INSERT INTO zonas_entrega(orden, zona, distrito, minimo_ruta, minimo_inmediato, recargo_movilidad, activo) "
                "VALUES (?,?,?,?,?,?,1)",
                (orden, zona, distrito, min_r, min_i, recargo),
            )
    conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('tarifario_estrategia_v29', '1')")


def _migrar_bid20r_v291(conn: sqlite3.Connection) -> None:
    """Migración idempotente v2.9.1: BID20R 1 u.=S/14.00 y 2 u.=S/11.50 sin inversión de precio."""
    from models import TARIFAS_DEFAULT

    flag = conn.execute("SELECT valor FROM config WHERE clave='tarifario_bid20r_v291'").fetchone()
    if flag and flag["valor"] == "1":
        return
    conn.execute("DELETE FROM tarifas WHERE producto='BID20R'")
    tramos_bid20r = [t for t in TARIFAS_DEFAULT if t[0] == "BID20R"]
    conn.executemany(
        "INSERT INTO tarifas(producto, min_qty, max_qty, precio, bonificacion_unidades, bonificacion_producto) "
        "VALUES (?,?,?,?,?,?)",
        tramos_bid20r,
    )
    conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('tarifario_bid20r_v291', '1')")


def _migrar_bicanal_v210(conn: sqlite3.Connection) -> None:
    """Migración idempotente v2.10: modelo bicanal (29 filas) y 16 distritos individuales."""
    from models import PRODUCTOS, TARIFAS_DEFAULT, ZONAS_ENTREGA_DEFAULT

    flag = conn.execute("SELECT valor FROM config WHERE clave='tarifario_bicanal_v210'").fetchone()
    if flag and flag["valor"] == "1":
        return
    codigos_est = ("AGUA10", "BID20C", "BID20R", "ICE15KG", "ICE3KG")
    for cod in codigos_est:
        p = PRODUCTOS[cod]
        conn.execute(
            "INSERT OR IGNORE INTO productos(codigo,nombre,litros,producible,cuenta_bidones,requiere_lote,activo,orden) "
            "VALUES (?,?,?,?,?,?,1,?)",
            (cod, p["nombre"], p["litros"], int(p["producible"]), int(p["cuenta_bidones"]),
             int(p["requiere_lote"]), p["orden"]),
        )
    conn.execute(
        f"DELETE FROM tarifas WHERE producto IN ({','.join('?' * len(codigos_est))})",
        codigos_est,
    )
    nuevos_tramos = [t for t in TARIFAS_DEFAULT if t[0] in codigos_est]
    conn.executemany(
        "INSERT INTO tarifas(producto, min_qty, max_qty, precio, bonificacion_unidades, bonificacion_producto) "
        "VALUES (?,?,?,?,?,?)",
        nuevos_tramos,
    )
    # Reemplazar registro combinado legado por distritos individuales
    conn.execute(
        "DELETE FROM zonas_entrega WHERE LOWER(TRIM(distrito))=LOWER(TRIM(?))",
        ("Los Olivos, Comas, otros",),
    )
    for orden, zona, distrito, min_r, min_i, recargo in ZONAS_ENTREGA_DEFAULT:
        row_z = conn.execute(
            "SELECT id FROM zonas_entrega WHERE LOWER(TRIM(distrito))=LOWER(TRIM(?))",
            (distrito,),
        ).fetchone()
        if row_z:
            conn.execute(
                "UPDATE zonas_entrega SET orden=?, zona=?, minimo_ruta=?, minimo_inmediato=?, recargo_movilidad=?, activo=1 WHERE id=?",
                (orden, zona, min_r, min_i, recargo, row_z["id"]),
            )
        else:
            conn.execute(
                "INSERT INTO zonas_entrega(orden, zona, distrito, minimo_ruta, minimo_inmediato, recargo_movilidad, activo) "
                "VALUES (?,?,?,?,?,?,1)",
                (orden, zona, distrito, min_r, min_i, recargo),
            )
    conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('tarifario_bicanal_v210', '1')")


def _migrar_hielo_v211(conn: sqlite3.Connection) -> None:
    """Migración idempotente v2.11: actualiza solo tramos de Hielo 1.5 kg y 3 kg."""
    from models import PRODUCTOS, TARIFAS_DEFAULT

    flag = conn.execute("SELECT valor FROM config WHERE clave='tarifario_hielo_v211'").fetchone()
    if flag and flag["valor"] == "1":
        return
    codigos_hielo = ("ICE15KG", "ICE3KG")
    for cod in codigos_hielo:
        p = PRODUCTOS[cod]
        conn.execute(
            "INSERT OR IGNORE INTO productos(codigo,nombre,litros,producible,cuenta_bidones,requiere_lote,activo,orden) "
            "VALUES (?,?,?,?,?,?,1,?)",
            (cod, p["nombre"], p["litros"], int(p["producible"]), int(p["cuenta_bidones"]),
             int(p["requiere_lote"]), p["orden"]),
        )
    conn.execute("DELETE FROM tarifas WHERE producto IN ('ICE15KG', 'ICE3KG')")
    nuevos_tramos = [t for t in TARIFAS_DEFAULT if t[0] in codigos_hielo]
    conn.executemany(
        "INSERT INTO tarifas(producto, min_qty, max_qty, precio, bonificacion_unidades, bonificacion_producto) "
        "VALUES (?,?,?,?,?,?)",
        nuevos_tramos,
    )
    conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('tarifario_hielo_v211', '1')")


def _migrar_v212_stock_distritos_hielo(conn: sqlite3.Connection) -> None:
    """Migración idempotente v2.12: tope 50/25 en hielo, 7 distritos con delivery aparte y stock web."""
    from models import PRODUCTOS, TARIFAS_DEFAULT, ZONAS_ENTREGA_DEFAULT

    flag = conn.execute("SELECT valor FROM config WHERE clave='migracion_v212'").fetchone()
    if flag and flag["valor"] == "1":
        return
    # 1. Reemplazar tarifas de hielo por los 4+4 tramos con tope exacto (50 / 25)
    codigos_hielo = ("ICE15KG", "ICE3KG")
    for cod in codigos_hielo:
        p = PRODUCTOS[cod]
        conn.execute(
            "INSERT OR IGNORE INTO productos(codigo,nombre,litros,producible,cuenta_bidones,requiere_lote,activo,disponible_web,orden) "
            "VALUES (?,?,?,?,?,?,1,1,?)",
            (cod, p["nombre"], p["litros"], int(p["producible"]), int(p["cuenta_bidones"]),
             int(p["requiere_lote"]), p["orden"]),
        )
    conn.execute("DELETE FROM tarifas WHERE producto IN ('ICE15KG', 'ICE3KG')")
    conn.executemany(
        "INSERT INTO tarifas(producto, min_qty, max_qty, precio, bonificacion_unidades, bonificacion_producto) "
        "VALUES (?,?,?,?,?,?)",
        [t for t in TARIFAS_DEFAULT if t[0] in codigos_hielo],
    )
    # 2. Reemplazar zonas_entrega con los 7 distritos simplificados (envío programado + delivery aparte)
    conn.execute("DELETE FROM zonas_entrega")
    conn.executemany(
        "INSERT INTO zonas_entrega(orden, zona, distrito, minimo_ruta, minimo_inmediato, recargo_movilidad, activo) "
        "VALUES (?,?,?,?,?,?,1)",
        ZONAS_ENTREGA_DEFAULT,
    )
    # 3. Stock web inicial: AGUA10 y BID20R (y ICE5KG si existe) en Sin stock (0)
    conn.execute("UPDATE productos SET disponible_web=0 WHERE codigo IN ('AGUA10', 'BID20R', 'ICE5KG')")
    conn.execute("UPDATE productos SET disponible_web=1 WHERE codigo IN ('ICE15KG', 'ICE3KG', 'BID20C')")
    conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('migracion_v212', '1')")


def _migrar_v214_empresa_y_hielo(conn: sqlite3.Connection) -> None:
    """Migración idempotente v2.14: RUC 20617024960, teléfono 981190707 y backfill Kardex Hielo."""
    flag = conn.execute("SELECT valor FROM config WHERE clave='empresa_datos_v214'").fetchone()
    if not flag or flag["valor"] != "1":
        ruc_row = conn.execute("SELECT valor FROM config WHERE clave='ruc'").fetchone()
        if not ruc_row or (ruc_row["valor"] or "").strip() in ("", "20612345678", "20600000000"):
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('ruc', '20617024960')")
        tel_row = conn.execute("SELECT valor FROM config WHERE clave='telefono'").fetchone()
        if not tel_row or not (tel_row["valor"] or "").strip():
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('telefono', '981190707')")
        cta_row = conn.execute("SELECT valor FROM config WHERE clave='doc_cuentas_pago'").fetchone()
        if cta_row and "987 654 321" in (cta_row["valor"] or ""):
            conn.execute(
                "INSERT OR REPLACE INTO config(clave, valor) VALUES ('doc_cuentas_pago', ?)",
                (cta_row["valor"].replace("987 654 321", "981 190 707"),),
            )
        conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('empresa_datos_v214', '1')")

    # Backfill Kardex SOLO de ventas de hielo activas y ya ENTREGADAS (nunca PROGRAMADO ni anuladas)
    huerfanas = conn.execute(
        "SELECT id, fecha, fecha_entrega_real, producto, cantidad, bonificacion, cliente_nombre, creado_por "
        "FROM hielo_ventas "
        "WHERE COALESCE(anulada, 0) = 0 "
        "AND COALESCE(estado_entrega, 'ENTREGADO') = 'ENTREGADO' "
        "AND id NOT IN (SELECT venta_id FROM hielo_stock_mov WHERE venta_id IS NOT NULL)"
    ).fetchall()
    for hv in huerfanas:
        tot_b = int(hv["cantidad"] or 0) + max(0, int(hv["bonificacion"] or 0))
        bono_txt = f" (+{int(hv['bonificacion'])} bono)" if int(hv["bonificacion"] or 0) > 0 else ""
        f_ref = (hv["fecha_entrega_real"] or hv["fecha"] or "")[:10]
        conn.execute(
            "INSERT INTO hielo_stock_mov(fecha, producto, tipo, cantidad, venta_id, ubicacion, notas, creado_por) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                f_ref, hv["producto"], "VENTA", tot_b, hv["id"], "CONGELADORA",
                f"Venta #{hv['id']} — {(hv['cliente_nombre'] or '')[:80]}{bono_txt}",
                hv["creado_por"] or "",
            ),
        )


def _migrar_v216_clientes_y_hielo(conn: sqlite3.Connection) -> None:
    """Migración idempotente v2.16:
    - Garantiza existencia de 'Clientes varios' activo.
    - Backfill no destructivo de clientes desde hielo_ventas hacia clientes.
    - Backfill no destructivo de horarios en hielo_stock_mov desde notas existentes.
    """
    from services import (
        analizar_horario_en_notas_hielo,
        asegurar_cliente_desde_venta,
        obtener_o_crear_clientes_varios,
    )

    varios_id = obtener_o_crear_clientes_varios(conn)

    sin_cid = conn.execute(
        "SELECT id, cliente_nombre, dni, telefono, distrito, ubicacion_maps "
        "FROM hielo_ventas WHERE cliente_id IS NULL"
    ).fetchall()
    for hv in sin_cid:
        nom = (hv["cliente_nombre"] or "").strip()
        if not nom or nom.lower() in ("cliente varios", "clientes varios", "varios", "publico general", "público general"):
            cid = varios_id
        else:
            cid = asegurar_cliente_desde_venta(
                conn,
                nombre=nom,
                doc_num=(hv["dni"] or "").strip(),
                telefono=(hv["telefono"] or "").strip(),
                zona=(hv["distrito"] or "Ancón").strip() or "Ancón",
                maps_url=(hv["ubicacion_maps"] or "").strip(),
                comentario="Auto-guardado desde Ventas Hielo",
            )
        conn.execute("UPDATE hielo_ventas SET cliente_id=? WHERE id=?", (cid, hv["id"]))

    sin_hora = conn.execute(
        "SELECT id, fecha, notas FROM hielo_stock_mov "
        "WHERE (hora_inicio IS NULL OR TRIM(hora_inicio)='') AND notas IS NOT NULL AND TRIM(notas)!='' "
        "AND venta_id IS NULL"
    ).fetchall()
    for m in sin_hora:
        parsed = analizar_horario_en_notas_hielo(m["notas"], str(m["fecha"] or "")[:10])
        if parsed["hora_inicio"] or parsed["hora_fin"]:
            conn.execute(
                "UPDATE hielo_stock_mov SET fecha_inicio=?, hora_inicio=?, fecha_fin=?, hora_fin=? WHERE id=?",
                (
                    parsed["fecha_inicio"],
                    parsed["hora_inicio"],
                    parsed["fecha_fin"],
                    parsed["hora_fin"],
                    m["id"],
                ),
            )


def _migrar_v30_multilinea_sku_sync(conn: sqlite3.Connection) -> None:
    """Migración idempotente v3.0: SKU, categorías multi-línea, control de publicación web,
    caja paralela configurable y direccion_web vacía por defecto."""
    from models import SKU_DEFAULT_MAP

    flag = conn.execute("SELECT valor FROM config WHERE clave='migracion_v30_multilinea'").fetchone()
    if flag and flag["valor"] == "1":
        return

    cat_map = {
        "AGUA10": "AGUA",
        "BID20C": "AGUA",
        "BID20R": "AGUA",
        "ICE15KG": "HIELO",
        "ICE3KG": "HIELO",
        "ICE5KG": "HIELO",
        "ACC": "ACCESORIOS",
    }
    uni_map = {
        "AGUA10": "botella",
        "BID20C": "bidón",
        "BID20R": "bidón",
        "ICE15KG": "bolsa",
        "ICE3KG": "bolsa",
        "ICE5KG": "bolsa",
        "ACC": "und",
    }
    pub_web_inicial = {"AGUA10", "BID20C", "BID20R", "ICE15KG", "ICE3KG"}
    paralelo_inicial = {"ICE15KG", "ICE3KG"}

    prods = conn.execute("SELECT codigo, sku, categoria, unidad, publicar_web, en_modulo_paralelo FROM productos").fetchall()
    for p in prods:
        cod = (p["codigo"] or "").strip().upper()
        cat = (p["categoria"] or "").strip().upper()
        if not cat or (cod in cat_map and cat == "AGUA" and cat_map[cod] != "AGUA"):
            cat = cat_map.get(cod, "OTROS")
        elif cod not in cat_map and not cat:
            cat = "OTROS"
        sku = (p["sku"] or "").strip().upper()
        if not sku:
            sku = SKU_DEFAULT_MAP.get(cod, f"AQN-OTR-{cod[:8]}")
        uni = (p["unidad"] or "").strip() or uni_map.get(cod, "und")
        if cod in uni_map and uni == "und" and uni_map[cod] != "und":
            uni = uni_map[cod]
        pub = 1 if cod in pub_web_inicial else int(p["publicar_web"] or 0)
        par = 1 if cod in paralelo_inicial else int(p["en_modulo_paralelo"] or 0)
        conn.execute(
            "UPDATE productos SET sku=?, categoria=?, unidad=?, publicar_web=?, en_modulo_paralelo=? WHERE codigo=?",
            (sku, cat, uni, pub, par, p["codigo"]),
        )

    # Asegurar claves de config nuevas (direccion_web VACÍA por defecto para ocultar en la web)
    conn.execute("INSERT OR IGNORE INTO config(clave, valor) VALUES ('direccion_web', '')")
    for k, v in (
        ("web_auto_sync", "1"),
        ("web_sync_pendiente", "0"),
        ("web_sync_motivo", ""),
        ("web_sync_ultimo_ok", ""),
        ("web_sync_ultimo_estado", ""),
        ("web_sync_ultimo_detalle", ""),
    ):
        conn.execute("INSERT OR IGNORE INTO config(clave, valor) VALUES (?, ?)", (k, v))

    conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('migracion_v30_multilinea', '1')")


def _asegurar_slugs_web(conn: sqlite3.Connection) -> None:
    """Asigna de forma idempotente un slug_web determinista a cada producto sin slug."""
    from services import generar_slug_web

    usados = {
        (r["slug_web"] or "").strip().lower()
        for r in conn.execute("SELECT slug_web FROM productos WHERE slug_web IS NOT NULL AND TRIM(slug_web)!=''")
    }
    sin_slug = conn.execute(
        "SELECT codigo, nombre FROM productos WHERE slug_web IS NULL OR TRIM(slug_web)=''"
    ).fetchall()
    for row in sin_slug:
        base = generar_slug_web(row["codigo"], row["nombre"])
        slug = base
        idx = 2
        while slug in usados:
            suf = f"-{idx}"
            slug = f"{base[:60 - len(suf)]}{suf}"
            idx += 1
        usados.add(slug)
        conn.execute("UPDATE productos SET slug_web=? WHERE codigo=?", (slug, row["codigo"]))


def _migrar_v40_fase1(conn: sqlite3.Connection) -> None:
    """Migración idempotente v4.0.0 Fase 1 (aditiva, cero pérdida de datos):
    - Siembra la máquina inicial de 120 kg/24h (nominal 89 kg/día, ~59 bolsas 1.5 kg/día).
    - Asegura periodo_contable='PREOPERATIVO' en registros previos de hielo.
    - Asegura ubicacion='CAMARA_FRIO' en movimientos previos de hielo.
    - Asegura origen_producto='PRODUCIDO' en filas nulas/vacías.
    """
    if conn.execute("SELECT COUNT(*) FROM hielo_maquinas").fetchone()[0] == 0:
        conn.execute(
            "INSERT INTO hielo_maquinas("
            "nombre, tipo, capacidad_nominal_kg, capacidad_real_kg, bolsas_15kg_dia, "
            "potencia_kw, horas_dia, adquisicion_tipo, costo_adquisicion, vida_util_meses, estado, notas"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "Máquina de Hielo 120 kg/24h",
                "MAQUINA_HIELO",
                120.0,
                89.0,
                59.0,
                0.65,
                24.0,
                "PREOPERATIVO_SIN_FACTURA",
                0.0,
                60,
                "OPERATIVA",
                "Equipo inicial preoperativo (sin factura). Rendimiento real ~89 kg/día (~59 bolsas 1.5 kg/24h).",
            ),
        )
    conn.execute(
        "UPDATE hielo_ventas SET periodo_contable='PREOPERATIVO' "
        "WHERE periodo_contable IS NULL OR TRIM(periodo_contable)=''"
    )
    conn.execute(
        "UPDATE hielo_gastos SET periodo_contable='PREOPERATIVO' "
        "WHERE periodo_contable IS NULL OR TRIM(periodo_contable)=''"
    )
    conn.execute(
        "UPDATE hielo_stock_mov SET ubicacion='CONGELADORA' "
        "WHERE ubicacion IS NULL OR TRIM(ubicacion)=''"
    )
    conn.execute(
        "UPDATE productos SET origen_producto='PRODUCIDO' "
        "WHERE origen_producto IS NULL OR TRIM(origen_producto)=''"
    )
    conn.execute(
        "UPDATE ventas SET sunat_portal_estado='PENDIENTE_PORTAL' "
        "WHERE sunat_portal_estado IS NULL OR TRIM(sunat_portal_estado)=''"
    )


def reconciliar_kardex_hielo(conn: sqlite3.Connection) -> Dict[str, int]:
    """Garantiza invariantes del Kardex de hielo (solo toca filas tipo='VENTA' vinculadas a hielo_ventas):
    1. Elimina cualquier salida tipo='VENTA' cuyo pedido esté en PROGRAMADO, no exista, o esté anulado sin entrega.
    2. Asegura exactamente 1 salida tipo='VENTA' con cantidad+bonificación para cada venta activa ENTREGADA.
    No modifica MERMA, DEVOLUCION_VENTA ni movimientos manuales de producción/compra/ajuste.
    """
    eliminados_prog = 0
    faltantes_creados = 0
    corregidos = 0

    ventas_rows = conn.execute(
        "SELECT id, fecha, fecha_entrega_real, producto, cantidad, bonificacion, cliente_nombre, "
        "creado_por, COALESCE(anulada, 0) AS anulada, "
        "COALESCE(destino_devolucion, '') AS destino_devolucion, "
        "COALESCE(estado_entrega, 'ENTREGADO') AS estado_entrega "
        "FROM hielo_ventas"
    ).fetchall()
    ventas_map = {int(r["id"]): r for r in ventas_rows}

    movs_venta = conn.execute(
        "SELECT id, venta_id, producto, cantidad, fecha FROM hielo_stock_mov "
        "WHERE tipo='VENTA' AND venta_id IS NOT NULL ORDER BY id ASC"
    ).fetchall()
    movs_por_venta: Dict[int, List[sqlite3.Row]] = {}
    for mv in movs_venta:
        vid = int(mv["venta_id"])
        hv = ventas_map.get(vid)
        if not hv:
            conn.execute("DELETE FROM hielo_stock_mov WHERE id=?", (int(mv["id"]),))
            eliminados_prog += 1
            continue
        est_ent = (hv["estado_entrega"] or "ENTREGADO").strip().upper()
        anulada = int(hv["anulada"] or 0) == 1
        dest = (hv["destino_devolucion"] or "").strip().upper()
        if est_ent == "PROGRAMADO" or (anulada and dest == "NO_ENTREGADO"):
            conn.execute("DELETE FROM hielo_stock_mov WHERE id=?", (int(mv["id"]),))
            eliminados_prog += 1
            continue
        movs_por_venta.setdefault(vid, []).append(mv)

    for vid, hv in ventas_map.items():
        if int(hv["anulada"] or 0) == 1:
            continue
        if (hv["estado_entrega"] or "ENTREGADO").strip().upper() != "ENTREGADO":
            continue
        tot_b = int(hv["cantidad"] or 0) + max(0, int(hv["bonificacion"] or 0))
        prod = (hv["producto"] or "").strip().upper()
        f_ref = (hv["fecha_entrega_real"] or hv["fecha"] or "")[:10]
        lista = movs_por_venta.get(vid, [])
        if not lista:
            bono_txt = f" (+{int(hv['bonificacion'])} bono)" if int(hv["bonificacion"] or 0) > 0 else ""
            conn.execute(
                "INSERT INTO hielo_stock_mov(fecha, producto, tipo, cantidad, venta_id, ubicacion, notas, creado_por) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    f_ref, prod, "VENTA", tot_b, vid, "CONGELADORA",
                    f"Venta #{vid} — {(hv['cliente_nombre'] or '')[:80]}{bono_txt}",
                    (hv["creado_por"] or "")[:64],
                ),
            )
            faltantes_creados += 1
        else:
            keep = lista[0]
            if len(lista) > 1:
                for dup in lista[1:]:
                    conn.execute("DELETE FROM hielo_stock_mov WHERE id=?", (int(dup["id"]),))
                    corregidos += 1
            if int(keep["cantidad"] or 0) != tot_b or (keep["producto"] or "").strip().upper() != prod:
                conn.execute(
                    "UPDATE hielo_stock_mov SET producto=?, cantidad=?, fecha=? WHERE id=?",
                    (prod, tot_b, f_ref, int(keep["id"])),
                )
                corregidos += 1

    return {
        "eliminados_programados": eliminados_prog,
        "faltantes_creados": faltantes_creados,
        "corregidos": corregidos,
    }


def _migrar_v48_congeladora_y_sedes(conn: sqlite3.Connection) -> None:
    """Migración idempotente v4.8.0 (aditiva, cero pérdida de datos):
    - Reconcilia siempre el Kardex de hielo para que ningún pedido PROGRAMADO descuente stock.
    - Una sola vez: migra stock actual de 'CAMARA_FRIO' a 'CONGELADORA' (339L real),
      siembra Congeladora 339L (OPERATIVA, 442 kWh/año = 1.3 kWh/año/L) y
      Cámara de Frío (PLANIFICADA, aún sin invertir).
    """
    reconciliar_kardex_hielo(conn)

    flag = conn.execute("SELECT valor FROM config WHERE clave='migracion_congeladora_339l_v48'").fetchone()
    if flag and flag["valor"] == "1":
        return

    conn.execute(
        "UPDATE hielo_stock_mov SET ubicacion='CONGELADORA' "
        "WHERE ubicacion IS NULL OR TRIM(ubicacion)='' OR UPPER(TRIM(ubicacion))='CAMARA_FRIO'"
    )

    if conn.execute("SELECT COUNT(*) FROM hielo_maquinas WHERE tipo='CONGELADORA'").fetchone()[0] == 0:
        conn.execute(
            "INSERT INTO hielo_maquinas("
            "nombre, tipo, capacidad_nominal_kg, capacidad_real_kg, bolsas_15kg_dia, "
            "potencia_kw, horas_dia, adquisicion_tipo, costo_adquisicion, vida_util_meses, estado, notas"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "Congeladora 339L (Almacenamiento actual)",
                "CONGELADORA",
                0.0,
                0.0,
                0.0,
                0.0505,
                24.0,
                "PREOPERATIVO_SIN_FACTURA",
                0.0,
                60,
                "OPERATIVA",
                "339 L · 442 kWh/año (1.3 kWh/año/litro ≈ 1.21 kWh/día). Almacenamiento actual de bolsas listas.",
            ),
        )

    if conn.execute("SELECT COUNT(*) FROM hielo_maquinas WHERE tipo='CAMARA_FRIO'").fetchone()[0] == 0:
        conn.execute(
            "INSERT INTO hielo_maquinas("
            "nombre, tipo, capacidad_nominal_kg, capacidad_real_kg, bolsas_15kg_dia, "
            "potencia_kw, horas_dia, adquisicion_tipo, costo_adquisicion, vida_util_meses, estado, notas"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "Cámara de Frío (Planificada)",
                "CAMARA_FRIO",
                0.0,
                0.0,
                0.0,
                0.0,
                24.0,
                "CON_FACTURA_RUC",
                0.0,
                60,
                "PLANIFICADA",
                "Aún sin invertir; planificada junto con nueva máquina fabricadora de hielo (300–600 kg/día).",
            ),
        )

    conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('migracion_congeladora_339l_v48', '1')")


def _migrar_v53_insumos_hielo(conn: sqlite3.Connection) -> None:
    """Semilla idempotente de insumos de empaque de hielo y su BOM (v5.3.0)."""
    default_insumos = [
        ("BOLSA_15KG", "Bolsa Hielo 1.5 kg", "und", 0.0, 200.0, 0.18, "Bolsa plástica grado alimenticio para hielo 1.5 kg"),
        ("BOLSA_3KG", "Bolsa Hielo 3 kg", "und", 0.0, 100.0, 0.28, "Bolsa plástica grado alimenticio para hielo 3 kg"),
        ("PRECINTO_HIELO", "Precinto / Zunchillo de sellado", "und", 0.0, 300.0, 0.04, "Precinto de seguridad para sellado de bolsas"),
    ]
    for cod, nom, uni, st, smin, cu, notas in default_insumos:
        conn.execute(
            "INSERT OR IGNORE INTO hielo_insumos(codigo, nombre, unidad, stock_actual, stock_minimo, costo_unit, activo, notas) "
            "VALUES (?,?,?,?,?,?,1,?)",
            (cod, nom, uni, st, smin, cu, notas),
        )
    default_bom = [
        ("ICE15KG", "BOLSA_15KG", 1.0),
        ("ICE15KG", "PRECINTO_HIELO", 1.0),
        ("ICE3KG", "BOLSA_3KG", 1.0),
        ("ICE3KG", "PRECINTO_HIELO", 1.0),
    ]
    for prod_cod, ins_cod, qty in default_bom:
        conn.execute(
            "INSERT OR IGNORE INTO hielo_insumos_bom(producto_codigo, insumo_codigo, cantidad_por_bolsa) "
            "VALUES (?,?,?)",
            (prod_cod, ins_cod, qty),
        )


def _migrar_v53_metodos_pago(conn: sqlite3.Connection) -> None:
    """Migración idempotente v5.3: Yape 950156536, Plin 930341213 y campos bancarios editables."""
    flag = conn.execute("SELECT valor FROM config WHERE clave='migracion_metodos_pago_v53'").fetchone()
    if flag and flag["valor"] == "1":
        return
    defaults = {
        "pago_yape_numero": "950156536",
        "pago_yape_titular": "",
        "pago_plin_numero": "930341213",
        "pago_plin_titular": "",
        "pago_banco_nombre": "",
        "pago_banco_cuenta": "",
        "pago_banco_cci": "",
        "pago_banco_titular": "",
    }
    for k, v in defaults.items():
        row = conn.execute("SELECT valor FROM config WHERE clave=?", (k,)).fetchone()
        if row is None or (k in ("pago_yape_numero", "pago_plin_numero") and not (row["valor"] or "").strip()):
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES (?, ?)", (k, v))
    cta_row = conn.execute("SELECT valor FROM config WHERE clave='doc_cuentas_pago'").fetchone()
    cta_val = (cta_row["valor"] if cta_row else "") or ""
    if not cta_val.strip() or cta_val.strip() == "BCP Soles · Yape/Plin: 981 190 707":
        conn.execute(
            "INSERT OR REPLACE INTO config(clave, valor) VALUES ('doc_cuentas_pago', ?)",
            ("Yape: 950 156 536 · Plin: 930 341 213",),
        )
    conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('migracion_metodos_pago_v53', '1')")


def _migrar_v60_erp_unificado(conn: sqlite3.Connection, db_path: Path | None = None) -> None:
    """Migración idempotente v6.0.0: ERP unificado con punto de restauración automático."""
    flag = conn.execute("SELECT valor FROM config WHERE clave='migracion_v60_unificado'").fetchone()
    if flag and flag["valor"] == "1":
        return

    target = Path(db_path or DB_PATH)
    tiene_datos = False
    try:
        for tbl in ("hielo_ventas", "ventas", "compras"):
            if conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0] > 0:
                tiene_datos = True
                break
    except sqlite3.OperationalError:
        tiene_datos = False

    backup_name = ""
    if tiene_datos and target.exists() and target.stat().st_size > 4096:
        try:
            bk_path = crear_backup("pre_fusion_v60", target)
            backup_name = bk_path.name
        except Exception:
            backup_name = ""

    for tbl in ("ventas", "compras", "capital"):
        conn.execute(
            f"UPDATE {tbl} SET periodo_contable='OPERATIVO' "
            "WHERE periodo_contable IS NULL OR TRIM(periodo_contable)=''"
        )
    if backup_name:
        conn.execute(
            "INSERT OR REPLACE INTO config(clave, valor) VALUES ('punto_restauracion_v60', ?)",
            (backup_name,),
        )
    conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('migracion_v60_unificado', '1')")


def _migrar_v61_insumos_y_bom_unificado(conn: sqlite3.Connection) -> None:
    """Migración idempotente v6.1.0: refleja materiales de hielo en `items` y `producto_bom`."""
    empaque_items = [
        ("BOLSA_15KG", "Bolsa Hielo 1.5 kg", "EMPAQUE_HIELO", "und", 0.0, 200.0, 0.18, "2611"),
        ("BOLSA_3KG", "Bolsa Hielo 3 kg", "EMPAQUE_HIELO", "und", 0.0, 100.0, 0.28, "2611"),
        ("PRECINTO_HIELO", "Precinto / Zunchillo Hielo", "EMPAQUE_HIELO", "und", 0.0, 300.0, 0.04, "2611"),
    ]
    for cod, nom, tipo, uni, stk, smin, cu, pcge in empaque_items:
        conn.execute(
            "INSERT OR IGNORE INTO items(codigo, nombre, tipo, unidad, stock, stock_minimo, costo_promedio, cuenta_pcge) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (cod, nom, tipo, uni, stk, smin, cu, pcge),
        )
    bom_hielo = [
        ("ICE15KG", "BOLSA_15KG", 1.0),
        ("ICE15KG", "PRECINTO_HIELO", 1.0),
        ("ICE3KG", "BOLSA_3KG", 1.0),
        ("ICE3KG", "PRECINTO_HIELO", 1.0),
    ]
    for prod_cod, item_cod, qty in bom_hielo:
        conn.execute(
            "INSERT OR IGNORE INTO producto_bom(producto_codigo, item_codigo, cantidad) VALUES (?,?,?)",
            (prod_cod, item_cod, qty),
        )


def _migrar_v66_conexiones(conn: sqlite3.Connection, db_path: Path | None = None) -> None:
    """Migración idempotente v6.6.0: backup automático + vinculación histórica de clientes en Hielo."""
    flag = conn.execute("SELECT valor FROM config WHERE clave='migracion_v66_conexiones'").fetchone()
    if flag and flag["valor"] == "1":
        return

    target = Path(db_path or DB_PATH)
    tiene_datos = False
    try:
        for tbl in ("hielo_ventas", "ventas", "compras", "hielo_gastos"):
            if conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0] > 0:
                tiene_datos = True
                break
    except sqlite3.OperationalError:
        tiene_datos = False

    backup_name = ""
    if tiene_datos and target.exists() and target.stat().st_size > 4096:
        try:
            bk_path = crear_backup("pre_v66_conexiones", target)
            backup_name = bk_path.name
        except Exception:
            backup_name = ""

    # Vincular ventas históricas de hielo con clientes activos existentes cuando coincida el nombre
    sin_cli = conn.execute(
        "SELECT id, cliente_nombre FROM hielo_ventas "
        "WHERE cliente_id IS NULL AND TRIM(COALESCE(cliente_nombre,'')) != '' "
        "AND LOWER(TRIM(cliente_nombre)) NOT IN ('clientes varios','cliente varios','varios','publico general','público general')"
    ).fetchall()
    for hv in sin_cli:
        match = conn.execute(
            "SELECT id FROM clientes WHERE activo=1 AND LOWER(TRIM(nombre))=LOWER(TRIM(?)) "
            "ORDER BY id ASC LIMIT 1",
            (hv["cliente_nombre"],),
        ).fetchone()
        if match:
            conn.execute("UPDATE hielo_ventas SET cliente_id=? WHERE id=?", (int(match["id"]), int(hv["id"])))

    if backup_name:
        conn.execute(
            "INSERT OR REPLACE INTO config(clave, valor) VALUES ('punto_restauracion_v66', ?)",
            (backup_name,),
        )
    conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('migracion_v66_conexiones', '1')")


def _migrar_v70_fase_a(conn: sqlite3.Connection, db_path: Path | None = None) -> None:
    """Migración idempotente v7.0.0 (Fase A): crea punto de restauración automático antes del rediseño."""
    flag = conn.execute("SELECT valor FROM config WHERE clave='migracion_v70_fase_a'").fetchone()
    if flag and flag["valor"] == "1":
        return

    target = Path(db_path or DB_PATH)
    tiene_datos = False
    try:
        for tbl in ("hielo_ventas", "ventas", "compras", "hielo_gastos"):
            if conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0] > 0:
                tiene_datos = True
                break
    except sqlite3.OperationalError:
        tiene_datos = False

    backup_name = ""
    if tiene_datos and target.exists() and target.stat().st_size > 4096:
        try:
            bk_path = crear_backup("pre_v70_fase_a", target)
            backup_name = bk_path.name
        except Exception:
            backup_name = ""

    if backup_name:
        conn.execute(
            "INSERT OR REPLACE INTO config(clave, valor) VALUES ('punto_restauracion_v70', ?)",
            (backup_name,),
        )
    conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('migracion_v70_fase_a', '1')")


def _migrar_v80_fase_b(conn: sqlite3.Connection, db_path: Path | None = None) -> None:
    """Migración idempotente v8.0.0 (Fase B):
    - Columnas aditivas para unificación real de almacén, ventas y gastos (sin eliminar tablas/datos).
    - Vistas canónicas SQLite: v_libro_gastos y v_libro_ventas.
    - Reconciliación única items.stock == hielo_insumos.stock_actual y productos.stock_actual == hielo_stock_mov.
    - Clasificación de items.linea_negocio para eliminar falsas alertas de líneas en pausa.
    - Punto de restauración protegido automático: pre_v80_fase_b.
    """
    import re as _re

    def _ensure_cols(table: str, specs: list[tuple[str, str]]) -> None:
        existentes = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for col_name, col_def in specs:
            if col_name not in existentes:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")

    _ensure_cols("items", [
        ("linea_negocio", "TEXT DEFAULT 'PLANTA_OI'"),
        ("activo", "INTEGER DEFAULT 1"),
    ])
    _ensure_cols("movimientos_inv", [
        ("hielo_venta_id", "INTEGER"),
        ("hielo_insumo_mov_id", "INTEGER"),
        ("hielo_gasto_id", "INTEGER"),
    ])
    _ensure_cols("hielo_gastos", [
        ("tiene_comprobante", "INTEGER DEFAULT 0"),
        ("tipo_comprobante", "TEXT DEFAULT ''"),
        ("serie_comprobante", "TEXT DEFAULT ''"),
        ("numero_comprobante", "TEXT DEFAULT ''"),
        ("ruc_proveedor", "TEXT DEFAULT ''"),
    ])

    # Clasificación idempotente por línea de negocio
    conn.execute(
        "UPDATE items SET linea_negocio='HIELO' "
        "WHERE tipo='EMPAQUE_HIELO' OR codigo IN ('BOLSA_15KG','BOLSA_3KG','PRECINTO_HIELO')"
    )
    conn.execute("UPDATE items SET linea_negocio='AGUA' WHERE codigo='DISPV'")
    conn.execute(
        "UPDATE items SET linea_negocio='PLANTA_OI' "
        "WHERE codigo IN ('BOT10','TAPA10','PREC10','ETIQ10','BID20N','TAPA20','PREC20','ETIQ20','CANO20','DET','SAN','AI','CART2')"
    )

    # Vistas canónicas SQLite (siempre recreadas de forma idempotente)
    conn.execute("DROP VIEW IF EXISTS v_libro_gastos")
    conn.execute("""
        CREATE VIEW v_libro_gastos AS
        SELECT
            'G-' || hg.id AS uid,
            CASE WHEN COALESCE(hg.tiene_comprobante, 0) = 1 THEN 'CON_COMPROBANTE' ELSE 'SIN_FACTURA' END AS origen,
            hg.id AS id,
            hg.fecha AS fecha,
            COALESCE(NULLIF(TRIM(hg.periodo_contable), ''), 'PREOPERATIVO') AS fase,
            COALESCE(hg.tiene_comprobante, 0) AS tiene_comprobante,
            CASE
                WHEN COALESCE(hg.tiene_comprobante, 0) = 1
                THEN TRIM(
                    COALESCE(NULLIF(TRIM(hg.tipo_comprobante), ''), 'DOC') || ' ' ||
                    COALESCE(TRIM(hg.serie_comprobante), '') ||
                    CASE WHEN TRIM(COALESCE(hg.serie_comprobante, '')) != '' AND TRIM(COALESCE(hg.numero_comprobante, '')) != '' THEN '-' ELSE '' END ||
                    COALESCE(TRIM(hg.numero_comprobante), '')
                )
                ELSE 'Sin comprobante'
            END AS doc_label,
            COALESCE(hg.categoria, 'Otros') AS categoria,
            COALESCE(hg.descripcion, '') AS descripcion,
            COALESCE(hg.proveedor, '') AS proveedor,
            COALESCE(hg.ruc_proveedor, '') AS ruc_proveedor,
            COALESCE(hg.medio_pago, 'EFECTIVO') AS medio_pago,
            ROUND(COALESCE(hg.monto, 0.0), 2) AS monto,
            0.0 AS credito_fiscal,
            hg.item_id AS item_id,
            COALESCE(hg.item_codigo, '') AS item_codigo,
            COALESCE(hg.item_cantidad, 0.0) AS item_cantidad
        FROM hielo_gastos hg
        WHERE hg.compra_oficial_id IS NULL
        UNION ALL
        SELECT
            'C-' || c.id AS uid,
            'CON_FACTURA' AS origen,
            c.id AS id,
            c.fecha AS fecha,
            COALESCE(NULLIF(TRIM(c.periodo_contable), ''), 'OPERATIVO') AS fase,
            1 AS tiene_comprobante,
            TRIM(
                COALESCE(NULLIF(TRIM(c.tipo_doc), ''), 'DOC') || ' ' ||
                COALESCE(TRIM(c.serie), '') ||
                CASE WHEN TRIM(COALESCE(c.serie, '')) != '' AND TRIM(COALESCE(c.numero, '')) != '' THEN '-' ELSE '' END ||
                COALESCE(TRIM(c.numero), '')
            ) AS doc_label,
            COALESCE(c.categoria, '') AS categoria,
            COALESCE(c.descripcion, c.categoria, '') AS descripcion,
            COALESCE(c.prov_nombre, '') AS proveedor,
            COALESCE(c.prov_doc_num, '') AS ruc_proveedor,
            COALESCE(c.medio_pago, '') AS medio_pago,
            ROUND(COALESCE(c.total, 0.0), 2) AS monto,
            ROUND(COALESCE(c.credito_fiscal, 0.0), 2) AS credito_fiscal,
            c.item_id AS item_id,
            '' AS item_codigo,
            COALESCE(c.item_cantidad, 0.0) AS item_cantidad
        FROM compras c
    """)

    conn.execute("DROP VIEW IF EXISTS v_libro_ventas")
    conn.execute("""
        CREATE VIEW v_libro_ventas AS
        SELECT
            'HV-' || hv.id AS uid,
            'DIRECTA_PEDIDO' AS origen,
            hv.id AS id,
            hv.fecha AS fecha,
            hv.cliente_id AS cliente_id,
            COALESCE(hv.cliente_nombre, '') AS cliente_nombre,
            COALESCE(hv.distrito, '') AS distrito,
            CAST(COALESCE(hv.cantidad, 0) AS TEXT) || 'x ' || COALESCE(hv.producto, '') AS producto_resumen,
            ROUND(COALESCE(hv.total, 0.0), 2) AS total,
            ROUND(COALESCE(hv.pagado, 0.0), 2) AS pagado,
            COALESCE(hv.estado_pago, 'PENDIENTE') AS estado_pago,
            COALESCE(hv.estado_entrega, 'ENTREGADO') AS estado_entrega,
            COALESCE(hv.anulada, 0) AS anulada,
            CASE
                WHEN hv.venta_oficial_id IS NOT NULL OR TRIM(COALESCE(hv.tipo_comprobante, '')) != '' THEN 1
                ELSE 0
            END AS tiene_comprobante,
            COALESCE(NULLIF(TRIM(hv.periodo_contable), ''), 'PREOPERATIVO') AS fase,
            hv.venta_oficial_id AS venta_oficial_id
        FROM hielo_ventas hv
        UNION ALL
        SELECT
            'VO-' || v.id AS uid,
            'COMPROBANTE_SUNAT' AS origen,
            v.id AS id,
            v.fecha AS fecha,
            v.cliente_id AS cliente_id,
            COALESCE(c.nombre, '') AS cliente_nombre,
            COALESCE(c.zona, '') AS distrito,
            v.serie || '-' || printf('%08d', v.numero) AS producto_resumen,
            ROUND(COALESCE(v.total, 0.0), 2) AS total,
            ROUND(COALESCE(v.pagado, 0.0), 2) AS pagado,
            COALESCE(v.estado_pago, 'PAGADO') AS estado_pago,
            'ENTREGADO' AS estado_entrega,
            0 AS anulada,
            1 AS tiene_comprobante,
            COALESCE(NULLIF(TRIM(v.periodo_contable), ''), 'OPERATIVO') AS fase,
            v.id AS venta_oficial_id
        FROM ventas v
        JOIN clientes c ON c.id = v.cliente_id
        WHERE NOT EXISTS (SELECT 1 FROM hielo_ventas hv WHERE hv.venta_oficial_id = v.id)
    """)

    flag = conn.execute("SELECT valor FROM config WHERE clave='migracion_v80_fase_b'").fetchone()
    if flag and flag["valor"] == "1":
        return

    target = Path(db_path or DB_PATH)
    tiene_datos = False
    try:
        for tbl in ("hielo_ventas", "hielo_gastos", "ventas", "compras", "clientes"):
            if conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0] > 0:
                tiene_datos = True
                break
    except sqlite3.OperationalError:
        tiene_datos = False

    backup_name = ""
    if tiene_datos and target.exists() and target.stat().st_size > 4096:
        try:
            bk_path = crear_backup("pre_v80_fase_b", target)
            backup_name = bk_path.name
        except Exception:
            backup_name = ""

    # 1. Asegurar que todos los insumos de hielo_insumos existan en items (EMPAQUE_HIELO / HIELO)
    hielo_ins_rows = conn.execute("SELECT * FROM hielo_insumos ORDER BY id ASC").fetchall()
    for hi in hielo_ins_rows:
        cod = str(hi["codigo"] or "").strip().upper()
        if not cod:
            continue
        it_ex = conn.execute("SELECT id FROM items WHERE codigo=?", (cod,)).fetchone()
        if not it_ex:
            conn.execute(
                "INSERT INTO items(codigo, nombre, tipo, unidad, stock, costo_promedio, stock_minimo, cuenta_pcge, linea_negocio, activo) "
                "VALUES (?,?, 'EMPAQUE_HIELO', ?, 0, ?, ?, '2611', 'HIELO', ?)",
                (
                    cod, hi["nombre"], hi["unidad"] or "und",
                    float(hi["costo_unit"] or 0.0), float(hi["stock_minimo"] or 0.0),
                    int(hi["activo"] if hi["activo"] is not None else 1),
                ),
            )
        else:
            conn.execute(
                "UPDATE items SET linea_negocio='HIELO', activo=? WHERE id=?",
                (int(hi["activo"] if hi["activo"] is not None else 1), int(it_ex["id"])),
            )

    # 2. Asegurar que todas las recetas hielo_insumos_bom estén en producto_bom
    for br in conn.execute("SELECT producto_codigo, insumo_codigo, cantidad_por_bolsa FROM hielo_insumos_bom").fetchall():
        qty_b = float(br["cantidad_por_bolsa"] or 0.0)
        if qty_b <= 0:
            continue
        pcod = str(br["producto_codigo"] or "").strip().upper()
        icod = str(br["insumo_codigo"] or "").strip().upper()
        if (
            conn.execute("SELECT 1 FROM productos WHERE codigo=?", (pcod,)).fetchone()
            and conn.execute("SELECT 1 FROM items WHERE codigo=?", (icod,)).fetchone()
        ):
            conn.execute(
                "INSERT INTO producto_bom(producto_codigo, item_codigo, cantidad) VALUES (?,?,?) "
                "ON CONFLICT(producto_codigo, item_codigo) DO NOTHING",
                (pcod, icod, round(qty_b, 4)),
            )

    # 3. Reconciliar kardex de empaques (movimientos_inv <-> hielo_insumos_mov)
    compras_ids = {r[0] for r in conn.execute("SELECT id FROM compras").fetchall()}
    gastos_ids = {r[0] for r in conn.execute("SELECT id FROM hielo_gastos").fetchall()}
    for hi in hielo_ins_rows:
        cod = str(hi["codigo"] or "").strip().upper()
        it = conn.execute("SELECT id, stock, costo_promedio FROM items WHERE codigo=?", (cod,)).fetchone()
        if not it:
            continue
        hi_movs = conn.execute(
            "SELECT * FROM hielo_insumos_mov WHERE insumo_codigo=? ORDER BY fecha ASC, id ASC",
            (cod,),
        ).fetchall()
        if hi_movs:
            conn.execute("DELETE FROM movimientos_inv WHERE item_id=? AND lote_id IS NULL", (int(it["id"]),))
            for m in hi_movs:
                es_ent = m["tipo"] in ("COMPRA", "AJUSTE_ENTRADA")
                qty_raw = float(m["cantidad"] or 0.0)
                signed_qty = round(qty_raw, 4) if es_ent else -round(qty_raw, 4)
                ctot = float(m["costo_total"] or 0.0)
                cu = round(ctot / qty_raw, 4) if (qty_raw > 0 and ctot > 0) else float(hi["costo_unit"] or 0.0)
                nota = str(m["notas"] or "")
                cid_match = _re.match(r"^Compra #(\d+)", nota)
                compra_id_val = int(cid_match.group(1)) if (cid_match and int(cid_match.group(1)) in compras_ids) else None
                gid_match = _re.match(r"^Gasto #(\d+)", nota)
                gasto_id_val = int(gid_match.group(1)) if (gid_match and int(gid_match.group(1)) in gastos_ids) else None
                hv_id_val = int(m["venta_id"]) if m["venta_id"] is not None else None
                conn.execute(
                    "INSERT INTO movimientos_inv("
                    "fecha, item_id, tipo, cantidad, costo_unit, referencia, compra_id, hielo_venta_id, hielo_insumo_mov_id, hielo_gasto_id"
                    ") VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        str(m["fecha"])[:10], int(it["id"]),
                        "INGRESO" if es_ent else str(m["tipo"]),
                        signed_qty, cu, (nota or str(m["tipo"]))[:140],
                        compra_id_val, hv_id_val, int(m["id"]), gasto_id_val,
                    ),
                )
            saldo = round(float(conn.execute(
                "SELECT COALESCE(SUM(cantidad), 0) FROM movimientos_inv WHERE item_id=?",
                (int(it["id"]),),
            ).fetchone()[0] or 0.0), 4)
            hi_cu = float(hi["costo_unit"] or 0.0)
            conn.execute(
                "UPDATE items SET stock=?, costo_promedio=CASE WHEN ?>0 THEN ? ELSE costo_promedio END WHERE id=?",
                (saldo, hi_cu, round(hi_cu, 4), int(it["id"])),
            )
            conn.execute("UPDATE hielo_insumos SET stock_actual=? WHERE codigo=?", (saldo, cod))
        else:
            conn.execute(
                "UPDATE hielo_insumos SET stock_actual=? WHERE codigo=?",
                (round(float(it["stock"] or 0.0), 4), cod),
            )

    # 4. Sincronizar productos.stock_actual desde hielo_stock_mov para todo producto con movimientos
    ent_tipos = ("PRODUCCION", "COMPRA_STOCK", "AJUSTE_ENTRADA", "DEVOLUCION_VENTA")
    sal_tipos = ("VENTA", "MERMA", "AJUSTE_SALIDA")
    stock_prod_map: dict[str, int] = {}
    for r in conn.execute("SELECT producto, tipo, SUM(cantidad) AS s FROM hielo_stock_mov GROUP BY producto, tipo"):
        pc = str(r["producto"] or "").strip().upper()
        if not pc:
            continue
        stock_prod_map.setdefault(pc, 0)
        if r["tipo"] in ent_tipos:
            stock_prod_map[pc] += int(r["s"] or 0)
        elif r["tipo"] in sal_tipos:
            stock_prod_map[pc] -= int(r["s"] or 0)
    for pc, stk_val in stock_prod_map.items():
        conn.execute("UPDATE productos SET stock_actual=? WHERE codigo=?", (float(stk_val), pc))

    if backup_name:
        conn.execute(
            "INSERT OR REPLACE INTO config(clave, valor) VALUES ('punto_restauracion_v80', ?)",
            (backup_name,),
        )
    conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('migracion_v80_fase_b', '1')")


def _migrar_v81_horarios_notas(conn: sqlite3.Connection) -> None:
    """Migración idempotente v8.1.0: vuelve a analizar notas históricas con el parser mejorado de horarios."""
    flag = conn.execute("SELECT valor FROM config WHERE clave='migracion_v81_horarios_notas'").fetchone()
    if flag and flag["valor"] == "1":
        return
    try:
        from services import analizar_notas_kardex_hielo
        analizar_notas_kardex_hielo(conn)
    except Exception:
        pass
    conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('migracion_v81_horarios_notas', '1')")


def eliminar_backup(filename: str, backups_dir: Path | None = None) -> None:
    bdir = Path(backups_dir or BACKUPS_DIR).resolve()
    safe = Path(filename).name
    if not safe.endswith(".db"):
        raise ValueError("Nombre de archivo de respaldo inválido.")
    target = (bdir / safe).resolve()
    if not target.is_relative_to(bdir):
        raise ValueError("Ruta de respaldo fuera del directorio permitido.")
    if target.exists() and target.is_file():
        target.unlink()


def verificar_auto_backup(db_path: Path | None = None, backups_dir: Path | None = None) -> Optional[Path]:
    target = Path(db_path or DB_PATH)
    if not target.exists():
        return None
    with db_session(target) as conn:
        cfg = get_config(conn)
        if cfg.get("backup_auto_activo") != "1":
            return None
        horas = max(1.0, cfg_float(cfg, "backup_auto_horas") or 24.0)
        ultimo = cfg.get("backup_ultimo_auto") or ""
        ahora = datetime.now()
        if ultimo:
            try:
                prev = datetime.strptime(ultimo[:19], "%Y-%m-%d %H:%M:%S")
                if (ahora - prev).total_seconds() < horas * 3600:
                    return None
            except ValueError:
                pass
        dst = crear_backup("auto", target, backups_dir)
        conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('backup_ultimo_auto', ?)",
                     (ahora.strftime("%Y-%m-%d %H:%M:%S"),))
        return dst


def reiniciar_datos_operativos(modo: str, db_path: Path | None = None, backups_dir: Path | None = None) -> Path:
    """
    Modos:
      * DEMO        : restablece la BD con los datos de ejemplo de seed.py
      * SOLO_PLANTA : borra operaciones y gastos corrientes, conservando planta/activos, config, usuarios, productos y tarifas
      * DATOS_REALES: limpia toda operación, compras, activos demo, clientes y capital para iniciar en S/ 0.00 reales
    """
    import seed
    target = Path(db_path or DB_PATH)
    pre = crear_backup(f"pre_{modo.lower()}", target, backups_dir)
    if modo == "DEMO":
        seed.seed_data(db_path=target, reset=True)
        return pre
    if modo not in ("SOLO_PLANTA", "DATOS_REALES"):
        raise ValueError("Modo de reinicio inválido.")
    with db_session(target) as conn:
        for tbl in (
            "venta_items", "cobros", "envases_mov", "ventas",
            "cotizacion_items", "cotizaciones",
            "hoja_ruta_items", "hojas_ruta",
            "qc_lecturas", "micro_analisis", "descargas", "lavados",
            "movimientos_inv", "lote_lineas", "lotes",
            "prestamo_cuotas", "prestamos",
            "planilla_pagos", "documentos_digitales",
            "mant_registros", "producto_costos_historial",
        ):
            conn.execute(f"DELETE FROM {tbl}")
        conn.execute("UPDATE items SET stock=0, costo_promedio=0")
        conn.execute("UPDATE activos SET horas_operacion=0")
        if modo == "SOLO_PLANTA":
            conn.execute("DELETE FROM compras WHERE grupo != 'ACTIVO'")
        else:
            conn.execute("DELETE FROM compras")
            conn.execute("DELETE FROM mant_planes")
            conn.execute("DELETE FROM activos")
            conn.execute("DELETE FROM clientes")
            conn.execute("DELETE FROM capital")
        conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('erp_inicializado', '1')")
    return pre


def crear_backup(label: str = "manual", db_path: Path | None = None, backups_dir: Path | None = None) -> Path:
    src = Path(db_path or DB_PATH)
    bdir = Path(backups_dir or BACKUPS_DIR)
    bdir.mkdir(parents=True, exist_ok=True)
    safe_lbl = "".join(c for c in (label or "manual") if c.isalnum() or c in ("-", "_"))[:24] or "manual"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dst = bdir / f"backup_{stamp}_{safe_lbl}.db"
    # Copia consistente vía SQLite backup API
    src_conn = sqlite3.connect(str(src))
    dst_conn = sqlite3.connect(str(dst))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()
    return dst


def listar_backups(backups_dir: Path | None = None) -> List[Dict[str, Any]]:
    bdir = Path(backups_dir or BACKUPS_DIR)
    if not bdir.exists():
        return []
    res = []
    for p in sorted(bdir.glob("*.db"), key=lambda x: x.stat().st_mtime, reverse=True):
        st = p.stat()
        res.append({
            "filename": p.name,
            "size_kb": round(st.st_size / 1024, 1),
            "modified": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
        })
    return res


def _reportes_dir(backups_dir: Path | None = None) -> Path:
    if backups_dir is not None:
        return Path(backups_dir) / "reportes"
    return Path(REPORTES_BACKUP_DIR)


def guardar_respaldo_reportes_mensual(
    periodo: str,
    fase: str,
    pdf_bytes: bytes,
    xlsx_bytes: bytes,
    backups_dir: Path | None = None,
) -> Dict[str, Any]:
    """Guarda en disco copias de respaldo del Resumen Ejecutivo PDF y Excel mensual."""
    rdir = _reportes_dir(backups_dir)
    rdir.mkdir(parents=True, exist_ok=True)
    per_safe = "".join(c for c in (periodo or "") if c.isdigit() or c == "-")[:7]
    if len(per_safe) != 7:
        per_safe = datetime.now().strftime("%Y-%m")
    fase_safe = (fase or "TODOS").strip().upper()
    if fase_safe not in ("TODOS", "PREOPERATIVO", "OPERATIVO"):
        fase_safe = "TODOS"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    pdf_name = f"resumen_{per_safe}_{fase_safe}_{stamp}.pdf"
    xlsx_name = f"consolidado_{per_safe}_{fase_safe}_{stamp}.xlsx"
    (rdir / pdf_name).write_bytes(pdf_bytes)
    (rdir / xlsx_name).write_bytes(xlsx_bytes)
    return {
        "pdf_filename": pdf_name,
        "xlsx_filename": xlsx_name,
        "pdf_size_kb": round(len(pdf_bytes) / 1024, 1),
        "xlsx_size_kb": round(len(xlsx_bytes) / 1024, 1),
        "periodo": per_safe,
        "fase": fase_safe,
    }


def listar_reportes_respaldo(backups_dir: Path | None = None) -> List[Dict[str, Any]]:
    rdir = _reportes_dir(backups_dir)
    if not rdir.exists():
        return []
    out: List[Dict[str, Any]] = []
    files = [p for p in rdir.iterdir() if p.is_file() and p.suffix.lower() in (".pdf", ".xlsx")]
    for p in sorted(files, key=lambda x: x.stat().st_mtime, reverse=True):
        st = p.stat()
        out.append({
            "filename": p.name,
            "tipo": "PDF" if p.suffix.lower() == ".pdf" else "EXCEL",
            "size_kb": round(st.st_size / 1024, 1),
            "modified": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
        })
    return out


def resolver_reporte_respaldo(filename: str, backups_dir: Path | None = None) -> Path:
    rdir = _reportes_dir(backups_dir).resolve()
    safe = Path(filename or "").name
    if not safe or safe != filename or Path(safe).suffix.lower() not in (".pdf", ".xlsx"):
        raise ValueError("Nombre de reporte inválido.")
    target = (rdir / safe).resolve()
    if not target.is_relative_to(rdir) or not target.exists():
        raise ValueError("Reporte no encontrado.")
    return target


def eliminar_reporte_respaldo(filename: str, backups_dir: Path | None = None) -> None:
    target = resolver_reporte_respaldo(filename, backups_dir=backups_dir)
    target.unlink()


def restaurar_backup(src_path: Path, db_path: Path | None = None, backups_dir: Path | None = None) -> Path:
    max_backup_bytes = 50 * 1024 * 1024
    if not src_path.exists() or src_path.stat().st_size < 100:
        raise ValueError("El archivo de respaldo está vacío o no existe.")
    if src_path.stat().st_size > max_backup_bytes:
        raise ValueError("El archivo de respaldo supera el límite máximo de 50 MB.")
    with open(src_path, "rb") as fh:
        header = fh.read(16)
    if header != b"SQLite format 3\x00":
        raise ValueError("El archivo no tiene una cabecera SQLite 3 válida.")
    test_conn = sqlite3.connect(str(src_path))
    try:
        tablas = {r[0] for r in test_conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        test_conn.close()
    requeridas = {"lotes", "ventas", "compras", "activos", "clientes"}
    if not requeridas.issubset(tablas):
        raise ValueError(f"La base de datos no pertenece a este ERP (faltan tablas: {sorted(requeridas - tablas)}).")

    target = Path(db_path or DB_PATH)
    pre = crear_backup("pre_restore", target, backups_dir)
    for suf in ("-wal", "-shm"):
        aux = Path(str(target) + suf)
        if aux.exists():
            aux.unlink()
    shutil.copy2(src_path, target)
    init_db(target)
    return pre


def get_config(conn: sqlite3.Connection) -> Dict[str, Any]:
    cfg = dict(CONFIG_DEFAULT)
    for row in conn.execute("SELECT clave, valor FROM config"):
        cfg[row["clave"]] = row["valor"]
    return cfg


def cfg_float(cfg: Dict[str, Any], key: str) -> float:
    try:
        return float(cfg.get(key) or CONFIG_DEFAULT.get(key) or 0)
    except (TypeError, ValueError):
        return float(CONFIG_DEFAULT.get(key, 0) or 0)


def rows(cur) -> list:
    return [dict(r) for r in cur.fetchall()]
