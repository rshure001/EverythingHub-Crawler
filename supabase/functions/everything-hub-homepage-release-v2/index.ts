import "jsr:@supabase/functions-js/edge-runtime.d.ts";

const SOURCE_URL = "https://vdceayvfgkwpgwixrhwi.supabase.co/functions/v1/everything-hub-homepage-release";

Deno.serve(async (req: Request) => {
  if (req.method !== "GET" && req.method !== "HEAD") {
    return new Response("Method not allowed", {
      status: 405,
      headers: { "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store", "Allow": "GET, HEAD" },
    });
  }

  try {
    const upstream = await fetch(SOURCE_URL, {
      method: "GET",
      headers: { "Accept": "text/html" },
      cache: "no-store",
      redirect: "follow",
    });
    const html = await upstream.text();

    if (!upstream.ok) {
      return new Response(html || "Homepage source unavailable", {
        status: upstream.status,
        headers: { "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store" },
      });
    }

    if (!/<!doctype html|<html[\s>]/i.test(html)) {
      return new Response("Homepage source did not return an HTML document", {
        status: 502,
        headers: { "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store" },
      });
    }

    return new Response(req.method === "HEAD" ? null : html, {
      status: 200,
      headers: {
        "Content-Type": "text/html; charset=utf-8",
        "Cache-Control": "no-store, max-age=0",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "strict-origin-when-cross-origin",
        "X-EH-Homepage-Content-Type": "html-v2",
        "X-EH-Homepage-Source-Content-Type": upstream.headers.get("content-type") || "unknown",
      },
    });
  } catch (_error) {
    return new Response("Homepage release proxy unavailable", {
      status: 502,
      headers: { "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store" },
    });
  }
});