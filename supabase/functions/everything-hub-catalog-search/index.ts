import "jsr:@supabase/functions-js/edge-runtime.d.ts";
import { boundedInteger, normalizeQuery } from "./params.mjs";
import { loadPageDerivedCatalogPreview, searchPageDerivedCatalogPreview, resolveRecordRelatedCatalogPreview } from "./page-derived-catalog-preview.mjs";
import { searchPublicCrawlerIndex } from "../everything-hub-web-search/static-query-index.mjs";

const cors = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "authorization, x-client-info, apikey, content-type",
  "Access-Control-Allow-Methods": "GET, OPTIONS",
  "Content-Type": "application/json; charset=utf-8",
};
const json = (body: unknown, status = 200, cache = "no-store") =>
  new Response(JSON.stringify(body), { status, headers: { ...cors, "Cache-Control": cache } });

const cleanTitle = (value: unknown) => {
  let title = String(value || "Untitled page").replace(/\\s+/g, " ").trim();
  title = title.replace(/\\s+(?:[A-Za-z0-9&'’-]+\\s+){1,5}Logo\\s+(?:Desktop|Mobile)\\b.*$/i, "");
  title = title.replace(/\\s+(?:Hamburger Menu Icon|Close Button|Account Information|Skip to content)\\b.*$/i, "");
  return title.slice(0, 240);
};

async function queryDerivedCatalog(query: string, limit: number, offset = 0) {
  const pageSearch: any = await searchPublicCrawlerIndex(query, null, limit, offset);
  const pages = Array.isArray(pageSearch.results) ? pageSearch.results : [];
  if (!pages.length) return null;
  const topicId = "query:" + encodeURIComponent(query.slice(0, 120));
  const matchedRecords = pages.map((page: any, index: number) => {
    const title = cleanTitle(page.title);
    const entryQuery = title || query.slice(0, 120);
    const entryId = "query:" + encodeURIComponent(entryQuery);
    const sourceUrl = String(page.url || "");
    return {
      record_id: "page:" + encodeURIComponent(sourceUrl).slice(0, 120) + ":" + String(offset + index + 1),
      record_catalog_id: entryId,
      shared_catalog_ids: [entryId, topicId],
      title,
      record_type: "page",
      source_url: sourceUrl,
      description: String(page.snippet || page.description || page.text || "").slice(0, 700),
      last_seen_at: page.fetchedAt || page.publishedAt || null,
      source_policy_review_status: "not_reviewed",
      record_level_clearance: "not_reviewed",
      commercial_eligible: false,
      preview_only: true,
    };
  });
  const partial = Boolean(pageSearch.candidateTruncated || pageSearch.hasMore);
  return {
    catalog_id: topicId,
    catalog_title: query + " — indexed page collection preview" + (partial ? " (partial)" : ""),
    title: query + " — indexed page collection preview" + (partial ? " (partial)" : ""),
    catalog_type: "query-derived page collection",
    record_type: "page",
    catalog_status: "candidate_needs_source_validation",
    catalog_origin: "public-crawler-query-index",
    evidence_strength: "medium",
    source_terms_status: "not_reviewed",
    source_policy_review_status: "not_reviewed",
    record_level_clearance: "not_reviewed",
    rights_status: "publicly_accessible_not_cleared_for_redistribution",
    commercial_eligible: false,
    preview_only: true,
    query_intent: "topic",
    relevance_class: "query-derived-page-collection",
    relevance_label: "indexed page collection preview",
    record_count: matchedRecords.length,
    total_candidate_page_count: Number(pageSearch.totalCandidatePageCount || pageSearch.candidatePageCount) || pages.length,
    source_page_count: Number(pageSearch.indexedPages) || 0,
    source_page_updated_at: pageSearch.updatedAt
      ? new Date(Number(pageSearch.updatedAt) * 1000).toISOString()
      : null,
    matched_records: matchedRecords,
    url: String(pages[0]?.url || ""),
    snippet: "Query-indexed page collection preview. Counts reflect a bounded candidate set; source terms and individual record rights have not been cleared.",
    candidate_truncated: partial,
    offset,
    limit,
  };
}

Deno.serve(async (req: Request) => {
  if (req.method === "OPTIONS") return new Response(null, { status: 204, headers: cors });
  if (req.method !== "GET") return json({ error: "GET required" }, 405);

  const url = new URL(req.url);
  const query = normalizeQuery(url.searchParams.get("q"));
  const limit = boundedInteger(url.searchParams.get("limit"), 5, 1, 8);
  const recordCatalogId = String(url.searchParams.get("record_catalog_id") || "").trim();
  if (recordCatalogId) {
    const sharedCatalogIds = String(url.searchParams.get("catalog_ids") || "")
      .split(",").map((id) => id.trim()).filter(Boolean);
    const relatedLimit = boundedInteger(url.searchParams.get("limit"), 20, 1, 50);
    const offset = boundedInteger(url.searchParams.get("offset"), 0, 0, 5000);
    try {
      const network = await loadPageDerivedCatalogPreview();
      const recordCatalog = await resolveRecordRelatedCatalogPreview(
        recordCatalogId, sharedCatalogIds, network, relatedLimit, offset,
      );
      if (recordCatalog) {
        return json({
          ...recordCatalog,
          catalogPreview: {
            status: network.freshnessMatch ? "candidate-preview" : "stale-candidate-preview",
            previewOnly: true,
            generatedAt: network.generatedAt || null,
            recordCount: Number(network.recordCount) || 0,
            recordsPublished: Number(network.metrics?.records_published) || 0,
            rightsReviewRequired: true,
          },
        }, 200, "public, max-age=15, stale-while-revalidate=30");
      }
    } catch (error) {
      const detail = error instanceof Error ? error.message : String(error);
      console.error("Record catalog snapshot lookup unavailable:", detail.slice(0, 180));
    }
    if (recordCatalogId.startsWith("query:")) {
      try {
        const nestedQuery = decodeURIComponent(recordCatalogId.slice("query:".length)).slice(0, 120);
        if (nestedQuery) {
          const nested = await queryDerivedCatalog(nestedQuery, relatedLimit, offset);
          if (nested) {
            return json({
              ...nested,
              catalogPreview: {
                status: "query-derived-candidate-preview",
                previewOnly: true,
                rightsReviewRequired: true,
                queryIndexed: true,
              },
            }, 200, "public, max-age=15, stale-while-revalidate=30");
          }
        }
      } catch (error) {
        const detail = error instanceof Error ? error.message : String(error);
        console.error("Query-derived nested catalog unavailable:", detail.slice(0, 180));
      }
    }
    return json({ error: "record_catalog_not_found" }, 404);
  }

  if (query.length < 2) {
    return json({
      catalogResults: [],
      catalogPreview: { status: "candidate-preview", previewOnly: true, resultCount: 0 },
      query,
    }, 200, "public, max-age=15, stale-while-revalidate=30");
  }

  let network: any = null;
  let previewError: string | null = null;
  try {
    network = await loadPageDerivedCatalogPreview();
    const catalogResults = await searchPageDerivedCatalogPreview(query, network, limit);
    if (catalogResults.length) {
      const freshnessMatch = Boolean(network.freshnessMatch);
      return json({
        query,
        catalogResults,
        catalogPreview: {
          status: freshnessMatch ? "candidate-preview" : "stale-candidate-preview",
          previewOnly: true,
          analysisVersion: network.analysisVersion,
          generatedAt: network.generatedAt || null,
          sourceIndexPages: network.sourceIndexPages || 0,
          sourceIndexUpdatedAt: network.sourceIndexUpdatedAt || null,
          pageIndexPages: network.pageIndexPages || 0,
          pageIndexUpdatedAt: network.pageIndexUpdatedAt || null,
          catalogCount: Number(network.catalogCount) || 0,
          recordCount: Number(network.recordCount) || 0,
          recordsPublished: Number(network.metrics?.records_published) || 0,
          sourceTermsReviewedRecords: Number(network.metrics?.source_terms_reviewed_records) || 0,
          resultCount: catalogResults.length,
          freshnessMatch,
          stale: Boolean(network.stale),
        },
      }, 200, "public, max-age=15, stale-while-revalidate=30");
    }
  } catch (error) {
    previewError = error instanceof Error ? error.message : String(error);
    console.error("Catalog snapshot preview unavailable:", previewError.slice(0, 180));
  }

  try {
    const fallback = await queryDerivedCatalog(query, limit);
    if (fallback) {
      return json({
        query,
        catalogResults: [fallback],
        catalogPreview: {
          status: "query-derived-candidate-preview",
          previewOnly: true,
          queryIndexed: true,
          rightsReviewRequired: true,
          sourceIndexPages: Number(fallback.source_page_count) || 0,
          pageIndexPages: Number(fallback.source_page_count) || 0,
          pageIndexUpdatedAt: fallback.source_page_updated_at || null,
          candidatePageCount: Number(fallback.total_candidate_page_count) || 0,
          catalogCount: 1,
          recordCount: Number(fallback.record_count) || 0,
          recordsPublished: 0,
          sourceTermsReviewedRecords: 0,
          resultCount: 1,
          fallbackUsed: true,
          snapshotError: previewError ? "catalog_snapshot_unavailable" : undefined,
        },
      }, 200, "public, max-age=15, stale-while-revalidate=30");
    }
  } catch (error) {
    const detail = error instanceof Error ? error.message : String(error);
    console.error("Query-derived catalog fallback unavailable:", detail.slice(0, 180));
    previewError = previewError || detail;
  }

  return json({
    query,
    catalogResults: [],
    catalogPreview: {
      status: "unavailable",
      previewOnly: true,
      resultCount: 0,
      error: "catalog_preview_temporarily_unavailable",
    },
  }, previewError ? 503 : 200);
});
