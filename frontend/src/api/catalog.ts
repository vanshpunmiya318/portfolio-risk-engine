import { apiFetch } from './localSession.ts';

const root = '/api/instruments';
const contextHeader = 'X-RiskEngine-Database-Context';
const revisionHeader = 'X-RiskEngine-Catalog-Revision';
export const venues = { XNAS: 'Nasdaq', XNYS: 'New York Stock Exchange', ARCX: 'NYSE Arca' } as const;
export type Command = {
  venue_mic: keyof typeof venues; display_symbol: string; name: string;
  asset_type: 'common_stock' | 'etf'; currency: 'USD'; sector: string | null; listing_reference: string;
};
export type LogicalBinding = { database_id: string; write_epoch: string };
export type Binding = LogicalBinding & { context: string };
export type Pending = LogicalBinding & { version: 1; operation_id: string; command: Command };
export type Availability = {
  available: boolean; reason: string | null; context: string | null; schema_version: number | null;
  schema_eligible: boolean; binding: Binding | null; guidance: string | null;
};
export type Instrument = {
  id: string; id_status: 'safe_integer' | 'outside_js_safe_integer' | 'nonpositive';
  ticker: string; name: string; asset_type: string; currency: string; sector: string | null;
  primary_source: string | null; catalog_origin: 'manual' | 'inherited_unknown' | 'bundled_demo';
  listing_identity: 'unverified' | 'simulated' | 'user_supplied' | 'stored_verified';
  display_symbol?: string | null; venue_mic?: keyof typeof venues | null;
};
export type CatalogPage = { instruments: Instrument[]; next_cursor: string | null; context: string; revision: string | null };
type Ack = { status: 'committed' | 'already_exists_exact'; operation_id: string; instrument_id: string };
type Absent = { status: 'absent'; operation_id: string };
type Attempt = 'not_started' | 'rolled_back' | 'committed' | 'unknown';

const reasons = {
  invalid_command: [422, 'Check the reviewed instrument details.'],
  invalid_binding: [422, 'The operation details could not be verified. Refresh and check the saved evidence.'],
  body_too_large: [413, 'The registration is too large. Shorten the supplied text.'],
  unsupported_media_type: [415, 'The browser could not send a supported registration request.'],
  session_required: [401, 'Renew the local session and check the saved operation.'],
  request_denied: [[400, 403], 'The local application could not authorize this request.'],
  stale_context: [409, 'The database context changed. Refresh the catalog.'],
  stale_database_id: [409, 'The saved operation belongs to a different database history.'],
  stale_write_epoch: [409, 'The saved operation belongs to an earlier database history.'],
  unsupported_schema: [409, 'This database schema does not support instrument registration.'],
  upgrade_required: [409, 'Stop the app and use the explicit offline V2-to-V3 migration procedure to enable registration.'],
  read_only: [403, 'This database is open for catalog browsing only.'],
  ineligible_target: [403, 'Registration requires a writable managed V3 database.'],
  maintenance_required: [503, 'Resolve pending offline database maintenance before registering instruments.'],
  lock_contention: [503, 'Another database write is in progress.'],
  recovery_required: [503, 'Resolve the database journal state offline before registering instruments.'],
  operation_conflict: [409, 'The operation reference already has a receipt for different details.'],
  listing_conflict: [409, 'This listing already exists with different reviewed details.'],
  inherited_identity_ambiguous: [409, 'An inherited instrument may correspond to this symbol. Its listing venue is unknown.'],
  instrument_id_exhausted: [409, 'There are no available instrument IDs in the supported range.'],
  allocation_failed: [503, 'The registration could not allocate its instrument record.'],
  storage_unavailable: [503, 'Catalog storage is temporarily unavailable.'],
} as const;

export function catalogMessage(reason: string | null) {
  return reason && Object.hasOwn(reasons, reason) ? reasons[reason as keyof typeof reasons][1] : 'The catalog is temporarily unavailable.';
}
export class CatalogError extends Error {
  constructor(public reason: string, public attempt: Attempt | null = null) {
    super(catalogMessage(reason));
  }
}

