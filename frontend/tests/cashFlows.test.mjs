import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';
import { createServer } from 'vite';

let server, api, session;
const originalFetch = globalThis.fetch;
const context = 'a'.repeat(64);
const db = { context, database_id: 'b'.repeat(32), write_epoch: 'c'.repeat(32) };
const pending = {
  version: 1, operation_id: 'd'.repeat(32), portfolio_id: 1, kind: 'deposit', amount: '000100.25000',
  date: '2028-02-29', database_id: db.database_id, write_epoch: db.write_epoch, uncertainty: 'initial',
};
const receipt = {
  status: 'committed', operation_id: pending.operation_id, portfolio_id: 1, kind: 'deposit',
  cash_flow_id: '9223372036854775807',
};

before(async () => {
  server = await createServer({ configFile: false, server: { middlewareMode: true, hmr: false, ws: false, watch: null } });
  api = await server.ssrLoadModule('/src/api/cashFlows.ts');
  session = await server.ssrLoadModule('/src/api/localSession.ts');
});
after(async () => { globalThis.fetch = originalFetch; await server?.close(); });

function memoryStorage() {
  const values = new Map();
  return {
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: key => values.delete(key),
  };
}

test('amount syntax preserves exact decimal text, including fractional and upper limits', () => {
  for (const valid of ['0.000001', '0.125', '000100.25000', '0.123456789012345', '1000000000000.00']) {
    assert.equal(api.isCashAmount(valid), true, valid);
  }
  for (const invalid of [true, 1, '.1', '1.', '+1', '-1', '1e3', '0', '0.0000009', '1000000000000.01',
    '0.1234567890123456', '1\n', '1'.padStart(65, '0'), '1,000', ' 1', 'NaN', 'Infinity']) {
    assert.equal(api.isCashAmount(invalid), false, String(invalid));
  }
  assert.equal(api.isCalendarDate('2028-02-29'), true);
  for (const invalid of ['2027-02-29', '0000-01-01', '2028-02-29\n', '2028-2-29']) assert.equal(api.isCalendarDate(invalid), false);
  assert.match(api.newOperationId(), /^(?!0{32})[a-f0-9]{32}$/);
});

test('cash availability and summaries require scoped valid values and preserve zero and null', async () => {
  let body = { available: true, reason: null, binding: db, portfolio_id: 1, today: pending.date, currency: 'USD', guidance: null };
  globalThis.fetch = async () => Response.json(body);
  assert.deepEqual(await api.cashAvailability(1), body);
  body = { ...body, today: '2028-02-30' };
  await assert.rejects(api.cashAvailability(1));
  body = { ...body, today: pending.date, available: false, reason: 'upgrade_required', binding: null, guidance: 'Offline' };
  assert.equal((await api.cashAvailability(1)).today, pending.date);
  body = { status: 'available', reason: null, portfolio_id: 1, currency: 'USD', as_of: pending.date,
    cash_balance: 0, net_external_contributions: 0, cash_revision: context };
  assert.equal((await api.cashSummary(1, pending.date)).cash_balance, 0);
  body = { ...body, status: 'unavailable', reason: 'currency_conflict', cash_balance: null, net_external_contributions: null };
  assert.equal((await api.cashSummary(1, pending.date)).cash_balance, null);
  body.cash_balance = 0;
  await assert.rejects(api.cashSummary(1, pending.date));
  body = { portfolio_id: 2, cash_revision: context };
  await assert.rejects(api.cashRevision(1));
});

