import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';
import { createServer } from 'vite';

let server, api, merge;
const originalFetch = globalThis.fetch;
const scope = { context: 'a'.repeat(64), database_id: 'b'.repeat(32), write_epoch: 'c'.repeat(32) };
const reviewed = { venue_mic: 'XNAS', display_symbol: 'Ab.C', name: ' Cafe\u0301 ', asset_type: 'etf',
  currency: 'USD', sector: null, listing_reference: ' Test <evidence> ' };
const saved = { version: 1, operation_id: 'd'.repeat(32), database_id: scope.database_id, write_epoch: scope.write_epoch, command: reviewed };
const headers = { 'X-RiskEngine-Database-Context': scope.context };
const instrument = { id: '9223372036854775807', id_status: 'outside_js_safe_integer', name: 'Legacy', ticker: 'OLD',
  asset_type: 'stock', currency: 'EUR', sector: null, primary_source: 'test', listing_identity: 'unverified',
  catalog_origin: 'inherited_unknown', metadata_status: 'as_recorded' };
const signal = () => new AbortController().signal;

before(async () => {
  server = await createServer({ configFile: false, server: { middlewareMode: true, hmr: false, ws: false, watch: null } });
  api = await server.ssrLoadModule('/src/api/catalog.ts');
  ({ mergeCatalogPages: merge } = await server.ssrLoadModule('/src/pages/Instruments.tsx'));
});
after(async () => { globalThis.fetch = originalFetch; await server?.close(); });

test('review validation preserves strings and measures code points', () => {
  assert.deepEqual(api.commandErrors(reviewed), {});
  assert.deepEqual(api.commandErrors({ ...reviewed, name: '😀'.repeat(256), sector: '😀'.repeat(128),
    listing_reference: '😀'.repeat(2048) }), {});
  for (const [field, value] of Object.entries({ display_symbol: '-ABC', name: '😀'.repeat(257),
    sector: ' ', listing_reference: 'abc\ud800', venue_mic: 'NYSE', currency: 'GBP', asset_type: 'bond' })) {
    assert.ok(api.commandErrors({ ...reviewed, [field]: value })[field], field);
  }
  assert.ok(api.commandErrors({ ...reviewed, name: 'test\u0000' }).name);
  assert.ok(api.commandErrors({ ...reviewed, display_symbol: 'ABC\n' }).display_symbol);
  const generated = api.makePending(reviewed, scope);
  assert.match(generated.operation_id, /^(?!0{32})[a-f0-9]{32}$/);
  assert.equal(generated.command.name, reviewed.name);
  assert.equal(generated.command.listing_reference, reviewed.listing_reference);
  assert.equal('context' in generated, false);
  assert.throws(() => api.parsePending(JSON.stringify({ ...saved, command: { ...reviewed, ticker: 'wrong' } })));
});

test('pending evidence remains separate and is verified before dispatch', () => {
  const values = new Map([['riskengine.cash.pending.v1', 'cash-evidence']]);
  const storage = { getItem: key => values.get(key) ?? null, setItem: (key, value) => values.set(key, value),
    removeItem: key => values.delete(key) };
  api.persistPending(storage, saved);
  assert.deepEqual(api.parsePending(storage.getItem(api.CATALOG_STORAGE)), saved);
  assert.throws(() => api.persistPending(storage, saved));
  assert.throws(() => api.clearPending(storage, { ...saved, operation_id: 'e'.repeat(32) }));
  api.clearPending(storage, saved);
  assert.deepEqual([...values], [['riskengine.cash.pending.v1', 'cash-evidence']]);
  assert.throws(() => api.persistPending({ ...storage, setItem() {} }, saved));
});

