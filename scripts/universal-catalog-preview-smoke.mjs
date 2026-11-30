import assert from 'node:assert/strict';

const base = process.env.EH_BACKEND_URL;
const key = process.env.EH_PUBLISHABLE_KEY;
assert.ok(base, 'EH_BACKEND_URL is required');
assert.ok(key, 'EH_PUBLISHABLE_KEY is required');
const origin = new URL(base);
assert.equal(origin.protocol, 'https:', 'first-party API must use HTTPS');

async function getSearch(query) {
  const url = new URL('everything-hub-catalog-search', origin.href.endsWith('/') ? origin.href : origin.href + '/');
  url.searchParams.set('q', query);
  url.searchParams.set('limit', '20');
  const response = await fetch(url, {
    headers: { accept: 'application/json', apikey: key },
    signal: AbortSignal.timeout(45000),
  });
  const text = await response.text();
  let data;
  try {
    data = JSON.parse(text);
  } catch {
    throw new Error(`Expected JSON for ${query}; HTTP ${response.status}; body: ${text.slice(0, 300)}`);
  }
  assert.equal(response.status, 200, `${query} returned HTTP ${response.status}: ${text.slice(0, 500)}`);
  return data;
}

let totalCatalogResults = 0;
let nasaSearch = null;

for (const query of ['NASA', 'Las Vegas', 'Rolex']) {
  const data = await getSearch(query);
  if (query === 'NASA') nasaSearch = data;
  assert.equal(data.query, query);
  assert.ok(Array.isArray(data.catalogResults), 'catalogResults must be an array on normal search responses');
  const preview = data.catalogPreview;
  assert.ok(preview && typeof preview === 'object', 'catalog preview metadata is required on normal search responses');
  assert.ok(['candidate-preview', 'stale-candidate-preview', 'query-derived-candidate-preview'].includes(preview.status),
    `candidate catalog snapshot unavailable: ${preview.status || preview.error || 'missing status'}`);
  assert.equal(preview.previewOnly, true);
  assert.ok(Number.isInteger(preview.pageIndexPages) && preview.pageIndexPages > 0,
    'catalog preview must identify the committed page-index size');
  assert.ok(typeof preview.pageIndexUpdatedAt === 'string' && preview.pageIndexUpdatedAt,
    'catalog preview must identify the committed page-index timestamp');
  assert.ok(Number(preview.catalogCount) > 0, 'catalog definitions must be loaded');
  assert.ok(Number(preview.recordCount) > 0, 'catalog records must be loaded');
  assert.equal(Number(preview.recordsPublished), 0, 'candidate records must remain unpublished');
  assert.equal(Number(preview.sourceTermsReviewedRecords), 0, 'unreviewed source records must not be labeled rights-reviewed');
  assert.equal(preview.resultCount, data.catalogResults.length);
  totalCatalogResults += data.catalogResults.length;
  for (const item of data.catalogResults) {
    assert.equal(item.preview_only, true);
    assert.equal(item.commercial_eligible, false);
    assert.equal(item.source_terms_status, 'not_reviewed');
    assert.equal(item.record_level_clearance, 'not_reviewed');
    assert.ok(item.catalog_id && item.title && item.url?.startsWith('https://'));
    for (const record of item.matched_records || []) {
      assert.ok(record.record_id && record.title && record.source_url?.startsWith('https://'));
    }
  }
  console.log(JSON.stringify({
    query,
    catalogResults: data.catalogResults.length,
    catalogCount: preview.catalogCount,
    recordCount: preview.recordCount,
    pageIndexPages: preview.pageIndexPages,
    freshness: preview.status,
    recordsPublished: preview.recordsPublished,
  }));
}
assert.ok(totalCatalogResults > 0, 'the candidate catalog search must return at least one relevant result across the smoke set');
console.log('PASS: isolated first-party catalog search exposes integrity-checked candidate catalog previews.');


async function getRecordCatalog(recordCatalogId) {
  const url = new URL('everything-hub-catalog-search', origin.href.endsWith('/') ? origin.href : origin.href + '/');
  url.searchParams.set('record_catalog_id', recordCatalogId);
  url.searchParams.set('limit', '8');
  const response = await fetch(url, {
    headers: { accept: 'application/json', apikey: key },
    signal: AbortSignal.timeout(45000),
  });
  const text = await response.text();
  let data;
  try {
    data = JSON.parse(text);
  } catch {
    throw new Error(`Expected JSON for nested catalog ${recordCatalogId}; HTTP ${response.status}; body: ${text.slice(0, 300)}`);
  }
  assert.equal(response.status, 200, `nested catalog ${recordCatalogId} returned HTTP ${response.status}: ${text.slice(0, 500)}`);
  return data;
}

// Verify the new bounded query-index fallback and a second-level catalog lookup.
// NASA is intentionally a broad topic with indexed pages but no guaranteed
// precomputed catalog, so it exercises the query-derived path.
const queryFallback = nasaSearch;
assert.ok(queryFallback, 'NASA smoke response should be retained from the initial query set');
assert.equal(queryFallback.catalogPreview.status, 'query-derived-candidate-preview',
  'NASA should use the query-index fallback when no precomputed catalog matches');
assert.equal(queryFallback.catalogPreview.previewOnly, true);
assert.equal(queryFallback.catalogPreview.queryIndexed, true);
assert.equal(queryFallback.catalogPreview.rightsReviewRequired, true);
assert.equal(queryFallback.catalogPreview.recordsPublished, 0);
assert.equal(queryFallback.catalogResults.length, 1);
const rootCatalogId = queryFallback.catalogResults[0].catalog_id;
assert.ok(rootCatalogId.startsWith('query:'), 'query-derived collection must have a stable query catalog ID');
assert.ok(queryFallback.catalogResults[0].matched_records.length > 0, 'query-derived collection must contain indexed page records');
const ownedRecord = queryFallback.catalogResults[0].matched_records.find(record =>
  record.record_catalog_id && record.title && record.title.trim().split(' ').filter(Boolean).length <= 6
) || queryFallback.catalogResults[0].matched_records[0];
const ownedCatalogId = ownedRecord.record_catalog_id;
assert.ok(ownedCatalogId && ownedCatalogId.startsWith('query:'), 'each indexed page record must own a stable catalog ID');

const nested = await getRecordCatalog(ownedCatalogId);
assert.equal(nested.catalogPreview.status, 'query-derived-candidate-preview');
assert.equal(nested.catalogPreview.previewOnly, true);
assert.equal(nested.catalogPreview.rightsReviewRequired, true);
assert.equal(nested.commercial_eligible, false);
assert.equal(nested.catalog_id, ownedCatalogId, 'nested lookup must open the selected page record\'s own catalog');
assert.ok(Array.isArray(nested.matched_records) && nested.matched_records.length > 0,
  'the topic catalog must open into its own page-level catalog');
assert.equal(Number(nested.recordsPublished || 0), 0);
console.log(JSON.stringify({
  query: 'NASA',
  rootCatalogId,
  ownedCatalogId,
  ownedRecordTitle: ownedRecord.title,
  rootRecords: queryFallback.catalogResults[0].matched_records.length,
  nestedRecords: nested.matched_records.length,
  status: nested.catalogPreview.status,
  previewOnly: nested.catalogPreview.previewOnly,
}));
console.log('PASS: query-index fallback and nested record-owned catalog are live.');
