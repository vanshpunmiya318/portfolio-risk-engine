"""Instrument onboarding with actual Chrome and protected production routes."""

from contextlib import ExitStack
import json

import pytest

from riskengine.db import lifecycle, maintenance
from riskengine.db.maintenance_lock import application_database_ownership
from test_cash_browser import KEY as CASH_KEY, Tab
from test_catalog_commands import counts, inherited, read
from test_local_access import BROWSER_HOST, serving
from test_portfolio_management_browser import browser, pytestmark
from test_public_v3 import select


KEY = "riskengine.catalog.pending.v1"
HOOK = """
window.catalogPosts = [];
const catalogFetch = window.fetch;
window.fetch = async (path, options) => {
  if (String(path).startsWith('/api/instruments?') && window.holdCatalogSearch) {
    window.holdCatalogSearch = false;
    const result = await catalogFetch(path, {...options, signal: undefined});
    return new Promise(resolve => { window.releaseCatalogSearch = () => resolve(result); });
  }
  if (String(path) === '/api/instruments' && options?.method === 'POST') {
    catalogPosts.push({body: JSON.parse(options.body), saved: JSON.parse(sessionStorage.getItem('riskengine.catalog.pending.v1'))});
    if (window.dropCatalog) throw new TypeError('lost before dispatch');
    const response = await catalogFetch(path, options);
    if (window.loseCatalog) throw new TypeError('lost acknowledgement');
    if (window.malformedCatalog) return Response.json({status:'committed'}, {headers:response.headers});
    return response;
  }
  return catalogFetch(path, options);
};
"""


@pytest.fixture
def image(tmp_path, monkeypatch):
    path = lifecycle.create_database(tmp_path / "managed")
    select(path, monkeypatch)
    return path


class CatalogTab(Tab):
    def __init__(self, cdp, js):
        super().__init__(cdp, js)
        cdp("Page.addScriptToEvaluateOnNewDocument", {"source": HOOK})

    def start(self, page="transactions", *, renew=True):
        previous_document = self.js("performance.timeOrigin")
        super().start(page, renew=renew)
        # The previous document can still render matching buttons after Page.navigate.
        self.wait(f"performance.timeOrigin !== {json.dumps(previous_document)}"
                  f" && new URL(location.href).searchParams.get('visit') === '{self.generation}' && !location.hash")

    def button(self, label, *, twice=False):
        self.wait(f"""(() => {{
          const button = [...document.querySelectorAll('button')]
            .find(item => item.textContent === {json.dumps(label)} && !item.disabled);
          if (!button) return false;
          button.click();
          {"button.click();" if twice else ""}
          return true;
        }})()""")

    def register(self, symbol="C3TEST", name=" Fictional test ", *, etf=False, twice=False):
        self.review_catalog(symbol, name, etf=etf)
        self.button("Confirm registration", twice=twice)

    def review_catalog(self, symbol, name, *, etf=False):
        if not self.js("!!document.getElementById('catalog-name')"):
            self.button("Start registration")
        self.wait("!!document.getElementById('catalog-name')")
        self.set_input("#catalog-display_symbol", symbol)
        self.set_input("#catalog-name", name)
        self.js("""{
          const textarea = document.getElementById('catalog-listing_reference');
          Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set.call(textarea, ' Test evidence <sample> ');
          textarea.dispatchEvent(new Event('input', {bubbles:true}));
        }""")
        if etf:
            self.js("""{const asset=document.getElementById('catalog-asset_type');
              asset.value='etf'; asset.dispatchEvent(new Event('change',{bubbles:true}));}""")
        self.button("Review registration")
        self.text("Confirm registration")

    def catalog_record(self):
        return self.js(f"JSON.parse(sessionStorage.getItem({json.dumps(KEY)}))")

    def navigate(self, route):
        self.js(f"document.querySelector('.page-nav a[href={json.dumps(route)}]').click()")


def assert_no_market_effect(path):
    for table in ("transactions", "prices", "corporate_actions", "corporate_action_coverage", "instrument_provider_mappings"):
        assert read(path, f"SELECT * FROM {table}") == []


