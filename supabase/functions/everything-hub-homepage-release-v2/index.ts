import "jsr:@supabase/functions-js/edge-runtime.d.ts";

const SOURCE_URL = "https://vdceayvfgkwpgwixrhwi.supabase.co/functions/v1/everything-hub-homepage-release";

Deno.serve(async (req: Request) => {
  if (req.method !== "GET" && req.method !== "HEAD") {
    return new Response("Method not allowed", {
      status: 405,
      headers: { "content-type": "text/plain; charset=utf-8", "cache-control": "no-store", "allow": "GET, HEAD" },
    });
  }

  try {
    const upstream = await fetch(SOURCE_URL, {
      method: "GET",
      headers: { "accept": "text/html" },
      cache: "no-store",
      redirect: "follow",
    });
    const html = await upstream.text();

    if (!upstream.ok) {
      return new Response(html || "Homepage source unavailable", {
        status: upstream.status,
        headers: { "content-type": "text/plain; charset=utf-8", "cache-control": "no-store" },
      });
    }

    if (!/<!doctype html|<html[\s>]/i.test(html)) {
      return new Response("Homepage source did not return an HTML document", {
        status: 502,
        headers: { "content-type": "text/plain; charset=utf-8", "cache-control": "no-store" },
      });
    }

    const response = new Response(req.method === "HEAD" ? null : html, {
      status: 200,
      headers: {
        "content-type": "text/html; charset=utf-8",
        "cache-control": "no-store, max-age=0",
        "x-content-type-options": "nosniff",
        "referrer-policy": "strict-origin-when-cross-origin",
        "x-eh-homepage-content-type": "html-v2",
        "x-eh-homepage-source-content-type": upstream.headers.get("content-type") || "unknown",
      },
    });
    response.headers.set("content-type", "text/html; charset=utf-8");
    response.headers.set("x-eh-homepage-content-type", "html-v2");
    return response;
  } catch (_error) {
    return new Response("Homepage release proxy unavailable", {
      status: 502,
      headers: { "content-type": "text/plain; charset=utf-8", "cache-control": "no-store" },
    });
  }
});
