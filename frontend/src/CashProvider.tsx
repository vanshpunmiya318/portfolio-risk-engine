import { createContext, useContext, useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { useLocation } from 'react-router-dom';
import { usePortfolios } from './PortfolioProvider';
import {
  CASH_STORAGE_KEY, CashRequestError, canResolveRejectedAttempt, cashAvailability, cashRevision,
  clearCashPending, invalidateCashArtifacts, isCalendarDate, isCashAmount, lookupCash, newOperationId, readCashPending,
  retainUncertainCash, sameBinding, saveCashPending, submitCash,
} from './api/cashFlows';
import type { Availability, Binding, FrozenCash, MovementDraft } from './api/cashFlows';

const uncertain = 'The movement may have been recorded. Check its status before recording another.';
const lostEvidence = 'This tab cannot verify its saved movement. Review transaction history before acknowledging the missing evidence.';
const unavailable = 'Cash information is temporarily unavailable.';
type Revision = { scope: string; token: string | null };
type Access = { scope: string; value: Availability | null; error: string };
type PendingCheck = { scope: string; status: 'absent' | 'fenced' };
type Notice = { text: string; error?: boolean };

type CashWorkspace = {
  availability: Availability | null;
  availabilityError: string;
  revision: string | null;
  revisionFailed: boolean;
  refresh: () => void;
  pending: FrozenCash | null;
  busy: boolean;
  canReconcile: boolean;
  blocked: boolean;
  evidenceProblem: boolean;
  check: 'absent' | 'fenced' | null;
  notice: Notice | null;
  submit: (draft: MovementDraft, portfolio: number, expected: Binding) => Promise<'sent' | 'rejected' | 'blocked'>;
  reconcile: (replay: boolean) => Promise<void>;
  acknowledge: () => void;
};

const CashContext = createContext<CashWorkspace | null>(null);
export const useCashWorkspace = () => useContext(CashContext);

function pendingAtStartup() {
  try { return { record: readCashPending(sessionStorage), problem: false }; }
  catch { return { record: null, problem: true }; }
}

export function CashProvider({ children }: { children: ReactNode }) {
  const { pathname } = useLocation();
  const { active, directory, loading, error, mutation } = usePortfolios();
  const scope = directory && active ? JSON.stringify([directory.context, active.id]) : '';
  const trusted = !!directory && !loading && !error;
  const transportContext = directory?.context;
  const activeId = active?.id;
  const activeCurrency = active?.currency;
  const view = useRef({ scope, trusted, transportContext, activeId, activeCurrency, metadataBusy: mutation.pending });
  view.current = { scope, trusted, transportContext, activeId, activeCurrency, metadataBusy: mutation.pending };

  const [access, setAccess] = useState<Access | null>(null);
  const [revision, setRevision] = useState<Revision | null>(null);
  const previousRevision = useRef<Revision | null>(null);
  previousRevision.current = revision;
  const [refreshIndex, setRefreshIndex] = useState(0);
  const [start] = useState(pendingAtStartup);
  const [pending, setPending] = useState<FrozenCash | null>(start.record);
  const unresolved = useRef<FrozenCash | null>(start.record);
  const [evidenceProblem, setEvidenceProblem] = useState(start.problem);
  const storageBlocked = useRef(start.problem);
  const [busy, setBusy] = useState(false);
  const action = useRef<AbortController | null>(null);
  const [check, setCheck] = useState<PendingCheck | null>(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  const channel = useRef<BroadcastChannel | null>(null);
  const reads = useRef<AbortController | null>(null);

  const currentAccess = access?.scope === scope && trusted ? access.value : null;
  const checkScope = trusted ? transportContext : undefined;
  const currentCheck = check && check.scope === checkScope ? check.status : null;

  function refresh() { setRefreshIndex(index => index + 1); }

  useEffect(() => {
    const focus = () => setRefreshIndex(index => index + 1);
    window.addEventListener('focus', focus);
    window.addEventListener('pageshow', focus);
    if (typeof BroadcastChannel === 'function') {
      const broadcast = new BroadcastChannel('riskengine.cash.revision.v1');
      channel.current = broadcast;
      broadcast.onmessage = event => {
        const current = view.current;
        if (current.trusted && event.data?.context === current.transportContext && event.data?.portfolio === current.activeId) {
          reads.current?.abort();
          if (current.activeId) invalidateCashArtifacts(current.activeId);
          setRevision(null);
          focus();
        }
      };
    }
    return () => {
      window.removeEventListener('focus', focus);
      window.removeEventListener('pageshow', focus);
      channel.current?.close();
      channel.current = null;
      action.current?.abort();
    };
  }, []);

  useLayoutEffect(() => {
    if (!trusted || !activeId) return;
    const controller = new AbortController();
    reads.current = controller;
    const current = () => !controller.signal.aborted && view.current.trusted && view.current.scope === scope;
    void cashAvailability(activeId, controller.signal).then(value => {
      if (!current()) return;
      if (value.currency !== activeCurrency || (value.binding && value.binding.context !== transportContext)) {
        setAccess({ scope, value: null, error: unavailable });
      } else setAccess({ scope, value, error: '' });
    }, error => {
      if (current()) setAccess({ scope, value: null, error: error instanceof CashRequestError ? error.message : unavailable });
    });
    void cashRevision(activeId, controller.signal).then(token => {
      if (!current()) return;
      if (previousRevision.current?.scope === scope && previousRevision.current.token !== token) invalidateCashArtifacts(activeId);
      setRevision({ scope, token });
    }, () => {
      if (!current()) return;
      invalidateCashArtifacts(activeId);
      setRevision({ scope, token: null });
    });
    return () => controller.abort();
  }, [scope, activeId, activeCurrency, transportContext, trusted, pathname, refreshIndex]);

  function storageProblem() {
    storageBlocked.current = true;
    setEvidenceProblem(true);
  }

  function clear(record: FrozenCash) {
    try {
      clearCashPending(sessionStorage, record);
      unresolved.current = null;
      setPending(null);
      setCheck(null);
    } catch { storageProblem(); }
  }

  function confirmed(record: FrozenCash, context: string) {
    clear(record);
    setNotice({ text: record.kind === 'deposit' ? 'Deposit recorded.' : 'Withdrawal recorded.' });
    if (view.current.transportContext === context && view.current.activeId === record.portfolio_id) {
      reads.current?.abort();
      invalidateCashArtifacts(record.portfolio_id);
      setRevision(null);
      refresh();
    }
    try { channel.current?.postMessage({ context, portfolio: record.portfolio_id }); } catch { /* focus still rechecks */ }
  }

  function begin() {
    if (action.current) return null;
    const controller = new AbortController();
    action.current = controller;
    setBusy(true);
    return controller;
  }

  function end(controller: AbortController) {
    if (action.current === controller) action.current = null;
    if (!controller.signal.aborted) setBusy(false);
  }

  async function submit(draft: MovementDraft, portfolio: number, expected: Binding) {
    if (unresolved.current || storageBlocked.current || !trusted || !currentAccess?.binding ||
        view.current.metadataBusy || currentAccess.portfolio_id !== portfolio || view.current.activeId !== portfolio ||
        expected.context !== currentAccess.binding.context || expected.database_id !== currentAccess.binding.database_id ||
        expected.write_epoch !== currentAccess.binding.write_epoch ||
        !isCashAmount(draft.amount) || !isCalendarDate(draft.date) || draft.date > currentAccess.today) return 'blocked';
    const controller = begin();
    if (!controller) return 'blocked';
    try {
      let record: FrozenCash;
      try {
        record = Object.freeze({
          version: 1, ...draft, operation_id: newOperationId(), portfolio_id: portfolio,
          database_id: expected.database_id, write_epoch: expected.write_epoch, uncertainty: 'initial',
        });
        saveCashPending(sessionStorage, record);
      } catch {
        storageProblem();
        setNotice({ text: 'Tab storage is unavailable. No movement was sent.', error: true });
        return 'blocked';
      }
      unresolved.current = record;
      setPending(record);
      setCheck(null);
      setNotice(null);
      try {
        await submitCash(record, expected, controller.signal);
        if (!controller.signal.aborted) confirmed(record, expected.context);
      } catch (error) {
        if (controller.signal.aborted) return 'sent';
        if (canResolveRejectedAttempt(record, error)) {
          clear(record);
          setNotice({ text: (error as CashRequestError).message, error: true });
          return 'rejected';
        } else {
          const prior = Object.freeze({ ...record, uncertainty: 'prior' as const });
          unresolved.current = prior;
          setPending(prior);
          try { retainUncertainCash(sessionStorage, prior); } catch { /* recovered records are always uncertain */ }
          setNotice({ text: uncertain });
        }
      }
      return 'sent';
    } finally { end(controller); }
  }

  async function reconcile(replay: boolean) {
    const record = unresolved.current;
    const current = view.current;
    if (!record || storageBlocked.current || !current.trusted || !current.transportContext ||
        current.metadataBusy || (replay && currentCheck !== 'absent')) return;
    const controller = begin();
    if (!controller) return;
    setCheck(null);
    setNotice(null);
    // A detached command may still be checked against its original portfolio in the current directory.
    const currentContext = current.transportContext;
    const validContext = () => !controller.signal.aborted && view.current.trusted && view.current.transportContext === currentContext;
    try {
      const availability = await cashAvailability(record.portfolio_id, controller.signal);
      if (!validContext()) return;
      const binding = availability.binding;
      if (!binding || binding.context !== currentContext) {
        setNotice({ text: 'The original database binding could not be checked. The saved movement has been retained.' });
        return;
      }
      if (!sameBinding(record, binding)) {
        setCheck({ scope: currentContext, status: 'fenced' });
        return;
      }
      const result = replay ? await submitCash(record, binding, controller.signal)
        : await lookupCash(record, binding, controller.signal);
      if (!validContext()) return;
      if (result === 'committed') confirmed(record, currentContext);
      else setCheck({ scope: currentContext, status: 'absent' });
    } catch (error) {
      if (validContext()) {
        const detail = error instanceof CashRequestError ? error.message + ' ' : '';
        setNotice({ text: detail + uncertain });
      }
    } finally { end(controller); }
  }

  function acknowledge() {
    if (action.current || (!storageBlocked.current && currentCheck !== 'fenced')) return;
    const record = unresolved.current;
    try {
      if (record) {
        if (!storageBlocked.current || sessionStorage.getItem(CASH_STORAGE_KEY) !== null) {
          clearCashPending(sessionStorage, record);
        }
      }
      else {
        // Never remove a well-formed record that appeared after the storage error.
        const text = sessionStorage.getItem(CASH_STORAGE_KEY);
        if (text !== null) {
          let valid: FrozenCash | null = null;
          try { valid = readCashPending(sessionStorage); } catch { /* explicitly acknowledged evidence */ }
          if (valid) {
            unresolved.current = valid;
            setPending(valid);
            storageBlocked.current = false;
            setEvidenceProblem(false);
            return;
          }
          sessionStorage.removeItem(CASH_STORAGE_KEY);
        }
      }
      unresolved.current = null;
      setPending(null);
      setCheck(null);
      storageBlocked.current = false;
      setEvidenceProblem(false);
      setNotice({ text: 'Saved evidence acknowledged. The earlier outcome remains unconfirmed.' });
    } catch {
      setNotice({ text: lostEvidence, error: true });
    }
  }

  return <CashContext.Provider value={{
    availability: currentAccess,
    availabilityError: access?.scope === scope ? access.error : '',
    revision: trusted && revision?.scope === scope ? revision.token : null,
    revisionFailed: revision?.scope === scope && revision.token === null,
    refresh, pending, busy, canReconcile: trusted && !!transportContext && !mutation.pending,
    blocked: !!pending || busy || evidenceProblem || mutation.pending,
    evidenceProblem, check: currentCheck, notice, submit, reconcile, acknowledge,
  }}>{children}</CashContext.Provider>;
}