test('catalog reads preserve inherited exact IDs, literal query and revision', async () => {
  const revision = 'f'.repeat(64);
  globalThis.fetch = async (path, options) => {
    const url = new URL(path, 'http://local');
    assert.equal(url.searchParams.get('q'), 'A_%');
    assert.equal(url.searchParams.get('cursor'), 'seed');
    assert.equal(options.headers['X-RiskEngine-Database-Context'], scope.context);
    return Response.json({ instruments: [instrument], context: scope.context, next_cursor: null }, {
      headers: { ...headers, 'X-RiskEngine-Catalog-Revision': revision },
    });
  };
  const page = await api.searchCatalog('A_%', signal(), 'seed', scope.context);
  assert.equal(page.instruments[0].id, instrument.id);
  assert.equal(page.revision, revision);
  assert.equal(merge(page, page).instruments.length, 1);
  assert.equal(merge(page, { ...page, revision: 'e'.repeat(64) }), null);
  assert.equal(merge(page, { ...page, context: 'e'.repeat(64) }), null);
  globalThis.fetch = async path => {
    assert.ok(path.endsWith(instrument.id));
    return Response.json({ instrument, context: scope.context }, { headers });
  };
  assert.equal((await api.instrumentDetail(instrument.id, scope.context, signal())).instrument.id, instrument.id);
  await assert.rejects(api.instrumentDetail(9223372036854775807, scope.context, signal()));
});

test('availability requires coherent V3 binding and accepts explicit unavailability', async () => {
  let body = { available: true, binding: scope, reason: null, context: scope.context,
    schema_version: 3, schema_eligible: true, guidance: null };
  globalThis.fetch = async () => Response.json(body, { headers });
  assert.deepEqual(await api.catalogAvailability(signal()), body);
  body = { ...body, schema_version: 2 };
  await assert.rejects(api.catalogAvailability(signal()));
  body = { ...body, available: false, binding: null, reason: 'upgrade_required', schema_eligible: false };
  assert.equal((await api.catalogAvailability(signal())).reason, 'upgrade_required');
});

test('create and lookup check their operation, exact IDs, context and allowed outcome', async () => {
  let response = { status: 'committed', operation_id: saved.operation_id, instrument_id: instrument.id };
  let responseHeaders = headers;
  globalThis.fetch = async (path, options) => {
    if (options.method === 'POST') {
      assert.deepEqual(JSON.parse(options.body), { ...reviewed, ...scope, operation_id: saved.operation_id });
      assert.equal(options.headers['X-RiskEngine-Request'], '1');
    } else {
      assert.ok(path.endsWith(saved.operation_id));
      assert.equal(options.headers['X-RiskEngine-Write-Epoch'], saved.write_epoch);
      assert.equal(options.headers['X-RiskEngine-Database-Id'], saved.database_id);
    }
    return Response.json(response, { headers: responseHeaders });
  };
  assert.equal((await api.submitCatalog(saved, scope, signal())).instrument_id, instrument.id);
  response = { ...response, status: 'already_exists_exact' };
  assert.equal((await api.submitCatalog(saved, scope, signal())).status, 'already_exists_exact');
  await assert.rejects(api.lookupCatalog(saved, scope, signal()));
  response = { status: 'absent', operation_id: saved.operation_id };
  assert.equal((await api.lookupCatalog(saved, scope, signal())).status, 'absent');
  await assert.rejects(api.submitCatalog(saved, scope, signal()));
  await assert.rejects(api.lookupCatalog(saved, { ...scope, write_epoch: 'f'.repeat(32) }, signal()));
  response = { status: 'committed', operation_id: 'e'.repeat(32), instrument_id: '1' };
  await assert.rejects(api.submitCatalog(saved, scope, signal()));
  response = { ...response, operation_id: saved.operation_id, instrument_id: 1 };
  await assert.rejects(api.submitCatalog(saved, scope, signal()));
  response = { ...response, instrument_id: '1' };
  responseHeaders = { 'X-RiskEngine-Database-Context': 'e'.repeat(64) };
  await assert.rejects(api.submitCatalog(saved, scope, signal()));
});

test('typed failure and late responses preserve conservative evidence', async () => {
  globalThis.fetch = async () => Response.json({ reason: 'listing_conflict', attempt_outcome: 'rolled_back',
    operation_status: 'unresolved' }, { status: 409 });
  await assert.rejects(api.submitCatalog(saved, scope, signal()), error => api.definitiveFirstFailure(error));
  assert.equal(api.definitiveFirstFailure(new api.CatalogError('operation_conflict', 'rolled_back')), false);
  globalThis.fetch = async () => { throw new TypeError('network failed'); };
  await assert.rejects(api.submitCatalog(saved, scope, signal()), error => !api.definitiveFirstFailure(error));
  const controller = new AbortController();
  globalThis.fetch = async () => {
    controller.abort();
    return Response.json({ status: 'committed', operation_id: saved.operation_id, instrument_id: '1' }, { headers });
  };
  await assert.rejects(api.submitCatalog(saved, scope, controller.signal));
});
