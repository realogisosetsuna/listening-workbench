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


def hall_checks(page, role):
    cards = page.locator("#task-grid .task-card")
    projects = page.locator("#task-grid [data-project]")
    total = cards.count()
    dialects = {"tianjin": "tianjin", "shanghai": "shanghai", "southwest": "chuanyu"}

    def select(region):
        page.locator(f'.region-tabs [data-region="{region}"]').click()
        expect(page.locator(f'.region-tabs [data-region="{region}"]')).to_have_class("active")

    for region, slug in dialects.items():
        select(region)
        expect(cards).to_have_count(2 if role == "developer" and region == "tianjin" else 1)
        expect(projects).to_have_count(1)
        expect(projects).to_have_attribute("data-project", f"dialect-{slug}")
    select("projects")
    expect(page.locator('[data-project="single"]')).to_be_visible()
    for slug in dialects.values():
        expect(page.locator(f'[data-project="dialect-{slug}"]')).to_have_count(0)
    select("emotion")
    expect(cards).to_have_count(2)
    expect(projects).to_have_count(0)
    select("")
    expect(cards).to_have_count(total)
    for slug in dialects.values():
        expect(page.locator(f'[data-project="dialect-{slug}"]')).to_have_count(1)
    page.fill("#task-search", "上海话")
    expect(page.locator('[data-project="dialect-shanghai"]')).to_be_visible()
    expect(page.locator('[data-project="dialect-tianjin"]')).to_have_count(0)
    page.fill("#task-search", "")


