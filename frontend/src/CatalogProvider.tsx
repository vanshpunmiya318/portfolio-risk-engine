import { createContext, useContext, useEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import {
  CATALOG_STORAGE, CatalogError, catalogAvailability, clearPending, definitiveFirstFailure,
  lookupCatalog, makePending, parsePending, persistPending, sameCatalogBinding, submitCatalog,
} from './api/catalog';
import type { Binding, Command, Pending } from './api/catalog';
import { onSessionLost } from './api/localSession';
import { usePortfolios } from './PortfolioProvider';

type Resolution = 'absent' | 'fenced' | null;
type Feedback = { message: string; instrumentId?: string; committed?: boolean };
type CatalogWorkspace = {
  pending: Pending | null; blocked: boolean; busy: boolean; resolution: Resolution;
  feedback: Feedback | null; revisionHint: number; databaseContext: string | null;
  create: (command: Command, reviewed: Binding) => Promise<boolean>;
  reconcile: (replay?: boolean) => Promise<void>;
  acknowledge: () => void;
};
const CatalogContext = createContext<CatalogWorkspace | null>(null);
const channelName = 'riskengine.catalog.changed.v1';
const unresolved = 'The operation outcome is unresolved. Check its receipt before proceeding.';

function restore(): { pending: Pending | null; blocked: boolean } {
  try {
    const raw = sessionStorage.getItem(CATALOG_STORAGE);
    return { pending: raw === null ? null : parsePending(raw), blocked: false };
  } catch {
    return { pending: null, blocked: true };
  }
}

export function CatalogProvider({ children }: { children: ReactNode }) {
  const { directory } = usePortfolios();
  const databaseContext = directory?.context ?? null;
  const [initial] = useState(restore);
  const [pending, setPending] = useState(initial.pending);
  const [blocked, setBlocked] = useState(initial.blocked);
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState<Feedback | null>(null);
  const [resolution, setResolution] = useState<Resolution>(null);
  const [revisionHint, setRevisionHint] = useState(0);
  const saved = useRef(pending);
  const storageBlocked = useRef(blocked);
  const resolutionRef = useRef<Resolution>(null);
  const proofContext = useRef<string | null>(null);
  const active = useRef<AbortController | null>(null);
  const context = useRef(databaseContext);
  const channel = useRef<BroadcastChannel | null>(null);

  useEffect(() => {
    if (typeof BroadcastChannel === 'undefined') return;
    let messages: BroadcastChannel;
    try { messages = new BroadcastChannel(channelName); } catch { return; }
    channel.current = messages;
    messages.onmessage = event => {
      if (event.data === 'catalog-changed') setRevisionHint(value => value + 1);
    };
    return () => { channel.current = null; messages.close(); };
  }, []);

  useEffect(() => {
    const previous = context.current;
    if (databaseContext) context.current = databaseContext;
    if (previous && databaseContext && previous !== databaseContext) {
      active.current?.abort();
      updateResolution(null);
      setFeedback(null);
    }
  }, [databaseContext]);

  useEffect(() => {
    const unsubscribe = onSessionLost(() => active.current?.abort());
    return () => { unsubscribe(); active.current?.abort(); };
  }, []);

  function updateResolution(value: Resolution, verifiedContext: string | null = null) {
    resolutionRef.current = value;
    proofContext.current = verifiedContext;
    setResolution(value);
  }
  function blockStorage(message: string) {
    storageBlocked.current = true;
    setBlocked(true);
    setFeedback({ message });
  }
  function begin() {
    if (active.current || storageBlocked.current) return null;
    const controller = new AbortController();
    active.current = controller;
    setBusy(true);
    setFeedback(null);
    return controller;
  }
  function end(controller: AbortController) {
    if (active.current !== controller) return;
    active.current = null;
    setBusy(false);
  }
  function clear(record: Pending) {
    try {
      clearPending(sessionStorage, record);
      saved.current = null;
      setPending(null);
      return true;
    } catch {
      blockStorage('Saved catalog evidence could not be cleared. Preserve it and reload to check the operation.');
      return false;
    }
  }
  function committed(record: Pending, instrumentId: string) {
    updateResolution(null);
    const cleared = clear(record);
    if (cleared) setFeedback({ message: 'Instrument registration confirmed.', instrumentId, committed: true });
    setRevisionHint(value => value + 1);
    try { channel.current?.postMessage('catalog-changed'); } catch { /* local refresh already requested */ }
  }

  async function create(command: Command, reviewed: Binding) {
    if (saved.current) return false;
    const controller = begin();
    if (!controller) return false;
    const { signal } = controller;
    let record: Pending | undefined;
    try {
      const availability = await catalogAvailability(signal);
      signal.throwIfAborted();
      const binding = availability.binding;
      if (!binding || binding.context !== reviewed.context || !sameCatalogBinding(binding, reviewed)) {
        setFeedback({ message: 'Registration authorization changed. Refresh and review the draft again.' });
        return false;
      }
      signal.throwIfAborted();
      try {
        record = makePending(command, binding);
        persistPending(sessionStorage, record);
      } catch {
        blockStorage('The operation could not be saved in this tab. No registration was sent.');
        return false;
      }
      saved.current = record;
      setPending(record);
      updateResolution(null);
      const result = await submitCatalog(record, binding, signal);
      signal.throwIfAborted();
      if (result.status === 'committed') committed(record, result.instrument_id);
      else if (clear(record)) setFeedback({ message: 'This instrument already exists.', instrumentId: result.instrument_id });
      return true;
    } catch (error) {
      if (signal.aborted) return false;
      const message = error instanceof CatalogError ? error.message : 'The registration response could not be verified.';
      if (record && definitiveFirstFailure(error)) {
        if (clear(record)) setFeedback({ message });
      } else {
        setFeedback({ message: record ? message + ' ' + unresolved : message });
      }
      return false;
    } finally { end(controller); }
  }

  async function reconcile(replay = false) {
    const record = saved.current;
    if (!record || replay && resolutionRef.current !== 'absent') return;
    const controller = begin();
    if (!controller) return;
    const { signal } = controller;
    const previouslyChecked = proofContext.current;
    updateResolution(null);
    try {
      const availability = await catalogAvailability(signal);
      signal.throwIfAborted();
      const binding = availability.binding;
      if (!binding) {
        setFeedback({ message: 'The original database binding could not be verified. The saved operation is retained.' });
        return;
      }
      if (!sameCatalogBinding(record, binding)) {
        updateResolution('fenced');
        return;
      }
      if (replay && previouslyChecked !== binding.context) {
        setFeedback({ message: 'The transport context changed. Check the receipt again before replaying.' });
        return;
      }
      const result = replay ? await submitCatalog(record, binding, signal) : await lookupCatalog(record, binding, signal);
      signal.throwIfAborted();
      if (result.status === 'committed') committed(record, result.instrument_id);
      else if (result.status === 'absent') updateResolution('absent', binding.context);
      else setFeedback({
        message: 'This instrument already exists. The original operation remains unresolved.',
        instrumentId: result.instrument_id,
      });
    } catch (error) {
      if (signal.aborted) return;
      if (error instanceof CatalogError && ['stale_database_id', 'stale_write_epoch'].includes(error.reason)) {
        updateResolution('fenced');
      } else setFeedback({ message: (error instanceof CatalogError ? error.message + ' ' : '') + unresolved });
    } finally { end(controller); }
  }

  function acknowledge() {
    if (active.current || storageBlocked.current || resolutionRef.current !== 'fenced' || !saved.current) return;
    if (!clear(saved.current)) return;
    updateResolution(null);
    setFeedback({ message: 'Historical evidence acknowledged. The original outcome remains unresolved.' });
  }

  return <CatalogContext.Provider value={{
    pending, blocked, busy, resolution, feedback, revisionHint, databaseContext, create, reconcile, acknowledge,
  }}>{children}</CatalogContext.Provider>;
}

export function useCatalog() {
  const value = useContext(CatalogContext);
  if (!value) throw new Error('Missing catalog workspace.');
  return value;
}
