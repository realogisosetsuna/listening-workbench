"""Run in a clean browser against local synthetic samples. No production URLs or credentials."""

import os
import re
from pathlib import Path
import sys
import tempfile
from threading import Thread

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from run import setup_demo
from server import create_app


def play_all(page, count):
    players = page.locator("#project-tracks audio")
    expect(players).to_have_count(count)
    for i in range(count):
        player = players.nth(i)
        expect(player).to_have_attribute("src", re.compile("^blob:"))
        player.evaluate("el => el.play()")
        expect(page.locator("#project-heard")).to_have_text(f"已听 {i + 1} / {count}")


def checks(browser, base, codes):
    errors = []
    page = browser.new_page(viewport={"width": 1100, "height": 820})
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.set_default_timeout(8000)

    def open_project(name):
        page.goto(f"{base}/?test={name}#project={name}")
        expect(page.locator("#project-page")).to_be_visible()

    def login(role):
        page.goto(base)
        page.fill("#reviewer", "demo")
        page.fill("#passcode", codes[role])
        page.click("#login-button")
        expect(page.locator('[data-project="single"]')).to_be_visible()

    login("annotator")
    page.locator('[data-project="single"] button.primary').click()
    expect(page.locator("#project-next")).to_be_disabled()
    play_all(page, 1)
    page.check('input[name=answer-natural][value="4"]')
    page.check('input[name=answer-clean][value="无"]')
    page.fill("[data-field=transcript] textarea", "测试文本")
    page.click("#project-save")
    expect(page.locator("#project-status")).to_contain_text(re.compile("已保存|已与服务器同步"))
    page.reload()
    expect(page.locator("[data-field=transcript] textarea")).to_have_value("测试文本")
    page.click("#project-next")
    expect(page.locator("#project-current")).to_have_text("第 2 / 3 题")

    open_project("ab")
    play_all(page, 3)
    selected = page.locator("input[name=answer-pick]").first
    track = selected.input_value()
    selected.check()
    page.click("#project-next")
    expect(page.locator("#project-current")).to_have_text("第 2 / 3 题")
    saved = page.request.get(base + "/api/projects/ab/items/1").json()
    assert saved["locked"]["pick"] == track
    assert track == next(t["id"] for t in saved["tracks"] if t["role"] == "candidate")

    page.set_viewport_size({"width": 375, "height": 780})
    open_project("staged")
    expect(page.locator("[data-field=match]")).to_have_count(0)
    play_all(page, 1)
    page.locator("input[name=answer-mood]").first.check()
    page.locator("input[name=answer-level]").first.check()
    page.click("#project-next")
    expect(page.locator("[data-field=match]")).to_be_visible()
    expect(page.locator("input[name=answer-mood]")).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")

    open_project("panel")
    play_all(page, 4)
    sliders = page.locator("input[type=range]")
    expect(sliders).to_have_count(4)
    for i in range(4):
        sliders.nth(i).press("ArrowRight")
    for i in range(4):
        page.locator("[data-field=order] .project-options button:enabled").first.click()
    page.click("#project-next")
    expect(page.locator("#project-current")).to_have_text("第 2 / 3 题")

    open_project("segment")
    play_all(page, 1)
    page.locator("[name=answer-features]").first.check()
    page.locator("[name=answer-features]").nth(1).check()
    seconds = page.locator("[data-field=region] input[type=number]")
    seconds.first.fill("0.1")
    seconds.nth(1).fill("0.66")
    page.click("#project-next")
    expect(page.locator("#project-current")).to_have_text("第 2 / 3 题")
    item = page.request.get(base + "/api/projects/segment/items/1").json()
    assert item["locked"]["features"] == ["持续音", "人声"]
    assert item["locked"]["region"] == {"track": item["tracks"][0]["id"], "start": 0.1, "end": 0.66}

    open_project("custom")
    frame = page.frame_locator("#project-fields iframe")
    button = frame.get_by_role("button", name="几步远")
    expect(button).to_be_disabled()
    play_all(page, 1)
    button.click()
    assert button.evaluate("""() => {
      try { return !window.parent.document; } catch (e) { return e.name === 'SecurityError'; }
    }""")
    page.click("#project-next")
    expect(page.locator("#project-current")).to_have_text("第 2 / 3 题")
    assert page.request.get(base + "/api/projects/custom/items/1").json()["locked"]["distance"] == 3

    page.click("#logout")
    expect(page.locator("#login-button")).to_be_visible()
    login("listener")
    open_project("single")
    expect(page.locator("#project-save")).to_be_hidden()
    expect(page.locator("[data-field=transcript]")).to_have_count(0)
    assert not errors, errors
    print("Browser passed · six projects, audio, drafts, locked steps, iframe and listener mode")


def main():
    import logging

    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    with tempfile.TemporaryDirectory() as temp:
        codes = setup_demo(temp)
        app = create_app(temp, allowed_audio_roots=[temp])
        server = make_server("127.0.0.1", 0, app, threaded=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(executable_path=os.getenv("WORKBENCH_CHROMIUM"))
                try:
                    checks(browser, f"http://127.0.0.1:{server.server_port}", codes)
                finally:
                    browser.close()
        finally:
            server.shutdown()
            thread.join()
            server.server_close()


if __name__ == "__main__":
    main()