const object = (x: unknown): x is Record<string, unknown> => !!x && typeof x === 'object' && !Array.isArray(x);
const exact = (x: Record<string, unknown>, keys: readonly string[]) =>
  Object.keys(x).length === keys.length && keys.every(key => Object.hasOwn(x, key));
const hex = (x: unknown, length: number): x is string => typeof x === 'string' && x.length === length && /^[a-f0-9]+$/.test(x);
const operationToken = (x: unknown): x is string => hex(x, 32) && /[^0]/.test(x);
const nullableText = (x: unknown): x is string | null => x === null || typeof x === 'string';
const venue = (x: unknown): x is keyof typeof venues => typeof x === 'string' && Object.hasOwn(venues, x);
const text = (x: unknown, limit: number) => typeof x === 'string' && /[^\p{White_Space}\u001c-\u001f]/u.test(x)
  && !/[\p{Cc}\p{Cs}]/u.test(x) && [...x].length <= limit;
const fields = ['venue_mic', 'display_symbol', 'name', 'asset_type', 'currency', 'sector', 'listing_reference'] as const;
export function commandErrors(command: Command) {
  const errors: Partial<Record<keyof Command, string>> = {};
  if (!venue(command.venue_mic)) errors.venue_mic = 'Choose a supported venue.';
  if (typeof command.display_symbol !== 'string' || !/^[A-Za-z0-9][A-Za-z0-9.-]{0,31}$/.test(command.display_symbol)
    || /[^A-Za-z0-9.-]/.test(command.display_symbol)) errors.display_symbol = 'Use 1–32 letters, digits, periods or hyphens, starting with a letter or digit.';
  if (!text(command.name, 256)) errors.name = 'Enter a nonblank name of up to 256 characters without control characters.';
  if (command.asset_type !== 'common_stock' && command.asset_type !== 'etf') errors.asset_type = 'Choose common stock or ETF.';
  if (command.currency !== 'USD') errors.currency = 'Registration supports USD.';
  if (command.sector !== null && !text(command.sector, 128)) errors.sector = 'Leave the sector empty or enter up to 128 characters without control characters.';
  if (!text(command.listing_reference, 2048)) errors.listing_reference = 'Enter nonblank listing evidence of up to 2,048 characters without control characters.';
  return errors;
}
function command(value: unknown): value is Command {
  return object(value) && exact(value, fields) && !Object.keys(commandErrors(value as Command)).length;
}
export const CATALOG_STORAGE = 'riskengine.catalog.pending.v1';
export function sameCatalogBinding(a: LogicalBinding, b: LogicalBinding) {
  return a.database_id === b.database_id && a.write_epoch === b.write_epoch;
}
function logical(value: Record<string, unknown>) {
  return operationToken(value.database_id) && operationToken(value.write_epoch) && value.database_id !== value.write_epoch;
}
export function parsePending(raw: string): Pending {
  const value: unknown = JSON.parse(raw);
  if (!object(value) || !exact(value, ['version', 'operation_id', 'command', 'database_id', 'write_epoch'])
    || value.version !== 1 || !operationToken(value.operation_id) || !logical(value) || !command(value.command)) {
    throw new Error('Invalid saved catalog operation.');
  }
  Object.freeze(value.command);
  return Object.freeze(value) as Pending;
}
export function makePending(reviewed: Command, binding: Binding): Pending {
  const bytes = new Uint8Array(16);
  do { crypto.getRandomValues(bytes); } while (!bytes.some(Boolean));
  return parsePending(JSON.stringify({
    version: 1, command: reviewed, operation_id: Array.from(bytes, b => b.toString(16).padStart(2, '0')).join(''),
    database_id: binding.database_id, write_epoch: binding.write_epoch,
  }));
}
export function persistPending(storage: Storage, pending: Pending) {
  if (storage.getItem(CATALOG_STORAGE) !== null) throw new Error('A catalog operation is already saved.');
  const raw = JSON.stringify(pending);
  storage.setItem(CATALOG_STORAGE, raw);
  if (storage.getItem(CATALOG_STORAGE) !== raw) throw new Error('The catalog operation could not be saved.');
}
export function clearPending(storage: Storage, pending: Pending) {
  const raw = storage.getItem(CATALOG_STORAGE);
  if (raw === null || JSON.stringify(parsePending(raw)) !== JSON.stringify(pending)) {
    throw new Error('Saved catalog evidence changed.');
  }
  storage.removeItem(CATALOG_STORAGE);
  if (storage.getItem(CATALOG_STORAGE) !== null) throw new Error('Saved catalog evidence could not be cleared.');
}
export function definitiveFirstFailure(error: unknown) {
  return error instanceof CatalogError && !['stale_context', 'stale_database_id', 'stale_write_epoch', 'operation_conflict'].includes(error.reason)
    && (error.attempt === 'not_started' || error.attempt === 'rolled_back');
}

