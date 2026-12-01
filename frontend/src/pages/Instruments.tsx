import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import {
  CatalogError, catalogAvailability, instrumentDetail, searchCatalog, venues,
} from '../api/catalog';
import type { Availability, CatalogPage, Instrument } from '../api/catalog';
import { useCatalog } from '../CatalogProvider';
import { onSessionLost } from '../api/localSession';
import { assetLabel, CatalogRegistration } from '../components/CatalogRegistration';

const origins = { manual: 'Manually registered', inherited_unknown: 'Inherited', bundled_demo: 'Demo record' };
const identities = {
  unverified: 'Listing identity not established', simulated: 'Simulated identity', user_supplied: 'User-supplied identity',
  stored_verified: 'Stored verification claim',
};
const providers: Record<string, string> = { tiingo: 'Tiingo', yahoo_finance: 'Yahoo Finance', test: 'Test source' };
const provider = (item: Instrument) => item.primary_source ? providers[item.primary_source] : 'Unassigned provider';
const symbol = (item: Instrument) => item.display_symbol ?? item.ticker;
const venueLabel = (item: Instrument) => item.venue_mic ? venues[item.venue_mic] + ' (' + item.venue_mic + ')' : 'Venue unknown';
const queryValid = (q: string) => [...q].length <= 100 && !/[\u0000-\u001f\p{Cs}]/u.test(q);

type DetailState = { key: string; status: 'loading' | 'error' }
  | { key: string; status: 'ready'; instrument: Instrument };

export function mergeCatalogPages(current: CatalogPage, next: CatalogPage): CatalogPage | null {
  if (current.context !== next.context || current.revision !== next.revision) return null;
  const instruments = new Map(current.instruments.map(item => [item.id, item]));
  for (const item of next.instruments) if (!instruments.has(item.id)) instruments.set(item.id, item);
  return { ...next, instruments: [...instruments.values()] };
}

