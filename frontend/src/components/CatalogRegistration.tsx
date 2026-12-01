import { useEffect, useRef, useState } from 'react';
import type { FormEvent } from 'react';
import { Link } from 'react-router-dom';
import { catalogMessage, commandErrors, sameCatalogBinding, venues } from '../api/catalog';
import type { Availability, Binding, Command } from '../api/catalog';
import { useCatalog } from '../CatalogProvider';

export const assetLabel = (type: string) => type === 'common_stock' ? 'Common stock' : type === 'etf' ? 'ETF' : type;
const empty: Command = { venue_mic: 'XNAS', display_symbol: '', name: '', asset_type: 'common_stock',
  currency: 'USD', sector: null, listing_reference: '' };

function CommandDetails({ command }: { command: Command }) {
  return <dl className="catalog-fields">
    <dt>Symbol</dt><dd>{command.display_symbol}</dd>
    <dt>Name</dt><dd>{command.name}</dd>
    <dt>Venue</dt><dd>{venues[command.venue_mic]} ({command.venue_mic})</dd>
    <dt>Asset type</dt><dd>{assetLabel(command.asset_type)}</dd>
    <dt>Currency</dt><dd>{command.currency}</dd>
    <dt>Sector</dt><dd>{command.sector ?? 'Unspecified'}</dd>
    <dt>Listing reference</dt><dd>{command.listing_reference}</dd>
  </dl>;
}

export function CatalogNotice() {
  const { pending, blocked, busy, resolution, feedback, reconcile, acknowledge } = useCatalog();
  const [replayReview, setReplayReview] = useState(false);
  const [ackReview, setAckReview] = useState(false);
  const replayHeading = useRef<HTMLHeadingElement>(null);
  const checkButton = useRef<HTMLButtonElement>(null);
  const view = feedback?.instrumentId ? '/instruments?instrument=' + feedback.instrumentId : null;
  useEffect(() => { if (replayReview) replayHeading.current?.focus(); }, [replayReview]);
  useEffect(() => {
    if (resolution !== 'absent') setReplayReview(false);
    if (resolution !== 'fenced') setAckReview(false);
  }, [resolution]);
  if (!pending && !blocked && !feedback) return null;
  return <section className="catalog-panel catalog-notice" aria-label="Catalog operation">
    {pending && <h2>Saved catalog registration</h2>}
    {pending && <p>{pending.command.display_symbol} · {pending.command.name}</p>}
    {blocked && !feedback && <p role="alert">Saved catalog evidence could not be read. Registration is paused in this tab.</p>}
    {feedback && <p role={blocked ? 'alert' : 'status'}>{feedback.message} {view && <Link to={view}>View instrument</Link>}</p>}
    {pending && !blocked && <>
      {resolution === 'absent' && <p role="status">No catalog receipt is visible in this scope. The saved operation is still unresolved.</p>}
      {resolution === 'fenced' && <p role="status">The saved registration belongs to a different or earlier database history. Replay is unavailable.</p>}
      <div className="catalog-actions">
        <button type="button" ref={checkButton} disabled={busy} onClick={() => void reconcile()}>Check catalog receipt</button>
        {resolution === 'absent' && !replayReview &&
          <button type="button" disabled={busy} onClick={() => setReplayReview(true)}>Review exact replay</button>}
        {resolution === 'fenced' && !ackReview &&
          <button type="button" disabled={busy} onClick={() => setAckReview(true)}>Review acknowledgement</button>}
      </div>
      {replayReview && resolution === 'absent' && <>
        <h3 ref={replayHeading} tabIndex={-1}>Review saved registration</h3>
        <CommandDetails command={pending.command} />
        <div className="catalog-actions">
          <button type="button" disabled={busy} onClick={() => void reconcile(true)}>Confirm exact replay</button>
          <button type="button" onClick={() => { setReplayReview(false); checkButton.current?.focus(); }}>Cancel replay</button>
        </div>
      </>}
      {ackReview && resolution === 'fenced' && <>
        <p>Acknowledging removes the saved record from this tab. The original outcome remains unknown.</p>
        <div className="catalog-actions">
          <button type="button" disabled={busy} onClick={acknowledge}>Acknowledge unresolved catalog outcome</button>
          <button type="button" onClick={() => setAckReview(false)}>Keep evidence</button>
        </div>
      </>}
      <p><Link to="/instruments">Browse instruments</Link></p>
    </>}
    {busy && <p role="status">Checking catalog operation…</p>}
  </section>;
}