test('pending record has a strict schema, retains prior uncertainty and cannot be replaced silently', () => {
  const storage = memoryStorage();
  api.saveCashPending(storage, pending);
  assert.deepEqual(JSON.parse(storage.getItem(api.CASH_STORAGE_KEY)), pending);
  const recovered = api.readCashPending(storage);
  assert.deepEqual(recovered, { ...pending, uncertainty: 'prior' });
  assert.throws(() => api.saveCashPending(storage, { ...pending, amount: '5' }));
  assert.throws(() => api.clearCashPending(storage, { ...pending, portfolio_id: 2 }));
  api.retainUncertainCash(storage, recovered);
  assert.equal(JSON.parse(storage.getItem(api.CASH_STORAGE_KEY)).uncertainty, 'prior');
  api.clearCashPending(storage, pending);
  assert.equal(storage.getItem(api.CASH_STORAGE_KEY), null);
  assert.equal(api.parseFrozenCash({ ...pending, context }), null);
  assert.equal(api.parseFrozenCash({ ...pending, amount: 100.25 }), null);
  storage.setItem(api.CASH_STORAGE_KEY, 'broken');
  assert.throws(() => api.readCashPending(storage));
  assert.throws(() => api.saveCashPending({ ...storage, getItem: () => null, setItem: () => { throw Error(); } }, pending));
});

test('commit and lookup acknowledgements authenticate the operation, portfolio, kind and string ID', async () => {
  let body = receipt;
  let sent;
  globalThis.fetch = async (url, options) => {
    sent = { url, options };
    return Response.json(body);
  };
  assert.equal(await api.submitCash(pending, db), 'committed');
  assert.deepEqual(JSON.parse(sent.options.body), {
    kind: 'deposit', amount: pending.amount, date: pending.date, operation_id: pending.operation_id,
    database_id: pending.database_id, write_epoch: pending.write_epoch, context,
  });
  assert.equal(sent.options.headers['X-RiskEngine-Request'], '1');
  const renewed = { ...db, context: 'e'.repeat(64) };
  assert.equal(await api.lookupCash({ ...pending, uncertainty: 'prior' }, renewed), 'committed');
  assert.ok(sent.url.endsWith('/operations/' + pending.operation_id));
  assert.equal(sent.options.headers['X-RiskEngine-Database-Context'], renewed.context);
  assert.equal(sent.options.headers['X-RiskEngine-Database-Id'], db.database_id);
  await assert.rejects(api.submitCash(pending, { ...db, write_epoch: 'f'.repeat(32) }));
  for (const bad of [{ ...receipt, operation_id: 'f'.repeat(32) }, { ...receipt, portfolio_id: 2 },
    { ...receipt, kind: 'withdrawal' }, { ...receipt, cash_flow_id: 5 }, { ...receipt, cash_flow_id: '9223372036854775808' }]) {
    body = bad;
    await assert.rejects(api.submitCash(pending, db), /acknowledgement/);
  }
  body = { status: 'absent', portfolio_id: 1, operation_id: pending.operation_id };
  assert.equal(await api.lookupCash(pending, renewed), 'absent');
  await assert.rejects(api.submitCash(pending, db));
  session.setFinancialDatabaseContext(context);
  await assert.rejects(api.lookupCash(pending, renewed), /context changed/);
  session.setFinancialDatabaseContext(null);
});

test('only trustworthy initial rejection is conclusive for the client pending record', async () => {
  globalThis.fetch = async () => Response.json({
    reason: 'insufficient_cash', attempt_outcome: 'rolled_back', operation_status: 'unresolved',
  }, { status: 422 });
  await assert.rejects(api.submitCash(pending, db), error => {
    assert.equal(api.canResolveRejectedAttempt(pending, error), true);
    assert.equal(api.canResolveRejectedAttempt({ ...pending, uncertainty: 'prior' }, error), false);
    return true;
  });
  for (const reason of ['stale_context', 'operation_conflict']) {
    assert.equal(api.canResolveRejectedAttempt(pending, new api.CashRequestError(reason, 'rolled_back')), false);
  }
  globalThis.fetch = async () => new Response('broken response', { status: 422 });
  await assert.rejects(api.submitCash(pending, db), error => !api.canResolveRejectedAttempt(pending, error));
});

test('cash invalidation events are scoped to the subscribed portfolio', () => {
  let calls = 0;
  const unsubscribe = api.onCashArtifactsInvalidated(1, () => calls++);
  api.invalidateCashArtifacts(2);
  assert.equal(calls, 0);
  api.invalidateCashArtifacts(1);
  unsubscribe();
  api.invalidateCashArtifacts(1);
  assert.equal(calls, 1);
});
