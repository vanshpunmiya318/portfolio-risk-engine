import { apiFetch } from './localSession.ts';

export type Movement = 'deposit' | 'withdrawal';
export type Binding = { context: string; database_id: string; write_epoch: string };
export type MovementDraft = { kind: Movement; amount: string; date: string };
export type FrozenCash = MovementDraft & {
  version: 1; operation_id: string; portfolio_id: number; database_id: string; write_epoch: string;
  uncertainty: 'initial' | 'prior';
};
export type Availability = {
  available: boolean; today: string; currency: string; portfolio_id: number; binding: Binding | null;
  reason: CashReason | null; guidance: string | null;
};
export type CashSummary = {
  status: 'available' | 'unavailable'; reason: CashReason | null; portfolio_id: number; currency: string;
  as_of: string; cash_balance: number | null; net_external_contributions: number | null; cash_revision: string;
};

const errors = {
  invalid_cash_input: [422, 'Check the cash amount and date.'],
  future_cash_date: [422, 'Choose today or an earlier date.'],
  portfolio_unavailable: [404, 'This portfolio is unavailable.'],
  unsupported_cash_currency: [422, 'Cash entry is available for USD and EUR portfolios.'],
  currency_conflict: [422, 'Recorded currencies conflict. Review the portfolio ledger.'],
  invalid_existing_ledger: [422, 'The recorded ledger has an issue that must be resolved before entering cash movements.'],
  insufficient_cash: [422, 'This withdrawal would leave insufficient cash on its date or a later ledger date.'],
  nonfinite_cash: [422, 'This amount exceeds the ledger calculation limits.'],
  cash_amount_swallowed: [422, 'This amount is too small to change the recorded cash at the ledger’s precision.'],
  operation_conflict: [409, 'This operation reference conflicts with an existing record.'],
  stale_context: [409, 'The database binding changed. Check the original movement before proceeding.'],
  recovery_required: [503, 'The database needs controlled offline recovery before cash can be recorded.'],
  storage_unavailable: [503, 'The database is temporarily unavailable.'],
  lock_contention: [503, 'Another database write is in progress.'],
  request_denied: [403, 'The local application did not authorize this request.'],
  session_required: [401, 'Renew the local session to continue.'],
  upgrade_required: [409, 'Cash entry requires the offline managed database upgrade.'],
  read_only: [403, 'This portfolio is open in read-only mode.'],
} as const;
export type CashReason = keyof typeof errors;
type Attempt = 'not_started' | 'rolled_back' | 'committed' | 'unknown' | null;
export class CashRequestError extends Error {
  constructor(public reason: CashReason, public attempt: Attempt) { super(errors[reason][1]); }
}
export function cashMessage(reason: CashReason | null) {
  return reason ? errors[reason][1] : 'Cash data is unavailable.';
}

const object = (value: unknown): value is Record<string, unknown> => !!value && typeof value === 'object' && !Array.isArray(value);
const exact = (value: Record<string, unknown>, keys: string[]) => Object.keys(value).length === keys.length && keys.every(k => Object.hasOwn(value, k));
const id = (value: unknown): value is number => typeof value === 'number' && Number.isSafeInteger(value) && value > 0;
const hex32 = (value: unknown): value is string => typeof value === 'string' && value.length === 32 && /^[a-f0-9]{32}$/.test(value);
const nonzeroToken = (value: unknown): value is string => hex32(value) && /[^0]/.test(value);
export const revisionToken = (value: unknown): value is string => typeof value === 'string' && value.length === 64 && /^[a-f0-9]{64}$/.test(value);
const kind = (value: unknown): value is Movement => value === 'deposit' || value === 'withdrawal';
const currency = (value: unknown): value is string => typeof value === 'string' && value.length > 0;
const reason = (value: unknown): value is CashReason => typeof value === 'string' && Object.hasOwn(errors, value);
const finite = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value);

export function isCalendarDate(value: unknown): value is string {
  if (typeof value !== 'string' || value.length !== 10 || !/^[0-9]{4}-[0-9]{2}-[0-9]{2}$/.test(value) || value.startsWith('0000')) return false;
  const date = new Date(value + 'T00:00:00Z');
  return Number.isFinite(date.getTime()) && date.toISOString().slice(0, 10) === value;
}

