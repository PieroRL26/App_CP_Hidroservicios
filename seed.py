"""
seed.py - Datos iniciales (semilla) para probar inmediatamente los 8 módulos del ERP.

Incluye:
  * Capital Social Inicial: S/ 35,000.00
  * Cotización Inversiones RYO: Factura S/ 25,000.00 inc. IGV (Base S/ 21,186.44 | IGV S/ 3,813.56)
    desagregada en los 9 equipos exactos de la planta 300 LPH (depreciación 10% anual).
  * Activos adicionales: tanques 2500L, palets, flota retornable de bidones/dispensadores en comodato.
  * Planes de mantenimiento preventivo/calibración + historial (con 1 alerta de vencimiento).
  * Compras iniciales de inventario (BOM), servicios, planilla, RxH con retención 8% y FV 1683 (local/furgoneta).
  * 6 lotes de producción (5 LIBERADOS con QC completo + micro + VMA; 1 en CUARENTENA por bloqueo sanitario).
  * Clientes en zonas de Lima Norte (Ancón Centro, Santa Rosa, Puente Piedra, Los Olivos, Ventanilla)
    con pedidos históricos para activar Rojo/Ámbar/Verde y descuento de fidelización mensual.
"""
from __future__ import annotations

import argparse
from datetime import date, timedelta
from typing import Optional

from database import DB_PATH, db_session, init_db
from models import APP_VERSION, LavadoIn, LineaLote, LoteIn, VentaIn, VentaItemIn
import security
from services import (
    crear_compra,
    crear_hoja_ruta,
    crear_lote,
    crear_prestamo,
    crear_venta,
    guardar_cliente,
    pagar_cuota_prestamo,
    r2,
    registrar_descarga,
    registrar_mantenimiento,
    registrar_micro,
    registrar_pago_personal,
    registrar_qc,
)


def _prev_month_day(ref: date, months_back: int, day: int) -> str:
    y, m = ref.year, ref.month - months_back
    while m <= 0:
        m += 12
        y -= 1
    d = min(day, 28)
    return date(y, m, d).isoformat()


def _this_month_day(ref: date, day_offset_from_today: int) -> str:
    d = ref + timedelta(days=day_offset_from_today)
    return min(d, ref).isoformat()


