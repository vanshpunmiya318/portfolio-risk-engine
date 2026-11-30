"""Cash entry from real Chrome against the production API and disposable databases."""

from contextlib import closing, ExitStack
import json

import pytest

from managed_fixtures import create_v1
from riskengine.db import lifecycle, maintenance
from riskengine.db.connection import get_connection
from riskengine.db.maintenance_lock import application_database_ownership
from test_local_access import BROWSER_HOST, CODE, serving
from test_portfolio_management_browser import BROWSER_HOOKS, browser, pytestmark, wait_until


KEY = "riskengine.cash.pending.v1"
CASH_HOOKS = BROWSER_HOOKS + """
window.cashPosts = [];
const observedFetch = window.fetch;
window.fetch = async (path, init) => {
  if (window.incompleteCashStatus && String(path).includes('/cash-flows/operations/')) {
    return Response.json({status: 'committed'});
  }
  if (window.holdCashReport && String(path).includes('/report?')) {
    return new Promise(resolve => { window.releaseCashReport = async () => resolve(await observedFetch(path, init)); });
  }
  if (window.holdCompletedMarkdown && String(path).includes('format=markdown')) {
    const response = await observedFetch(path, init);
    window.completedMarkdownSignal = init.signal;
    return new Promise(resolve => { window.releaseCompletedMarkdown = () => resolve(response); });
  }
  if (init?.method === 'POST' && String(path).endsWith('/cash-flows')) {
    cashPosts.push(JSON.parse(init.body));
    if (window.dropBeforeCash) throw new TypeError('simulated lost connection');
    const response = await observedFetch(path, init);
    if (window.loseCashAcknowledgement) throw new TypeError('simulated lost acknowledgement');
    if (window.holdCashAcknowledgement) {
      return new Promise(resolve => { window.releaseCash = () => resolve(response); });
    }
    return response;
  }
  return observedFetch(path, init);
};
"""


@pytest.fixture
def cash_db(tmp_path, monkeypatch, request):
    version = getattr(request, "param", 2)
    path = create_v1(tmp_path / "managed") if version == 1 else lifecycle.create_database(tmp_path / "managed", schema=2)
    with closing(get_connection(path)) as db, db:
        db.execute("INSERT INTO portfolios VALUES (1, ?, 'USD'), (2, 'Other portfolio', 'EUR')",
                   ("Primary cash portfolio " + "Long name " * 6,))
    monkeypatch.setenv("RISKENGINE_DB", str(path))
    if version in (3, "v3-read-only"):
        maintenance.migrate_database(path.parent, to_version=3)
    if version in ("read-only", "v3-read-only"):
        monkeypatch.delenv("RISKENGINE_WRITE_DATA_ROOT", raising=False)
    else:
        monkeypatch.setenv("RISKENGINE_WRITE_DATA_ROOT", str(path.parent))
    monkeypatch.delenv("RISKENGINE_DEMO", raising=False)
    return path


