import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { useCashWorkspace } from '../CashProvider';
import { usePortfolios } from '../PortfolioProvider';
import { CashRequestError, cashMessage, cashSummary, isCalendarDate, isCashAmount } from '../api/cashFlows';
import type { Binding, CashSummary, Movement, MovementDraft } from '../api/cashFlows';
import { formatCurrency, formatValuationDate } from '../lib/format';

function displayCash(value: number | null, currency: string) {
  if (value === null) return 'Unavailable';
  if (!/^[A-Z]{3}$/.test(currency) || !/^-?[0-9]+(?:\.[0-9]{1,2})?$/.test(String(value))) return `${value} ${currency}`;
  return formatCurrency(value, currency);
}

export function CashNotice() {
  const workspace = useCashWorkspace();
  const { directory, select } = usePortfolios();
  const [approval, setApproval] = useState<'replay' | 'acknowledge' | null>(null);
  const confirm = useRef<HTMLButtonElement>(null);
  useLayoutEffect(() => { if (approval) confirm.current?.focus(); }, [approval]);
  const record = workspace?.pending;
  const marker = record?.operation_id;
  const check = workspace?.check;
  useEffect(() => setApproval(null), [marker, check]);
  if (!workspace || (!record && !workspace.evidenceProblem && !workspace.notice)) return null;
  const needsAck = workspace.evidenceProblem || workspace.check === 'fenced';
  return <section className="holdings-panel cash-notice" aria-label="Cash movement status">
    {workspace.notice && <p role={workspace.notice.error ? 'alert' : 'status'}>{workspace.notice.text}</p>}
    {record && <p role="status">
      {workspace.busy ? 'Processing ' : 'Saved movement: '}
      {record.kind === 'deposit' ? 'deposit' : 'withdrawal'} of {record.amount} on {formatValuationDate(record.date)} for portfolio {record.portfolio_id}.
    </p>}
    {record && !workspace.busy && workspace.check !== 'fenced' && !workspace.evidenceProblem &&
      <p>The movement may already be recorded. Check the original operation before recording another.</p>}
    {workspace.check === 'absent' && <p role="status">No receipt is visible yet. The original movement may still commit.</p>}
    {workspace.check === 'fenced' && <p role="alert">This movement belongs to an earlier database or restored history. It cannot be replayed here. Review the recorded history before acknowledging it.</p>}
    {workspace.evidenceProblem && <p role="alert">Saved cash evidence could not be verified. Review transaction history before acknowledging it.</p>}
    {approval === null ? <div className="report-actions">
      {record && !needsAck && <button type="button" disabled={workspace.busy || !workspace.canReconcile} onClick={() => void workspace.reconcile(false)} className="summary-button">Check movement status</button>}
      {record && workspace.check === 'absent' && !needsAck && <button type="button" disabled={workspace.busy} className="summary-button" onClick={() => setApproval('replay')}>Replay exact movement</button>}
      {needsAck && <button type="button" disabled={workspace.busy} className="summary-button" onClick={() => setApproval('acknowledge')}>Review acknowledgement</button>}
      {record && <Link className="text-link" to="/transactions" onClick={() => {
        if (directory?.portfolios.some(portfolio => portfolio.id === record.portfolio_id)) select(record.portfolio_id);
      }}>Open Transactions</Link>}
    </div> : <div>
      <p>{approval === 'replay'
        ? 'Send the exact saved movement using the same operation reference?'
        : 'I reviewed the recorded history and understand that the earlier outcome may still be unknown.'}</p>
      <div className="report-actions">
        <button ref={confirm} type="button" className="summary-button" disabled={workspace.busy || (approval === 'replay' ? workspace.check !== 'absent' || needsAck : !needsAck)}
          onClick={() => {
            if (approval === 'replay') void workspace.reconcile(true);
            else workspace.acknowledge();
            setApproval(null);
          }}>{approval === 'replay' ? 'Confirm exact replay' : 'Acknowledge unresolved outcome'}</button>
        <button type="button" className="summary-button" onClick={() => setApproval(null)}>Cancel</button>
      </div>
    </div>}
  </section>;
}

type SummaryState = { key: string; data?: CashSummary; error?: string };

