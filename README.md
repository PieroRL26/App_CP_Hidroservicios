# ACQUA Nova ERP · Planta Embotelladora de Agua de Mesa (300 LPH) · Ancón, Lima Norte (RMT SUNAT)

Aplicación web ERP integral desarrollada en **Python (FastAPI + SQLite + Jinja2 + Pandas/OpenPyXL)** con interfaz en **HTML5, Tailwind CSS y Chart.js**, diseñada para gestionar una planta embotelladora de agua de mesa de 300 LPH bajo el **Régimen MYPE Tributario (RMT)** en Perú.

---

## Estructura del Proyecto

```text
├── app.py                  # Servidor FastAPI, rutas HTML (8 módulos) y APIs REST
├── database.py             # Esquema SQLite relacional único (erp_acqua.db)
├── models.py               # Catálogos, BOM, rangos QC, tipos doc SUNAT y Pydantic
├── services.py             # Lógica de negocio: producción, calidad, RMT, KPIs
├── prediction_engine.py    # Módulo 8: predicción consumo, semáforo, fidelización, WhatsApp
├── sunat_exporter.py       # Exportador TXT SUNAT: PLE 14.1 (RVIE), PLE 8.1 (RCE), PLE 5.3
├── excel_exporter.py       # Exportador .xlsx de 6 pestañas conectadas por fórmulas
├── seed.py                 # Semilla demo: RYO S/ 25,000, Capital S/ 35,000, Radar Lima Norte
├── test_erp.py             # Suite de pruebas automatizadas (pytest)
├── templates/              # Vistas Jinja2 HTML5 + Tailwind CSS + Chart.js
├── static/                 # JS y CSS propios
├── deploy/                 # Scripts systemd + Cloudflare Tunnel para servidor Linux
├── iniciar_erp.bat         # Arranque con un clic en Windows
├── run_erp.sh              # Arranque en Linux
└── requirements.txt        # Dependencias Python
```

---

## Los 8 Módulos Interconectados

1. **Módulo 1 · Producción (300 LPH), Lotes, BOM y Rotulado** (`/produccion`, `/inventario`): código automático `LOTE-YYYYMM-NNN`, vencimiento automático y registro sanitario, explosión BOM (`AGUA10`, `BID20C`, `BID20R`), lavado/sanitización obligatorio para retornables, balance hídrico (entrada vs permeado vs rechazo OI), mermas y separación de consumibles vs flota/activos auxiliares.
2. **Módulo 2 · Calidad Fisicoquímica, Inocuidad y Liberación** (`/calidad`): 5 puntos de muestreo (`AGUA_CRUDA`, `POST_FILTROS`, `PERMEADO_OI`, `POST_UV_OZONO`, `PRODUCTO_TERMINADO`), ensayos microbiológicos, descargas VMA y **Bloqueo Sanitario** automático (`CUARENTENA`).
3. **Módulo 3 · Equipos RYO, Activos Fijos y Mantenimiento** (`/activos`): precargado con los 9 equipos de Inversiones RYO (`S/ 25,000` inc. IGV -> Base `S/ 21,186.44` + IGV `S/ 3,813.56`), depreciación tributaria 10% anual/mensual, flota comodato, contador de horas por lote y planes preventivos/calibración.
4. **Módulo 4 · Ventas, Tarifario Escalonado y Cuenta Corriente de Envases** (`/ventas`): precios con IGV 18% según volumen, Factura `01` / Boleta `03`, bloqueo estricto de lotes no liberados, alerta de descuento mensual de fidelización, cobranzas CxC y saldo de bidones/dispensadores prestados.
5. **Módulo 5 · Compras, Gastos y Capital de Trabajo** (`/compras`): Factura `01`, Boleta `03`, RxH `02` (retención 8% > S/ 1,500), FV `1683` (arrendamiento PN local/furgoneta < 2 TON), Servicios `14`, Planilla, Tasas; validación automática de **Bancarización Ley N° 28194** (`>= S/ 2,000` o `US$ 500`), aporte de capital `S/ 35,000` y comparativo **Estado de Resultados (P&L) vs Flujo de Caja Real**.
6. **Módulo 6 · Contabilidad Tributaria RMT y Exportación SUNAT / Excel** (`/tributario`): liquidación mensual F.621 con arrastre de crédito fiscal, pago a cuenta IR 1.0%, regularización anual RMT (10% hasta 15 UIT / 29.5% exceso), descarga TXT `PLE 14.1`, `PLE 8.1`, `PLE 5.3` (PCGE) y `.xlsx` de 6 pestañas conectadas.
7. **Módulo 7 · Dashboard Ejecutivo de KPIs** (`/`): métricas e indicadores en tiempo real con filtros de fecha/periodo y gráficas Chart.js.
8. **Módulo 8 · Radar de Reposición, Rutas por Zona y Fidelización** (`/radar-reposicion`): predicción de agotamiento de agua, semáforo Rojo/Ámbar/Verde, contador mensual + regla `"🎁 Toca descuento"`, filtros por zona de Lima Norte y botón inteligente de WhatsApp (`wa.me/51...`).

---

## Instalación y Arranque Local

### En Linux / macOS
```bash
python3 -m venv .venv_erp
source .venv_erp/bin/activate
pip install -r requirements.txt
python seed.py --reset
uvicorn app:app --reload
```
Abrir en el navegador: `http://127.0.0.1:8000`

### En Windows
- **Un solo clic:** doble clic en `iniciar_erp.bat` (crea `.venv_erp`, instala dependencias, ejecuta `seed.py` y abre `http://127.0.0.1:8000`).
- **Manual (PowerShell / CMD):**
```powershell
python -m venv .venv_erp
.\.venv_erp\Scripts\Activate.ps1
pip install -r requirements.txt
python seed.py --reset
uvicorn app:app --reload
```

---

## Pruebas Automatizadas
```bash
pytest -v test_erp.py
```

---

## Despliegue en Servidor Linux (`pieco-ts`) y Túnel Gratuito Cloudflare

1. En el servidor (`ssh pieco@100.116.127.124` o `ssh pieco-ts`):
```bash
curl -fsSL https://raw.githubusercontent.com/PieroRL26/App_CP_Hidroservicios/main/deploy/deploy_server.sh | bash
```
2. Publicar gratuitamente con Cloudflare Tunnel (sin costo):
```bash
# Opción A: Quick Tunnel gratuito sin dominio ni cuenta (URL https://*.trycloudflare.com)
bash ~/App_CP_Hidroservicios/deploy/setup_cloudflare.sh

# Opción B: Named Tunnel gratuito permanente (con token de Cloudflare Zero Trust)
bash ~/App_CP_Hidroservicios/deploy/setup_cloudflare.sh "<TU_CLOUDFLARE_TUNNEL_TOKEN>"
```