def seed_data(db_path=None, reset: bool = False, ref_date: Optional[date] = None) -> bool:
    """Puebla la base de datos. Retorna True si ejecutó seed, False si ya tenía datos."""
    path = db_path or DB_PATH
    if reset and path.exists():
        path.unlink()
    init_db(path)

    with db_session(path) as conn:
        init_row = conn.execute("SELECT valor FROM config WHERE clave='erp_inicializado'").fetchone()
        if not reset and ((init_row and init_row[0] == "1") or conn.execute("SELECT COUNT(*) FROM activos").fetchone()[0] > 0):
            return False

        hoy = ref_date or date.today()
        f_m2_01 = _prev_month_day(hoy, 2, 1)
        f_m2_02 = _prev_month_day(hoy, 2, 2)
        f_m2_05 = _prev_month_day(hoy, 2, 5)
        f_m2_10 = _prev_month_day(hoy, 2, 10)
        f_m2_15 = _prev_month_day(hoy, 2, 15)
        f_m2_25 = _prev_month_day(hoy, 2, 25)

        f_m1_02 = _prev_month_day(hoy, 1, 2)
        f_m1_05 = _prev_month_day(hoy, 1, 5)
        f_m1_10 = _prev_month_day(hoy, 1, 10)
        f_m1_18 = _prev_month_day(hoy, 1, 18)
        f_m1_24 = _prev_month_day(hoy, 1, 24)
        f_m1_27 = _prev_month_day(hoy, 1, 27)

        f_m0_01 = date(hoy.year, hoy.month, 1).isoformat()
        f_m0_02 = min(date(hoy.year, hoy.month, 2), hoy).isoformat()
        f_m0_04 = min(date(hoy.year, hoy.month, 4), hoy).isoformat()

        # ---------------------------------------------------------------------
        # 1. CAPITAL SOCIAL INICIAL (S/ 35,000.00)
        # ---------------------------------------------------------------------
        conn.execute(
            "INSERT INTO capital(fecha, concepto, monto, medio, nro_operacion) VALUES (?,?,?,?,?)",
            (f_m2_01, "Aporte de Capital Social Inicial - Socios Fundadores ACQUA Nova", 35000.00, "TRANSFERENCIA", "BCP-00192831"),
        )

        # ---------------------------------------------------------------------
        # 2. COTIZACIÓN INVERSIONES RYO (S/ 25,000.00 -> Base 21,186.44 | IGV 3,813.56)
        # ---------------------------------------------------------------------
        ryo_compra_id = conn.execute(
            "INSERT INTO compras(fecha,tipo_doc,serie,numero,prov_doc_tipo,prov_doc_num,prov_nombre,categoria,grupo,"
            "cuenta_pcge,descripcion,moneda,tipo_cambio,base,igv,no_gravado,total,retencion,impuesto_1683,constancia,"
            "medio_pago,nro_operacion,bancarizacion_requerida,bancarizado,cumple_requisitos,credito_fiscal,"
            "costo_contable,tratamiento_renta,motivo_observacion) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                f_m2_02, "01", "F001", "00001420", "6", "20604512891", "INVERSIONES RYO E.I.R.L.",
                "ACTIVO FIJO - Maquinaria, equipos y flota", "ACTIVO", "3336",
                "Planta Purificadora y Embotelladora Modular 300 LPH (9 equipos completos)", "PEN", 1.0,
                21186.44, 3813.56, 0.0, 25000.00, 0.0, 0.0, "", "TRANSFERENCIA", "BCP-88412011",
                1, 1, 1, 3813.56, 21186.44, "DEDUCIBLE", "",
            ),
        ).lastrowid

        equipos_ryo = [
            ("RYO-01", "Bomba Centrífuga Alimentación 1 HP Pentax/Pedrollo (Acero Inox 304)", 1650.00),
            ("RYO-02", "Filtro Zeolita c/ válvula manual 1 pie3", 1950.00),
            ("RYO-03", "Filtro Carbón Activado c/ válvula manual 1 pie3", 2050.00),
            ("RYO-04", "Bomba Dosificadora para Anti-incrustante (AI) + 1 galón de AI", 1750.00),
            ("RYO-05", "Sistema Ósmosis Inversa 300 LPH (1 membrana 4x40, bomba alta presión, estructura Inox 304, tablero control, filtro pulidor 2.5x20 de 2 micras)", 10800.00),
            ("RYO-06", "Lámpara UV 2 GPM", 1600.00),
            ("RYO-07", "Generador de Ozono 1 gr/hr", 1750.00),
            ("RYO-08", "Sistema de Llenado (2 válvulas) y Enjuague en Acero Inox", 1800.00),
            ("RYO-09", "Bomba Centrífuga Envasado 1 HP Pentax/Pedrollo (Acero Inox 304)", 1650.00),
        ]
        # Ajuste exacto al centavo para que sum(base) == 21186.44 y sum(igv) == 3813.56
        bases_sum, igvs_sum = 0.0, 0.0
        ryo_ids = {}
        for i, (cod, nom, tot) in enumerate(equipos_ryo):
            if i < len(equipos_ryo) - 1:
                b = r2(tot / 1.18)
                igv = r2(tot - b)
                bases_sum = r2(bases_sum + b)
                igvs_sum = r2(igvs_sum + igv)
            else:
                b = r2(21186.44 - bases_sum)
                igv = r2(3813.56 - igvs_sum)
            aid = conn.execute(
                "INSERT INTO activos(codigo,nombre,categoria,fecha_adquisicion,cantidad,valor_total,base,igv,"
                "tasa_depr,depreciable,proveedor,comprobante,horas_operacion,en_linea,estado,compra_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (cod, nom, "MAQUINARIA", f_m2_02, 1, tot, b, igv, 0.10, 1,
                 "INVERSIONES RYO E.I.R.L.", "F001-00001420", 0.0, 1, "OPERATIVO", ryo_compra_id),
            ).lastrowid
            ryo_ids[cod] = aid

        # Activos adicionales (tanques, palets, flota retornable, instrumentos)
        crear_compra(conn, {
            "fecha": f_m2_02, "tipo_doc": "01", "serie": "F002", "numero": "00000412",
            "prov_doc_num": "20512987431", "prov_nombre": "ROTOPLAS PERÚ S.A.C.",
            "categoria": "ACTIVO FIJO - Maquinaria, equipos y flota", "categoria_activo": "TANQUES",
            "codigo_activo": "AF-TQ01", "descripcion": "Tanque agua cruda HDPE 2500L grado alimentario",
            "total": 1549.00, "medio_pago": "TRANSFERENCIA", "nro_operacion": "BCP-88412055",
        })
        crear_compra(conn, {
            "fecha": f_m2_02, "tipo_doc": "01", "serie": "F002", "numero": "00000413",
            "prov_doc_num": "20512987431", "prov_nombre": "ROTOPLAS PERÚ S.A.C.",
            "categoria": "ACTIVO FIJO - Maquinaria, equipos y flota", "categoria_activo": "TANQUES",
            "codigo_activo": "AF-TQ02", "descripcion": "Tanque agua tratada HDPE 2500L grado alimentario",
            "total": 1550.00, "medio_pago": "TRANSFERENCIA", "nro_operacion": "BCP-88412056",
        })
        crear_compra(conn, {
            "fecha": f_m2_05, "tipo_doc": "01", "serie": "F001", "numero": "00000890",
            "prov_doc_num": "20498123456", "prov_nombre": "LOGÍSTICA PALETS LIMA S.A.C.",
            "categoria": "ACTIVO FIJO - Maquinaria, equipos y flota", "categoria_activo": "PALETS",
            "codigo_activo": "AF-PAL01", "cantidad_activo": 4,
            "descripcion": "Palets / parihuelas plásticas sanitarias de almacén (4 und)",
            "total": 760.00, "medio_pago": "TRANSFERENCIA", "nro_operacion": "BCP-88412101",
        })
        crear_compra(conn, {
            "fecha": f_m2_05, "tipo_doc": "01", "serie": "F005", "numero": "00003110",
            "prov_doc_num": "20541122334", "prov_nombre": "ENVASES INDUSTRIALES DEL NORTE S.A.C.",
            "categoria": "ACTIVO FIJO - Maquinaria, equipos y flota", "categoria_activo": "FLOTA_BIDONES",
            "codigo_activo": "AF-FLOTA-B20", "cantidad_activo": 80,
            "descripcion": "Flota retornable de 80 bidones policarbonato 20L propios (comodato)",
            "total": 1600.00, "medio_pago": "TRANSFERENCIA", "nro_operacion": "BCP-88412122",
        })
        crear_compra(conn, {
            "fecha": f_m2_05, "tipo_doc": "01", "serie": "F005", "numero": "00003111",
            "prov_doc_num": "20541122334", "prov_nombre": "ENVASES INDUSTRIALES DEL NORTE S.A.C.",
            "categoria": "ACTIVO FIJO - Maquinaria, equipos y flota", "categoria_activo": "DISPENSADORES",
            "codigo_activo": "AF-FLOTA-DISP", "cantidad_activo": 12,
            "descripcion": "Dispensadores de mesa en comodato para clientes corporativos (12 und)",
            "total": 600.00, "medio_pago": "TRANSFERENCIA", "nro_operacion": "BCP-88412123",
        })
        inst_ph_id = conn.execute(
            "INSERT INTO activos(codigo,nombre,categoria,fecha_adquisicion,cantidad,valor_total,base,igv,"
            "tasa_depr,depreciable,proveedor,comprobante,horas_operacion,en_linea,estado) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("INST-01", "pH-metro + Conductímetro/TDS-metro + Medidor de Cloro/Ozono digital", "INSTRUMENTOS",
             f_m2_02, 1, 590.00, 500.00, 90.00, 0.0, 0, "HANNA INSTRUMENTS PERÚ", "F001-00019201", 0.0, 0, "OPERATIVO"),
        ).lastrowid

        # ---------------------------------------------------------------------
        # 3. PLANES DE MANTENIMIENTO PREVENTIVO Y CALIBRACIÓN
        # ---------------------------------------------------------------------
        planes = [
            (ryo_ids["RYO-02"], "Retrolavado de Filtro Zeolita", "PREVENTIVO", 40.0, 7.0, f_m0_01, 20.0),
            (ryo_ids["RYO-03"], "Retrolavado de Filtro Carbón Activado", "PREVENTIVO", 40.0, 7.0, f_m0_01, 20.0),
            (ryo_ids["RYO-05"], "Cambio de cartucho pulidor 2.5x20 (2 micras)", "REEMPLAZO", 180.0, 30.0, f_m1_02, 10.0),
            (ryo_ids["RYO-05"], "Limpieza química CIP de membrana RO 4x40", "PREVENTIVO", 300.0, 60.0, f_m2_02, 0.0),
            (ryo_ids["RYO-06"], "Cambio de tubo Lámpara UV 2 GPM (vida útil 8,000 h)", "REEMPLAZO", 8000.0, 365.0, f_m2_02, 0.0),
            (ryo_ids["RYO-07"], "Limpieza de celda Generador de Ozono 1 gr/hr", "PREVENTIVO", 250.0, 45.0, f_m1_18, 15.0),
            (ryo_ids["RYO-01"], "Inspección de sellos y rodamientos Bombas Pentax/Pedrollo", "PREVENTIVO", 500.0, 90.0, f_m2_02, 0.0),
            (inst_ph_id, "Calibración de pH-metro, TDS-metro y medidor de cloro/ozono", "CALIBRACION", None, 30.0, f_m1_24, 0.0),
        ]
        plan_ids = {}
        for aid, tarea, tipo, fh, fd, uf, uh in planes:
            pid = conn.execute(
                "INSERT INTO mant_planes(activo_id,tarea,tipo,frecuencia_horas,frecuencia_dias,ultima_fecha,ultima_horas) "
                "VALUES (?,?,?,?,?,?,?)", (aid, tarea, tipo, fh, fd, uf, uh),
            ).lastrowid
            plan_ids[tarea] = pid

        registrar_mantenimiento(conn, {
            "activo_id": ryo_ids["RYO-02"], "plan_id": plan_ids["Retrolavado de Filtro Zeolita"],
            "fecha": f_m1_27, "tipo": "PREVENTIVO", "descripcion": "Retrolavado programado y enjuague 15 min",
            "costo": 25.00, "horas_parada": 0.5, "tecnico": "Carlos Mendoza",
        })
        registrar_mantenimiento(conn, {
            "activo_id": ryo_ids["RYO-07"], "plan_id": plan_ids["Limpieza de celda Generador de Ozono 1 gr/hr"],
            "fecha": f_m1_18, "tipo": "PREVENTIVO", "descripcion": "Limpieza dieléctrica y verificación flujo 1 gr/hr",
            "costo": 85.00, "horas_parada": 1.0, "tecnico": "Tec. RYO",
        })

        # ---------------------------------------------------------------------
        # 4. COMPRAS DE INVENTARIO (INSUMOS BOM) Y GASTOS OPERATIVOS (TODOS DOCS)
        # ---------------------------------------------------------------------
        items_map = {r["codigo"]: r["id"] for r in conn.execute("SELECT id, codigo FROM items")}
        compras_inv = [
            ("BOT10", 600, 1.35 * 1.18, "Envases PET 10L (600 und)", f_m2_05, "F005-00003115"),
            ("TAPA10", 600, 0.18 * 1.18, "Tapas Botella 10L - Tapa 2 (600 und)", f_m2_05, "F005-00003116"),
            ("PREC10", 600, 0.06 * 1.18, "Precintos Botella 10L - Precinto 2 (600 und)", f_m2_05, "F005-00003117"),
            ("ETIQ10", 600, 0.12 * 1.18, "Etiquetas Botella 10L DIGESA - Etiqueta 2 (600 und)", f_m2_05, "F005-00003118"),
            ("BID20N", 120, 12.00 * 1.18, "Bidones policarbonato 20L nuevos p/ venta (120 und)", f_m2_05, "F005-00003119"),
            ("TAPA20", 800, 0.24 * 1.18, "Tapas Bidón 20L 55mm - Tapa 1 (800 und)", f_m2_05, "F005-00003120"),
            ("PREC20", 800, 0.09 * 1.18, "Precintos Bidón 20L - Precinto 1 (800 und)", f_m2_05, "F005-00003121"),
            ("ETIQ20", 800, 0.18 * 1.18, "Etiquetas Bidón 20L DIGESA - Etiqueta 1 (800 und)", f_m2_05, "F005-00003122"),
            ("CANO20", 150, 1.80 * 1.18, "Caños / válvulas para Bidón 20L (150 und)", f_m2_05, "F005-00003123"),
            ("DET", 25, 16.00 * 1.18, "Detergente alcalino grado alimentario (25 L)", f_m2_05, "F001-00007721"),
            ("SAN", 25, 22.00 * 1.18, "Ácido peracético sanitizante (25 L)", f_m2_05, "F001-00007722"),
            ("AI", 4, 95.00 * 1.18, "Anti-incrustante membrana OI (4 gal)", f_m2_05, "F001-00007723"),
            ("CART2", 10, 28.00 * 1.18, "Cartuchos pulidores 2 micras 2.5x20 (10 und)", f_m2_05, "F001-00007724"),
            ("DISPV", 20, 26.00 * 1.18, "Dispensadores / caños para venta directa (20 und)", f_m2_05, "F005-00003124"),
        ]
        for cod, qty, unit_inc_igv, desc, f_comp, comp_num in compras_inv:
            ser, num = comp_num.split("-")
            tot = r2(qty * unit_inc_igv)
            crear_compra(conn, {
                "fecha": f_comp, "tipo_doc": "01", "serie": ser, "numero": num,
                "prov_doc_num": "20541122334", "prov_nombre": "ENVASES INDUSTRIALES DEL NORTE S.A.C.",
                "categoria": "INVENTARIO - Envases, tapas, etiquetas y precintos (almacén)",
                "descripcion": desc, "total": tot,
                "medio_pago": "TRANSFERENCIA" if tot >= 2000 else "YAPE_PLIN",
                "nro_operacion": f"OP-{num}",
                "item_id": items_map[cod], "item_cantidad": qty,
            })

        # Gastos COGS y OPEX (01, 03, 02 RxH con retención, 1683 Arrendamiento PN, 14 Servicios, PLA, TAS)
        gastos = [
            # Mes -2
            {"fecha": f_m2_15, "tipo_doc": "TAS", "serie": "DIG", "numero": "00412", "prov_doc_tipo": "6",
             "prov_doc_num": "20131373237", "prov_nombre": "MINSA / DIGESA - MUNICIPALIDAD DE ANCÓN",
             "categoria": "OPEX - Licencias, tasas, DIGESA y análisis de laboratorio",
             "descripcion": "Tasa Registro Sanitario DIGESA y Licencia Municipal Ancón",
             "total": 850.00, "medio_pago": "TRANSFERENCIA", "nro_operacion": "BN-90123"},
            {"fecha": f_m2_25, "tipo_doc": "1683", "serie": "1683", "numero": "889102", "prov_doc_tipo": "1",
             "prov_doc_num": "09876543", "prov_nombre": "JUAN PÉREZ SALAZAR (PN ARRENDADOR)",
             "categoria": "OPEX - Alquiler de local (con recibo SUNAT / factura)", "constancia": "FV1683-889102",
             "descripcion": "Alquiler mensual local planta Ancón (Persona Natural)",
             "total": 1800.00, "medio_pago": "TRANSFERENCIA", "nro_operacion": "BCP-991002"},
            # Mes -1
            {"fecha": f_m1_05, "tipo_doc": "14", "serie": "S001", "numero": "998172", "prov_doc_tipo": "6",
             "prov_doc_num": "20100152356", "prov_nombre": "SEDAPAL S.A.",
             "categoria": "COGS - Agua cruda / SEDAPAL", "descripcion": "Consumo agua cruda planta mes anterior",
             "total": 420.00, "medio_pago": "TRANSFERENCIA", "nro_operacion": "BCP-992101"},
            {"fecha": f_m1_10, "tipo_doc": "14", "serie": "L001", "numero": "554120", "prov_doc_tipo": "6",
             "prov_doc_num": "20269985900", "prov_nombre": "PLUZ ENERGÍA PERÚ S.A.A.",
             "categoria": "COGS - Electricidad de planta", "descripcion": "Energía eléctrica trifásica planta 300 LPH",
             "total": 580.00, "medio_pago": "TRANSFERENCIA", "nro_operacion": "BCP-992205"},
            {"fecha": f_m1_18, "tipo_doc": "1683", "serie": "1683", "numero": "901255", "prov_doc_tipo": "1",
             "prov_doc_num": "10445566", "prov_nombre": "LUIS RAMÍREZ VEGA (PN ARRENDADOR)",
             "categoria": "OPEX - Arrendamiento vehículo de reparto (< 2 TON)", "constancia": "FV1683-901255",
             "descripcion": "Alquiler mensual furgoneta de reparto < 2 TON (bancarizado)",
             "total": 2100.00, "medio_pago": "TRANSFERENCIA", "nro_operacion": "BCP-992399"},
            {"fecha": f_m1_24, "tipo_doc": "01", "serie": "F010", "numero": "0008412", "prov_doc_tipo": "6",
             "prov_doc_num": "20100221199", "prov_nombre": "LABORATORIO CERTILAB INACAL S.A.C.",
             "categoria": "OPEX - Licencias, tasas, DIGESA y análisis de laboratorio",
             "descripcion": "Ensayo microbiológico acreditado INACAL agua de mesa",
             "total": 354.00, "medio_pago": "YAPE_PLIN", "nro_operacion": "YP-118821"},
            {"fecha": f_m1_27, "tipo_doc": "02", "serie": "E001", "numero": "0000112", "prov_doc_tipo": "1",
             "prov_doc_num": "41223344", "prov_nombre": "CPC MARÍA TORRES QUISPE",
             "categoria": "OPEX - Honorarios contables, legales y asesoría",
             "descripcion": "Asesoría contable tributaria RMT + cierre mensual (supera S/ 1,500 -> ret. 8%)",
             "total": 1600.00, "medio_pago": "TRANSFERENCIA", "nro_operacion": "BCP-992510"},
            {"fecha": f_m1_27, "tipo_doc": "PLA", "serie": "PLAME", "numero": "202611", "prov_doc_tipo": "0",
             "prov_doc_num": "-", "prov_nombre": "PLANILLA OPERARIOS PLANTA",
             "categoria": "COGS - Mano de obra directa (planilla operarios)",
             "descripcion": "Planilla mensual operario de planta y envasado",
             "total": 2200.00, "medio_pago": "TRANSFERENCIA", "nro_operacion": "BCP-992555"},
            # Mes actual
            {"fecha": f_m0_02, "tipo_doc": "1683", "serie": "1683", "numero": "915001", "prov_doc_tipo": "1",
             "prov_doc_num": "09876543", "prov_nombre": "JUAN PÉREZ SALAZAR (PN ARRENDADOR)",
             "categoria": "OPEX - Alquiler de local (con recibo SUNAT / factura)", "constancia": "FV1683-915001",
             "descripcion": "Alquiler mensual local planta Ancón - periodo actual",
             "total": 1800.00, "medio_pago": "TRANSFERENCIA", "nro_operacion": "BCP-993001"},
            {"fecha": f_m0_04, "tipo_doc": "01", "serie": "F008", "numero": "0044120", "prov_doc_tipo": "6",
             "prov_doc_num": "20100128218", "prov_nombre": "ESTACIÓN DE SERVICIOS ANCÓN S.A.C.",
             "categoria": "OPEX - Combustible, lubricantes y peajes",
             "descripcion": "Combustible diésel ruta reparto Lima Norte",
             "total": 480.00, "medio_pago": "YAPE_PLIN", "nro_operacion": "YP-554120"},
            {"fecha": f_m0_04, "tipo_doc": "03", "serie": "B001", "numero": "0001829", "prov_doc_tipo": "6",
             "prov_doc_num": "10455667781", "prov_nombre": "LIBRERÍA Y ÚTILES ANCÓN",
             "categoria": "OPEX - Publicidad, marketing, útiles y papelería (con factura)",
             "descripcion": "Útiles de oficina y talonarios de ruta (Boleta sin IGV)",
             "total": 120.00, "medio_pago": "EFECTIVO", "nro_operacion": ""},
        ]
        for g in gastos:
            crear_compra(conn, g)

        # ---------------------------------------------------------------------
        # 5. PRODUCCIÓN (6 LOTES: 5 LIBERADOS + 1 EN CUARENTENA)
        # ---------------------------------------------------------------------
        def _qc_ok(lote_id: int, fecha_q: str) -> None:
            lects = [
                ("AGUA_CRUDA", {"ph": 7.3, "tds": 310, "conductividad": 610, "dureza": 140, "cloro": 0.85, "turbiedad": 0.9}),
                ("POST_FILTROS", {"ph": 7.2, "tds": 280, "dureza": 38, "cloro": 0.00, "turbiedad": 0.4}),
                ("PERMEADO_OI", {"ph": 6.9, "tds": 42, "conductividad": 85, "dureza": 12, "cloro": 0.00, "turbiedad": 0.2}),
                ("POST_UV_OZONO", {"ph": 7.0, "tds": 44, "cloro": 0.00, "ozono": 0.24, "turbiedad": 0.15}),
                ("PRODUCTO_TERMINADO", {"ph": 7.1, "tds": 45, "conductividad": 88, "dureza": 14, "cloro": 0.00, "ozono": 0.18, "turbiedad": 0.12}),
            ]
            for pt, vals in lects:
                registrar_qc(conn, lote_id, pt, fecha_q, "11:15", vals, "Ing. Lucía Quispe")

        lotes_spec = [
            (f_m2_10, "08:00", "13:00", "Mañana", "Carlos Mendoza", 2300, 1500,
             [LineaLote(producto="AGUA10", cantidad=40, merma=1), LineaLote(producto="BID20C", cantidad=25, merma=0), LineaLote(producto="BID20R", cantidad=30, merma=0)],
             LavadoIn(recibidos=31, aptos=30, rechazados_contaminados=1, rechazados_deformados=0, detergente_l=1.5, sanitizante_l=1.2, concentracion_ppm=150, tiempo_contacto_min=5)),
            (f_m1_02, "08:00", "13:00", "Mañana", "Carlos Mendoza", 2300, 1500,
             [LineaLote(producto="AGUA10", cantidad=45, merma=1), LineaLote(producto="BID20C", cantidad=20, merma=1), LineaLote(producto="BID20R", cantidad=32, merma=0)],
             LavadoIn(recibidos=33, aptos=32, rechazados_contaminados=0, rechazados_deformados=1, detergente_l=1.5, sanitizante_l=1.2, concentracion_ppm=150, tiempo_contacto_min=5)),
            (f_m1_18, "14:00", "19:00", "Tarde", "Pedro Rojas", 2250, 1480,
             [LineaLote(producto="AGUA10", cantidad=40, merma=0), LineaLote(producto="BID20C", cantidad=15, merma=0), LineaLote(producto="BID20R", cantidad=38, merma=1)],
             LavadoIn(recibidos=40, aptos=39, rechazados_contaminados=1, rechazados_deformados=0, detergente_l=1.8, sanitizante_l=1.4, concentracion_ppm=160, tiempo_contacto_min=6)),
            (f_m0_01, "08:00", "13:00", "Mañana", "Carlos Mendoza", 2300, 1500,
             [LineaLote(producto="AGUA10", cantidad=50, merma=0), LineaLote(producto="BID20C", cantidad=15, merma=0), LineaLote(producto="BID20R", cantidad=35, merma=0)],
             LavadoIn(recibidos=36, aptos=35, rechazados_contaminados=1, rechazados_deformados=0, detergente_l=1.6, sanitizante_l=1.3, concentracion_ppm=150, tiempo_contacto_min=5)),
            (f_m0_02, "08:00", "13:00", "Mañana", "Pedro Rojas", 2300, 1500,
             [LineaLote(producto="AGUA10", cantidad=40, merma=0), LineaLote(producto="BID20C", cantidad=15, merma=0), LineaLote(producto="BID20R", cantidad=40, merma=0)],
             LavadoIn(recibidos=40, aptos=40, rechazados_contaminados=0, rechazados_deformados=0, detergente_l=1.8, sanitizante_l=1.4, concentracion_ppm=150, tiempo_contacto_min=5)),
        ]
        lotes_lib_ids = []
        for f_l, hi, hf, tur, op, ac, perm, lns, lav in lotes_spec:
            lid = crear_lote(conn, LoteIn(
                fecha=f_l, hora_inicio=hi, hora_fin=hf, turno=tur, operador=op,
                agua_cruda_l=ac, permeado_l=perm, lineas=lns, lavado=lav,
            ))
            _qc_ok(lid, f_l)
            lotes_lib_ids.append(lid)

        # Lote 6 en CUARENTENA para demostrar bloqueo sanitario automático
        lote_q_id = crear_lote(conn, LoteIn(
            fecha=f_m0_04, hora_inicio="14:00", hora_fin="17:00", turno="Tarde", operador="Pedro Rojas",
            agua_cruda_l=1350, permeado_l=880,
            observaciones="Lote con desviación en post-carbón y permeado para prueba de bloqueo sanitario",
            lineas=[LineaLote(producto="BID20R", cantidad=30, merma=0)],
            lavado=LavadoIn(recibidos=30, aptos=30, detergente_l=1.2, sanitizante_l=1.0, concentracion_ppm=150, tiempo_contacto_min=5),
        ))
        registrar_qc(conn, lote_q_id, "AGUA_CRUDA", f_m0_04, "15:00", {"ph": 7.4, "cloro": 0.9, "tds": 340}, "Ing. Lucía Quispe")
        registrar_qc(conn, lote_q_id, "POST_FILTROS", f_m0_04, "15:10", {"cloro": 0.25, "dureza": 65.0}, "Ing. Lucía Quispe")
        registrar_qc(conn, lote_q_id, "PERMEADO_OI", f_m0_04, "15:20", {"tds": 210, "conductividad": 410, "dureza": 58, "cloro": 0.12}, "Ing. Lucía Quispe")

        registrar_micro(conn, {
            "lote_id": lotes_lib_ids[2], "fecha": f_m1_24, "laboratorio": "CERTILAB INACAL", "acreditado": True,
            "informe": "INF-2026-8812", "coliformes_totales": 0, "coliformes_termotolerantes": 0,
            "e_coli": 0, "pseudomonas": 0, "heterotrofos": 12, "observaciones": "Apto para consumo humano (DS 031-2010-SA)",
        })
        registrar_descarga(conn, {
            "fecha": f_m0_02, "lote_id": lotes_lib_ids[4], "volumen_m3": 0.80, "destino": "Alcantarillado SEDAPAL (Rechazo OI)",
            "ph": 7.6, "temperatura": 22.5, "sst": 45.0, "aceites": 2.0, "dbo": 18.0, "observaciones": "Dentro de VMA DS 010-2019",
        })

        # ---------------------------------------------------------------------
        # 6. CLIENTES POR ZONAS DE LIMA NORTE Y VENTAS PARA RADAR (ROJO/ÁMBAR/VERDE)
        # ---------------------------------------------------------------------
        clientes_spec = [
            ("Restaurante El Puerto Ancón S.A.C.", "6", "20601122334", "987654321", "Malecón Ferreyros 210", "Ancón Centro", None, 4),
            ("Bodega Doña Carmen", "1", "09451234", "991234567", "Jr. Los Pinos 145", "Santa Rosa", None, 4),
            ("Gimnasio Power Norte E.I.R.L.", "6", "20608899112", "976543210", "Av. Puente Piedra 890", "Puente Piedra", None, 4),
            ("Policlínico Salud Ancón S.A.C.", "6", "20554433221", "965432198", "Av. Ancón 450", "Ancón Centro", None, 4),
            ("Familia Mendoza Quispe", "1", "41239876", "954321987", "Mz. C Lt. 12 Urb. El Trébol", "Los Olivos", None, 4),
            ("Minimarket Santa Rosa Express", "6", "20603344556", "943219876", "Av. Santa Rosa 320", "Santa Rosa", None, 4),
            ("Hotel Playa Hermosa S.R.L.", "6", "20519988776", "932198765", "Av. Playa Hermosa 110", "Playa Hermosa", 5, 6),
            ("Colegio San Martín de Ventanilla", "6", "20527766554", "921987654", "Av. Néstor Gambetta Km 14", "Ventanilla", None, 6),
        ]
        cli_ids = {}
        for nom, dt, dn, tel, dir_, zona, freq, meta in clientes_spec:
            cli_ids[nom] = guardar_cliente(conn, {
                "nombre": nom, "doc_tipo": dt, "doc_num": dn, "telefono": tel, "direccion": dir_,
                "zona": zona, "frecuencia_estimada_dias": freq, "meta_mensual": meta,
            })

        def _ll_id(lote_idx: int, prod: str) -> int:
            return conn.execute("SELECT id FROM lote_lineas WHERE lote_id=? AND producto=?",
                                (lotes_lib_ids[lote_idx], prod)).fetchone()[0]

        def _vender(cli_nom, fecha_v, tipo_doc, items_list, medio="YAPE_PLIN", pagado=None, prest=0, dev=0, desc=False):
            return crear_venta(conn, VentaIn(
                fecha=fecha_v, tipo_doc=tipo_doc, cliente_id=cli_ids[cli_nom], medio_pago=medio,
                monto_pagado=pagado, items=items_list, bidones_prestados=prest, bidones_devueltos=dev,
                aplicar_descuento=desc,
            ))

        # Histórico mes -2 y mes -1 (para volumen real, impuestos RMT y frecuencia del radar)
        _vender("Policlínico Salud Ancón S.A.C.", f_m2_15, "01",
                [VentaItemIn(producto="BID20C", cantidad=6, lote_linea_id=_ll_id(0, "BID20C")),
                 VentaItemIn(producto="ACC", cantidad=2)],
                medio="TRANSFERENCIA", prest=4)
        _vender("Hotel Playa Hermosa S.R.L.", f_m2_15, "01",
                [VentaItemIn(producto="BID20C", cantidad=10, lote_linea_id=_ll_id(0, "BID20C")),
                 VentaItemIn(producto="AGUA10", cantidad=15, lote_linea_id=_ll_id(0, "AGUA10"))],
                medio="TRANSFERENCIA", prest=6)
        _vender("Restaurante El Puerto Ancón S.A.C.", f_m1_05, "01",
                [VentaItemIn(producto="BID20R", cantidad=6, lote_linea_id=_ll_id(1, "BID20R"))],
                medio="TRANSFERENCIA", prest=4)
        _vender("Colegio San Martín de Ventanilla", f_m1_18, "01",
                [VentaItemIn(producto="BID20R", cantidad=20, lote_linea_id=_ll_id(2, "BID20R")),
                 VentaItemIn(producto="AGUA10", cantidad=20, lote_linea_id=_ll_id(2, "AGUA10"))],
                medio="CREDITO", pagado=100.00, prest=10)

        # ---- Escenarios Radar relativos a `hoy` (siempre garantizan Rojo / Ámbar / Verde / Descuento) ----
        # 1) ROJO + Toca Descuento (3 bidones este mes, último pedido hace 8 días x 2 bidones, ritmo ~3 días/bidón)
        _vender("Restaurante El Puerto Ancón S.A.C.", _this_month_day(hoy, -12), "01",
                [VentaItemIn(producto="BID20R", cantidad=1, lote_linea_id=_ll_id(3, "BID20R"))])
        _vender("Restaurante El Puerto Ancón S.A.C.", _this_month_day(hoy, -8), "01",
                [VentaItemIn(producto="BID20R", cantidad=2, lote_linea_id=_ll_id(3, "BID20R"))])

        # 2) ROJO + Toca Descuento (3 bidones este mes, vence hoy o ayer)
        _vender("Bodega Doña Carmen", _this_month_day(hoy, -22), "03",
                [VentaItemIn(producto="BID20C", cantidad=2, lote_linea_id=_ll_id(2, "BID20C"))])
        _vender("Bodega Doña Carmen", _this_month_day(hoy, -11), "03",
                [VentaItemIn(producto="BID20R", cantidad=2, lote_linea_id=_ll_id(3, "BID20R"))])
        _vender("Bodega Doña Carmen", _this_month_day(hoy, -6), "03",
                [VentaItemIn(producto="BID20R", cantidad=1, lote_linea_id=_ll_id(4, "BID20R"))])

        # 3) ROJO sin descuento aún (2 bidones este mes, ya vencido)
        _vender("Gimnasio Power Norte E.I.R.L.", _this_month_day(hoy, -20), "01",
                [VentaItemIn(producto="BID20R", cantidad=3, lote_linea_id=_ll_id(2, "BID20R"))], prest=3)
        _vender("Gimnasio Power Norte E.I.R.L.", _this_month_day(hoy, -8), "01",
                [VentaItemIn(producto="BID20R", cantidad=2, lote_linea_id=_ll_id(3, "BID20R"))])

        # 4) ÁMBAR + Toca Descuento (3 bidones este mes, quedan ~2-3 días)
        _vender("Policlínico Salud Ancón S.A.C.", _this_month_day(hoy, -20), "01",
                [VentaItemIn(producto="BID20R", cantidad=3, lote_linea_id=_ll_id(2, "BID20R"))])
        _vender("Policlínico Salud Ancón S.A.C.", _this_month_day(hoy, -11), "01",
                [VentaItemIn(producto="BID20R", cantidad=2, lote_linea_id=_ll_id(3, "BID20R"))])
        _vender("Policlínico Salud Ancón S.A.C.", _this_month_day(hoy, -4), "01",
                [VentaItemIn(producto="BID20R", cantidad=1, lote_linea_id=_ll_id(4, "BID20R"))])

        # 5) ÁMBAR (10L + 20L, quedan ~2 días)
        _vender("Familia Mendoza Quispe", _this_month_day(hoy, -22), "03",
                [VentaItemIn(producto="BID20C", cantidad=2, lote_linea_id=_ll_id(2, "BID20C"))], prest=1)
        _vender("Familia Mendoza Quispe", _this_month_day(hoy, -6), "03",
                [VentaItemIn(producto="AGUA10", cantidad=1, lote_linea_id=_ll_id(4, "AGUA10"))])

        # 6) VERDE (pedido muy reciente, > 3 días restantes)
        _vender("Minimarket Santa Rosa Express", _this_month_day(hoy, -14), "01",
                [VentaItemIn(producto="BID20C", cantidad=2, lote_linea_id=_ll_id(2, "BID20C"))], prest=2)
        _vender("Minimarket Santa Rosa Express", _this_month_day(hoy, -1), "01",
                [VentaItemIn(producto="BID20R", cantidad=4, lote_linea_id=_ll_id(4, "BID20R"))])

        # 7) VERDE con 1 solo pedido (frecuencia manual 5 días)
        _vender("Hotel Playa Hermosa S.R.L.", _this_month_day(hoy, -2), "01",
                [VentaItemIn(producto="BID20R", cantidad=5, lote_linea_id=_ll_id(4, "BID20R"))],
                medio="TRANSFERENCIA", dev=2)

        # ---------------------------------------------------------------------
        # 7. V2.0: PLANTILLAS WHATSAPP, HOJA DE RUTA, PRÉSTAMO, PERSONAL, AUDITORÍA
        # ---------------------------------------------------------------------
        security.ensure_default_users(conn)
        plantillas = [
            ("Recordatorio Estándar Ruta", "OFRECER",
             "Hola {nombre}, te saludamos de {marca} 💧. Hoy cubrimos la ruta de {zona} sin costo de envío. ¿Te separamos tus {cantidad} {producto}?"),
            ("Bono Cliente Frecuente", "NEGOCIAR",
             "Hola {nombre} 🎉 Por tu recurrencia en {marca}, tienes S/ {descuento} de descuento en tu próximo pedido de {producto}. Pasamos por {zona}, ¿te lo reservamos?"),
            ("Cierre con Monto Calculado", "CONCRETAR",
             "Perfecto {nombre} ✅ Confirmamos tu pedido de {cantidad}x {producto} (P.U. S/ {precio_unit}). Total a pagar: S/ {monto} (Yape/Plin/Efectivo). ¡En camino hacia {zona}! 🚚"),
            ("Promoción Pack 5 Bidones", "NEGOCIAR",
             "¡Hola {nombre}! En {marca} tenemos tarifa mayorista desde 5 recargas a S/ 6.50 c/u (total S/ 32.50). ¿Aprovechas el reparto de hoy en {zona}? 💧"),
        ]
        for nom_t, cat_t, body_t in plantillas:
            conn.execute("INSERT INTO whatsapp_templates(nombre, categoria, cuerpo) VALUES (?,?,?)",
                         (nom_t, cat_t, body_t))

        # Hoja de Ruta inicial con clientes de Ancón Centro
        hr_clientes = [
            {"cliente_id": cli_ids["Restaurante El Puerto Ancón S.A.C."], "bid20r": 2, "bid20c": 0, "agua10": 0, "acc": 0},
            {"cliente_id": cli_ids["Policlínico Salud Ancón S.A.C."], "bid20r": 3, "bid20c": 0, "agua10": 0, "acc": 0},
        ]
        crear_hoja_ruta(conn, hoy.isoformat(), "Luis Paredes", "Furgoneta Kia K2700 (A1B-452)", hr_clientes,
                        "Ruta prioritaria mañana Ancón Centro")

        # Préstamo bancario MYPE de capital de trabajo (S/ 15,000, 18% TEA, 12 meses, cuota 1 pagada)
        pid = crear_prestamo(conn, {
            "nombre": "Capital de Trabajo MYPE", "tipo": "BANCARIO", "entidad": "MiBanco",
            "fecha_desembolso": f_m2_05, "monto": 15000.00, "tasa_anual": 18.0, "plazo_meses": 12,
            "observaciones": "Línea de crédito capital de trabajo y flota de bidones",
        })
        primera_cuota = conn.execute(
            "SELECT id FROM prestamo_cuotas WHERE prestamo_id=? AND nro_cuota=1", (pid,)
        ).fetchone()[0]
        pagar_cuota_prestamo(conn, primera_cuota, f_m1_05, "TRANSFERENCIA")

        # Pago de personal mes actual (genera asiento en compras PLA automáticamente)
        registrar_pago_personal(conn, {
            "fecha_pago": f_m0_04, "periodo": f"{hoy.year:04d}-{hoy.month:02d}",
            "empleado": "Carlos Mendoza Ruiz", "dni": "45889911", "cargo": "Operario Planta 300 LPH",
            "tipo_pago": "SALARIO", "centro_costo": "PLANTA_COGS",
            "monto_base": 1800.00, "bonificacion": 200.00, "descuento": 0.00,
            "medio_pago": "TRANSFERENCIA", "nro_operacion": "BCP-PLA-001",
        })

        security.log_audit(conn, {"usuario": "admin", "rol": "ADMIN"}, "configuracion", "CREAR",
                           "sistema", APP_VERSION, f"Inicialización de datos demo ACQUA Nova ERP v{APP_VERSION}")
        conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('erp_inicializado', '1')")

    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Inicializa datos semilla del ERP ACQUA Nova.")
    parser.add_argument("--reset", action="store_true", help="Recrea la BD desde cero con datos demo.")
    args = parser.parse_args()
    ejecutado = seed_data(reset=args.reset)
    print("Seed ejecutado correctamente." if ejecutado else "La base de datos ya contenía registros (use --reset para reiniciar).")
