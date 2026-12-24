"""Run with FARMER_OFFLINE=1 python3 scripts/check_layout.py (Playwright + Chromium)."""
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from farmer.web.server import create_server


# Touch targets, overflow and text contrast. Shared with check_arena_layout.py.
AUDIT_JS = """() => {
  const failures = [];
  const touch = innerWidth > 1080 ? 34 : 44;  // A mouse needs less room than a finger.
  for (const node of document.querySelectorAll("button, input, select, a.btn, .workspace, .right, .bar, .top, dialog")) {
    const rect = node.getBoundingClientRect();
    if (!rect.width || !rect.height) continue;
    if (node.matches("button, input, select, a.btn") && (rect.width < touch - 0.5 || rect.height < touch - 0.5))
      failures.push([node.outerHTML.slice(0,80), rect.width, rect.height]);
    if (!node.closest(".tablewrap") && (rect.right > innerWidth+1 || rect.left < -1))
      failures.push(["overflow", node.className, rect.left, rect.right]);
  }
  // WCAG relative luminance after alpha composition across ancestor surfaces.
  const rgba = color => color.match(/[0-9.]+/g).map(Number);
  const blend = (bg, fg) => bg.map((v,i) => v+(fg[i]-v)*(fg[3] ?? 1));
  const luminance = rgb => rgb.reduce((total, c, i) => {
    const v = c/255;
    return total + [0.2126,0.7152,0.0722][i]*(v<=.04045 ? v/12.92 : ((v+.055)/1.055)**2.4);
  },0);
  for (const el of document.querySelectorAll("body *")) {
    if (!el.getClientRects().length || el.disabled || el.closest("svg")) continue;
    if (!el.matches("input,select") && !Array.from(el.childNodes).some(n => n.nodeType === 3 && n.textContent.trim())) continue;
    const layers = [];
    for(let parent=el;parent;parent=parent.parentElement) layers.unshift(rgba(getComputedStyle(parent).backgroundColor));
    const bg = layers.reduce(blend,[255,255,255]);
    const fg = blend(bg,rgba(getComputedStyle(el).color));
    const lo = Math.min(luminance(bg),luminance(fg));
    const hi = Math.max(luminance(bg),luminance(fg));
    if ((hi+.05)/(lo+.05) < 4.5) failures.push(["contrast",el.tagName,el.className,(hi+.05)/(lo+.05)]);
  }
  if (document.documentElement.scrollWidth > document.documentElement.clientWidth) failures.push("page overflow");
  for (const el of document.querySelectorAll("button, .btn, .chip, .badge, h1, h2, h3")) {
    if (el.clientWidth && el.scrollWidth > el.clientWidth + 1 && getComputedStyle(el).overflowX === "visible") failures.push(["text spills out", el.outerHTML.slice(0, 120)]);
  }
  return failures;
}"""



def go(page, view):
    """Open a view the way a person does: its menu entry first, then its tab."""
    group = {"journal": "farmer", "lab": "study", "arena": "study", "backtest": "study"}.get(view, view)
    page.locator(f'[data-group="{group}"]:visible').click()
    if group != view:
        page.click(f'#subnav [data-view="{view}"]')
    page.wait_for_selector(f"#view-{view}:visible")


def accessibility(page):
    """axe-core findings, when the optional dev package is installed (scripts/requirements-dev.txt)."""
    try:
        from axe_playwright_python.sync_playwright import Axe
    except ImportError:
        return []
    found = Axe().run(page).response["violations"]
    return [(v["id"], v["nodes"][0]["html"][:120]) for v in found if v["impact"] in ("serious", "critical")]


