/**
 * Cloudflare Worker Proxy para ACQUA Nova ERP
 * Subdomain: https://acqua-erp.pierorondan123.workers.dev
 */
export default {
  async fetch(request, env) {
    const originBase = (env.ORIGIN_URL || "").trim().replace(/\/+$/, "");
    if (!originBase) {
      return new Response(
        "Falta configurar el secreto ORIGIN_URL en Cloudflare Worker. Ejecuta: npx wrangler secret put ORIGIN_URL",
        { status: 503, headers: { "content-type": "text/plain; charset=utf-8" } }
      );
    }

    const reqUrl = new URL(request.url);
    const targetUrl = new URL(reqUrl.pathname + reqUrl.search, originBase);

    // Preflight CORS para API pública del catálogo /api/public/catalogo.json
    if (request.method === "OPTIONS" && reqUrl.pathname.startsWith("/api/public/")) {
      return new Response(null, {
        status: 204,
        headers: {
          "Access-Control-Allow-Origin": "*",
          "Access-Control-Allow-Methods": "GET, OPTIONS",
          "Access-Control-Allow-Headers": "Content-Type",
        },
      });
    }

    const headers = new Headers(request.headers);
    headers.set("X-Forwarded-Host", reqUrl.host);
    headers.set("X-Forwarded-Proto", "https");
    headers.set("Host", targetUrl.host);

    const init = {
      method: request.method,
      headers,
      redirect: "manual",
    };
    if (request.method !== "GET" && request.method !== "HEAD") {
      init.body = request.body;
    }

    const resp = await fetch(targetUrl.toString(), init);
    const outHeaders = new Headers(resp.headers);

    if (reqUrl.pathname.startsWith("/api/public/")) {
      outHeaders.set("Access-Control-Allow-Origin", "*");
    }

    // Reescribir Location de redirects hacia el Worker para conservar sesión en login/formularios
    const loc = outHeaders.get("Location");
    if (loc && loc.startsWith(originBase)) {
      outHeaders.set("Location", reqUrl.origin + loc.slice(originBase.length));
    }

    return new Response(resp.body, {
      status: resp.status,
      statusText: resp.statusText,
      headers: outHeaders,
    });
  },
};
