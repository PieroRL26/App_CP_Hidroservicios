# ACQUA Nova ERP v2.4 · Planta Embotelladora de Agua de Mesa (300 LPH) · Ancón, Lima Norte (RMT SUNAT)

Aplicación web ERP integral desarrollada en **Python (FastAPI + SQLite + Jinja2 + Pandas/OpenPyXL)** con **Clean UI (Tailwind CSS + DaisyUI + Chart.js)**, diseñada para gestionar una planta embotelladora de agua de mesa de 300 LPH bajo el **Régimen MYPE Tributario (RMT)** en Perú.

---

## Novedades Versiones 2.3 – 2.4

- **Versión Centralizada (`APP_VERSION`) y Aislamiento de Producción:** Definición única de versión en `models.py` y protección de arranque mediante `ERP_ENV=production` / `ERP_AUTO_SEED=0`.
- **Módulo de Rentabilidad y Costo Unitario Evolutivo (`/rentabilidad`):** Cálculo por producto (BOM Kardex, lotes, CIF/depreciación, OPEX y reparto), historial mensual evolutivo, punto de equilibrio y precio sugerido con IGV.
- **Reinicio `DATOS_REALES` Limpio en Cero + Correcciones SUNAT/Negocio:** Limpieza integral de compras/activos demo y flujo de caja, asiento de cobranza por fecha real de cobro en Libro Diario PLE 5.3, tipo de documento de tercero dinámico y Radar 2.0 dinámico para productos nuevos.

---

## Novedades Versión 2.2

- **Centro de Alertas con Acción Directa:** Tarjetas organizadas por criticidad y módulo (`Calidad DIGESA`, `Equipos y Mant.`, `Inventario / BOM`, `Radar 2.0`, `Ventas y CxC`) con botón directo para atender cada alerta.
- **Lanzadores Portables (`.desktop` y `run_erp.sh`):** Uso de ruta relativa (`%k`) y detección automática de carpeta movida/renombrada (reconstruye `.venv_erp` si cambia de ubicación y ejecuta `python -m uvicorn`).
- **Bonificaciones como Ítems Independientes (SUNAT Ley IGV + UBL 2.1):** Consolidación exacta por producto bonificado en su propia fila (`Afectación IGV Cód. 15`, `Tributo 9996 GRA`, `Valor Ref. Unit.`, importe a cobrar `S/ 0.00`, `Leyenda 1002`) y exportación `📄 JSON UBL 2.1` en `/comprobantes`.
- **Kardex Valorizado y BOM Diferenciado 20L vs 10L (`/inventario`):** Insumos separados para Bidón 20L (`TAPA20`, `PREC20`, `ETIQ20`, `CANO20`) y Botella 10L (`TAPA10`, `PREC10`, `ETIQ10`), receta BOM editable por producto y exportación `Kardex CSV`.
- **Exportación de Catálogo Web (`/productos` & `/api/public/catalogo.json`):** Descarga en JSON, Script JS (`ACQUA_CATALOGO.cotizar`) y CSV, además de endpoint público con CORS para otro proyecto web.
- **Cloudflare Workers (`deploy/cloudflare-worker/`):** Proxy preconfigurado para desplegar en `pierorondan123.workers.dev`.

---

## Estructura del Proyecto (v2.0 Modular)

```text
├── app.py                  # Servidor FastAPI, manejo de sesiones/RBAC y registro de APIRouters
├── routers/                # Módulos FastAPI separados por dominio (APIRouter)
│   ├── deps.py             # Contexto Jinja2, autenticación y control de acceso por rol
│   ├── dashboard.py        # Módulo 7: Dashboard Ejecutivo de KPIs y Healthcheck
│   ├── produccion.py       # Módulos 1 y 2: Producción 300 LPH, Inventario y Calidad DIGESA
│   ├── activos.py          # Módulo 3: Activos Fijos RYO y Mantenimiento Preventivo
│   ├── ventas.py           # Módulo 4: Ventas Escalonadas, Bonificaciones y Envases
│   ├── productos.py        # Gestor de Productos, Tarifas Escalonadas, Bonos y Catálogos
│   ├── comprobantes.py     # Emisor Multi-producto (Boleta, Factura, Cotización) y Plantilla
│   ├── crm.py              # CRM Clientes, Radar 2.0, Hoja de Ruta y WhatsApp Booster
│   ├── finanzas.py         # Módulo 5 + Finanzas: Compras, Préstamos, Personal y Archivo Digital
│   ├── tributario.py       # Módulo 6: F.621, Anual RMT, TXT SUNAT (PLE/SIRE) y Excel
│   ├── backups.py          # Gestor de Base de Datos, Auto-Backup, Restauración y Reinicio
│   └── admin.py            # Login, Configuración de Empresa, Usuarios/Roles y Auditoría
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

## Novedades Versión 2.1

- **Clean UI Mejorada & Menú Lateral Colapsable:** Badges `.pill-*` sin recortes para estados críticos (`CUARENTENA`, `VENCIDO`, `LIBERADO`, `OK`, `REPONER`), paleta azul corporativa y sidebar desplegable/ocultable por secciones (`localStorage`).
- **Gestor de Productos, Tarifas Escalonadas y Bonificaciones (`/productos`):** CRUD completo de productos, tramos de precios por volumen y bonos automáticos (ej. botellones 10L de regalo), más listas desplegables extensibles (`➕ Agregar nuevo...` via `/api/catalogos`).
- **Emisor de Boletas, Facturas y Cotizaciones (`/comprobantes`):** Carrito multi-producto con cálculo automático de bonificaciones y editor de plantilla imprimible A4 / Ticket 80mm.
- **Gestor Dedicado de Base de Datos y Backups (`/backups`):** Respaldo manual/descarga, backup automático configurable por horas, restauración `.db` y reinicios controlados (`DEMO`, `SOLO_PLANTA`, `DATOS_REALES`).
- **CRM & Edición Integral:** Edición completa de clientes con Google Maps URL y comentario, edición de insumos/envases y edición de calidad/inocuidad (re-evaluando cuarentena sanitaria), además de soporte multi-producto con bonos en Ventas y WhatsApp Booster.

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