export function isCashAmount(value: unknown): value is string {
  if (typeof value !== 'string' || value.length > 64 || !/^[0-9]+(?:\.[0-9]+)?$(?![\s\S])/.test(value)) return false;
  const [integer, fraction = ''] = value.split('.');
  const whole = integer.replace(/^0+/, '');
  const decimals = fraction.replace(/0+$/, '');
  const digits = (whole + decimals).replace(/^0+/, '');
  if (!digits || digits.length > 15 || whole.length > 13) return false;
  if (whole.length === 13 && (whole !== '1000000000000' || decimals)) return false;
  return !!whole || /^0{0,5}[1-9]/.test(decimals);
}

export function newOperationId() {
  const bytes = new Uint8Array(16);
  do { crypto.getRandomValues(bytes); } while (!bytes.some(Boolean));
  return Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
}

export function parseFrozenCash(value: unknown): FrozenCash | null {
  if (!object(value) || !exact(value, ['version', 'operation_id', 'portfolio_id', 'kind', 'amount', 'date',
      'database_id', 'write_epoch', 'uncertainty']) || value.version !== 1 || !nonzeroToken(value.operation_id) ||
      !id(value.portfolio_id) || !kind(value.kind) || !isCashAmount(value.amount) || !isCalendarDate(value.date) ||
      !nonzeroToken(value.database_id) || !nonzeroToken(value.write_epoch) || value.database_id === value.write_epoch ||
      (value.uncertainty !== 'initial' && value.uncertainty !== 'prior')) return null;
  return Object.freeze({ ...value }) as FrozenCash;
}

export function sameBinding(record: FrozenCash, binding: Binding) {
  return record.database_id === binding.database_id && record.write_epoch === binding.write_epoch;
}

export function canResolveRejectedAttempt(record: FrozenCash, error: unknown) {
  return record.uncertainty === 'initial' && error instanceof CashRequestError &&
    error.reason !== 'stale_context' && error.reason !== 'operation_conflict' &&
    (error.attempt === 'not_started' || error.attempt === 'rolled_back');
}

export const CASH_STORAGE_KEY = 'riskengine.cash.pending.v1';
const revisionEvents = new EventTarget();

export function invalidateCashArtifacts(portfolio: number) {
  revisionEvents.dispatchEvent(new CustomEvent('cash-changed', { detail: portfolio }));
}

export function onCashArtifactsInvalidated(portfolio: number, invalidate: () => void) {
  const listener = (event: Event) => {
    if ((event as CustomEvent<number>).detail === portfolio) invalidate();
  };
  revisionEvents.addEventListener('cash-changed', listener);
  return () => revisionEvents.removeEventListener('cash-changed', listener);
}

export function readCashPending(storage: Storage) {
  const text = storage.getItem(CASH_STORAGE_KEY);
  if (text === null) return null;
  const record = parseFrozenCash(JSON.parse(text) as unknown);
  if (!record) throw new Error('Invalid pending cash record.');
  return Object.freeze({ ...record, uncertainty: 'prior' as const });
}

export function saveCashPending(storage: Storage, record: FrozenCash) {
  if (storage.getItem(CASH_STORAGE_KEY) !== null) throw new Error('Cash record already exists.');
  storage.setItem(CASH_STORAGE_KEY, JSON.stringify(record));
}

export function clearCashPending(storage: Storage, record: FrozenCash) {
  const found = readCashPending(storage);
  if (!found || JSON.stringify(found) !== JSON.stringify({ ...record, uncertainty: 'prior' })) {
    throw new Error('Pending cash record changed.');
  }
  storage.removeItem(CASH_STORAGE_KEY);
}

export function retainUncertainCash(storage: Storage, record: FrozenCash) {
  const found = readCashPending(storage);
  if (!found || JSON.stringify(found) !== JSON.stringify(record)) throw new Error('Pending cash record changed.');
  storage.setItem(CASH_STORAGE_KEY, JSON.stringify(record));
}

async function request(path: string, portfolio: number, options: RequestInit, timeout = 15_000): Promise<unknown> {
  if (!id(portfolio)) throw new Error('Invalid cash portfolio.');
  const deadline = AbortSignal.timeout(timeout);
  const signal = options.signal ? AbortSignal.any([options.signal, deadline]) : deadline;
  const response = await apiFetch(`/api/portfolios/${portfolio}/cash-flows${path}`,
    { ...options, signal, cache: 'no-store', redirect: 'error' });
  const value: unknown = await response.json().catch(() => null);
  signal.throwIfAborted();
  if (response.ok && response.status === 200) return value;
  if (object(value) && exact(value, ['reason', 'attempt_outcome', 'operation_status']) &&
      reason(value.reason) && value.operation_status === 'unresolved' &&
      (errors[value.reason][0] === response.status || (value.reason === 'request_denied' && response.status === 400)) &&
      (value.attempt_outcome === null || value.attempt_outcome === 'not_started' || value.attempt_outcome === 'rolled_back' ||
       value.attempt_outcome === 'unknown' || value.attempt_outcome === 'committed')) {
    throw new CashRequestError(value.reason, value.attempt_outcome);
  }
  throw new Error('Cash response unavailable.');
}