def dialect_checks(page, base):
    """Use visible controls in a synthetic session, including reload and a skipped clip."""
    page.goto(f"{base}/?test=dialect#study=dialect")
    expect(page.locator(".study-choice")).to_have_count(3)
    page.locator(".study-choice").filter(has_text="上海话").click()
    go = page.locator("#study-start")
    page.check("[value=non_native_excluded]")
    expect(go).to_be_disabled()
    expect(page.locator(".study-tip")).to_be_visible()
    page.check("[value=native_daily_speaker]")
    expect(go).to_be_disabled()
    page.check("[name=headphones_confirmed]")
    unavailable = "**/api/projects/dialect-shanghai/items/1"
    page.route(unavailable, lambda route: route.fulfill(status=400, json={"message": "模拟加载失败"}))
    go.click()
    expect(page.locator("#project-welcome .error-text")).to_have_text("模拟加载失败")
    page.unroute(unavailable)
    go.click()

    def answer(key, value):
        return page.locator(f'[name=answer-{key}][value="{value}"]')

    def play(i, count):
        page.locator(".study-transport button").nth(i).click()
        expect(page.locator("#project-heard")).to_have_text(f"已听 {i + 1} / {count}")

    def fits():
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")

    submit = page.locator("#project-next")
    players = page.locator("#project-tracks audio")
    expect(players).to_have_count(2)
    expect(players.first).to_have_attribute("src", re.compile("^blob:"))
    expect(page.locator(".study-transport button").last).to_be_disabled()
    # Seeking to the last part cannot satisfy the played-range check.
    players.first.evaluate("""async p => {
      if (!p.readyState) await new Promise(resolve => p.onloadedmetadata = resolve);
      p.currentTime = p.duration / 2;
      await p.play();
    }""")
    expect(page.locator(".project-track").first).to_contain_text("有跳过")
    expect(submit).to_be_disabled()
    # A hidden tab pauses even if the media is still playing.
    players.first.evaluate("""async p => {
      await p.play();
      Object.defineProperty(document, "hidden", {configurable:true, value:true});
      document.dispatchEvent(new Event("visibilitychange"));
    }""")
    expect(players.first).to_have_js_property("paused", True)
    expect(submit).to_be_disabled()
    page.evaluate("""() => {
      delete document.hidden;
      document.dispatchEvent(new Event("visibilitychange"));
    }""")
    play(0, 2)
    expect(answer("naturalness", 3)).to_be_disabled()
    play(1, 2)
    submit.click()
    expect(page.locator("#project-error")).to_contain_text("请完成")
    answer("naturalness", 3).check()
    tag = answer("defect_tags", "audio_artifact")
    tag.check()
    answer("naturalness", 4).check()
    expect(tag).to_be_hidden()
    answer("word_accuracy", "C_minor_error").check()
    expect(tag).not_to_be_checked()
    answer("word_accuracy", "B_dialect_equiv").check()
    expect(tag).to_be_hidden()
    page.click("#project-save")
    expect(page.locator("#project-status")).to_contain_text("同步")
    page.reload()
    expect(answer("word_accuracy", "B_dialect_equiv")).to_be_checked()
    url = base + "/api/projects/dialect-shanghai/items/1"
    before = page.request.get(url).json()["listen_ms"]
    page.locator(".study-transport button").first.click()
    expect(page.locator(".study-transport progress").first).to_have_attribute(
        "value", re.compile(r"^0\.[1-9]")
    )
    players.first.evaluate("p => p.pause()")
    expect(page.locator("#project-status")).to_contain_text("草稿已保存")
    page.reload()
    expect(answer("word_accuracy", "B_dialect_equiv")).to_be_checked()
    assert page.request.get(url).json()["listen_ms"] > before
    expect(answer("naturalness", 4)).to_be_checked()
    answer("dialect_authenticity", 5).check()
    answer("speaker_similarity", 3).check()
    tag.check()
    tag.uncheck()
    page.click("#project-save")
    expect(page.locator("#project-status")).to_contain_text("同步")
    page.reload()
    expect(answer("speaker_similarity", 3)).to_be_checked()
    expect(tag).not_to_be_checked()
    answer("real_vs_ai_guess", "unsure").check()
    fits()
    submit.click()
    expect(page.locator("#project-current")).to_have_text("第 2 / 3 题")
    page.reload()
    expect(page.locator("#project-current")).to_have_text("第 2 / 3 题")
    for number, width in [(2, 1024), (3, 320)]:
        page.set_viewport_size({"width": width, "height": 780})
        expect(page.locator("#project-current")).to_have_text(f"第 {number} / 3 题")
        expect(page.locator("#project-jump")).to_be_hidden()
        expect(page.locator("#project-tracks audio")).to_have_count(2)
        expect(page.locator("#project-tracks > :nth-child(2)")).to_have_id("project-target")
        expect(page.locator("#project-fields fieldset:visible")).to_have_count(5)
        expect(page.locator("[data-field=turing_guess],[data-field=error_comparison]")).to_have_count(0)
        expect(submit).to_be_disabled()
        play(0, 2)
        expect(submit).to_be_disabled()
        play(1, 2)
        answer("dialect_authenticity", 5).check()
        answer("naturalness", 4).check()
        answer("speaker_similarity", 5).check()
        answer("word_accuracy", "A_exact" if number == 2 else "D_major_error").check()
        if number == 3:
            answer("defect_tags", "word_misread_or_skip").check()
        answer("real_vs_ai_guess", "human" if number == 2 else "ai").check()
        fits()
        submit.click()
    expect(page.locator("#project-intro")).to_contain_text("已完成全部")
    expect(page.locator("#project-save")).to_be_hidden()
    items = [page.request.get(base + f"/api/projects/dialect-shanghai/items/{n}").json() for n in (1, 2, 3)]
    assert all(0 < i["listen_ms"] <= i["elapsed_ms"] and i["done"] for i in items)
    assert not items[0]["locked"].get("defect_tags")
    assert [i["locked"]["real_vs_ai_guess"] for i in items] == ["unsure", "human", "ai"]
    assert items[2]["locked"]["defect_tags"] == ["word_misread_or_skip"]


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

        hall_checks(page, role)

    login("developer")
    page.click("#logout")
    expect(page.locator("#login-button")).to_be_visible()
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

    # Keep a queued callback from the first real channel for a post-switch replay.
    # open_project calls page.goto with a different query string. Capture
    # only channels created in the resulting custom document.
    page.add_init_script("""if (window === top && location.search === '?test=custom') {
      const Channel = window.MessageChannel;
      window.MessageChannel = class extends Channel {
        constructor() { super(); window.firstPort ??= this.port1; }
      };
    }""")
    open_project("custom")
    frame = page.frame_locator("#project-fields iframe")
    button = frame.get_by_role("button", name="几步远")
    expect(button).to_be_disabled()
    # Block the reserved test origin at the browser boundary even if the frame loses its CSP.
    requests = []
    page.route("https://probe.invalid/**", lambda route: requests.append(route.request.url) or route.abort())
    assert button.evaluate("""async () => {
      for (const read of [() => parent.document, () => parent.document.cookie, () => document.cookie]) {
        try { read(); return false; } catch (e) { if (e.name !== 'SecurityError') return false; }
      }
      const image = new Image();
      const blocked = new Promise(resolve => { image.onerror = () => resolve(true); image.onload = () => resolve(false); });
      image.src = 'https://probe.invalid/pixel';
      if (!await blocked) return false;
      try { await fetch("https://probe.invalid/check", {mode: "no-cors"}); return false; }
      catch (e) { return e.name === 'TypeError'; }
    }""")
    assert not requests
    play_all(page, 1)
    button.click()
    items = base + "/api/projects/custom/items/"
    other = page.request.get(items + "2").json()["tracks"][0]["id"]
    assert page.request.get(items + "1/audio/" + other).status == 404
    # Use the iframe's own resize message as a barrier on its MessagePort.
    # Window messages have a separate queue so wait for their marker too.
    page.evaluate("""() => window.addEventListener('message', e => {
      if (e.data === 'probe-end') window.probeEnded = true;
    })""")
    button.evaluate(
        """(_, other) => {
      for (const type of ['draft', 'submit']) {
        parent.postMessage({type, value: {distance: 5}}, '*');
      }
      parent.postMessage('probe-end', '*');
      workbench.saveDraft({distance: 1, unknown: true});
      workbench.submit({distance: 2, unknown: true});
      workbench.play(other);
      document.body.style.height = '377px';
    }""",
        other,
    )
    page.wait_for_function("window.probeEnded === true")
    expect(page.locator("#project-fields iframe")).to_have_css("height", "387px")
    expect(page.locator("#project-error")).to_be_hidden()
    expect(page.locator("#project-tracks audio")).to_have_js_property("paused", True)
    page.click("#project-save")
    expect(page.locator("#project-status")).to_contain_text("同步")
    saved = page.request.get(items + "1").json()
    assert not saved["done"] and saved["draft"] == {"distance": 3}
    button.evaluate("() => workbench.submit({distance: 3})")
    expect(page.locator("#project-status")).to_contain_text("点击下方按钮")
    assert not page.request.get(items + "1").json()["done"]
    page.evaluate("() => { window.late = firstPort.onmessage; }")
    page.click("#project-next")
    expect(page.locator("#project-current")).to_have_text("第 2 / 3 题")
    expect(button).to_be_disabled()
    play_all(page, 1)
    button.click()
    page.evaluate(
        """track => {
      window.late({data: {type:'play', value:track}});
      window.late({data: {type:'draft', value:{distance:5}}});
      window.late({data: {type:'submit', value:{distance:4}}});
    }""",
        other,
    )
    expect(page.locator("#project-tracks audio")).to_have_js_property("paused", True)
    page.click("#project-save")
    expect(page.locator("#project-status")).to_contain_text("同步")
    assert page.request.get(items + "1").json()["locked"]["distance"] == 3
    second = page.request.get(items + "2").json()
    assert second["draft"] == {"distance": 3} and not second["done"]
    # The host's default-src 'self' also restricts frame navigation. Abort at
    # the browser boundary even on regression. No request may reach the route.
    page.evaluate("""() => document.addEventListener('securitypolicyviolation', event => {
      if (event.effectiveDirective === 'frame-src') window.blockedFrame = true;
    })""")
    button.evaluate("() => { location.href = 'https://probe.invalid/navigate'; }")
    page.wait_for_function("window.blockedFrame === true")
    assert not requests

    dialect_checks(page, base)
    page.click("#logout")
    expect(page.locator("#login-button")).to_be_visible()
    login("listener")
    open_project("single")
    expect(page.locator("#project-save")).to_be_hidden()
    expect(page.locator("[data-field=transcript]")).to_have_count(0)
    open_project("custom")
    expect(page.locator("#project-current")).to_have_text("第 1 / 3 题")
    expect(page.locator("#project-fields iframe")).to_have_count(0)
    expect(page.locator("#project-save")).to_be_hidden()
    session = page.request.get(base + "/api/session").json()
    item = page.request.get(items + "1").json()
    denied = page.request.put(
        items + "1",
        headers={"X-Workbench-Session": session["client_session_token"]},
        data=dict(
            version=item["version"],
            revision=item["revision"],
            confirm=True,
            heard=[item["tracks"][0]["id"]],
            values={"distance": 4},
        ),
    )
    assert denied.status == 403 and denied.json()["error"] == "read_only"
    open_project("dialect-chuanyu")
    page.locator("#project-jump input").fill("3")
    page.locator("#project-jump button").click()
    expect(page.locator("#project-current")).to_have_text("第 3 / 3 题")
    expect(page.locator("#project-save")).to_be_hidden()
    expect(page.locator("#project-fields input")).to_have_count(0)
    assert not errors, errors
    print(
        "Browser passed · unified dialect study, six other projects, audio, drafts, locked steps, iframe and listener mode"
    )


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
