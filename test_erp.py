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
    import routers.admin as r_admin
    import routers.crm as r_crm
    import routers.finanzas as r_fin

    db_file = tmp_path / "test_erp.db"
    promos_dir = tmp_path / "promos"
    docs_dir = tmp_path / "docs"
    bkps_dir = tmp_path / "backups"
    for d in (promos_dir, docs_dir, bkps_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(database, "DB_PATH", db_file)
    monkeypatch.setattr(database, "PROMOS_DIR", promos_dir)
    monkeypatch.setattr(database, "DOCS_DIR", docs_dir)
    monkeypatch.setattr(database, "BACKUPS_DIR", bkps_dir)
    monkeypatch.setattr(r_crm, "PROMOS_DIR", promos_dir)
    monkeypatch.setattr(r_fin, "DOCS_DIR", docs_dir)
    monkeypatch.setattr(r_admin, "BACKUPS_DIR", bkps_dir)
    monkeypatch.setenv("ERP_DB_PATH", str(db_file))
    monkeypatch.setenv("ERP_ENV", "development")
    monkeypatch.setenv("ERP_CSRF_ENABLED", "0")
    import security
    security.reset_rate_limits()
    seed.seed_data(db_path=db_file, reset=True, ref_date=date(2026, 12, 13))
    with database.db_session(db_file) as conn:
        conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")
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
        assert inv_antes["TAPA10"] - inv_desp["TAPA10"] == 11
        assert inv_antes["PREC10"] - inv_desp["PREC10"] == 11
        assert inv_antes["ETIQ10"] - inv_desp["ETIQ10"] == 11
        assert inv_antes["BID20N"] - inv_desp["BID20N"] == 4   # 0 por BID20R
        assert inv_antes["TAPA20"] - inv_desp["TAPA20"] == 9
        assert inv_antes["PREC20"] - inv_desp["PREC20"] == 9
        assert inv_antes["ETIQ20"] - inv_desp["ETIQ20"] == 9
        assert inv_antes["CANO20"] - inv_desp["CANO20"] == 4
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
        assert precio_unitario(conn, "AGUA10", 1)[0] == 5.50
        assert precio_unitario(conn, "AGUA10", 9)[0] == 5.50
        assert precio_unitario(conn, "AGUA10", 10)[0] == 4.00
        assert precio_unitario(conn, "AGUA10", 15)[0] == 3.90
        assert precio_unitario(conn, "AGUA10", 20)[0] == 3.80
        assert precio_unitario(conn, "BID20C", 1)[0] == 25.00
        assert precio_unitario(conn, "BID20C", 5)[0] == 22.00
        assert precio_unitario(conn, "BID20C", 10)[0] == 20.00
        assert precio_unitario(conn, "BID20C", 20)[0] == 19.50
        assert precio_unitario(conn, "BID20R", 1)[0] == 11.00
        assert precio_unitario(conn, "BID20R", 4)[0] == 11.00
        assert precio_unitario(conn, "BID20R", 5)[0] == 7.00
        assert precio_unitario(conn, "BID20R", 12)[0] == 6.50
        assert precio_unitario(conn, "BID20R", 16)[0] == 6.20
        assert precio_unitario(conn, "BID20R", 20)[0] == 6.00
        assert precio_unitario(conn, "ICE15KG", 1)[0] == 3.50
        assert precio_unitario(conn, "ICE15KG", 9)[0] == 3.50
        assert precio_unitario(conn, "ICE15KG", 10)[0] == 2.50
        assert precio_unitario(conn, "ICE15KG", 25)[0] == 2.00
        assert precio_unitario(conn, "ICE15KG", 50)[0] == 2.00
        assert precio_unitario(conn, "ICE3KG", 1)[0] == 6.50
        assert precio_unitario(conn, "ICE3KG", 4)[0] == 6.50
        assert precio_unitario(conn, "ICE3KG", 5)[0] == 5.00
        assert precio_unitario(conn, "ICE3KG", 15)[0] == 4.00
        assert precio_unitario(conn, "ICE3KG", 25)[0] == 4.00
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
        assert cot["total"] == pytest.approx(35.00)
        assert cot["base"] == pytest.approx(29.66)
        assert cot["igv"] == pytest.approx(5.34)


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
        assert fn_v.startswith("LE20617024960202612001401")
        assert len(prev_v) > 0
        assert len(txt_v.splitlines()[0].split("|")) == 36  # 35 campos + pipe final

        fn_c, txt_c, prev_c = sunat_exporter.generar_rce_ple8_1(conn, "202610")
        assert fn_c.startswith("LE20617024960202610000801")
        assert len(prev_c) > 0
        assert len(txt_c.splitlines()[0].split("|")) == 43  # 42 campos + pipe final

        fn_d, txt_d, prev_d = sunat_exporter.generar_diario_ple5_3(conn, "202612")
        assert fn_d.startswith("LE20617024960202612000503")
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

        # Verificar mensajes WhatsApp estándar vs descuento (línea Agua)
        con_desc = next(c for c in radar["clientes"] if c["linea"] == "AGUA" and c["aplica_descuento_fin_mes"])
        sin_desc = next(c for c in radar["clientes"] if c["linea"] == "AGUA" and not c["aplica_descuento_fin_mes"] and c["whatsapp_url"])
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
    with TestClient(erp_app.app, base_url="https://testserver") as client:
        for route in [
            "/", "/produccion", "/inventario", "/calidad", "/activos",
            "/ventas", "/clientes", "/radar-reposicion", "/logistica",
            "/crm-whatsapp", "/compras", "/finanzas", "/tributario",
            "/configuracion", "/login", "/health",
        ]:
            resp = client.get(route)
            assert resp.status_code == 200, f"Fallo en ruta {route}: {resp.status_code}"

        assert client.get("/export/sunat/rvie/202612").status_code == 200
        assert client.get("/export/sunat/rce/202610").status_code == 200
        assert client.get("/export/sunat/diario/202612").status_code == 200
        resp_xlsx = client.get("/export/excel?anio=2026")
        assert resp_xlsx.status_code == 200
        assert resp_xlsx.content[:2] == b"PK"


def test_v2_security_rbac_config_and_audit(seeded_env):
    import app as erp_app
    with TestClient(erp_app.app, base_url="https://testserver") as client:
        # Login como OPERADOR: accede a producción, bloqueado en tributario (403)
        r_login = client.post("/login", data={"usuario": "operador", "password": "operador123"}, follow_redirects=False)
        assert r_login.status_code == 303
        assert client.get("/produccion").status_code == 200
        assert client.get("/tributario").status_code == 403

        # Login como VENTAS: accede a radar y logística, bloqueado en producción (403)
        client.post("/login", data={"usuario": "ventas", "password": "ventas123"}, follow_redirects=False)
        assert client.get("/radar-reposicion").status_code == 200
        assert client.get("/produccion").status_code == 403

        # Login como ADMIN: actualiza configuración y registra en audit_log
        client.post("/login", data={"usuario": "admin", "password": "admin123"}, follow_redirects=False)
        r_cfg = client.post(
            "/configuracion/empresa",
            data={
                "nombre_comercial": "ACQUA Nova Pro",
                "razon_social": "ACQUA NOVA HIDROSERVICIOS S.A.C.",
                "ruc": "20612345678",
                "ruc_fecha_obtencion": "2026-09-15",
                "direccion": "Av. Industrial Ancón",
                "registro_sanitario": "DIGESA P9988776N",
                "fecha_instalacion": "2026-10-05",
                "fecha_inicio_operaciones": "2026-10-10",
            },
            follow_redirects=False,
        )
        assert r_cfg.status_code == 303

    with database.db_session(seeded_env) as conn:
        cfg = database.get_config(conn)
        assert cfg["nombre_comercial"] == "ACQUA Nova Pro"
        assert cfg["registro_sanitario"] == "DIGESA P9988776N"
        aud = conn.execute("SELECT COUNT(*) FROM audit_log WHERE usuario='admin' AND modulo='configuracion'").fetchone()[0]
        assert aud >= 2


def test_v2_crud_edit_lote_venta_compra(seeded_env):
    import app as erp_app
    from services import actualizar_compra, actualizar_lote

    with database.db_session(seeded_env) as conn:
        # 1) Crear y editar lote sin ventas
        lid = crear_lote(conn, LoteIn(
            fecha="2026-12-13", hora_inicio="08:00", hora_fin="10:00", operador="Operador 1",
            agua_cruda_l=500, permeado_l=320, lineas=[LineaLote(producto="AGUA10", cantidad=10)],
        ))
        actualizar_lote(conn, lid, LoteIn(
            fecha="2026-12-13", hora_inicio="08:00", hora_fin="11:00", operador="Operador Editado",
            agua_cruda_l=600, permeado_l=400, lineas=[LineaLote(producto="AGUA10", cantidad=15)],
        ))
        lote = conn.execute("SELECT * FROM lotes WHERE id=?", (lid,)).fetchone()
        assert lote["operador"] == "Operador Editado"
        assert lote["estado"] == "EN_ANALISIS"
        _aprobar_lote(conn, lid)
        ll_id = conn.execute("SELECT id FROM lote_lineas WHERE lote_id=?", (lid,)).fetchone()[0]

        # 2) Editar compra y recalcular crédito fiscal
        cid = crear_compra(conn, {
            "fecha": "2026-12-10", "tipo_doc": "01", "serie": "F001", "numero": "555",
            "prov_doc_num": "20555666777", "prov_nombre": "PROV TEST",
            "categoria": "OPEX - Combustible de reparto", "descripcion": "Combustible",
            "total": 118.00, "medio_pago": "YAPE_PLIN", "nro_operacion": "YP-1",
        })
        new_cid = actualizar_compra(conn, cid, {
            "fecha": "2026-12-10", "tipo_doc": "01", "serie": "F001", "numero": "555",
            "prov_doc_num": "20555666777", "prov_nombre": "PROV TEST",
            "categoria": "OPEX - Combustible de reparto", "descripcion": "Combustible editado",
            "total": 236.00, "medio_pago": "YAPE_PLIN", "nro_operacion": "YP-2",
        })
        comp_row = conn.execute("SELECT * FROM compras WHERE id=?", (new_cid,)).fetchone()
        assert comp_row["credito_fiscal"] == pytest.approx(36.00)

        cli_id = conn.execute("SELECT id FROM clientes LIMIT 1").fetchone()[0]

    # 3) Crear y editar venta vía API
    with TestClient(erp_app.app, base_url="https://testserver") as client:
        r_post = client.post("/api/ventas", json={
            "fecha": "2026-12-13", "tipo_doc": "03", "cliente_id": cli_id,
            "items": [{"producto": "AGUA10", "cantidad": 2, "lote_linea_id": ll_id}],
        })
        assert r_post.status_code == 200
        vid = r_post.json()["venta_id"]
        comp_num = r_post.json()["comprobante"]

        r_put = client.put(f"/api/ventas/{vid}", json={
            "fecha": "2026-12-13", "tipo_doc": "03", "cliente_id": cli_id,
            "items": [{"producto": "AGUA10", "cantidad": 4, "lote_linea_id": ll_id}],
        })
        assert r_put.status_code == 200
        assert r_put.json()["comprobante"] == comp_num
        assert r_put.json()["total"] == pytest.approx(22.00)


def test_v2_crm_logistica_whatsapp_y_finanzas(seeded_env, tmp_path):
    import app as erp_app
    from services import crear_prestamo, estado_resultados_y_flujo, listar_prestamos, pagar_cuota_prestamo

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        # Ficha CRM + ajuste frecuencia
        with database.db_session(seeded_env) as conn:
            cli = conn.execute("SELECT id FROM clientes LIMIT 1").fetchone()
            cid = cli["id"]
            tpl = conn.execute("SELECT id FROM whatsapp_templates WHERE categoria='CONCRETAR' LIMIT 1").fetchone()
            tpl_id = tpl["id"]

        assert client.get(f"/clientes/{cid}").status_code == 200
        client.post(f"/clientes/{cid}/frecuencia", data={"frecuencia_estimada_dias": "3.5", "meta_mensual": "6", "zona": "Ancón Centro"})

        # Hoja de Ruta desde Radar 2.0
        r_hr = client.post(
            "/logistica/hoja-ruta",
            data={
                "fecha": "2026-12-13",
                "chofer": "Chofer Test",
                "vehiculo": "Kia K2700",
                "cliente_ids": [str(cid)],
                f"bid20r_{cid}": "3",
                f"bid20c_{cid}": "1",
                f"agua10_{cid}": "2",
            },
            follow_redirects=False,
        )
        assert r_hr.status_code == 303
        hr_url = r_hr.headers["location"].split("?")[0]
        resp_hr = client.get(hr_url)
        assert resp_hr.status_code == 200
        assert "Chofer Test" in resp_hr.text

        # WhatsApp Booster preview con cálculo de monto
        r_wa = client.post("/api/whatsapp/preview", json={
            "template_id": tpl_id, "cliente_id": cid, "producto": "BID20R", "cantidad": 5
        })
        assert r_wa.status_code == 200
        assert r_wa.json()["precio_unit"] == pytest.approx(7.00)

        # Subir flyer promo y eliminar
        r_promo = client.post(
            "/crm-whatsapp/promo",
            data={"titulo": "Flyer Verano"},
            files={"archivo": ("promo_test.png", b"\x89PNG\r\n\x1a\nFAKEPNG", "image/png")},
            follow_redirects=False,
        )
        assert r_promo.status_code == 303

        # Préstamo con tabla de amortización cuadrada + impacto Flujo de Caja
        with database.db_session(seeded_env) as conn:
            pid = crear_prestamo(conn, {
                "nombre": "Crédito Equipos", "tipo": "BANCARIO", "entidad": "BCP",
                "fecha_desembolso": "2026-12-01", "monto": 6000.00, "tasa_anual": 12.0, "plazo_meses": 6,
            })
            prest = next(p for p in listar_prestamos(conn) if p["id"] == pid)
            assert sum(q["amortizacion"] for q in prest["cuotas"]) == pytest.approx(6000.00)
            cuota1 = prest["cuotas"][0]["id"]
            pagar_cuota_prestamo(conn, cuota1, "2026-12-12", "TRANSFERENCIA")
            fin = estado_resultados_y_flujo(conn, 2026)
            dic = fin["flujo"][11]
            assert dic["prestamos"] == pytest.approx(6000.00)
            assert dic["cuotas"] < 0

        # Personal (enlace a compras PLA) + Archivo Digital + Backup/Restore
        r_pers = client.post("/finanzas/personal", data={
            "fecha_pago": "2026-12-13", "periodo": "2026-12", "empleado": "Rosa López",
            "cargo": "Ventas", "tipo_pago": "BONIFICACION", "centro_costo": "ADMIN_VENTAS_OPEX",
            "monto_base": "1200", "bonificacion": "300", "descuento": "0",
        }, follow_redirects=False)
        assert r_pers.status_code == 303

        r_doc = client.post(
            "/finanzas/documentos",
            data={"fecha": "2026-12-13", "categoria": "CERT_SANITARIO", "titulo": "Certificado Lab"},
            files={"archivo": ("cert.pdf", b"%PDF-1.4\n%fake\n", "application/pdf")},
            follow_redirects=False,
        )
        assert r_doc.status_code == 303

        # Backup descargar actual y restaurar
        bkp = client.get("/configuracion/backup/descargar-actual")
        assert bkp.status_code == 200
        assert bkp.content[:15] == b"SQLite format 3"
        r_rest = client.post(
            "/configuracion/backup/restaurar",
            files={"archivo": ("restaurar.db", bkp.content, "application/octet-stream")},
            follow_redirects=False,
        )
        assert r_rest.status_code == 303


def test_v21_productos_bonos_y_comprobantes(seeded_env):
    import app as erp_app

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        assert client.get("/productos").status_code == 200
        assert client.get("/comprobantes").status_code == 200

        # Crear nuevo producto y tarifa con bonificación
        rp = client.post("/productos/guardar", data={
            "codigo": "CAJA20", "nombre": "Caja Bag-in-Box 20L", "litros": "20", "orden": "50",
        }, follow_redirects=False)
        assert rp.status_code == 303

        rt = client.post("/productos/tarifa", data={
            "producto": "CAJA20", "min_qty": "1", "max_qty": "99", "precio": "18.00",
            "bonificacion_unidades": "2", "bonificacion_producto": "AGUA10",
        }, follow_redirects=False)
        assert rt.status_code == 303

        with database.db_session(seeded_env) as conn:
            cli_id = conn.execute("SELECT id FROM clientes LIMIT 1").fetchone()[0]
            tpl_id = conn.execute("SELECT id FROM whatsapp_templates WHERE categoria='CONCRETAR' LIMIT 1").fetchone()[0]
            ll_r = conn.execute(
                "SELECT ll.id FROM lote_lineas ll JOIN lotes l ON l.id=ll.lote_id "
                "WHERE l.estado='LIBERADO' AND ll.producto='BID20R' AND (ll.cantidad-ll.vendido)>=10 LIMIT 1"
            ).fetchone()[0]

        # Cotización + Venta multiproducto con bono por volumen
        payload_multi = {
            "fecha": "2026-12-13", "tipo_doc": "03", "cliente_id": cli_id,
            "items": [
                {"producto": "BID20R", "cantidad": 5, "lote_linea_id": ll_r},
                {"producto": "CAJA20", "cantidad": 2},
            ],
        }
        rcot = client.post("/api/cotizar", json=payload_multi)
        assert rcot.status_code == 200
        assert len(rcot.json()["bonificaciones"]) >= 1

        rv = client.post("/api/ventas", json=payload_multi)
        assert rv.status_code == 200
        vdata = rv.json()
        assert vdata["total"] == pytest.approx(71.00)  # 5*7 + 2*18
        with database.db_session(seeded_env) as conn:
            bonos_db = conn.execute(
                "SELECT SUM(bonificacion_unidades) FROM venta_items WHERE venta_id=?", (vdata["venta_id"],)
            ).fetchone()[0]
            assert bonos_db >= 2
        assert client.get(f"/comprobantes/venta/{vdata['venta_id']}").status_code == 200

        # WhatsApp Booster multiproducto + bonos
        rwa = client.post("/api/whatsapp/preview", json={
            "template_id": tpl_id, "cliente_id": cli_id,
            "items": [{"producto": "BID20R", "cantidad": 5}, {"producto": "CAJA20", "cantidad": 2}],
        })
        assert rwa.status_code == 200
        assert rwa.json()["monto"] == pytest.approx(71.00 - rwa.json()["descuento"])
        assert len(rwa.json()["bonificaciones"]) >= 1

        # Cotización multiproducto y personalización de plantilla de comprobante
        r_tpl = client.post("/comprobantes/plantilla", data={
            "doc_formato": "TICKET80", "doc_color": "#0f766e",
            "doc_subtitulo": "Planta Ancón", "doc_cuentas_pago": "Yape 999888777",
            "doc_terminos_cot": "Entrega inmediata", "doc_pie_pagina": "Gracias",
            "doc_mostrar_lotes": "1", "doc_mostrar_bonos": "1",
        }, follow_redirects=False)
        assert r_tpl.status_code == 303

        rc = client.post("/api/cotizaciones?vigencia_dias=10", json={
            "fecha": "2026-12-13", "tipo_doc": "03", "cliente_id": cli_id,
            "observaciones": "Entrega Ancón",
            "items": [{"producto": "CAJA20", "cantidad": 3}],
        })
        assert rc.status_code == 200
        cot_id = rc.json()["cotizacion_id"]
        html_cot = client.get(f"/comprobantes/cotizacion/{cot_id}")
        assert html_cot.status_code == 200
        assert "Yape 999888777" in html_cot.text


def test_v21_backups_edicion_y_catalogos(seeded_env):
    import app as erp_app

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        assert client.get("/backups").status_code == 200

        # Guardar config de backup automático
        assert client.post("/backups/config-auto", data={"backup_auto_activo": "1", "backup_auto_horas": "12"}, follow_redirects=False).status_code == 303
        assert client.post("/backups/crear", data={"etiqueta": "v21_test"}, follow_redirects=False).status_code == 303
        bkps = database.listar_backups(database.BACKUPS_DIR)
        assert len(bkps) >= 1

        # Catálogo dinámico (agregar zona)
        rcat = client.post("/api/catalogos", json={"tipo": "ZONA", "valor": "Mi Perú"})
        assert rcat.status_code == 200
        assert rcat.json()["ok"] is True
        assert rcat.json()["valor"] == "Mi Perú"

        # Cliente con Google Maps, comentario y edición
        with database.db_session(seeded_env) as conn:
            cid = conn.execute("SELECT id FROM clientes LIMIT 1").fetchone()[0]
            item_id = conn.execute("SELECT id FROM items LIMIT 1").fetchone()[0]
            qc_id = conn.execute("SELECT id, lote_id FROM qc_lecturas WHERE punto='PRODUCTO_TERMINADO' LIMIT 1").fetchone()

        rcli = client.post("/clientes/guardar", data={
            "cliente_id": str(cid), "nombre": "Cliente Editado Maps", "doc_tipo": "6", "doc_num": "20111222333",
            "telefono": "999111222", "direccion": "Av. Ancón 123", "zona": "Mi Perú",
            "maps_url": "https://maps.app.goo.gl/ejemplo", "comentario": "Portón azul", "next_url": "/clientes",
        }, follow_redirects=False)
        assert rcli.status_code == 303

        rit = client.post("/inventario/item/guardar", data={
            "item_id": str(item_id), "nombre": "Bidón 20L Editado", "tipo": "ENVASE", "unidad": "und",
            "stock_minimo": "10", "cuenta_pcge": "2611",
        }, follow_redirects=False)
        assert rit.status_code == 303

        # Editar lectura QC fuera de rango manda el lote a CUARENTENA
        rqc = client.post(f"/calidad/lectura/{qc_id['id']}/editar", data={
            "fecha": "2026-12-13", "hora": "11:00", "ph": "9.8", "tds": "40",
            "cloro": "0.0", "turbiedad": "0.1", "analista": "QA Edit",
        }, follow_redirects=False)
        assert rqc.status_code == 303

        with database.db_session(seeded_env) as conn:
            cli_row = conn.execute("SELECT maps_url, comentario, zona FROM clientes WHERE id=?", (cid,)).fetchone()
            assert cli_row["maps_url"] == "https://maps.app.goo.gl/ejemplo"
            assert cli_row["comentario"] == "Portón azul"
            assert cli_row["zona"] == "Mi Perú"
            assert conn.execute("SELECT estado FROM lotes WHERE id=?", (qc_id["lote_id"],)).fetchone()[0] == "CUARENTENA"

        # Reinicio SOLO_PLANTA conserva activos RYO pero borra ventas/compras
        r_sp = client.post("/backups/reiniciar", data={"modo": "SOLO_PLANTA", "confirmacion": "CONFIRMAR"}, follow_redirects=False)
        assert r_sp.status_code == 303
        with database.db_session(seeded_env) as conn:
            assert conn.execute("SELECT COUNT(*) FROM activos").fetchone()[0] >= 9
            assert conn.execute("SELECT COUNT(*) FROM ventas").fetchone()[0] == 0

        # Reinicio DEMO restaura ejemplos
        r_demo = client.post("/backups/reiniciar", data={"modo": "DEMO", "confirmacion": "CONFIRMAR"}, follow_redirects=False)
        assert r_demo.status_code == 303
        with database.db_session(seeded_env) as conn:
            assert conn.execute("SELECT COUNT(*) FROM ventas").fetchone()[0] > 0


def test_v22_alertas_ubl_kardex_y_export_web(seeded_env):
    import app as erp_app
    from services import alertas_sistema, kardex_insumo

    with database.db_session(seeded_env) as conn:
        # 1) Alertas enriquecidas con módulo, url y botón de acción
        als = alertas_sistema(conn)
        assert len(als) >= 2
        assert all("modulo" in a and "url" in a and "accion" in a for a in als)
        mods = {a["modulo"] for a in als}
        assert "Calidad DIGESA" in mods
        assert "Equipos y Mant." in mods

        cli_id = conn.execute("SELECT id FROM clientes WHERE doc_tipo='6' LIMIT 1").fetchone()[0]
        # Preparar lote con stock suficiente de BID20R (20) y AGUA10 (20)
        lid = crear_lote(conn, LoteIn(
            fecha="2026-12-13", hora_inicio="07:00", hora_fin="10:00", operador="QA UBL",
            agua_cruda_l=900, permeado_l=600,
            lineas=[LineaLote(producto="BID20R", cantidad=20), LineaLote(producto="AGUA10", cantidad=20)],
            lavado=LavadoIn(recibidos=20, aptos=20, detergente_l=1.0, sanitizante_l=1.0),
        ))
        _aprobar_lote(conn, lid)
        ll_20 = conn.execute("SELECT id FROM lote_lineas WHERE lote_id=? AND producto='BID20R'", (lid,)).fetchone()[0]
        ll_10 = conn.execute("SELECT id FROM lote_lineas WHERE lote_id=? AND producto='AGUA10'", (lid,)).fetchone()[0]

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        # 2) Bonificaciones consolidadas como ítems propios SUNAT UBL 2.1 (20x BID20R -> +1 + 20x AGUA10 -> +2 = 3 AGUA10)
        rv = client.post("/api/ventas", json={
            "fecha": "2026-12-13", "tipo_doc": "01", "cliente_id": cli_id,
            "items": [
                {"producto": "BID20R", "cantidad": 20, "lote_linea_id": ll_20},
                {"producto": "AGUA10", "cantidad": 20, "lote_linea_id": ll_10},
            ],
        })
        assert rv.status_code == 200
        vid = rv.json()["venta_id"]
        assert rv.json()["total"] == pytest.approx(196.00)  # 20*6.00 + 20*3.80

        ru = client.get(f"/comprobantes/venta/{vid}/ubl-json")
        assert ru.status_code == 200
        ubl = ru.json()
        assert ubl["ubl_version"] == "2.1"
        assert ubl["totales"]["total_pagar"] == pytest.approx(196.00)
        assert ubl["totales"]["op_gratuitas_valor_ref"] == pytest.approx(11.00)  # 2 * 5.50 (precio base 1 unid AGUA10; 1 BID20R + 1 AGUA10)
        assert len(ubl["lineas_gratuitas_bonificacion"]) == 1
        bono_ln = ubl["lineas_gratuitas_bonificacion"][0]
        assert bono_ln["cantidad"] == 2
        assert bono_ln["codigo_producto"] == "AGUA10"
        assert bono_ln["tipo_afectacion_igv"] == "15"
        assert bono_ln["codigo_tributo"] == "9996"
        assert bono_ln["valor_referencial_unitario"] == pytest.approx(5.50)
        assert bono_ln["importe_cobrar"] == 0.00
        assert ubl["leyendas"][0]["codigo"] == "1002"

        r_html = client.get(f"/comprobantes/venta/{vid}")
        assert r_html.status_code == 200
        assert "BONIFICACIÓN COMERCIAL" in r_html.text
        assert "Cód. 15" in r_html.text
        assert "LEYENDA 1002" in r_html.text

        # 3) Kardex valorizado + CSV + BOM editable
        with database.db_session(seeded_env) as conn:
            tapa20_id = conn.execute("SELECT id FROM items WHERE codigo='TAPA20'").fetchone()[0]
            kdx = kardex_insumo(conn, item_id=tapa20_id)
            assert len(kdx) >= 2
            assert kdx[0]["saldo_cant"] == pytest.approx(
                conn.execute("SELECT stock FROM items WHERE id=?", (tapa20_id,)).fetchone()[0]
            )
        assert client.get(f"/inventario?item_id={tapa20_id}").status_code == 200
        rcsv = client.get(f"/inventario/kardex.csv?item_id={tapa20_id}")
        assert rcsv.status_code == 200
        assert "Saldo Cant." in rcsv.text

        rbom = client.post("/inventario/bom/guardar", data={
            "producto_codigo": "BID20R", "item_codigo": "CANO20", "cantidad": "1",
        }, follow_redirects=False)
        assert rbom.status_code == 303
        with database.db_session(seeded_env) as conn:
            ant_cano = conn.execute("SELECT stock FROM items WHERE codigo='CANO20'").fetchone()[0]
            crear_lote(conn, LoteIn(
                fecha="2026-12-13", hora_inicio="11:00", hora_fin="12:00", operador="QA BOM",
                agua_cruda_l=100, permeado_l=60,
                lineas=[LineaLote(producto="BID20R", cantidad=3)],
                lavado=LavadoIn(recibidos=3, aptos=3, detergente_l=0.2, sanitizante_l=0.2),
            ))
            desp_cano = conn.execute("SELECT stock FROM items WHERE codigo='CANO20'").fetchone()[0]
            assert ant_cano - desp_cano == 3

        # 4) Exportación de catálogo web (JSON público con CORS incluso si auth_requerida=1, JS y CSV)
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '1')")
        r_pub = client.get("/api/public/catalogo.json")
        assert r_pub.status_code == 200
        assert r_pub.headers.get("access-control-allow-origin") == "*"
        cat = r_pub.json()
        assert len(cat["productos"]) >= 4
        assert any(p["codigo"] == "BID20R" and len(p["tarifas"]) == 6 for p in cat["productos"])

        # Volver a desactivar auth_requerida y probar descargas administrativas
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")
        assert client.get("/productos/export/json").status_code == 200
        r_js = client.get("/productos/export/js")
        assert r_js.status_code == 200
        assert "window.ACQUA_CATALOGO" in r_js.text
        r_pcsv = client.get("/productos/export/csv")
        assert r_pcsv.status_code == 200
        assert "PrecioUnit_IGV" in r_pcsv.text


def test_v23_datos_reales_y_rentabilidad(seeded_env):
    import app as erp_app
    from services import estado_resultados_y_flujo, liquidacion_621

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        # 1) Configurar empresa real con inicio en 2027-01-01 y ejecutar reinicio DATOS_REALES
        rcfg = client.post("/configuracion/empresa", data={
            "nombre_comercial": "ACQUA NOVA",
            "razon_social": "C&P HIDROSERVICIOS S.A.C.",
            "ruc": "20612345678",
            "ruc_fecha_obtencion": "2026-12-22",
            "direccion": "AA. HH. 21 de Marzo Mz. C Lt. 20, Ancón",
            "registro_sanitario": "DIGESA P1234526N-NAAQUA",
            "fecha_instalacion": "2026-12-30",
            "fecha_inicio_operaciones": "2027-01-01",
            "capacidad_lph": "300",
            "vida_util_dias": "180",
            "uit": "5500",
        }, follow_redirects=False)
        assert rcfg.status_code == 303

        r_real = client.post("/backups/reiniciar", data={"modo": "DATOS_REALES", "confirmacion": "CONFIRMAR"}, follow_redirects=False)
        assert r_real.status_code == 303

        with database.db_session(seeded_env) as conn:
            for tbl in ("compras", "activos", "mant_planes", "clientes", "capital", "ventas", "lotes", "producto_costos_historial"):
                assert conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0] == 0, f"Tabla {tbl} debía quedar en 0"
            assert conn.execute("SELECT COUNT(*) FROM productos").fetchone()[0] >= 4
            assert conn.execute("SELECT COUNT(*) FROM tarifas").fetchone()[0] >= 10
            assert conn.execute("SELECT COUNT(*) FROM producto_bom").fetchone()[0] >= 12
            assert conn.execute("SELECT valor FROM config WHERE clave='nombre_comercial'").fetchone()[0] == "ACQUA NOVA"
            assert conn.execute("SELECT valor FROM config WHERE clave='erp_inicializado'").fetchone()[0] == "1"

            fin_26 = estado_resultados_y_flujo(conn, 2026)
            fin_27 = estado_resultados_y_flujo(conn, 2027)
            assert fin_26["pnl_total"]["depreciacion"] == 0.0
            assert fin_26["flujo_total"]["saldo"] == 0.0
            assert fin_27["flujo_total"]["saldo"] == 0.0
            liq = liquidacion_621(conn)
            assert len(liq) == 1 and liq[0]["periodo"] == "202701"
            assert liq[0]["igv_compras"] == 0.0

        # No debe re-sembrar demo automáticamente tras DATOS_REALES
        assert seed.seed_data(db_path=seeded_env, reset=False) is False

        # 2) Módulo /rentabilidad en limpio + configuración de costo base estimado
        r_ren0 = client.get("/rentabilidad")
        assert r_ren0.status_code == 200
        assert "Rentabilidad y Costo Unitario Evolutivo" in r_ren0.text

        r_c = client.post("/rentabilidad/config", data={
            "producto_codigo": "BID20R",
            "costo_prod_estimado": "1.20",
            "costo_venta_extra": "0.50",
            "margen_objetivo_pct": "40.0",
            "notas": "Flete local Ancón",
        }, follow_redirects=False)
        assert r_c.status_code == 303

        with database.db_session(seeded_env) as conn:
            row_h = conn.execute(
                "SELECT costo_prod_unit, costo_venta_unit, costo_total_unit FROM producto_costos_historial "
                "WHERE producto_codigo='BID20R' ORDER BY periodo DESC LIMIT 1"
            ).fetchone()
            assert row_h is not None
            assert row_h["costo_prod_unit"] == pytest.approx(1.20)
            assert row_h["costo_venta_unit"] == pytest.approx(0.50)
            assert row_h["costo_total_unit"] == pytest.approx(1.70)

        # 3) Restaurar DEMO y validar actualización evolutiva con costos reales de lotes, Kardex, CIF y OPEX
        assert client.post("/backups/reiniciar", data={"modo": "DEMO", "confirmacion": "CONFIRMAR"}, follow_redirects=False).status_code == 303
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")
        r_ren1 = client.get("/rentabilidad")
        assert r_ren1.status_code == 200
        assert "BID20R" in r_ren1.text
        assert client.post("/rentabilidad/recalcular", follow_redirects=False).status_code == 303

        with database.db_session(seeded_env) as conn:
            real_rows = conn.execute(
                "SELECT COUNT(*) FROM producto_costos_historial WHERE costo_total_unit > 0 AND fuente IN ('REAL', 'MIXTO')"
            ).fetchone()[0]
            assert real_rows >= 3


def test_v24_version_sunat_y_auditoria(seeded_env):
    import app as erp_app
    import prediction_engine
    import sunat_exporter
    from models import APP_VERSION
    from services import actualizar_venta, crear_venta, registrar_cobro

    assert erp_app.app.version == APP_VERSION

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        rh = client.get("/health")
        assert rh.status_code == 200
        assert rh.json() == {"status": "ok"}

        # 1) Validación estricta de estructura SUNAT (35, 42 y 21 campos) + cobro en mes posterior + DNI tipo 1
        with database.db_session(seeded_env) as conn:
            hoy = date.today()
            per_venta = f"{hoy.year}{hoy.month:02d}"
            sig_m = hoy.month % 12 + 1
            sig_y = hoy.year + (hoy.month == 12)
            per_cobro = f"{sig_y}{sig_m:02d}"
            f_cobro = f"{sig_y:04d}-{sig_m:02d}-05"

            cli_dni = conn.execute("SELECT id FROM clientes WHERE doc_tipo='1' LIMIT 1").fetchone()[0]
            cli_ruc = conn.execute("SELECT id FROM clientes WHERE doc_tipo='6' LIMIT 1").fetchone()[0]
            ll_id = conn.execute(
                "SELECT ll.id FROM lote_lineas ll JOIN lotes l ON l.id=ll.lote_id "
                "WHERE ll.producto='BID20R' AND l.estado='LIBERADO' AND (ll.cantidad - ll.vendido) >= 4 LIMIT 1"
            ).fetchone()[0]

            vid_cred = crear_venta(conn, VentaIn(
                fecha=hoy.isoformat(), tipo_doc="03", cliente_id=cli_dni, medio_pago="CREDITO",
                monto_pagado=0.0,
                items=[VentaItemIn(producto="BID20R", cantidad=2, lote_linea_id=ll_id)],
            ))
            registrar_cobro(conn, vid_cred, f_cobro, 22.0, "TRANSFERENCIA", "OP-SIG-MES")

            # Cambiar tipo de comprobante de Boleta (03) a Factura (01) asigna serie de Factura
            vid_nuevo = actualizar_venta(conn, vid_cred, VentaIn(
                fecha=hoy.isoformat(), tipo_doc="01", cliente_id=cli_ruc, medio_pago="EFECTIVO",
                items=[VentaItemIn(producto="BID20R", cantidad=2, lote_linea_id=ll_id)],
            ))
            v_act = conn.execute("SELECT tipo_doc, serie FROM ventas WHERE id=?", (vid_nuevo,)).fetchone()
            assert v_act["tipo_doc"] == "01" and v_act["serie"] == "F001"

            # Validar longitud exacta de campos PLE
            _, txt_rvie, _ = sunat_exporter.generar_rvie_ple14_1(conn, per_venta)
            for line in txt_rvie.strip().splitlines():
                assert len(line.split("|")) == 36  # 35 campos + pipe final

            _, txt_rce, _ = sunat_exporter.generar_rce_ple8_1(conn, per_venta)
            for line in txt_rce.strip().splitlines():
                assert len(line.split("|")) == 43  # 42 campos + pipe final

            _, txt_dia, ent_dia = sunat_exporter.generar_diario_ple5_3(conn, per_venta)
            for line in txt_dia.strip().splitlines():
                assert len(line.split("|")) == 22  # 21 campos + pipe final
            assert round(sum(e["debe"] for e in ent_dia), 2) == round(sum(e["haber"] for e in ent_dia), 2)

            # Verificar que un cliente DNI de 8 dígitos emita tipo doc '1' en PLE 5.3
            crear_venta(conn, VentaIn(
                fecha=hoy.isoformat(), tipo_doc="03", cliente_id=cli_dni, medio_pago="CREDITO",
                monto_pagado=0.0,
                items=[VentaItemIn(producto="BID20R", cantidad=1, lote_linea_id=ll_id)],
            ))
            registrar_cobro(conn, conn.execute("SELECT MAX(id) FROM ventas").fetchone()[0], f_cobro, 11.0, "YAPE_PLIN", "YP-99")
            _, txt_dia2, ent_dia2 = sunat_exporter.generar_diario_ple5_3(conn, per_venta)
            assert any(e["doc_tipo_tercero"] == "1" for e in ent_dia2)
            _, txt_cob_sig, ent_cob_sig = sunat_exporter.generar_diario_ple5_3(conn, per_cobro)
            assert any(e["cuo"].startswith(f"CB{per_cobro}") for e in ent_cob_sig)
            assert round(sum(e["debe"] for e in ent_cob_sig), 2) == round(sum(e["haber"] for e in ent_cob_sig), 2)

            # 2) Producto nuevo con cuenta_bidones=1 entra en Radar 2.0 y WhatsApp usa marca configurada
            from services import guardar_cliente
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('nombre_comercial', 'ACQUA TEST')")
            conn.execute(
                "INSERT OR REPLACE INTO productos(codigo,nombre,litros,producible,cuenta_bidones,requiere_lote,activo,orden) "
                "VALUES ('BID12','Bidón 12L',12.0,1,1,0,1,10)"
            )
            conn.execute(
                "INSERT INTO tarifas(producto, min_qty, max_qty, precio, bonificacion_unidades, bonificacion_producto) "
                "VALUES ('BID12', 1, NULL, 10.0, 0, '')"
            )
            cli_b12 = guardar_cliente(conn, {
                "nombre": "Cliente Nuevo BID12", "doc_tipo": "1", "doc_num": "70001122",
                "telefono": "987000111", "zona": "Ancón Centro", "frecuencia_estimada_dias": 5,
            })
            vid_b12 = crear_venta(conn, VentaIn(
                fecha=(hoy - timedelta(days=5)).isoformat(), tipo_doc="03", cliente_id=cli_b12,
                medio_pago="EFECTIVO",
                items=[VentaItemIn(producto="BID12", cantidad=1)],
            ))
            assert vid_b12 > 0
            rad = prediction_engine.calcular_radar(conn, fecha_ref=hoy.isoformat())
            cli_rad = next((c for c in rad["clientes"] if c["cliente_id"] == cli_b12), None)
            assert cli_rad is not None
            assert "ACQUA%20TEST" in cli_rad["whatsapp_url"]

        # 3) Limpieza de log de auditoría desde /configuracion/auditoria/limpiar
        r_cl = client.post("/configuracion/auditoria/limpiar", data={"confirmacion": "LIMPIAR"}, follow_redirects=False)
        assert r_cl.status_code == 303
        with database.db_session(seeded_env) as conn:
            logs = conn.execute("SELECT accion, resumen FROM audit_log").fetchall()
            assert len(logs) == 1 and logs[0]["accion"] == "LIMPIAR"


def test_v241_rentabilidad_sin_tarifa_y_media_servidor(seeded_env):
    import app as erp_app
    import routers.crm as r_crm
    from services import cotizar_venta

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        # 1) Producto personalizado sin tarifa (ej. ICE15KG) y ACC eliminado no debe romper /rentabilidad
        assert client.post("/backups/reiniciar", data={"modo": "DATOS_REALES", "confirmacion": "CONFIRMAR"}, follow_redirects=False).status_code == 303
        with database.db_session(seeded_env) as conn:
            conn.execute("DELETE FROM tarifas WHERE producto='ACC'")
            conn.execute("DELETE FROM productos WHERE codigo='ACC'")
            conn.execute("DELETE FROM tarifas WHERE producto='ICE15KG'")
            conn.execute(
                "INSERT OR REPLACE INTO productos(codigo,nombre,litros,producible,cuenta_bidones,requiere_lote,activo,orden) "
                "VALUES ('ICE15KG','Hielo bolsa 1.5 kg',0.0,0,1,0,1,50)"
            )
            cot = cotizar_venta(conn, VentaIn(
                fecha="2027-01-05", tipo_doc="03", cliente_id=1, medio_pago="EFECTIVO",
                items=[VentaItemIn(producto="ICE15KG", cantidad=3, precio_manual=6.0)],
            ))
            assert cot["total"] == pytest.approx(18.0)

        r_rent = client.get("/rentabilidad")
        assert r_rent.status_code == 200
        assert "ICE15KG" in r_rent.text
        assert "SIN TARIFA" in r_rent.text

        # 2) Subida de promo exige autenticación antes de escribir archivo en disco
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '1')")
        r_unauth = client.post(
            "/crm-whatsapp/promo",
            data={"titulo": "Flyer Bloqueado"},
            files={"archivo": ("blocked.png", b"\x89PNG\r\n\x1a\nfake", "image/png")},
            follow_redirects=False,
        )
        assert r_unauth.status_code == 303 and "/login" in r_unauth.headers["location"]
        assert list(r_crm.PROMOS_DIR.glob("*blocked*")) == []

        # 3) Subida en servidor, URL HTTPS tras proxy Tailscale Funnel y eliminación física
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")
        r_up = client.post(
            "/crm-whatsapp/promo",
            data={"titulo": "Promo Verano", "descripcion": "2x1"},
            files={"archivo": ("verano.png", b"\x89PNG\r\n\x1a\nfakeimg", "image/png")},
            follow_redirects=False,
        )
        assert r_up.status_code == 303

        with database.db_session(seeded_env) as conn:
            promo = conn.execute("SELECT id, filename FROM media_promos ORDER BY id DESC LIMIT 1").fetchone()
            assert promo is not None
            assert (r_crm.PROMOS_DIR / promo["filename"]).exists()
            tpl_id = conn.execute("SELECT id FROM whatsapp_templates LIMIT 1").fetchone()[0]
            from services import guardar_cliente
            cli_id = guardar_cliente(conn, {
                "nombre": "Cliente Promo", "doc_tipo": "1", "doc_num": "71234567",
                "telefono": "999888777", "zona": "Ancón Centro",
            })

        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("ERP_PUBLIC_BASE_URL", "https://erp-ejemplo.ts.net")
            r_prev = client.post(
                "/api/whatsapp/preview",
                json={
                    "template_id": tpl_id, "cliente_id": cli_id, "producto": "BID20R", "cantidad": 2,
                    "promo_url": f"/static/promos/{promo['filename']}",
                },
                headers={"x-forwarded-proto": "https", "x-forwarded-host": "malicioso.example"},
            )
        assert r_prev.status_code == 200
        assert f"https://erp-ejemplo.ts.net/static/promos/{promo['filename']}" in r_prev.json()["mensaje"]
        assert "malicioso.example" not in r_prev.json()["mensaje"]

        r_del = client.post(f"/crm-whatsapp/promo/{promo['id']}/eliminar", follow_redirects=False)
        assert r_del.status_code == 303
        assert not (r_crm.PROMOS_DIR / promo["filename"]).exists()


def test_v25_categorias_gastos_y_edicion_compras(seeded_env):
    import app as erp_app
    import sunat_exporter
    from models import CATEGORIAS_GASTO, CATEGORIAS_GASTO_ALIAS
    from services import actualizar_compra, calcular_compra, compras_listado, crear_compra

    assert len(CATEGORIAS_GASTO) == 31

    with database.db_session(seeded_env) as conn:
        cfg = database.get_config(conn)

        # 1) Validar las 31 categorías + alias antiguos
        for cat, (grp, cta) in CATEGORIAS_GASTO.items():
            res = calcular_compra(cfg, {
                "tipo_doc": "01" if grp != "NO_DEDUCIBLE" else "00",
                "prov_doc_num": "20601234567",
                "categoria": cat,
                "total": 118.0,
            })
            assert res["grupo"] == grp
            if grp != "ACTIVO":
                assert res["cuenta_pcge"] == cta
            if grp == "NO_DEDUCIBLE":
                assert res["tratamiento_renta"] == "NO_DEDUCIBLE"
                assert res["credito_fiscal"] == 0.0

        for old_cat, new_cat in CATEGORIAS_GASTO_ALIAS.items():
            res_old = calcular_compra(cfg, {
                "tipo_doc": "01", "prov_doc_num": "20601234567", "categoria": old_cat, "total": 118.0,
            })
            assert res_old["categoria"] == new_cat

        # 2) Doc BCO (deducible sin IGV) y doc 00 (NO_DEDUCIBLE) + Vehículo 20% depr (PCGE 3341)
        cid_bco = crear_compra(conn, {
            "fecha": "2027-01-10", "tipo_doc": "BCO", "serie": "BCP", "numero": "202701",
            "prov_doc_tipo": "6", "prov_doc_num": "20100047218", "prov_nombre": "BANCO DE CRÉDITO",
            "categoria": "OPEX - Gastos bancarios y financieros (comisiones, ITF, intereses)",
            "descripcion": "Comisión mantenimiento + ITF enero", "total": 45.0, "medio_pago": "TRANSFERENCIA",
        })
        cid_00 = crear_compra(conn, {
            "fecha": "2027-01-11", "tipo_doc": "00", "serie": "INT", "numero": "0001",
            "prov_doc_tipo": "0", "prov_doc_num": "-", "prov_nombre": "VARIOS",
            "categoria": "NO DEDUCIBLE - Movilidad, pasajes y alimentación sin factura",
            "descripcion": "Pasajes reparto sin comprobante", "total": 30.0, "medio_pago": "EFECTIVO",
        })
        c_00 = conn.execute("SELECT tratamiento_renta, credito_fiscal FROM compras WHERE id=?", (cid_00,)).fetchone()
        assert c_00["tratamiento_renta"] == "NO_DEDUCIBLE" and c_00["credito_fiscal"] == 0.0

        cid_veh = crear_compra(conn, {
            "fecha": "2027-01-12", "tipo_doc": "01", "serie": "F001", "numero": "000991",
            "prov_doc_tipo": "6", "prov_doc_num": "20100112233", "prov_nombre": "AUTOMOTRIZ NORTE S.A.C.",
            "categoria": "ACTIVO FIJO - Vehículos y equipo de transporte",
            "categoria_activo": "VEHICULO",
            "descripcion": "Furgoneta de reparto ACQUA", "total": 23600.0,
            "medio_pago": "TRANSFERENCIA", "nro_operacion": "BCP-VEH-01",
        })
        c_veh = conn.execute("SELECT cuenta_pcge FROM compras WHERE id=?", (cid_veh,)).fetchone()
        act_veh = conn.execute("SELECT categoria, tasa_depr FROM activos WHERE compra_id=?", (cid_veh,)).fetchone()
        assert c_veh["cuenta_pcge"] == "3341"
        assert act_veh["categoria"] == "VEHICULO" and act_veh["tasa_depr"] == pytest.approx(0.20)
        assert any(x["id"] == cid_veh and x["categoria_activo"] == "VEHICULO" for x in compras_listado(conn))

        # PLE 5.3 válido con BCO y 00
        _, txt_dia, ent_dia = sunat_exporter.generar_diario_ple5_3(conn, "202701")
        for line in txt_dia.strip().splitlines():
            assert len(line.split("|")) == 22
        assert round(sum(e["debe"] for e in ent_dia), 2) == round(sum(e["haber"] for e in ent_dia), 2)
        assert cid_bco > 0

        # 3) Editar compra de INVENTARIO preserva documento_digital vinculado y actualiza stock
        it = conn.execute("SELECT id, stock FROM items WHERE codigo='DET'").fetchone()
        stock_ini = float(it["stock"])
        cid_inv = crear_compra(conn, {
            "fecha": "2027-01-15", "tipo_doc": "01", "serie": "F002", "numero": "00010",
            "prov_doc_num": "20541122334", "prov_nombre": "QUÍMICA INDUSTRIAL",
            "categoria": "INVENTARIO - Químicos y suministros con stock (almacén)",
            "descripcion": "Detergente alcalino", "total": 118.0, "medio_pago": "YAPE_PLIN",
            "item_id": it["id"], "item_cantidad": 5,
        })
        did = conn.execute(
            "INSERT INTO documentos_digitales(fecha, categoria, titulo, filename, compra_id) VALUES (?,?,?,?,?)",
            ("2027-01-15", "FACTURA_PROVEEDOR", "Factura Detergente", "f_det.pdf", cid_inv),
        ).lastrowid
        new_cid_inv = actualizar_compra(conn, cid_inv, {
            "fecha": "2027-01-15", "tipo_doc": "01", "serie": "F002", "numero": "00010",
            "prov_doc_num": "20541122334", "prov_nombre": "QUÍMICA INDUSTRIAL",
            "categoria": "INVENTARIO - Químicos y suministros con stock (almacén)",
            "descripcion": "Detergente alcalino editado", "total": 236.0, "medio_pago": "YAPE_PLIN",
            "item_id": it["id"], "item_cantidad": 10,
        })
        stock_fin = float(conn.execute("SELECT stock FROM items WHERE id=?", (it["id"],)).fetchone()[0])
        assert stock_fin == pytest.approx(stock_ini + 10)
        assert conn.execute("SELECT compra_id FROM documentos_digitales WHERE id=?", (did,)).fetchone()[0] == new_cid_inv

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        rc = client.get("/compras")
        assert rc.status_code == 200
        assert "COGS - Otros costos directos de producción" in rc.text
        assert "OPEX - Gastos bancarios y financieros (comisiones, ITF, intereses)" in rc.text


def test_v26_venta_y_precio_equilibrio(seeded_env):
    import app as erp_app
    from services import (
        _calcular_rentabilidad_rango,
        alertas_sistema,
        compute_kpis,
        crear_compra,
        crear_lote,
        crear_venta,
        guardar_cliente,
    )

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        # Escenario controlado en limpio (2027-02):
        # BID20R a S/ 7.08 c/IGV (S/ 6.00 s/IGV), costo_mat = 1.00, COGS = 500, OPEX = 1000 => CF = 1500
        # 200 unidades vendidas => MCu = 5.00, PE_und = 300, VentaEq = 1800 neto / 2124 c/IGV, PrecioEq = 8.50 neto / 10.03 c/IGV
        assert client.post("/backups/reiniciar", data={"modo": "DATOS_REALES", "confirmacion": "CONFIRMAR"}, follow_redirects=False).status_code == 303

        with database.db_session(seeded_env) as conn:
            # Ajustar costo_promedio directo en TAPA20=0.50, PREC20=0.30, ETIQ20=0.20 (total BOM = 1.00)
            # y precio BID20R = 7.08 para el rango 200 und
            conn.execute("UPDATE items SET stock=500, costo_promedio=0.50 WHERE codigo='TAPA20'")
            conn.execute("UPDATE items SET stock=500, costo_promedio=0.30 WHERE codigo='PREC20'")
            conn.execute("UPDATE items SET stock=500, costo_promedio=0.20 WHERE codigo='ETIQ20'")
            conn.execute("UPDATE items SET stock=50, costo_promedio=0.0 WHERE codigo IN ('DET','SAN')")
            conn.execute("DELETE FROM tarifas WHERE producto='BID20R'")
            conn.execute(
                "INSERT INTO tarifas(producto, min_qty, max_qty, precio, bonificacion_unidades, bonificacion_producto) "
                "VALUES ('BID20R', 1, NULL, 7.08, 0, '')"
            )
            lid1 = crear_lote(conn, LoteIn(
                fecha="2027-02-01", hora_inicio="06:00", hora_fin="13:00", operador="QA Eq",
                agua_cruda_l=3200, permeado_l=2050,
                lineas=[LineaLote(producto="BID20R", cantidad=100)],
                lavado=LavadoIn(recibidos=100, aptos=100, detergente_l=0.5, sanitizante_l=0.5),
            ))
            _aprobar_lote(conn, lid1, "2027-02-01")
            ll1 = conn.execute("SELECT id FROM lote_lineas WHERE lote_id=? AND producto='BID20R'", (lid1,)).fetchone()[0]

            lid2 = crear_lote(conn, LoteIn(
                fecha="2027-02-02", hora_inicio="06:00", hora_fin="13:00", operador="QA Eq",
                agua_cruda_l=3200, permeado_l=2050,
                lineas=[LineaLote(producto="BID20R", cantidad=100)],
                lavado=LavadoIn(recibidos=100, aptos=100, detergente_l=0.5, sanitizante_l=0.5),
            ))
            _aprobar_lote(conn, lid2, "2027-02-02")
            ll2 = conn.execute("SELECT id FROM lote_lineas WHERE lote_id=? AND producto='BID20R'", (lid2,)).fetchone()[0]

            cli_id = guardar_cliente(conn, {
                "nombre": "Bodega Equilibrio", "doc_tipo": "6", "doc_num": "20555666777", "zona": "Ancón Centro",
            })
            crear_venta(conn, VentaIn(
                fecha="2027-02-10", tipo_doc="01", cliente_id=cli_id, medio_pago="EFECTIVO",
                items=[
                    VentaItemIn(producto="BID20R", cantidad=100, lote_linea_id=ll1),
                    VentaItemIn(producto="BID20R", cantidad=100, lote_linea_id=ll2),
                ],
            ))
            crear_compra(conn, {
                "fecha": "2027-02-05", "tipo_doc": "TAS", "serie": "E", "numero": "1",
                "prov_doc_tipo": "6", "prov_doc_num": "20100152356", "prov_nombre": "SEDAPAL",
                "categoria": "COGS - Agua cruda / SEDAPAL", "descripcion": "Agua cruda",
                "total": 500.0, "medio_pago": "TRANSFERENCIA",
            })
            crear_compra(conn, {
                "fecha": "2027-02-06", "tipo_doc": "TAS", "serie": "A", "numero": "1",
                "prov_doc_tipo": "6", "prov_doc_num": "20100000001", "prov_nombre": "MUNICIPALIDAD",
                "categoria": "OPEX - Licencias, tasas, DIGESA y análisis de laboratorio", "descripcion": "Tasa fija",
                "total": 1000.0, "medio_pago": "TRANSFERENCIA",
            })

            calc = _calcular_rentabilidad_rango(conn, "2027-02-01", "2027-02-28")
            b20r = next(f for f in calc["filas"] if f["codigo"] == "BID20R")
            assert b20r["margen_contribucion_unit"] == pytest.approx(5.00)
            assert b20r["punto_equilibrio_und"] == 300
            assert b20r["venta_equilibrio_neta"] == pytest.approx(1800.00)
            assert b20r["venta_equilibrio_igv"] == pytest.approx(2124.00)
            assert b20r["precio_equilibrio_neto"] == pytest.approx(8.50)
            assert b20r["precio_equilibrio_igv"] == pytest.approx(10.03)

            eq = calc["equilibrio"]
            assert eq["costos_fijos"] == pytest.approx(1500.00)
            assert eq["venta_equilibrio_neta"] == pytest.approx(1800.00)
            assert eq["venta_equilibrio_igv"] == pytest.approx(2124.00)
            assert eq["avance_pct"] == pytest.approx(66.67)
            assert eq["estado"] == "EN_CAMINO"

            kpis = compute_kpis(conn, "2027-02-01", "2027-02-28")
            assert kpis["equilibrio"]["venta_equilibrio_igv"] == pytest.approx(2124.00)

            als = alertas_sistema(conn)
            assert any(a["modulo"] == "Rentabilidad" and "BID20R" in a["texto"] for a in als)

        r_dash = client.get("/?periodo=202702")
        assert r_dash.status_code == 200
        assert "Tu día ·" in r_dash.text

        r_kpi = client.get("/api/kpis?d1=2027-02-01&d2=2027-02-28")
        assert r_kpi.status_code == 200
        assert r_kpi.json()["equilibrio"]["venta_equilibrio_igv"] == pytest.approx(2124.00)

        r_rent = client.get("/rentabilidad?anio=2027&periodo=202702")
        assert r_rent.status_code == 200
        assert "Simulador Interactivo: Venta de Equilibrio y Precio de Equilibrio" in r_rent.text
        assert "Venta de Equilibrio Global Multi-Producto" in r_rent.text


def test_v27_admin_cambiar_clave_y_eliminar_usuario(seeded_env):
    import app as erp_app

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '1')")
            op_id = conn.execute("SELECT id FROM usuarios WHERE usuario='operador'").fetchone()[0]
            adm_id = conn.execute("SELECT id FROM usuarios WHERE usuario='admin'").fetchone()[0]

        # 1) OPERADOR y VENTAS NO pueden cambiar contraseña ni eliminar usuarios (403)
        assert client.post("/login", data={"usuario": "operador", "password": "operador123"}, follow_redirects=False).status_code == 303
        assert client.post(
            f"/configuracion/usuario/{op_id}/password",
            data={"new_password": "hack123", "confirm_password": "hack123"},
            follow_redirects=False,
        ).status_code == 403
        assert client.post(f"/configuracion/usuario/{op_id}/eliminar", follow_redirects=False).status_code == 403

        assert client.post("/login", data={"usuario": "ventas", "password": "ventas123"}, follow_redirects=False).status_code == 303
        assert client.post(
            f"/configuracion/usuario/{op_id}/password",
            data={"new_password": "hack123", "confirm_password": "hack123"},
            follow_redirects=False,
        ).status_code == 403
        assert client.post(f"/configuracion/usuario/{op_id}/eliminar", follow_redirects=False).status_code == 403

        # 2) ADMIN sí puede cambiar contraseña (ej. a operador y a admin) y verificar login con nueva clave
        assert client.post("/login", data={"usuario": "admin", "password": "admin123"}, follow_redirects=False).status_code == 303
        r_pw = client.post(
            f"/configuracion/usuario/{op_id}/password",
            data={"new_password": "nuevaClave99", "confirm_password": "nuevaClave99"},
            follow_redirects=False,
        )
        assert r_pw.status_code == 303
        assert "Contrase%C3%B1a+actualizada" in r_pw.headers["location"]

        # Clave que no coincide o muy corta es rechazada
        r_bad = client.post(
            f"/configuracion/usuario/{op_id}/password",
            data={"new_password": "abc1", "confirm_password": "otra"},
            follow_redirects=False,
        )
        assert r_bad.status_code == 303 and "err=" in r_bad.headers["location"]

        # Operador entra con su nueva clave
        client.post("/login", data={"usuario": "operador", "password": "nuevaClave99"}, follow_redirects=False)
        assert client.get("/produccion").status_code == 200

        # 3) ADMIN crea un usuario temporal y luego lo elimina; no puede eliminar a 'admin' ni a sí mismo
        client.post("/login", data={"usuario": "admin", "password": "admin123"}, follow_redirects=False)
        assert client.post("/configuracion/usuario", data={
            "usuario": "temp_user", "nombre": "Temporal", "rol": "VENTAS", "password": "temp12345",
        }, follow_redirects=False).status_code == 303
        with database.db_session(seeded_env) as conn:
            temp_id = conn.execute("SELECT id FROM usuarios WHERE usuario='temp_user'").fetchone()[0]

        # Protege admin principal y auto-eliminación
        r_del_adm = client.post(f"/configuracion/usuario/{adm_id}/eliminar", follow_redirects=False)
        assert r_del_adm.status_code == 303 and "err=" in r_del_adm.headers["location"]

        # Elimina usuario temporal
        r_del_tmp = client.post(f"/configuracion/usuario/{temp_id}/eliminar", follow_redirects=False)
        assert r_del_tmp.status_code == 303 and "msg=" in r_del_tmp.headers["location"]

        with database.db_session(seeded_env) as conn:
            assert conn.execute("SELECT id FROM usuarios WHERE id=?", (temp_id,)).fetchone() is None
            assert conn.execute("SELECT id FROM usuarios WHERE id=?", (adm_id,)).fetchone() is not None


def test_v28_cotizacion_prospecto_distritos_minimos_impresion(seeded_env, tmp_path):
    import sqlite3
    import app as erp_app
    from services import (
        eliminar_cliente,
        evaluar_pedido_distrito,
        guardar_cliente,
        minimos_por_producto,
        obtener_distrito_cfg,
        zonas_entrega_listado,
    )

    # 1) Migración segura desde esquema antiguo (cotizaciones.cliente_id NOT NULL con cotización existente)
    legacy_db = tmp_path / "legacy_v27.db"
    conn_l = sqlite3.connect(str(legacy_db))
    conn_l.executescript("""
        CREATE TABLE clientes (id INTEGER PRIMARY KEY AUTOINCREMENT, nombre TEXT NOT NULL, doc_tipo TEXT DEFAULT '1',
            doc_num TEXT DEFAULT '', telefono TEXT DEFAULT '', direccion TEXT DEFAULT '', zona TEXT DEFAULT 'Ancón', activo INTEGER DEFAULT 1);
        CREATE TABLE cotizaciones (
            id INTEGER PRIMARY KEY AUTOINCREMENT, codigo TEXT UNIQUE NOT NULL, fecha TEXT NOT NULL,
            vigencia_dias INTEGER DEFAULT 7, cliente_id INTEGER NOT NULL REFERENCES clientes(id),
            base REAL NOT NULL, igv REAL NOT NULL, total REAL NOT NULL, descuento_monto REAL DEFAULT 0,
            estado TEXT DEFAULT 'EMITIDA', observaciones TEXT, creado TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE cotizacion_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT, cotizacion_id INTEGER NOT NULL REFERENCES cotizaciones(id) ON DELETE CASCADE,
            producto TEXT NOT NULL, cantidad INTEGER NOT NULL, precio_lista REAL, precio_unit REAL,
            subtotal REAL, bonificacion_unidades INTEGER DEFAULT 0, bonificacion_producto TEXT DEFAULT ''
        );
        INSERT INTO clientes(id, nombre, zona) VALUES (9, 'Cliente Antiguo', 'Ancón');
        INSERT INTO cotizaciones(id, codigo, fecha, vigencia_dias, cliente_id, base, igv, total, observaciones)
            VALUES (3, 'COT-202612-001', '2026-12-18', 7, 9, 33.90, 6.10, 40.00, 'Previa');
        INSERT INTO cotizacion_items(cotizacion_id, producto, cantidad, precio_lista, precio_unit, subtotal)
            VALUES (3, 'AGUA10', 10, 4.00, 4.00, 40.00);
    """)
    conn_l.commit()
    conn_l.close()

    database.init_db(legacy_db)
    with database.db_session(legacy_db) as conn:
        q3 = conn.execute("SELECT * FROM cotizaciones WHERE id=3").fetchone()
        assert q3 is not None and q3["codigo"] == "COT-202612-001" and q3["cliente_id"] == 9
        it3 = conn.execute("SELECT * FROM cotizacion_items WHERE cotizacion_id=3").fetchall()
        assert len(it3) == 1 and it3[0]["cantidad"] == 10
        cli_col = next(r for r in conn.execute("PRAGMA table_info(cotizaciones)").fetchall() if r[1] == "cliente_id")
        assert cli_col[3] == 0  # nullable!
        assert len(zonas_entrega_listado(conn)) == 7

    # 2) Configurar productos y tarifas reales (min_qty > 1 en AGUA10, ICE15KG, ICE3KG)
    with database.db_session(seeded_env) as conn:
        assert len(zonas_entrega_listado(conn)) == 7
        pp = obtener_distrito_cfg(conn, "Puente Piedra")
        ancon = obtener_distrito_cfg(conn, "Ancón")
        assert pp["minimo_ruta"] == 80.0 and pp["minimo_inmediato"] == 150.0
        assert ancon["minimo_ruta"] == 30.0 and ancon["minimo_inmediato"] == 50.0

        # 4 estados de evaluar_pedido_distrito
        assert evaluar_pedido_distrito(5, pp, es_recojo_planta=True)["estado"] == "recojo_en_planta"
        assert evaluar_pedido_distrito(150, pp)["estado"] == "envio_inmediato"
        ev_ruta = evaluar_pedido_distrito(80, pp)
        assert ev_ruta["estado"] == "dia_de_ruta" and ev_ruta["cumple_ruta"] and not ev_ruta["cumple_inmediato"]
        assert ev_ruta["falta_inmediato"] == pytest.approx(70.0)
        ev_bajo = evaluar_pedido_distrito(40, pp)
        assert ev_bajo["estado"] == "bajo_minimo" and ev_bajo["falta_ruta"] == pytest.approx(40.0)
        assert ev_bajo["falta_inmediato"] == pytest.approx(110.0)

        # Tarifas reales de producción
        conn.execute(
            "INSERT OR REPLACE INTO productos(codigo,nombre,litros,producible,cuenta_bidones,requiere_lote,activo,orden) "
            "VALUES ('ICE15KG','Hielo bolsa 1.5 kg',0,1,0,0,1,4), ('ICE3KG','Hielo bolsa 3 kg',0,1,0,0,1,5)"
        )
        conn.execute("DELETE FROM tarifas")
        conn.executemany(
            "INSERT INTO tarifas(producto, min_qty, max_qty, precio, bonificacion_unidades, bonificacion_producto) "
            "VALUES (?,?,?,?,?,?)",
            [
                ("AGUA10", 10, 14, 4.00, 0, ""), ("AGUA10", 15, 19, 3.90, 1, "AGUA10"),
                ("AGUA10", 20, 39, 3.80, 2, "AGUA10"), ("AGUA10", 40, None, 3.80, 4, "AGUA10"),
                ("BID20C", 1, 4, 25.00, 0, ""), ("BID20C", 5, 9, 22.00, 0, ""), ("BID20C", 10, None, 20.00, 1, "AGUA10"),
                ("BID20R", 1, 2, 11.00, 0, ""), ("BID20R", 3, 4, 8.50, 0, ""), ("BID20R", 5, 11, 7.00, 0, ""),
                ("BID20R", 12, 15, 6.50, 0, ""), ("BID20R", 16, 19, 6.20, 0, ""), ("BID20R", 20, None, 6.00, 1, "AGUA10"),
                ("ICE15KG", 15, 19, 2.10, 0, ""), ("ICE15KG", 20, 29, 2.00, 1, "ICE15KG"),
                ("ICE15KG", 30, 39, 2.00, 2, "ICE15KG"), ("ICE15KG", 40, None, 2.00, 3, "ICE15KG"),
                ("ICE3KG", 6, 8, 5.00, 0, ""), ("ICE3KG", 9, 13, 4.50, 1, "ICE15KG"),
                ("ICE3KG", 14, 19, 4.20, 1, "ICE3KG"), ("ICE3KG", 20, None, 4.00, 2, "ICE3KG"),
            ],
        )
        mins = minimos_por_producto(conn)
        assert mins["AGUA10"] == 10 and mins["ICE15KG"] == 15 and mins["ICE3KG"] == 6 and mins["BID20R"] == 1

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        # 3) /api/cotizar con AGUA10 x 5 (bajo mínimo) NO falla, devuelve alerta y ajuste dinámico
        r_prev = client.post("/api/cotizar", json={
            "fecha": "2027-01-05", "tipo_doc": "03", "es_cliente_nuevo": True,
            "distrito": "Puente Piedra", "es_recojo_planta": False,
            "items": [{"producto": "AGUA10", "cantidad": 5}],
        })
        assert r_prev.status_code == 200
        d = r_prev.json()
        assert d["cumple_minimos_producto"] is False
        assert d["alertas_minimo_producto"][0]["min_cantidad"] == 10
        assert d["evaluacion_distrito"]["estado"] == "bajo_minimo"
        assert d["recomendaciones"]["ajuste_ruta"]["qty_sugerida"] == 22  # 22 x 3.80 = 83.60 >= 80

        # 4) /api/cotizaciones PERMITE guardar AGUA10 x 5 (bajo mínimo solo muestra aviso, no bloquea)
        r_warn = client.post("/api/cotizaciones?vigencia_dias=7", json={
            "fecha": "2027-01-05", "es_cliente_nuevo": True, "prospecto_nombre": "Prospecto QA",
            "distrito": "Puente Piedra", "items": [{"producto": "AGUA10", "cantidad": 5}],
        })
        assert r_warn.status_code == 200 and r_warn.json().get("cotizacion_id")

        # 5) /api/cotizaciones ACEPTA prospecto nuevo con ICE3KG x 10 (incluye bono ICE15KG) en Puente Piedra
        r_ok = client.post("/api/cotizaciones?vigencia_dias=10", json={
            "fecha": "2027-01-05", "es_cliente_nuevo": True,
            "prospecto_nombre": "Restaurant El Marino", "prospecto_doc_tipo": "6",
            "prospecto_doc_num": "20609998881", "prospecto_telefono": "987111222",
            "prospecto_direccion": "Av. Puente Piedra 450",
            "distrito": "Puente Piedra", "es_recojo_planta": False,
            "items": [{"producto": "ICE3KG", "cantidad": 10}, {"producto": "AGUA10", "cantidad": 10}],
        })
        assert r_ok.status_code == 200
        cot_id = r_ok.json()["cotizacion_id"]

        # 6) Documento imprimible: SIN emoji 🎁, SIN recomendador interno, CON alto contraste @media print
        r_html = client.get(f"/comprobantes/cotizacion/{cot_id}")
        assert r_html.status_code == 200
        assert "Restaurant El Marino" in r_html.text
        assert "Puente Piedra" in r_html.text
        assert "BONIFICACIÓN COMERCIAL" in r_html.text
        assert "🎁" not in r_html.text
        assert "Asistente Comercial" not in r_html.text
        assert "Solo visible para ti" not in r_html.text
        assert ".doc-header" in r_html.text and "#000000" in r_html.text

        # UBL JSON válido con bonificación gratuita (Cód. 15 / 9996)
        r_ubl = client.get(f"/comprobantes/cotizacion/{cot_id}/ubl-json")
        assert r_ubl.status_code == 200
        ubl = r_ubl.json()
        assert ubl["cliente"]["nombre"] == "Restaurant El Marino"
        assert len(ubl["lineas_gratuitas_bonificacion"]) == 1
        assert ubl["lineas_gratuitas_bonificacion"][0]["tipo_afectacion_igv"] == "15"

        # 7) Endpoint público /api/public/catalogo.json incluye reglas_entrega completas y min_cantidad
        r_cat = client.get("/api/public/catalogo.json")
        assert r_cat.status_code == 200
        cat = r_cat.json()
        assert cat["reglas_entrega"]["recojo_sin_minimo"] is True
        assert cat["reglas_entrega"]["recojo_en_planta"]["etiqueta"] == "Recojo en planta (Ancón)"
        assert len(cat["reglas_entrega"]["distritos"]) == 7
        for d_item in cat["reglas_entrega"]["distritos"]:
            assert "envio_gratis" in d_item
            assert "coordinar_whatsapp" in d_item
            assert "equivalente_texto" in d_item
            assert set(("AGUA10", "BID20R", "BID20C", "ICE15KG", "ICE3KG")).issubset(d_item["equivalentes"].keys())
        p_agua = next(p for p in cat["productos"] if p["codigo"] == "AGUA10")
        assert p_agua["min_cantidad"] == 10

        # /ventas?page=1 responde correctamente con paginación
        r_ventas = client.get("/ventas?page=1")
        assert r_ventas.status_code == 200
        assert "Mostrando página" in r_ventas.text

        # Script JS incluye evaluarDistrito
        r_js = client.get("/productos/export/js")
        assert r_js.status_code == 200 and "evaluarDistrito" in r_js.text

        # 8) CRUD de zona de entrega desde /productos/zona-entrega
        assert client.post("/productos/zona-entrega", data={
            "distrito": "Zapallal", "zona": "Zona 3 (Intermedia)",
            "minimo_ruta": "80", "minimo_inmediato": "160", "recargo_movilidad": "10", "orden": "15",
        }, follow_redirects=False).status_code == 303
        with database.db_session(seeded_env) as conn:
            z = obtener_distrito_cfg(conn, "Zapallal")
            assert z is not None and z["minimo_ruta"] == 80.0 and z["recargo_movilidad"] == 10.0

        # 9) Eliminar cliente que tiene cotización previa preserva la cotización como prospecto (sin error FK)
        with database.db_session(seeded_env) as conn:
            cid_temp = guardar_cliente(conn, {"nombre": "Prospecto Con Cot", "doc_tipo": "1", "doc_num": "71112223", "zona": "Ancón"})
        r_ct = client.post("/api/cotizaciones?vigencia_dias=7", json={
            "fecha": "2027-01-06", "cliente_id": cid_temp,
            "items": [{"producto": "BID20R", "cantidad": 5}],
        })
        assert r_ct.status_code == 200
        ct_id = r_ct.json()["cotizacion_id"]
        with database.db_session(seeded_env) as conn:
            assert eliminar_cliente(conn, cid_temp) == "eliminado"
            q_pres = conn.execute("SELECT cliente_id, prospecto_nombre FROM cotizaciones WHERE id=?", (ct_id,)).fetchone()
            assert q_pres["cliente_id"] is None and q_pres["prospecto_nombre"] == "Prospecto Con Cot"


def test_security_hardening_production(seeded_env, monkeypatch):
    import app as erp_app
    import security

    security.reset_rate_limits()
    monkeypatch.setenv("ERP_ENV", "production")
    monkeypatch.setenv("ERP_CSRF_ENABLED", "1")
    monkeypatch.setenv("ERP_CATALOGO_TOKEN", "tok-secreto-test-12345")

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        # 1) Fail-closed en producción incluso si auth_requerida='0' en BD
        r_dash = client.get("/", follow_redirects=False)
        assert r_dash.status_code == 303 and "/login" in r_dash.headers["location"]

        # 2) Cabeceras de seguridad presentes y /login NO expone credenciales por defecto
        r_login_page = client.get("/login")
        assert r_login_page.status_code == 200
        assert "admin123" not in r_login_page.text
        assert "operador123" not in r_login_page.text
        assert r_login_page.headers["x-content-type-options"] == "nosniff"
        assert r_login_page.headers["x-frame-options"] == "DENY"
        assert "content-security-policy" in r_login_page.headers
        csrf = client.cookies.get(security.CSRF_COOKIE)
        assert csrf and len(csrf) >= 32

        # 3) /health minimalista
        r_health = client.get("/health")
        assert r_health.status_code == 200 and r_health.json() == {"status": "ok"}

        # 4) CSRF bloquea POST sin token
        r_no_csrf = client.post("/login", data={"usuario": "admin", "password": "wrong"})
        assert r_no_csrf.status_code == 403

        # 5) Login válido con CSRF + cookie Secure + HttpOnly + SameSite=lax
        r_ok = client.post(
            "/login",
            data={"usuario": "admin", "password": "admin123", "_csrf_token": csrf},
            follow_redirects=False,
        )
        assert r_ok.status_code == 303
        set_cookie_hdr = r_ok.headers.get("set-cookie", "").lower()
        assert "httponly" in set_cookie_hdr and "secure" in set_cookie_hdr and "samesite=lax" in set_cookie_hdr

        # 6) Rate limit /api/public/catalogo.json + token secreto X-Catalog-Token
        assert client.get("/api/public/catalogo.json").status_code == 403
        assert client.get("/api/public/catalogo.json", headers={"X-Catalog-Token": "malo"}).status_code == 403
        assert client.get("/api/public/catalogo.json", headers={"X-Catalog-Token": "tok-secreto-test-12345"}).status_code == 200

        # 7) Open Redirect bloqueado y maps_url javascript: rechazado
        r_cli_bad = client.post(
            "/clientes/guardar",
            data={
                "nombre": "Cliente XSS",
                "zona": "Ancón",
                "maps_url": "javascript:alert(1)",
                "next_url": "https://evil.example/phish",
                "_csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert r_cli_bad.status_code == 303
        assert "evil.example" not in r_cli_bad.headers["location"]
        assert "err=" in r_cli_bad.headers["location"]

        # 8) Logout por POST revoca session_version en BD (cookie vieja deja de servir)
        old_sess = client.cookies.get(security.SESSION_COOKIE)
        r_out = client.post("/logout", data={"_csrf_token": csrf}, follow_redirects=False)
        assert r_out.status_code == 303
        client.cookies.set(security.SESSION_COOKIE, old_sess)
        r_after = client.get("/", follow_redirects=False)
        assert r_after.status_code == 303 and "/login" in r_after.headers["location"]

        # 9) Rate limiting por intentos fallidos en /login
        security.reset_rate_limits()
        for _ in range(6):
            client.post("/login", data={"usuario": "admin", "password": "malapassword", "_csrf_token": csrf}, follow_redirects=False)
        r_blk = client.post("/login", data={"usuario": "admin", "password": "admin123", "_csrf_token": csrf}, follow_redirects=False)
        assert r_blk.status_code == 303 and "Demasiados+intentos" in r_blk.headers["location"]

        # 10) RBAC: OPERADOR no puede editar precios/productos ni ver facturas de proveedor
        security.reset_rate_limits()
        client.cookies.delete(security.SESSION_COOKIE)
        r_op = client.post("/login", data={"usuario": "operador", "password": "operador123", "_csrf_token": csrf}, follow_redirects=False)
        assert r_op.status_code == 303 and r_op.headers["location"] == "/"
        r_prod = client.post(
            "/productos/guardar",
            data={"codigo": "HACK", "nombre": "Hack", "litros": "1", "_csrf_token": csrf},
            follow_redirects=False,
        )
        assert r_prod.status_code == 403

        # 11) Upload > 10 MB en promo rechazado con 413
        big_bytes = b"%PDF-1.4\n" + b"A" * (10 * 1024 * 1024 + 10)
        client.cookies.delete(security.SESSION_COOKIE)
        r_big = client.post("/login", data={"usuario": "admin", "password": "admin123", "_csrf_token": csrf}, follow_redirects=False)
        assert r_big.status_code == 303 and r_big.headers["location"] == "/"
        r_up = client.post(
            "/crm-whatsapp/promo",
            data={"titulo": "Grande", "_csrf_token": csrf},
            files={"archivo": ("grande.pdf", big_bytes, "application/pdf")},
        )
        assert r_up.status_code == 413


def test_tarifario_35_tramos_estrategia_minorista_mayorista(seeded_env):
    import app as erp_app
    from services import tarifa_detalle

    esperados = [
        # AGUA10 (8: 1 minorista + 7 mayoristas)
        ("AGUA10", 1, 5.50, 0, ""), ("AGUA10", 9, 5.50, 0, ""),
        ("AGUA10", 10, 4.00, 0, ""), ("AGUA10", 14, 4.00, 0, ""),
        ("AGUA10", 15, 3.90, 1, "AGUA10"), ("AGUA10", 19, 3.90, 1, "AGUA10"),
        ("AGUA10", 20, 3.80, 1, "AGUA10"), ("AGUA10", 39, 3.80, 1, "AGUA10"),
        ("AGUA10", 40, 3.80, 3, "AGUA10"), ("AGUA10", 59, 3.80, 3, "AGUA10"),
        ("AGUA10", 60, 3.80, 5, "AGUA10"), ("AGUA10", 99, 3.80, 5, "AGUA10"),
        ("AGUA10", 100, 3.80, 9, "AGUA10"), ("AGUA10", 199, 3.80, 9, "AGUA10"),
        ("AGUA10", 200, 3.80, 18, "AGUA10"), ("AGUA10", 500, 3.80, 18, "AGUA10"),
        # BID20C (4: 1 minorista + 3 mayoristas)
        ("BID20C", 1, 25.00, 0, ""), ("BID20C", 4, 25.00, 0, ""),
        ("BID20C", 5, 22.00, 0, ""), ("BID20C", 9, 22.00, 0, ""),
        ("BID20C", 10, 20.00, 1, "AGUA10"), ("BID20C", 19, 20.00, 1, "AGUA10"),
        ("BID20C", 20, 19.50, 2, "AGUA10"),
        # BID20R (6: 1 minorista + 5 mayoristas)
        ("BID20R", 1, 11.00, 0, ""), ("BID20R", 4, 11.00, 0, ""),
        ("BID20R", 5, 7.00, 0, ""), ("BID20R", 11, 7.00, 0, ""),
        ("BID20R", 12, 6.50, 0, ""), ("BID20R", 15, 6.50, 0, ""),
        ("BID20R", 16, 6.20, 0, ""), ("BID20R", 19, 6.20, 0, ""),
        ("BID20R", 20, 6.00, 1, "AGUA10"), ("BID20R", 39, 6.00, 1, "AGUA10"),
        ("BID20R", 40, 6.00, 2, "AGUA10"),
        # ICE15KG (4: 1 minorista + 3 mayoristas, tope 50 unid.)
        ("ICE15KG", 1, 3.50, 0, ""), ("ICE15KG", 9, 3.50, 0, ""),
        ("ICE15KG", 10, 2.50, 0, ""), ("ICE15KG", 24, 2.50, 0, ""),
        ("ICE15KG", 25, 2.00, 0, ""), ("ICE15KG", 49, 2.00, 0, ""),
        ("ICE15KG", 50, 2.00, 1, "ICE15KG"), ("ICE15KG", 60, 2.00, 1, "ICE15KG"),
        # ICE3KG (4: 1 minorista + 3 mayoristas, tope 25 unid.)
        ("ICE3KG", 1, 6.50, 0, ""), ("ICE3KG", 4, 6.50, 0, ""),
        ("ICE3KG", 5, 5.00, 0, ""), ("ICE3KG", 14, 5.00, 0, ""),
        ("ICE3KG", 15, 4.00, 0, ""), ("ICE3KG", 24, 4.00, 0, ""),
        ("ICE3KG", 25, 4.00, 1, "ICE3KG"), ("ICE3KG", 35, 4.00, 1, "ICE3KG"),
    ]
    with database.db_session(seeded_env) as conn:
        for cod, qty, precio_esp, bono_u, bono_p in esperados:
            det = tarifa_detalle(conn, cod, qty)
            precio_real, bu_real, bp_real = det["precio"], det["bono_unidades"], det["bono_producto"]
            assert precio_real == pytest.approx(precio_esp), f"{cod} x{qty}: {precio_real} != {precio_esp}"
            assert bu_real == bono_u, f"{cod} x{qty} bono: {bu_real} != {bono_u}"
            assert bp_real == bono_p, f"{cod} x{qty} bono prod: {bp_real} != {bono_p}"
        #Exacto sin "o más" ni infinito en el tope
        assert tarifa_detalle(conn, "ICE15KG", 50)["tramo"] == "50 unid."
        assert tarifa_detalle(conn, "ICE3KG", 25)["tramo"] == "25 unid."
        # Exactamente 26 filas bicanal (5 minoristas + 21 mayoristas) y 7 distritos simplificados
        total_bicanal = conn.execute(
            "SELECT COUNT(*) FROM tarifas WHERE producto IN ('AGUA10','BID20C','BID20R','ICE15KG','ICE3KG')"
        ).fetchone()[0]
        assert total_bicanal == 26
        zonas_dist = {r[0]: (r[1], r[2], r[3]) for r in conn.execute("SELECT distrito, minimo_ruta, minimo_inmediato, recargo_movilidad FROM zonas_entrega")}
        assert len(zonas_dist) == 7
        for eliminado in ("Comas", "Los Olivos", "Carabayllo", "San Martín de Porres", "Ventanilla"):
            assert eliminado not in zonas_dist
        for d, mr, mi, rec in [
            ("Ancón", 30, 50, 5), ("Villas de Ancón", 30, 50, 5), ("Miramar", 30, 50, 5),
            ("Santa Rosa", 40, 70, 7), ("Arboleda", 40, 70, 7),
            ("Puente Piedra", 80, 150, 12),
            ("Otros distritos (Consultar)", 0, 0, 0),
        ]:
            assert zonas_dist[d] == (mr, mi, rec), f"Zona {d}: {zonas_dist.get(d)}"

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        r = client.get("/api/public/catalogo.json")
        assert r.status_code == 200
        assert "General" not in r.json()["zonas_reparto"]
        assert len(r.json()["zonas_reparto"]) == 7
        por_cod = {p["codigo"]: p for p in r.json()["productos"]}
        for cod, pb, pd in [
            ("AGUA10", 5.5, 3.8),
            ("BID20C", 25.0, 19.5),
            ("BID20R", 11.0, 6.0),
            ("ICE15KG", 3.5, 2.0),
            ("ICE3KG", 6.5, 4.0),
        ]:
            assert por_cod[cod]["min_cantidad"] == 1
            assert por_cod[cod]["precio_base"] == pytest.approx(pb)
            assert por_cod[cod]["precio_desde"] == pytest.approx(pd)
        # Stock web inicial: AGUA10 y BID20R sin stock; ICE15KG, ICE3KG y BID20C en stock
        assert por_cod["AGUA10"]["disponible"] is False
        assert por_cod["BID20R"]["disponible"] is False
        assert por_cod["ICE15KG"]["disponible"] is True
        assert por_cod["ICE3KG"]["disponible"] is True
        assert por_cod["BID20C"]["disponible"] is True


def test_modulo_cotizaciones_y_conversion_a_venta(seeded_env):
    import app as erp_app

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        # 1) Vista independiente /cotizaciones carga correctamente
        r_page = client.get("/cotizaciones")
        assert r_page.status_code == 200
        assert "Cotizaciones Comerciales" in r_page.text

        # 2) Crear cotización para prospecto nuevo con hielo (sin lote obligatorio)
        r_cot = client.post("/api/cotizaciones?vigencia_dias=7", json={
            "fecha": "2026-12-22",
            "es_cliente_nuevo": True,
            "prospecto_nombre": "Bodega La Playa",
            "prospecto_doc_tipo": "1",
            "prospecto_doc_num": "74445556",
            "prospecto_telefono": "988777666",
            "distrito": "Ancón",
            "items": [{"producto": "ICE15KG", "cantidad": 10}, {"producto": "ICE3KG", "cantidad": 4}],
        })
        assert r_cot.status_code == 200
        cot_id = r_cot.json()["cotizacion_id"]
        cot_cod = r_cot.json()["codigo"]
        assert r_cot.json()["total"] == pytest.approx(10 * 2.50 + 4 * 6.50)

        # 2b) Renderizar /cotizaciones y /comprobantes con cotizaciones reales (regresión q.items -> TypeError)
        r_list = client.get("/cotizaciones")
        assert r_list.status_code == 200
        assert cot_cod in r_list.text
        assert "2 ítem(s)" in r_list.text
        assert "✅ A Venta" in r_list.text

        r_pend = client.get("/cotizaciones?estado_filtro=PENDIENTE")
        assert r_pend.status_code == 200
        assert cot_cod in r_pend.text

        r_comp = client.get("/comprobantes")
        assert r_comp.status_code == 200
        assert cot_cod in r_comp.text

        # 2c) Registro legacy con estado='EMITIDA' se normaliza como PENDIENTE
        with database.db_session(seeded_env) as conn:
            conn.execute("UPDATE cotizaciones SET estado='EMITIDA' WHERE id=?", (cot_id,))
        r_leg = client.get("/cotizaciones?estado_filtro=PENDIENTE")
        assert r_leg.status_code == 200
        assert cot_cod in r_leg.text
        assert "✅ A Venta" in r_leg.text

        # 3) Convertir cotización a venta (crea cliente y marca CONVERTIDA)
        r_conv = client.post(
            f"/cotizaciones/{cot_id}/convertir-venta",
            data={"tipo_doc": "03", "medio_pago": "YAPE_PLIN", "fecha_venta": "2026-12-22"},
            follow_redirects=False,
        )
        assert r_conv.status_code == 303 and "convertida+en+venta" in r_conv.headers["location"]
        with database.db_session(seeded_env) as conn:
            q = conn.execute("SELECT estado, cliente_id, venta_id FROM cotizaciones WHERE id=?", (cot_id,)).fetchone()
            assert q["estado"] == "CONVERTIDA"
            assert q["cliente_id"] is not None and q["venta_id"] is not None

        r_conv_list = client.get("/cotizaciones?estado_filtro=CONVERTIDA")
        assert r_conv_list.status_code == 200
        assert cot_cod in r_conv_list.text
        assert "Convertida" in r_conv_list.text

        # 4) Segunda conversión es rechazada
        r_dup = client.post(
            f"/cotizaciones/{cot_id}/convertir-venta",
            data={"tipo_doc": "03", "medio_pago": "EFECTIVO"},
            follow_redirects=False,
        )
        assert r_dup.status_code == 303 and "err=" in r_dup.headers["location"]

        # 5) Otro prospecto con mismo DNI reutiliza cliente existente (sin duplicar)
        with database.db_session(seeded_env) as conn:
            cli_count_antes = conn.execute("SELECT COUNT(*) FROM clientes WHERE doc_num='74445556'").fetchone()[0]
        r_cot2 = client.post("/api/cotizaciones?vigencia_dias=7", json={
            "fecha": "2026-12-23",
            "es_cliente_nuevo": True,
            "prospecto_nombre": "Bodega La Playa",
            "prospecto_doc_tipo": "1",
            "prospecto_doc_num": "74445556",
            "distrito": "Ancón",
            "items": [{"producto": "ICE15KG", "cantidad": 5}],
        })
        assert r_cot2.status_code == 200
        cot_id2 = r_cot2.json()["cotizacion_id"]
        assert client.post(
            f"/cotizaciones/{cot_id2}/convertir-venta",
            data={"tipo_doc": "03", "medio_pago": "EFECTIVO", "fecha_venta": "2026-12-23"},
            follow_redirects=False,
        ).status_code == 303
        with database.db_session(seeded_env) as conn:
            cli_count_desp = conn.execute("SELECT COUNT(*) FROM clientes WHERE doc_num='74445556'").fetchone()[0]
            assert cli_count_desp == cli_count_antes == 1


def test_publicar_web_boton_rbac_y_dispatch(seeded_env, monkeypatch):
    import app as erp_app
    import routers.productos as r_prod
    import security

    security.reset_rate_limits()
    captured = {}

    def fake_dispatch(repo, token):
        captured["repo"] = repo
        captured["token"] = token
        return True, "HTTP 204"

    monkeypatch.setattr(r_prod, "_disparar_sync_web_github", fake_dispatch)
    monkeypatch.setenv("ERP_GITHUB_DISPATCH_TOKEN", "ghp_test_token_123")
    monkeypatch.setenv("ERP_GITHUB_WEB_REPO", "PieroRL26/web-planta-de-agua")

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '1')")

        # VENTAS no puede publicar tarifario (403)
        assert client.post("/login", data={"usuario": "ventas", "password": "ventas123"}, follow_redirects=False).status_code == 303
        assert client.post("/productos/publicar-web", follow_redirects=False).status_code == 403

        # ADMIN sí puede publicar tarifario
        client.cookies.delete(security.SESSION_COOKIE)
        assert client.post("/login", data={"usuario": "admin", "password": "admin123"}, follow_redirects=False).status_code == 303
        r_pub = client.post("/productos/publicar-web", follow_redirects=False)
        assert r_pub.status_code == 303 and "enviados+a+la+Web" in r_pub.headers["location"]
        assert captured == {"repo": "PieroRL26/web-planta-de-agua", "token": "ghp_test_token_123"}
        with database.db_session(seeded_env) as conn:
            ev = conn.execute("SELECT accion FROM audit_log WHERE accion='PUBLICAR_WEB'").fetchone()
            assert ev is not None


def test_toggle_stock_web_rbac_y_autosync(seeded_env, monkeypatch):
    import app as erp_app
    import routers.productos as rp
    import security

    dispatches = []
    monkeypatch.setattr(rp, "_disparar_sync_web_github", lambda repo, tok: (dispatches.append((repo, tok)) or (True, "HTTP 204")))
    monkeypatch.setenv("ERP_GITHUB_DISPATCH_TOKEN", "ghp_stock_test")
    monkeypatch.setenv("ERP_GITHUB_WEB_REPO", "PieroRL26/web-planta-de-agua")

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '1')")

        # VENTAS no puede cambiar stock web (403)
        assert client.post("/login", data={"usuario": "ventas", "password": "ventas123"}, follow_redirects=False).status_code == 303
        assert client.post("/productos/AGUA10/toggle-stock-web", follow_redirects=False).status_code == 403

        # ADMIN alterna AGUA10: 0 -> 1 -> 0 y dispara auto-sync
        client.cookies.delete(security.SESSION_COOKIE)
        assert client.post("/login", data={"usuario": "admin", "password": "admin123"}, follow_redirects=False).status_code == 303
        r1 = client.post("/productos/AGUA10/toggle-stock-web", follow_redirects=False)
        assert r1.status_code == 303 and "EN+STOCK" in r1.headers["location"]
        assert client.get("/api/public/catalogo.json").json()["productos"][0]["disponible"] is True
        r2 = client.post("/productos/AGUA10/toggle-stock-web", follow_redirects=False)
        assert r2.status_code == 303 and "SIN+STOCK" in r2.headers["location"]
        assert client.get("/api/public/catalogo.json").json()["productos"][0]["disponible"] is False
        assert len(dispatches) == 2


def test_integridad_crud_ventas_cotizaciones_compras_y_flujo_caja(seeded_env):
    import app as erp_app
    import security
    from services import (
        crear_cotizacion,
        crear_prestamo,
        guardar_cliente,
        registrar_pago_personal,
        ventas_listado,
    )

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        # 1) Cotización -> Venta -> Edición (preserva venta_id, envases y lote agotado) -> Anulación (revierte cotización)
        with database.db_session(seeded_env) as conn:
            cli_id = guardar_cliente(conn, {"nombre": "Cliente Flujo CRUD", "doc_tipo": "1", "doc_num": "71112223", "zona": "Ancón"})
            # Crear un lote de prueba pequeño y liberarlo para agotar stock al vender
            lote_id = conn.execute(
                "INSERT INTO lotes(codigo,fecha,hora_inicio,hora_fin,horas,turno,operador,registro_sanitario,"
                "fecha_vencimiento,agua_cruda_l,permeado_l,rechazo_l,litros_envasados,estado) "
                "VALUES ('LOTE-TEST-ZERO','2026-12-22','08:00','09:00',1.0,'M','Op','DIG','2027-06-22',100,60,40,60,'LIBERADO')"
            ).lastrowid
            ll_id = conn.execute(
                "INSERT INTO lote_lineas(lote_id,producto,cantidad,merma,vendido,costo_unit) VALUES (?,'AGUA10',2,0,0,1.0)",
                (lote_id,),
            ).lastrowid
            cot_id = crear_cotizacion(conn, VentaIn(
                fecha="2026-12-22", cliente_id=cli_id, distrito="Ancón",
                items=[VentaItemIn(producto="AGUA10", cantidad=2, lote_linea_id=ll_id)],
            ))

        r_conv = client.post(
            f"/cotizaciones/{cot_id}/convertir-venta",
            data={"tipo_doc": "03", "medio_pago": "CREDITO", "monto_pagado": "0", "fecha_venta": "2026-12-22"},
            follow_redirects=False,
        )
        assert r_conv.status_code == 303 and "convertida+en+venta" in r_conv.headers["location"]

        with database.db_session(seeded_env) as conn:
            q1 = conn.execute("SELECT estado, venta_id FROM cotizaciones WHERE id=?", (cot_id,)).fetchone()
            assert q1["estado"] == "CONVERTIDA" and q1["venta_id"] is not None
            vid = q1["venta_id"]
            # Forzar que esta venta apunte al lote exacto y tenga envases prestados
            conn.execute("UPDATE venta_items SET lote_linea_id=? WHERE venta_id=?", (ll_id, vid))
            conn.execute("UPDATE lote_lineas SET vendido=2 WHERE id=?", (ll_id,))
            conn.execute("DELETE FROM envases_mov WHERE venta_id=?", (vid,))
            conn.execute(
                "INSERT INTO envases_mov(cliente_id,fecha,envase,tipo,cantidad,venta_id,observaciones) VALUES (?,?,?,?,?,?,?)",
                (cli_id, "2026-12-22", "BIDON20", "PRESTAMO", 3, vid, "Test"),
            )
            vl = next(x for x in ventas_listado(conn) if x["id"] == vid)
            assert vl["bidones_prestados"] == 3

        # Editar venta conservando lote agotado, envases y vínculo con cotización
        r_edit = client.put(f"/api/ventas/{vid}", json={
            "fecha": "2026-12-22", "tipo_doc": "03", "cliente_id": cli_id, "medio_pago": "CREDITO",
            "monto_pagado": 0, "bidones_prestados": 3,
            "items": [{"producto": "AGUA10", "cantidad": 2, "lote_linea_id": ll_id}],
        })
        assert r_edit.status_code == 200
        vid2 = r_edit.json()["venta_id"]
        with database.db_session(seeded_env) as conn:
            q2 = conn.execute("SELECT estado, venta_id FROM cotizaciones WHERE id=?", (cot_id,)).fetchone()
            assert q2["estado"] == "CONVERTIDA" and q2["venta_id"] == vid2
            vl2 = next(x for x in ventas_listado(conn) if x["id"] == vid2)
            assert vl2["bidones_prestados"] == 3

        # Cobrar desde /flujo-caja redirige a /flujo-caja
        r_fc = client.get("/flujo-caja")
        assert r_fc.status_code == 200 and "Cliente Flujo CRUD" in r_fc.text
        r_cob = client.post(
            f"/ventas/{vid2}/cobro",
            data={"fecha": "2026-12-22", "monto": "11.00", "medio": "YAPE_PLIN", "next_url": "/flujo-caja"},
            follow_redirects=False,
        )
        assert r_cob.status_code == 303 and r_cob.headers["location"].startswith("/flujo-caja?")

        # Anular venta revierte cotización a PENDIENTE (venta_id=None) y restaura stock del lote
        r_anu = client.post(f"/ventas/{vid2}/anular", follow_redirects=False)
        assert r_anu.status_code == 303
        with database.db_session(seeded_env) as conn:
            q3 = conn.execute("SELECT estado, venta_id FROM cotizaciones WHERE id=?", (cot_id,)).fetchone()
            assert q3["estado"] == "PENDIENTE" and q3["venta_id"] is None
            vend_ll = conn.execute("SELECT vendido FROM lote_lineas WHERE id=?", (ll_id,)).fetchone()[0]
            assert vend_ll == 0

        # 2) Planilla -> editar compra vinculada (conserva vínculo) -> eliminar compra (borra planilla huérfana)
        with database.db_session(seeded_env) as conn:
            pla_id = registrar_pago_personal(conn, {
                "fecha_pago": "2026-12-15", "periodo": "2026-12", "empleado": "Maria Planilla",
                "cargo": "Asistente", "monto_base": 1200, "bonificacion": 0, "descuento": 0,
                "centro_costo": "PLANTA_COGS",
            })
            cid_pla = conn.execute("SELECT compra_id FROM planilla_pagos WHERE id=?", (pla_id,)).fetchone()[0]

        r_ec = client.post(f"/compras/{cid_pla}/editar", data={
            "fecha": "2026-12-15", "tipo_doc": "PLA", "serie": "PLAME", "numero": "202612",
            "prov_doc_tipo": "1", "prov_doc_num": "-", "prov_nombre": "Maria Planilla",
            "categoria": "COGS - Mano de obra directa (planilla operarios)",
            "descripcion": "Sueldo editado", "moneda": "PEN", "total": "1300",
            "medio_pago": "TRANSFERENCIA", "nro_operacion": "PLA-2026-12", "cumple_requisitos": "on",
        }, follow_redirects=False)
        assert r_ec.status_code == 303
        with database.db_session(seeded_env) as conn:
            cid_new = conn.execute("SELECT compra_id FROM planilla_pagos WHERE id=?", (pla_id,)).fetchone()[0]
            assert cid_new is not None and cid_new != cid_pla

        r_dc = client.post(f"/compras/{cid_new}/eliminar", follow_redirects=False)
        assert r_dc.status_code == 303
        with database.db_session(seeded_env) as conn:
            assert conn.execute("SELECT COUNT(*) FROM planilla_pagos WHERE id=?", (pla_id,)).fetchone()[0] == 0

        # 3) Aporte de capital: crear y eliminar
        r_cap = client.post("/capital/nuevo", data={
            "fecha": "2026-12-22", "concepto": "Aporte Extra Prueba", "monto": "500", "medio": "TRANSFERENCIA",
        }, follow_redirects=False)
        assert r_cap.status_code == 303
        with database.db_session(seeded_env) as conn:
            cap_id = conn.execute("SELECT id FROM capital WHERE concepto='Aporte Extra Prueba'").fetchone()[0]
        r_cap_del = client.post(f"/capital/{cap_id}/eliminar", follow_redirects=False)
        assert r_cap_del.status_code == 303
        with database.db_session(seeded_env) as conn:
            assert conn.execute("SELECT COUNT(*) FROM capital WHERE id=?", (cap_id,)).fetchone()[0] == 0

        # 4) Cuota de préstamo: pagar y revertir
        with database.db_session(seeded_env) as conn:
            pid = crear_prestamo(conn, {
                "nombre": "Credito Micro", "tipo": "BANCARIO", "entidad": "BCP",
                "fecha_desembolso": "2026-12-01", "monto": 1000, "tasa_anual": 0, "plazo_meses": 1,
            })
            cuota_id = conn.execute("SELECT id FROM prestamo_cuotas WHERE prestamo_id=?", (pid,)).fetchone()[0]
        assert client.post(f"/finanzas/prestamos/cuota/{cuota_id}/pagar",
                           data={"fecha_pago": "2026-12-22", "medio_pago": "TRANSFERENCIA"},
                           follow_redirects=False).status_code == 303
        with database.db_session(seeded_env) as conn:
            assert conn.execute("SELECT estado FROM prestamos WHERE id=?", (pid,)).fetchone()[0] == "CANCELADO"
        assert client.post(f"/finanzas/prestamos/cuota/{cuota_id}/revertir", follow_redirects=False).status_code == 303
        with database.db_session(seeded_env) as conn:
            assert conn.execute("SELECT estado FROM prestamo_cuotas WHERE id=?", (cuota_id,)).fetchone()[0] == "PENDIENTE"
            assert conn.execute("SELECT estado FROM prestamos WHERE id=?", (pid,)).fetchone()[0] == "ACTIVO"

        # 5) RBAC: VENTAS no puede acceder a /flujo-caja cuando auth_requerida=1
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '1')")
        security.reset_rate_limits()
        assert client.post("/login", data={"usuario": "ventas", "password": "ventas123"}, follow_redirects=False).status_code == 303
        assert client.get("/flujo-caja").status_code == 403


def test_modulo_hielo_independiente_y_login_version(seeded_env):
    import app as erp_app
    import security
    from models import APP_VERSION
    from services import estado_resultados_y_flujo, resumen_hielo

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        # 1) Login muestra la versión dinámica actual y NO 'ERP v2.0'
        r_login = client.get("/login")
        assert r_login.status_code == 200
        assert f"v{APP_VERSION}" in r_login.text
        assert "ERP v2.0" not in r_login.text

        # Baseline financiero de la empresa (debe permanecer 100% intacto)
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")
            hoy = date.today()
            periodo_str = f"{hoy.year:04d}-{hoy.month:02d}"
            base_ventas_n, base_ventas_tot = conn.execute(
                "SELECT COUNT(*), COALESCE(ROUND(SUM(total), 2), 0) FROM ventas"
            ).fetchone()
            base_compras_n, base_compras_tot = conn.execute(
                "SELECT COUNT(*), COALESCE(ROUND(SUM(total), 2), 0) FROM compras"
            ).fetchone()
            base_fin = estado_resultados_y_flujo(conn, hoy.year)

        # 2) Cotizador rápido de hielo según tarifario vigente
        r_cot15 = client.get("/api/hielo/cotizar?producto=ICE15KG&cantidad=25")
        assert r_cot15.status_code == 200
        assert r_cot15.json()["precio_unit"] == pytest.approx(2.00)

        r_cot3 = client.get("/api/hielo/cotizar?producto=ICE3KG&cantidad=15")
        assert r_cot3.status_code == 200
        assert r_cot3.json()["precio_unit"] == pytest.approx(4.00)

        # 3) Registrar ventas de hielo (ICE15KG pagada, ICE3KG a crédito)
        r_v1 = client.post("/hielo/ventas", data={
            "fecha": hoy.isoformat(), "producto": "ICE15KG", "cantidad": "50",
            "precio_unit": "2.00", "delivery_cobrado": "5.00", "cliente_nombre": "Bodega Polar",
            "distrito": "Ancón", "medio_pago": "YAPE_PLIN", "periodo": periodo_str,
        }, follow_redirects=False)
        assert r_v1.status_code == 303

        r_v2 = client.post("/hielo/ventas", data={
            "fecha": hoy.isoformat(), "producto": "ICE3KG", "cantidad": "15",
            "precio_unit": "4.00", "delivery_cobrado": "0", "cliente_nombre": "Restaurante Brisa",
            "distrito": "Santa Rosa", "medio_pago": "CREDITO", "pagado": "0", "periodo": periodo_str,
        }, follow_redirects=False)
        assert r_v2.status_code == 303

        with database.db_session(seeded_env) as conn:
            v2_id = conn.execute(
                "SELECT id FROM hielo_ventas WHERE cliente_nombre='Restaurante Brisa'"
            ).fetchone()[0]

        # Cobrar parcialmente la venta a crédito
        r_cob = client.post(f"/hielo/ventas/{v2_id}/cobrar", data={
            "monto": "20.00", "medio_pago": "EFECTIVO", "periodo": periodo_str,
        }, follow_redirects=False)
        assert r_cob.status_code == 303

        # 4) Registrar gastos de hielo
        r_g1 = client.post("/hielo/gastos", data={
            "fecha": hoy.isoformat(), "categoria": "Compra de Hielo",
            "descripcion": "Compra bolsas fábrica", "monto": "55.00",
            "proveedor": "Fábrica Norte", "medio_pago": "EFECTIVO", "periodo": periodo_str,
        }, follow_redirects=False)
        assert r_g1.status_code == 303

        r_g2 = client.post("/hielo/gastos", data={
            "fecha": hoy.isoformat(), "categoria": "Transporte / Movilidad",
            "descripcion": "Combustible reparto", "monto": "10.00",
            "medio_pago": "EFECTIVO", "periodo": periodo_str,
        }, follow_redirects=False)
        assert r_g2.status_code == 303

        # 5) Verificar vista /hielo y cálculo de flujo de caja independiente
        r_page = client.get(f"/hielo?periodo={periodo_str}")
        assert r_page.status_code == 200
        assert "🧾 Ventas" in r_page.text
        assert "Bodega Polar" in r_page.text
        assert "Compra bolsas fábrica" in client.get("/compras").text

        with database.db_session(seeded_env) as conn:
            res = resumen_hielo(conn, periodo_str)
            assert res["ventas_total"] == pytest.approx(165.00)     # (50*2+5) + (15*4)
            assert res["cobrado_total"] == pytest.approx(125.00)    # 105 + 20
            assert res["por_cobrar"] == pytest.approx(40.00)
            assert res["gastos_total"] == pytest.approx(65.00)      # 55 + 10
            assert res["flujo_neto"] == pytest.approx(60.00)        # 125 - 65
            assert res["por_producto"]["ICE15KG"]["unidades"] == 50
            assert res["por_producto"]["ICE15KG"]["bonificacion"] == 1
            assert res["por_producto"]["ICE3KG"]["unidades"] == 15

            # 6) Aislamiento TOTAL: finanzas de la empresa 100% intactas
            post_ventas_n, post_ventas_tot = conn.execute(
                "SELECT COUNT(*), COALESCE(ROUND(SUM(total), 2), 0) FROM ventas"
            ).fetchone()
            post_compras_n, post_compras_tot = conn.execute(
                "SELECT COUNT(*), COALESCE(ROUND(SUM(total), 2), 0) FROM compras"
            ).fetchone()
            post_fin = estado_resultados_y_flujo(conn, hoy.year)
            assert (post_ventas_n, post_ventas_tot) == (base_ventas_n, base_ventas_tot)
            assert (post_compras_n, post_compras_tot) == (base_compras_n, base_compras_tot)
            assert post_fin == base_fin

            gid_del = conn.execute("SELECT id FROM hielo_gastos WHERE descripcion='Combustible reparto'").fetchone()[0]

        # 7) Eliminar venta y gasto de hielo
        assert client.post(f"/hielo/gastos/{gid_del}/eliminar", data={"periodo": periodo_str}, follow_redirects=False).status_code == 303
        assert client.post(f"/hielo/ventas/{v2_id}/eliminar", data={"periodo": periodo_str}, follow_redirects=False).status_code == 303
        with database.db_session(seeded_env) as conn:
            res2 = resumen_hielo(conn, periodo_str)
            assert res2["gastos_total"] == pytest.approx(55.00)
            assert res2["ventas_total"] == pytest.approx(105.00)

        # 8) RBAC: OPERADOR -> 403, VENTAS -> 200
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '1')")
        security.reset_rate_limits()
        assert client.post("/login", data={"usuario": "operador", "password": "operador123"}, follow_redirects=False).status_code == 303
        assert client.get("/hielo").status_code == 403
        assert client.post("/logout", follow_redirects=False).status_code == 303
        security.reset_rate_limits()
        assert client.post("/login", data={"usuario": "ventas", "password": "ventas123"}, follow_redirects=False).status_code == 303
        assert client.get("/hielo").status_code == 200


def test_hielo_kardex_edicion_y_empresa_web_sync(seeded_env, monkeypatch):
    import app as erp_app
    import security
    from models import CATEGORIAS_GASTO_HIELO
    from routers import productos as prod_router
    from services import estado_resultados_y_flujo, resumen_hielo, stock_hielo_actual

    assert CATEGORIAS_GASTO_HIELO[-1] == "Otros"
    assert len(CATEGORIAS_GASTO_HIELO) >= 8

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")
            cfg0 = database.get_config(conn)
            assert cfg0["ruc"] == "20617024960"
            assert cfg0["telefono"] == "981190707"
            hoy = date.today()
            per = f"{hoy.year:04d}-{hoy.month:02d}"
            base_v = conn.execute("SELECT COUNT(*), COALESCE(ROUND(SUM(total),2),0) FROM ventas").fetchone()
            base_c = conn.execute("SELECT COUNT(*), COALESCE(ROUND(SUM(total),2),0) FROM compras").fetchone()
            base_m = conn.execute("SELECT COUNT(*) FROM movimientos_inv").fetchone()[0]
            base_fin = estado_resultados_y_flujo(conn, hoy.year)

        # 1) Registrar producción/stock en Kardex independiente
        assert client.post("/hielo/stock", data={
            "fecha": hoy.isoformat(), "producto": "ICE15KG", "tipo": "PRODUCCION",
            "cantidad": "100", "notas": "Tanda A", "periodo": per,
        }, follow_redirects=False).status_code == 303
        assert client.post("/hielo/stock", data={
            "fecha": hoy.isoformat(), "producto": "ICE3KG", "tipo": "PRODUCCION",
            "cantidad": "40", "notas": "Tanda B", "periodo": per,
        }, follow_redirects=False).status_code == 303
        with database.db_session(seeded_env) as conn:
            st0 = stock_hielo_actual(conn)
            assert st0["ICE15KG"]["stock_actual"] == 100
            assert st0["ICE3KG"]["stock_actual"] == 40
            mov_manual_id = conn.execute("SELECT id FROM hielo_stock_mov WHERE notas='Tanda B'").fetchone()[0]

        # 2) Venta con DNI + Maps (incluyendo intento XSS javascript: que debe bloquearse)
        assert client.post("/hielo/ventas", data={
            "fecha": hoy.isoformat(), "producto": "ICE15KG", "cantidad": "20", "bonificacion": "1",
            "precio_unit": "2.00", "delivery_cobrado": "5.00", "cliente_nombre": "Bodega Sol",
            "dni": "71234567", "ubicacion_maps": "https://maps.google.com/?q=-11.77,-77.17",
            "distrito": "Ancón", "medio_pago": "YAPE_PLIN", "periodo": per,
        }, follow_redirects=False).status_code == 303
        assert client.post("/hielo/ventas", data={
            "fecha": hoy.isoformat(), "producto": "ICE3KG", "cantidad": "2", "bonificacion": "0",
            "precio_unit": "6.50", "delivery_cobrado": "0", "cliente_nombre": "Test XSS",
            "ubicacion_maps": "javascript:alert(1)", "distrito": "Ancón",
            "medio_pago": "EFECTIVO", "periodo": per,
        }, follow_redirects=False).status_code == 303

        with database.db_session(seeded_env) as conn:
            st1 = stock_hielo_actual(conn)
            assert st1["ICE15KG"]["stock_actual"] == 79  # 100 - (20 + 1 bono)
            assert st1["ICE3KG"]["stock_actual"] == 38
            v_sol = conn.execute("SELECT id, dni, ubicacion_maps FROM hielo_ventas WHERE cliente_nombre='Bodega Sol'").fetchone()
            v_xss = conn.execute("SELECT id, ubicacion_maps FROM hielo_ventas WHERE cliente_nombre='Test XSS'").fetchone()
            assert v_sol["dni"] == "71234567"
            assert v_sol["ubicacion_maps"].startswith("https://maps.google.com/")
            assert v_xss["ubicacion_maps"] == ""
            mov_venta_id = conn.execute("SELECT id FROM hielo_stock_mov WHERE venta_id=?", (v_sol["id"],)).fetchone()[0]

        r_h = client.get(f"/hielo?periodo={per}")
        assert r_h.status_code == 200
        assert "71234567" in r_h.text
        assert "https://maps.google.com/?q=-11.77,-77.17" in r_h.text
        assert "javascript:alert(1)" not in r_h.text

        # 3) No permitir editar/eliminar movimiento de Kardex vinculado a una venta
        r_blk_e = client.post(f"/hielo/stock/{mov_venta_id}/editar", data={
            "fecha": hoy.isoformat(), "producto": "ICE15KG", "tipo": "PRODUCCION", "cantidad": "5", "periodo": per,
        }, follow_redirects=False)
        assert r_blk_e.status_code == 303 and "err=" in r_blk_e.headers["location"]
        r_blk_d = client.post(f"/hielo/stock/{mov_venta_id}/eliminar", data={"periodo": per}, follow_redirects=False)
        assert r_blk_d.status_code == 303 and "err=" in r_blk_d.headers["location"]

        # 4) Editar venta y verificar recálculo de caja + Kardex
        assert client.post(f"/hielo/ventas/{v_sol['id']}/editar", data={
            "fecha": hoy.isoformat(), "producto": "ICE15KG", "cantidad": "10", "bonificacion": "0",
            "precio_unit": "2.50", "delivery_cobrado": "0", "cliente_nombre": "Bodega Sol Edit",
            "dni": "71234567", "telefono": "981190707", "distrito": "Ancón",
            "ubicacion_maps": "https://maps.google.com/?q=-11.77,-77.17",
            "medio_pago": "EFECTIVO", "pagado": "25.00", "periodo": per,
        }, follow_redirects=False).status_code == 303

        # 5) Registrar y editar gasto con categoría "Otros"
        assert client.post("/hielo/gastos", data={
            "fecha": hoy.isoformat(), "categoria": "Publicidad y Marketing",
            "descripcion": "Volantes hielo", "monto": "20.00", "medio_pago": "EFECTIVO", "periodo": per,
        }, follow_redirects=False).status_code == 303
        with database.db_session(seeded_env) as conn:
            gid = conn.execute("SELECT id FROM hielo_gastos WHERE descripcion='Volantes hielo'").fetchone()[0]
        assert client.post(f"/hielo/gastos/{gid}/editar", data={
            "fecha": hoy.isoformat(), "categoria": "Otros",
            "descripcion": "Gasto diverso editado", "monto": "15.00", "medio_pago": "YAPE_PLIN", "periodo": per,
        }, follow_redirects=False).status_code == 303

        # 6) Editar y eliminar movimiento manual de Kardex
        assert client.post(f"/hielo/stock/{mov_manual_id}/editar", data={
            "fecha": hoy.isoformat(), "producto": "ICE3KG", "tipo": "PRODUCCION",
            "cantidad": "50", "notas": "Tanda B edit", "periodo": per,
        }, follow_redirects=False).status_code == 303
        with database.db_session(seeded_env) as conn:
            res = resumen_hielo(conn, per)
            assert res["stock"]["ICE15KG"]["stock_actual"] == 90   # 100 - 10
            assert res["stock"]["ICE3KG"]["stock_actual"] == 48    # 50 - 2
            assert res["cobrado_total"] == pytest.approx(38.00)    # 25 + 13
            assert res["gastos_total"] == pytest.approx(15.00)
            assert res["flujo_neto"] == pytest.approx(23.00)
            assert any(c["categoria"] == "Otros" for c in res["gastos_por_categoria"])

        assert client.post(f"/hielo/stock/{mov_manual_id}/eliminar", data={"periodo": per}, follow_redirects=False).status_code == 303
        assert client.post(f"/hielo/ventas/{v_sol['id']}/eliminar", data={"periodo": per}, follow_redirects=False).status_code == 303

        with database.db_session(seeded_env) as conn:
            st_end = stock_hielo_actual(conn)
            assert st_end["ICE15KG"]["stock_actual"] == 100
            assert st_end["ICE3KG"]["stock_actual"] == -2
            # Aislamiento financiero empresa intacto + movimientos de planta sin tocar (hielo registra consumo empaque unificado v8.0)
            assert conn.execute("SELECT COUNT(*), COALESCE(ROUND(SUM(total),2),0) FROM ventas").fetchone() == base_v
            assert conn.execute("SELECT COUNT(*), COALESCE(ROUND(SUM(total),2),0) FROM compras").fetchone() == base_c
            assert conn.execute("SELECT COUNT(*) FROM movimientos_inv WHERE hielo_venta_id IS NULL").fetchone()[0] == base_m
            assert estado_resultados_y_flujo(conn, hoy.year) == base_fin

        # 7) Configuración empresa editable + /api/public/catalogo.json + botón publicar web
        assert client.post("/configuracion/empresa", data={
            "nombre_comercial": "ACQUA NOVA", "razon_social": "C&P HIDROSERVICIOS S.A.C.",
            "ruc": "20617024960", "telefono": "981190707", "direccion": "Ancón",
            "registro_sanitario": "DIGESA P9998887N-NAAQUA", "capacidad_lph": "300",
            "vida_util_dias": "180", "uit": "5500",
        }, follow_redirects=False).status_code == 303
        pub = client.get("/api/public/catalogo.json")
        assert pub.status_code == 200
        emp = pub.json()["empresa"]
        assert emp["ruc"] == "20617024960"
        assert emp["registro_sanitario"] == "DIGESA P9998887N-NAAQUA"
        assert emp["telefono"] == "981190707"
        assert emp["whatsapp"] == "51981190707"
        assert emp["whatsapp_visible"] == "+51 981 190 707"

        monkeypatch.setenv("ERP_GITHUB_DISPATCH_TOKEN", "ghp_test_token")
        dispatched = []
        monkeypatch.setattr(prod_router, "_disparar_sync_web_github", lambda repo, tok: (dispatched.append(repo) or True, "HTTP 204"))
        r_pub_cfg = client.post("/configuracion/publicar-web", follow_redirects=False)
        assert r_pub_cfg.status_code == 303 and "msg=" in r_pub_cfg.headers["location"]
        assert len(dispatched) == 1

        # RBAC: VENTAS no puede publicar configuración
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '1')")
        security.reset_rate_limits()
        assert client.post("/login", data={"usuario": "ventas", "password": "ventas123"}, follow_redirects=False).status_code == 303
        assert client.post("/configuracion/publicar-web", follow_redirects=False).status_code == 403


def test_v215_calidad_opcional_encargado_y_max_catalogo(seeded_env):
    import app as erp_app
    from models import ENCARGADOS_CALIDAD
    from services import lineas_disponibles

    assert "Supervisor Piero Rondan Lopez" in ENCARGADOS_CALIDAD
    assert "Gerente Cristian Del Rio" in ENCARGADOS_CALIDAD

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")
            n_before = conn.execute("SELECT COUNT(*) FROM lotes").fetchone()[0]

        base_lote = {
            "fecha": date.today().isoformat(), "hora_inicio": "08:00", "hora_fin": "10:00",
            "turno": "Mañana", "operador": "Carlos Mendoza",
            "agua_cruda_l": "600", "permeado_l": "400",
            "qty_agua10": "10", "merma_agua10": "0",
            "qty_bid20c": "5", "merma_bid20c": "0",
            "qty_bid20r": "0", "merma_bid20r": "0",
        }

        # 1) Omitir bloqueo SIN encargado -> rechazado
        r_no_enc = client.post("/produccion/lotes", data={**base_lote, "omitir_bloqueo_calidad": "1", "encargado_liberacion": ""}, follow_redirects=False)
        assert r_no_enc.status_code == 303 and "err=" in r_no_enc.headers["location"]

        # 2) Omitir bloqueo con encargado NO autorizado -> rechazado
        r_bad_enc = client.post("/produccion/lotes", data={**base_lote, "omitir_bloqueo_calidad": "1", "encargado_liberacion": "Juan Desconocido"}, follow_redirects=False)
        assert r_bad_enc.status_code == 303 and "err=" in r_bad_enc.headers["location"]

        with database.db_session(seeded_env) as conn:
            assert conn.execute("SELECT COUNT(*) FROM lotes").fetchone()[0] == n_before

        # 3) Omitir bloqueo con encargado autorizado -> LIBERADO directo y disponible para venta
        r_ok = client.post("/produccion/lotes", data={
            **base_lote, "omitir_bloqueo_calidad": "1",
            "encargado_liberacion": "Supervisor Piero Rondan Lopez",
        }, follow_redirects=False)
        assert r_ok.status_code == 303 and "msg=" in r_ok.headers["location"]
        with database.db_session(seeded_env) as conn:
            l_dir = conn.execute("SELECT id, estado, liberado_sin_qc, encargado_liberacion, codigo FROM lotes ORDER BY id DESC LIMIT 1").fetchone()
            assert l_dir["estado"] == "LIBERADO"
            assert l_dir["liberado_sin_qc"] == 1
            assert l_dir["encargado_liberacion"] == "Supervisor Piero Rondan Lopez"
            disp_cods = {x["codigo"] for x in lineas_disponibles(conn)}
            assert l_dir["codigo"] in disp_cods

        # 4) Lote normal (EN_ANALISIS) -> liberar directo con Gerente Cristian Del Rio
        r_norm = client.post("/produccion/lotes", data=base_lote, follow_redirects=False)
        assert r_norm.status_code == 303 and "msg=" in r_norm.headers["location"]
        with database.db_session(seeded_env) as conn:
            l_norm = conn.execute("SELECT id, estado FROM lotes ORDER BY id DESC LIMIT 1").fetchone()
            assert l_norm["estado"] == "EN_ANALISIS"
        r_lib = client.post(f"/calidad/liberar-directo/{l_norm['id']}", data={
            "encargado": "Gerente Cristian Del Rio", "motivo": "Aprobación directa", "next_url": "/calidad",
        }, follow_redirects=False)
        assert r_lib.status_code == 303 and "msg=" in r_lib.headers["location"]
        with database.db_session(seeded_env) as conn:
            l_norm2 = conn.execute("SELECT estado, liberado_sin_qc, encargado_liberacion FROM lotes WHERE id=?", (l_norm["id"],)).fetchone()
            assert l_norm2["estado"] == "LIBERADO"
            assert l_norm2["liberado_sin_qc"] == 1
            assert l_norm2["encargado_liberacion"] == "Gerente Cristian Del Rio"

        # 5) /api/public/catalogo.json exporta max_cantidad, disponible y registro_sanitario
        pub = client.get("/api/public/catalogo.json")
        assert pub.status_code == 200
        prods = {p["codigo"]: p for p in pub.json()["productos"]}
        assert prods["ICE15KG"]["max_cantidad"] == 50
        assert prods["ICE3KG"]["max_cantidad"] == 25
        assert "disponible" in prods["ICE15KG"]
        assert "registro_sanitario" in pub.json()["empresa"]

        # 6) Smoke test de todas las pantallas modalizadas + menú optimizado
        for ruta in ("/hielo", "/produccion", "/calidad", "/clientes", "/compras", "/inventario",
                     "/activos", "/finanzas", "/productos", "/ventas", "/cotizaciones", "/configuracion"):
            resp = client.get(ruta)
            assert resp.status_code == 200, f"Falló {ruta}: {resp.status_code}"
            assert "<dialog" in resp.text, f"Sin modal <dialog> en {ruta}"
            assert "data-sidebar-group=" in resp.text


def test_v216_clientes_auto_hielo_kpis_madrugada_y_modulos(seeded_env):
    import app as erp_app
    from services import (
        analizar_horario_en_notas_hielo,
        estado_resultados_y_flujo,
        resumen_hielo,
    )

    hoy = date.today()
    ayer = hoy - timedelta(days=1)
    manana = hoy + timedelta(days=1)
    per = f"{hoy.year:04d}-{hoy.month:02d}"

    # 1) Parser unitario de notas -> fecha/hora inicio y fin (incluyendo madrugada)
    p1 = analizar_horario_en_notas_hielo("Tanda madrugada 22:00 a 06:00 freezer 1", hoy.isoformat())
    assert p1 == {
        "fecha_inicio": hoy.isoformat(),
        "hora_inicio": "22:00",
        "fecha_fin": manana.isoformat(),
        "hora_fin": "06:00",
    }
    p2 = analizar_horario_en_notas_hielo("Turno noche 10:30pm - 5:30am lote B", hoy.isoformat())
    assert p2["hora_inicio"] == "22:30" and p2["hora_fin"] == "05:30"
    assert p2["fecha_fin"] == manana.isoformat()
    p3 = analizar_horario_en_notas_hielo("25/12 23:00 - 26/12 05:00", "2026-12-26")
    assert p3 == {
        "fecha_inicio": "2026-12-25",
        "hora_inicio": "23:00",
        "fecha_fin": "2026-12-26",
        "hora_fin": "05:00",
    }

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")
            base_v = conn.execute("SELECT COUNT(*), COALESCE(ROUND(SUM(total),2),0) FROM ventas").fetchone()
            base_c = conn.execute("SELECT COUNT(*), COALESCE(ROUND(SUM(total),2),0) FROM compras").fetchone()
            base_fin = estado_resultados_y_flujo(conn, hoy.year)
            # Asegurar 'Clientes varios' existe por migración
            cv = conn.execute("SELECT id, nombre FROM clientes WHERE LOWER(TRIM(nombre))='clientes varios'").fetchone()
            assert cv is not None

        # 2) Venta ERP en modo 'varios' y en modo 'nuevo' (auto-guardado + deduplicación)
        r_cv = client.post("/api/ventas", json={
            "fecha": hoy.isoformat(),
            "tipo_doc": "03",
            "modo_cliente": "varios",
            "medio_pago": "EFECTIVO",
            "items": [{"producto": "ICE15KG", "cantidad": 2}],
        })
        assert r_cv.status_code == 200, r_cv.text

        r_cn = client.post("/api/ventas", json={
            "fecha": hoy.isoformat(),
            "tipo_doc": "03",
            "modo_cliente": "nuevo",
            "es_cliente_nuevo": True,
            "prospecto_nombre": "Bodega Auto ERP",
            "prospecto_doc_tipo": "1",
            "prospecto_doc_num": "44556677",
            "prospecto_telefono": "981222333",
            "distrito": "Ancón",
            "medio_pago": "YAPE_PLIN",
            "items": [{"producto": "ICE15KG", "cantidad": 4}],
        })
        assert r_cn.status_code == 200, r_cn.text

        # Segunda venta mismo cliente nuevo (no debe duplicarse en tabla clientes)
        r_cn2 = client.post("/api/ventas", json={
            "fecha": hoy.isoformat(),
            "tipo_doc": "03",
            "modo_cliente": "nuevo",
            "es_cliente_nuevo": True,
            "prospecto_nombre": "Bodega Auto ERP",
            "prospecto_doc_tipo": "1",
            "prospecto_doc_num": "44556677",
            "medio_pago": "EFECTIVO",
            "items": [{"producto": "ICE15KG", "cantidad": 1}],
        })
        assert r_cn2.status_code == 200, r_cn2.text
        with database.db_session(seeded_env) as conn:
            n_dup = conn.execute("SELECT COUNT(*) FROM clientes WHERE doc_num='44556677'").fetchone()[0]
            assert n_dup == 1
            base_v_after_erp = conn.execute("SELECT COUNT(*), COALESCE(ROUND(SUM(total),2),0) FROM ventas").fetchone()
            assert base_v_after_erp[0] == base_v[0] + 3
            base_fin_after_erp = estado_resultados_y_flujo(conn, hoy.year)

        # 3) Ventas de Hielo: modo 'varios', 'nuevo' (auto-guardado en clientes) y KPIs del día + promedios
        assert client.post("/hielo/ventas", data={
            "fecha": hoy.isoformat(), "producto": "ICE15KG", "cantidad": "10",
            "precio_unit": "3.00", "delivery_cobrado": "0", "modo_cliente": "varios",
            "cliente_nombre": "Clientes varios", "distrito": "Ancón", "medio_pago": "EFECTIVO", "periodo": per,
        }, follow_redirects=False).status_code == 303
        assert client.post("/hielo/ventas", data={
            "fecha": hoy.isoformat(), "producto": "ICE15KG", "cantidad": "20",
            "precio_unit": "3.00", "delivery_cobrado": "5.00", "modo_cliente": "nuevo",
            "cliente_nombre": "Licorería Polar", "dni": "77889900", "telefono": "981333444",
            "distrito": "Miramar", "medio_pago": "YAPE_PLIN", "periodo": per,
        }, follow_redirects=False).status_code == 303
        assert client.post("/hielo/ventas", data={
            "fecha": hoy.isoformat(), "producto": "ICE3KG", "cantidad": "6",
            "precio_unit": "6.00", "delivery_cobrado": "0", "modo_cliente": "registrado",
            "cliente_id": str(cv["id"]), "cliente_nombre": "Clientes varios",
            "distrito": "Ancón", "medio_pago": "EFECTIVO", "periodo": per,
        }, follow_redirects=False).status_code == 303
        assert client.post("/hielo/ventas", data={
            "fecha": hoy.isoformat(), "producto": "ICE3KG", "cantidad": "12",
            "precio_unit": "5.40", "delivery_cobrado": "0", "modo_cliente": "nuevo",
            "cliente_nombre": "Restaurante Brisa Hielo", "distrito": "Santa Rosa",
            "medio_pago": "EFECTIVO", "periodo": per,
        }, follow_redirects=False).status_code == 303

        with database.db_session(seeded_env) as conn:
            # Auto-guardados en clientes sin afectar finanzas empresa
            assert conn.execute("SELECT COUNT(*) FROM clientes WHERE nombre='Licorería Polar' AND doc_num='77889900'").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM clientes WHERE nombre='Restaurante Brisa Hielo'").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*), COALESCE(ROUND(SUM(total),2),0) FROM ventas").fetchone() == base_v_after_erp
            assert conn.execute("SELECT COUNT(*), COALESCE(ROUND(SUM(total),2),0) FROM compras").fetchone() == base_c
            assert estado_resultados_y_flujo(conn, hoy.year) == base_fin_after_erp

            res = resumen_hielo(conn, per)
            hk15 = res["hoy_kpi"]["ICE15KG"]
            hk30 = res["hoy_kpi"]["ICE3KG"]
            assert hk15["bolsas_hoy"] == 30
            assert hk15["pedidos_hoy"] == 2
            assert hk15["promedio_bolsas_venta_hoy"] == pytest.approx(15.0)
            assert hk15["promedio_soles_venta_hoy"] == pytest.approx(47.50)  # (30 + 65)/2
            assert hk30["bolsas_hoy"] == 18
            assert hk30["pedidos_hoy"] == 2
            assert hk30["promedio_bolsas_venta_hoy"] == pytest.approx(9.0)
            assert hk30["promedio_soles_venta_hoy"] == pytest.approx(50.40)  # (36 + 64.80)/2

        # 4) Kardex Hielo: turno madrugada explícito, validación fin < inicio y análisis de notas previas
        r_bad = client.post("/hielo/stock", data={
            "fecha": hoy.isoformat(), "producto": "ICE15KG", "tipo": "PRODUCCION", "cantidad": "40",
            "fecha_inicio": hoy.isoformat(), "hora_inicio": "14:00",
            "fecha_fin": hoy.isoformat(), "hora_fin": "10:00",
            "notas": "Inválido", "periodo": per,
        }, follow_redirects=False)
        assert r_bad.status_code == 303 and "err=" in r_bad.headers["location"]

        r_mad = client.post("/hielo/stock", data={
            "fecha": hoy.isoformat(), "producto": "ICE15KG", "tipo": "PRODUCCION", "cantidad": "48",
            "fecha_inicio": ayer.isoformat(), "hora_inicio": "22:00",
            "fecha_fin": hoy.isoformat(), "hora_fin": "06:00",
            "notas": "Lote M-01 freezer principal", "periodo": per,
        }, follow_redirects=False)
        assert r_mad.status_code == 303 and "msg=" in r_mad.headers["location"]

        # Insertar nota histórica sin campos fecha/hora y analizar con botón /hielo/stock/analizar-notas
        with database.db_session(seeded_env) as conn:
            mid_hist = conn.execute(
                "INSERT INTO hielo_stock_mov(fecha, producto, tipo, cantidad, notas) VALUES (?,?,?,?,?)",
                (hoy.isoformat(), "ICE3KG", "PRODUCCION", 24, "Lote nocturno 23:00 - 05:00 freezer 2"),
            ).lastrowid
        r_ana = client.post("/hielo/stock/analizar-notas", data={"periodo": per}, follow_redirects=False)
        assert r_ana.status_code == 303 and "msg=" in r_ana.headers["location"]

        with database.db_session(seeded_env) as conn:
            row_h = conn.execute("SELECT * FROM hielo_stock_mov WHERE id=?", (mid_hist,)).fetchone()
            assert row_h["hora_inicio"] == "23:00"
            assert row_h["hora_fin"] == "05:00"
            assert row_h["fecha_fin"] == manana.isoformat()
            assert row_h["notas"] == "Lote nocturno 23:00 - 05:00 freezer 2"

            res_k = resumen_hielo(conn, per)
            mad_row = next(x for x in res_k["kardex"] if x["notas"] == "Lote M-01 freezer principal")
            assert mad_row["es_madrugada"] is True
            assert mad_row["duracion_texto"] == "8h 00m"
            assert mad_row["bolsas_por_hora"] == pytest.approx(6.0)

        # 5) Smoke test de las 22 rutas GET + verificación HTML (sin filtrarTabla roto)
        import re as _re
        for ruta in (
            "/", "/hielo", "/hielo?periodo=TODOS", "/ventas", "/cotizaciones", "/comprobantes",
            "/productos", "/clientes", "/radar-reposicion", "/logistica", "/crm-whatsapp",
            "/produccion", "/inventario", "/calidad", "/activos", "/compras",
            "/flujo-caja", "/rentabilidad", "/finanzas", "/tributario",
            "/configuracion", "/backups", "/health",
        ):
            resp = client.get(ruta)
            assert resp.status_code == 200, f"Falló {ruta}: {resp.status_code}"
            assert not _re.search(r"filtrarTabla\([^)]*this\.value", resp.text), f"filtrarTabla roto en {ruta}"
        r_hielo_html = client.get(f"/hielo?periodo={per}")
        assert "Hoy 1.5 kg" in r_hielo_html.text
        assert "Hoy 3 kg" in r_hielo_html.text
        assert "Prom " in r_hielo_html.text
        assert "Analizar notas" in r_hielo_html.text
        assert "filtrarTabla('tbl-hielo-kardex', this.value)" not in r_hielo_html.text
        assert "filtrarTabla('tbl-hielo-ventas', this.value)" not in r_hielo_html.text
        assert "filtrarTabla('tbl-hielo-gastos', this.value)" not in r_hielo_html.text


def test_v30_multilinea_sku_stock_sync_direccion_y_paralelo(seeded_env, monkeypatch):
    import app as erp_app
    from models import APP_VERSION
    from routers import productos as prod_router
    from services import estado_resultados_y_flujo, estado_sync_web, resumen_hielo

    assert APP_VERSION == "8.3.0"
    hoy = date.today()
    per = f"{hoy.year:04d}-{hoy.month:02d}"

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")
            base_v = conn.execute("SELECT COUNT(*), COALESCE(ROUND(SUM(total),2),0) FROM ventas").fetchone()
            base_c = conn.execute("SELECT COUNT(*), COALESCE(ROUND(SUM(total),2),0) FROM compras").fetchone()
            base_fin = estado_resultados_y_flujo(conn, hoy.year)

        # 1) Dirección web vacía por defecto en /api/public/catalogo.json + SKUs en los 5 productos web
        pub0 = client.get("/api/public/catalogo.json").json()
        assert pub0["empresa"]["direccion"] == ""
        cods0 = {p["codigo"]: p for p in pub0["productos"]}
        assert set(cods0.keys()) == {"AGUA10", "BID20C", "BID20R", "ICE15KG", "ICE3KG"}
        assert cods0["AGUA10"]["sku"] == "AQN-AGUA-10L"
        assert cods0["ICE15KG"]["sku"] == "AQN-HIE-15K"
        assert cods0["ICE3KG"]["sku"] == "AQN-HIE-3K"
        assert "ACC" not in cods0

        # 2) Configurar dirección personalizada para la web desde /configuracion/empresa
        r_cfg = client.post("/configuracion/empresa", data={
            "nombre_comercial": "ACQUA NOVA", "razon_social": "C&P HIDROSERVICIOS S.A.C.",
            "ruc": "20617024960", "telefono": "981190707",
            "direccion": "Planta Interna Mz Z",
            "direccion_web": "Av. Nueva Web 123, Ancón",
            "registro_sanitario": "DIGESA P1234526N-NAAQUA",
            "capacidad_lph": "300", "vida_util_dias": "180", "uit": "5500",
            "web_auto_sync_present": "1", "web_auto_sync": "1",
        }, follow_redirects=False)
        assert r_cfg.status_code == 303 and "msg=" in r_cfg.headers["location"]
        pub_dir = client.get("/api/public/catalogo.json").json()
        assert pub_dir["empresa"]["direccion"] == "Av. Nueva Web 123, Ancón"
        with database.db_session(seeded_env) as conn:
            assert estado_sync_web(conn)["pendiente"] is True

        # 3) Crear producto nuevo multi-línea (FILT_SED): nace SOLO ERP (publicar_web=0)
        r_np = client.post("/productos/guardar", data={
            "codigo": "FILT_SED", "sku": "", "nombre": "Filtro Sedimentos PP 10\"",
            "categoria": "FILTROS", "unidad": "und",
            "descripcion_corta": "Cartucho 5 micras para planta",
            "litros": "0", "stock_actual": "0", "stock_minimo": "2", "orden": "20",
            "disponible_web_present": "1", "disponible_web": "1",
            "publicar_web_present": "1",  # sin check => 0
            "en_modulo_paralelo_present": "1",  # sin check => 0
            "control_stock_web_present": "1", "control_stock_web": "1",
        }, follow_redirects=False)
        assert r_np.status_code == 303 and "msg=" in r_np.headers["location"]

        pub_sin_filt = client.get("/api/public/catalogo.json").json()
        assert "FILT_SED" not in {p["codigo"] for p in pub_sin_filt["productos"]}

        # Activar publicación web de FILT_SED -> aparece con SKU autogenerado y agotado (stock=0)
        monkeypatch.setenv("ERP_GITHUB_DISPATCH_TOKEN", "ghp_test_v30")
        dispatched = []
        monkeypatch.setattr(prod_router, "_disparar_sync_web_github", lambda repo, tok: (dispatched.append(repo) or True, "HTTP 204"))
        assert client.post("/productos/FILT_SED/toggle-publicar-web", follow_redirects=False).status_code == 303
        pub_f0 = {p["codigo"]: p for p in client.get("/api/public/catalogo.json").json()["productos"]}
        assert "FILT_SED" in pub_f0
        assert pub_f0["FILT_SED"]["sku"].startswith("AQN-FIL-")
        assert pub_f0["FILT_SED"]["categoria"] == "FILTROS"
        assert pub_f0["FILT_SED"]["disponible"] is False
        assert pub_f0["FILT_SED"]["stock_erp"] == pytest.approx(0.0)

        # Ingresar +10 stock ERP -> pasa automáticamente a EN STOCK en web
        assert client.post("/productos/FILT_SED/stock", data={
            "fecha": hoy.isoformat(), "tipo": "INGRESO", "cantidad": "10", "referencia": "GUIA-001",
        }, follow_redirects=False).status_code == 303
        pub_f1 = {p["codigo"]: p for p in client.get("/api/public/catalogo.json").json()["productos"]}
        assert pub_f1["FILT_SED"]["disponible"] is True
        assert pub_f1["FILT_SED"]["stock_erp"] == pytest.approx(10.0)

        # Salida -10 stock ERP -> vuelve automáticamente a AGOTADO en web
        assert client.post("/productos/FILT_SED/stock", data={
            "fecha": hoy.isoformat(), "tipo": "SALIDA", "cantidad": "10", "referencia": "VENTA-INT",
        }, follow_redirects=False).status_code == 303
        pub_f2 = {p["codigo"]: p for p in client.get("/api/public/catalogo.json").json()["productos"]}
        assert pub_f2["FILT_SED"]["disponible"] is False
        assert len(dispatched) >= 3

        # 4) Publicación manual limpia estado pendiente y registra ultimo_ok
        r_pub_m = client.post("/productos/publicar-web", follow_redirects=False)
        assert r_pub_m.status_code == 303 and "msg=" in r_pub_m.headers["location"]
        with database.db_session(seeded_env) as conn:
            st_ok = estado_sync_web(conn)
            assert st_ok["pendiente"] is False
            assert st_ok["ultimo_estado"] == "OK"
            assert st_ok["ultimo_ok"] != ""

        # 5) Habilitar FILT_SED en Gestión Paralela (/gestion-paralela), sin afectar Finanzas Empresa
        r_hab = client.post("/hielo/productos/habilitar", data={"codigo": "FILT_SED", "periodo": per}, follow_redirects=False)
        assert r_hab.status_code == 303 and "msg=" in r_hab.headers["location"]
        assert client.post("/hielo/stock", data={
            "fecha": hoy.isoformat(), "producto": "FILT_SED", "tipo": "COMPRA_STOCK",
            "cantidad": "5", "notas": "Lote filtros paralelo", "periodo": per,
        }, follow_redirects=False).status_code == 303
        assert client.post("/hielo/ventas", data={
            "fecha": hoy.isoformat(), "producto": "FILT_SED", "cantidad": "2",
            "precio_unit": "35.00", "delivery_cobrado": "0", "modo_cliente": "varios",
            "cliente_nombre": "Clientes varios", "distrito": "Ancón", "medio_pago": "EFECTIVO", "periodo": per,
        }, follow_redirects=False).status_code == 303

        with database.db_session(seeded_env) as conn:
            res_p = resumen_hielo(conn, per)
            assert res_p["stock"]["FILT_SED"]["stock_actual"] == 3
            assert res_p["por_producto"]["FILT_SED"]["unidades"] == 2
            assert res_p["por_producto"]["FILT_SED"]["total"] == pytest.approx(70.0)
            # Aislamiento financiero 100% intacto
            assert conn.execute("SELECT COUNT(*), COALESCE(ROUND(SUM(total),2),0) FROM ventas").fetchone() == base_v
            assert conn.execute("SELECT COUNT(*), COALESCE(ROUND(SUM(total),2),0) FROM compras").fetchone() == base_c
            assert estado_resultados_y_flujo(conn, hoy.year) == base_fin

        # 6) Smoke test vistas clave v3.0
        for ruta in ("/productos", "/gestion-paralela", "/hielo", "/configuracion", "/cotizaciones", "/"):
            resp = client.get(ruta)
            assert resp.status_code == 200, f"Falló {ruta}: {resp.status_code}"
        assert "AQN-FIL-" in client.get("/productos").text
        assert "Filtro Sedimentos PP" in client.get("/gestion-paralela").text
        assert "Dirección Personalizada para la Página Web" in client.get("/configuracion").text


def test_v31_fotos_seguras_y_gestor_productos(seeded_env, monkeypatch, tmp_path):
    """Valida v3.1.0: subida segura de fotos (magic bytes, extensión, tamaño, CSP sandbox),
    token en endpoint público de imágenes, codigos_ocultos/slug/imagen_url_sync y UI compacta."""
    import app as erp_app
    import database
    import routers.productos as prod_router
    import security
    import services
    from models import APP_VERSION

    assert APP_VERSION == "8.3.0"
    img_dir = tmp_path / "productos_img"
    img_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(database, "PRODUCTOS_IMG_DIR", img_dir)
    monkeypatch.setattr(services, "PRODUCTOS_IMG_DIR", img_dir)
    monkeypatch.setattr(prod_router, "PRODUCTOS_IMG_DIR", img_dir)
    security.reset_rate_limits()

    # PNG 1x1 válido mínimo
    valid_png = (
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
        b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
        b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        # 1) Crear producto con slug_web y descripcion_web (nace oculto: publicar_web=0)
        r_new = client.post("/productos/guardar", data={
            "codigo": "FILT_CARBON",
            "sku": "AQN-FIL-CTO",
            "nombre": "Filtro Carbón Activado CTO 10\"",
            "categoria": "FILTROS",
            "unidad": "und",
            "descripcion_corta": "Cartucho CTO 10 pulgadas",
            "slug_web": "filtro-carbon-cto-10",
            "descripcion_web": "Mejora sabor y olor del agua.\nCompatible con portafiltros estándar de 10 pulgadas.",
            "stock_actual": "5",
            "stock_minimo": "1",
            "disponible_web_present": "1", "disponible_web": "1",
            "publicar_web_present": "1",
            "en_modulo_paralelo_present": "1",
            "control_stock_web_present": "1", "control_stock_web": "1",
            "orden": "25",
        }, follow_redirects=False)
        assert r_new.status_code == 303

        # 2) Rechazar .svg, falso .jpg y archivo > 5 MB
        r_svg = client.post(
            "/productos/FILT_CARBON/imagen",
            files={"archivo": ("xss.svg", b"<svg onload=alert(1)></svg>", "image/svg+xml")},
            follow_redirects=False,
        )
        assert r_svg.status_code == 303 and "err=" in r_svg.headers["location"]

        r_fake_jpg = client.post(
            "/productos/FILT_CARBON/imagen",
            files={"archivo": ("fake.jpg", b"not-a-jpeg-file-at-all", "image/jpeg")},
            follow_redirects=False,
        )
        assert r_fake_jpg.status_code == 303 and "err=" in r_fake_jpg.headers["location"]

        r_big = client.post(
            "/productos/FILT_CARBON/imagen",
            files={"archivo": ("big.png", b"\x89PNG\r\n\x1a\n" + (b"0" * (5 * 1024 * 1024 + 64)), "image/png")},
            follow_redirects=False,
        )
        assert r_big.status_code == 303 and "err=" in r_big.headers["location"]

        assert list(img_dir.iterdir()) == []

        # 3) Subida válida de PNG -> guarda archivo con hash y sirve con CSP sandbox + nosniff
        r_ok = client.post(
            "/productos/FILT_CARBON/imagen",
            files={"archivo": ("cto.png", valid_png, "image/png")},
            follow_redirects=False,
        )
        assert r_ok.status_code == 303 and "msg=" in r_ok.headers["location"]

        r_img_erp = client.get("/productos/FILT_CARBON/imagen")
        assert r_img_erp.status_code == 200
        assert r_img_erp.headers.get("content-security-policy") == "default-src 'none'; sandbox"
        assert r_img_erp.headers.get("x-content-type-options") == "nosniff"
        assert len(list(img_dir.iterdir())) == 1

        # 4) Mientras publicar_web=0: aparece en codigos_ocultos y /api/public/.../imagen da 404
        monkeypatch.setenv("ERP_CATALOGO_TOKEN", "tok-secreto-v31")
        cat_oculto = client.get("/api/public/catalogo.json", headers={"X-Catalog-Token": "tok-secreto-v31"}).json()
        assert "FILT_CARBON" in cat_oculto["codigos_ocultos"]
        assert client.get("/api/public/productos/FILT_CARBON/imagen", headers={"X-Catalog-Token": "tok-secreto-v31"}).status_code == 404

        # Sin token -> 403
        assert client.get("/api/public/productos/FILT_CARBON/imagen").status_code == 403

        # 5) Publicar FILT_CARBON -> aparece en catalogo con slug, descripcion_web e imagen_url_sync
        assert client.post("/productos/FILT_CARBON/toggle-publicar-web", follow_redirects=False).status_code == 303
        cat_pub = client.get("/api/public/catalogo.json", headers={"X-Catalog-Token": "tok-secreto-v31"}).json()
        assert "FILT_CARBON" not in cat_pub["codigos_ocultos"]
        item = next(p for p in cat_pub["productos"] if p["codigo"] == "FILT_CARBON")
        assert item["slug"] == "filtro-carbon-cto-10"
        assert "Mejora sabor" in item["descripcion_web"]
        assert item["imagen_hash"] != ""
        assert item["imagen_url_sync"] == "/api/public/productos/FILT_CARBON/imagen"

        r_pub_img = client.get("/api/public/productos/FILT_CARBON/imagen", headers={"X-Catalog-Token": "tok-secreto-v31"})
        assert r_pub_img.status_code == 200
        assert r_pub_img.headers.get("content-security-policy") == "default-src 'none'; sandbox"
        assert r_pub_img.headers.get("x-content-type-options") == "nosniff"
        assert r_pub_img.headers.get("cache-control") == "no-store"

        # 6) Vista compacta /productos incluye botones y modales v3.1
        html_prod = client.get("/productos").text
        assert "💰 Tarifas" in html_prod
        assert "📷" in html_prod
        assert 'id="modal-foto-producto"' in html_prod
        assert 'id="modal-tarifas-producto"' in html_prod
        assert "+ Agregar producto" in html_prod

        # 7) Eliminar foto limpia disco y base de datos
        r_del = client.post("/productos/FILT_CARBON/imagen/eliminar", follow_redirects=False)
        assert r_del.status_code == 303 and "msg=" in r_del.headers["location"]
        assert list(img_dir.iterdir()) == []
        with database.db_session(seeded_env) as conn:
            row = conn.execute("SELECT imagen_web, imagen_hash FROM productos WHERE codigo='FILT_CARBON'").fetchone()
            assert row["imagen_web"] == "" and row["imagen_hash"] == ""


def test_v40_fase1_hielo_preoperativo_maquinas_maquila_y_portal(seeded_env):
    """Valida v4.0.0 Fase 1:
    - Migración aditiva + semilla de Máquina de Hielo 120 kg/24h (89 kg/día, ~59 bolsas).
    - Periodo PREOPERATIVO aislado de Finanzas oficiales; al pasar a OPERATIVO se conserva intacto.
    - Pasar venta de hielo OPERATIVO a comprobante oficial (sin duplicar ni mezclar PREOPERATIVO).
    - CRUD de máquinas de frío, costo real por bolsa y simulador de inversión (IGV con/sin factura).
    - Modo MAQUILA en agua (venta sin lote OI) + Registro Sanitario por producto + Portal SUNAT SOL.
    - Alta de químico con subcategoría y bien fiscalizado.
    """
    import app as erp_app
    import database
    from hielo_ops import calcular_costo_real_bolsa, listar_maquinas_hielo
    from models import APP_VERSION
    from services import estado_resultados_y_flujo, resumen_hielo

    assert APP_VERSION == "8.3.0"
    hoy = date.today()
    per = f"{hoy.year:04d}-{hoy.month:02d}"

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")
            base_v = conn.execute("SELECT COUNT(*), COALESCE(ROUND(SUM(total),2),0) FROM ventas").fetchone()
            base_c = conn.execute("SELECT COUNT(*), COALESCE(ROUND(SUM(total),2),0) FROM compras").fetchone()
            base_fin = estado_resultados_y_flujo(conn, hoy.year)
            # Semilla máquina real 120 kg/24h -> 89 kg/día / 59 bolsas
            maqs = listar_maquinas_hielo(conn)
            assert len(maqs) >= 1
            m0 = maqs[0]
            assert m0["capacidad_nominal_kg"] == pytest.approx(120.0)
            assert m0["capacidad_real_kg"] == pytest.approx(89.0)
            assert m0["bolsas_15kg_dia"] == pytest.approx(59.0)
            assert m0["adquisicion_tipo"] == "PREOPERATIVO_SIN_FACTURA"

        # 1) Por defecto PREOPERATIVO: venta/gasto hielo quedan fuera de finanzas oficiales
        assert client.post("/hielo/stock", data={
            "fecha": hoy.isoformat(), "producto": "ICE15KG", "tipo": "PRODUCCION",
            "cantidad": "50", "ubicacion": "CAMARA_FRIO", "maquina_id": str(m0["id"]),
            "notas": "Tanda inicial", "periodo": per,
        }, follow_redirects=False).status_code == 303
        assert client.post("/hielo/ventas", data={
            "fecha": hoy.isoformat(), "producto": "ICE15KG", "cantidad": "20",
            "precio_unit": "2.50", "delivery_cobrado": "0", "modo_cliente": "varios",
            "cliente_nombre": "Clientes varios", "distrito": "Ancón", "medio_pago": "EFECTIVO",
            "periodo": per,
        }, follow_redirects=False).status_code == 303
        assert client.post("/hielo/gastos", data={
            "fecha": hoy.isoformat(), "categoria": "Bolsas y Precintos",
            "descripcion": "Paquete bolsas", "monto": "15.00", "medio_pago": "EFECTIVO",
            "periodo": per,
        }, follow_redirects=False).status_code == 303

        with database.db_session(seeded_env) as conn:
            hv_pre = conn.execute("SELECT id, periodo_contable FROM hielo_ventas ORDER BY id DESC LIMIT 1").fetchone()
            assert hv_pre["periodo_contable"] == "PREOPERATIVO"
            assert conn.execute("SELECT COUNT(*), COALESCE(ROUND(SUM(total),2),0) FROM ventas").fetchone() == base_v
            assert conn.execute("SELECT COUNT(*), COALESCE(ROUND(SUM(total),2),0) FROM compras").fetchone() == base_c
            assert estado_resultados_y_flujo(conn, hoy.year) == base_fin
            # No debe permitir pasar una venta preoperativa a oficial
            r_blk = client.post(f"/hielo/ventas/{hv_pre['id']}/pasar-oficial", follow_redirects=False)
            assert r_blk.status_code == 303 and "err=" in r_blk.headers["location"]

        # 2) Activar modo OPERATIVO manualmente: histórico PREOPERATIVO se mantiene intacto
        r_op = client.post("/configuracion/operacion", data={
            "modo_operacion": "OPERATIVO",
            "fecha_inicio_operativo": hoy.isoformat(),
            "linea_hielo_activa": "1",
            "linea_agua_reventa_activa": "1",
        }, follow_redirects=False)
        assert r_op.status_code == 303 and "msg=" in r_op.headers["location"]

        assert client.post("/hielo/ventas", data={
            "fecha": hoy.isoformat(), "producto": "ICE15KG", "cantidad": "10",
            "precio_unit": "3.00", "delivery_cobrado": "0", "modo_cliente": "varios",
            "cliente_nombre": "Clientes varios", "distrito": "Ancón", "medio_pago": "YAPE_PLIN",
            "periodo": per,
        }, follow_redirects=False).status_code == 303

        with database.db_session(seeded_env) as conn:
            res_pre = resumen_hielo(conn, per, fase="PREOPERATIVO")
            res_ope = resumen_hielo(conn, per, fase="OPERATIVO")
            assert res_pre["ventas_total"] == pytest.approx(50.0)
            assert res_pre["gastos_total"] == pytest.approx(15.0)
            assert res_pre["flujo_neto"] == pytest.approx(35.0)
            assert res_ope["ventas_total"] == pytest.approx(30.0)
            hv_op_id = res_ope["ventas"][0]["id"]

        # Pasar venta OPERATIVO a comprobante oficial (1 vez sí, 2da vez rechazada por duplicado)
        r_of1 = client.post(f"/hielo/ventas/{hv_op_id}/pasar-oficial", data={"tipo_doc": "03", "periodo": per}, follow_redirects=False)
        assert r_of1.status_code == 303 and "msg=" in r_of1.headers["location"]
        r_of2 = client.post(f"/hielo/ventas/{hv_op_id}/pasar-oficial", data={"tipo_doc": "03", "periodo": per}, follow_redirects=False)
        assert r_of2.status_code == 303 and "err=" in r_of2.headers["location"]

        # 3) Máquinas CRUD + Costo real por bolsa + Simulador de inversión
        r_mq = client.post("/hielo/maquinas", data={
            "nombre": "Máquina Hielo 300 kg/24h",
            "tipo": "MAQUINA_HIELO",
            "capacidad_nominal_kg": "300",
            "capacidad_real_kg": "222",
            "bolsas_15kg_dia": "0",
            "potencia_kw": "1.5",
            "horas_dia": "24",
            "adquisicion_tipo": "CON_FACTURA_RUC",
            "costo_adquisicion": "18000",
            "vida_util_meses": "60",
            "estado": "PLANIFICADA",
            "periodo": per,
        }, follow_redirects=False)
        assert r_mq.status_code == 303
        with database.db_session(seeded_env) as conn:
            m_new = conn.execute("SELECT * FROM hielo_maquinas WHERE nombre LIKE '%300 kg%'").fetchone()
            assert m_new is not None and m_new["bolsas_15kg_dia"] == pytest.approx(148.0)
            cb = calcular_costo_real_bolsa(conn, per)
            assert cb["bolsa_15kg"]["costo_tecnico"] > 0
            assert cb["bolsa_3kg"]["costo_tecnico"] > cb["bolsa_15kg"]["costo_tecnico"]
        assert client.post(f"/hielo/maquinas/{m_new['id']}/eliminar", data={"periodo": per}, follow_redirects=False).status_code == 303

        sim_con = client.post("/api/hielo/simular-inversion", json={
            "inv_maquina": 18000, "inv_camara": 8000, "inv_movilidad": 6000,
            "con_factura": True, "capacidad_nominal_kg": 300,
        }).json()
        sim_sin = client.post("/api/hielo/simular-inversion", json={
            "inv_maquina": 18000, "inv_camara": 8000, "inv_movilidad": 6000,
            "con_factura": False, "capacidad_nominal_kg": 300,
        }).json()
        assert sim_con["igv_credito_fiscal"] == pytest.approx(4881.36, abs=0.05)
        assert sim_sin["igv_credito_fiscal"] == 0.0
        assert sim_con["payback_meses"] is not None

        # 4) Agua en modo MAQUILA (venta sin lote OI) + Portal SUNAT SOL
        assert client.post("/configuracion/agua-modo", data={"modo_agua": "MAQUILA"}, follow_redirects=False).status_code == 303
        r_v_maq = client.post("/api/ventas", json={
            "fecha": hoy.isoformat(),
            "tipo_doc": "03",
            "cliente_id": -1,
            "modo_cliente": "varios",
            "medio_pago": "EFECTIVO",
            "items": [{"producto": "AGUA10", "cantidad": 2}],
        })
        assert r_v_maq.status_code == 200, r_v_maq.text
        vid_maq = r_v_maq.json()["venta_id"]
        r_sol = client.post(f"/ventas/{vid_maq}/sunat-portal", data={
            "estado": "EMITIDO_PORTAL", "nro_portal": "EB01-000015", "next_url": "/ventas",
        }, follow_redirects=False)
        assert r_sol.status_code == 303
        with database.db_session(seeded_env) as conn:
            vs = conn.execute("SELECT sunat_portal_estado, sunat_portal_nro FROM ventas WHERE id=?", (vid_maq,)).fetchone()
            assert vs["sunat_portal_estado"] == "EMITIDO_PORTAL" and vs["sunat_portal_nro"] == "EB01-000015"

        # 5) Producto químico con subcategoría, RS y bien fiscalizado
        r_q = client.post("/productos/guardar", data={
            "codigo": "QUIM_H2SO4",
            "sku": "AQN-QIM-H2S",
            "nombre": "Ácido Sulfúrico 98% (Control pH)",
            "categoria": "INSUMOS_TRATAMIENTO",
            "unidad": "gal",
            "origen_producto": "REVENTA",
            "subcategoria": "TORRES_ENFRIAMIENTO",
            "registro_sanitario": "RS-DEMO-001",
            "es_fiscalizado_present": "1",
            "es_fiscalizado": "1",
            "publicar_web_present": "1",
        }, follow_redirects=False)
        assert r_q.status_code == 303
        with database.db_session(seeded_env) as conn:
            pq = conn.execute("SELECT subcategoria, es_fiscalizado, registro_sanitario FROM productos WHERE codigo='QUIM_H2SO4'").fetchone()
            assert pq["subcategoria"] == "TORRES_ENFRIAMIENTO" and pq["es_fiscalizado"] == 1 and pq["registro_sanitario"] == "RS-DEMO-001"

        # 6) Smoke test vistas principales v4.0
        for ruta in ("/", "/hielo", "/productos", "/configuracion", "/ventas", "/comprobantes"):
            rv = client.get(ruta)
            assert rv.status_code == 200, f"Falló {ruta}: {rv.status_code}"
        assert "Máquina de Hielo 120 kg/24h" in client.get("/hielo").text
        assert "Simulador de Inversión" in client.get("/hielo").text
        assert "Modo de Operación y Líneas de Negocio" in client.get("/configuracion").text
        assert "EB01-000015" in client.get("/ventas").text


def test_v41_anulacion_devolucion_hielo_y_ui_compacta(seeded_env):
    """Valida v4.1.0:
    - Anular venta de hielo con devolución a Cámara de Frío (reingresa stock + excluye KPIs).
    - Bloqueo de edición/cobro sobre venta anulada.
    - Reactivación de venta anulada (restaura KPIs y descuenta stock).
    - Anulación como MERMA (no regresa stock vendible, sí excluye ingresos/flujo).
    - Presencia de pestañas compactas y modal de anulación en /hielo y secciones desplegables en /, /productos, /configuracion.
    """
    import app as erp_app
    import database
    from models import APP_VERSION
    from services import resumen_hielo, stock_hielo_actual

    assert APP_VERSION == "8.3.0"
    hoy = date.today()
    per = f"{hoy.year:04d}-{hoy.month:02d}"

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")

        # Producción inicial 30 bol + 2 ventas (Camila 10x = S/ 25.00, Bodega Sol 5x = S/ 17.50)
        assert client.post("/hielo/stock", data={
            "fecha": hoy.isoformat(), "producto": "ICE15KG", "tipo": "PRODUCCION",
            "cantidad": "30", "ubicacion": "CAMARA_FRIO", "periodo": per,
        }, follow_redirects=False).status_code == 303
        assert client.post("/hielo/ventas", data={
            "fecha": hoy.isoformat(), "producto": "ICE15KG", "cantidad": "10",
            "precio_unit": "2.50", "delivery_cobrado": "0", "bonificacion": "0",
            "modo_cliente": "nuevo", "cliente_nombre": "Camila", "distrito": "Ancón",
            "medio_pago": "EFECTIVO", "periodo": per,
        }, follow_redirects=False).status_code == 303
        assert client.post("/hielo/ventas", data={
            "fecha": hoy.isoformat(), "producto": "ICE15KG", "cantidad": "5",
            "precio_unit": "3.50", "delivery_cobrado": "0", "bonificacion": "0",
            "modo_cliente": "nuevo", "cliente_nombre": "Bodega Sol", "distrito": "Ancón",
            "medio_pago": "YAPE_PLIN", "periodo": per,
        }, follow_redirects=False).status_code == 303

        with database.db_session(seeded_env) as conn:
            cam_id = conn.execute("SELECT id FROM hielo_ventas WHERE cliente_nombre='Camila'").fetchone()[0]
            assert stock_hielo_actual(conn)["ICE15KG"]["stock_actual"] == 15
            res0 = resumen_hielo(conn, per)
            assert res0["ventas_total"] == pytest.approx(42.50)
            assert res0["cobrado_total"] == pytest.approx(42.50)
            assert res0["hoy_kpi"]["ICE15KG"]["bolsas_hoy"] == 15

        # 1) Anular Camila -> DEVOLVER_STOCK (reingresa 10 bol a Cámara de Frío)
        r_an1 = client.post(f"/hielo/ventas/{cam_id}/anular", data={
            "destino_devolucion": "DEVOLVER_STOCK",
            "motivo": "Devolución tolerada en etapa preoperativa",
            "periodo": per, "fase": "TODOS",
        }, follow_redirects=False)
        assert r_an1.status_code == 303 and "msg=" in r_an1.headers["location"]

        with database.db_session(seeded_env) as conn:
            row_c = conn.execute("SELECT anulada, estado_pago, destino_devolucion, motivo_anulacion FROM hielo_ventas WHERE id=?", (cam_id,)).fetchone()
            assert row_c["anulada"] == 1 and row_c["estado_pago"] == "ANULADA"
            assert row_c["destino_devolucion"] == "DEVOLVER_STOCK"
            assert "preoperativa" in row_c["motivo_anulacion"]
            assert stock_hielo_actual(conn)["ICE15KG"]["stock_actual"] == 25
            res1 = resumen_hielo(conn, per)
            assert res1["ventas_total"] == pytest.approx(17.50)
            assert res1["cobrado_total"] == pytest.approx(17.50)
            assert res1["flujo_neto"] == pytest.approx(17.50)
            assert res1["saldo_acumulado_caja"] == pytest.approx(17.50)
            assert res1["hoy_kpi"]["ICE15KG"]["bolsas_hoy"] == 5
            assert res1["ventas_activas_count"] == 1 and res1["ventas_anuladas_count"] == 1
            mov_dev = conn.execute("SELECT tipo, cantidad FROM hielo_stock_mov WHERE venta_id=? AND tipo='DEVOLUCION_VENTA'", (cam_id,)).fetchone()
            assert mov_dev is not None and mov_dev["cantidad"] == 10

        # No permitir editar ni cobrar venta anulada
        r_ed_blk = client.post(f"/hielo/ventas/{cam_id}/editar", data={
            "fecha": hoy.isoformat(), "producto": "ICE15KG", "cantidad": "10",
            "precio_unit": "2.50", "cliente_nombre": "Camila", "periodo": per,
        }, follow_redirects=False)
        assert r_ed_blk.status_code == 303 and "err=" in r_ed_blk.headers["location"]
        r_cob_blk = client.post(f"/hielo/ventas/{cam_id}/cobrar", data={"monto": "10", "periodo": per}, follow_redirects=False)
        assert r_cob_blk.status_code == 303 and "err=" in r_cob_blk.headers["location"]

        # 2) Reactivar Camila -> vuelve a descontar stock y sumar KPIs
        r_re = client.post(f"/hielo/ventas/{cam_id}/reactivar", data={"periodo": per, "fase": "TODOS"}, follow_redirects=False)
        assert r_re.status_code == 303 and "msg=" in r_re.headers["location"]
        with database.db_session(seeded_env) as conn:
            assert stock_hielo_actual(conn)["ICE15KG"]["stock_actual"] == 15
            assert resumen_hielo(conn, per)["ventas_total"] == pytest.approx(42.50)

        # 3) Anular Camila -> MERMA (no regresa stock vendible, sí excluye ingresos)
        r_an2 = client.post(f"/hielo/ventas/{cam_id}/anular", data={
            "destino_devolucion": "MERMA",
            "motivo": "Bolsas abiertas/derretidas",
            "periodo": per, "fase": "TODOS",
        }, follow_redirects=False)
        assert r_an2.status_code == 303 and "msg=" in r_an2.headers["location"]
        with database.db_session(seeded_env) as conn:
            assert stock_hielo_actual(conn)["ICE15KG"]["stock_actual"] == 15
            mov_m = conn.execute("SELECT tipo, notas FROM hielo_stock_mov WHERE venta_id=? AND tipo='MERMA'", (cam_id,)).fetchone()
            assert mov_m is not None and "Merma" in mov_m["notas"]
            res2 = resumen_hielo(conn, per)
            assert res2["ventas_total"] == pytest.approx(17.50)
            assert res2["hoy_kpi"]["ICE15KG"]["bolsas_hoy"] == 5

        # 4) Vistas compactas v4.1
        html_h = client.get("/hielo").text
        assert 'data-hielo-tab="operacion"' in html_h
        assert 'data-hielo-tab="kardex"' in html_h
        assert 'data-hielo-tab="equipos"' in html_h
        assert 'data-hielo-tab="simulador"' in html_h
        assert 'id="modal-anular-venta-hielo"' in html_h
        assert "Devolución tolerada" in html_h or "derretidas" in html_h
        for ruta in ("/", "/productos", "/configuracion"):
            rv = client.get(ruta)
            assert rv.status_code == 200 and "erp-collapsible" in rv.text


def test_v42_cierre_csv_reembolso_sds_y_ux(seeded_env, monkeypatch, tmp_path):
    """Valida v4.2.0:
    - GZipMiddleware activo.
    - Cierre de caja diario de hielo con reembolsos y resumen WhatsApp.
    - Exportación CSV de ventas/gastos/kardex con protección anti-formula-injection.
    - Nota de Crédito SOL (tipo 07) en /ventas/{id}/sunat-portal.
    - Subida, servicio (CSP sandbox + nosniff) y eliminación segura de Hoja de Seguridad PDF (SDS).
    - Presencia de paleta Ctrl+K, barra móvil y pestañas en /ventas y /finanzas.
    """
    import app as erp_app
    import database
    import routers.productos as prod_router
    import services
    from models import APP_VERSION

    assert APP_VERSION == "8.3.0"
    sds_dir = tmp_path / "sds_files"
    sds_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(database, "PRODUCTOS_SDS_DIR", sds_dir)
    monkeypatch.setattr(services, "PRODUCTOS_SDS_DIR", sds_dir)
    monkeypatch.setattr(prod_router, "PRODUCTOS_SDS_DIR", sds_dir)

    hoy = date.today()
    per = f"{hoy.year:04d}-{hoy.month:02d}"

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")

        # 1) Compresión GZip
        r_gz = client.get("/hielo", headers={"Accept-Encoding": "gzip"})
        assert r_gz.status_code == 200
        assert r_gz.headers.get("content-encoding") == "gzip"

        # 2) Ventas (Efectivo + Yape) + Gasto (Efectivo) + Anulación con reembolso
        assert client.post("/hielo/ventas", data={
            "fecha": hoy.isoformat(), "producto": "ICE15KG", "cantidad": "10",
            "precio_unit": "3.00", "delivery_cobrado": "0", "bonificacion": "0",
            "modo_cliente": "varios", "cliente_nombre": "Clientes varios",
            "distrito": "Ancón", "medio_pago": "EFECTIVO", "periodo": per,
        }, follow_redirects=False).status_code == 303
        assert client.post("/hielo/ventas", data={
            "fecha": hoy.isoformat(), "producto": "ICE3KG", "cantidad": "5",
            "precio_unit": "6.00", "delivery_cobrado": "0", "bonificacion": "0",
            "modo_cliente": "nuevo", "cliente_nombre": "=SUM(A1)",
            "distrito": "Ancón", "medio_pago": "YAPE_PLIN", "periodo": per,
        }, follow_redirects=False).status_code == 303
        assert client.post("/hielo/gastos", data={
            "fecha": hoy.isoformat(), "categoria": "Bolsas y Precintos",
            "descripcion": "Bolsas", "monto": "10.00", "medio_pago": "EFECTIVO", "periodo": per,
        }, follow_redirects=False).status_code == 303
        assert client.post("/hielo/ventas", data={
            "fecha": hoy.isoformat(), "producto": "ICE15KG", "cantidad": "4",
            "precio_unit": "3.50", "delivery_cobrado": "0", "bonificacion": "0",
            "modo_cliente": "nuevo", "cliente_nombre": "Devuelto Reemb",
            "distrito": "Ancón", "medio_pago": "EFECTIVO", "periodo": per,
        }, follow_redirects=False).status_code == 303

        with database.db_session(seeded_env) as conn:
            dev_id = conn.execute("SELECT id FROM hielo_ventas WHERE cliente_nombre='Devuelto Reemb'").fetchone()[0]
        assert client.post(f"/hielo/ventas/{dev_id}/anular", data={
            "destino_devolucion": "MERMA", "motivo": "Reembolso acordado",
            "monto_reembolso": "10.00", "periodo": per, "fase": "TODOS",
        }, follow_redirects=False).status_code == 303

        r_cd = client.get(f"/api/hielo/cierre-dia?fecha={hoy.isoformat()}")
        assert r_cd.status_code == 200
        cd = r_cd.json()
        assert cd["cobrado_total"] == pytest.approx(60.00)
        assert cd["gastos_total"] == pytest.approx(10.00)
        assert cd["reembolsos_total"] == pytest.approx(10.00)
        assert cd["caja_neta_dia"] == pytest.approx(40.00)
        assert cd["efectivo_en_mano"] == pytest.approx(10.00)  # 30 - 10 - 10
        assert "CIERRE DE CAJA HIELO" in cd["texto_whatsapp"]

        # 3) Exportación CSV segura (anti-formula-injection)
        r_csv_v = client.get(f"/hielo/export/csv?tipo=ventas&periodo={per}&fase=TODOS")
        assert r_csv_v.status_code == 200 and "text/csv" in r_csv_v.headers["content-type"]
        assert "'=SUM(A1)" in r_csv_v.text
        assert client.get(f"/hielo/export/csv?tipo=gastos&periodo={per}").status_code == 200
        assert client.get(f"/hielo/export/csv?tipo=kardex&periodo={per}").status_code == 200

        # 4) Nota de Crédito SOL en ventas
        with database.db_session(seeded_env) as conn:
            vid = conn.execute("SELECT id FROM ventas ORDER BY id DESC LIMIT 1").fetchone()[0]
        assert client.post(f"/ventas/{vid}/sunat-portal", data={
            "estado": "EMITIDO_PORTAL", "nro_portal": "EB01-000099", "nota_credito": "EB01-NC-001", "next_url": "/ventas",
        }, follow_redirects=False).status_code == 303
        with database.db_session(seeded_env) as conn:
            vr = conn.execute("SELECT sunat_portal_nro, sunat_nota_credito FROM ventas WHERE id=?", (vid,)).fetchone()
            assert vr["sunat_portal_nro"] == "EB01-000099" and vr["sunat_nota_credito"] == "EB01-NC-001"

        # 5) Subida segura de PDF SDS
        r_bad_ext = client.post(
            "/productos/ICE15KG/sds",
            files={"archivo": ("bad.txt", b"hola", "text/plain")},
            follow_redirects=False,
        )
        assert r_bad_ext.status_code == 303 and "err=" in r_bad_ext.headers["location"]
        r_bad_magic = client.post(
            "/productos/ICE15KG/sds",
            files={"archivo": ("fake.pdf", b"not-a-pdf", "application/pdf")},
            follow_redirects=False,
        )
        assert r_bad_magic.status_code == 303 and "err=" in r_bad_magic.headers["location"]
        assert list(sds_dir.iterdir()) == []

        r_ok_pdf = client.post(
            "/productos/ICE15KG/sds",
            files={"archivo": ("hoja_seguridad.pdf", b"%PDF-1.4\n1 0 obj<<>>endobj\n%%EOF\n", "application/pdf")},
            follow_redirects=False,
        )
        assert r_ok_pdf.status_code == 303 and "msg=" in r_ok_pdf.headers["location"]
        r_get_pdf = client.get("/productos/ICE15KG/sds")
        assert r_get_pdf.status_code == 200
        assert r_get_pdf.headers.get("content-type") == "application/pdf"
        assert r_get_pdf.headers.get("content-security-policy") == "default-src 'none'; sandbox"
        assert r_get_pdf.headers.get("x-content-type-options") == "nosniff"
        assert client.post("/productos/ICE15KG/sds/eliminar", follow_redirects=False).status_code == 303
        assert list(sds_dir.iterdir()) == []

        # 6) Elementos UX v4.2
        assert 'id="modal-cmd-palette"' in client.get("/").text
        assert 'id="modal-cierre-hielo"' in client.get("/hielo").text
        assert 'data-ventas-tab="sunat"' in client.get("/ventas").text
        assert 'data-fin-tab="docs"' in client.get("/finanzas").text
        assert 'id="modal-sds-producto"' in client.get("/productos").text
        assert 'id="cli-pager"' in client.get("/clientes").text


def test_v43_radar_multiproducto_hielo_plantillas_y_hubs(seeded_env):
    """Valida v4.3.0:
    1) WhatsApp Booster eliminado del sidebar y de Ctrl+K (legacy routes intactas).
    2) Radar Multi-Producto incluye clientes recurrentes de Hielo (ej. licorerías),
       ignora ventas anuladas y 'Clientes varios', filtra por línea/producto y
       genera enlaces WhatsApp con plantillas editables desde el propio Radar.
    3) Barras hub unificadas en Clientes, Planta OI y Sistema, sin modales duplicados.
    4) Ficha 360° muestra historial de compras de hielo y alertas radar.
    5) alertas_sistema(conn) calcula alertas de Radar sin error silencioso.
    """
    import app as erp_app
    from models import APP_VERSION
    from services import alertas_sistema

    assert APP_VERSION == "8.3.0"

    # Insertar cliente recurrente de hielo + venta anulada + Clientes varios
    with database.db_session(seeded_env) as conn:
        cid_lic = guardar_cliente(conn, {
            "nombre": "Licorería El Norte", "doc_tipo": "6", "doc_num": "20555666777",
            "telefono": "987654321", "zona": "Ancón",
        })
        # 2 compras activas de ICE15KG: 20 bolsas el 2026-12-06 y 20 bolsas el 2026-12-10
        # => dias_span = 4, consumo_diario = 5/día, duración = 4 días, agota = 2026-12-14
        # => con fecha_ref = 2026-12-13, dias_restantes = 1 => ROJO
        for f_iso, q, anulada in [
            ("2026-12-06", 20, 0),
            ("2026-12-10", 20, 0),
            ("2026-12-12", 50, 1),  # anulada -> debe ignorarse
        ]:
            conn.execute(
                "INSERT INTO hielo_ventas(fecha, cliente_id, cliente_nombre, telefono, distrito, "
                "producto, cantidad, precio_unit, subtotal, total, pagado, estado_pago, anulada) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (f_iso, cid_lic, "Licorería El Norte", "987654321", "Ancón",
                 "ICE15KG", q, 2.5, q * 2.5, q * 2.5, q * 2.5, "PAGADO", anulada),
            )
        # Venta genérica 'Clientes varios' -> debe ignorarse
        conn.execute(
            "INSERT INTO hielo_ventas(fecha, cliente_id, cliente_nombre, telefono, distrito, "
            "producto, cantidad, precio_unit, subtotal, total, pagado, estado_pago, anulada) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("2026-12-10", None, "Clientes varios", "999888777", "Ancón",
             "ICE15KG", 10, 3.0, 30.0, 30.0, 30.0, "PAGADO", 0),
        )
        # Venta de hielo a cliente no registrado en CRM -> sí debe aparecer
        conn.execute(
            "INSERT INTO hielo_ventas(fecha, cliente_id, cliente_nombre, telefono, distrito, "
            "producto, cantidad, precio_unit, subtotal, total, pagado, estado_pago, anulada) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("2026-12-08", None, "Bodega La Esquina", "912345678", "Santa Rosa",
             "ICE3KG", 12, 4.5, 54.0, 54.0, 54.0, "PAGADO", 0),
        )

        radar_hielo = prediction_engine.calcular_radar(
            conn, fecha_ref="2026-12-13", linea="HIELO", producto="ICE15KG"
        )
        nombres = [r["nombre"] for r in radar_hielo["clientes"]]
        assert "Licorería El Norte" in nombres
        assert "Clientes varios" not in nombres
        row_lic = next(r for r in radar_hielo["clientes"] if r["nombre"] == "Licorería El Norte")
        assert row_lic["linea"] == "HIELO"
        assert row_lic["producto_codigo"] == "ICE15KG"
        assert row_lic["dias_restantes"] == 1
        assert row_lic["semaforo"] == "ROJO"
        assert row_lic["ultimo_pedido_cantidad"] == 20
        assert "https://wa.me/51987654321?text=" in row_lic["whatsapp_url"]
        assert "Hielo" in row_lic["whatsapp_url"] or "ICE15KG" in row_lic["whatsapp_url"]

        radar_hielo_all = prediction_engine.calcular_radar(conn, fecha_ref="2026-12-13", linea="HIELO")
        assert any(r["nombre"] == "Bodega La Esquina" and r["cliente_id"] is None for r in radar_hielo_all["clientes"])

        # alertas_sistema debe funcionar sin error y detectar alertas de Radar ROJO
        als = alertas_sistema(conn)
        assert any("Radar" in a["modulo"] for a in als)

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        # 1) Sidebar y Ctrl+K no deben mostrar WhatsApp Booster ni /crm-whatsapp
        home_html = client.get("/").text
        assert "WhatsApp Booster" not in home_html
        assert "/crm-whatsapp" not in home_html

        # 2) CRUD de plantillas WhatsApp directamente desde Radar
        r_new = client.post(
            "/radar-reposicion/plantilla",
            data={
                "nombre": "Hielo Licorerías Test",
                "categoria": "OFRECER",
                "cuerpo": "Hola {cliente}, toca reposición de {cantidad} {unidad} de {producto} en {zona}!",
            },
            follow_redirects=False,
        )
        assert r_new.status_code == 303 and "msg=" in r_new.headers["location"]
        with database.db_session(seeded_env) as conn:
            tpl = conn.execute(
                "SELECT id FROM whatsapp_templates WHERE nombre='Hielo Licorerías Test'"
            ).fetchone()
            assert tpl is not None
            tpl_id = tpl["id"]

        r_edit = client.post(
            "/radar-reposicion/plantilla",
            data={
                "template_id": str(tpl_id),
                "nombre": "Hielo Licorerías Editado",
                "categoria": "CONCRETAR",
                "cuerpo": "PROMO {cliente}: lleva {cantidad} {unidad} de {producto} hoy!",
            },
            follow_redirects=False,
        )
        assert r_edit.status_code == 303 and "msg=" in r_edit.headers["location"]

        r_rad = client.get(f"/radar-reposicion?linea=HIELO&producto=ICE15KG&template_id={tpl_id}")
        assert r_rad.status_code == 200
        assert "Licorería El Norte" in r_rad.text
        assert "PROMO%20Licorer" in r_rad.text
        assert 'id="modal-radar-plantillas"' in r_rad.text

        r_del = client.post(f"/radar-reposicion/plantilla/{tpl_id}/eliminar", follow_redirects=False)
        assert r_del.status_code == 303 and "msg=" in r_del.headers["location"]

        # 3) Barras hub unificadas y limpieza de modales duplicados
        for ruta, marker in [
            ("/clientes", "Hub Clientes y Reparto"),
            ("/radar-reposicion", "Hub Clientes y Reparto"),
            ("/logistica", "Hub Clientes y Reparto"),
            ("/produccion", "Hub Planta Embotelladora OI"),
            ("/inventario", "📦 Almacén Unificado"),
            ("/calidad", "Hub Planta Embotelladora OI"),
            ("/activos", "Hub Planta Embotelladora OI"),
            ("/configuracion", "Hub Sistema"),
            ("/backups", "Hub Sistema"),
        ]:
            resp = client.get(ruta)
            assert resp.status_code == 200, f"Error en {ruta}"
            assert marker in resp.text, f"Falta barra hub '{marker}' en {ruta}"

        inv_html = client.get("/inventario").text
        assert inv_html.count('id="modal-ajuste-inv"') == 1
        assert inv_html.count('id="modal-nuevo-bom"') == 1
        assert 'id="modal-nueva-hoja-manual"' in client.get("/logistica").text

        # 4) Ficha 360° muestra historial de compras de hielo y barra hub
        ficha_html = client.get(f"/clientes/{cid_lic}").text
        assert "Hub Clientes y Reparto" in ficha_html
        assert "Historial de Compras de Hielo" in ficha_html
        assert "ICE15KG" in ficha_html
        assert "ANULADA" in ficha_html


def test_v44_pedidos_programados_hielo_adelantos_y_entrega(seeded_env):
    """Valida v4.4.0: Pedidos y entregas programadas de hielo con pago total, adelanto parcial o contra entrega."""
    from datetime import timedelta
    import app as erp_app
    from hielo_ops import cierre_caja_diario_hielo
    from models import APP_VERSION
    from services import alertas_sistema, crear_mov_stock_hielo, resumen_hielo, stock_hielo_actual

    assert APP_VERSION == "8.3.0"
    hoy = date.today()
    ayer = hoy - timedelta(days=1)
    per = hoy.strftime("%Y-%m")

    with database.db_session(seeded_env) as conn:
        # Stock inicial: 40 bolsas ICE15KG en cámara de frío
        crear_mov_stock_hielo(conn, ayer.isoformat(), "ICE15KG", "PRODUCCION", 40, notas="Stock base")
        st0 = stock_hielo_actual(conn)["ICE15KG"]
        assert st0["stock_actual"] == 40
        assert st0["stock_reservado"] == 0
        assert st0["stock_disponible"] == 40

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        # 1) Caso Sra. Guillermina: paga 100% ayer (S/ 25.00) por 10 bolsas ICE15KG, entrega HOY
        r_g = client.post("/hielo/ventas", data={
            "fecha": ayer.isoformat(),
            "producto": "ICE15KG",
            "cantidad": "10",
            "precio_unit": "2.50",
            "bonificacion": "0",
            "delivery_cobrado": "0",
            "modo_cliente": "nuevo",
            "cliente_nombre": "Señora Guillermina",
            "telefono": "981223344",
            "distrito": "Ancón",
            "medio_pago": "YAPE_PLIN",
            "pagado": "25.00",
            "estado_entrega": "PROGRAMADO",
            "fecha_entrega_programada": hoy.isoformat(),
            "hora_entrega_programada": "10:00 AM",
            "periodo": per,
        }, follow_redirects=False)
        assert r_g.status_code == 303 and "reservado" in r_g.headers["location"].lower()

        with database.db_session(seeded_env) as conn:
            vg_id = conn.execute("SELECT id FROM hielo_ventas WHERE cliente_nombre='Señora Guillermina'").fetchone()[0]
            st1 = stock_hielo_actual(conn)["ICE15KG"]
            # Sigue habiendo 40 bolsas físicas, pero 10 reservadas => 30 libres
            assert st1["stock_actual"] == 40
            assert st1["stock_reservado"] == 10
            assert st1["stock_disponible"] == 30
            # No existe movimiento VENTA en Kardex todavía
            assert conn.execute("SELECT COUNT(*) FROM hielo_stock_mov WHERE venta_id=?", (vg_id,)).fetchone()[0] == 0
            # Caja de ayer sí tiene los S/ 25.00 pagados por Guillermina
            cd_ayer_1 = cierre_caja_diario_hielo(conn, ayer.isoformat())
            assert cd_ayer_1["cobrado_total"] == pytest.approx(25.00)
            assert cd_ayer_1["ingresos_por_medio"]["YAPE_PLIN"] == pytest.approx(25.00)
            # Aparece en alertas del sistema y en resumen_hielo.pedidos_programados
            als = alertas_sistema(conn)
            assert any("Hielo" in a["modulo"] and "entregar" in a["texto"].lower() for a in als)
            res = resumen_hielo(conn, per)
            assert res["programados_resumen"]["total"] == 1
            assert res["programados_resumen"]["hoy"] == 1
            assert res["programados_resumen"]["bolsas_15"] == 10

        # 2) Confirmar entrega HOY de la Sra. Guillermina (sin cobro adicional porque ya pagó todo)
        r_ent_g = client.post(f"/hielo/ventas/{vg_id}/entregar", data={
            "fecha_entrega": hoy.isoformat(),
            "monto_cobrar": "0",
            "medio_pago": "YAPE_PLIN",
            "observaciones": "Entregado conforme",
            "periodo": per,
            "fase": "TODOS",
        }, follow_redirects=False)
        assert r_ent_g.status_code == 303 and "msg=" in r_ent_g.headers["location"]

        with database.db_session(seeded_env) as conn:
            vg = conn.execute("SELECT estado_entrega, fecha_entrega_real, pagado, estado_pago FROM hielo_ventas WHERE id=?", (vg_id,)).fetchone()
            assert vg["estado_entrega"] == "ENTREGADO"
            assert vg["fecha_entrega_real"] == hoy.isoformat()
            assert vg["pagado"] == pytest.approx(25.00)
            assert vg["estado_pago"] == "PAGADO"
            st2 = stock_hielo_actual(conn)["ICE15KG"]
            assert st2["stock_actual"] == 30
            assert st2["stock_reservado"] == 0
            assert st2["stock_disponible"] == 30
            mov_g = conn.execute("SELECT fecha, tipo, cantidad FROM hielo_stock_mov WHERE venta_id=?", (vg_id,)).fetchone()
            assert mov_g["fecha"] == hoy.isoformat() and mov_g["tipo"] == "VENTA" and mov_g["cantidad"] == 10
            # La caja de hoy NO duplica los S/ 25.00 de ayer
            cd_hoy_1 = cierre_caja_diario_hielo(conn, hoy.isoformat())
            assert cd_hoy_1["cobrado_total"] == pytest.approx(0.00)

        # 3) Pedido con adelanto parcial (50% ayer + 50% al entregar hoy)
        r_p = client.post("/hielo/ventas", data={
            "fecha": ayer.isoformat(),
            "producto": "ICE15KG",
            "cantidad": "10",
            "precio_unit": "3.00",
            "bonificacion": "0",
            "delivery_cobrado": "0",
            "modo_cliente": "nuevo",
            "cliente_nombre": "Pedido Adelanto 50",
            "distrito": "Santa Rosa",
            "medio_pago": "EFECTIVO",
            "pagado": "15.00",
            "estado_entrega": "PROGRAMADO",
            "fecha_entrega_programada": hoy.isoformat(),
            "periodo": per,
        }, follow_redirects=False)
        assert r_p.status_code == 303
        with database.db_session(seeded_env) as conn:
            vp_id = conn.execute("SELECT id FROM hielo_ventas WHERE cliente_nombre='Pedido Adelanto 50'").fetchone()[0]
            assert cierre_caja_diario_hielo(conn, ayer.isoformat())["cobrado_total"] == pytest.approx(40.00)  # 25 + 15
            assert stock_hielo_actual(conn)["ICE15KG"]["stock_reservado"] == 10

        assert client.post(f"/hielo/ventas/{vp_id}/entregar", data={
            "fecha_entrega": hoy.isoformat(),
            "monto_cobrar": "15.00",
            "medio_pago": "EFECTIVO",
            "periodo": per,
        }, follow_redirects=False).status_code == 303

        with database.db_session(seeded_env) as conn:
            assert cierre_caja_diario_hielo(conn, ayer.isoformat())["cobrado_total"] == pytest.approx(40.00)
            assert cierre_caja_diario_hielo(conn, hoy.isoformat())["cobrado_total"] == pytest.approx(15.00)
            assert stock_hielo_actual(conn)["ICE15KG"]["stock_actual"] == 20
            assert stock_hielo_actual(conn)["ICE15KG"]["stock_reservado"] == 0

        # 4) Anular pedido programado antes de entregar -> NO crea merma ni devolución fantasma en Kardex
        assert client.post("/hielo/ventas", data={
            "fecha": hoy.isoformat(),
            "producto": "ICE15KG",
            "cantidad": "5",
            "precio_unit": "3.00",
            "bonificacion": "0",
            "modo_cliente": "nuevo",
            "cliente_nombre": "Pedido Cancelado",
            "distrito": "Ancón",
            "medio_pago": "EFECTIVO",
            "pagado": "10.00",
            "estado_entrega": "PROGRAMADO",
            "fecha_entrega_programada": (hoy + timedelta(days=1)).isoformat(),
            "periodo": per,
        }, follow_redirects=False).status_code == 303
        with database.db_session(seeded_env) as conn:
            vc_id = conn.execute("SELECT id FROM hielo_ventas WHERE cliente_nombre='Pedido Cancelado'").fetchone()[0]
            assert stock_hielo_actual(conn)["ICE15KG"]["stock_reservado"] == 5

        assert client.post(f"/hielo/ventas/{vc_id}/anular", data={
            "motivo": "Canceló antes de entrega",
            "destino_devolucion": "DEVOLVER_STOCK",
            "monto_reembolso": "10.00",
            "periodo": per,
        }, follow_redirects=False).status_code == 303

        with database.db_session(seeded_env) as conn:
            vc = conn.execute("SELECT destino_devolucion, monto_reembolso FROM hielo_ventas WHERE id=?", (vc_id,)).fetchone()
            assert vc["destino_devolucion"] == "NO_ENTREGADO"
            assert vc["monto_reembolso"] == pytest.approx(10.00)
            assert conn.execute("SELECT COUNT(*) FROM hielo_stock_mov WHERE venta_id=?", (vc_id,)).fetchone()[0] == 0
            assert stock_hielo_actual(conn)["ICE15KG"]["stock_actual"] == 20
            assert stock_hielo_actual(conn)["ICE15KG"]["stock_reservado"] == 0

        # 5) Smoke UI + CSV con columnas de entrega programada
        html_h = client.get(f"/hielo?periodo={per}").text
        assert 'id="modal-entregar-hielo"' in html_h
        assert "Pedido Programado" in html_h
        assert "Sin entrega (no salió stock)" in html_h

        csv_v = client.get(f"/hielo/export/csv?tipo=ventas&periodo={per}").text
        assert "EstadoEntrega" in csv_v and "FechaEntregaProgramada" in csv_v and "FechaEntregaReal" in csv_v


def test_v45_optimizacion_global_rendimiento_y_ux(seeded_env):
    """Valida v4.5.0:
    1) Chart.js solo se carga en /, /hielo y /rentabilidad.
    2) Assets propios con cache-busting (?v=4.5.0) y Cache-Control en /static/*.
    3) Buscadores instantáneos en Compras, Comprobantes, Radar, Inventario, Activos y Calidad.
    4) Dashboard muestra bol. hielo en widget Radar y franja de entregas programadas.
    5) Sin target="_blank" sin rel="noopener" en produccion, finanzas y crm_whatsapp.
    6) cierre_caja_diario_hielo (sin N+1) suma tanto hielo_cobros como ventas legacy.
    """
    from pathlib import Path
    import re
    import app as erp_app
    from hielo_ops import cierre_caja_diario_hielo
    from models import APP_VERSION
    from services import crear_venta_hielo

    assert APP_VERSION == "8.3.0"
    hoy = date.today().isoformat()

    with database.db_session(seeded_env) as conn:
        # 1 venta con hielo_cobros (programada para hoy) + 1 venta legacy sin hielo_cobros
        crear_venta_hielo(
            conn, fecha=hoy, cliente_nombre="Cliente Programado v45", telefono="981111222",
            distrito="Ancón", producto="ICE15KG", cantidad=6, precio_unit=2.5,
            medio_pago="EFECTIVO", pagado=10.0, estado_entrega="PROGRAMADO",
            fecha_entrega_programada=hoy,
        )
        conn.execute(
            "INSERT INTO hielo_ventas(fecha, cliente_nombre, producto, cantidad, precio_unit, "
            "subtotal, total, medio_pago, pagado, estado_pago) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (hoy, "Venta Legacy SQL", "ICE15KG", 4, 3.0, 12.0, 12.0, "YAPE_PLIN", 12.0, "PAGADO"),
        )
        cd = cierre_caja_diario_hielo(conn, hoy)
        assert cd["cobrado_total"] == pytest.approx(22.00)
        assert cd["ingresos_por_medio"]["EFECTIVO"] == pytest.approx(10.00)
        assert cd["ingresos_por_medio"]["YAPE_PLIN"] == pytest.approx(12.00)

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        # Chart.js condicional
        for ruta_con in ("/hielo", "/rentabilidad"):
            html = client.get(ruta_con).text
            assert "chart.js" in html, f"Falta chart.js en {ruta_con}"
        for ruta_sin in ("/", "/clientes", "/ventas", "/compras", "/productos", "/tributario"):
            html = client.get(ruta_sin).text
            assert "chart.js" not in html, f"chart.js innecesario en {ruta_sin}"

        # Cache headers y cache-busting
        r_js = client.get("/static/app.js")
        assert r_js.status_code == 200
        assert "max-age=604800" in r_js.headers.get("cache-control", "")
        r_css = client.get("/static/styles.css")
        assert r_css.status_code == 200
        assert "max-age=604800" in r_css.headers.get("cache-control", "")

        home_html = client.get("/").text
        assert f"/static/app.js?v={APP_VERSION}" in home_html
        assert f"/static/styles.css?v={APP_VERSION}" in home_html
        assert "Stock Congeladora 339L" in home_html
        assert "Entregas Programadas Pendientes" in home_html

        # Buscadores instantáneos
        for ruta, bid in [
            ("/compras", "buscar-compras"),
            ("/comprobantes", "buscar-comprobantes"),
            ("/radar-reposicion", "buscar-radar"),
            ("/inventario", "buscar-inventario"),
            ("/activos", "buscar-activos"),
            ("/calidad", "buscar-calidad"),
        ]:
            assert f'id="{bid}"' in client.get(ruta).text, f"Falta {bid} en {ruta}"

    # Hardening noopener en templates auditados
    for rel_p in ("templates/produccion.html", "templates/finanzas.html", "templates/crm_whatsapp.html"):
        txt = Path(rel_p).read_text(encoding="utf-8")
        for m in re.finditer(r'<a\b[^>]*target="_blank"[^>]*>', txt):
            assert "noopener" in m.group(0), f"Enlace sin noopener en {rel_p}: {m.group(0)}"


def test_v46_correccion_programados_tendencia_ticket_y_gdrive(seeded_env, monkeypatch):
    """Valida v4.6.0:
    1) Pedidos PROGRAMADO (Guillermina y Deyvis) NO aparecen como vendidos en ventas_total,
       por_producto ni hoy_kpi; SÍ cuentan en adelantos, cobrado_total, stock_reservado y pedidos_programados.
    2) Al entregar, pasan a ventas_total y hoy_kpi.
    3) Alerta de déficit stock en cámara vs pedidos programados (+ horas máquina) y en alertas_sistema.
    4) Serie de tendencia diaria 30d.
    5) Ticket imprimible /hielo/ventas/{id}/ticket y PWA (manifest.json / icon.svg / toggles).
    6) Backup automático Google Drive (mocked API v3): compresión, validación file_id, subida, listado y restauración segura.
    """
    import json
    from unittest.mock import patch
    import app as erp_app
    import backup_cloud
    from models import APP_VERSION
    from services import alertas_sistema, crear_mov_stock_hielo, resumen_hielo, stock_hielo_actual

    assert APP_VERSION == "8.3.0"
    hoy = date.today()
    per = hoy.strftime("%Y-%m")

    with database.db_session(seeded_env) as conn:
        # Solo 5 bolsas en cámara para forzar déficit cuando reservemos 18
        crear_mov_stock_hielo(conn, hoy.isoformat(), "ICE15KG", "PRODUCCION", 5, notas="Stock corto")

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        # 1) Guillermina (10 bol. pagó 100%) y Deyvis (8 bol. pagó adelanto) — SIN ENTREGAR
        for nom, qty, pag in [("Guillermina", 10, "25.00"), ("Deyvis", 8, "10.00")]:
            r = client.post("/hielo/ventas", data={
                "fecha": hoy.isoformat(), "producto": "ICE15KG", "cantidad": str(qty),
                "precio_unit": "2.50", "bonificacion": "0", "delivery_cobrado": "0",
                "modo_cliente": "nuevo", "cliente_nombre": nom, "telefono": "981333444",
                "distrito": "Ancón", "medio_pago": "YAPE_PLIN", "pagado": pag,
                "estado_entrega": "PROGRAMADO", "fecha_entrega_programada": hoy.isoformat(),
                "hora_entrega_programada": "11:00 AM", "periodo": per,
            }, follow_redirects=False)
            assert r.status_code == 303

        with database.db_session(seeded_env) as conn:
            res = resumen_hielo(conn, per)
            # NO deben aparecer como vendidos todavía
            assert res["ventas_total"] == pytest.approx(0.00)
            assert res["ventas_entregadas_count"] == 0
            assert res["ventas_programadas_count"] == 2
            assert res["por_producto"]["ICE15KG"]["unidades"] == 0
            assert res["hoy_kpi"]["ICE15KG"]["bolsas_hoy"] == 0
            assert res["hoy_kpi"]["ICE15KG"]["pendientes_entrega_hoy"] == 18
            # SÍ deben aparecer en efectivo cobrado (adelantos) y en reservas
            assert res["adelantos_programados_periodo"] == pytest.approx(35.00)
            assert res["cobrado_total"] == pytest.approx(35.00)
            assert res["por_cobrar"] == pytest.approx(0.00)
            assert res["programados_resumen"]["por_cobrar"] == pytest.approx(10.00)
            assert res["stock"]["ICE15KG"]["stock_actual"] == 5
            assert res["stock"]["ICE15KG"]["stock_reservado"] == 18
            assert res["stock"]["ICE15KG"]["stock_disponible"] == -13
            # Alerta déficit stock + horas máquina + campana alertas_sistema
            assert res["tiene_deficit_stock"] is True
            assert res["alertas_stock_programado"][0]["nivel"] == "rojo"
            assert res["alertas_stock_programado"][0]["deficit"] == 13
            assert res["alertas_stock_programado"][0]["horas_prod"] > 0
            assert any("Déficit" in a["texto"] for a in alertas_sistema(conn))
            # Tendencia diaria 30d
            assert len(res["serie_diaria_30d"]) == 30
            assert res["serie_diaria_30d"][-1]["fecha"] == hoy.isoformat()
            assert res["serie_diaria_30d"][-1]["cobrado"] == pytest.approx(35.00)

            gid = conn.execute("SELECT id FROM hielo_ventas WHERE cliente_nombre='Guillermina'").fetchone()[0]

        # 2) Ticket imprimible de pedido programado
        r_tk = client.get(f"/hielo/ventas/{gid}/ticket")
        assert r_tk.status_code == 200
        assert "Guillermina" in r_tk.text
        assert "PEDIDO PROGRAMADO" in r_tk.text
        assert "https://wa.me/51981333444" in r_tk.text

        # 3) UI Hielo muestra alerta déficit, filtro Entregadas, gráfico diario y PWA/Tema
        html_h = client.get(f"/hielo?periodo={per}").text
        assert "Déficit de Stock vs Pedidos" in html_h
        assert "chartHieloDiario" in html_h
        assert "Sin entregar" in html_h or "sin entregar" in html_h
        assert 'data-hv-filtro="ENTREGADAS"' in html_h
        assert "manifest.json" in html_h
        assert "toggleDarkMode" in html_h
        assert client.get("/static/manifest.json").status_code == 200
        assert client.get("/static/icon.svg").status_code == 200

        # 4) Entregar Guillermina -> ahora SÍ cuenta como vendido (S/ 25.00, 10 bolsas)
        assert client.post(f"/hielo/ventas/{gid}/entregar", data={
            "fecha_entrega": hoy.isoformat(), "monto_cobrar": "0", "periodo": per,
        }, follow_redirects=False).status_code == 303
        with database.db_session(seeded_env) as conn:
            res2 = resumen_hielo(conn, per)
            assert res2["ventas_total"] == pytest.approx(25.00)
            assert res2["ventas_entregadas_count"] == 1
            assert res2["por_producto"]["ICE15KG"]["unidades"] == 10
            assert res2["hoy_kpi"]["ICE15KG"]["bolsas_hoy"] == 10

        # 5) Google Drive Cloud Backup & Restore (con mock de API v3)
        with pytest.raises(ValueError):
            backup_cloud.validar_gdrive_file_id("../etc/passwd")
        fname, payload, enc, sha = backup_cloud.preparar_payload_backup(seeded_env, "test")
        assert fname.endswith(".db.gz") and enc is False and len(sha) == 64
        extracted = backup_cloud.extraer_payload_backup(payload, fname)
        assert extracted.startswith(b"SQLite format 3\x00")

        monkeypatch.setenv("ERP_GDRIVE_CLIENT_ID", "cid-test")
        monkeypatch.setenv("ERP_GDRIVE_CLIENT_SECRET", "sec-test")
        monkeypatch.setenv("ERP_GDRIVE_REFRESH_TOKEN", "ref-test")
        fake_store = {}

        def fake_token():
            return "fake-access-token"

        from urllib.parse import unquote_plus

        def fake_request(url, token, method="GET", data=None, content_type="", timeout=45):
            if method == "POST" and "uploadType=multipart" in url:
                bnd = content_type.split("boundary=")[1].encode("utf-8")
                sections = data.split(b"--" + bnd)
                meta_part = sections[1].split(b"\r\n\r\n", 1)[1].rstrip(b"\r\n")
                bin_part = sections[2].split(b"\r\n\r\n", 1)[1].rstrip(b"\r\n")
                meta = json.loads(meta_part.decode("utf-8"))
                fake_store["abc123456789"] = {"name": meta["name"], "bytes": bin_part}
                return json.dumps({
                    "id": "abc123456789", "name": meta["name"], "size": len(bin_part),
                    "createdTime": "2026-12-29T12:00:00Z",
                }).encode("utf-8")
            if method == "GET" and "alt=media" in url:
                return fake_store["abc123456789"]["bytes"]
            if method == "GET" and "fields=name" in url:
                return json.dumps({"name": fake_store["abc123456789"]["name"]}).encode("utf-8")
            if method == "GET":
                files = [
                    {"id": k, "name": v["name"], "size": len(v["bytes"]), "createdTime": "2026-12-29T12:00:00Z"}
                    for k, v in fake_store.items()
                ]
                return json.dumps({"files": files}).encode("utf-8")
            return b"{}"

        with patch.object(backup_cloud, "_gdrive_access_token", side_effect=fake_token), \
             patch.object(backup_cloud, "_gdrive_request", side_effect=fake_request):
            r_up = client.post("/backups/cloud/subir", data={"etiqueta": "prueba"}, follow_redirects=False)
            assert r_up.status_code == 303 and "subido a Google Drive" in unquote_plus(r_up.headers["location"])
            r_bk = client.get("/backups")
            assert r_bk.status_code == 200 and "/backups/cloud/restaurar" in r_bk.text
            assert "abc123456789" in r_bk.text

            # Borrar registro temporalmente y restaurar desde Drive
            with database.db_session(seeded_env) as conn:
                conn.execute("DELETE FROM hielo_ventas WHERE cliente_nombre='Deyvis'")
                assert conn.execute("SELECT COUNT(*) FROM hielo_ventas WHERE cliente_nombre='Deyvis'").fetchone()[0] == 0

            r_res = client.post("/backups/cloud/restaurar", data={
                "file_id": "abc123456789",
                "filename": fake_store["abc123456789"]["name"],
            }, follow_redirects=False)
            assert r_res.status_code == 303 and "restaurada desde Google Drive" in unquote_plus(r_res.headers["location"])
            with database.db_session(seeded_env) as conn:
                assert conn.execute("SELECT COUNT(*) FROM hielo_ventas WHERE cliente_nombre='Deyvis'").fetchone()[0] == 1


def test_v47_backup_github_privado_cifrado_y_retencion_antiguedad(seeded_env, monkeypatch):
    """Valida v4.7.0:
    1) Fail-closed si falta ERP_BACKUP_ENCRYPTION_KEY (no sube sin cifrar a GitHub).
    2) Rechazo si el repositorio GitHub es público (private != True).
    3) Subida cifrada, listado y restauración íntegra vía API REST GitHub mockeada.
    4) Poda automática por antigüedad (días) y cantidad máxima, conservando siempre mín. 3 copias.
    5) Retención local y configuración vía /backups/config-auto.
    """
    import base64
    import json
    from datetime import datetime, timedelta
    from urllib.parse import unquote_plus
    from unittest.mock import patch
    import app as erp_app
    import backup_cloud
    from models import APP_VERSION

    assert APP_VERSION == "8.3.0"

    # Fake Fernet reversible (determinista, sin requerir librería externa en venv local)
    class _FakeFernet:
        def encrypt(self, data: bytes) -> bytes:
            return b"ENC1:" + base64.b64encode(data)

        def decrypt(self, token: bytes) -> bytes:
            if not token.startswith(b"ENC1:"):
                raise ValueError("Invalid token")
            return base64.b64decode(token[5:])

    # 1) Sin clave AES -> fail-closed
    monkeypatch.delenv("ERP_BACKUP_ENCRYPTION_KEY", raising=False)
    monkeypatch.setenv("ERP_GH_BACKUP_TOKEN", "github_pat_fake")
    monkeypatch.setenv("ERP_GH_BACKUP_REPO", "PieroRL26/acqua-erp-backups")
    assert backup_cloud.github_backup_status()["configured"] is False
    with pytest.raises(ValueError, match="ERP_BACKUP_ENCRYPTION_KEY"):
        backup_cloud.preparar_payload_backup(seeded_env, "test", require_encryption=True)

    # Configurar clave AES
    monkeypatch.setenv("ERP_BACKUP_ENCRYPTION_KEY", "fake-fernet-key-32-bytes-placeholder")
    assert backup_cloud.github_backup_status()["configured"] is True

    # 2) Repo público -> rechazado
    def fake_public_gh(url, token, method="GET", body_dict=None, accept="", timeout=45):
        return json.dumps({"private": False}).encode("utf-8")

    with patch.object(backup_cloud, "_gh_request", side_effect=fake_public_gh):
        with pytest.raises(ValueError, match="PRIVADO"):
            backup_cloud.subir_backup_github(seeded_env, "test")

    # 3) Repo privado mockeado + retención por antigüedad
    now = datetime.now()
    old_45 = (now - timedelta(days=45)).strftime("%Y%m%d_%H%M%S")
    old_50 = (now - timedelta(days=50)).strftime("%Y%m%d_%H%M%S")
    rec_1 = (now - timedelta(days=1)).strftime("%Y%m%d_%H%M%S")
    rec_2 = (now - timedelta(days=2)).strftime("%Y%m%d_%H%M%S")

    def _sha(n: int) -> str:
        return f"{n:040x}"

    gh_files = {
        f"acqua_erp_backup_{rec_1}_auto.db.gz.enc": {"sha": _sha(1), "bytes": b"ENC1:dummy"},
        f"acqua_erp_backup_{rec_2}_auto.db.gz.enc": {"sha": _sha(2), "bytes": b"ENC1:dummy"},
        f"acqua_erp_backup_{old_45}_auto.db.gz.enc": {"sha": _sha(3), "bytes": b"ENC1:dummy"},
        f"acqua_erp_backup_{old_50}_auto.db.gz.enc": {"sha": _sha(4), "bytes": b"ENC1:dummy"},
    }
    counter = {"n": 10}

    def fake_private_gh(url, token, method="GET", body_dict=None, accept="", timeout=45):
        if method == "GET" and url.endswith("/repos/PieroRL26/acqua-erp-backups"):
            return json.dumps({"private": True}).encode("utf-8")
        if method == "GET" and "/contents/backups?" in url:
            arr = [
                {"name": name, "sha": meta["sha"], "size": len(meta["bytes"])}
                for name, meta in gh_files.items()
            ]
            return json.dumps(arr).encode("utf-8")
        if method == "PUT" and "/contents/backups/" in url:
            fname = url.split("/contents/backups/")[1].split("?")[0]
            raw_b = base64.b64decode(body_dict["content"])
            counter["n"] += 1
            gh_files[fname] = {"sha": _sha(counter["n"]), "bytes": raw_b}
            return json.dumps({"content": {"name": fname, "sha": gh_files[fname]["sha"]}}).encode("utf-8")
        if method == "DELETE" and "/contents/backups/" in url:
            fname = url.split("/contents/backups/")[1].split("?")[0]
            gh_files.pop(fname, None)
            return b"{}"
        if method == "GET" and "/contents/backups/" in url and accept == "application/vnd.github.raw":
            fname = url.split("/contents/backups/")[1].split("?")[0]
            return gh_files[fname]["bytes"]
        return b"{}"

    with TestClient(erp_app.app, base_url="https://testserver") as client, \
         patch.object(backup_cloud, "_get_fernet", return_value=_FakeFernet()), \
         patch.object(backup_cloud, "_gh_request", side_effect=fake_private_gh):
        # Configurar retención 30 días / máx 30 copias + cloud auto ON
        r_cfg = client.post("/backups/config-auto", data={
            "backup_auto_activo": "1",
            "backup_cloud_auto": "1",
            "backup_auto_horas": "24",
            "backup_retencion_dias": "30",
            "backup_retencion_copias": "30",
        }, follow_redirects=False)
        assert r_cfg.status_code == 303

        # Insertar venta testigo, subir backup cifrado (debe podar los 2 de >30 días)
        with database.db_session(seeded_env) as conn:
            conn.execute(
                "INSERT INTO hielo_ventas(fecha, cliente_nombre, producto, cantidad, precio_unit, "
                "subtotal, total, medio_pago, pagado, estado_pago) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (date.today().isoformat(), "Testigo GitHub", "ICE15KG", 5, 3.0, 15.0, 15.0, "EFECTIVO", 15.0, "PAGADO"),
            )

        r_up = client.post("/backups/github/subir", data={"etiqueta": "gh"}, follow_redirects=False)
        assert r_up.status_code == 303
        loc_up = unquote_plus(r_up.headers["location"])
        assert "GitHub Privado" in loc_up and "2 antiguo(s) eliminado(s)" in loc_up
        # Quedan solo los 3 recientes (nuevo + rec_1 + rec_2)
        assert len(gh_files) == 3
        assert not any(old_45 in k or old_50 in k for k in gh_files)

        # Seguridad mínima: aunque pongamos max_dias=1 y todos superen 1 día, siempre conserva 3
        assert backup_cloud.podar_backups_github(max_dias=1, max_copias=3) == 0
        assert len(gh_files) == 3

        # Listado visible en /backups
        html_bk = client.get("/backups").text
        assert "Backup Automático Cifrado en GitHub Privado" in html_bk
        assert "PieroRL26/acqua-erp-backups" in html_bk

        # Borrar registro local y restaurar desde GitHub Privado
        newest_fname = sorted(gh_files.keys(), reverse=True)[0]
        with database.db_session(seeded_env) as conn:
            conn.execute("DELETE FROM hielo_ventas WHERE cliente_nombre='Testigo GitHub'")
            assert conn.execute("SELECT COUNT(*) FROM hielo_ventas WHERE cliente_nombre='Testigo GitHub'").fetchone()[0] == 0

        r_res = client.post("/backups/github/restaurar", data={"filename": newest_fname}, follow_redirects=False)
        assert r_res.status_code == 303 and "restaurada desde GitHub Privado" in unquote_plus(r_res.headers["location"])
        with database.db_session(seeded_env) as conn:
            assert conn.execute("SELECT COUNT(*) FROM hielo_ventas WHERE cliente_nombre='Testigo GitHub'").fetchone()[0] == 1

    # 4) Retención local por antigüedad (con mínimo 3 copias seguras)
    import os
    tmp_bdir = seeded_env.parent / "bk_prune_test"
    tmp_bdir.mkdir(exist_ok=True)
    for idx, days_ago in enumerate((0, 1, 2, 40, 60)):
        fp = tmp_bdir / f"backup_{(now - timedelta(days=days_ago)).strftime('%Y%m%d_%H%M%S')}_auto{idx}.db"
        fp.write_bytes(b"SQLite format 3\x00" + b"x" * 100)
        ts = (now - timedelta(days=days_ago)).timestamp()
        os.utime(fp, (ts, ts))
    pruned_local = backup_cloud.limpiar_backups_locales_antiguos(tmp_bdir, keep=30, max_dias=30)
    assert pruned_local == 2
    assert len(list(tmp_bdir.glob("backup_*.db"))) == 3


def test_v48_reconciliacion_programados_sedes_maps_y_congeladora339(seeded_env):
    """ERP v4.8.0:
    1. Congeladora 339L (OPERATIVA, 442 kWh/año ≈ 0.0505 kW × 24h) + Cámara de Frío (PLANIFICADA),
       migración única de 'CAMARA_FRIO' -> 'CONGELADORA' y exclusión de PROGRAMADO en costo_bolsa.
    2. Pedidos PROGRAMADOS nunca descuentan stock físico hasta Entregar; reconciliar_kardex_hielo
       purga salidas indebidas previas y /marcar-programado restaura stock al instante.
    3. Clientes multi-sede (cliente_sedes) con botón directo Google Maps seguro (sin javascript:),
       selección de sede en /hielo/ventas y renderizado en /clientes, /clientes/{id}, /hielo y ticket.
    """
    import app as erp_app
    import database
    from hielo_ops import calcular_costo_real_bolsa, listar_maquinas_hielo, stock_hielo_por_ubicacion
    from models import APP_VERSION
    from services import stock_hielo_actual

    assert APP_VERSION == "8.3.0"
    hoy = date.today().isoformat()
    per = hoy[:7]

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")

            # 1) Verificar Congeladora 339L y Cámara de Frío (Planificada)
            maqs = listar_maquinas_hielo(conn)
            cong = [m for m in maqs if m["tipo"] == "CONGELADORA"]
            cam = [m for m in maqs if m["tipo"] == "CAMARA_FRIO"]
            assert len(cong) == 1
            assert cong[0]["estado"] == "OPERATIVA"
            assert cong[0]["potencia_kw"] == pytest.approx(0.0505, abs=0.001)
            assert cong[0]["horas_dia"] == pytest.approx(24.0)
            assert "339" in cong[0]["nombre"] and "442" in (cong[0]["notas"] or "")
            assert len(cam) == 1
            assert cam[0]["estado"] == "PLANIFICADA"
            assert "Planificada" in cam[0]["nombre"]

        # 2) Stock inicial en CONGELADORA y verificación de pedidos PROGRAMADOS
        r_stk = client.post("/hielo/stock", data={
            "fecha": hoy, "producto": "ICE15KG", "tipo": "PRODUCCION",
            "cantidad": "40", "ubicacion": "CONGELADORA", "periodo": per,
        }, follow_redirects=False)
        assert r_stk.status_code == 303

        # Crear pedido PROGRAMADO (15 bolsas) -> NO debe descontar stock físico
        r_prog = client.post("/hielo/ventas", data={
            "fecha": hoy, "producto": "ICE15KG", "cantidad": "15",
            "precio_unit": "3.00", "delivery_cobrado": "0",
            "modo_cliente": "varios", "cliente_nombre": "Clientes varios",
            "distrito": "Ancón", "medio_pago": "YAPE_PLIN", "pagado": "20.00",
            "estado_entrega": "PROGRAMADO", "fecha_entrega_programada": hoy,
            "hora_entrega_programada": "16:00", "periodo": per,
        }, follow_redirects=False)
        assert r_prog.status_code == 303

        with database.db_session(seeded_env) as conn:
            hv_prog = conn.execute(
                "SELECT id FROM hielo_ventas WHERE estado_entrega='PROGRAMADO' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            assert hv_prog is not None
            prog_id = int(hv_prog["id"])

            st = stock_hielo_actual(conn)["ICE15KG"]
            assert st["stock_actual"] == 40
            assert st["stock_reservado"] == 15
            assert st["stock_disponible"] == 25
            assert conn.execute(
                "SELECT COUNT(*) FROM hielo_stock_mov WHERE venta_id=? AND tipo='VENTA'",
                (prog_id,),
            ).fetchone()[0] == 0

            # costo_bolsa NO debe contar las 15 bolsas programadas como vendidas aún
            cb = calcular_costo_real_bolsa(conn, per)
            assert cb["eq_vendidas_periodo"] == 0

            # Simular bug legado: una salida tipo='VENTA' pegada a un pedido PROGRAMADO
            conn.execute(
                "INSERT INTO hielo_stock_mov(fecha, producto, tipo, cantidad, venta_id, ubicacion, notas) "
                "VALUES (?,?,?,?,?,?,?)",
                (hoy, "ICE15KG", "VENTA", 15, prog_id, "CONGELADORA", "Salida indebida legada"),
            )
            assert stock_hielo_actual(conn)["ICE15KG"]["stock_actual"] == 25

        # Ejecutar reconciliación vía endpoint POST /hielo/stock/reconciliar
        r_rec = client.post("/hielo/stock/reconciliar", data={"periodo": per}, follow_redirects=False)
        assert r_rec.status_code == 303
        with database.db_session(seeded_env) as conn:
            st_after = stock_hielo_actual(conn)["ICE15KG"]
            assert st_after["stock_actual"] == 40
            assert st_after["stock_reservado"] == 15
            assert st_after["stock_disponible"] == 25

        # Re-ejecutar init_db() NO debe volver a crear salida para el pedido PROGRAMADO
        database.init_db(seeded_env)
        with database.db_session(seeded_env) as conn:
            assert stock_hielo_actual(conn)["ICE15KG"]["stock_actual"] == 40

        # Crear venta ENTREGADA (10 bol.) -> baja a 30, luego revertir a PROGRAMADO -> vuelve a 40
        r_ent = client.post("/hielo/ventas", data={
            "fecha": hoy, "producto": "ICE15KG", "cantidad": "10",
            "precio_unit": "3.00", "delivery_cobrado": "0",
            "modo_cliente": "varios", "cliente_nombre": "Clientes varios",
            "distrito": "Ancón", "medio_pago": "EFECTIVO",
            "estado_entrega": "ENTREGADO", "periodo": per,
        }, follow_redirects=False)
        assert r_ent.status_code == 303
        with database.db_session(seeded_env) as conn:
            vid_ent = int(conn.execute(
                "SELECT id FROM hielo_ventas WHERE estado_entrega='ENTREGADO' ORDER BY id DESC LIMIT 1"
            ).fetchone()["id"])
            assert stock_hielo_actual(conn)["ICE15KG"]["stock_actual"] == 30

        r_rev = client.post(f"/hielo/ventas/{vid_ent}/marcar-programado", data={"periodo": per}, follow_redirects=False)
        assert r_rev.status_code == 303
        with database.db_session(seeded_env) as conn:
            st_rev = stock_hielo_actual(conn)["ICE15KG"]
            assert st_rev["stock_actual"] == 40
            assert st_rev["stock_reservado"] == 25
            assert st_rev["stock_disponible"] == 15

        # Ahora SÍ entregar el primer pedido (15 bol.) -> baja a 25 en CONGELADORA
        r_deliv = client.post(f"/hielo/ventas/{prog_id}/entregar", data={
            "fecha_entrega": hoy, "monto_cobrar": "25.00", "medio_pago": "YAPE_PLIN", "periodo": per,
        }, follow_redirects=False)
        assert r_deliv.status_code == 303
        with database.db_session(seeded_env) as conn:
            st_f = stock_hielo_actual(conn)["ICE15KG"]
            assert st_f["stock_actual"] == 25
            assert st_f["stock_reservado"] == 10
            assert stock_hielo_por_ubicacion(conn)["CONGELADORA"]["ICE15KG"] == 25

        # 3) Clientes multi-sede y botón directo Google Maps
        r_cli = client.post("/clientes/guardar", data={
            "nombre": "Licorería Sol", "doc_tipo": "6", "doc_num": "20555666777",
            "telefono": "981222333", "zona": "Ancón", "direccion": "Av. Ferrocarril 100",
        }, follow_redirects=False)
        assert r_cli.status_code == 303
        with database.db_session(seeded_env) as conn:
            cid = int(conn.execute("SELECT id FROM clientes WHERE nombre='Licorería Sol'").fetchone()["id"])

        # Sede 1 con link HTTPS válido
        assert client.post(f"/clientes/{cid}/sedes", data={
            "nombre_sede": "Sede Ancón Centro", "distrito": "Ancón",
            "direccion": "Malecón Ferreyros 210", "maps_url": "https://maps.app.goo.gl/ancon1",
            "telefono": "981222334", "es_principal": "1",
        }, follow_redirects=False).status_code == 303
        # Sede 2 sin link explícito + intento de inyección javascript: (debe sanitizarse)
        assert client.post(f"/clientes/{cid}/sedes", data={
            "nombre_sede": "Sede Santa Rosa", "distrito": "Santa Rosa",
            "direccion": "Calle Los Pinos 45", "maps_url": "javascript:alert(1)",
            "telefono": "981222335", "es_principal": "0",
        }, follow_redirects=False).status_code == 303

        sedes_json = client.get(f"/api/clientes/{cid}/sedes").json()
        assert len(sedes_json) == 2
        s1 = [s for s in sedes_json if s["nombre_sede"] == "Sede Ancón Centro"][0]
        s2 = [s for s in sedes_json if s["nombre_sede"] == "Sede Santa Rosa"][0]
        assert s1["maps_link"] == "https://maps.app.goo.gl/ancon1"
        assert "javascript:" not in (s2["maps_url"] or "").lower()
        assert s2["maps_link"].startswith("https://www.google.com/maps/search/?api=1&query=")

        # Registrar venta de hielo seleccionando Sede Ancón Centro
        assert client.post("/hielo/ventas", data={
            "fecha": hoy, "producto": "ICE15KG", "cantidad": "5",
            "precio_unit": "3.50", "delivery_cobrado": "0",
            "modo_cliente": "registrado", "cliente_id": str(cid),
            "sede_id": str(s1["id"]), "sede_nombre": s1["nombre_sede"],
            "cliente_nombre": "Licorería Sol", "distrito": "Ancón",
            "medio_pago": "EFECTIVO", "estado_entrega": "PROGRAMADO",
            "fecha_entrega_programada": hoy, "periodo": per,
        }, follow_redirects=False).status_code == 303
        with database.db_session(seeded_env) as conn:
            vs = conn.execute(
                "SELECT id, sede_id, sede_nombre, ubicacion_maps, distrito FROM hielo_ventas WHERE cliente_id=? ORDER BY id DESC LIMIT 1",
                (cid,),
            ).fetchone()
            assert vs["sede_id"] == s1["id"]
            assert vs["sede_nombre"] == "Sede Ancón Centro"
            assert vs["ubicacion_maps"] == "https://maps.app.goo.gl/ancon1"
            vs_id = int(vs["id"])

        # Verificar renderizado en /clientes, /clientes/{id}, /hielo y ticket
        html_cli_list = client.get("/clientes").text
        assert "2 sedes" in html_cli_list and "Maps" in html_cli_list

        html_ficha = client.get(f"/clientes/{cid}").text
        assert "Sede Ancón Centro" in html_ficha and "Sede Santa Rosa" in html_ficha
        assert "https://maps.app.goo.gl/ancon1" in html_ficha
        assert 'rel="noopener noreferrer"' in html_ficha

        html_hielo = client.get(f"/hielo?periodo={per}").text
        assert "Congeladora 339L" in html_hielo
        assert "Sede Ancón Centro" in html_hielo
        assert "https://maps.app.goo.gl/ancon1" in html_hielo

        html_ticket = client.get(f"/hielo/ventas/{vs_id}/ticket").text
        assert "Sede Ancón Centro" in html_ticket
        assert "https://maps.app.goo.gl/ancon1" in html_ticket

        html_dash = client.get("/").text
        assert "Stock Congeladora 339L" in html_dash

        # Eliminar sede 2 sin romper la historia de hielo_ventas
        assert client.post(f"/clientes/{cid}/sedes/{s2['id']}/eliminar", follow_redirects=False).status_code == 303
        assert len(client.get(f"/api/clientes/{cid}/sedes").json()) == 1
        assert client.post(f"/clientes/{cid}/sedes/{s1['id']}/eliminar", follow_redirects=False).status_code == 303
        with database.db_session(seeded_env) as conn:
            vs_after = conn.execute("SELECT sede_id, sede_nombre FROM hielo_ventas WHERE id=?", (vs_id,)).fetchone()
            assert vs_after["sede_id"] is None
            assert vs_after["sede_nombre"] == "Sede Ancón Centro"


def test_v49_ui_ejecutiva_kpis_clickables_tabs_config_y_skins(seeded_env):
    """ERP v4.9.0: KPIs clickables con modal de detalle, toolbar compacta en /hielo,
    pestañas en /configuracion, sync compacto en /productos, header agrupado y 3 skins SaaS.
    """
    import app as erp_app
    import database
    from models import APP_VERSION

    assert APP_VERSION == "8.3.0"
    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")

        # Dashboard: KPIs clickables, modal detalle, rango desplegable y skins en menú usuario
        html_dash = client.get("/").text
        assert 'id="modal-dash-kpi"' in html_dash
        assert "kpi-card-clickable" in html_dash
        assert "abrirDashKpi(" in html_dash
        assert "Ver Cámara" not in html_dash
        assert "Exportar / Web" in html_dash
        assert "setErpSkin('slate')" in html_dash
        assert "setErpSkin('emerald')" in html_dash
        assert "Stock Congeladora 339L" in html_dash

        # Hielo: KPIs clickables, modal detalle, menú ⋯ y accesos preservados
        html_h = client.get("/hielo").text
        assert 'id="modal-hielo-kpi"' in html_h
        assert "abrirHieloKpi(" in html_h
        assert 'title="Más opciones"' in html_h
        assert 'id="modal-cierre-hielo"' in html_h
        assert "/hielo/export/csv?tipo=ventas" in html_h

        # Configuración: 4 pestañas instantáneas + deep-link por filtro de auditoría
        html_cfg = client.get("/configuracion").text
        for tab in ("lineas", "empresa", "usuarios", "auditoria"):
            assert f'data-cfg-tab="{tab}"' in html_cfg
            assert f'data-cfg-panel="{tab}"' in html_cfg
        assert "activarTabCfg('auditoria')" in client.get("/configuracion?modulo_filtro=hielo").text or "const hayFiltroAud = true;" in client.get("/configuracion?modulo_filtro=hielo").text

        # Productos: sync-web compacto desplegable + exportaciones intactas
        html_prod = client.get("/productos").text
        assert "Ver detalles y exportar" in html_prod
        assert "/productos/export/json" in html_prod
        assert 'id="modal-sds-producto"' in html_prod

        # CSS: skins SaaS y KPI clickable
        css = client.get("/static/styles.css").text
        assert 'body[data-erp-skin="slate"]' in css
        assert 'body[data-erp-skin="emerald"]' in css
        assert ".kpi-card-clickable" in css


def test_v50_mobile_anti_overflow_compacto_y_rendimiento(seeded_env):
    """ERP v5.0.0: anti-desborde móvil, popover responsive, nav móvil 5 accesos,
    wrappers de tabla dedicados y tuning de lectura SQLite (WAL + cache 16MB + mmap + busy_timeout).
    """
    import app as erp_app
    import database
    from models import APP_VERSION

    assert APP_VERSION == "8.3.0"
    with database.db_session(seeded_env) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert int(conn.execute("PRAGMA busy_timeout").fetchone()[0]) >= 15000
        assert abs(int(conn.execute("PRAGMA cache_size").fetchone()[0])) >= 16000
        assert int(conn.execute("PRAGMA mmap_size").fetchone()[0]) >= 67108864

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")

        html_dash = client.get("/").text
        assert 'id="sidebar-backdrop"' in html_dash
        assert 'rel="preconnect" href="https://cdn.jsdelivr.net"' in html_dash
        assert "fixed inset-x-3 top-14" in html_dash
        assert "Navegación rápida móvil" not in html_dash
        assert 'id="sidebar"' in html_dash

        css = client.get("/static/styles.css").text
        assert "overflow-x: clip" in css
        assert "@media (max-width: 640px)" in css
        assert "dialog.modal .modal-box" in css
        assert "body.erp-dark .bg-sky-50" in css

        html_h = client.get("/hielo").text
        assert "flex-col sm:flex-row sm:items-center justify-between gap-2.5 sm:gap-4" in html_h

        html_prod = client.get("/productos").text
        assert "overflow-x-auto -mx-1 px-1" in html_prod

        html_cli = client.get("/clientes").text
        assert "overflow-x-auto -mx-1 px-1" in html_cli


def test_v51_tailwind_compilado_tarjetas_moviles_y_skin_shadcn(seeded_env, monkeypatch):
    """ERP v5.1.0:
    1. Pipeline Tailwind+DaisyUI compilado localmente en Dockerfile multi-stage + fallback CDN en dev.
    2. Vistas de tarjetas móviles táctiles en /hielo para Pedidos Programados e Historial de Ventas.
    3. Skin ejecutivo 4 ('shadcn' / Pro) integrado en CSS, JS y selector visual.
    """
    import json
    from pathlib import Path
    import app as erp_app
    import database
    import routers.deps as deps
    from models import APP_VERSION

    assert APP_VERSION == "8.3.0"
    base_dir = Path(__file__).resolve().parent
    pkg = json.loads((base_dir / "package.json").read_text(encoding="utf-8"))
    assert "tailwindcss" in pkg["devDependencies"] and "daisyui" in pkg["devDependencies"]
    assert (base_dir / "tailwind.config.js").is_file()
    assert (base_dir / "static" / "input.css").is_file()
    df_txt = (base_dir / "Dockerfile").read_text(encoding="utf-8")
    assert "AS css-builder" in df_txt and "tailwind.min.css" in df_txt

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")

        # Fallback CDN cuando no existe static/tailwind.min.css en entorno local
        monkeypatch.setitem(deps.templates.env.globals, "has_compiled_css", lambda: False)
        html_cdn = client.get("/").text
        assert "cdn.tailwindcss.com" in html_cdn
        assert "setErpSkin('shadcn')" in html_cdn

        # Modo compilado (producción Docker): usa /static/tailwind.min.css sin cdn.tailwindcss.com
        monkeypatch.setitem(deps.templates.env.globals, "has_compiled_css", lambda: True)
        html_prod = client.get("/").text
        assert "/static/tailwind.min.css?v=8.3.0" in html_prod
        assert "cdn.tailwindcss.com" not in html_prod
        html_login = client.get("/login").text
        assert "/static/tailwind.min.css?v=8.3.0" in html_login
        assert "cdn.tailwindcss.com" not in html_login

        # Crear pedido PROGRAMADO y venta ENTREGADA para comprobar tarjetas móviles + tablas escritorio
        hoy = date.today().isoformat()
        per = hoy[:7]
        assert client.post("/hielo/ventas", data={
            "fecha": hoy, "producto": "ICE15KG", "cantidad": "8",
            "precio_unit": "3.50", "delivery_cobrado": "0",
            "modo_cliente": "varios", "cliente_nombre": "Clientes varios",
            "distrito": "Ancón", "medio_pago": "EFECTIVO",
            "estado_entrega": "PROGRAMADO", "fecha_entrega_programada": hoy, "periodo": per,
        }, follow_redirects=False).status_code == 303
        assert client.post("/hielo/ventas", data={
            "fecha": hoy, "producto": "ICE3KG", "cantidad": "4",
            "precio_unit": "6.50", "delivery_cobrado": "0",
            "modo_cliente": "varios", "cliente_nombre": "Clientes varios",
            "distrito": "Santa Rosa", "medio_pago": "YAPE_PLIN",
            "estado_entrega": "ENTREGADO", "periodo": per,
        }, follow_redirects=False).status_code == 303

        html_h = client.get(f"/hielo?periodo={per}").text
        assert 'id="cards-hielo-programados"' in html_h
        assert 'id="cards-hielo-ventas"' in html_h
        assert "hv-card hielo-mobile-card" in html_h
        assert "hidden md:block overflow-x-auto" in html_h

        css = client.get("/static/styles.css").text
        assert 'body[data-erp-skin="shadcn"]' in css
        assert ".hielo-mobile-card" in css


def test_v52_fix_pills_movil_y_botones_info_compactos(seeded_env):
    """ERP v5.2.0:
    1. :where(.pill) y :where(.cat-chip) tienen especificidad 0 para que 'hidden sm:inline-flex' oculte
       Preoperativo y ADMIN en móvil, evitando solapamientos sobre el ícono de modo oscuro.
    2. Pills dentro de tablas mantienen white-space: nowrap en móvil (sin colapsar a 1 letra vertical).
    3. Botoncito ⓘ (.erp-info-btn) y modal global #modal-info-ayuda compactan textos explicativos en módulos.
    """
    import app as erp_app
    import database
    from models import APP_VERSION

    assert APP_VERSION == "8.3.0"
    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")

        css = client.get("/static/styles.css").text
        assert ":where(.pill)" in css
        assert ":where(.cat-chip)" in css
        assert "table.table td :where(.pill)" in css
        assert ".erp-info-btn" in css

        html_dash = client.get("/").text
        assert 'id="modal-info-ayuda"' in html_dash
        assert "erp-info-btn" in html_dash
        assert "🚚 Rutas" in html_dash
        assert "abrirInfoAyuda(" in html_dash

        html_h = client.get("/hielo").text
        html_eq = client.get("/hielo?vista=equipos").text
        assert "Equipos de Frío, Costos y Simulador" in html_eq
        assert "erp-info-btn" in html_eq
        html_alm = client.get("/almacen").text
        assert "Reconciliar" in html_alm
        assert "Analizar notas" in html_alm
        assert "Tus ventas y gastos previos al inicio en enero" not in html_h.split("abrirInfoAyuda(")[0]

        for ruta in ("/configuracion", "/productos", "/calidad", "/backups"):
            r = client.get(ruta)
            assert r.status_code == 200, f"Falló {ruta}"
            assert "erp-info-btn" in r.text, f"Falta botón info en {ruta}"


def test_v53_pdf_whatsapp_boleta_factura_ruc_y_insumos_hielo(seeded_env):
    """Valida v5.3.0:
    1. PDFs reales (%PDF-1.4) para Nota de Pedido, Boleta, Factura y documentos comerciales.
    2. Emisión de Boleta/Factura desde Hielo con solicitud/validación de RUC 11 dígitos,
       aislada en PREOPERATIVO y vinculada a `ventas` en OPERATIVO.
    3. Consumo automático de insumos de empaque (bolsas + precintos) solo al ENTREGAR
       (incluyendo bonificación), reversión al pasar a PROGRAMADO / DEVOLVER_STOCK,
       conservación en MERMA y total aislamiento de `movimientos_inv`.
    """
    from datetime import date
    import app as erp_app
    import database
    import services
    from models import APP_VERSION

    assert APP_VERSION == "8.3.0"
    hoy = date.today().isoformat()

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('modo_operacion', 'PREOPERATIVO')")
            mov_inv_antes = conn.execute("SELECT COUNT(*) FROM movimientos_inv").fetchone()[0]
            ventas_of_antes = conn.execute("SELECT COUNT(*) FROM ventas").fetchone()[0]

        # 1. Cargar stock inicial de insumos (500 bolsas 1.5 kg + 500 precintos) con gasto automático
        r_comp = client.post("/hielo/insumos/movimiento", data={
            "fecha": hoy, "insumo_codigo": "BOLSA_15KG", "tipo": "COMPRA",
            "cantidad": "500", "costo_total": "90", "registrar_gasto": "1",
            "proveedor": "Plásticos Norte", "medio_pago": "EFECTIVO",
        }, follow_redirects=False)
        assert r_comp.status_code in (302, 303)
        r_comp2 = client.post("/hielo/insumos/movimiento", data={
            "fecha": hoy, "insumo_codigo": "PRECINTO_HIELO", "tipo": "COMPRA",
            "cantidad": "500", "costo_total": "20", "registrar_gasto": "0",
        }, follow_redirects=False)
        assert r_comp2.status_code in (302, 303)

        with database.db_session(seeded_env) as conn:
            g_ins = conn.execute(
                "SELECT categoria, monto FROM hielo_gastos WHERE descripcion LIKE '%Bolsa Hielo 1.5 kg%'"
            ).fetchone()
            assert g_ins and g_ins["categoria"] == "Bolsas y Precintos" and abs(g_ins["monto"] - 90.0) < 0.01

        # 2. Pedido PROGRAMADO NO descuenta insumos hasta entregar
        r_prog = client.post("/hielo/ventas", data={
            "fecha": hoy, "producto": "ICE15KG", "cantidad": "20", "precio_unit": "2.50",
            "bonificacion": "2", "cliente_nombre": "Bodega Sin RUC", "distrito": "Ancón",
            "medio_pago": "YAPE_PLIN", "pagado": "20", "estado_entrega": "PROGRAMADO",
            "fecha_entrega_programada": hoy,
        }, follow_redirects=False)
        assert r_prog.status_code in (302, 303)
        assert "last_venta_id=" in r_prog.headers["location"]
        vid_prog = int(r_prog.headers["location"].split("last_venta_id=")[1].split("&")[0])

        with database.db_session(seeded_env) as conn:
            b15 = conn.execute("SELECT stock_actual FROM hielo_insumos WHERE codigo='BOLSA_15KG'").fetchone()[0]
            prec = conn.execute("SELECT stock_actual FROM hielo_insumos WHERE codigo='PRECINTO_HIELO'").fetchone()[0]
            assert b15 == 500.0 and prec == 500.0, f"PROGRAMADO no debe descontar: b15={b15}, prec={prec}"

        # Banner post-pedido visible
        html_banner = client.get(f"/hielo?last_venta_id={vid_prog}").text
        assert "Enviar PDF WA" in html_banner
        assert f"/hielo/ventas/{vid_prog}/pdf" in html_banner
        assert "Insumos de Empaque de Hielo" in html_banner

        # 3. Entregar pedido -> descuenta 20 + 2 bono = 22 bolsas y 22 precintos
        r_ent = client.post(f"/hielo/ventas/{vid_prog}/entregar", data={
            "fecha_entrega": hoy, "monto_cobrar": "30", "medio_pago": "EFECTIVO",
        }, follow_redirects=False)
        assert r_ent.status_code in (302, 303)
        with database.db_session(seeded_env) as conn:
            b15 = conn.execute("SELECT stock_actual FROM hielo_insumos WHERE codigo='BOLSA_15KG'").fetchone()[0]
            prec = conn.execute("SELECT stock_actual FROM hielo_insumos WHERE codigo='PRECINTO_HIELO'").fetchone()[0]
            assert b15 == 478.0 and prec == 478.0

        # 4. PDF real para NOTA, BOLETA, FACTURA
        for fmt in ("NOTA", "BOLETA", "FACTURA"):
            r_pdf = client.get(f"/hielo/ventas/{vid_prog}/pdf?formato={fmt}")
            assert r_pdf.status_code == 200
            assert r_pdf.headers["content-type"].startswith("application/pdf")
            assert r_pdf.headers.get("x-content-type-options") == "nosniff"
            assert r_pdf.content.startswith(b"%PDF-1.4")
            assert len(r_pdf.content) > 600
        r_dl = client.get(f"/hielo/ventas/{vid_prog}/pdf?formato=NOTA&download=1")
        assert "attachment;" in r_dl.headers.get("content-disposition", "")

        # Vista ticket con compartir PDF por WhatsApp y botón Emitir Boleta/Factura
        r_tk = client.get(f"/hielo/ventas/{vid_prog}/ticket?formato=FACTURA")
        assert r_tk.status_code == 200
        assert "compartirPdfWhatsApp(" in r_tk.text
        assert "Emitir Boleta / Factura" in r_tk.text

        # 5. Factura SIN RUC debe fallar con error; CON RUC válido guarda en cliente y venta (aislado en PREOP)
        r_f_bad = client.post(f"/hielo/ventas/{vid_prog}/emitir-comprobante", data={
            "tipo_doc": "01", "ruc": "123", "razon_social": "Bodega Test SAC",
        }, follow_redirects=False)
        assert r_f_bad.status_code in (302, 303)
        assert "err=" in r_f_bad.headers["location"]

        r_f_ok = client.post(f"/hielo/ventas/{vid_prog}/emitir-comprobante", data={
            "tipo_doc": "01", "ruc": "20512345678", "razon_social": "Bodega Test SAC",
            "direccion": "Av. Prueba 123, Ancón",
        }, follow_redirects=False)
        assert r_f_ok.status_code in (302, 303)
        assert "formato=FACTURA" in r_f_ok.headers["location"]

        with database.db_session(seeded_env) as conn:
            hv = conn.execute("SELECT dni, tipo_comprobante, venta_oficial_id, cliente_id FROM hielo_ventas WHERE id=?", (vid_prog,)).fetchone()
            assert hv["dni"] == "20512345678"
            assert hv["tipo_comprobante"] == "FACTURA"
            assert hv["venta_oficial_id"] is None  # Sigue aislado en PREOPERATIVO
            cli = conn.execute("SELECT doc_tipo, doc_num, nombre FROM clientes WHERE id=?", (hv["cliente_id"],)).fetchone()
            assert cli["doc_tipo"] == "6" and cli["doc_num"] == "20512345678" and cli["nombre"] == "Bodega Test SAC"
            assert conn.execute("SELECT COUNT(*) FROM ventas").fetchone()[0] == ventas_of_antes

        # 6. Revertir a PROGRAMADO restaura insumos; volver a entregar descuenta; anular MERMA mantiene consumidos
        client.post(f"/hielo/ventas/{vid_prog}/marcar-programado", data={}, follow_redirects=False)
        with database.db_session(seeded_env) as conn:
            assert conn.execute("SELECT stock_actual FROM hielo_insumos WHERE codigo='BOLSA_15KG'").fetchone()[0] == 500.0
        client.post(f"/hielo/ventas/{vid_prog}/entregar", data={"fecha_entrega": hoy, "monto_cobrar": "0"}, follow_redirects=False)
        client.post(f"/hielo/ventas/{vid_prog}/anular", data={"motivo": "Se derritió", "destino_devolucion": "MERMA"}, follow_redirects=False)
        with database.db_session(seeded_env) as conn:
            assert conn.execute("SELECT stock_actual FROM hielo_insumos WHERE codigo='BOLSA_15KG'").fetchone()[0] == 478.0
            # Inventario unificado v8.0: hielo_insumos y items coinciden exactamente tras anular MERMA
            assert conn.execute("SELECT stock FROM items WHERE codigo='BOLSA_15KG'").fetchone()[0] == 478.0

        # 7. En modo OPERATIVO emitir Factura sí crea comprobante oficial vinculado y su PDF comercial
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('modo_operacion', 'OPERATIVO')")
            vid_op = services.crear_venta_hielo(
                conn, fecha=hoy, cliente_nombre="Restaurante Marino SAC", telefono="987654321",
                distrito="Ancón", producto="ICE3KG", cantidad=10, precio_unit=4.0,
                dni="20601234567", medio_pago="EFECTIVO", pagado=40.0,
            )
            res_of = services.emitir_comprobante_desde_hielo(
                conn, vid_op, "01", ruc="20601234567", razon_social="Restaurante Marino SAC",
            )
            assert res_of["es_oficial"] is True
            assert res_of["venta_oficial_id"] is not None
            of_id = res_of["venta_oficial_id"]
            # Verifica consumo ICE3KG: 10 bolsas 3kg + 10 precintos
            assert conn.execute("SELECT stock_actual FROM hielo_insumos WHERE codigo='BOLSA_3KG'").fetchone()[0] == -10.0

        r_of_pdf = client.get(f"/comprobantes/venta/{of_id}/pdf")
        assert r_of_pdf.status_code == 200 and r_of_pdf.content.startswith(b"%PDF-1.4")
        r_of_html = client.get(f"/comprobantes/venta/{of_id}")
        assert r_of_html.status_code == 200 and "PDF WhatsApp" in r_of_html.text and "compartirImagenWhatsApp(" in r_of_html.text

        # PDF de cotización si existe alguna en seed
        with database.db_session(seeded_env) as conn:
            q_row = conn.execute("SELECT id FROM cotizaciones LIMIT 1").fetchone()
            qid = q_row["id"] if q_row else None
        if qid:
            r_qpdf = client.get(f"/comprobantes/cotizacion/{qid}/pdf")
            assert r_qpdf.status_code == 200 and r_qpdf.content.startswith(b"%PDF-1.4")

        # 8. Código mensual YYYYMM-00000# y métodos de pago editables (Yape / Plin / Cuenta Bancaria)
        cod_np_esperado = f"{hoy.replace('-', '')[:6]}-{vid_prog:06d}"
        r_np_pdf = client.get(f"/hielo/ventas/{vid_prog}/pdf?formato=NOTA&download=1")
        assert r_np_pdf.status_code == 200
        assert f'filename="NotaPedido_{cod_np_esperado}.pdf"' in r_np_pdf.headers.get("content-disposition", "")
        assert cod_np_esperado.encode("latin-1") in r_np_pdf.content
        assert b"950 156 536" in r_np_pdf.content
        assert b"930 341 213" in r_np_pdf.content

        r_np_tk = client.get(f"/hielo/ventas/{vid_prog}/ticket?formato=NOTA")
        assert r_np_tk.status_code == 200
        assert cod_np_esperado in r_np_tk.text
        assert "950 156 536" in r_np_tk.text
        assert "930 341 213" in r_np_tk.text

        # Editar métodos de pago desde /hielo/metodos-pago agregando cuenta bancaria
        r_mp = client.post("/hielo/metodos-pago", data={
            "pago_yape_numero": "950156536",
            "pago_yape_titular": "Piero Rondan",
            "pago_plin_numero": "930341213",
            "pago_plin_titular": "Cristian Del Rio",
            "pago_banco_nombre": "BCP",
            "pago_banco_cuenta": "191-12345678-0-99",
            "pago_banco_cci": "00219111234567809950",
            "pago_banco_titular": "C&P Hidroservicios",
            "periodo": hoy[:7],
            "fase": "TODOS",
        }, follow_redirects=False)
        assert r_mp.status_code in (302, 303)
        r_np_pdf2 = client.get(f"/hielo/ventas/{vid_prog}/pdf?formato=NOTA")
        assert b"191-12345678-0-99" in r_np_pdf2.content
        assert b"00219111234567809950" in r_np_pdf2.content
        assert b"BCP" in r_np_pdf2.content
        r_np_tk2 = client.get(f"/hielo/ventas/{vid_prog}/ticket?formato=NOTA")
        assert "191-12345678-0-99" in r_np_tk2.text
        assert "Piero Rondan" in r_np_tk2.text
        with database.db_session(seeded_env) as conn:
            cta_cfg = conn.execute("SELECT valor FROM config WHERE clave='doc_cuentas_pago'").fetchone()[0]
            assert "191-12345678-0-99" in cta_cfg

        # Editar desde /configuracion/empresa con pago_metodos_present=1
        r_cfg = client.post("/configuracion/empresa", data={
            "nombre_comercial": "ACQUA Nova",
            "razon_social": "C&P HIDROSERVICIOS S.A.C.",
            "ruc": "20617024960",
            "registro_sanitario": "DIGESA P1234526N-NAAQUA",
            "telefono": "981190707",
            "pago_metodos_present": "1",
            "pago_yape_numero": "950156536",
            "pago_yape_titular": "Piero Rondan",
            "pago_plin_numero": "930341213",
            "pago_plin_titular": "",
            "pago_banco_nombre": "Interbank",
            "pago_banco_cuenta": "200-300400500",
            "pago_banco_cci": "",
            "pago_banco_titular": "",
        }, follow_redirects=False)
        assert r_cfg.status_code in (302, 303)
        with database.db_session(seeded_env) as conn:
            assert conn.execute("SELECT valor FROM config WHERE clave='pago_banco_nombre'").fetchone()[0] == "Interbank"
            assert conn.execute("SELECT valor FROM config WHERE clave='pago_banco_cuenta'").fetchone()[0] == "200-300400500"
            assert "200-300400500" in conn.execute("SELECT valor FROM config WHERE clave='doc_cuentas_pago'").fetchone()[0]

        # 9. Endpoints doc-data para renderizar y compartir imagen PNG por WhatsApp
        for fmt, esp_igv in (("NOTA", False), ("BOLETA", True), ("FACTURA", True)):
            r_dd = client.get(f"/api/hielo/ventas/{vid_prog}/doc-data?formato={fmt}")
            assert r_dd.status_code == 200
            dd = r_dd.json()
            assert dd["mostrar_igv"] is esp_igv
            assert cod_np_esperado in dd["codigo_doc"]
            assert len(dd["items"]) >= 1
            assert len(dd["metodos_pago"]) >= 2

        r_dd_of = client.get(f"/api/comprobantes/venta/{of_id}/doc-data")
        assert r_dd_of.status_code == 200
        dd_of = r_dd_of.json()
        assert dd_of["mostrar_igv"] is True and len(dd_of["items"]) >= 1 and len(dd_of["metodos_pago"]) >= 1

        if qid:
            r_dd_q = client.get(f"/api/comprobantes/cotizacion/{qid}/doc-data")
            assert r_dd_q.status_code == 200
            dd_q = r_dd_q.json()
            assert dd_q["estado_badge"] == "COTIZACION" and len(dd_q["items"]) >= 1

        assert "compartirImagenWhatsApp(" in client.get(f"/hielo/ventas/{vid_prog}/ticket").text
        assert "compartirImagenWhatsApp(" in client.get(f"/hielo?last_venta_id={vid_prog}").text
        app_js = client.get("/static/app.js").text
        assert "function compartirImagenWhatsApp(" in app_js
        assert "function renderizarDocDataAPngBlob(" in app_js


def test_v60_erp_unificado_fases_consolidado_y_punto_restauracion(seeded_env):
    """Valida v6.0.0:
    1. Punto de restauración automático creado al migrar una BD existente.
    2. Blindaje SUNAT: compras/ventas PREOPERATIVO jamás aparecen en PLE ni F.621.
    3. Consolidado unificado sin doble conteo entre hielo_ventas/hielo_gastos y ventas/compras.
    4. Rutas unificadas (/pedidos, /, /flujo-caja, /compras) y Hub Comercial compartido.
    """
    from datetime import date
    import app as erp_app
    import database
    import services
    import sunat_exporter
    from models import APP_VERSION

    assert APP_VERSION == "8.3.0"
    hoy = date.today().isoformat()
    anio = int(hoy[:4])
    per_iso = hoy[:7]
    per_ym = per_iso.replace("-", "")

    # 1. Simular migración desde BD previa con datos -> debe crear punto de restauración automático
    with database.db_session(seeded_env) as conn:
        conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('migracion_v60_unificado', '0')")
        conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('punto_restauracion_v60', '')")
        conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")
    database.init_db(seeded_env)

    with database.db_session(seeded_env) as conn:
        pr_name = conn.execute("SELECT valor FROM config WHERE clave='punto_restauracion_v60'").fetchone()[0]
        assert pr_name and "pre_fusion_v60" in pr_name and pr_name.endswith(".db")
        assert (database.BACKUPS_DIR / pr_name).exists()

        # 2. Compra PREOPERATIVO NO debe aparecer en RCE PLE 8.1 ni en F.621; OPERATIVO sí
        cid_pre = services.crear_compra(conn, {
            "fecha": hoy, "tipo_doc": "01", "serie": "F900", "numero": "1",
            "prov_doc_tipo": "6", "prov_doc_num": "20555666777", "prov_nombre": "Proveedor Preop",
            "categoria": "COGS - Electricidad de planta", "descripcion": "Luz preoperativa",
            "moneda": "PEN", "total": 118.0, "afecto_igv": True, "medio_pago": "EFECTIVO",
            "cumple_requisitos": True, "periodo_contable": "PREOPERATIVO",
        })
        cid_op = services.crear_compra(conn, {
            "fecha": hoy, "tipo_doc": "01", "serie": "F901", "numero": "2",
            "prov_doc_tipo": "6", "prov_doc_num": "20555666778", "prov_nombre": "Proveedor Operativo",
            "categoria": "COGS - Electricidad de planta", "descripcion": "Luz operativa",
            "moneda": "PEN", "total": 236.0, "afecto_igv": True, "medio_pago": "TRANSFERENCIA",
            "cumple_requisitos": True, "periodo_contable": "OPERATIVO",
        })
        assert cid_pre > 0 and cid_op > 0

        _, rce_txt, _ = sunat_exporter.generar_rce_ple8_1(conn, per_ym)
        assert "F900" not in rce_txt
        assert "F901" in rce_txt

        # 3. Consolidado unificado sin doble conteo al pasar una venta hielo a oficial
        conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('modo_operacion', 'PREOPERATIVO')")
        services.crear_venta_hielo(
            conn, fecha=hoy, cliente_nombre="Cliente Preop", telefono="999111222",
            distrito="Ancón", producto="ICE15KG", cantidad=10, precio_unit=2.50,
            medio_pago="EFECTIVO", pagado=25.0,
        )
        services.crear_gasto_hielo(
            conn, fecha=hoy, categoria="Bolsas y Precintos", descripcion="Gasto preop hielo",
            monto=10.0, medio_pago="EFECTIVO",
        )
        conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('modo_operacion', 'OPERATIVO')")
        vid_hv_op = services.crear_venta_hielo(
            conn, fecha=hoy, cliente_nombre="Cliente Oper Fact", telefono="999333444",
            distrito="Ancón", producto="ICE3KG", cantidad=10, precio_unit=4.0,
            dni="20609998887", medio_pago="EFECTIVO", pagado=40.0,
        )
        res_of = services.emitir_comprobante_desde_hielo(
            conn, vid_hv_op, "01", ruc="20609998887", razon_social="Cliente Oper Fact SAC",
        )
        assert res_of["es_oficial"] is True

        cons_pre = services.resumen_consolidado_negocio(conn, anio=anio, mes=per_iso, fase="PREOPERATIVO")
        assert abs(cons_pre["totales_periodo"]["ventas"] - 25.0) < 0.01
        assert abs(cons_pre["totales_periodo"]["gastos"] - 128.0) < 0.01  # 118 compra preop + 10 gasto rápido

        cons_all = services.resumen_consolidado_negocio(conn, anio=anio, mes=per_iso, fase="TODOS")
        # La venta de S/ 40 convertida a oficial debe contarse UNA sola vez (no 80)
        assert cons_all["totales_periodo"]["ventas"] >= 65.0
        cons_op_solo = services.resumen_consolidado_negocio(conn, anio=anio, mes=per_iso, fase="OPERATIVO")
        # Diferencia entre TODOS y PREOPERATIVO debe coincidir exactamente con OPERATIVO
        assert abs((cons_all["totales_periodo"]["ventas"] - cons_pre["totales_periodo"]["ventas"]) - cons_op_solo["totales_periodo"]["ventas"]) < 0.01
        assert abs((cons_all["totales_periodo"]["cobrado"] - cons_pre["totales_periodo"]["cobrado"]) - cons_op_solo["totales_periodo"]["cobrado"]) < 0.01

    # 4. Verificar rutas unificadas, Hub Comercial y tarjeta de Punto de Restauración en /backups
    with TestClient(erp_app.app, base_url="https://testserver") as client:
        for ruta in ("/", "/?fase=PREOPERATIVO", "/?fase=OPERATIVO", "/pedidos", "/flujo-caja?fase=TODOS", "/flujo-caja?fase=PREOPERATIVO", "/compras?fase=PREOPERATIVO"):
            r = client.get(ruta)
            assert r.status_code == 200, f"Falló {ruta}"

        for ruta_hub in ("/pedidos", "/ventas", "/cotizaciones", "/comprobantes"):
            html_hub = client.get(ruta_hub).text
            assert 'aria-label="Flujo comercial"' in html_hub, f"Falta Hub Comercial en {ruta_hub}"
            assert "🧾 Ventas" in html_hub

        html_bk = client.get("/backups").text
        assert "Punto de Restauración Pre-Fusión ERP v6.0" in html_bk
        assert pr_name in html_bk


def test_v61_menu_unico_y_bom_insumos_multiproducto(seeded_env):
    """Valida v6.1.0:
    1. Menú único (sin barra inferior móvil) en /, /pedidos e /inventario.
    2. Materiales de hielo (BOLSA_15KG, BOLSA_3KG, PRECINTO_HIELO) en `items` y `producto_bom`.
    3. Producto futuro + insumo nuevo + receta BOM editable desde /inventario/bom/guardar.
    4. Compras/ingresos de insumos suman al Kardex (corrigiendo saldo negativo previo) y sincronizan hielo_insumos.
    5. Venta oficial de ICE15KG y producto futuro descuenta BOM (con bonificación) y anular_venta lo restaura.
    6. capacidad_bom_productos detecta unidades posibles e insumo limitante.
    """
    from datetime import date
    import app as erp_app
    import database
    import services
    from models import APP_VERSION, VentaIn, VentaItemIn

    assert APP_VERSION == "8.3.0"
    hoy = date.today().isoformat()

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")
            # Verificar semilla de materiales de hielo en items y producto_bom
            for cod in ("BOLSA_15KG", "BOLSA_3KG", "PRECINTO_HIELO"):
                assert conn.execute("SELECT 1 FROM items WHERE codigo=?", (cod,)).fetchone() is not None
            bom_ice15 = dict(services.bom_de_producto(conn, "ICE15KG"))
            assert bom_ice15.get("BOLSA_15KG") == 1.0 and bom_ice15.get("PRECINTO_HIELO") == 1.0

            # Crear producto futuro (Filtro de sedimentos) y tarifa
            conn.execute(
                "INSERT OR IGNORE INTO productos(codigo,nombre,litros,producible,cuenta_bidones,requiere_lote,activo,orden,sku,categoria,origen_producto) "
                "VALUES ('FILT_SED','Filtro Sedimentos 20\"',0,0,0,0,1,20,'AQN-FLT-20','FILTROS','REVENTA')"
            )
            conn.execute(
                "INSERT INTO tarifas(producto, min_qty, max_qty, precio, bonificacion_unidades, bonificacion_producto) "
                "VALUES ('FILT_SED', 1, NULL, 35.0, 0, '')"
            )

        # 1. Menú único sin barra inferior móvil
        for ruta in ("/", "/pedidos", "/inventario"):
            html = client.get(ruta).text
            assert "Navegación rápida móvil" not in html, f"Barra inferior encontrada en {ruta}"
            assert 'id="sidebar"' in html

        # 2. Crear insumo nuevo CAJA_FILT y configurar BOM para FILT_SED
        assert client.post("/inventario/item/guardar", data={
            "codigo": "CAJA_FILT", "nombre": "Caja empaque filtro", "tipo": "ENVASE",
            "unidad": "und", "stock_minimo": "10", "stock": "0", "costo_promedio": "1.50", "cuenta_pcge": "2611",
        }, follow_redirects=False).status_code == 303
        assert client.post("/inventario/bom/guardar", data={
            "producto_codigo": "FILT_SED", "item_codigo": "CAJA_FILT", "cantidad": "2",
        }, follow_redirects=False).status_code == 303

        # 3. Venta antes de comprar (saldo negativo permitido en BOM) + compra posterior (bugfix inv_ingreso)
        with database.db_session(seeded_env) as conn:
            cid = conn.execute("SELECT id FROM clientes LIMIT 1").fetchone()[0]
            vid_flt = services.crear_venta(conn, VentaIn(
                fecha=hoy, tipo_doc="03", cliente_id=cid, medio_pago="EFECTIVO",
                items=[VentaItemIn(producto="FILT_SED", cantidad=3)],
            ))
            # 3 filtros * 2 cajas = -6
            assert conn.execute("SELECT stock FROM items WHERE codigo='CAJA_FILT'").fetchone()[0] == -6.0
            caja_id = conn.execute("SELECT id FROM items WHERE codigo='CAJA_FILT'").fetchone()[0]
            b15_id = conn.execute("SELECT id FROM items WHERE codigo='BOLSA_15KG'").fetchone()[0]

        # Ingresar 20 cajas -> debe quedar 14 (-6 + 20), NO 20 (bugfix inv_ingreso)
        assert client.post("/inventario/ingreso", data={
            "item_id": str(caja_id), "fecha": hoy, "cantidad": "20", "costo_total": "30",
            "referencia": "Compra cajas",
        }, follow_redirects=False).status_code == 303
        # Ingresar 100 bolsas 1.5 kg desde /inventario/ingreso -> sincroniza también hielo_insumos
        assert client.post("/inventario/ingreso", data={
            "item_id": str(b15_id), "fecha": hoy, "cantidad": "100", "costo_total": "18",
            "referencia": "Compra bolsas 1.5kg", "registrar_gasto": "1",
        }, follow_redirects=False).status_code == 303

        with database.db_session(seeded_env) as conn:
            assert conn.execute("SELECT stock FROM items WHERE codigo='CAJA_FILT'").fetchone()[0] == 14.0
            assert conn.execute("SELECT stock FROM items WHERE codigo='BOLSA_15KG'").fetchone()[0] == 100.0
            assert conn.execute("SELECT stock_actual FROM hielo_insumos WHERE codigo='BOLSA_15KG'").fetchone()[0] == 100.0

            # Capacidad BOM de FILT_SED: 14 / 2 = 7 unidades
            caps = {c["producto_codigo"]: c for c in services.capacidad_bom_productos(conn)}
            assert caps["FILT_SED"]["unidades_posibles"] == 7
            assert caps["FILT_SED"]["insumo_limitante_cod"] == "CAJA_FILT"

            # Venta de ICE15KG (10 u.) descuenta 10 BOLSA_15KG y 10 PRECINTO_HIELO; anular restaura
            vid_h = services.crear_venta(conn, VentaIn(
                fecha=hoy, tipo_doc="03", cliente_id=cid, medio_pago="EFECTIVO",
                items=[VentaItemIn(producto="ICE15KG", cantidad=10, precio_manual=2.50)],
            ))
            assert conn.execute("SELECT stock FROM items WHERE codigo='BOLSA_15KG'").fetchone()[0] == 90.0
            assert conn.execute("SELECT stock FROM items WHERE codigo='PRECINTO_HIELO'").fetchone()[0] == -10.0

            services.anular_venta(conn, vid_h)
            assert conn.execute("SELECT stock FROM items WHERE codigo='BOLSA_15KG'").fetchone()[0] == 100.0
            assert conn.execute("SELECT stock FROM items WHERE codigo='PRECINTO_HIELO'").fetchone()[0] == 0.0

            # Anular venta FILT_SED restaura 6 cajas -> 20
            services.anular_venta(conn, vid_flt)
            assert conn.execute("SELECT stock FROM items WHERE codigo='CAJA_FILT'").fetchone()[0] == 20.0

        # 4. Verificar UI rediseñada de /inventario
        html_inv = client.get("/inventario").text
        assert "Capacidad Estimada según Stock de Insumos" in html_inv
        assert "FILT_SED" in html_inv
        assert "BOLSA_15KG" in html_inv
        assert html_inv.count('id="modal-nuevo-bom"') == 1
        assert html_inv.count('id="modal-ajuste-inv"') == 1
        assert 'id="modal-ingreso-inv"' in html_inv


def test_v62_modulos_compactos_tarjetas_y_detalle_ampliable(seeded_env):
    """Valida v6.2.0:
    1. Barra lateral consolidada en exactamente 6 módulos (2 grupos) sin barra inferior móvil.
    2. Modal global #modal-detalle-registro y utilidades XSS-safe en app.js / styles.css.
    3. Hubs compactos (.erp-hub-bar) y enlace a Catálogo y Web dentro del Hub Clientes y Reparto.
    4. /pedidos (/hielo): 4 KPIs compactos conservando 'Hoy 1.5 kg', 'Hoy 3 kg', 'Prom ',
       'Congeladora 339L', y handlers abrirDetalleVentaHielo/GastoHielo/StockHielo.
    5. Click-para-ampliar (.erp-row-clickable + abrirDetalle...) en /ventas, /compras,
       /inventario, /flujo-caja y /clientes.
    """
    import re
    import app as erp_app
    import database
    from models import APP_VERSION

    assert APP_VERSION == "8.3.0"

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        from datetime import date as _d
        _hoy = _d.today().isoformat()
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")
            conn.execute(
                "INSERT INTO hielo_ventas(fecha, cliente_nombre, producto, cantidad, precio_unit, subtotal, total, medio_pago, pagado, estado_pago) "
                "VALUES (?, 'Cliente Demo v62', 'ICE15KG', 5, 3.5, 17.5, 17.5, 'EFECTIVO', 17.5, 'PAGADO')",
                (_hoy,),
            )
            conn.execute(
                "INSERT INTO hielo_gastos(fecha, categoria, descripcion, monto, medio_pago) "
                "VALUES (?, 'Bolsas y Precintos', 'Gasto Demo v62', 12.0, 'EFECTIVO')",
                (_hoy,),
            )
            conn.execute(
                "INSERT INTO hielo_stock_mov(fecha, producto, tipo, cantidad, ubicacion, notas) "
                "VALUES (?, 'ICE15KG', 'PRODUCCION', 10, 'CONGELADORA', 'Lote Demo v62')",
                (_hoy,),
            )

        # 1. Sidebar consolidado a 6 módulos en 2 grupos
        html_dash = client.get("/").text
        assert "Navegación rápida móvil" not in html_dash
        assert html_dash.count("data-sidebar-group=") == 2
        m_nav = re.search(r'<aside id="sidebar".*?<nav[^>]*>(.*?)</nav>', html_dash, re.S)
        assert m_nav is not None
        nav_links = re.findall(r'<a href="[^"]+"', m_nav.group(1))
        assert len(nav_links) == 6, f"Esperados 6 módulos en sidebar, hay {len(nav_links)}: {nav_links}"
        assert 'id="modal-detalle-registro"' in html_dash
        assert "abrirDetalleResumenDash(" in html_dash

        # 2. Assets estáticos v6.2.0
        app_js = client.get(f"/static/app.js?v={APP_VERSION}").text
        assert "function abrirDetalleRegistro(" in app_js
        assert "function shouldIgnoreRowClick(" in app_js
        styles_css = client.get(f"/static/styles.css?v={APP_VERSION}").text
        assert ".erp-hub-bar" in styles_css
        assert ".erp-row-clickable" in styles_css

        # 3. /pedidos y /hielo: 4 KPIs compactos + detalle ampliable
        html_h = client.get("/pedidos").text
        assert "erp-hub-bar" in html_h
        assert "🧾 Ventas" in html_h
        assert "Hoy 1.5 kg" in html_h
        assert "Hoy 3 kg" in html_h
        assert "Prom " in html_h
        assert "Congeladora 339L" in html_h
        assert "abrirHieloKpi('hoy')" in html_h
        assert "abrirHieloKpi('stock')" in html_h
        assert "function abrirDetalleVentaHielo(" in html_h
        assert "function abrirDetalleGastoHielo(" in html_h
        assert "function abrirDetalleStockHielo(" in html_h
        assert "erp-row-clickable" in html_h

        # 4. /productos incluye Hub Sistema con Productos y Web
        html_prod = client.get("/productos").text
        assert "Hub Sistema" in html_prod
        assert "🏷️ Productos y Web" in html_prod

        # 5. Click-para-ampliar en módulos principales
        for ruta, marker in (
            ("/ventas", "function abrirDetalleVentaOficial("),
            ("/compras", "function abrirDetalleCompra("),
            ("/inventario", "function abrirDetalleInsumo("),
            ("/flujo-caja", "function abrirDetalleMesFlujo("),
            ("/clientes", "function abrirDetalleCliente("),
        ):
            r = client.get(ruta)
            assert r.status_code == 200, f"Falló {ruta}"
            assert marker in r.text, f"Falta {marker} en {ruta}"


def test_v63_detalle_universal_y_bom_bidireccional(seeded_env):
    """Valida v6.3.0:
    1. Sincronización bidireccional guardar_bom_hielo -> producto_bom (upsert y borrado en 0).
    2. listar_insumos_hielo devuelve capacidad_empaque (unidades_posibles, insumo_limitante).
    3. Detalle al clic en /productos (incl. PRODS_BOM_MAP + enlace /inventario?bom_prod=),
       /hielo (abrirDetalleInsumoHielo + capacidad_empaque), /cotizaciones, /comprobantes,
       /produccion y /logistica.
    4. /inventario lee ?bom_prod= y abre modal BOM preseleccionado.
    """
    from datetime import date
    import app as erp_app
    import database
    import services
    from models import APP_VERSION

    assert APP_VERSION == "8.3.0"
    hoy = date.today().isoformat()

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")
            # Registrar compras de insumos de hielo para verificar capacidad_empaque
            services.registrar_mov_insumo_hielo(conn, hoy, "BOLSA_15KG", "COMPRA", 120, costo_total=24.0)
            services.registrar_mov_insumo_hielo(conn, hoy, "PRECINTO_HIELO", "COMPRA", 80, costo_total=4.0)
            services.registrar_mov_insumo_hielo(conn, hoy, "BOLSA_3KG", "COMPRA", 30, costo_total=9.0)

            ins = services.listar_insumos_hielo(conn)
            caps = {c["producto_codigo"]: c for c in ins["capacidad_empaque"]}
            # ICE15KG tiene 120 bolsas y 80 precintos -> limitado por precintos (80)
            assert caps["ICE15KG"]["unidades_posibles"] == 80
            assert "Precinto" in caps["ICE15KG"]["insumo_limitante"]
            # ICE3KG tiene 30 bolsas y 80 precintos -> limitado por bolsa 3kg (30) -> BAJO
            assert caps["ICE3KG"]["unidades_posibles"] == 30
            assert caps["ICE3KG"]["estado"] == "BAJO"

            # Sincronización bidireccional guardar_bom_hielo -> producto_bom
            services.guardar_bom_hielo(conn, "ICE15KG", "PRECINTO_HIELO", 2.0)
            pb = conn.execute(
                "SELECT cantidad FROM producto_bom WHERE producto_codigo='ICE15KG' AND item_codigo='PRECINTO_HIELO'"
            ).fetchone()
            assert pb is not None and pb["cantidad"] == 2.0
            # Con 2 precintos por bolsa y 80 precintos -> 40 bolsas posibles
            caps2 = {c["producto_codigo"]: c for c in services.listar_insumos_hielo(conn)["capacidad_empaque"]}
            assert caps2["ICE15KG"]["unidades_posibles"] == 40
            # Restaurar a 1.0 y probar borrado con 0
            services.guardar_bom_hielo(conn, "ICE15KG", "PRECINTO_HIELO", 0.0)
            assert conn.execute(
                "SELECT 1 FROM producto_bom WHERE producto_codigo='ICE15KG' AND item_codigo='PRECINTO_HIELO'"
            ).fetchone() is None
            services.guardar_bom_hielo(conn, "ICE15KG", "PRECINTO_HIELO", 1.0)

        html_h = client.get("/hielo").text
        assert "Capacidad de empaque:" in html_h
        assert "function abrirDetalleInsumoHielo(" in html_h

        html_p = client.get("/productos").text
        assert "PRODS_BOM_MAP" in html_p
        assert "function abrirDetalleProducto(" in html_p
        assert "/inventario?bom_prod=" in html_p

        html_inv = client.get("/inventario").text
        assert "bom_prod" in html_inv and "abrirNuevoBom(bomProd)" in html_inv

        for ruta, marker in (
            ("/cotizaciones", "function abrirDetalleCotizacion("),
            ("/comprobantes", "function abrirDetalleCompVenta("),
            ("/produccion", "function abrirDetalleLote("),
            ("/logistica", "function abrirDetalleHojaRuta("),
        ):
            r = client.get(ruta)
            assert r.status_code == 200, f"Falló {ruta}"
            assert marker in r.text, f"Falta {marker} en {ruta}"


def test_v631_acceso_produccion_y_dropdowns_movil(seeded_env):
    """Valida v6.3.1:
    1. Enlace 'Producción e Inventario' del menú lateral apunta a /inventario (no /hielo#kardex)
       y no muestra la etiqueta confusa 'En pausa'.
    2. /produccion responde 200 y muestra el chip discreto 'Planta OI en pausa' cuando corresponde.
    3. /hielo incluye acceso directo a /inventario dentro de Kardex e Insumos.
    4. Dropdowns anti-desborde (posicionarDropdownSeguro + max-width: calc(100vw - 16px)).
    5. Buscadores responsive en /ventas y /cotizaciones.
    """
    import re
    import app as erp_app
    import database
    from models import APP_VERSION

    assert APP_VERSION == "8.3.0"

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")

        html_dash = client.get("/").text
        m_nav = re.search(r'<aside id="sidebar".*?<nav[^>]*>(.*?)</nav>', html_dash, re.S)
        assert m_nav is not None
        nav_html = m_nav.group(1)
        assert 'href="/almacen"' in nav_html
        assert 'href="/hielo#kardex"' not in nav_html
        assert "En pausa" not in nav_html
        assert len(re.findall(r'<a href="[^"]+"', nav_html)) == 6

        html_inv = client.get("/inventario").text
        assert "📦 Almacén Unificado" in html_inv
        assert 'href="/hielo#kardex"' in html_inv
        html_cfg_links = client.get("/configuracion").text
        assert 'href="/produccion"' in html_cfg_links
        assert 'href="/calidad"' in html_cfg_links
        assert 'href="/activos"' in html_cfg_links

        html_prod = client.get("/produccion").text
        assert "Planta OI en pausa" in html_prod

        html_h = client.get("/hielo").text
        assert 'href="/inventario"' in html_h
        assert 'href="/inventario#bom"' in html_h

        html_v = client.get("/ventas").text
        assert "w-full sm:w-72" in html_v
        html_c = client.get("/cotizaciones").text
        assert "w-full sm:w-72" in html_c

        app_js = client.get(f"/static/app.js?v={APP_VERSION}").text
        assert "function posicionarDropdownSeguro(" in app_js
        assert "function initSmartDropdowns(" in app_js
        styles_css = client.get(f"/static/styles.css?v={APP_VERSION}").text
        assert "max-width: calc(100vw - 16px)" in styles_css
        assert "overflow-wrap: anywhere" in styles_css


def test_v64_separacion_gastos_y_costos_profesional(seeded_env):
    """Valida v6.4.0:
    1. Gastos rápidos editables y eliminables desde /compras con redirección via next_url.
    2. Hub financiero renombrado a '1. Compras y Gastos' y '4. Costos y Rentabilidad'.
    3. En /hielo, el historial de gastos aparece plegado por defecto con enlace a /compras.
    4. /rentabilidad integra bloque 'Costo Técnico de Hielo' y tabla compacta con abrirDetalleRentabilidad.
    5. /finanzas sin banner redundante 'Nuevo: Rentabilidad' y con abrirDetallePersonal.
    """
    from datetime import date
    import re
    import app as erp_app
    import database
    import services
    from models import APP_VERSION

    assert APP_VERSION == "8.3.0"
    hoy = date.today().isoformat()

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")
            gid = services.crear_gasto_hielo(
                conn, fecha=hoy, categoria="Bolsas y Precintos",
                descripcion="Bolsas demo v64", monto=30.0, medio_pago="EFECTIVO",
            )

        # Editar gasto rápido desde /compras y volver a /compras
        r_ed = client.post(f"/hielo/gastos/{gid}/editar", data={
            "fecha": hoy, "categoria": "Bolsas y Precintos",
            "descripcion": "Bolsas demo v64 editado", "monto": "45.50",
            "medio_pago": "YAPE_PLIN", "next_url": "/compras?fase=TODOS",
        }, follow_redirects=False)
        assert r_ed.status_code == 303 and r_ed.headers["location"].startswith("/compras")
        with database.db_session(seeded_env) as conn:
            row = conn.execute("SELECT monto, descripcion FROM hielo_gastos WHERE id=?", (gid,)).fetchone()
            assert row["monto"] == 45.5 and row["descripcion"] == "Bolsas demo v64 editado"

        html_c = client.get("/compras").text
        assert "💵 Libro de Caja" in html_c
        assert "📊 Rentabilidad" in html_c
        assert 'id="modal-edit-gasto-rapido"' in html_c
        assert "function abrirEditarGastoRapido(" in html_c

        html_h = client.get("/hielo").text
        assert 'id="tbl-hielo-gastos"' not in html_h

        html_r = client.get("/rentabilidad").text
        assert "Costo Técnico de Hielo" in html_r
        assert "function abrirDetalleRentabilidad(" in html_r
        assert "erp-row-clickable" in html_r

        html_f = client.get("/finanzas").text
        assert "Nuevo: Rentabilidad" not in html_f
        assert "function abrirDetallePersonal(" in html_f

        # Eliminar gasto rápido desde /compras y volver a /compras
        r_del = client.post(f"/hielo/gastos/{gid}/eliminar", data={
            "next_url": "/compras?fase=TODOS",
        }, follow_redirects=False)
        assert r_del.status_code == 303 and r_del.headers["location"].startswith("/compras")
        with database.db_session(seeded_env) as conn:
            assert conn.execute("SELECT 1 FROM hielo_gastos WHERE id=?", (gid,)).fetchone() is None


def test_v65_gasto_rapido_almacen_duplicados_y_tabs_compras(seeded_env):
    """Valida v6.5.0:
    1. Gasto rápido con item_id + item_cantidad suma stock en `items` (movimientos_inv)
       y en `hielo_insumos` (hielo_insumos_mov) en un solo paso.
    2. Eliminar ese gasto revierte automáticamente ambos stocks (sin stock fantasma).
    3. Vincular un gasto rápido existente al almacén suma stock sin duplicar el egreso.
    4. `detectar_posibles_duplicados_egresos` detecta coincidencia fecha+monto entre
       Gasto Rápido y Compra Formal.
    5. /compras muestra las 3 pestañas, #modal-vincular-almacen-gasto y alerta de duplicados;
       /hielo incluye selector de insumo en #modal-nuevo-gasto-hielo.
    """
    from datetime import date
    import app as erp_app
    import database
    import services
    from models import APP_VERSION

    assert APP_VERSION == "8.3.0"
    hoy = date.today().isoformat()

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")
            prec_id = conn.execute("SELECT id FROM items WHERE codigo='PRECINTO_HIELO'").fetchone()[0]

        # 1. Crear gasto rápido con ingreso simultáneo a almacén
        r = client.post("/hielo/gastos", data={
            "fecha": hoy, "categoria": "Bolsas y Precintos",
            "descripcion": "Compra 500 precintos", "monto": "25.00",
            "medio_pago": "EFECTIVO", "item_id": str(prec_id), "item_cantidad": "500",
            "next_url": "/compras",
        }, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/compras")
        with database.db_session(seeded_env) as conn:
            gid1 = conn.execute("SELECT id FROM hielo_gastos ORDER BY id DESC LIMIT 1").fetchone()[0]
            assert conn.execute("SELECT stock FROM items WHERE id=?", (prec_id,)).fetchone()[0] == 500.0
            assert conn.execute("SELECT stock_actual FROM hielo_insumos WHERE codigo='PRECINTO_HIELO'").fetchone()[0] == 500.0

        # 2. Eliminar ese gasto revierte ambos stocks a 0
        r_del = client.post(f"/hielo/gastos/{gid1}/eliminar", data={"next_url": "/compras"}, follow_redirects=False)
        assert r_del.status_code == 303
        with database.db_session(seeded_env) as conn:
            assert conn.execute("SELECT stock FROM items WHERE id=?", (prec_id,)).fetchone()[0] == 0.0
            assert conn.execute("SELECT stock_actual FROM hielo_insumos WHERE codigo='PRECINTO_HIELO'").fetchone()[0] == 0.0

        # 3. Gasto rápido sin almacén -> vincular luego sin duplicar egreso
        client.post("/hielo/gastos", data={
            "fecha": hoy, "categoria": "Bolsas y Precintos",
            "descripcion": "Precintos pendientes de stock", "monto": "40.00",
            "medio_pago": "YAPE_PLIN", "next_url": "/compras",
        }, follow_redirects=False)
        with database.db_session(seeded_env) as conn:
            gid2 = conn.execute("SELECT id FROM hielo_gastos ORDER BY id DESC LIMIT 1").fetchone()[0]
            cnt_g_antes = conn.execute("SELECT COUNT(*) FROM hielo_gastos").fetchone()[0]
        r_v = client.post(f"/hielo/gastos/{gid2}/ingresar-almacen", data={
            "item_id": str(prec_id), "item_cantidad": "200", "next_url": "/compras",
        }, follow_redirects=False)
        assert r_v.status_code == 303
        with database.db_session(seeded_env) as conn:
            assert conn.execute("SELECT COUNT(*) FROM hielo_gastos").fetchone()[0] == cnt_g_antes
            assert conn.execute("SELECT stock FROM items WHERE id=?", (prec_id,)).fetchone()[0] == 200.0
            assert conn.execute("SELECT stock_actual FROM hielo_insumos WHERE codigo='PRECINTO_HIELO'").fetchone()[0] == 200.0

            # 4. Crear compra formal con misma fecha y monto (S/ 40.00) -> debe detectarse posible duplicado
            services.crear_compra(conn, {
                "fecha": hoy, "tipo_doc": "01", "serie": "F777", "numero": "1",
                "prov_doc_tipo": "6", "prov_doc_num": "20555666777", "prov_nombre": "Proveedor Precintos",
                "categoria": "COGS - Electricidad de planta", "descripcion": "Duplicado test",
                "moneda": "PEN", "total": 40.0, "afecto_igv": True, "medio_pago": "EFECTIVO",
                "cumple_requisitos": True, "periodo_contable": "PREOPERATIVO",
            })
            dups = services.detectar_posibles_duplicados_egresos(conn, fase="TODOS")
            assert any(d["tipo"] == "RAPIDO_VS_FORMAL" and abs(d["monto"] - 40.0) < 0.01 for d in dups)

        # 5. UI verificaciones
        html_c = client.get("/compras").text
        for m in (
            'id="tbody-caja-unificada"',
            'data-orig-flt="SIN_FACTURA"',
            'data-orig-flt="CON_FACTURA"',
            'id="modal-vincular-almacen-gasto"',
            "Posibles egresos duplicados detectados",
        ):
            assert m in html_c, f"Falta {m} en /compras"

        html_h = client.get("/hielo").text
        assert 'id="hg-alm-chk"' in html_h and 'name="item_id"' in html_h


def test_v66_conexiones_completas_y_backup_migracion(seeded_env):
    """Valida v6.6.0 (Opción 1):
    0. Migración v6.6.0 crea backup automático pre_v66_conexiones cuando hay datos y vincula clientes históricos.
    1. clientes_listado incluye compras y CxC de hielo_ventas sin duplicar ventas convertidas a oficial.
    2. POST /logistica/hoja-ruta/desde-hielo genera Hoja de Ruta con ice15/ice30, peso y link Google Maps seguro.
    3. POST /cotizaciones/{id}/convertir-pedido crea pedido PROGRAMADO en hielo_ventas sin descontar stock físico.
    4. _calcular_rentabilidad_rango incluye producción y ventas reales de ICE15KG desde Hielo.
    5. actualizar_gasto_hielo sincroniza costo/fecha hacia movimientos_inv e hielo_insumos_mov; /inventario muestra Neto hielo.
    6. /activos muestra hielo_maquinas y alertas_sistema detecta cuotas de préstamo próximas/vencidas y déficit de empaque.
    """
    from datetime import date, timedelta
    import app as erp_app
    import database
    import services
    from models import APP_VERSION

    assert APP_VERSION == "8.3.0"
    hoy = date.today().isoformat()

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")

            # 0. Verificar backup automático de migración al haber datos
            cli_id = services.guardar_cliente(conn, {
                "nombre": "Licorería Polar Test",
                "doc_tipo": "1",
                "doc_num": "45678912",
                "telefono": "987654321",
                "zona": "Ancón",
                "direccion": "Av. Principal 123",
                "maps_url": "https://maps.google.com/?q=-11.77,-77.17",
            })
            # Insertar venta histórica sin cliente_id para probar vinculación automática
            conn.execute(
                "INSERT INTO hielo_ventas(fecha, cliente_nombre, producto, cantidad, precio_unit, subtotal, total, pagado, estado_pago, estado_entrega) "
                "VALUES (?, 'Licorería Polar Test', 'ICE15KG', 10, 2.50, 25.0, 25.0, 10.0, 'PARCIAL', 'ENTREGADO')",
                (hoy,),
            )
            # Re-ejecutar migración con datos presentes (reseteando flag)
            conn.execute("DELETE FROM config WHERE clave='migracion_v66_conexiones'")
            conn.execute("DELETE FROM config WHERE clave='punto_restauracion_v66'")
            database._migrar_v66_conexiones(conn, seeded_env)
            assert conn.execute("SELECT valor FROM config WHERE clave='migracion_v66_conexiones'").fetchone()[0] == "1"
            bk_row = conn.execute("SELECT valor FROM config WHERE clave='punto_restauracion_v66'").fetchone()
            assert bk_row and "pre_v66_conexiones" in bk_row[0]
            # Confirmar vinculación histórica
            hv_cid = conn.execute(
                "SELECT cliente_id FROM hielo_ventas WHERE cliente_nombre='Licorería Polar Test' ORDER BY id DESC LIMIT 1"
            ).fetchone()[0]
            assert hv_cid == cli_id

            # 1. clientes_listado incluye hielo (S/ 25 compra, S/ 15 CxC) sin duplicar ventas convertidas
            cli_row = next(c for c in services.clientes_listado(conn) if c["id"] == cli_id)
            assert abs(cli_row["compras_hielo"] - 25.0) < 0.01
            assert abs(cli_row["cxc_hielo"] - 15.0) < 0.01
            assert cli_row["total_compras"] >= 25.0
            assert cli_row["cxc"] >= 15.0

            # Producción de hielo y pedido programado
            services.crear_mov_stock_hielo(
                conn, fecha=hoy, producto="ICE15KG", tipo="PRODUCCION", cantidad=20,
                notas="Lote v66",
            )
            services.crear_venta_hielo(
                conn, fecha=hoy, cliente_nombre="Licorería Polar Test", telefono="987654321",
                distrito="Ancón", producto="ICE15KG", cantidad=12, precio_unit=2.50,
                pagado=0.0, medio_pago="EFECTIVO", cliente_id=cli_id, modo_cliente="registrado",
                estado_entrega="PROGRAMADO", fecha_entrega_programada=hoy,
            )

        # 2. Hoja de Ruta desde pedidos programados de hielo
        r_hr = client.post("/logistica/hoja-ruta/desde-hielo", data={
            "fecha": hoy, "chofer": "Carlos", "vehiculo": "Moto Furgón",
        }, follow_redirects=False)
        assert r_hr.status_code == 303 and "/logistica/hoja-ruta/" in r_hr.headers["location"]
        hr_url = r_hr.headers["location"].split("?")[0]
        html_hr = client.get(hr_url).text
        assert "Hielo 1.5 kg" in html_hr
        assert "Maps" in html_hr
        assert "Licorería Polar Test" in html_hr
        hid = int(hr_url.rstrip("/").split("/")[-1])
        with database.db_session(seeded_env) as conn:
            det_hr = services.hoja_ruta_detalle(conn, hid)
            assert det_hr["totales"]["ice15"] == 12
            assert det_hr["totales"]["peso_kg"] >= 18.0
            assert det_hr["items"][0]["maps_link"].startswith("https://")

        # 3. Cotización -> Pedido Programado (sin descontar stock físico)
        from models import VentaIn, VentaItemIn
        with database.db_session(seeded_env) as conn:
            stk_antes = services.stock_hielo_actual(conn)["ICE15KG"]["stock_actual"]
            cot_id = services.crear_cotizacion(conn, VentaIn(
                fecha=hoy,
                tipo_doc="03",
                cliente_id=cli_id,
                distrito="Ancón",
                items=[VentaItemIn(producto="ICE15KG", cantidad=10)],
            ))
        r_cp = client.post(f"/cotizaciones/{cot_id}/convertir-pedido", data={
            "fecha_entrega": hoy, "hora_entrega": "11:00 am", "medio_pago": "YAPE", "monto_pagado": "10",
        }, follow_redirects=False)
        assert r_cp.status_code == 303 and r_cp.headers["location"].startswith("/pedidos")
        with database.db_session(seeded_env) as conn:
            assert conn.execute("SELECT estado FROM cotizaciones WHERE id=?", (cot_id,)).fetchone()[0] == "CONVERTIDA"
            stk_despues = services.stock_hielo_actual(conn)["ICE15KG"]["stock_actual"]
            assert stk_despues == stk_antes, "Convertir a pedido PROGRAMADO no debe descontar stock físico"

            # 4. Rentabilidad incluye producción y ventas entregadas de hielo
            eq = services._calcular_rentabilidad_rango(conn, hoy, hoy)
            f_ice = next(f for f in eq["filas"] if f["codigo"] == "ICE15KG")
            assert f_ice["unidades_producidas"] >= 20
            assert f_ice["unidades_vendidas"] >= 10
            assert f_ice["ingresos_brutos"] >= 25.0

            # 5. actualizar_gasto_hielo sincroniza costo en ambos almacenes
            prec_id = conn.execute("SELECT id FROM items WHERE codigo='PRECINTO_HIELO'").fetchone()[0]
            gid = services.crear_gasto_hielo(
                conn, fecha=hoy, categoria="Bolsas y Precintos",
                descripcion="Precintos v66", monto=20.0, item_id=prec_id, item_cantidad=100,
            )
            services.actualizar_gasto_hielo(
                conn, gasto_id=gid, fecha=hoy, categoria="Bolsas y Precintos",
                descripcion="Precintos v66 edit", monto=30.0,
            )
            mv_cu = conn.execute(
                "SELECT costo_unit FROM movimientos_inv WHERE item_id=? AND referencia LIKE ?",
                (prec_id, f"Gasto #{gid}%"),
            ).fetchone()[0]
            hi_ct = conn.execute(
                "SELECT costo_total FROM hielo_insumos_mov WHERE insumo_codigo='PRECINTO_HIELO' AND notas LIKE ?",
                (f"Gasto #{gid}%",),
            ).fetchone()[0]
            assert abs(float(mv_cu) - 0.30) < 0.001
            assert abs(float(hi_ct) - 30.0) < 0.01

            # 6. Alertas de préstamo próximo/vencido y déficit de empaque
            vence = (date.today() + timedelta(days=2)).isoformat()
            pid = conn.execute(
                "INSERT INTO prestamos(nombre, tipo, entidad, fecha_desembolso, monto, tasa_anual, plazo_meses, estado) "
                "VALUES ('Préstamo Máquina v66', 'BANCARIO', 'BCP', ?, 5000, 12, 12, 'ACTIVO')",
                (hoy,),
            ).lastrowid
            conn.execute(
                "INSERT INTO prestamo_cuotas(prestamo_id, nro_cuota, fecha_vencimiento, saldo_inicial, amortizacion, interes, cuota_total, saldo_final, estado) "
                "VALUES (?, 1, ?, 5000.0, 394.0, 50.0, 444.0, 4606.0, 'PENDIENTE')",
                (pid, vence),
            )
            alertas = services.alertas_sistema(conn)
            assert any(a["modulo"] == "Préstamos" for a in alertas)
            assert any(a["modulo"] == "Empaque Hielo" and "insuficiente" in a["texto"].lower() for a in alertas)

        # 6b. Verificar vistas HTML (almacén unificado v8.0: sin divergencia ni 'Neto hielo')
        html_act = client.get("/activos").text
        assert "Equipos de Frío y Hielo" in html_act
        html_cot = client.get("/cotizaciones").text
        assert "modal-convertir-pedido-cot" in html_cot
        html_inv = client.get("/inventario").text
        assert "Stock de Insumos, Empaques y Envases" in html_inv
        assert "Neto hielo:" not in html_inv
        with database.db_session(seeded_env) as conn:
            it_p = conn.execute("SELECT stock FROM items WHERE codigo='PRECINTO_HIELO'").fetchone()[0]
            hi_p = conn.execute("SELECT stock_actual FROM hielo_insumos WHERE codigo='PRECINTO_HIELO'").fetchone()[0]
            assert it_p == hi_p
        html_log = client.get("/logistica").text
        assert "Desde Hielo" in html_log


def test_v67_prioridades_altas_admin_y_tablas_limpias(seeded_env):
    """Valida v6.7.0:
    1. Arqueo / Cierre de caja diario: guarda esperado vs contado, estado CUADRADO/FALTANTE/SOBRANTE e historial.
    2. Entregar y cobrar desde Hoja de Ruta descuenta Kardex hielo, cobra saldo y completa la ruta.
    3. Rol REPARTIDOR: solo accede a /logistica, login y / redirigen a /logistica, 403 en el resto y sin alertas financieras.
    4. Fix botón Admin / Usuario: id='user-menu-btn', data-dd-trigger='1', link /login y .dropdown.dropdown-open en styles.css.
    5. Tablas limpias (botón '⋯') y 6 módulos intactos en sidebar ADMIN.
    """
    from datetime import date
    import pathlib
    import re
    import app as erp_app
    import database
    import security
    import services
    from models import APP_VERSION

    assert APP_VERSION == "8.3.0"
    assert "REPARTIDOR" in security.ROLES
    hoy = date.today().isoformat()

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")
            cli_id = services.guardar_cliente(conn, {
                "nombre": "Bodega Ruta v67", "doc_tipo": "1", "doc_num": "44556677",
                "telefono": "988776655", "zona": "Ancón", "direccion": "Jr. Mar 10",
            })
            services.crear_mov_stock_hielo(
                conn, fecha=hoy, producto="ICE15KG", tipo="PRODUCCION", cantidad=30, notas="Stock v67",
            )
            hv_id = services.crear_venta_hielo(
                conn, fecha=hoy, cliente_nombre="Bodega Ruta v67", telefono="988776655",
                distrito="Ancón", producto="ICE15KG", cantidad=10, precio_unit=2.50,
                pagado=5.0, medio_pago="EFECTIVO", cliente_id=cli_id, modo_cliente="registrado",
                estado_entrega="PROGRAMADO", fecha_entrega_programada=hoy,
            )
            hr = services.crear_hoja_ruta_desde_programados_hielo(
                conn, fecha=hoy, chofer="Juan", vehiculo="Moto", incluir_todos=True,
            )
            item_id = conn.execute(
                "SELECT id FROM hoja_ruta_items WHERE hoja_id=? AND hielo_venta_id=?",
                (hr["hoja_id"], hv_id),
            ).fetchone()[0]
            stk_antes = services.stock_hielo_actual(conn)["ICE15KG"]["stock_actual"]

        # 2. Entregar y cobrar desde Hoja de Ruta
        r_ent = client.post(
            f"/logistica/hoja-ruta/item/{item_id}/entregar",
            data={"monto_cobrado": "20.00", "medio_pago": "EFECTIVO", "observaciones": "Entregado ok"},
            follow_redirects=False,
        )
        assert r_ent.status_code == 303
        with database.db_session(seeded_env) as conn:
            hv = conn.execute("SELECT estado_entrega, pagado, estado_pago FROM hielo_ventas WHERE id=?", (hv_id,)).fetchone()
            assert hv["estado_entrega"] == "ENTREGADO"
            assert abs(float(hv["pagado"]) - 25.0) < 0.01
            assert hv["estado_pago"] == "PAGADO"
            stk_despues = services.stock_hielo_actual(conn)["ICE15KG"]["stock_actual"]
            assert stk_despues == stk_antes - 10
            hr_est = conn.execute("SELECT estado FROM hojas_ruta WHERE id=?", (hr["hoja_id"],)).fetchone()[0]
            assert hr_est == "COMPLETADA"

        # 1. Arqueo de caja diario (esperado efectivo = 25.00 tras adelanto 5 + saldo 20)
        r_arq_ok = client.post("/api/hielo/cierre-dia/arqueo", json={
            "fecha": hoy, "contado_efectivo": 25.0, "contado_yape_plin": 0.0,
            "contado_transferencia": 0.0, "observaciones": "Cuadre exacto",
        })
        assert r_arq_ok.status_code == 200
        d_ok = r_arq_ok.json()
        assert d_ok["arqueo_guardado"]["estado"] == "CUADRADO"
        assert len(d_ok["historial_cierres"]) >= 1

        r_arq_falt = client.post("/api/hielo/cierre-dia/arqueo", json={
            "fecha": hoy, "contado_efectivo": 20.0, "contado_yape_plin": 0.0,
            "contado_transferencia": 0.0, "observaciones": "Faltan 5",
        })
        assert r_arq_falt.status_code == 200
        assert r_arq_falt.json()["arqueo_guardado"]["estado"] == "FALTANTE"
        assert abs(r_arq_falt.json()["arqueo_guardado"]["diferencia_total"] + 5.0) < 0.01

        # 4 & 5. Verificar menú Admin, CSS dropdown-open, postUrl JS, sidebar de 6 módulos y tablas limpias
        for ruta in ("/hielo", "/ventas", "/clientes", "/cotizaciones", "/compras", "/inventario"):
            r_p = client.get(ruta)
            assert r_p.status_code == 200, f"Fallo {ruta}: {r_p.status_code}"
            assert 'id="user-menu-btn"' in r_p.text
            assert 'data-dd-trigger="1"' in r_p.text
            assert 'href="/login"' in r_p.text
        html_dash = client.get("/").text
        m_nav = re.search(r'<aside id="sidebar".*?<nav[^>]*>(.*?)</nav>', html_dash, re.S)
        assert m_nav
        nav_links = re.findall(r'<a href="[^"]+"', m_nav.group(1))
        assert len(nav_links) == 6
        assert ".dropdown.dropdown-open" in pathlib.Path("static/styles.css").read_text()
        assert "act.postUrl" in pathlib.Path("static/app.js").read_text()
        assert "🧮 Arqueo" in client.get("/hielo").text

        # 3. Rol REPARTIDOR estrictamente aislado a /logistica
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '1')")
            conn.execute(
                "INSERT INTO usuarios(usuario, nombre, rol, hash, activo, session_version) VALUES (?,?,?,?,1,1)",
                ("chofer1", "Chofer Prueba", "REPARTIDOR", security.hash_password("Clave12345!")),
            )
        r_login = client.post("/login", data={"usuario": "chofer1", "password": "Clave12345!"}, follow_redirects=False)
        assert r_login.status_code == 303 and r_login.headers["location"] == "/logistica"
        r_root = client.get("/", follow_redirects=False)
        assert r_root.status_code == 303 and r_root.headers["location"] == "/logistica"
        r_log = client.get("/logistica")
        assert r_log.status_code == 200
        assert "Mis Hojas de Reparto" in r_log.text
        assert "alerts-btn" not in r_log.text
        for bloqueada in ("/hielo", "/finanzas", "/compras", "/configuracion"):
            assert client.get(bloqueada).status_code == 403, f"REPARTIDOR no debería entrar a {bloqueada}"


def test_v68_simplificacion_y_salud_datos(seeded_env):
    """Valida v6.8.0:
    1. diagnosticar_salud_datos reporta integrity == 'ok', detecta gastos de empaque sin almacén y ventas sin cliente.
    2. POST /configuracion/salud/reparar crea backup preventivo, vincula cliente histórico y redirige a /configuracion#salud.
    3. /hielo elimina tabla duplicada #tbl-hielo-gastos, aclara Venta Directa / Pedido Prog. / Ventas y Pedidos.
    4. /compras aclara ⚡ Gasto sin Factura y 🧾 Compra con Factura.
    5. /ventas muestra aviso de Modo Preoperativo redirigiendo a /pedidos.
    6. /inventario prioriza Insumos y BOM y agrupa Planta OI (En pausa) conservando enlaces.
    7. /configuracion muestra la pestaña 🩺 Salud de Datos.
    """
    from datetime import date
    import app as erp_app
    import database
    import services
    from models import APP_VERSION

    assert APP_VERSION == "8.3.0"
    hoy = date.today().isoformat()

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")
            cli_id = services.guardar_cliente(conn, {
                "nombre": "Cliente Salud v68", "doc_tipo": "1", "doc_num": "77889900",
                "telefono": "911223344", "zona": "Ancón",
            })
            # Venta de hielo sin cliente_id (debe detectarse y vincularse al reparar)
            conn.execute(
                "INSERT INTO hielo_ventas(fecha, cliente_nombre, producto, cantidad, precio_unit, subtotal, total, pagado, estado_pago, estado_entrega) "
                "VALUES (?, 'Cliente Salud v68', 'ICE15KG', 5, 3.0, 15.0, 15.0, 15.0, 'PAGADO', 'ENTREGADO')",
                (hoy,),
            )
            # Gasto de precintos sin vincular a almacén
            services.crear_gasto_hielo(
                conn, fecha=hoy, categoria="Bolsas y Precintos",
                descripcion="Precintos sueltos v68", monto=18.0,
            )
            diag = services.diagnosticar_salud_datos(conn)
            assert diag["integrity"] == "ok"
            assert diag["ventas_hielo_sin_cliente"] >= 1
            assert any("Precintos sueltos v68" in g["descripcion"] for g in diag["gastos_insumos_sin_almacen"])

        # Reparación segura vía HTTP
        r_rep = client.post("/configuracion/salud/reparar", follow_redirects=False)
        loc_rep = r_rep.headers["location"]
        assert r_rep.status_code == 303 and loc_rep.startswith("/configuracion") and loc_rep.endswith("#salud")
        with database.db_session(seeded_env) as conn:
            hv_cid = conn.execute(
                "SELECT cliente_id FROM hielo_ventas WHERE cliente_nombre='Cliente Salud v68' ORDER BY id DESC LIMIT 1"
            ).fetchone()[0]
            assert hv_cid == cli_id

        # UI simplificaciones
        html_h = client.get("/hielo").text
        assert "+ Venta" in html_h
        assert "📅 Programado" in html_h
        assert "🧾 Ventas" in html_h
        assert 'id="tbl-hielo-gastos"' not in html_h

        html_c = client.get("/compras").text
        assert "⚡ Sin factura" in html_c
        assert "🧾 Con factura SUNAT" in html_c

        html_v = client.get("/ventas").text
        assert "Modo Preoperativo" in html_v
        assert 'href="/pedidos"' in html_v

        html_i = client.get("/inventario").text
        assert "📦 Almacén Unificado" in html_i
        assert "Congeladora 339L" in html_i

        html_cfg = client.get("/configuracion").text
        assert "Salud de Datos" in html_cfg
        assert 'data-cfg-tab="salud"' in html_cfg
        assert 'href="/produccion"' in html_cfg
        assert 'href="/calidad"' in html_cfg
        assert 'href="/activos"' in html_cfg


def test_v70_fase_a_cinco_pantallas_y_backup(seeded_env):
    """Valida v7.0.0 (Fase A — 5 pantallas de trabajo + Ajustes + backup pre_v70_fase_a):
    1. Migración v7.0.0 crea backup automático pre_v70_fase_a en punto_restauracion_v70 y lo muestra en /backups.
    2. GET /backups/descargar-actual devuelve 200 con firma SQLite válida.
    3. Sidebar tiene 2 grupos y 6 enlaces (Hoy, Ventas, Almacén, Caja, Clientes y Rutas, Ajustes).
    4. Hoy (/) muestra ⚡ Vender, 🧊 Producir, 💸 Gasto; POST /hielo/stock y /hielo/gastos con next_url='/' redirigen a '/'.
    5. Ventas (/pedidos) soporta ?nueva=1 y muestra ventas oficiales independientes sin duplicar venta_oficial_id.
    6. Almacén (/almacen) muestra Congeladora 339L + BOLSA_15KG; oculta/muestra Hub Planta OI según línea.
    7. Caja (/caja) muestra libro unificado (sin factura + con factura SUNAT) y 🧮 Arqueo.
    8. Ajustes (/ajustes) enlaza Productos, Equipos/Simulador, Backups, Salud de Datos y SUNAT.
    """
    from datetime import date
    import re
    import app as erp_app
    import database
    import services
    from models import APP_VERSION

    assert APP_VERSION == "8.3.0"
    hoy = date.today().isoformat()

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")
            cli_id = services.guardar_cliente(conn, {
                "nombre": "Cliente v70", "doc_tipo": "1", "doc_num": "44556677",
                "telefono": "900111222", "zona": "Ancón",
            })
            # Poblar venta de hielo + venta oficial ligada + venta oficial independiente + gasto + compra
            vid_ligada = conn.execute(
                "INSERT INTO ventas(fecha, cliente_id, tipo_doc, serie, numero, base, igv, total, pagado, estado_pago, medio_pago, periodo_contable) "
                "VALUES (?, ?, '03', 'B001', 9001, 12.71, 2.29, 15.0, 15.0, 'PAGADO', 'EFECTIVO', 'PREOPERATIVO')",
                (hoy, cli_id),
            ).lastrowid
            conn.execute(
                "INSERT INTO venta_items(venta_id, producto, cantidad, precio_lista, precio_unit, subtotal) "
                "VALUES (?, 'ICE15KG', 5, 3.0, 3.0, 15.0)",
                (vid_ligada,),
            )
            conn.execute(
                "INSERT INTO hielo_ventas(fecha, cliente_id, cliente_nombre, producto, cantidad, precio_unit, subtotal, total, pagado, estado_pago, estado_entrega, venta_oficial_id, periodo_contable) "
                "VALUES (?, ?, 'Cliente v70 Ligado', 'ICE15KG', 5, 3.0, 15.0, 15.0, 15.0, 'PAGADO', 'ENTREGADO', ?, 'PREOPERATIVO')",
                (hoy, cli_id, vid_ligada),
            )
            vid_indep = conn.execute(
                "INSERT INTO ventas(fecha, cliente_id, tipo_doc, serie, numero, base, igv, total, pagado, estado_pago, medio_pago, periodo_contable) "
                "VALUES (?, ?, '03', 'B001', 9002, 33.90, 6.10, 40.0, 40.0, 'PAGADO', 'EFECTIVO', 'OPERATIVO')",
                (hoy, cli_id),
            ).lastrowid
            conn.execute(
                "INSERT INTO venta_items(venta_id, producto, cantidad, precio_lista, precio_unit, subtotal) "
                "VALUES (?, 'AGUA20L', 2, 20.0, 20.0, 40.0)",
                (vid_indep,),
            )
            services.crear_gasto_hielo(
                conn, fecha=hoy, categoria="Bolsas y Precintos",
                descripcion="Gasto rapido v70", monto=12.0, medio_pago="EFECTIVO",
            )
            services.crear_compra(conn, {
                "fecha": hoy, "tipo_doc": "01", "serie": "F800", "numero": "1",
                "prov_doc_tipo": "6", "prov_doc_num": "20444555666", "prov_nombre": "Prov v70 SAC",
                "categoria": "COGS - Electricidad de planta", "descripcion": "Compra formal v70",
                "moneda": "PEN", "total": 120.0, "afecto_igv": True, "medio_pago": "TRANSFERENCIA",
                "cumple_requisitos": True, "periodo_contable": "OPERATIVO",
            })

            # Forzar re-ejecución controlada de _migrar_v70_fase_a sobre BD con datos
            conn.execute("DELETE FROM config WHERE clave IN ('migracion_v70_fase_a', 'punto_restauracion_v70')")
            database._migrar_v70_fase_a(conn, seeded_env)
            pr_v70 = conn.execute("SELECT valor FROM config WHERE clave='punto_restauracion_v70'").fetchone()
            assert pr_v70 is not None and "pre_v70_fase_a" in pr_v70[0]
            pr_v70_name = pr_v70[0]

            # Verificar que ventas_oficiales_independientes no duplica la ligada
            indep = services.ventas_oficiales_independientes(conn, periodo="TODOS", fase="TODOS")
            indep_ids = [int(x["id"]) for x in indep]
            assert vid_indep in indep_ids
            assert vid_ligada not in indep_ids

        # 1. Backup protegido en /backups + descarga válida de BD actual
        html_bk = client.get("/backups").text
        assert "Punto de Restauración Pre-Rediseño v7.0" in html_bk
        assert pr_v70_name in html_bk
        r_dl = client.get("/backups/descargar-actual")
        assert r_dl.status_code == 200
        assert r_dl.content.startswith(b"SQLite format 3")

        # 2. Sidebar: 2 grupos y 6 pantallas
        html_hoy = client.get("/").text
        assert html_hoy.count("data-sidebar-group=") == 2
        m_nav = re.search(r'<aside id="sidebar".*?<nav[^>]*>(.*?)</nav>', html_hoy, re.S)
        assert m_nav is not None
        nav_html = m_nav.group(1)
        hrefs = re.findall(r'<a href="([^"]+)"', nav_html)
        assert hrefs == ["/", "/pedidos", "/almacen", "/caja", "/clientes", "/ajustes"]

        # 3. Hoy (/): 3 botones + redirección next_url='/'
        assert "⚡ Vender" in html_hoy
        assert "🧊 Producir" in html_hoy
        assert "💸 Gasto" in html_hoy
        r_st = client.post("/hielo/stock", data={
            "fecha": hoy, "producto": "ICE15KG", "tipo": "PRODUCCION",
            "cantidad": "10", "ubicacion": "CONGELADORA", "next_url": "/",
        }, follow_redirects=False)
        assert r_st.status_code == 303 and r_st.headers["location"].startswith("/?")
        r_ga = client.post("/hielo/gastos", data={
            "fecha": hoy, "categoria": "Otros", "descripcion": "Prueba Hoy v70",
            "monto": "5.00", "medio_pago": "EFECTIVO", "next_url": "/",
        }, follow_redirects=False)
        assert r_ga.status_code == 303 and r_ga.headers["location"].startswith("/?")

        # 4. Ventas (/pedidos): ?nueva=1 y vista unificada sin doble conteo
        html_ped = client.get("/pedidos?nueva=1").text
        assert "abrirNuevaVentaHielo('ENTREGADO')" in html_ped
        assert "Cliente v70 Ligado" in html_ped
        assert "B001-00009002" in html_ped
        assert "B001-00009001" not in html_ped

        # 5. Almacén (/almacen): Congeladora 339L + BOLSA_15KG; oculta/muestra Hub Planta OI
        html_alm0 = client.get("/almacen").text
        assert "Congeladora 339L" in html_alm0
        assert "BOLSA_15KG" in html_alm0
        assert "Hub Planta Embotelladora OI" not in html_alm0
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('linea_planta_agua_activa', '1')")
        html_alm1 = client.get("/almacen").text
        assert "Hub Planta Embotelladora OI" in html_alm1

        # 6. Caja (/caja): libro unificado + Arqueo
        html_caja = client.get("/caja").text
        assert "Gasto rapido v70" in html_caja
        assert "Compra formal v70" in html_caja
        assert "🧮 Arqueo" in html_caja

        # 7. Ajustes (/ajustes): enlaces completos
        html_aj = client.get("/ajustes").text
        for link in ("/productos", "/hielo?vista=equipos#equipos", "/backups", "/ajustes#salud", "/tributario"):
            assert f'href="{link}"' in html_aj, f"Falta {link} en /ajustes"


def test_v80_fase_b_datos_unificados_y_apariencia(seeded_env):
    """Valida v8.0.0 (Fase B — unificación real de datos + rediseño visual):
    1. Migración v8.0.0 crea backup automático pre_v80_fase_b en punto_restauracion_v80 y lo muestra en /backups.
    2. Libro único de empaques: compra/borrado en insumos y entrega/reversión de ICE15KG mantienen
       items.stock == hielo_insumos.stock_actual en todo momento, descuadres_empaque == [] y sin 'Neto hielo'.
    3. Sincronización de producto terminado: crear_mov_stock_hielo y crear_venta_hielo actualizan productos.stock_actual.
    4. Líneas activas inteligentes: AGUA10 disponible en productos_paralelos_map con agua_reventa=1;
       0 falsas alertas de Planta OI cuando linea_planta_agua_activa='0' y no hay lotes.
    5. POST /caja/gasto con tiene_comprobante=1 y 0 consultables en v_libro_gastos, y v_libro_ventas sin doble conteo.
    6. CSS mobile pill white-space: nowrap !important y barra unificada de búsqueda en /clientes.
    """
    from datetime import date
    import app as erp_app
    import database
    import services
    from models import APP_VERSION

    assert APP_VERSION == "8.3.0"
    hoy = date.today().isoformat()

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('linea_planta_agua_activa', '0')")
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('linea_agua_reventa_activa', '1')")
            conn.execute("UPDATE venta_items SET lote_linea_id=NULL")
            conn.execute("DELETE FROM qc_lecturas")
            conn.execute("DELETE FROM micro_analisis")
            conn.execute("DELETE FROM lavados")
            conn.execute("DELETE FROM descargas")
            conn.execute("DELETE FROM movimientos_inv")
            conn.execute("DELETE FROM lote_lineas")
            conn.execute("DELETE FROM lotes")
            conn.execute("DELETE FROM hielo_insumos_mov")
            conn.execute("UPDATE items SET stock=0")
            conn.execute("UPDATE hielo_insumos SET stock_actual=0")

            # Forzar re-ejecución controlada de migración v8.0.0 con datos
            cli_id = services.guardar_cliente(conn, {
                "nombre": "Cliente v80", "doc_tipo": "1", "doc_num": "12345678",
                "telefono": "900222333", "zona": "Ancón",
            })
            vid_lig = conn.execute(
                "INSERT INTO ventas(fecha, cliente_id, tipo_doc, serie, numero, base, igv, total, pagado, estado_pago, medio_pago, periodo_contable) "
                "VALUES (?, ?, '03', 'B001', 9801, 12.71, 2.29, 15.0, 15.0, 'PAGADO', 'EFECTIVO', 'PREOPERATIVO')",
                (hoy, cli_id),
            ).lastrowid
            conn.execute(
                "INSERT INTO hielo_ventas(fecha, cliente_id, cliente_nombre, producto, cantidad, precio_unit, subtotal, total, pagado, estado_pago, estado_entrega, venta_oficial_id, periodo_contable) "
                "VALUES (?, ?, 'Cliente v80 Lig', 'ICE15KG', 5, 3.0, 15.0, 15.0, 15.0, 'PAGADO', 'ENTREGADO', ?, 'PREOPERATIVO')",
                (hoy, cli_id, vid_lig),
            )
            conn.execute("DELETE FROM config WHERE clave IN ('migracion_v80_fase_b', 'punto_restauracion_v80')")
            database._migrar_v80_fase_b(conn, seeded_env)
            pr_v80 = conn.execute("SELECT valor FROM config WHERE clave='punto_restauracion_v80'").fetchone()
            assert pr_v80 and "pre_v80_fase_b" in pr_v80[0]
            pr_v80_name = pr_v80[0]

            # Stock unificado en compras, entregas y reversiones
            mid_b = services.registrar_mov_insumo_hielo(conn, hoy, "BOLSA_15KG", "COMPRA", 100, costo_total=25.0)
            services.registrar_mov_insumo_hielo(conn, hoy, "PRECINTO_HIELO", "COMPRA", 100, costo_total=3.0)
            assert conn.execute("SELECT stock FROM items WHERE codigo='BOLSA_15KG'").fetchone()[0] == 100.0
            assert conn.execute("SELECT stock_actual FROM hielo_insumos WHERE codigo='BOLSA_15KG'").fetchone()[0] == 100.0

            services.crear_mov_stock_hielo(conn, hoy, "ICE15KG", "PRODUCCION", 50, ubicacion="CONGELADORA")
            assert conn.execute("SELECT stock_actual FROM productos WHERE codigo='ICE15KG'").fetchone()[0] == 50.0

            hv_id = services.crear_venta_hielo(
                conn, fecha=hoy, cliente_nombre="Cliente v80", telefono="900222333",
                distrito="Ancón", producto="ICE15KG", cantidad=12, precio_unit=3.0,
                pagado=36.0, estado_entrega="ENTREGADO",
            )
            assert conn.execute("SELECT stock_actual FROM productos WHERE codigo='ICE15KG'").fetchone()[0] == 38.0
            assert conn.execute("SELECT stock FROM items WHERE codigo='BOLSA_15KG'").fetchone()[0] == 88.0
            assert conn.execute("SELECT stock_actual FROM hielo_insumos WHERE codigo='BOLSA_15KG'").fetchone()[0] == 88.0
            assert conn.execute("SELECT stock FROM items WHERE codigo='PRECINTO_HIELO'").fetchone()[0] == 88.0

            # Revertir a PROGRAMADO restaura ambos stocks a 100 y producto a 50
            services.marcar_venta_hielo_programada(conn, hv_id, fecha_entrega_programada=hoy)
            assert conn.execute("SELECT stock_actual FROM productos WHERE codigo='ICE15KG'").fetchone()[0] == 50.0
            assert conn.execute("SELECT stock FROM items WHERE codigo='BOLSA_15KG'").fetchone()[0] == 100.0
            assert conn.execute("SELECT stock_actual FROM hielo_insumos WHERE codigo='BOLSA_15KG'").fetchone()[0] == 100.0
            assert services.diagnosticar_salud_datos(conn)["descuadres_empaque"] == []

            # Eliminar compra manual revierte ambos lados
            services.eliminar_mov_insumo_hielo(conn, mid_b)
            assert conn.execute("SELECT stock FROM items WHERE codigo='BOLSA_15KG'").fetchone()[0] == 0.0
            assert conn.execute("SELECT stock_actual FROM hielo_insumos WHERE codigo='BOLSA_15KG'").fetchone()[0] == 0.0

            # Líneas activas inteligentes y 0 falsas alertas Planta OI
            pmap = services.productos_paralelos_map(conn)
            assert "AGUA10" in pmap
            als = services.alertas_sistema(conn)
            assert not any("Botella PET 10L" in a["texto"] for a in als)

            # Vista canónica v_libro_ventas no duplica la venta ligada
            cnt_lig = conn.execute("SELECT COUNT(*) FROM v_libro_ventas WHERE venta_oficial_id=?", (vid_lig,)).fetchone()[0]
            assert cnt_lig == 1

        # POST /caja/gasto con y sin comprobante
        r1 = client.post("/caja/gasto", data={
            "fecha": hoy, "categoria": "Otros", "descripcion": "Gasto v80 sin doc",
            "monto": "10.00", "medio_pago": "EFECTIVO", "tiene_comprobante": "0", "next_url": "/caja",
        }, follow_redirects=False)
        assert r1.status_code == 303 and r1.headers["location"].startswith("/caja")
        r2 = client.post("/caja/gasto", data={
            "fecha": hoy, "categoria": "Energía / Congeladora", "descripcion": "Gasto v80 con boleta",
            "monto": "25.00", "medio_pago": "YAPE_PLIN", "tiene_comprobante": "1",
            "tipo_comprobante": "BOLETA", "serie_comprobante": "B001", "numero_comprobante": "000123",
            "ruc_proveedor": "20100123456", "next_url": "/caja",
        }, follow_redirects=False)
        assert r2.status_code == 303 and r2.headers["location"].startswith("/caja")

        with database.db_session(seeded_env) as conn:
            vg_rows = conn.execute(
                "SELECT descripcion, tiene_comprobante, doc_label FROM v_libro_gastos "
                "WHERE descripcion LIKE 'Gasto v80%' ORDER BY descripcion"
            ).fetchall()
            assert len(vg_rows) == 2
            assert vg_rows[0]["tiene_comprobante"] == 1 and "B001-000123" in vg_rows[0]["doc_label"]
            assert vg_rows[1]["tiene_comprobante"] == 0 and vg_rows[1]["doc_label"] == "Sin comprobante"

        # Vistas HTML y CSS
        assert pr_v80_name in client.get("/backups").text
        assert "Punto de Restauración Pre-Unificación Fase B (v8.0)" in client.get("/backups").text
        html_alm = client.get("/almacen").text
        assert "Neto hielo:" not in html_alm
        assert 'data-it-flt="ACTIVOS"' in html_alm
        html_cli = client.get("/clientes").text
        assert html_cli.count('id="buscar-clientes-rapido"') == 1
        assert "white-space: nowrap !important;" in client.get("/static/styles.css").text
        html_caja = client.get("/caja").text
        assert "B001-000123" in html_caja
        assert "Gasto v80 sin doc" in html_caja



































def test_v81_produccion_hielo_unificada_horario_visible_y_tablas_limpias(seeded_env):
    """Valida v8.1.0:
    1. Un solo modal de producci\u00f3n (#modal-hielo-stock) disponible en Hoy, Ventas y Almac\u00e9n; los modales duplicados ya no existen.
    2. El modal \u00fanico incluye fecha/hora de inicio y fin; lo registrado se ve en la tabla de Almac\u00e9n con horario, duraci\u00f3n y bol/h.
    3. Editar/Eliminar desde cualquier pantalla respeta next_url.
    4. Tablas sin botones inline (acciones al tocar la fila).
    """
    from datetime import date
    import app as erp_app
    import database
    from models import APP_VERSION

    assert APP_VERSION == "8.3.0"
    hoy = date.today().isoformat()
    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")

        for ruta in ("/", "/pedidos", "/almacen", "/hielo"):
            html = client.get(ruta).text
            assert html.count('id="modal-hielo-stock"') == 1, f"modal \u00fanico ausente/duplicado en {ruta}"
            assert 'name="hora_inicio"' in html and 'name="fecha_fin"' in html
            for viejo in ("modal-hoy-producir", "modal-prod-hielo-almacen", "modal-nuevo-stock-hielo", "modal-editar-stock-hielo"):
                assert viejo not in html, f"{viejo} sigue en {ruta}"

        r = client.post("/hielo/stock", data={
            "fecha": hoy, "producto": "ICE15KG", "tipo": "PRODUCCION", "cantidad": "30",
            "ubicacion": "CONGELADORA", "fecha_inicio": hoy, "hora_inicio": "22:00",
            "fecha_fin": hoy, "hora_fin": "23:30", "notas": "Tanda v81", "next_url": "/almacen",
        }, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/almacen")

        html_alm = client.get("/almacen").text
        assert "22:00" in html_alm and "23:30" in html_alm
        assert "1h 30m" in html_alm and "20.0 bol/h" in html_alm

        with database.db_session(seeded_env) as conn:
            mid = conn.execute("SELECT id FROM hielo_stock_mov WHERE notas='Tanda v81'").fetchone()[0]
        r_ed = client.post(f"/hielo/stock/{mid}/editar", data={
            "fecha": hoy, "producto": "ICE15KG", "tipo": "PRODUCCION", "cantidad": "32",
            "ubicacion": "CONGELADORA", "fecha_inicio": hoy, "hora_inicio": "22:00",
            "fecha_fin": hoy, "hora_fin": "23:30", "notas": "Tanda v81", "next_url": "/almacen",
        }, follow_redirects=False)
        assert r_ed.status_code == 303 and r_ed.headers["location"].startswith("/almacen")
        r_del = client.post(f"/hielo/stock/{mid}/eliminar", data={"next_url": "/almacen"}, follow_redirects=False)
        assert r_del.status_code == 303 and r_del.headers["location"].startswith("/almacen")
        with database.db_session(seeded_env) as conn:
            assert conn.execute("SELECT 1 FROM hielo_stock_mov WHERE id=?", (mid,)).fetchone() is None

        # Sin botones inline de acci\u00f3n en tabla de insumos
        assert "abrirIngresoRapido(" not in client.get("/almacen").text.split('id="tbody-inventario"')[1].split("</tbody>")[0]

        # 5. Parser flexible: TIME DATE - TIME DATE y n\u00fameros compactos
        import services
        p1 = services.analizar_horario_en_notas_hielo("12:54pm 25/12 - 5:30pm 25/12", "2026-12-25")
        assert p1 == {"fecha_inicio": "2026-12-25", "hora_inicio": "12:54", "fecha_fin": "2026-12-25", "hora_fin": "17:30"}
        p2 = services.analizar_horario_en_notas_hielo("5:30am 25/12 - 11:00 pm 25/12", "2026-12-25")
        assert p2 == {"fecha_inicio": "2026-12-25", "hora_inicio": "05:30", "fecha_fin": "2026-12-25", "hora_fin": "23:00"}
        p3 = services.analizar_horario_en_notas_hielo("22 a 6", "2026-12-25")
        assert p3["hora_inicio"] == "22:00" and p3["hora_fin"] == "06:00" and p3["fecha_fin"] == "2026-12-26"
        assert services._validar_hora_hhmm("7:05", "inicio") == "07:05"
        assert services._validar_hora_hhmm("2230", "inicio") == "22:30"

        # 6. Modales globales \u00fanicos (Gasto, Arqueo, Historial KPI) y ausencia de duplicados
        for ruta in ("/", "/pedidos", "/almacen", "/caja"):
            html = client.get(ruta).text
            assert html.count('id="modal-gasto-unificado"') == 1, f"modal-gasto-unificado ausente/dup en {ruta}"
            assert html.count('id="modal-cierre-hielo"') == 1, f"modal-cierre-hielo ausente/dup en {ruta}"
            assert html.count('id="modal-kpi-historial"') == 1, f"modal-kpi-historial ausente/dup en {ruta}"
            for viejo in ("modal-hoy-gasto", "modal-nuevo-gasto-hielo", "modal-gasto-rapido-compra", "modal-arqueo-caja"):
                assert viejo not in html, f"{viejo} sigue en {ruta}"

        # Producciones con horario viven en Almac\u00e9n (fuera de Ventas en v8.2.0)
        assert "Producciones Registradas con Fecha y Hora" not in client.get("/pedidos").text
        assert "Producciones y Movimientos de Hielo (con Fecha y Hora)" in client.get("/almacen").text

        # Tablas limpias sin botones inline (solo al clic en fila)
        cli_tb = client.get("/clientes").text.split('id="tbody-clientes"')[1].split("</tbody>")[0]
        assert "<button" not in cli_tb and "<a href=" not in cli_tb
        cot_tb = client.get("/cotizaciones").text.split('id="tbody-cotizaciones"')[1].split("</tbody>")[0]
        assert "btn-convertir-pedido-cot" not in cot_tb
        alm_html = client.get("/almacen").text
        assert "abrirEditarBom(" not in alm_html.split("Receta de Materiales (BOM)")[1].split("</tbody>")[0]
        assert 'data-hmflt="PRODUCCION"' in alm_html

        # 7. API /api/kpis/historial por D\u00eda y por Mes + 403 para REPARTIDOR
        for met in ("stock", "bolsas", "ingresos", "caja", "empaque"):
            for agr in ("dia", "mes"):
                rj = client.get(f"/api/kpis/historial?metric={met}&agrupacion={agr}")
                assert rj.status_code == 200, f"Error en historial {met}/{agr}"
                data = rj.json()
                assert data["metric"] == met and data["agrupacion"] == agr
                assert isinstance(data["resumen"], list) and isinstance(data["filas"], list)

        # Verificar bloqueo REPARTIDOR
        import security
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '1')")
            conn.execute(
                "INSERT OR IGNORE INTO usuarios(usuario, nombre, hash, rol, activo, session_version) "
                "VALUES ('repartidor_v81', 'Rep v81', ?, 'REPARTIDOR', 1, 1)",
                (security.hash_password("rep12345"),),
            )
        r_log = client.post("/login", data={"usuario": "repartidor_v81", "password": "rep12345"}, follow_redirects=False)
        assert r_log.status_code in (302, 303)
        assert client.get("/api/kpis/historial?metric=caja&agrupacion=dia").status_code == 403


def test_v82_pedidos_vuelto_yape_plin_caja_y_reportes(seeded_env, tmp_path, monkeypatch):
    """Valida v8.2.0:
    1. Balance estricto de <div> y <section> en templates clave (bug Caja corregido).
    2. Pedidos Programados sin botones inline (todo en detalle/acciones al tocar item).
    3. YAPE y PLIN separados + compatibilidad legacy YAPE_PLIN + calculadora de vuelto.
    4. Alertas de déficit de stock con '+ Registrar Producción' y enlace a '/almacen'.
    5. Reportes mensuales PDF (%PDF-1.4) + Excel (.xlsx 6 hojas) + respaldo en servidor + 403 REPARTIDOR.
    """
    from datetime import date
    import io
    import pathlib
    import re
    import openpyxl
    import app as erp_app
    import database
    import hielo_ops
    import security

    base_tpl = pathlib.Path(__file__).resolve().parent / "templates"
    for name in ("compras.html", "hielo.html", "inventario.html", "dashboard.html", "backups.html", "base.html"):
        s = (base_tpl / name).read_text(encoding="utf-8")
        s = re.sub(r"<script\b.*?</script>", "", s, flags=re.S | re.I)
        s = re.sub(r"<style\b.*?</style>", "", s, flags=re.S | re.I)
        s = re.sub(r"\{#.*?#\}", "", s, flags=re.S)
        s = re.sub(r"<!--.*?-->", "", s, flags=re.S)
        for tag in ("div", "section"):
            op = len(re.findall(rf"<{tag}\b", s, flags=re.I))
            cl = len(re.findall(rf"</{tag}\s*>", s, flags=re.I))
            assert op == cl, f"Desbalance <{tag}> en {name}: open={op}, close={cl}"

    # Redirigir backups de reportes a tmp_path para no ensuciar el repo
    monkeypatch.setattr(database, "REPORTES_BACKUP_DIR", tmp_path / "reportes")

    hoy = date.today().isoformat()
    per = hoy[:7]

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")

        # 1. /caja renderiza limpio con enlace a reportes mensuales
        caja_html = client.get("/caja").text
        assert "/export/resumen-mensual/pdf" in caja_html
        assert "/export/resumen-mensual/excel" in caja_html
        assert "Cap.: S/" in caja_html

        # 2. Ventas con YAPE, PLIN y pedido programado (genera déficit vs stock=0)
        r_yape = client.post("/hielo/ventas", data={
            "fecha": hoy, "producto": "ICE15KG", "cantidad": "5", "precio_unit": "3.00",
            "cliente_nombre": "Cliente Yape", "distrito": "Ancón", "medio_pago": "YAPE",
            "pagado": "15.00", "estado_entrega": "ENTREGADO", "periodo": per,
        }, follow_redirects=False)
        assert r_yape.status_code == 303

        r_plin = client.post("/hielo/ventas", data={
            "fecha": hoy, "producto": "ICE15KG", "cantidad": "4", "precio_unit": "3.00",
            "cliente_nombre": "Cliente Plin", "distrito": "Ancón", "medio_pago": "PLIN",
            "pagado": "12.00", "estado_entrega": "ENTREGADO", "periodo": per,
        }, follow_redirects=False)
        assert r_plin.status_code == 303

        r_prog = client.post("/hielo/ventas", data={
            "fecha": hoy, "producto": "ICE15KG", "cantidad": "10", "precio_unit": "2.50",
            "cliente_nombre": "Sra Programada", "telefono": "999111222", "distrito": "Ancón",
            "medio_pago": "YAPE", "pagado": "10.00", "estado_entrega": "PROGRAMADO",
            "fecha_entrega_programada": hoy, "periodo": per,
        }, follow_redirects=False)
        assert r_prog.status_code == 303

        # Legacy YAPE_PLIN sigue contabilizado en cierre de caja diario
        with database.db_session(seeded_env) as conn:
            conn.execute(
                "INSERT INTO hielo_ventas(fecha, cliente_nombre, producto, cantidad, precio_unit, subtotal, total, medio_pago, pagado, estado_pago) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (hoy, "Legacy YP", "ICE15KG", 2, 3.0, 6.0, 6.0, "YAPE_PLIN", 6.0, "PAGADO"),
            )
            cierre = hielo_ops.cierre_caja_diario_hielo(conn, hoy)
            assert cierre["ingresos_por_medio"]["YAPE"] == pytest.approx(25.00)
            assert cierre["ingresos_por_medio"]["PLIN"] == pytest.approx(12.00)
            assert cierre["ingresos_por_medio"]["YAPE_PLIN"] == pytest.approx(6.00)
            assert cierre["esperado_yape"] == pytest.approx(25.00)
            assert cierre["esperado_plin"] == pytest.approx(12.00)
            assert cierre["esperado_yape_plin"] == pytest.approx(43.00)
            assert "- Yape: S/ 25.00" in cierre["texto_whatsapp"]
            assert "- Plin: S/ 12.00" in cierre["texto_whatsapp"]

        # 3. Pedidos Programados sin botones inline + calculadora de vuelto + alertas déficit + preset 450 kg/d
        ped_html = client.get("/pedidos").text
        cards_prog = ped_html.split('id="cards-hielo-programados"')[1].split("</table>")[0]
        assert "abrirModalEntregarHielo(" not in cards_prog
        assert "abrirEditarVentaHielo(" not in cards_prog
        assert "abrirAnularVentaHielo(" not in cards_prog
        assert "Confirmar WA" in ped_html
        assert "hv-recibido" in ped_html and "ent-recibido" in ped_html and "mh-recibido" in ped_html and "ev-recibido" in ped_html
        assert "450 kg + Cám. + Mov. + Filt." in ped_html
        assert "Registrar Producción" in ped_html and 'href="/almacen"' in ped_html
        assert "YAPE" in ped_html and "PLIN" in ped_html

        dash_html = client.get("/").text
        assert "Registrar Producción" in dash_html and 'href="/almacen"' in dash_html

        # 4. Exportaciones PDF + Excel consolidado mensual + respaldo en servidor
        r_pdf = client.get(f"/export/resumen-mensual/pdf?periodo={per}&fase=TODOS")
        assert r_pdf.status_code == 200
        assert r_pdf.headers["content-type"].startswith("application/pdf")
        assert r_pdf.content.startswith(b"%PDF-1.4")

        r_xlsx = client.get(f"/export/resumen-mensual/excel?periodo={per}&fase=TODOS")
        assert r_xlsx.status_code == 200
        assert "spreadsheetml" in r_xlsx.headers["content-type"]
        wb = openpyxl.load_workbook(io.BytesIO(r_xlsx.content))
        assert wb.sheetnames == [
            "Resumen Ejecutivo", "Ventas y Pedidos", "Producciones",
            "Caja y Gastos", "Stock e Insumos", "Por Cobrar y Clientes",
        ]
        # Verificar que el resumen consolidado no devuelve ceros falsos
        ws_re = wb["Resumen Ejecutivo"]
        assert float(ws_re["B5"].value or 0) > 0  # Ventas Hielo (Pedidos)
        assert float(ws_re["B6"].value or 0) > 0  # Ingresos Hielo Cobrados
        assert int(ws_re["B16"].value or 0) == 11  # Bolsas 1.5 kg entregadas (5 Yape + 4 Plin + 2 legacy)

        r_save = client.post("/backups/guardar-resumen-mensual", data={
            "periodo": per, "fase": "TODOS", "next_url": "/backups",
        }, follow_redirects=False)
        assert r_save.status_code == 303
        reps = database.listar_reportes_respaldo()
        assert len(reps) == 2
        bk_html = client.get("/backups").text
        pdf_fn = next(x["filename"] for x in reps if x["tipo"] == "PDF")
        assert pdf_fn in bk_html
        assert client.get(f"/backups/reportes/descargar/{pdf_fn}").content.startswith(b"%PDF-1.4")
        assert client.post("/backups/reportes/eliminar", data={"filename": pdf_fn}, follow_redirects=False).status_code == 303
        assert len(database.listar_reportes_respaldo()) == 1

        # 5. Bloqueo 403 para REPARTIDOR en exportaciones mensuales
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '1')")
            conn.execute(
                "INSERT OR IGNORE INTO usuarios(usuario, nombre, hash, rol, activo, session_version) "
                "VALUES ('repartidor_v82', 'Rep v82', ?, 'REPARTIDOR', 1, 1)",
                (security.hash_password("rep12345"),),
            )
        r_log = client.post("/login", data={"usuario": "repartidor_v82", "password": "rep12345"}, follow_redirects=False)
        assert r_log.status_code in (302, 303)
        assert client.get(f"/export/resumen-mensual/pdf?periodo={per}").status_code == 403
        assert client.get(f"/export/resumen-mensual/excel?periodo={per}").status_code == 403


def test_v83_egresos_gerenciales_flujo_anual_y_crm_consumo(seeded_env):
    """Valida v8.3.0:
    1. Balance <div> y <section> en templates modificados.
    2. Egresos unificados en 5 grupos gerenciales (COGS, OPEX, INVENTARIO, ACTIVO, OTROS) en /caja.
    3. Flujo Neto en /pedidos separa periodo mensual, acumulado anual y saldo histórico respetando fase.
    4. Edición de clientes soporta zona personalizada, maps_url flexible y sedes integradas.
    5. Ficha 360 muestra Control Interno de Consumo por Producto (prom/pedido, prom/mes, semáforo).
    """
    from datetime import date, timedelta
    import pathlib
    import re
    import app as erp_app
    import database
    import models
    import services

    base_tpl = pathlib.Path(__file__).resolve().parent / "templates"
    for name in ("compras.html", "hielo.html", "clientes.html", "cliente_ficha.html", "base.html", "_gasto_unificado_modal.html"):
        s = (base_tpl / name).read_text(encoding="utf-8")
        s = re.sub(r"<script\b.*?</script>", "", s, flags=re.S | re.I)
        s = re.sub(r"<style\b.*?</style>", "", s, flags=re.S | re.I)
        s = re.sub(r"\{#.*?#\}", "", s, flags=re.S)
        s = re.sub(r"<!--.*?-->", "", s, flags=re.S)
        for tag in ("div", "section"):
            op = len(re.findall(rf"<{tag}\b", s, flags=re.I))
            cl = len(re.findall(rf"</{tag}\s*>", s, flags=re.I))
            assert op == cl, f"Desbalance <{tag}> en {name}: open={op}, close={cl}"

    # Clasificación gerencial (incluye alias histórico)
    assert models.clasificar_grupo_egreso("Energía / Congeladora") == "COGS"
    assert models.clasificar_grupo_egreso("Publicidad y Otros") == "OPEX"
    assert models.clasificar_grupo_egreso("Bolsas y Precintos") == "INVENTARIO"
    assert models.clasificar_grupo_egreso("Equipos / Maquinaria / Filtración") == "ACTIVO"
    assert models.clasificar_grupo_egreso("Misceláneos varios") == "OTROS"

    hoy = date.today()
    per_actual = hoy.strftime("%Y-%m")
    anio_actual = hoy.year
    anio_prev = anio_actual - 1
    fecha_prev = f"{anio_prev}-12-20"
    fecha_vieja_cli = (hoy - timedelta(days=25)).isoformat()

    with TestClient(erp_app.app, base_url="https://testserver") as client:
        with database.db_session(seeded_env) as conn:
            conn.execute("INSERT OR REPLACE INTO config(clave, valor) VALUES ('auth_requerida', '0')")

        # Gasto rápido histórico + compra SUNAT -> /caja muestra los 5 grupos gerenciales
        assert client.post("/caja/gasto", data={
            "fecha": hoy.isoformat(), "categoria": "Publicidad y Otros",
            "descripcion": "Volantes verano", "monto": "120.00", "medio_pago": "YAPE",
        }, follow_redirects=False).status_code == 303
        assert client.post("/caja/gasto", data={
            "fecha": hoy.isoformat(), "categoria": "Energía / Congeladora",
            "descripcion": "Luz máquina", "monto": "45.00", "medio_pago": "EFECTIVO",
        }, follow_redirects=False).status_code == 303

        caja_html = client.get("/caja").text
        for g in ("COGS", "OPEX", "INVENTARIO", "ACTIVO", "OTROS"):
            assert f'data-grp-flt="{g}"' in caja_html

        # Flujo Neto Opción A: mes vs año actual vs histórico total (respetando fase)
        with database.db_session(seeded_env) as conn:
            conn.execute(
                "INSERT INTO hielo_ventas(fecha, cliente_nombre, producto, cantidad, precio_unit, subtotal, total, medio_pago, pagado, estado_pago, periodo_contable) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (fecha_prev, "Venta 2026", "ICE15KG", 10, 3.0, 30.0, 30.0, "EFECTIVO", 30.0, "PAGADO", "PREOPERATIVO"),
            )
            conn.execute(
                "INSERT INTO hielo_gastos(fecha, categoria, descripcion, monto, medio_pago, periodo_contable) "
                "VALUES (?,?,?,?,?,?)",
                (fecha_prev, "Bolsas y Precintos", "Compra previa", 200.0, "EFECTIVO", "PREOPERATIVO"),
            )
            conn.execute(
                "INSERT INTO hielo_ventas(fecha, cliente_nombre, producto, cantidad, precio_unit, subtotal, total, medio_pago, pagado, estado_pago, periodo_contable) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (hoy.isoformat(), "Venta Actual", "ICE15KG", 20, 3.0, 60.0, 60.0, "YAPE", 60.0, "PAGADO", "PREOPERATIVO"),
            )
            res_mes = services.resumen_hielo(conn, periodo=per_actual, fase="PREOPERATIVO")
            res_todos = services.resumen_hielo(conn, periodo="TODOS", fase="PREOPERATIVO")
            assert res_mes["anio_ref"] == anio_actual
            # Año actual = +60 - 165 = -105 (NO mezcla los -170 del año anterior)
            assert res_mes["flujo_neto_anual"] == pytest.approx(-105.00)
            # Saldo acumulado histórico sí incluye año anterior (-170) + año actual (-105) = -275
            assert res_mes["saldo_acumulado_caja"] == pytest.approx(-275.00)
            assert res_todos["flujo_neto"] == pytest.approx(-275.00)

        ped_html = client.get(f"/pedidos?periodo={per_actual}&fase=PREOPERATIVO").text
        assert f"Flujo Neto ({per_actual})" in ped_html
        assert f"Año {anio_actual}:" in ped_html

        # Clientes: zona personalizada + maps_url sin https:// + meta_mensual decimal + sede integrada
        r_cli = client.post("/clientes/guardar", data={
            "nombre": "Licorería El Hielo Feliz",
            "doc_tipo": "6", "doc_num": "20555444333",
            "telefono": "988777666", "zona": "Zona Personalizada Norte",
            "maps_url": "Av. Grau 123, Ancón", "meta_mensual": "10.0",
            "sede_nombre": "Local Playa", "sede_distrito": "Ancón",
            "sede_direccion": "Malecón Ferreyros 45", "sede_maps": "Malecón Ferreyros 45, Ancón",
        }, follow_redirects=False)
        assert r_cli.status_code == 303

        with database.db_session(seeded_env) as conn:
            cli_row = conn.execute("SELECT id, zona, meta_mensual FROM clientes WHERE nombre='Licorería El Hielo Feliz'").fetchone()
            assert cli_row is not None
            cid = int(cli_row["id"])
            assert cli_row["zona"] == "Zona Personalizada Norte"
            assert int(cli_row["meta_mensual"]) == 10
            sedes = services.listar_sedes_cliente(conn, cid)
            assert len(sedes) == 1 and sedes[0]["nombre_sede"] == "Local Playa"
            # Simular compra entregada hace 25 días -> semáforo ROJO (sin frecuencia manual, default 15d)
            conn.execute(
                "INSERT INTO hielo_ventas(fecha, cliente_id, cliente_nombre, producto, cantidad, precio_unit, subtotal, total, medio_pago, pagado, estado_pago, estado_entrega) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (fecha_vieja_cli, cid, "Licorería El Hielo Feliz", "ICE15KG", 12, 2.5, 30.0, 30.0, "YAPE", 30.0, "PAGADO", "ENTREGADO"),
            )
            ficha = services.ficha_cliente(conn, cid)
            assert len(ficha["consumo_por_producto"]) == 1
            cp = ficha["consumo_por_producto"][0]
            assert cp["codigo"] == "ICE15KG"
            assert cp["prom_por_pedido"] == pytest.approx(12.0)
            assert cp["semaforo"] == "ROJO"
            assert len(ficha["consumo_mensual"]) >= 1

        ficha_html = client.get(f"/clientes/{cid}").text
        assert "Control Interno de Consumo y Semáforo por Producto" in ficha_html
        assert "ROJO" in ficha_html
        assert "Historial Mensual de Consumo" in ficha_html
        assert 'type="text" name="maps_url"' in ficha_html

        cli_html = client.get("/clientes").text
        assert 'type="text" name="maps_url"' in cli_html
        assert "cli-sedes-panel" in cli_html
        assert "ROJO" in cli_html