function binding(value: unknown): value is Binding {
  return object(value) && revisionToken(value.context) && nonzeroToken(value.database_id) &&
    nonzeroToken(value.write_epoch) && value.database_id !== value.write_epoch;
}

export async function cashAvailability(portfolio: number, signal?: AbortSignal): Promise<Availability> {
  const value = await request('/availability', portfolio, { signal });
  if (!object(value) || value.portfolio_id !== portfolio || !isCalendarDate(value.today) || !currency(value.currency) ||
      (value.guidance !== null && typeof value.guidance !== 'string') ||
      !(value.available === true && binding(value.binding) && value.reason === null && ['USD', 'EUR'].includes(value.currency) ||
        value.available === false && value.binding === null && reason(value.reason))) throw new Error('Invalid cash availability.');
  return value as Availability;
}

export async function cashSummary(portfolio: number, asOf: string, signal?: AbortSignal): Promise<CashSummary> {
  if (!isCalendarDate(asOf)) throw new Error('Invalid cash cutoff.');
  const value = await request(`/summary?as_of=${asOf}`, portfolio, { signal });
  if (!object(value) || value.portfolio_id !== portfolio || value.as_of !== asOf || !currency(value.currency) ||
      !revisionToken(value.cash_revision) ||
      !(value.status === 'available' && value.reason === null && finite(value.cash_balance) && finite(value.net_external_contributions) ||
        value.status === 'unavailable' && reason(value.reason) && value.cash_balance === null && value.net_external_contributions === null)) {
    throw new Error('Invalid cash summary.');
  }
  return value as CashSummary;
}

export async function cashRevision(portfolio: number, signal?: AbortSignal): Promise<string> {
  const value = await request('/revision', portfolio, { signal });
  if (!object(value) || value.portfolio_id !== portfolio || !revisionToken(value.cash_revision)) throw new Error('Invalid cash revision.');
  return value.cash_revision;
}

function parseReceipt(value: unknown, record: FrozenCash, allowAbsent: boolean) {
  if (object(value) && value.portfolio_id === record.portfolio_id && value.operation_id === record.operation_id) {
    if (allowAbsent && value.status === 'absent' && exact(value, ['status', 'portfolio_id', 'operation_id'])) return 'absent';
    if (value.status === 'committed' && exact(value, ['status', 'portfolio_id', 'operation_id', 'kind', 'cash_flow_id']) &&
        value.kind === record.kind && typeof value.cash_flow_id === 'string' && /^[1-9][0-9]{0,18}$(?![\s\S])/.test(value.cash_flow_id) &&
        (value.cash_flow_id.length < 19 || value.cash_flow_id <= '9223372036854775807')) return 'committed';
  }
  throw new Error('Invalid cash acknowledgement.');
}

export async function submitCash(record: FrozenCash, binding: Binding, signal?: AbortSignal) {
  if (!sameBinding(record, binding)) throw new Error('Cash binding changed.');
  const { portfolio_id, kind, amount, date, operation_id, database_id, write_epoch } = record;
  const value = await request('', portfolio_id, { method: 'POST', signal,
    headers: { 'Content-Type': 'application/json', 'X-RiskEngine-Request': '1' },
    body: JSON.stringify({ kind, amount, date, operation_id, database_id, write_epoch, context: binding.context }),
  }, 30_000);
  return parseReceipt(value, record, false);
}

export async function lookupCash(record: FrozenCash, binding: Binding, signal?: AbortSignal) {
  if (!sameBinding(record, binding)) throw new Error('Cash binding changed.');
  const value = await request(`/operations/${record.operation_id}`, record.portfolio_id, { signal, headers: {
    'X-RiskEngine-Database-Context': binding.context, 'X-RiskEngine-Database-Id': record.database_id,
    'X-RiskEngine-Write-Epoch': record.write_epoch,
  } });
  return parseReceipt(value, record, true);
}
