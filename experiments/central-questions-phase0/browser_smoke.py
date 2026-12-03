"""Optional offline Playwright test. Install Playwright and Chromium separately."""
import argparse
from pathlib import Path

from playwright.sync_api import sync_playwright


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chromium", help="Existing Chromium executable; defaults to Playwright's")
    args = parser.parse_args()
    with sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=args.chromium)
        context = browser.new_context()
        context.set_offline(True)
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(Path(__file__).with_name("index.html").resolve().as_uri())
        draft = page.get_by_label("Your draft (not an answer)")
        draft.fill("A: show the queue")
        page.get_by_role("button", name="Next set").press("Enter")
        assert draft.input_value() == ""
        draft.fill("B: use the docs")
        page.get_by_role("button", name="Tools").press("Enter")
        assert draft.input_value() == "A: show the queue"
        page.reload()
        assert draft.input_value() == "A: show the queue"
        page.get_by_role("button", name="Refresh fixture status").click()
        assert draft.input_value() == "A: show the queue"
        page.get_by_role("button", name="Change decision scope").click()
        assert draft.input_value() == ""
        page.reload()
        assert draft.input_value() == ""
        page.get_by_role("button", name="Docs").press("Enter")
        assert draft.input_value() == "B: use the docs"
        assert not errors, errors
        print(f"PASS Chromium {browser.version}: local page, offline, switch/reload/scope isolation")
        browser.close()


if __name__ == "__main__":
    main()