export function Instruments() {
  const { revisionHint, databaseContext } = useCatalog();
  const [params, setParams] = useSearchParams();
  const selected = params.get('instrument');
  const [query, setQuery] = useState('');
  const [loadedPage, setPage] = useState<CatalogPage | null>(null);
  const [confirmedContext, setConfirmedContext] = useState<string | null>(null);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [reload, setReload] = useState(0);
  const [availability, setAvailability] = useState<Availability | null>(null);
  const [checking, setChecking] = useState(true);
  const [detailState, setDetail] = useState<DetailState | null>(null);
  const listRequest = useRef<AbortController | null>(null);
  const detailRequest = useRef<AbortController | null>(null);
  const detailRestarted = useRef(false);
  const heading = useRef<HTMLHeadingElement>(null);
  // Availability is a verified server snapshot even when registration is unavailable.
  const availabilityContext = availability?.context ?? null;
  const knownContext = databaseContext ?? availabilityContext;
  const page = !knownContext || loadedPage?.context === knownContext ? loadedPage : null;
  const selectedContext = page?.context ?? (availabilityContext === knownContext ? availabilityContext : null);
  const selectedRevision = page?.revision; // undefined means there is no list to reconcile.
  const detailKey = JSON.stringify([selected, selectedContext, !!page, selectedRevision, reload, revisionHint]);
  const currentDetail = detailState?.key === detailKey ? detailState : null;
  const detail = currentDetail?.status === 'ready' ? currentDetail.instrument : null;

  function refresh() {
    listRequest.current?.abort();
    detailRequest.current?.abort();
    setReload(value => value + 1);
  }
  useEffect(() => {
    const onFocus = () => setReload(value => value + 1);
    window.addEventListener('focus', onFocus);
    return () => window.removeEventListener('focus', onFocus);
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    setChecking(true);
    void catalogAvailability(controller.signal).then(value => {
      if (!controller.signal.aborted) setAvailability(value);
    }, () => {
      if (!controller.signal.aborted) setAvailability(null);
    }).finally(() => { if (!controller.signal.aborted) setChecking(false); });
    return () => controller.abort();
  }, [reload, databaseContext]);

  useEffect(() => {
    const controller = new AbortController();
    listRequest.current?.abort();
    listRequest.current = controller;
    setPage(null);
    setError(null);
    setBusy(queryValid(query));
    if (!queryValid(query)) {
      setError('Search accepts up to 100 characters without control characters.');
    }
    const timer = queryValid(query) ? window.setTimeout(() => {
      void searchCatalog(query, controller.signal).then(value => {
        if (!controller.signal.aborted) {
          setPage(value);
          setConfirmedContext(value.context);
        }
      }, () => {
        if (!controller.signal.aborted) setError('The catalog could not be loaded. Refresh to try again.');
      }).finally(() => {
        if (!controller.signal.aborted) { setBusy(false); listRequest.current = null; }
      });
    }, query ? 200 : 0) : undefined;
    return () => { window.clearTimeout(timer); listRequest.current?.abort(); };
  }, [query, reload, revisionHint, databaseContext]);

  useEffect(() => {
    detailRestarted.current = false;
  }, [selected, query, databaseContext]);

  useLayoutEffect(() => {
    if (!selected || !selectedContext) return;
    const controller = new AbortController();
    detailRequest.current = controller;
    setDetail({ key: detailKey, status: 'loading' });
    const unsubscribe = onSessionLost(() => controller.abort());
    void instrumentDetail(selected, selectedContext, controller.signal).then(result => {
      if (controller.signal.aborted) return;
      if (selectedRevision === undefined || result.revision === selectedRevision) {
        if (selectedRevision !== undefined) detailRestarted.current = false;
        setDetail({ key: detailKey, status: 'ready', instrument: result.instrument });
      } else if (!detailRestarted.current) {
        detailRestarted.current = true;
        setNotice('The catalog changed. Search restarted from the first page.');
        refresh();
      } else {
        setDetail({ key: detailKey, status: 'error' });
      }
    }, () => {
      if (!controller.signal.aborted) setDetail({ key: detailKey, status: 'error' });
    });
    return () => { unsubscribe(); controller.abort(); };
  }, [selected, selectedContext, selectedRevision, detailKey]);
  useEffect(() => { if (detail) heading.current?.focus(); }, [detail]);

  async function more() {
    if (!page?.next_cursor || listRequest.current || busy) return;
    const controller = new AbortController();
    listRequest.current = controller;
    setBusy(true);
    setError(null);
    try {
      const next = await searchCatalog(query, controller.signal, page.next_cursor, page.context);
      if (controller.signal.aborted) return;
      const merged = mergeCatalogPages(page, next);
      if (merged) setPage(merged);
      else {
        setNotice('The catalog changed. Search restarted from the first page.');
        refresh();
      }
    } catch (issue) {
      if (controller.signal.aborted) return;
      if (issue instanceof CatalogError && issue.reason === 'stale_context') {
        setNotice('The database changed. Search restarted from the first page.');
        refresh();
      } else setError('The next page could not be loaded. Try again or refresh the catalog.');
    } finally {
      if (listRequest.current === controller && !controller.signal.aborted) {
        listRequest.current = null;
        setBusy(false);
      }
    }
  }
  function choose(id: string | null) {
    detailRequest.current?.abort();
    setDetail(null);
    setParams(id ? { instrument: id } : {}, { replace: true });
  }
  return <>
    <section className="page-intro">
      <h1>Instruments</h1>
      <p>Browse the catalog for this database.</p>
    </section>
    <section className="catalog-panel" aria-label="Instrument catalog">
      <div className="catalog-toolbar">
        <label htmlFor="catalog-search">Search instruments
          <input id="catalog-search" type="search" value={query} placeholder="Symbol, ticker or name"
            onChange={event => {
              listRequest.current?.abort();
              setNotice(null);
              setPage(null);
              setQuery(event.target.value);
            }} />
        </label>
        <button type="button" onClick={() => { detailRestarted.current = false; setNotice(null); refresh(); }}>Refresh catalog</button>
      </div>
      {notice && <p role="status">{notice}</p>}
      {error && <p role="alert">{error}</p>}
      {busy && <p role="status">{page ? 'Loading more instruments…' : 'Loading instrument catalog…'}</p>}
      {page && !page.instruments.length && <p role="status">{query.trim() ? 'No instruments match this search.' : 'The catalog is empty.'}</p>}
      {!!page?.instruments.length && <ul className="catalog-list">
        {page.instruments.map(item => <li key={item.id}>
          <div className="catalog-instrument">
            {item.id_status === 'nonpositive'
              ? <strong>{symbol(item)}</strong>
              : <button type="button" className="catalog-symbol" aria-label={'View ' + symbol(item) + ' · ' + venueLabel(item)}
                aria-pressed={selected === item.id} onClick={() => choose(item.id)}>{symbol(item)}</button>}
            <span>{item.name}</span>
          </div>
          <p>{assetLabel(item.asset_type)} · {item.currency} · {venueLabel(item)}</p>
          <p>{origins[item.catalog_origin]} · {identities[item.listing_identity]} · {provider(item)}</p>
        </li>)}
      </ul>}
      {page?.next_cursor && <button type="button" disabled={busy} onClick={() => void more()}>Load more instruments</button>}
    </section>
    {selected && <section className="catalog-panel" aria-label="Instrument detail">
      {detail ? <>
        <h2 tabIndex={-1} ref={heading}>{symbol(detail)} · {detail.name}</h2>
        <dl className="catalog-fields">
          <dt>Asset type</dt><dd>{assetLabel(detail.asset_type)}</dd>
          <dt>Currency</dt><dd>{detail.currency}</dd>
          <dt>Venue</dt><dd>{venueLabel(detail)}</dd>
          <dt>Sector</dt><dd>{detail.sector ?? 'Unspecified'}</dd>
          <dt>Origin</dt><dd>{origins[detail.catalog_origin]}</dd>
          <dt>Listing identity</dt><dd>{identities[detail.listing_identity]}{detail.listing_identity === 'stored_verified' && '. The application has not independently verified it.'}</dd>
          <dt>Provider</dt><dd>{provider(detail)}{detail.primary_source && '. Assignment does not establish price availability.'}</dd>
          <dt>Internal ticker</dt><dd>{detail.ticker}</dd>
          <dt>Instrument ID</dt><dd>{detail.id}</dd>
        </dl>
      </> : !selectedContext && checking ? <p role="status">Checking database context…</p>
        : currentDetail?.status === 'loading' ? <p role="status">Loading instrument detail…</p>
        : <p role="alert">{selectedContext ? 'The instrument detail could not be loaded. Refresh the catalog to try again.'
          : 'The database context could not be verified. Refresh the catalog, or reopen the local session if the database changed.'}</p>}
      <button type="button" onClick={() => choose(null)}>Close detail</button>
    </section>}
    <CatalogRegistration availability={availability} loading={checking}
      context={databaseContext === null || confirmedContext === databaseContext ? confirmedContext : null} retry={refresh} />
  </>;
}