def test_register_before_portfolio_duplicate_and_presentation(image, monkeypatch, tmp_path):
    with serving(monkeypatch) as port, browser(tmp_path, port) as (cdp, js):
        tab = CatalogTab(cdp, js)
        tab.start("instruments")
        tab.text("The catalog is empty.")
        tab.review_catalog("C3TEST", " Fictional test ")
        assert js("document.activeElement.id") == "catalog-review"
        tab.button("Cancel registration")
        assert js("document.activeElement.textContent") == "Start registration"
        assert js("catalogPosts.length") == 0
        tab.register(twice=True)
        tab.text("Instrument registration confirmed.")
        tab.text("User-supplied identity")
        tab.text("Unassigned provider")
        assert js("catalogPosts.length") == 1
        posted, = js("catalogPosts")
        assert posted["saved"]["command"]["name"] == " Fictional test "
        assert posted["saved"]["command"]["listing_reference"] == " Test evidence <sample> "
        assert posted["saved"]["command"]["name"] == posted["body"]["name"]
        assert "context" not in posted["saved"]
        assert tab.catalog_record() is None
        tab.register("C3ETF", "ETF " + "A"*240, etf=True)
        tab.wait("document.querySelectorAll('.catalog-list li').length===2")
        js("document.querySelector('.catalog-symbol').click()")
        tab.text("Internal ticker")
        tab.text("XNAS:C3TEST")
        assert js("""!document.querySelector('[aria-label="Instrument detail"]').textContent.includes('Test evidence')""")
        tab.button("Close detail")
        tab.register()
        tab.text("This instrument already exists.")
        assert tab.catalog_record() is None
        tab.register(name="Conflicting name")
        tab.text("This listing already exists with different reviewed details.")
        assert tab.catalog_record() is None
        tab.set_input("#catalog-search", "does-not-match")
        tab.text("No instruments match this search.")
        tab.set_input("#catalog-search", "C3ETF")
        tab.wait("document.querySelectorAll('.catalog-list li').length===1")
        for width in (320, 375, 1440):
            cdp("Emulation.setDeviceMetricsOverride", {
                "width": width, "height": 800, "deviceScaleFactor": 1, "mobile": width < 500,
            })
            for theme in ("dark", "light"):
                js(f"document.querySelector('input[name=theme][value={theme}]').click()")
                tab.wait(f"document.documentElement.dataset.theme === {json.dumps(theme)}")
                assert js("document.documentElement.scrollWidth <= innerWidth")
    assert counts(image) == (2, 2, 2)
    assert read(image, "SELECT name FROM instruments WHERE ticker='XNAS:C3TEST'") == [(" Fictional test ",)]
    assert read(image, "SELECT * FROM portfolios") == read(image, "SELECT * FROM cash_flows") == []
    assert_no_market_effect(image)


def test_registration_detail_does_not_depend_on_a_valid_search(image, monkeypatch, tmp_path):
    with serving(monkeypatch) as port, browser(tmp_path, port) as (cdp, js):
        tab = CatalogTab(cdp, js)
        tab.start("instruments")
        tab.register("DETAIL", "Fictional detail test")
        tab.text("Instrument registration confirmed.")
        query = "x" * 101
        tab.set_input("#catalog-search", query)
        tab.text("Search accepts up to 100 characters")
        js("document.querySelector('.catalog-notice a[href*=instrument]').click()")
        tab.wait("document.querySelector('[aria-label=\"Instrument detail\"] h2')?.textContent.includes('DETAIL')")
        assert js("document.getElementById('catalog-search').value") == query
        assert js("document.body.innerText.includes('Search accepts up to 100 characters')")
        assert js("!document.body.innerText.includes('Loading instrument detail')")
        assert js("catalogPosts.length") == 1
        for width in (320, 375):
            cdp("Emulation.setDeviceMetricsOverride", {
                "width": width, "height": 800, "deviceScaleFactor": 1, "mobile": True,
            })
            for theme in ("dark", "light"):
                js(f"document.querySelector('input[name=theme][value={theme}]').click()")
                tab.wait(f"document.documentElement.dataset.theme === {json.dumps(theme)}")
                assert js("document.documentElement.scrollWidth <= innerWidth")
        tab.set_input("#catalog-search", "DETAIL")
        tab.wait("document.querySelectorAll('.catalog-list li').length === 1")
        tab.text("Internal ticker")
        js("""{
          const realFetch = window.fetch;
          window.fetch = (path, options) =>
            String(path).startsWith('/api/instruments?') && window.failSearch
              || path === '/api/instruments/creation/availability' && window.failContext
              ? Promise.resolve(Response.json({}, {status: 503}))
              : realFetch(path, options);
          window.failSearch = true;
        }""")
        tab.button("Refresh catalog")
        tab.text("The catalog could not be loaded.")
        tab.text("Internal ticker")
        js("window.failContext = true")
        tab.button("Refresh catalog")
        tab.text("The database context could not be verified.")
        assert js("!document.body.innerText.includes('Loading instrument detail')")
        js("window.failContext = false")
        tab.button("Refresh catalog")
        tab.text("Internal ticker")
    assert counts(image) == (1, 1, 1)