def check_page(browser, base, width, height, output):
    page = browser.new_page(viewport={"width": width, "height": height}, service_workers="block")
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)

    def intercept(route):
        if urlsplit(route.request.url).netloc != urlsplit(base).netloc:
            errors.append("External request")
            route.abort()
        else:
            route.continue_()

    page.route("**/*", intercept)
    page.set_default_timeout(5000)
    page.goto(base)
    # Home names one next step and offers the filtered coins with a one-click paper start.
    page.wait_for_selector("#homeRoot .next h1")
    assert page.locator("#homeRoot .next h1").count() == 1
    assert page.locator('#homeRoot [data-act="start"]').count() >= 1
    mobile = width < 640

    def layout():
        issues = page.evaluate(AUDIT_JS) + accessibility(page)
        assert not issues, issues
        assert not errors, errors

    if output:
        page.screenshot(path=output / f"home-{width}.png")
    layout()
    assert page.inner_text("#modeChip") == "PAPER" and "contoh" in page.inner_text("#modeMessage")
    go(page, "radar")
    page.wait_for_selector(".quick-farm-btn")
    assert not page.evaluate("[...document.querySelectorAll('#radarRoot .tablewrap')].some(t => innerWidth < 720 && t.scrollWidth > t.clientWidth + 1)")
    if mobile:
        page.locator(".pool-select").first.click()
    assert page.locator("#radarRoot tbody tr").count() >= 1
    assert page.locator("#dDryRun").is_disabled() and page.locator("#dDryRun").is_checked()
    assert page.locator(".refusal").is_visible()
    if output:
        page.screenshot(path=output / f"radar-{width}.png")
    layout()
    if mobile:
        page.go_back()  # The phone's back gesture returns to the list.
        page.wait_for_selector("#detailPane", state="hidden")
        return_to_list = page.locator(".quick-farm-btn").first
        assert return_to_list.is_visible()
        layout()
        assert page.evaluate("getComputedStyle(document.querySelector('#columnToggle')).display") == "none"
    else:
        page.click("#columnToggle")
        page.wait_for_selector(".observation")
        assert page.locator("#radarRoot tbody tr:first-child .observation").count() == 7
        layout()
        page.click("#columnToggle")
        page.wait_for_selector(".quick-farm-btn")
    page.click("#btnSettings")
    layout()
    page.click("#closeSettingsBtn")
    page.locator(".pool-select").first.click()
    page.click("#launch")
    page.wait_for_selector(".act-sim")
    layout()
    page.click(".act-sim")
    page.wait_for_selector(".task-title .badge-ask")
    page.click(".act-close")
    page.wait_for_selector("#goRadarBtn")
    for view in ("journal", "backtest", "radar"):
        go(page, view)
        if view == "backtest":
            with page.expect_response(lambda r: r.request.method == "POST") as stress:
                page.click("#stressTest")
            assert stress.value.status == 200, (stress.value.url, stress.value.status)
            page.locator("#stressOutput", has_text="P95 DD").wait_for()
        layout()
    page.close()
    print(f"PASS {width}x{height} home, radar, back gesture, text contrast, settings, paper lifecycle, navigation, stress and same-origin requests")


def main():
    if os.getenv("FARMER_OFFLINE") != "1":
        raise SystemExit("Requires FARMER_OFFLINE=1")
    output = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    if output:
        output.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory() as td, sync_playwright() as pw:
        server, runtime = create_server("127.0.0.1", 0, Path(td), start_daemon=False)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            browser = pw.chromium.launch(executable_path=shutil.which("chromium"))
            for width, height in [(390, 844), (1280, 800)]:
                check_page(browser, base, width, height, output)
            task = runtime.engine.create_task(pool="test", token_mint="test", symbol="Paused",
                                              bin_step_bps=100, base_fee_pct=2)
            task.status = "requires_attention"
            task.last_error = "confirmation_unknown"
            task.reconciliation = [{"state": "signed", "sig": "x"*88}]
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page.goto(base)
            page.wait_for_selector("#attention")
            assert "confirmation_unknown" in page.inner_text("#attention")
            go(page, "farmer")
            assert not page.locator(".task-actions button").count()
            print("PASS reconciliation lockout")
            browser.close()
        finally:
            runtime.stop()
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    main()