class Tab:
    def __init__(self, cdp, js):
        self.cdp = cdp
        self.js = js
        self.generation = 0
        cdp("Page.addScriptToEvaluateOnNewDocument", {"source": CASH_HOOKS})

    def start(self, page="transactions", *, renew=True):
        self.generation += 1
        target = f"http://{BROWSER_HOST}/{page}?visit={self.generation}"
        if renew:
            target += f"#launch={CODE}"
        self.cdp("Page.navigate", {"url": target})

    def wait(self, script):
        try:
            return wait_until(lambda: self.js(script))
        except AssertionError as error:
            raise AssertionError(f"{error}: {script}\n{self.js('document.body?.innerText')}") from error

    def text(self, words):
        self.wait(f"document.body?.innerText.includes({json.dumps(words)})")

    def button(self, label, *, twice=False):
        finder = f"[...document.querySelectorAll('button')].find(b=>b.textContent==={json.dumps(label)}&&!b.disabled)"
        self.wait(f"!!({finder})")
        self.js(f"{{const button={finder};button.click();{'button.click();' if twice else ''}}}")

    def set_input(self, selector, value):
        self.js(f"""(() => {{
          const input = document.querySelector({json.dumps(selector)});
          Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, {json.dumps(value)});
          input.dispatchEvent(new Event('input', {{bubbles:true}}));
        }})()""")

    def review(self, amount, kind="deposit", day="2026-01-06"):
        self.button("Record cash movement")
        self.set_input('.cash-form input[inputmode="decimal"]', amount)
        self.set_input('.cash-form input[type="date"]', day)
        if kind == "withdrawal":
            self.js("""{
              const select=document.querySelector('.cash-form select');
              select.value='withdrawal';select.dispatchEvent(new Event('change',{bubbles:true}));
            }""")
        self.button("Review movement")
        self.text("Confirm cash movement")

    def move(self, amount, kind="deposit", day="2026-01-06", *, twice=False):
        self.review(amount, kind, day)
        self.button("Confirm movement", twice=twice)

    def select(self, portfolio):
        self.wait(f"!!document.querySelector('.active-portfolio select option[value=\"{portfolio}\"]')")
        self.js(f"""{{const select=document.querySelector('.active-portfolio select');
          select.value='{portfolio}';select.dispatchEvent(new Event('change',{{bubbles:true}}));}}""")

    def summary(self, balance):
        self.wait(f"document.querySelector('.cash-summary dd')?.textContent === {json.dumps(balance)}")

    def frozen(self):
        return self.js(f"JSON.parse(sessionStorage.getItem('{KEY}'))")