def test_late_detail_body_cannot_replace_new_selection(image, monkeypatch, tmp_path):
    inherited(image, 1, "FIRST")
    inherited(image, 2, "SECOND")
    with serving(monkeypatch) as port, browser(tmp_path, port) as (cdp, js):
        tab = CatalogTab(cdp, js)
        tab.start("instruments")
        tab.wait("document.querySelectorAll('.catalog-symbol').length === 2")
        js("""{
          const realFetch = window.fetch;
          window.fetch = async (path, options) => {
            if (path !== '/api/instruments/1') return realFetch(path, options);
            const response = await realFetch(path, {...options, signal: undefined});
            const body = await response.json();
            response.json = () => new Promise(resolve => {
              window.releaseOldDetail = () => { resolve(body); return true; };
            });
            return response;
          };
        }""")
        tab.button("FIRST")
        tab.wait("!!window.releaseOldDetail")
        tab.button("SECOND")
        heading = "document.querySelector('[aria-label=\"Instrument detail\"] h2')"
        tab.wait(f"{heading}?.textContent.includes('SECOND')")
        js("window.releaseOldDetail()")
        assert js(f"{heading}.textContent.includes('SECOND')")
        js("window.releaseOldDetail = null")
        tab.button("FIRST")
        tab.wait("!!window.releaseOldDetail")
        js("""{
          const realFetch = window.fetch;
          window.fetch = (path, options) => path === '/api/local-session'
            ? Promise.resolve(Response.json({}, {status: 401}))
            : realFetch(path, options);
          window.dispatchEvent(new Event('focus'));
        }""")
        tab.text("Local session unavailable")
        js("window.releaseOldDetail()")
        assert js(f"!{heading}")


def test_lost_acknowledgement_across_restart(image, monkeypatch, tmp_path):
    with ExitStack() as chrome:
        with serving(monkeypatch) as port:
            cdp, js = chrome.enter_context(browser(tmp_path, port))
            tab = CatalogTab(cdp, js)
            tab.start("instruments")
            tab.text("The catalog is empty.")
            js("window.loseCatalog = true")
            tab.register()
            tab.text("The operation outcome is unresolved.")
            frozen = tab.catalog_record()
            tab.navigate("/overview")
            tab.text("Saved catalog registration")
            assert tab.catalog_record() == frozen
            assert counts(image) == (1, 1, 1)
        with serving(monkeypatch, port=port):
            tab.start("overview", renew=False)
            tab.text("Local session unavailable")
            assert tab.catalog_record() == frozen
            tab.start("overview")
            tab.button("Check catalog receipt")
            tab.text("Instrument registration confirmed.")
            assert tab.catalog_record() is None and js("catalogPosts.length") == 0
    assert counts(image) == (1, 1, 1)


def test_absent_rollback_then_exact_replay(image, monkeypatch, tmp_path):
    with serving(monkeypatch) as port, browser(tmp_path, port) as (cdp, js):
        tab = CatalogTab(cdp, js)
        tab.start("instruments")
        tab.text("The catalog is empty.")
        js("window.dropCatalog = true")
        tab.register()
        tab.text("The operation outcome is unresolved.")
        saved = tab.catalog_record()
        js("window.dropCatalog = false")
        tab.button("Check catalog receipt")
        tab.text("No catalog receipt is visible")
        assert js("catalogPosts.length") == 1
        with application_database_ownership(image, writer=True):
            tab.button("Review exact replay")
            tab.button("Confirm exact replay")
            tab.text("Another database write is in progress.")
        assert tab.catalog_record() == saved
        tab.button("Check catalog receipt")
        tab.button("Review exact replay")
        tab.button("Confirm exact replay")
        tab.text("Instrument registration confirmed.")
        assert tab.catalog_record() is None
        posts = js("catalogPosts")
        assert len(posts) == 3 and all(item["body"] == posts[0]["body"] and item["saved"] == saved for item in posts)
    assert counts(image) == (1, 1, 1)


