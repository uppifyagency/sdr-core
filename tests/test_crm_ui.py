"""Run with Playwright installed and `python -m playwright install chromium`."""

import json
import re
import threading

import pytest
from drive import Crm

from sdr_core.core.store import Store
from sdr_core.http import make_server

pw = pytest.importorskip("playwright.sync_api")


@pytest.fixture
def workspace(tmp_path):
    store = Store(tmp_path)
    with make_server(store) as server, pw.sync_playwright() as playwright:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            with playwright.chromium.launch() as browser:
                context = browser.new_context()
                yield context, f"http://127.0.0.1:{server.server_port}/", store
        finally:
            server.shutdown()
            thread.join()


def save(page, expected=200):
    with page.expect_response("**/api/commands") as response:
        page.get_by_role("button", name=re.compile("^Save")).click()
    assert response.value.status == expected


def test_create_edit_reload_and_stale_tab(workspace):
    context, url, store = workspace
    first = context.new_page()
    first.goto(url)
    first.get_by_role("button", name="New prospect").click()
    first.get_by_label("Company name").fill("Juniper Lab")
    first.get_by_label("Email").fill("team@juniper.example")
    first.get_by_label("Segment").fill("labs")
    first.get_by_role("button", name="Add contact").click()
    first.get_by_label("Email").last.fill("ops@juniper.example")
    save(first)
    first.get_by_role("button", name="Juniper Lab").click()
    stale = context.new_page()
    stale.goto(url)
    stale.get_by_role("button", name="Juniper Lab").click()
    stale.get_by_label("Company name").fill("Stale draft")
    first.get_by_label("Company name").fill("Juniper <West>")
    save(first)
    first.reload()
    first.get_by_role("button", name="Juniper <West>").click()
    pw.expect(first.get_by_label("Segment")).to_have_value("labs")
    pw.expect(first.get_by_label("Email").last).to_have_value("ops@juniper.example")

    save(stale, 409)
    pw.expect(stale.get_by_role("alert")).to_contain_text(re.compile("conflict", re.I))
    pw.expect(stale.get_by_label("Company name")).to_have_value("Stale draft")
    snapshot = store.read()
    assert snapshot.revision == 2
    (prospect,) = snapshot.crm.prospects.values()
    assert prospect.name == "Juniper <West>"
    stale.reload()
    pw.expect(stale.get_by_label("Company name")).to_have_value("Stale draft")
    save(stale, 409)
    stale.once("dialog", lambda dialog: dialog.accept())
    stale.get_by_role("button", name="Reload latest").click()
    stale.get_by_role("button", name="Juniper <West>").click()
    pw.expect(stale.get_by_label("Company name")).to_have_value("Juniper <West>")


def test_import_filter_export(workspace):
    context, url, store = workspace
    page = context.new_page()
    page.goto(url)
    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_file_chooser() as picker:
        page.get_by_role("button", name="Import JSON").click()
    contact = {"email": "hi@quartz.example", "role": "Ops\nManager"}
    picker.value.set_files(
        {
            "name": "sample.json",
            "mimeType": "application/json",
            "buffer": json.dumps([{"name": "Quartz", "contacts": [contact]}]).encode(),
        }
    )
    company = page.get_by_role("button", name="Quartz")
    pw.expect(company).to_be_visible()
    page.get_by_label("Filter by stage").select_option("replied")
    pw.expect(company).to_have_count(0)
    page.get_by_label("Filter by stage").select_option("")
    page.get_by_label("Search prospects").fill("quartz.example")
    pw.expect(company).to_be_visible()
    with page.expect_download() as downloaded:
        page.get_by_role("button", name="Export JSON").click()
    assert "hi@quartz.example" in downloaded.value.path().read_text()
    assert store.read().revision == 1
    company.click()
    page.get_by_label("Country").fill("IT")
    save(page)
    (prospect,) = store.read().crm.prospects.values()
    assert prospect.country == "IT"
    assert prospect.contacts[0].role == contact["role"]


def test_editor_rejects_suppressed_add_and_edit_without_losing_draft(workspace):
    context, url, store = workspace
    crm = Crm()
    crm.prospect("team@studio.example", name="Field Lab")
    crm.ingest("stop", "Unsubscribe", sender="lee@studio.example")
    for revision, entry in enumerate(crm.ledger.values()):
        store.execute(revision, entry.command)
    before = store.read()
    for create in (True, False):
        page = context.new_page()
        page.goto(url)
        page.get_by_role("button", name="New prospect" if create else "Field Lab").click()
        page.get_by_label("Company name").fill("Field Lab West")
        page.get_by_label("Email").fill("LEE+new@studio.example")
        save(page, 400)
        pw.expect(page.get_by_role("alert")).to_contain_text("suppressed")
        pw.expect(page.get_by_label("Company name")).to_have_value("Field Lab West")
        assert store.read() == before
        page.close()
