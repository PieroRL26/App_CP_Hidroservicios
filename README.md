# ACQUA Nova ERP v2.0 · Planta Embotelladora de Agua de Mesa (300 LPH) · Ancón, Lima Norte (RMT SUNAT)

Aplicación web ERP integral desarrollada en **Python (FastAPI + SQLite + Jinja2 + Pandas/OpenPyXL)** con **Clean UI (Tailwind CSS + DaisyUI + Chart.js)**, diseñada para gestionar una planta embotelladora de agua de mesa de 300 LPH bajo el **Régimen MYPE Tributario (RMT)** en Perú.

---

## Estructura del Proyecto (v2.0 Modular)

```text
├── app.py                  # Servidor FastAPI, manejo de sesiones/RBAC y registro de APIRouters
├── routers/                # Módulos FastAPI separados por dominio (APIRouter)
│   ├── deps.py             # Contexto Jinja2, autenticación y control de acceso por rol
│   ├── dashboard.py        # Módulo 7: Dashboard Ejecutivo de KPIs y Healthcheck
│   ├── produccion.py       # Módulos 1 y 2: Producción 300 LPH, Inventario y Calidad DIGESA
│   ├── activos.py          # Módulo 3: Activos Fijos RYO y Mantenimiento Preventivo
│   ├── ventas.py           # Módulo 4: Ventas Escalonadas, Cobranzas y Envases
│   ├── crm.py              # CRM Clientes, Radar 2.0, Hoja de Ruta y WhatsApp Booster
│   ├── finanzas.py         # Módulo 5 + Finanzas: Compras, Préstamos, Personal y Archivo Digital
│   ├── tributario.py       # Módulo 6: F.621, Anual RMT, TXT SUNAT (PLE/SIRE) y Excel
│   └── admin.py            # Login, Configuración de Empresa, Usuarios/Roles, Auditoría y Backups
├── database.py             # Esquema SQLite relacional único (erp_acqua.db) y Backups
├── security.py             # Hashing PBKDF2, cookies HMAC-SHA256, RBAC y Log de Auditoría
├── models.py               # Catálogos, BOM, rangos QC, tipos doc SUNAT y Pydantic
├── services.py             # Lógica de negocio (reglas sanitarias DIGESA y tributarias SUNAT)
├── prediction_engine.py    # Módulo 8: predicción de consumo, semáforo, fidelización, WhatsApp
├── sunat_exporter.py       # Exportador TXT SUNAT: PLE 14.1 (RVIE), PLE 8.1 (RCE), PLE 5.3
├── excel_exporter.py       # Exportador .xlsx de 6 pestañas conectadas por fórmulas
├── seed.py                 # Semilla demo completa v2.0
├── test_erp.py             # Suite de pruebas automatizadas (pytest)
├── templates/              # Vistas Clean UI (Tailwind CSS + DaisyUI + Chart.js)
├── static/                 # JS, CSS y Media Manager `/static/promos`
└── deploy/                 # Scripts systemd + Cloudflare Tunnel
```

---

## Novedades Versión 2.0

1. **Clean UI + Configuración y Seguridad (`/configuracion`, `/login`):**
   - Interfaz clara con Tailwind CSS + DaisyUI.
   - Panel editable de **Marca Comercial, Empresa, RUC (con fecha de obtención), Registro Sanitario DIGESA, Fecha de instalación e Inicio de operaciones**.
   - Control de Roles (**ADMIN**, **OPERADOR**, **VENTAS**) y **Log de Auditoría** que registra creación, edición, eliminación, liberaciones sanitarias, exportaciones y respaldos.
   - Usuarios iniciales: `admin / admin123`, `operador / operador123`, `ventas / ventas123`.
2. **CRM de Clientes, Radar 2.0 y Hoja de Ruta (`/clientes`, `/radar-reposicion`, `/logistica`):**
   - Ficha 360° por cliente con historial de compras, saldo de envases y ajuste manual de frecuencia.
   - Radar 2.0 con selección de clientes para generar **Hoja de Reparto** (vista móvil e imprimible PDF) con totales exactos de carga del camión.
3. **WhatsApp Booster y Media Manager (`/crm-whatsapp`):**
   - Plantillas categorizadas (**OFRECER**, **NEGOCIAR**, **CONCRETAR**) con cálculo automático de monto según tarifario escalonado y descuento mensual.
   - Carpeta `/static/promos` para subir y administrar flyers promocionales.
4. **Finanzas, Préstamos, Personal, Archivo Digital y Backups (`/finanzas`, `/configuracion`):**
   - Préstamos bancarios/personales con tabla de amortización francesa conectada al **Flujo de Caja Real** (sin alterar impuestos SUNAT).
   - Pagos de personal (salarios y bonificaciones) enlazados al registro de gastos (`PLA`).
   - Archivo Digital para PDF/fotos de facturas de proveedores y certificados sanitarios.
   - Descarga y restauración segura del archivo `.db`.
5. **Módulo Tributario SUNAT (`/tributario`):**
   - Emisión y descarga directa de TXT **PLE 14.1 (RVIE)**, **PLE 8.1 (RCE)**, **PLE 5.3 (Diario PCGE)** y libro **Excel RMT (.xlsx)** de 6 pestañas conectadas.

---

## Arranque Local y Pruebas

- **Linux:** `./run_erp.sh` o `uvicorn app:app --reload`
- **Windows:** doble clic en `iniciar_erp.bat`
- **Pruebas:** `pytest -v test_erp.py`