def test_exact_existing_after_uncertainty_is_not_a_receipt(image, monkeypatch, tmp_path):
    with serving(monkeypatch) as port, browser(tmp_path, port) as (cdp, js):
        tab = CatalogTab(cdp, js)
        tab.start("instruments")
        tab.text("The catalog is empty.")
        js("window.dropCatalog = true")
        tab.register()
        tab.text("The operation outcome is unresolved.")
        saved = tab.catalog_record()
        js("window.dropCatalog = false")
        tab.button("Check catalog receipt")
        tab.text("No catalog receipt is visible")
        result = js("""(async()=>{
          const first=catalogPosts[0].body;
          const result=await catalogFetch('/api/instruments',{method:'POST',
            headers:{'X-RiskEngine-Request':'1','Content-Type':'application/json'},
            body:JSON.stringify({...first,operation_id:'f'.repeat(32)})});
          return result.status;
        })()""")
        assert result == 200
        tab.button("Review exact replay")
        tab.button("Confirm exact replay")
        tab.text("The original operation remains unresolved.")
        assert tab.catalog_record() == saved
    assert counts(image) == (1, 1, 1)


def test_restore_and_adoption_fence_pending_evidence(image, monkeypatch, tmp_path):
    bundle = maintenance.create_backup(image.parent)
    with ExitStack() as chrome:
        with serving(monkeypatch) as port:
            cdp, js = chrome.enter_context(browser(tmp_path, port))
            tab = CatalogTab(cdp, js)
            tab.start("instruments")
            tab.text("The catalog is empty.")
            js("window.dropCatalog = true")
            tab.register()
            tab.text("The operation outcome is unresolved.")
            saved = tab.catalog_record()
        maintenance.restore_backup(bundle, image.parent)
        with serving(monkeypatch, port=port):
            tab.start("instruments")
            tab.button("Check catalog receipt")
            tab.text("Replay is unavailable.")
            assert tab.catalog_record() == saved and js("catalogPosts.length") == 0
        adopted = lifecycle.adopt_database(image, tmp_path / "adopted", schema=3)
        select(adopted, monkeypatch)
        with serving(monkeypatch, port=port):
            tab.start("instruments")
            tab.button("Check catalog receipt")
            tab.text("Replay is unavailable.")
            assert tab.catalog_record() == saved and js("catalogPosts.length") == 0
            assert js("![...document.querySelectorAll('button')].some(b=>b.textContent==='Review exact replay')")
    assert counts(image) == counts(adopted) == (0, 0, 0)


def test_cash_and_catalog_evidence_are_independent(image, monkeypatch, tmp_path):
    from test_catalog_commands import seed
    seed(image, "INSERT INTO portfolios VALUES (1,'Cash','USD')")
    with serving(monkeypatch) as port, browser(tmp_path, port) as (cdp, js):
        tab = CatalogTab(cdp, js)
        tab.start()
        tab.summary("US$0.00")
        js("window.dropBeforeCash = true")
        tab.move("100")
        tab.text("Saved movement")
        saved_cash = js(f"sessionStorage.getItem('{CASH_KEY}')")
        tab.navigate("/instruments")
        tab.text("The catalog is empty.")
        js("window.malformedCatalog = true")
        tab.register()
        tab.text("The operation outcome is unresolved.")
        saved = tab.catalog_record()
        assert saved and js(f"sessionStorage.getItem('{CASH_KEY}')") == saved_cash
        tab.navigate("/transactions")
        tab.button("Check movement status")
        tab.text("No receipt is visible")
        tab.button("Replay exact movement")
        js("window.dropBeforeCash = false")
        tab.button("Confirm exact replay")
        tab.summary("US$100.00")
        assert tab.catalog_record() == saved
        tab.button("Check catalog receipt")
        tab.text("Instrument registration confirmed.")
        assert tab.catalog_record() is None and js(f"sessionStorage.getItem('{CASH_KEY}')") is None
    assert counts(image) == (1, 1, 1)
    assert read(image, "SELECT amount FROM cash_flows") == [(100.0,)]
    assert_no_market_effect(image)