function CashBalance({ portfolioId }: { portfolioId: number }) {
  const workspace = useCashWorkspace();
  const availability = workspace?.availability;
  const today = availability?.today;
  const revision = workspace?.revision;
  const key = JSON.stringify([portfolioId, today, revision]);
  const [summary, setSummary] = useState<SummaryState | null>(null);
  const [attempt, setAttempt] = useState(0);
  useLayoutEffect(() => {
    if (!today || !revision) return;
    const controller = new AbortController();
    void cashSummary(portfolioId, today, controller.signal).then(data => {
      if (controller.signal.aborted) return;
      if (data.cash_revision !== revision || data.currency !== availability?.currency) {
        setSummary({ key, error: 'Cash records changed while loading. Refresh the cash summary.' });
      } else setSummary({ key, data });
    }, error => {
      if (!controller.signal.aborted) setSummary({ key, error: error instanceof CashRequestError
        ? error.message : 'Unable to load recorded cash.' });
    });
    return () => controller.abort();
  }, [key, today, revision, portfolioId, availability?.currency, attempt]);
  const current = summary?.key === key ? summary : null;
  const problem = current?.error || workspace?.availabilityError ||
    (workspace?.revisionFailed ? 'Unable to verify the current cash records.' : '');
  const data = current?.data;
  return <section className="holdings-panel cash-summary" aria-label="Cash summary" aria-busy={!data && !problem}>
    <h2>Cash summary</h2>
    <p className="valuation-note">Recorded cash includes trade costs and proceeds. Net external contributions are deposits minus withdrawals. Both can be available when valuation, performance or risk is unavailable.</p>
    {data ? <>
      <p>Portfolio currency: {data.currency}. As of <time dateTime={data.as_of}>{formatValuationDate(data.as_of)}</time>.</p>
      <dl className="summary-metrics">
        <div className="summary-metric"><dt>Recorded cash balance</dt><dd>{displayCash(data.cash_balance, data.currency)}</dd></div>
        <div className="summary-metric"><dt>Net external contributions</dt><dd>{displayCash(data.net_external_contributions, data.currency)}</dd></div>
      </dl>
      {data.reason && <p role="status">{cashMessage(data.reason)}</p>}
    </> : problem ? <>
      <p role="alert">{problem}</p>
      <button type="button" className="summary-button" onClick={() => {
        setSummary(null); workspace?.refresh(); setAttempt(value => value + 1);
      }}>Refresh cash summary</button>
    </> : <p role="status">Loading recorded cash...</p>}
  </section>;
}

type Review = MovementDraft & { name: string; currency: string; binding: Binding };

