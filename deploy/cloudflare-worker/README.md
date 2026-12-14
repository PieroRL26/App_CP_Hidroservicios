# Cloudflare Worker (`pierorondan123.workers.dev`) para ACQUA Nova ERP

- **Account ID:** `372e8ed1c8c23536f1ff0f8bb03817cc`
- **Subdominio Workers:** `https://acqua-erp.pierorondan123.workers.dev`

## Opción A: Publicar usando Cloudflare Worker (link fijo gratuito en `*.workers.dev`)

1. En tu servidor Linux (donde ya corre el ERP en puerto `8000` o vía Docker `acqua-erp`), expón el origen por HTTPS sin dominio propio usando `cloudflared` (Quick Tunnel) o `tailscale funnel`:
   ```bash
   cloudflared tunnel --url http://127.0.0.1:8000
   ```
   Copia la URL `https://xxxx.trycloudflare.com` (o usa tu túnel nombrado gratuito en Zero Trust).

2. Desde esta carpeta (`deploy/cloudflare-worker/`), guarda la URL de origen y despliega:
   ```bash
   npx wrangler login
   npx wrangler secret put ORIGIN_URL    # pega tu URL https://xxxx.trycloudflare.com
   npx wrangler deploy
   ```
   El ERP quedará publicado en `https://acqua-erp.pierorondan123.workers.dev` y el catálogo web para tu otro proyecto quedará en:
   `https://acqua-erp.pierorondan123.workers.dev/api/public/catalogo.json`

## Opción B: Reutilizar tu contenedor `cloudflared` ya activo en el servidor

Tu servidor ya tiene el contenedor `cloudflared` corriendo. En **Cloudflare Zero Trust → Networks → Tunnels → Public Hostname** puedes agregar directamente la ruta apuntando a `http://192.168.0.200:8000` (o `http://host.docker.internal:8000`) sin levantar otro túnel adicional.