def test_mixed_revision_page_restarts_search(image, monkeypatch, tmp_path):
    for index in range(26):
        inherited(image, index + 1, f"PAGER{index:02d}")
    with serving(monkeypatch) as port, browser(tmp_path, port) as (cdp, js):
        tab = CatalogTab(cdp, js)
        tab.start("instruments")
        tab.text("Load more instruments")
        tab.set_input("#catalog-search", "PAGER")
        tab.wait("document.querySelectorAll('.catalog-list li').length===25")
        js("""window.appendCatalog = async (symbol, token) => {
          const availability = await (await catalogFetch('/api/instruments/creation/availability')).json();
          const response=await catalogFetch('/api/instruments',{method:'POST',
            headers:{'X-RiskEngine-Request':'1','Content-Type':'application/json'},
            body:JSON.stringify({...availability.binding,operation_id:token.repeat(32), venue_mic:'XNAS',
              display_symbol:symbol,name:'New item',asset_type:'etf',currency:'USD',sector:null,listing_reference:'test'})});
          return response.status;
        }""")
        assert js("appendCatalog('PAGERNEW', 'f')") == 200
        tab.button("Load more instruments")
        tab.text("Search restarted from the first page.")
        tab.wait("document.querySelectorAll('.catalog-list li').length===25")
        assert js("document.getElementById('catalog-search').value") == "PAGER"
        tab.button("Load more instruments")
        tab.wait("document.querySelectorAll('.catalog-list li').length===27")
        assert js("appendCatalog('PAGERDETAIL', 'e')") == 200
        js("document.querySelector('.catalog-symbol').click()")
        tab.wait("document.querySelectorAll('.catalog-list li').length===25")
        tab.wait("document.querySelector('[aria-label=\"Instrument detail\"] h2')?.textContent.includes('PAGER00')")
        assert js("document.getElementById('catalog-search').value") == "PAGER"
    assert counts(image) == (28, 2, 2)


def test_stale_search_storage_failure_and_cross_tab_hint(image, monkeypatch, tmp_path):
    inherited(image, 1, "OLD")
    with serving(monkeypatch) as port, browser(tmp_path, port) as (cdp, js):
        tab = CatalogTab(cdp, js)
        tab.start("instruments")
        tab.text("OLD")
        js("window.holdCatalogSearch = true")
        tab.set_input("#catalog-search", "OLD")
        tab.wait("!!window.releaseCatalogSearch")
        tab.set_input("#catalog-search", "NEW")
        tab.text("No instruments match this search.")
        js("window.releaseCatalogSearch()")
        assert js("!document.querySelector('.catalog-list')")
        target = cdp("Target.createTarget", {"url": "about:blank"})["targetId"]
        session = cdp("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]
        other = CatalogTab(lambda method, params=None: cdp(method, params, target_session=session),
                           lambda expression: js(expression, target_session=session))
        other.start("instruments", renew=False)
        other.register("NEW")
        other.text("Instrument registration confirmed.")
        tab.wait("document.querySelector('.catalog-symbol')?.textContent==='NEW'")
        assert js("document.getElementById('catalog-search').value") == "NEW"
        js("""{
          const original = Storage.prototype.setItem;
          Storage.prototype.setItem = function(key, value) {
            if (key === 'riskengine.catalog.pending.v1') throw new DOMException('Unavailable', 'QuotaExceededError');
            return original.call(this, key, value);
          };
        }""")
        tab.register("FAIL")
        tab.text("No registration was sent.")
        assert js("catalogPosts.length") == 0
        tab.wait("document.getElementById('catalog-display_symbol')?.value==='FAIL'")
    assert counts(image) == (2, 1, 1)


@pytest.mark.parametrize("version", [2, 3])
def test_earlier_and_read_only_catalog_meaning(tmp_path, monkeypatch, version):
    path = lifecycle.create_database(tmp_path / "browsing", schema=version)
    from test_catalog_commands import seed
    if version == 3:
        inherited(path, 2**63 - 1, "INHERITED")
    else:
        seed(path, "INSERT INTO instruments VALUES (9223372036854775807,'INHERITED','Legacy','stock','EUR',NULL,'test')")
    select(path, monkeypatch, writable=version == 2)
    with serving(monkeypatch) as port, browser(tmp_path, port) as (cdp, js):
        tab = CatalogTab(cdp, js)
        tab.start("instruments")
        tab.text("Listing identity not established")
        tab.text("Venue unknown")
        tab.text("explicit offline V2-to-V3 migration" if version == 2 else "Registration requires a writable managed V3 database.")
        js("document.querySelector('.catalog-symbol').click()")
        tab.text("9223372036854775807")
        assert js("![...document.querySelectorAll('button')].some(b=>b.textContent==='Start registration')")