def test_cash_entry_review_validation_keyboard_themes_and_isolation(cash_db, monkeypatch, tmp_path):
    with serving(monkeypatch) as port, browser(tmp_path, port) as (cdp, js):
        tab = Tab(cdp, js)
        tab.start("overview")
        tab.text("Record cash on Transactions")
        js("[...document.querySelectorAll('a')].find(a=>a.textContent==='Record cash on Transactions').click()")
        tab.summary("US$0.00")
        cdp("Emulation.setDeviceMetricsOverride", {"width": 390, "height": 760, "deviceScaleFactor": 1, "mobile": False})
        js("document.querySelector('input[name=theme][value=dark]').click()")
        tab.wait("document.documentElement.dataset.theme === 'dark'")
        tab.button("Record cash movement")
        tab.wait("document.activeElement === document.querySelector('.cash-form input[inputmode=decimal]')")
        cdp("Input.insertText", {"text": "000100.2500"})
        tab.wait("document.querySelector('.cash-form input[inputmode=decimal]').value === '000100.2500'")
        tab.set_input('.cash-form input[type="date"]', "2026-01-06")
        assert js("document.querySelector('.cash-form fieldset').getBoundingClientRect().right <= innerWidth")
        js("document.querySelector('.cash-form button[type=submit]').focus()")
        cdp("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter",
                                       "windowsVirtualKeyCode": 13, "text": "\r", "unmodifiedText": "\r"})
        cdp("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
        tab.text("000100.2500 USD")
        assert js("document.activeElement.textContent") == "Confirm movement"
        tab.button("Cancel")
        assert js("cashPosts.length") == 0
        tab.review("1000000000000")
        tab.text("1000000000000 USD")
        tab.button("Cancel")
        assert js("cashPosts.length") == 0
        js("document.querySelector('input[name=theme][value=light]').click()")
        tab.wait("document.documentElement.dataset.theme === 'light'")
        tab.move("100.25", twice=True)
        tab.text("Deposit recorded.")
        tab.summary("US$100.25")
        assert js("cashPosts.length") == 1
        tab.move("50")
        tab.summary("US$150.25")
        tab.move("50")
        tab.summary("US$200.25")
        assert js("new Set(cashPosts.map(p => p.operation_id)).size") == 3
        tab.move("210", "withdrawal")
        tab.text("insufficient cash")
        assert tab.frozen() is None
        tab.button("Cancel")
        tab.move("50", "withdrawal")
        tab.summary("US$150.25")
        tab.move("150.25", "withdrawal")
        tab.summary("US$0.00")
        tab.text("WITHDRAWAL")
        tab.select(2)
        tab.summary("€0.00")
        tab.text("No external cash flows recorded.")
    with closing(get_connection(cash_db, read_only=True)) as db:
        assert db.execute("SELECT COUNT(*) FROM cash_flows WHERE portfolio_id=1").fetchone() == (5,)
        assert db.execute("SELECT COUNT(*) FROM cash_flows WHERE portfolio_id=2").fetchone() == (0,)


def test_storage_failure_and_history_deficit(cash_db, monkeypatch, tmp_path):
    with closing(get_connection(cash_db)) as db, db:
        db.execute("INSERT INTO cash_flows VALUES (1,1,'2026-01-04','DEPOSIT',100,'USD','fixture')")
        db.execute("INSERT INTO instruments(id,ticker,name,asset_type,currency) VALUES (1,'X','X','ETF','USD')")
        db.execute("INSERT INTO transactions VALUES (1,1,1,'2026-01-08','BUY',4,20,'USD','fixture')")
    with serving(monkeypatch) as port, browser(tmp_path, port) as (cdp, js):
        tab = Tab(cdp, js)
        tab.start()
        tab.summary("US$20.00")
        tab.move("25", "withdrawal", "2026-01-06")
        tab.text("insufficient cash")
        tab.button("Cancel")
        js("""{
          const original=Storage.prototype.setItem;
          Storage.prototype.setItem=function(key,value){
            if(key==='riskengine.cash.pending.v1') throw new DOMException('Unavailable', 'QuotaExceededError');
            return original.call(this,key,value);
          };
        }""")
        tab.move("0.125")
        tab.text("No movement was sent")
        assert js("cashPosts.length") == 1
        assert tab.frozen() is None


def test_prior_uncertainty_and_exact_replay(cash_db, monkeypatch, tmp_path):
    with ExitStack() as chrome:
        with serving(monkeypatch) as port:
            cdp, js = chrome.enter_context(browser(tmp_path, port))
            tab = Tab(cdp, js)
            tab.start()
            tab.summary("US$0.00")
            js("window.dropBeforeCash = true")
            tab.move("000100.2500")
            tab.text("may have been recorded")
            original = tab.frozen()
            original_attempt, = js("cashPosts")
            assert original["amount"] == "000100.2500" and original["uncertainty"] == "prior"
        maintenance.migrate_database(cash_db.parent, to_version=3)
        with serving(monkeypatch, port=port):
            tab.start()
            check_absence_and_exact_replay(cash_db, tab, js, original, original_attempt)


def check_absence_and_exact_replay(cash_db, tab, js, original, original_attempt):
    tab.text("Saved movement")
    assert tab.frozen() == original
    tab.select(2)
    tab.summary("€0.00")
    js("window.incompleteCashStatus = true")
    tab.button("Check movement status")
    tab.text("may have been recorded")
    assert tab.frozen() == original
    js("window.incompleteCashStatus = false")
    tab.button("Check movement status")
    tab.text("No receipt is visible")
    with application_database_ownership(cash_db, writer=True):
        tab.button("Replay exact movement")
        tab.button("Confirm exact replay")
        tab.text("Another database write is in progress")
    assert tab.frozen() == original
    tab.button("Check movement status")
    tab.button("Replay exact movement")
    tab.button("Confirm exact replay")
    tab.text("Deposit recorded.")
    assert tab.frozen() is None
    attempts = js("cashPosts")
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert attempts[0] == original_attempt | {"context": attempts[0]["context"]}
    assert attempts[0]["context"] != original_attempt["context"]
    assert attempts[0]["operation_id"] == original["operation_id"]
    assert attempts[0]["amount"] == original["amount"]
    tab.summary("€0.00")
    tab.select(1)
    tab.summary("US$100.25")
    with closing(get_connection(cash_db, read_only=True)) as db:
        assert db.execute("SELECT count(*) FROM cash_flows").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM operation_receipts").fetchone() == (1,)


def test_lost_receipt_restart_and_restore_fencing(cash_db, monkeypatch, tmp_path):
    initial = maintenance.create_backup(cash_db.parent)
    with ExitStack() as chrome:
        with serving(monkeypatch) as port:
            cdp, js = chrome.enter_context(browser(tmp_path, port))
            tab = Tab(cdp, js)
            tab.start()
            tab.summary("US$0.00")
            js("window.holdCashAcknowledgement = true")
            tab.move("1.25")
            tab.wait("!!window.releaseCash")
            original = tab.frozen()
            cdp("Page.reload")
            tab.text("Saved movement")
        with closing(get_connection(cash_db, read_only=True)) as db:
            assert db.execute("SELECT count(*) FROM cash_flows").fetchone() == (1,)
            assert db.execute("SELECT count(*) FROM operation_receipts").fetchone() == (1,)
        maintenance.migrate_database(cash_db.parent, to_version=3)
        with serving(monkeypatch, port=port):
            tab.start(renew=False)
            tab.text("Local session unavailable")
            assert tab.frozen() == original
            tab.start()
            tab.text("Saved movement")
            tab.summary("US$1.25")
            tab.button("Check movement status")
            tab.text("Deposit recorded.")
            tab.summary("US$1.25")
            assert tab.frozen() is None
            with closing(get_connection(cash_db, read_only=True)) as db:
                assert db.execute("SELECT count(*) FROM cash_flows").fetchone() == (1,)
                assert db.execute("SELECT count(*) FROM operation_receipts").fetchone() == (1,)
            js("window.loseCashAcknowledgement = true")
            tab.move("2.50")
            tab.text("may have been recorded")
            restored_record = tab.frozen()
        maintenance.restore_backup(initial, cash_db.parent, upgrade_to_v3=True)
        with serving(monkeypatch, port=port):
            tab.start()
            tab.text("Saved movement")
            tab.summary("US$0.00")
            assert tab.frozen()["operation_id"] == restored_record["operation_id"]
            tab.button("Check movement status")
            tab.text("belongs to an earlier database")
            assert not js("[...document.querySelectorAll('button')].some(b=>b.textContent==='Replay exact movement')")
            tab.button("Review acknowledgement")
            tab.button("Acknowledge unresolved outcome")
            tab.text("earlier outcome remains unconfirmed")
            assert tab.frozen() is None
            tab.summary("US$0.00")
            js("window.dropBeforeCash = true")
            tab.move("5")
            tab.text("may have been recorded")
            displaced = tab.frozen()
        replacement = lifecycle.adopt_database(cash_db, tmp_path / "replacement", schema=3)
        monkeypatch.setenv("RISKENGINE_DB", str(replacement))
        monkeypatch.setenv("RISKENGINE_WRITE_DATA_ROOT", str(replacement.parent))
        with serving(monkeypatch, port=port):
            tab.start()
            tab.text("Saved movement")
            tab.summary("US$0.00")
            assert tab.frozen() == displaced
            tab.button("Check movement status")
            tab.text("belongs to an earlier database")
            assert tab.frozen() == displaced
            assert js("cashPosts.length") == 0


@pytest.mark.parametrize("cash_db,message", [
    (1, "Offline migration instructions"), ("read-only", "open in read-only mode"),
    ("v3-read-only", "open in read-only mode"),
], indirect=["cash_db"])
def test_read_only_summary_and_guidance(cash_db, monkeypatch, tmp_path, message):
    with serving(monkeypatch) as port, browser(tmp_path, port) as (cdp, js):
        tab = Tab(cdp, js)
        tab.start()
        tab.summary("US$0.00")
        tab.text(message)
        assert js("[...document.querySelectorAll('button')].find(b=>b.textContent==='Record cash movement').disabled")


@pytest.mark.parametrize("cash_db", [2, 3], indirect=True)
def test_cross_tab_cash_commit_invalidates_preview_and_late_markdown(cash_db, monkeypatch, tmp_path):
    with closing(get_connection(cash_db)) as db, db:
        db.execute("""INSERT INTO cash_flows VALUES
           (1,1,'2026-01-05','DEPOSIT',100,'USD','fixture'),
           (2,1,'2026-01-08','DEPOSIT',50,'USD','fixture')""")
    with serving(monkeypatch) as port, browser(tmp_path, port) as (cdp, js):
        report = Tab(cdp, js)
        report.start("reports")
        report.button("Apply")
        report.wait("[...document.querySelectorAll('.report-actions button')].some(b=>b.textContent==='Download preview JSON'&&!b.disabled)")
        report.set_input('form[aria-label="Report controls"] input[type=date]', "2026-01-06")
        js("window.holdCompletedMarkdown = true")
        report.button("Generate fresh Markdown")
        report.wait("!!window.releaseCompletedMarkdown")
        js("window.holdCashReport = true")
        target = cdp("Target.createTarget", {"url": "about:blank"})["targetId"]
        second_session = cdp("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]
        entry = Tab(lambda method, params=None: cdp(method, params, target_session=second_session),
                    lambda expression: js(expression, target_session=second_session))
        entry.start(renew=False)
        entry.summary("US$150.00")
        entry.move("1.25")
        entry.summary("US$151.25")
        report.wait("window.completedMarkdownSignal.aborted")
        report.wait("!!window.releaseCashReport")
        assert js("[...document.querySelectorAll('.report-actions button')].every(b=>b.disabled)")
        js("window.releaseCompletedMarkdown()")
        assert js("window.downloadCount") == 0
        assert js("document.querySelector('form[aria-label=\"Report controls\"] input[type=date]').value") == "2026-01-06"
        assert js("!calls.some(([url]) => url.includes('/1/report?start_date=2026-01-06'))")
        js("window.holdCashReport = false; window.releaseCashReport()")
        report.wait("[...document.querySelectorAll('.report-actions button')].some(b=>b.textContent==='Download preview JSON'&&!b.disabled)")


@pytest.mark.parametrize("cash_db", [2, 3], indirect=True)
def test_cross_tab_cash_refresh_preserves_analysis_controls(cash_db, monkeypatch, tmp_path):
    with serving(monkeypatch) as port, browser(tmp_path, port) as (cdp, js):
        analysis = Tab(cdp, js)
        analysis.start("performance")
        analysis.wait("!!document.querySelector('form[aria-label=\"Performance date range\"]')")
        target = cdp("Target.createTarget", {"url": "about:blank"})["targetId"]
        session = cdp("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]
        entry = Tab(lambda method, params=None: cdp(method, params, target_session=session),
                    lambda expression: js(expression, target_session=session))
        entry.start(renew=False)
        entry.summary("US$0.00")

        for index, (route, label, endpoint, query_key) in enumerate([
            ("performance", "Performance date range", "performance", "start_date"),
            ("risk-analytics", "Risk analysis controls", "risk", "start_date"),
            ("portfolio-allocation", "Allocation valuation date", "allocation", "as_of_date"),
        ]):
            if index:
                js(f"document.querySelector('.page-nav a[href=\"/{route}\"]').click()")
            form = f'form[aria-label="{label}"]'
            date_input = form + ' input[type=date]'
            analysis.wait(f"!!document.querySelector({json.dumps(date_input)})")
            applied = json.dumps(f"/api/portfolios/1/{endpoint}?{query_key}=2026-01-08")
            draft = json.dumps(f"/api/portfolios/1/{endpoint}?{query_key}=2026-01-09")
            count = f"calls.filter(([url]) => url.startsWith({applied})).length"
            analysis.set_input(date_input, "2026-01-08")
            js(f"document.querySelector({json.dumps(form)}).requestSubmit()")
            analysis.wait(f"{count} > 0")
            analysis.set_input(date_input, "2026-01-09")
            prior = js(count)
            entry.move("1.25")
            entry.summary(("US$1.25", "US$2.50", "US$3.75")[index])
            analysis.wait(f"{count} > {prior}")
            assert js(f"document.querySelector({json.dumps(date_input)}).value") == "2026-01-09"
            assert js(f"!calls.some(([url]) => url.startsWith({draft}))")