export function CashEntry({ portfolioId }: { portfolioId: number }) {
  const workspace = useCashWorkspace();
  const { active, directory } = usePortfolios();
  const origin = useRef<HTMLButtonElement>(null);
  const amountInput = useRef<HTMLInputElement>(null);
  const dateInput = useRef<HTMLInputElement>(null);
  const confirm = useRef<HTMLButtonElement>(null);
  const inFlight = useRef(false);
  const help = useId();
  const [open, setOpen] = useState(false);
  const [kind, setKind] = useState<Movement>('deposit');
  const [amount, setAmount] = useState('');
  const [date, setDate] = useState('');
  const [review, setReview] = useState<Review | null>(null);
  const [invalid, setInvalid] = useState<{ amount?: string; date?: string }>({});
  const [feedback, setFeedback] = useState('');
  useLayoutEffect(() => {
    if (!open) return;
    if (review) confirm.current?.focus();
    else amountInput.current?.focus();
  }, [open, review]);

  const availability = workspace?.availability;
  const binding = availability?.binding;
  const ready = !!binding && active?.id === portfolioId && !workspace?.blocked;
  function close() {
    setOpen(false); setReview(null); setFeedback('');
    requestAnimationFrame(() => origin.current?.focus());
  }
  return <>
    <CashBalance portfolioId={portfolioId} />
    <section className="holdings-panel cash-entry" aria-label="Cash entry">
      <h2>Record cash movement</h2>
      <p className="valuation-note">Use deposits and withdrawals for money moving into or out of this portfolio.</p>
      {!availability && <p role="status">{workspace?.availabilityError || 'Checking whether cash entry is available...'}</p>}
      {availability?.reason && <p>{cashMessage(availability.reason)} {availability.reason === 'upgrade_required' && <a
        href="https://github.com/vanshpunmiya318/portfolio-risk-engine/blob/feature/shareable-local-v2/README.md#back-up-migrate-restore-or-recover-a-managed-database"
        className="text-link">Offline migration instructions</a>}</p>}
      {!open && <button ref={origin} className="summary-button" type="button" disabled={!ready} onClick={() => {
        if (!availability?.today) return;
        setKind('deposit'); setAmount(''); setDate(availability.today);
        setInvalid({}); setFeedback(''); setOpen(true);
      }}>Record cash movement</button>}
      {open && !review && <form aria-label="Cash movement details" className="cash-form" noValidate onSubmit={event => {
        event.preventDefault();
        if (!ready || !binding || !availability || !active) return;
        const next = {
          amount: isCashAmount(amount) ? undefined : 'Enter 0.000001 to 1000000000000 with up to 15 significant digits.',
          date: isCalendarDate(date) && date <= availability.today ? undefined : 'Choose a valid date up to today (UTC).',
        };
        setInvalid(next);
        if (next.amount || next.date) {
          (next.amount ? amountInput : dateInput).current?.focus();
          return;
        }
        setFeedback('');
        setReview({ kind, amount, date, name: active.name, currency: availability.currency, binding });
      }}>
        <fieldset disabled={!ready}>
          <legend>Movement details</legend>
          <label>Movement type<select value={kind} onChange={event => setKind(event.target.value === 'withdrawal' ? 'withdrawal' : 'deposit')}>
            <option value="deposit">Deposit</option><option value="withdrawal">Withdrawal</option>
          </select></label>
          <label>Amount<input ref={amountInput} inputMode="decimal" value={amount}
            aria-invalid={!!invalid.amount} aria-describedby={invalid.amount ? `${help}-amount` : undefined}
            onChange={event => setAmount(event.target.value)} /></label>
          {invalid.amount && <p id={`${help}-amount`} role="alert" className="filter-error">{invalid.amount}</p>}
          <label>Transaction date<input ref={dateInput} type="date" value={date} max={availability?.today}
            aria-invalid={!!invalid.date} aria-describedby={invalid.date ? `${help}-date` : undefined}
            onChange={event => setDate(event.target.value)} /></label>
          {invalid.date && <p id={`${help}-date`} role="alert" className="filter-error">{invalid.date}</p>}
          <label>Portfolio currency<input readOnly value={availability?.currency ?? ''} /></label>
          <button className="summary-button" type="submit">Review movement</button>
        </fieldset>
        <button className="summary-button" type="button" onClick={close}>Cancel</button>
      </form>}
      {review && <div className="cash-review">
        <h3>Confirm cash movement</h3>
        <p><bdi>{review.name}</bdi> · {review.kind === 'deposit' ? 'Deposit' : 'Withdrawal'} of <strong>{review.amount} {review.currency}</strong> on {formatValuationDate(review.date)}.</p>
        {feedback && <p className="filter-error" role="alert">{feedback}</p>}
        <div className="report-actions">
          <button ref={confirm} className="summary-button" type="button" disabled={!ready || review.name !== active?.name}
            onClick={async () => {
              if (inFlight.current || review.binding.context !== directory?.context || !workspace) return;
              inFlight.current = true;
              try {
                const { kind, amount, date, binding } = review;
                const sent = await workspace.submit({ kind, amount, date }, portfolioId, binding);
                if (sent === 'sent') {
                  setReview(null);
                  setOpen(false);
                  requestAnimationFrame(() => origin.current?.focus());
                } else if (sent === 'rejected') setReview(null);
                else setFeedback('Cash entry could not be started. Check availability and review the movement again.');
              } finally { inFlight.current = false; }
            }}>{workspace?.busy ? 'Recording movement...' : 'Confirm movement'}</button>
          <button className="summary-button" type="button" disabled={workspace?.busy} onClick={() => setReview(null)}>Back to edit</button>
          <button className="summary-button" type="button" disabled={workspace?.busy} onClick={close}>Cancel</button>
        </div>
      </div>}
    </section>
  </>;
}