export function CatalogRegistration({ availability, loading, context, retry }: {
  availability: Availability | null; loading: boolean; context: string | null; retry: () => void;
}) {
  const { pending, busy, blocked, create } = useCatalog();
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState<Command>(empty);
  const [errors, setErrors] = useState<ReturnType<typeof commandErrors>>({});
  const [review, setReview] = useState<{ command: Command; binding: Binding } | null>(null);
  const first = useRef<HTMLSelectElement>(null);
  const reviewHeading = useRef<HTMLHeadingElement>(null);
  const start = useRef<HTMLButtonElement>(null);
  const focus = useRef<'form' | 'start' | null>(null);
  const confirming = useRef(false);
  const binding = availability?.binding;
  const ready = !!binding && binding.context === context;
  const reviewCurrent = !!review && !!binding && ready && binding.context === review.binding.context
    && sameCatalogBinding(binding, review.binding);
  useEffect(() => {
    if (review && !reviewCurrent) {
      focus.current = 'form';
      setReview(null);
    }
  }, [review, reviewCurrent]);
  useEffect(() => {
    if (review) reviewHeading.current?.focus();
    else if (focus.current === 'form' && first.current) { first.current.focus(); focus.current = null; }
    else if (focus.current === 'start' && start.current) { start.current.focus(); focus.current = null; }
  }, [open, review, ready, busy, pending]);

  function update<K extends keyof Command>(key: K, value: Command[K]) {
    setDraft(current => ({ ...current, [key]: value }));
    setErrors(current => ({ ...current, [key]: undefined }));
    setReview(null);
  }
  function propose(event: FormEvent) {
    event.preventDefault();
    if (!binding || !ready || pending || blocked || busy) return;
    const issues = commandErrors(draft);
    setErrors(issues);
    if (Object.keys(issues).length) {
      document.getElementById('catalog-' + Object.keys(issues)[0])?.focus();
      return;
    }
    setReview({ command: { ...draft }, binding: { ...binding } });
  }
  async function confirm() {
    if (!review || !reviewCurrent || confirming.current) return;
    confirming.current = true;
    const success = await create(review.command, review.binding).finally(() => { confirming.current = false; });
    focus.current = success ? 'start' : 'form';
    setReview(null);
    if (success) { setOpen(false); setDraft(empty); }
    else retry();
  }
  function cancel() {
    focus.current = 'start';
    setOpen(false);
    setReview(null);
  }
  const errorProps = (field: keyof Command) => ({
    id: 'catalog-' + field, 'aria-invalid': !!errors[field], 'aria-describedby': errors[field] ? 'catalog-error-' + field : undefined,
  });
  const errorText = (field: keyof Command) => errors[field] && <small role="alert" id={'catalog-error-' + field}>{errors[field]}</small>;
  return <section className="catalog-panel" aria-labelledby="catalog-register">
    <h2 id="catalog-register">Register an instrument</h2>
    <p>Registration adds a catalog record. It does not buy the instrument, assign a provider, download prices or establish corporate-action coverage.</p>
    {!ready && <p role="status">{loading ? 'Checking registration availability…' : availability?.available
      ? 'Refresh the catalog to verify this database context.' : catalogMessage(availability?.reason ?? null)}</p>}
    {!ready && !loading && <button type="button" onClick={retry}>Recheck registration</button>}
    {ready && (pending || blocked) && <p>Resolve the saved catalog evidence before starting another registration.</p>}
    {ready && !pending && !blocked && !open && <button type="button" ref={start}
      onClick={() => { focus.current = 'form'; setOpen(true); }}>Start registration</button>}
    {ready && open && (!pending || busy) && (review ? <section aria-labelledby="catalog-review">
      <h3 ref={reviewHeading} tabIndex={-1} id="catalog-review">Review instrument registration</h3>
      <CommandDetails command={review.command} />
      <p>The listing evidence is supplied by you and is not externally verified. Investment entry is unavailable.</p>
      <div className="catalog-actions">
        <button type="button" disabled={busy || blocked || !reviewCurrent} onClick={() => void confirm()}>Confirm registration</button>
        <button type="button" disabled={busy} onClick={() => { focus.current = 'form'; setReview(null); }}>Back to editing</button>
        <button type="button" disabled={busy} onClick={cancel}>Cancel registration</button>
      </div>
    </section> : <form className="catalog-form" noValidate aria-label="Instrument registration" onSubmit={propose}>
      <label htmlFor="catalog-venue_mic">Listing venue
        <select {...errorProps('venue_mic')} ref={first} value={draft.venue_mic}
          onChange={event => update('venue_mic', event.target.value as Command['venue_mic'])}>
          {Object.entries(venues).map(([mic, name]) => <option key={mic} value={mic}>{name} ({mic})</option>)}
        </select>{errorText('venue_mic')}
      </label>
      <label htmlFor="catalog-display_symbol">Display symbol
        <input {...errorProps('display_symbol')} required value={draft.display_symbol}
          onChange={event => update('display_symbol', event.target.value)} />{errorText('display_symbol')}
      </label>
      <label htmlFor="catalog-name">Instrument name
        <input {...errorProps('name')} required value={draft.name}
          onChange={event => update('name', event.target.value)} />{errorText('name')}
      </label>
      <label htmlFor="catalog-asset_type">Asset type
        <select {...errorProps('asset_type')} value={draft.asset_type}
          onChange={event => update('asset_type', event.target.value as Command['asset_type'])}>
          <option value="common_stock">Common stock</option><option value="etf">ETF</option>
        </select>{errorText('asset_type')}
      </label>
      <label htmlFor="catalog-currency">Currency<input id="catalog-currency" value="USD" readOnly /></label>
      <label htmlFor="catalog-sector">Sector (optional)
        <input {...errorProps('sector')} value={draft.sector ?? ''}
          onChange={event => update('sector', event.target.value === '' ? null : event.target.value)} />{errorText('sector')}
      </label>
      <label className="catalog-wide" htmlFor="catalog-listing_reference">Listing reference
        <textarea {...errorProps('listing_reference')} rows={3} required value={draft.listing_reference}
          onChange={event => update('listing_reference', event.target.value)} />
        <small>Supply the evidence you reviewed. The application stores it as plain text.</small>{errorText('listing_reference')}
      </label>
      <div className="catalog-actions catalog-wide">
        <button type="submit" disabled={busy || blocked}>Review registration</button>
        <button type="button" onClick={cancel}>Cancel registration</button>
      </div>
    </form>)}
  </section>;
}
