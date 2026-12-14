"""
test_erp.py - Suite integral de pruebas automatizadas para ACQUA Nova ERP (8 Módulos).
"""
from __future__ import annotations

import io
import os
import sqlite3
import tempfile
from datetime import date, timedelta
from pathlib import Path

import openpyxl
import pytest
from fastapi.testclient import TestClient

import database
import excel_exporter
import prediction_engine
import seed
import sunat_exporter
from models import LavadoIn, LineaLote, LoteIn, VentaIn, VentaItemIn
from services import (
    BusinessError,
    activos_listado,
    compute_kpis,
    cotizar_venta,
    crear_compra,
    crear_lote,
    crear_venta,
    guardar_cliente,
    impuesto_rmt_anual,
    liberar_tras_reanalisis,
    liquidacion_621,
    precio_unitario,
    registrar_qc,
    regularizacion_anual,
)


@pytest.fixture()
def seeded_env(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "test_erp.db"
    monkeypatch.setattr(database, "DB_PATH", db_file)
    monkeypatch.setenv("ERP_DB_PATH", str(db_file))
    seed.seed_data(db_path=db_file, reset=True, ref_date=date(2026, 12, 13))
    return db_file


def _aprobar_lote(conn: sqlite3.Connection, lote_id: int, fecha: str = "2026-12-13") -> None:
    lecturas = [
        ("AGUA_CRUDA", {"ph": 7.2, "cloro": 0.8, "tds": 300}),
        ("POST_FILTROS", {"cloro": 0.0, "dureza": 30}),
        ("PERMEADO_OI", {"tds": 40, "conductividad": 80, "dureza": 10, "cloro": 0.0}),
        ("POST_UV_OZONO", {"ozono": 0.25, "cloro": 0.0, "turbiedad": 0.1}),
        ("PRODUCTO_TERMINADO", {"ph": 7.1, "tds": 42, "cloro": 0.0, "turbiedad": 0.1}),
    ]
    for pt, vals in lecturas:
        registrar_qc(conn, lote_id, pt, fecha, "10:00", vals, "Analista QA")


def test_seed_ryo_and_capital(seeded_env):
    with database.db_session(seeded_env) as conn:
        cap = conn.execute("SELECT SUM(monto) FROM capital").fetchone()[0]
        assert cap == pytest.approx(35000.00)

        ryo = conn.execute(
            "SELECT COUNT(*) n, SUM(valor_total) tot, SUM(base) b, SUM(igv) igv FROM activos WHERE codigo LIKE 'RYO-%'"
        ).fetchone()
        assert ryo["n"] == 9
        assert ryo["tot"] == pytest.approx(25000.00)
        assert ryo["b"] == pytest.approx(21186.44)
        assert ryo["igv"] == pytest.approx(3813.56)

        acts = activos_listado(conn, ref=date(2026, 12, 13))
        ryo_depr = sum(a["depr_mensual"] for a in acts if a["codigo"].startswith("RYO-"))
        assert ryo_depr == pytest.approx(176.55, abs=0.05)


def test_bom_explosion_and_lavado_obligatorio(seeded_env):
    with database.db_session(seeded_env) as conn:
        inv_antes = {r["codigo"]: r["stock"] for r in conn.execute("SELECT codigo, stock FROM items")}

        # Bidón 20L Solo Recarga sin lavado debe fallar
        with pytest.raises(BusinessError, match="lavado"):
            crear_lote(conn, LoteIn(
                fecha="2026-12-13", hora_inicio="08:00", hora_fin="10:00", operador="Juan",
                agua_cruda_l=500, permeado_l=320,
                lineas=[LineaLote(producto="BID20R", cantidad=5)],
            ))

        # Bidón 20L Solo Recarga con envases aptos insuficientes debe fallar
        with pytest.raises(BusinessError, match="aptos"):
            crear_lote(conn, LoteIn(
                fecha="2026-12-13", hora_inicio="08:00", hora_fin="10:00", operador="Juan",
                agua_cruda_l=500, permeado_l=320,
                lineas=[LineaLote(producto="BID20R", cantidad=5)],
                lavado=LavadoIn(recibidos=6, aptos=4, rechazados_contaminados=2, detergente_l=0.5, sanitizante_l=0.5),
            ))

        # Exceso sobre capacidad 300 LPH (2h = 600 L) debe fallar
        with pytest.raises(BusinessError, match="capacidad nominal"):
            crear_lote(conn, LoteIn(
                fecha="2026-12-13", hora_inicio="08:00", hora_fin="10:00", operador="Juan",
                agua_cruda_l=1200, permeado_l=800,
                lineas=[LineaLote(producto="AGUA10", cantidad=10)],
            ))

        # Lote válido con 10L (10+1 merma), 20L Comp (4) y 20L Recarga (5)
        lid = crear_lote(conn, LoteIn(
            fecha="2026-12-13", hora_inicio="08:00", hora_fin="10:00", operador="Juan",
            agua_cruda_l=450, permeado_l=300,
            lineas=[
                LineaLote(producto="AGUA10", cantidad=10, merma=1),
                LineaLote(producto="BID20C", cantidad=4, merma=0),
                LineaLote(producto="BID20R", cantidad=5, merma=0),
            ],
            lavado=LavadoIn(recibidos=6, aptos=5, rechazados_deformados=1, detergente_l=0.6, sanitizante_l=0.4),
        ))
        assert lid > 0

        inv_desp = {r["codigo"]: r["stock"] for r in conn.execute("SELECT codigo, stock FROM items")}
        assert inv_antes["BOT10"] - inv_desp["BOT10"] == 11
        assert inv_antes["BID20N"] - inv_desp["BID20N"] == 4   # 0 por BID20R
        assert inv_antes["TAPA"] - inv_desp["TAPA"] == 20
        assert inv_antes["PREC"] - inv_desp["PREC"] == 20
        assert inv_antes["ETIQ"] - inv_desp["ETIQ"] == 20
        assert inv_antes["DET"] - inv_desp["DET"] == pytest.approx(0.6)
        assert inv_antes["SAN"] - inv_desp["SAN"] == pytest.approx(0.4)


def test_sanitary_quarantine_blocks_sales_until_released(seeded_env):
    with database.db_session(seeded_env) as conn:
        cli_id = conn.execute("SELECT id FROM clientes LIMIT 1").fetchone()[0]
        # Lote seed en CUARENTENA
        ll_cuarentena = conn.execute(
            "SELECT ll.id FROM lote_lineas ll JOIN lotes l ON l.id=ll.lote_id WHERE l.estado='CUARENTENA' LIMIT 1"
        ).fetchone()[0]

        with pytest.raises(BusinessError, match="BLOQUEO SANITARIO"):
            crear_venta(conn, VentaIn(
                fecha="2026-12-13", tipo_doc="03", cliente_id=cli_id,
                items=[VentaItemIn(producto="BID20R", cantidad=1, lote_linea_id=ll_cuarentena)],
            ))

        # Crear lote nuevo -> inicia EN_ANALISIS (tampoco se vende)
        lid = crear_lote(conn, LoteIn(
            fecha="2026-12-13", hora_inicio="10:00", hora_fin="12:00", operador="Ana",
            agua_cruda_l=400, permeado_l=260,
            lineas=[LineaLote(producto="AGUA10", cantidad=10)],
        ))
        ll_new = conn.execute("SELECT id FROM lote_lineas WHERE lote_id=?", (lid,)).fetchone()[0]
        with pytest.raises(BusinessError, match="BLOQUEO SANITARIO"):
            crear_venta(conn, VentaIn(
                fecha="2026-12-13", tipo_doc="03", cliente_id=cli_id,
                items=[VentaItemIn(producto="AGUA10", cantidad=1, lote_linea_id=ll_new)],
            ))

        # Desviación de cloro en Post-Filtros -> CUARENTENA
        res = registrar_qc(conn, lid, "POST_FILTROS", "2026-12-13", "10:15", {"cloro": 0.3, "dureza": 20}, "QA")
        assert not res["conforme"]
        assert res["estado_lote"] == "CUARENTENA"

        # Completar los 5 puntos conformes y liberar formalmente
        _aprobar_lote(conn, lid)
        assert conn.execute("SELECT estado FROM lotes WHERE id=?", (lid,)).fetchone()[0] == "CUARENTENA"
        estado = liberar_tras_reanalisis(conn, lid, "Jefe QA", "Cambio de carbón activado y reanálisis conforme")
        assert estado == "LIBERADO"

        vid = crear_venta(conn, VentaIn(
            fecha="2026-12-13", tipo_doc="03", cliente_id=cli_id,
            items=[VentaItemIn(producto="AGUA10", cantidad=2, lote_linea_id=ll_new)],
        ))
        assert vid > 0


def test_tiered_pricing_and_igv_breakdown(seeded_env):
    with database.db_session(seeded_env) as conn:
        assert precio_unitario(conn, "AGUA10", 1)[0] == 3.50
        assert precio_unitario(conn, "BID20C", 1)[0] == 24.00
        assert precio_unitario(conn, "BID20C", 5)[0] == 21.00
        assert precio_unitario(conn, "BID20C", 10)[0] == 19.00
        assert precio_unitario(conn, "BID20R", 1)[0] == 14.00
        assert precio_unitario(conn, "BID20R", 5)[0] == 6.50
        assert precio_unitario(conn, "BID20R", 20)[0] == 5.50
        assert precio_unitario(conn, "ACC", 1)[0] == 50.00

        cli = conn.execute("SELECT id FROM clientes WHERE doc_tipo='6' LIMIT 1").fetchone()[0]
        ll = conn.execute(
            "SELECT ll.id FROM lote_lineas ll JOIN lotes l ON l.id=ll.lote_id "
            "WHERE l.estado='LIBERADO' AND ll.producto='BID20R' AND (ll.cantidad-ll.vendido)>=10 LIMIT 1"
        ).fetchone()[0]
        cot = cotizar_venta(conn, VentaIn(
            fecha="2026-12-13", tipo_doc="01", cliente_id=cli,
            items=[VentaItemIn(producto="BID20R", cantidad=5, lote_linea_id=ll)],
        ))
        assert cot["total"] == pytest.approx(32.50)
        assert cot["base"] == pytest.approx(27.54)
        assert cot["igv"] == pytest.approx(4.96)


def test_purchases_bancarizacion_and_tax_rules(seeded_env):
    with database.db_session(seeded_env) as conn:
        # Factura >= S/ 2,000 en EFECTIVO pierde Crédito Fiscal y es NO_DEDUCIBLE
        cid_ef = crear_compra(conn, {
            "fecha": "2026-12-10", "tipo_doc": "01", "serie": "F001", "numero": "999",
            "prov_doc_num": "20100100100", "prov_nombre": "PROVEEDOR X",
            "categoria": "OPEX - Publicidad, útiles y otros gastos operativos",
            "descripcion": "Compra sin bancarizar", "total": 2360.00, "medio_pago": "EFECTIVO",
        })
        c_ef = conn.execute("SELECT * FROM compras WHERE id=?", (cid_ef,)).fetchone()
        assert c_ef["bancarizacion_requerida"] == 1
        assert c_ef["credito_fiscal"] == 0.0
        assert c_ef["tratamiento_renta"] == "NO_DEDUCIBLE"

        # RxH > 1,500 aplica retención 8%
        cid_rx = crear_compra(conn, {
            "fecha": "2026-12-10", "tipo_doc": "02", "serie": "E001", "numero": "77",
            "prov_doc_num": "44556677", "prov_nombre": "CONSULTOR",
            "categoria": "OPEX - Honorarios contables y asesoría",
            "descripcion": "Consultoría", "total": 2000.00,
            "medio_pago": "TRANSFERENCIA", "nro_operacion": "OP-777",
        })
        c_rx = conn.execute("SELECT * FROM compras WHERE id=?", (cid_rx,)).fetchone()
        assert c_rx["retencion"] == pytest.approx(160.00)
        assert c_rx["credito_fiscal"] == 0.0

        # Regularización anual RMT: 10% hasta 15 UIT (82,500) + 29.5% exceso
        assert impuesto_rmt_anual(50000, 5500) == pytest.approx(5000.00)
        assert impuesto_rmt_anual(100000, 5500) == pytest.approx(82500 * 0.10 + 17500 * 0.295)

        liq = liquidacion_621(conn)
        assert len(liq) >= 3
        assert liq[0]["saldo_favor_siguiente"] > 3800.0
        reg = regularizacion_anual(conn, 2026)
        assert reg["depreciacion"] > 0


def test_sunat_exporters_and_excel(seeded_env):
    with database.db_session(seeded_env) as conn:
        fn_v, txt_v, prev_v = sunat_exporter.generar_rvie_ple14_1(conn, "202612")
        assert fn_v.startswith("LE20612345678202612001401")
        assert len(prev_v) > 0
        assert len(txt_v.splitlines()[0].split("|")) == 36  # 35 campos + pipe final

        fn_c, txt_c, prev_c = sunat_exporter.generar_rce_ple8_1(conn, "202610")
        assert fn_c.startswith("LE20612345678202610000801")
        assert len(prev_c) > 0
        assert len(txt_c.splitlines()[0].split("|")) == 43  # 42 campos + pipe final

        fn_d, txt_d, prev_d = sunat_exporter.generar_diario_ple5_3(conn, "202612")
        assert fn_d.startswith("LE20612345678202612000503")
        assert len(txt_d.splitlines()[0].split("|")) == 22  # 21 campos + pipe final
        assert sum(e["debe"] for e in prev_d) == pytest.approx(sum(e["haber"] for e in prev_d))

        xls = excel_exporter.export_erp_workbook(conn, anio=2026)
        wb = openpyxl.load_workbook(io.BytesIO(xls), data_only=False)
        assert wb.sheetnames == [
            "1_INVERSION_Y_ACTIVOS",
            "2_REGISTRO_VENTAS",
            "3_REGISTRO_COMPRAS_GASTOS",
            "4_LIQUIDACION_SUNAT_RMT",
            "5_ESTADO_RESULTADOS_FLUJO",
            "6_PRODUCCION_Y_CALIDAD",
        ]
        # Verificar fórmulas en hojas
        assert str(wb["4_LIQUIDACION_SUNAT_RMT"]["B5"].value).startswith("=SUMIFS")
        assert str(wb["5_ESTADO_RESULTADOS_FLUJO"]["B10"].value).startswith("=")


def test_prediction_engine_radar_and_whatsapp(seeded_env):
    with database.db_session(seeded_env) as conn:
        radar = prediction_engine.calcular_radar(conn, fecha_ref="2026-12-13")
        k = radar["kpis"]
        assert k["clientes_rojo"] >= 1
        assert k["clientes_ambar"] >= 1
        assert k["clientes_verde"] >= 1
        assert k["clientes_con_descuento"] >= 1

        # Verificar ordenamiento ascendente por dias_restantes
        dias = [c["dias_restantes"] for c in radar["clientes"]]
        assert dias == sorted(dias)

        # Verificar mensajes WhatsApp estándar vs descuento
        con_desc = next(c for c in radar["clientes"] if c["aplica_descuento_fin_mes"])
        sin_desc = next(c for c in radar["clientes"] if not c["aplica_descuento_fin_mes"] and c["whatsapp_url"])
        assert "https://wa.me/51" in con_desc["whatsapp_url"]
        assert "precio%20especial%20de%20descuento" in con_desc["whatsapp_url"]
        assert "sin%20costo%20de%20env%C3%ADo" in sin_desc["whatsapp_url"]

        # Protección división por cero: cliente con 2 compras el mismo día
        cid_zero = guardar_cliente(conn, {
            "nombre": "Cliente Mismo Día", "doc_tipo": "1", "doc_num": "70001122",
            "telefono": "988776655", "zona": "Los Olivos", "frecuencia_estimada_dias": 4,
        })
        ll = conn.execute(
            "SELECT ll.id FROM lote_lineas ll JOIN lotes l ON l.id=ll.lote_id "
            "WHERE l.estado='LIBERADO' AND ll.producto='BID20R' AND (ll.cantidad-ll.vendido)>=4 LIMIT 1"
        ).fetchone()[0]
        crear_venta(conn, VentaIn(fecha="2026-12-10", tipo_doc="03", cliente_id=cid_zero,
                                  items=[VentaItemIn(producto="BID20R", cantidad=1, lote_linea_id=ll)]))
        crear_venta(conn, VentaIn(fecha="2026-12-10", tipo_doc="03", cliente_id=cid_zero,
                                  items=[VentaItemIn(producto="BID20R", cantidad=1, lote_linea_id=ll)]))
        r2_data = prediction_engine.calcular_radar(conn, fecha_ref="2026-12-13", zona="Los Olivos")
        cli_row = next(c for c in r2_data["clientes"] if c["cliente_id"] == cid_zero)
        assert cli_row["dias_por_bidon"] == 4.0

        # KPIs consolidados
        kpis = compute_kpis(conn, "2026-10-01", "2026-12-31")
        assert kpis["produccion"]["litros_envasados"] > 0
        assert kpis["calidad"]["cuarentena_total"] >= 1


def test_http_routes_all_modules(seeded_env):
    import app as erp_app
    with TestClient(erp_app.app) as client:
        for route in [
            "/", "/produccion", "/inventario", "/calidad", "/activos",
            "/ventas", "/compras", "/tributario", "/radar-reposicion", "/health",
        ]:
            resp = client.get(route)
            assert resp.status_code == 200, f"Fallo en ruta {route}: {resp.status_code}"

        assert client.get("/export/sunat/rvie/202612").status_code == 200
        assert client.get("/export/sunat/rce/202610").status_code == 200
        assert client.get("/export/sunat/diario/202612").status_code == 200
        resp_xlsx = client.get("/export/excel?anio=2026")
        assert resp_xlsx.status_code == 200
        assert resp_xlsx.content[:2] == b"PK"