function validId(value: unknown, positive = false): value is string {
  if (typeof value !== 'string' || value.length > 20 || !/^(?:0|-?[1-9][0-9]{0,18})$/.test(value)
    || /[^0-9-]/.test(value)) return false;
  const number = BigInt(value);
  return number >= (positive ? 1n : -(2n ** 63n)) && number < 2n ** 63n;
}
function instrument(x: unknown): x is Instrument {
  if (!object(x) || !validId(x.id)) return false;
  const identity = BigInt(x.id);
  const status = identity <= 0n ? 'nonpositive' : identity > 9007199254740991n ? 'outside_js_safe_integer' : 'safe_integer';
  return x.id_status === status && ['ticker', 'name', 'asset_type', 'currency'].every(key => typeof x[key] === 'string')
    && nullableText(x.sector) && (x.primary_source === null || ['tiingo', 'yahoo_finance', 'test'].some(source => x.primary_source === source))
    && ['manual', 'inherited_unknown', 'bundled_demo'].some(origin => x.catalog_origin === origin)
    && ['unverified', 'simulated', 'user_supplied', 'stored_verified'].some(value => x.listing_identity === value)
    && (x.display_symbol === undefined || nullableText(x.display_symbol))
    && (x.venue_mic === undefined || x.venue_mic === null || venue(x.venue_mic));
}
function binding(x: unknown): x is Binding {
  return object(x) && exact(x, ['context', 'database_id', 'write_epoch']) && hex(x.context, 64) && logical(x);
}
function decodeError(body: unknown, status: number): CatalogError {
  if (object(body) && typeof body.reason === 'string') {
    if (status === 409 && body.reason === 'stale_context') return new CatalogError('stale_context',
      exact(body, ['reason', 'attempt_outcome', 'operation_status']) && body.operation_status === 'unresolved' &&
      (body.attempt_outcome === 'not_started' || body.attempt_outcome === 'rolled_back') ? body.attempt_outcome : null);
    const entry = Object.hasOwn(reasons, body.reason) ? reasons[body.reason as keyof typeof reasons] : undefined;
    if (entry && (typeof entry[0] === 'number' ? status === entry[0] : entry[0].some(code => code === status))
      && exact(body, ['reason', 'attempt_outcome', 'operation_status']) && body.operation_status === 'unresolved'
      && (body.attempt_outcome === null || ['not_started', 'rolled_back', 'committed', 'unknown'].some(x => body.attempt_outcome === x))) {
      return new CatalogError(body.reason, body.attempt_outcome as Attempt | null);
    }
  }
  return new CatalogError('storage_unavailable');
}
async function request(path: string, options: RequestInit, timeout: number) {
  const deadline = AbortSignal.timeout(timeout);
  const signal = options.signal ? AbortSignal.any([options.signal, deadline]) : deadline;
  const response = await apiFetch(root + path, { ...options, signal, cache: 'no-store', redirect: 'error' });
  let body: unknown;
  try { body = await response.json(); } catch { throw new CatalogError('storage_unavailable'); }
  signal.throwIfAborted();
  if (!response.ok) throw decodeError(body, response.status);
  return { body, headers: response.headers };
}
function checkedContext(body: Record<string, unknown>, headers: Headers, expected?: string): string {
  if (!hex(body.context, 64) || body.context !== headers.get(contextHeader)) throw new CatalogError('storage_unavailable');
  if (expected && expected !== body.context) throw new CatalogError('stale_context');
  return body.context;
}
function checkedRevision(headers: Headers) {
  const value = headers.get(revisionHeader);
  if (value !== null && !hex(value, 64)) throw new CatalogError('storage_unavailable');
  return value;
}
export async function searchCatalog(q: string, signal: AbortSignal, cursor?: string, context?: string): Promise<CatalogPage> {
  const params = new URLSearchParams({ q, limit: '25' });
  if (cursor) params.set('cursor', cursor);
  const { body, headers } = await request('?' + params, { signal, headers: context ? { [contextHeader]: context } : {} }, 10000);
  if (!object(body) || !Array.isArray(body.instruments) || !body.instruments.every(instrument)
    || !(body.next_cursor === null || typeof body.next_cursor === 'string' && body.next_cursor.length > 0 && body.next_cursor.length <= 153)) {
    throw new CatalogError('storage_unavailable');
  }
  return { instruments: body.instruments, next_cursor: body.next_cursor, context: checkedContext(body, headers, context),
    revision: checkedRevision(headers) };
}
export async function instrumentDetail(id: string, context: string, signal: AbortSignal) {
  if (!validId(id, true)) throw new CatalogError('invalid_command');
  const { body, headers } = await request('/' + id, { signal, headers: { [contextHeader]: context } }, 10000);
  if (!object(body) || !instrument(body.instrument) || body.instrument.id !== id) throw new CatalogError('storage_unavailable');
  checkedContext(body, headers, context);
  return { instrument: body.instrument, revision: checkedRevision(headers) };
}
export async function catalogAvailability(signal: AbortSignal): Promise<Availability> {
  const { body, headers } = await request('/creation/availability', { signal }, 10000);
  if (!object(body) || typeof body.available !== 'boolean' || !nullableText(body.reason) || !nullableText(body.guidance)
    || typeof body.schema_eligible !== 'boolean' || !(body.schema_version === null || Number.isInteger(body.schema_version))
    || !(body.context === null || hex(body.context, 64)) || headers.get(contextHeader) !== body.context
    || (body.available ? !binding(body.binding) || body.binding.context !== body.context || body.reason !== null
      || body.schema_version !== 3 || !body.schema_eligible : body.binding !== null || typeof body.reason !== 'string')) {
    throw new CatalogError('storage_unavailable');
  }
  return body as Availability;
}
function acknowledgement(body: unknown, headers: Headers, pending: Pending, scope: Binding, lookup: false): Ack;
function acknowledgement(body: unknown, headers: Headers, pending: Pending, scope: Binding, lookup: true): Ack | Absent;
function acknowledgement(body: unknown, headers: Headers, pending: Pending, scope: Binding, lookup: boolean): Ack | Absent {
  if (headers.get(contextHeader) !== scope.context || !object(body) || body.operation_id !== pending.operation_id) {
    throw new CatalogError('storage_unavailable');
  }
  if (lookup && body.status === 'absent' && exact(body, ['status', 'operation_id'])) return body as Absent;
  if ((body.status === 'committed' || !lookup && body.status === 'already_exists_exact')
    && exact(body, ['status', 'operation_id', 'instrument_id']) && validId(body.instrument_id, true)) return body as Ack;
  throw new CatalogError('storage_unavailable');
}
export async function submitCatalog(pending: Pending, scope: Binding, signal: AbortSignal) {
  if (!sameCatalogBinding(pending, scope)) throw new CatalogError('stale_database_id');
  const { body, headers } = await request('', {
    method: 'POST', signal, headers: { 'Content-Type': 'application/json', 'X-RiskEngine-Request': '1' },
    body: JSON.stringify({ ...pending.command, ...scope, operation_id: pending.operation_id }),
  }, 30000);
  return acknowledgement(body, headers, pending, scope, false);
}
export async function lookupCatalog(pending: Pending, scope: Binding, signal: AbortSignal) {
  if (!sameCatalogBinding(pending, scope)) throw new CatalogError('stale_database_id');
  const { body, headers } = await request('/operations/' + pending.operation_id, {
    signal, headers: { [contextHeader]: scope.context, 'X-RiskEngine-Database-Id': pending.database_id,
      'X-RiskEngine-Write-Epoch': pending.write_epoch },
  }, 10000);
  return acknowledgement(body, headers, pending, scope, true);
}
