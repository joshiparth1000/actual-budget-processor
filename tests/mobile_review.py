import os
import tempfile
from pathlib import Path

from playwright.sync_api import sync_playwright

from budget.web import create


def run(engine):
    with tempfile.TemporaryDirectory() as d, sync_playwright() as p:
        from test_processor import build

        from budget.access import issue

        s = build(Path(d))
        s.store.run("insert into statement_alias values('example','p')")
        s.store.run(
            "insert into statement_alias_label values('example','a','Sample shop')"
        )
        import socket
        import threading
        import time

        import uvicorn

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        origin = "http://127.0.0.1:" + str(sock.getsockname()[1])
        s.api.env = dict(s.api.env, PUBLIC_URL=origin)
        app = create(s)
        server = uvicorn.Server(
            uvicorn.Config(app, access_log=False, log_level="error")
        )
        threading.Thread(
            target=server.run, kwargs={"sockets": [sock]}, daemon=True
        ).start()
        deadline = time.monotonic() + 10
        while not server.started:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        browser = getattr(p, engine).launch(
            executable_path=os.getenv("CHROME_PATH")
            if engine == "chromium"
            else os.getenv("WEBKIT_PATH"),
            headless=True,
        )
        ctx = browser.new_context(
            viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True
        )
        page = ctx.new_page()
        page.set_default_timeout(3500)
        errors = []
        page.on("pageerror", errors.append)

        def widths():
            for w in (320, 375, 768, 1280, 390):
                page.set_viewport_size({"width": w, "height": 844})
                assert page.evaluate(
                    "document.documentElement.scrollWidth<=window.innerWidth"
                ), (w, page.title())

        for manual in (True, False):
            s.store.run("update access set created=0")
            page.goto(
                origin
                + ("/access#" if manual else "/review#")
                + issue(s.store, "upload")
            )
            page.select_option("select[name=account]", "a")
            assert page.url == origin + "/review"
            if manual:
                page.click("#aliases summary")
                page.once("dialog", lambda d: d.accept())
                page.click("button[name=forget]")
                page.wait_for_selector("#aliases", state="detached")
                assert not s.store.run("select * from statement_alias")
            data = (
                b"Day,Vendor,Value\n2025-02-01,Example,10.00\n"
                if manual
                else b"Transaction Date,Posted Date,Card No.,Description,Category,Debit,Credit\n2025-02-01,2025-02-02,0000,Example,Other,12.34,\n2025-02-02,2025-02-03,0000,Payment,Other,,40.00\n"
            )
            page.set_input_files(
                "[name=files]", dict(name="test.csv", mimeType="text/csv", buffer=data)
            )
            page.click("button.primary")
            if manual:
                page.wait_for_selector("#columns-0")
                assert page.input_value("select[name=account]") == "a"
                widths()
                for i, k in enumerate(["date", "description", "amount"]):
                    page.select_option("[name=csv0_" + k + "]", str(i))
                page.check("[name=csv0_reverse]")
                page.click("button.primary")
            page.get_by_text("No changes made to Actual.", exact=False).wait_for()
            result = page.inner_text("#content")
            assert (
                "-$10.00" in result
                if manual
                else "-$12.34" in result and "40.00" in result
            )
            widths()
            assert page.is_disabled("footer button")
            assert page.locator("table.compare tbody tr").count() == 3
            page.fill("#find-row", "unavailable")
            assert page.is_visible("#no-rows")
            page.fill("#find-row", "Example")
            assert page.locator("tr.choice:visible").count() == 1
            page.fill("#find-row", "")
            page.select_option("#row-filter", "missing")
            assert page.locator("tr.choice:visible").count() > 0
            widths()
            toggle = page.locator(".choice select").first
            assert page.inner_text("#projected-net") == "$0.00"
            toggle.select_option("add")
            assert page.inner_text("#projected-net") == (
                "$10.00" if manual else "-$40.00"
            )
            assert page.inner_text("#projected-gap") == (
                "Balanced" if manual else "$12.34 lower"
            )
            toggle.select_option("keep")
            assert page.inner_text("#projected-net") == "$0.00"
            if manual:
                toggle.select_option("add")
            assert page.inner_text("#selected-count") == "1 selected"
            page.fill("#find-row", "nomatch")
            assert page.inner_text("#selected-count") == "0 visible · 1 hidden"
            page.once("dialog", lambda dialog: dialog.dismiss())
            page.click("footer button")
            page.fill("#find-row", "")
            page.click("footer button")
            page.get_by_text("Decisions saved", exact=False).wait_for()
            assert page.locator(".choice select").count() == (0 if manual else 1)
            assert page.inner_text("#projected-net") == (
                "$10.00" if manual else "$0.00"
            )
            if manual:
                assert "awaiting verification" in page.inner_text("#projection-note")
            widths()
        s.store.run("update access set created=0")
        page.goto(origin + "/review#" + issue(s.store, "upload"))
        page.get_by_text("Resume review", exact=False).first.click()
        page.wait_for_selector(".choice select")
        assert page.locator(".choice select").count() == 1
        assert len(s.api.sent) == 0 and not s.api.writes
        s.store.run("update access set created=0")
        s.api.existing = [
            dict(
                id="one",
                account="a",
                date="2025-04-01",
                imported_payee="Sample",
                amount=-1000,
            ),
            dict(
                id="two",
                account="a",
                date="2025-04-02",
                imported_payee="Next purchase",
                amount=-2200,
            ),
        ]
        page.goto(origin + "/review#" + issue(s.store, "upload"))
        page.select_option("select[name=account]", "a")
        page.set_input_files(
            "[name=files]",
            dict(
                name="sample.csv",
                mimeType="text/csv",
                buffer=b"Transaction Date,Posted Date,Description,Amount\n2025-04-01,2025-04-03,Sample,-12\n",
            ),
        )
        page.click("button.primary")
        assert page.inner_text("#projected-net") == "$34.00"
        assert page.inner_text("#projected-gap") == "$22.00 higher"
        assert page.inner_text("#adjusted-gap") == "Balanced"
        page.locator(".choice select").first.select_option("keep")
        assert page.inner_text("#adjusted-gap") == "$2.00 lower"
        page.get_by_text("Possible cutoff charges", exact=False).click()
        assert page.get_by_text("Next purchase", exact=False).first.is_visible()
        widths()
        print("Mobile automatic and manual CSV, inline save and resume passed")
        assert not errors
        browser.close()
        server.should_exit = True


if __name__ == "__main__":
    for engine in ("chromium", "webkit"):
        run(engine)
