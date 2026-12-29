"""Browser QA for the Paper Arena, depth visualizer and strategy lock.

Run with FARMER_OFFLINE=1 python3 scripts/check_arena_layout.py [screenshot_dir]. The scorecard is
seeded with synthetic cycles in a temporary directory. Nothing here reaches a network or a wallet.
"""
import os
import random
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_layout import AUDIT_JS, accessibility, go
from farmer.core import node_bridge
from farmer.web.server import create_server

SVG_TEXT_JS = """() => {
  const rgb = c => c.match(/[0-9.]+/g).map(Number);
  const lum = c => c.slice(0,3).reduce((t,v,i) => { v/=255; return t+[.2126,.7152,.0722][i]*(v<=.04045?v/12.92:((v+.055)/1.055)**2.4) }, 0);
  const bad = [];
  for (const el of document.querySelectorAll("svg text")) {
    if (!el.getClientRects().length) continue;
    let host = el.closest("svg"), bg = "rgba(0, 0, 0, 0)";
    for (; host && rgb(bg)[3] === 0; host = host.parentElement) bg = getComputedStyle(host).backgroundColor;
    const [a,b] = [lum(rgb(bg)), lum(rgb(getComputedStyle(el).fill))].sort((x,y) => x-y);
    if ((b+.05)/(a+.05) < 4.5) bad.push(["svg contrast", el.textContent, (b+.05)/(a+.05)]);
    const box = el.getBoundingClientRect(), svg = el.closest("svg").getBoundingClientRect();
    if (box.left < svg.left-1 || box.right > svg.right+1) bad.push(["svg text clipped", el.textContent]);
  }
  return bad;
}"""


def seed(runtime):
    """Synthetic closes: A confirmed, B qualified, C rejected, D too few."""
    rng, now = random.Random(3), time.time() - 90 * 3600

    def add(preset, i, token, pnl):
        for ledger, factor in (("1.0", 1.0), ("1.5", 0.6)):
            net = pnl * factor - (0.002 if ledger == "1.5" else 0)
            fee = abs(pnl) * 1.6 + 0.006
            runtime.journal.record({
                "kind": "arena", "dry_run": True, "strategy_id": f"{preset}v1", "ledger": ledger, "cycle_id": f"{preset}{i}",
                "symbol": token, "pool": token, "token_mint": token, "opened_at": now + i * 3600, "closed_at": now + i * 3600 + 1800,
                "initial_sol": 0.5, "close_reason": "TP hit (+20.1% >= 20.0%)" if pnl > 0 else "SL hit (-10.4% <= -10.0%)",
                "rebalance_count": rng.randint(1, 9), "flags": ["fee_mode_assumed_input"] if i % 9 == 0 else [],
                "gross_fee_sol": fee, "adverse_markout_sol": fee - 0.0021 - net, "priority_and_tx_fee_sol": 0.0003,
                "exit_slippage_sol": 0.0012, "transfer_tax_sol": 0.0004, "rent_friction_sol": 0.0002, "bin_array_rent_sol": 0.0,
                "true_net_pnl_sol": net, "unscored_chatter_sol": 0.004})

    for preset, total, late in (("A", 56, 0.012), ("B", 27, 0.009), ("C", 56, -0.007), ("D", 8, 0.004)):
        for i in range(total):
            new = i >= 22
            pnl = (late if new else 0.010) * rng.uniform(0.5, 1.5) if i % 4 else -0.004
            add(preset, i, f"{'NEW' if new else 'TOK'}{i % (13 if new else 7)}", pnl)


def run_lab(runtime):
    """Three hours of a synthetic market through the real Coin Lab. The feed and quotes are fakes."""
    from farmer.tests.test_paper_arena import FakeFeed

    lab, rng, now, active = runtime.lab, random.Random(4), time.time() - 3 * 3600, 0
    rows = runtime.screener.last_rows
    feed, lab.feed = lab.feed, FakeFeed()
    lab.feed._pool_meta = lambda pool, at: {"token_x": {"decimals": 6}, "token_y": {"decimals": 6}}
    lab._swap_cost = lambda *args: 1.4
    with mock.patch.dict(os.environ, FARMER_OFFLINE="0"), mock.patch("farmer.core.coin_lab.time.time", return_value=now):
        lab.start(rows[0], 0.5, runtime.settings.load(), {"tax_pct": None})
        for _ in range(3 * 360):
            now += 10
            active += rng.choice((-1, 0, 0, 1))
            lab.feed.active[rows[0]["pool"]] = active
            lab.tick(runtime.settings.load(), now=now)
    lab.feed = feed
    lab.coins[0]["measured"] = True  # The fake feed has no counters, but the page must show a normal run.
    for i in range(14):
        for k, key in enumerate(("flip-1", "flip-2", "flip-3", "flip-wide", "swap-1", "swap-2", "swap-3", "swap-wide", "auto")):
            for part in range(3):
                start = time.time() - 86400 * (i + 1) + part * 5400
                pnl = 0.5 * rng.gauss(1.5 - k * 0.6, 2) / 100
                runtime.journal.record({
                    "kind": "lab", "dry_run": True, "lab_id": f"{i:08x}", "variant": key, "symbol": f"OLD{i}", "pool": f"OLDPOOL{i}",
                    "token_mint": f"OLDMINT{i}", "initial_sol": 0.5, "pnl_sol": pnl, "gross_fee_sol": abs(pnl) + 0.002, "opened_at": start,
                    "closed_at": start + 5000, "close_reason": "Max hold reached (4.0h)", "rebalance_count": 7, "measured": i != 13})


def seed_study(runtime):
    """Seventy judged coins in which calm ones really do better, and one still running."""
    from farmer.tests.test_model_study import result

    rng, study = random.Random(9), runtime.study
    for i in range(70):
        swing, noise = rng.uniform(1, 12), rng.gauss(0, 2)
        study.results.append(result(i, 5 - swing + noise, {"once": 6 - swing + noise, "wide": 2 + noise / 2 - swing / 3},
                                    swing_5m_pct=swing, age_h=rng.uniform(2, 900), mcap_usd=rng.uniform(1e5, 5e6)))
    study.archive = [{}] * 11
    row = {**runtime.screener.last_rows[0], "pool": "STUDYPOOL"}
    coin = study.start(row, 1.5, runtime.settings.load(), {"tax_pct": None})
    coin.update(features=study.results[1]["features"], marks={})


def verified_depth(pool):
    """An on-chain shaped payload with a wall below the bid and an air pocket at -3."""
    now = time.time()
    totals = {-1: 6.0, -2: 14.0, -3: 0.4, 0: 9.0}
    view = [{"offset": o, "total": t, "sol": t if o < 0 else t * 0.4 if o == 0 else 0.0,
             "tok_sol_eq": 0.0 if o < 0 else t * 0.6 if o == 0 else t}
            for o in range(-8, 9) for t in [totals.get(o, 3.0 + abs(o) * 0.7)]]
    return {"ok": True, "pool": pool, "source": "onchain", "onchain_verified": True, "radius": 8, "view": view, "bins": [],
            "observed_at": now - 4, "effective_fee_pct": 4.2, "base_fee_pct": 2.0, "bin_step_bps": 100, "ta": {},
            "history": [{"ts": now - 60 * (12 - i), "share_pct": 9.0 - i * 0.4, "depth_sol": 5} for i in range(12)]}



def price_bars(_pool):
    now, rng, value, bars = int(time.time()) // 300 * 300, random.Random(4), 4e-6, []
    for i in range(97):
        close = value * (1 + rng.gauss(0, 0.02))
        bars.append({"time": now - 300 * (96 - i), "open": value, "high": max(value, close) * 1.004, "low": min(value, close) * 0.996, "close": close})
        value = close
    return bars


def check(browser, base, runtime, width, height, output):
    # 2x so the saved screenshots are readable. Layout is measured in CSS pixels either way.
    page = browser.new_page(viewport={"width": width, "height": height}, service_workers="block", device_scale_factor=2)
    page.set_default_timeout(5000)
    errors, posts = [], []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)

    def intercept(route):
        request = route.request
        if urlsplit(request.url).netloc != urlsplit(base).netloc:
            errors.append(f"External request {request.url}")
            return route.abort()
        if request.method == "POST":
            posts.append((urlsplit(request.url).path, request.post_data_json or {}))
        return route.continue_()

    page.route("**/*", intercept)

    def audit(name):
        issues = page.evaluate(AUDIT_JS) + page.evaluate(SVG_TEXT_JS) + accessibility(page)
        assert not issues, (name, issues[:8])
        assert not errors, (name, errors)
        if output:
            page.screenshot(path=output / f"arena-{name}-{width}.png", full_page=width < 640 or name in ("scorecard", "stress", "backlog", "home"))

    def open_coin():
        go(page, "radar")
        page.wait_for_selector(".pool-select")
        page.locator(".pool-select").first.click()
        page.wait_for_selector("#depthBox .dz")

    page.goto(base)
    open_coin()

    # Offline sample depth must read as an estimate and make no wall or crowding claim.
    page.wait_for_selector("#depthBox .dz")
    text = page.inner_text("#depthBox")
    assert "Perkiraan, bukan data asli" in text and "Belum pasti" in text and "Belum ada riwayat" in text, text
    assert not page.locator("#depthBox .dz-wall, #depthBox .dz-air").count()

    with mock.patch.object(runtime, "pool_depth", side_effect=verified_depth), mock.patch.object(runtime, "candles", side_effect=price_bars):
        page.reload()  # The address keeps the coin open.
        page.wait_for_selector(".chart-host canvas")
        assert "dalam 8 jam" in page.inner_text("#chartSlot")
        page.wait_for_selector("#depthBox .dz-air")
        text = page.inner_text("#depthBox")
        assert page.locator(".dz-col").count() == 17
        for expected in ("On-chain", "4.2×", "7.7%", "Kosong di bin -3", "sekarang 4.6%"):
            assert expected in text, (expected, text)
        page.click('.sol-preset[data-val="2"]')
        assert "lu 25.0%" in page.inner_text("#depthRead")
        page.locator("#depthPick").press("ArrowRight")
        assert page.inner_text("#depthRead").startswith("Bin 0 ")
        page.locator("#depthBox").scroll_into_view_if_needed()
        audit("depth")

    go(page, "arena")
    page.wait_for_selector("#equity")
    assert "Paper Arena" in page.inner_text("#view-arena")
    rows = {r.get_attribute("data-id"): r.inner_text() for r in page.locator("#arenaRoot tr[data-id]").all()}
    for preset, status in (("A", "Terbukti"), ("B", "Lolos tahap 1"), ("C", "Gagal"), ("D", "Data kurang")):
        assert status in rows[preset], rows
    assert "8/20 siklus" in rows["D"], rows["D"]
    assert page.locator(".ac-line").count() == 4
    audit("scorecard")
    page.hover("#equity", position={"x": 200, "y": 80})
    assert " A +" in page.inner_text("#equityRead")
    page.click('#ledgerSeg [data-l="1.5"]')
    audit("stress")
    page.click('#ledgerSeg [data-l="1.0"]')

    # A confirmed preset needs the checkbox. Anything else also needs a written reason.
    page.click('.arena-pick[data-id="D"]')
    page.click("#lockOpen")
    page.check("#lockConfirm")
    page.click("#lockSubmit")
    assert page.locator("#lockModal").evaluate("d => d.open") and not posts
    audit("override")
    page.click("#lockCancel")
    page.click('.arena-pick[data-id="A"]')
    page.click("#lockOpen")
    assert not page.is_visible("#lockOverride")
    page.check("#lockConfirm")
    page.click("#lockSubmit")
    page.wait_for_selector("#unlockBtn")
    assert "TERKUNCI Av1" in page.inner_text("#arenaRoot")
    audit("locked")

    page.click("#view-arena details summary")
    page.fill("#p_stop_loss_pct", "-7")
    page.click('#controlForm button[type="submit"]')
    page.locator('tr[data-id="D"]', has_text="custom").wait_for()
    audit("control")
    page.click("#controlReset")
    page.locator('tr[data-id="D"]', has_text="custom").wait_for(state="detached")

    # The lock prefills the launch form. Paper stays the default.
    go(page, "radar")
    open_coin()
    page.wait_for_selector("#lockToggle")
    assert "STRATEGI TERKUNCI AV1" in page.inner_text(".lock-row").upper()
    assert page.is_checked("#dDryRun") and page.is_disabled("#dDryRun")
    audit("launch")
    page.click('.sol-preset[data-val="0.5"]')
    page.click("#launch")
    page.wait_for_selector(".task-row")
    assert "PAPER" in page.inner_text(".task-row") and "Av1" in page.inner_text(".task-row")
    audit("task")
    page.click(".act-close")
    page.wait_for_selector("#goRadarBtn")

    go(page, "arena")
    page.once("dialog", lambda d: d.accept())
    page.click("#unlockBtn")
    page.wait_for_selector("#unlockBtn", state="detached")

    go(page, "lab")
    page.wait_for_selector("#labRoot table")
    phone = width < 1081

    def pick(root, row):
        """Open one row. On a phone the detail is its own screen."""
        page.locator(f"{root} tr[data-id] .pool-select", has_text=row).first.click()
        page.wait_for_selector("#detailPane .pane-body:visible")
        return page.inner_text("#detailPane")

    def back():
        if phone:
            page.click("#detailPane [data-back]")
            page.wait_for_selector("#detailPane", state="hidden")

    text = page.inner_text("#labRoot")
    assert page.locator("#labRoot tbody tr").count() == 15
    for expected in ("Koin dibandingkan", "Cara tetap terbaik", "1 tes lama nggak ikut", "dipilih belakangan"):
        assert expected in text, (expected, text)
    audit("lab")
    pane = pick("#labRoot", page.locator("#labRoot tbody tr .pool-select").first.inner_text())
    page.wait_for_selector("#labPrice polyline")
    pane = page.inner_text("#detailPane")
    for expected in ("AUTO lagi ngikut", "Swap balik kena 1.40%", "Pajak token belum pasti", "Tes lama hold", "Hold maks 4 jam", "Hold tanpa batas"):
        assert expected in pane, (expected, pane)
    assert page.locator("#labPrice rect.pl-bid").count() and page.locator("#labPrice rect.pl-ask").count()
    audit("lab-coin")
    page.click('#detailPane [data-lane="swap-2"]')
    assert page.inner_text("#detailPane .pane-sec h3 >> nth=0") == "Swap ke SOL · bin −2"
    page.locator("#labPrice svg").hover(position={"x": 60, "y": 40})
    assert "di 0" in page.inner_text("#labPrice .ac-read") or "SOL" in page.inner_text("#labPrice .ac-read")
    back()
    assert "Harga koin ini belum direkam" in (pick("#labRoot", "OLD3"), page.wait_for_selector("#labEquity polyline"), page.inner_text("#detailPane"))[2]
    back()
    page.click('#labRoot [data-v="methods"]')
    assert page.locator("#labRoot tbody tr").count() == 9
    if not phone:
        page.click('#labRoot [data-sort="win_pct"]')
        assert page.locator('#labRoot th[aria-sort="descending"]').inner_text().startswith("Koin untung")
        assert page.evaluate("document.activeElement.dataset.sort") == "win_pct"
    audit("lab-methods")
    assert "Hasil per koin" in pick("#labRoot", "Balik jual · bin −1")
    audit("lab-method")
    page.reload()  # The address keeps the item open.
    page.wait_for_selector("#detailPane .bars")
    back()
    page.click("#labRoot [data-copy]")
    page.wait_for_selector("#labReport:visible")
    assert "Coin Lab report" in page.input_value("#labReport")

    go(page, "study")
    page.wait_for_selector("#studyRoot table")
    study = page.inner_text("#studyRoot")
    for expected in ("Koin dinilai", "Cara terbaik sejauh ini", "Ada calon pola", "Sekali jalan", "Jelas", "11 hasil lama", "1.5 SOL per cara"):
        assert expected in study, (expected, study)
    audit("study")
    assert "Dibanding model wallet" in pick("#studyRoot", "Sekali jalan")
    page.wait_for_selector("#detailPane .bars >> nth=1")
    audit("study-method")
    back()
    page.click('#studyRoot [data-v="coins"]')
    page.locator("#studyRoot tbody tr >> nth=70").wait_for()
    audit("study-coins")
    assert "Kondisi waktu masuk" in pick("#studyRoot", "T30")
    if not phone:  # A long list may scroll, but the menu and the detail stay in view.
        page.evaluate("scrollTo(0, 2000)")
        assert page.evaluate("['header.top', '#detailPane'].every(s => { const r = document.querySelector(s).getBoundingClientRect(); return r.top >= 0 && r.top < 120; })")
    audit("study-coin")
    back()
    page.click('#studyRoot [data-v="traits"]')
    assert "pergerakan harga" in page.inner_text("#studyRoot")
    audit("study-traits")
    pick("#studyRoot", "Gerak rata-rata")
    assert page.locator("#detailPane circle").count() == 70
    audit("study-trait")
    back()
    page.click("#studyToggle")  # Offline, so it must refuse and say why.
    page.locator("#toast", has_text="unavailable offline").wait_for()
    assert len(errors) == 1 and "400" in errors.pop(), errors  # The browser logs the refusal itself.
    page.click("#studyCopy")
    page.wait_for_selector("#studyReport:visible")
    assert "Model Study report" in page.input_value("#studyReport")
    go(page, "home")
    page.locator("#homeRoot", has_text="Model Study: ").wait_for()
    audit("home")
    go(page, "lab")
    page.click('#labRoot [data-v="coins"]')
    pick("#labRoot", page.locator("#labRoot tbody tr .pool-select").first.inner_text())
    page.click(".lab-stop")
    page.wait_for_selector(".lab-remove")
    page.click(".lab-remove")
    page.locator("#labNote", has_text="0 dari 6").wait_for(state="attached")
    if phone and page.locator("#detailPane [data-back]").is_visible():
        back()
    assert page.locator("#labRoot tbody tr").count() == 15  # Removed from the lab, kept in the comparison.
    audit("lab-removed")
    go(page, "arena")

    # Backlog: a note, the recorded refusal, a report the operator can copy, and no executor call.
    page.click("#btnBacklog")
    page.wait_for_selector("#backlogRoot table")
    page.fill("#noteText", "Coin Lab button did nothing")
    page.click("#noteForm button")
    page.wait_for_selector("#backlogRoot h3")
    page.click("#rehearseBtn")
    page.wait_for_selector("#rehearseBtn:not([disabled])")
    page.locator("#backlogRoot", has_text="/api/backlog/rehearse").wait_for()
    text = page.inner_text("#backlogRoot")
    for expected in ("Coin Lab button did nothing", "/api/backlog/rehearse", "live scan", "Aktivitas"):
        assert expected in text, (expected, text)
    page.click("#copyReport")
    page.wait_for_selector("#reportBox:not([hidden])")
    report = page.input_value("#reportText")
    assert "Coin Lab button did nothing" in report and "## Errors" in report, report
    assert page.is_hidden("#staleBar")
    errors[:] = [e for e in errors if "400" not in e]  # The browser logs the refusal itself.
    audit("backlog")
    go(page, "arena")

    # Offline start is refused with a visible reason. The refusal itself logs one 400.
    page.click("#arenaToggle")
    page.locator("#toast", has_text="unavailable offline").wait_for()
    assert len(errors) == 1 and "400" in errors.pop(), errors

    creates = [body for path, body in posts if path == "/api/tasks/create"]
    assert len(creates) == 1 and creates[0]["dry_run"] is True and creates[0]["strategy_id"] == "Av1", creates
    cfg = runtime.settings.load()
    assert cfg["farmer"]["default_dry_run"] is True and cfg["auto_spawn"]["enabled"] is False
    page.close()
    print(f"PASS {width}x{height} depth, scorecard, stress, lock, override, preset edit and prefilled paper launch, coin lab, backlog")


def main():
    if os.getenv("FARMER_OFFLINE") != "1":
        raise SystemExit("Requires FARMER_OFFLINE=1")
    output = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    if output:
        output.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory() as td, sync_playwright() as pw, \
            mock.patch.object(node_bridge, "run_executor", side_effect=AssertionError("executor called")) as executor:
        browser = pw.chromium.launch(executable_path=shutil.which("chromium"))
        for width, height in [(390, 844), (1280, 800)]:
            server, runtime = create_server("127.0.0.1", 0, Path(td) / str(width), start_daemon=False)
            seed(runtime)
            run_lab(runtime)
            seed_study(runtime)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                check(browser, f"http://127.0.0.1:{server.server_port}", runtime, width, height, output)
            finally:
                runtime.stop()
                server.shutdown()
                server.server_close()
        browser.close()
        assert not executor.called
        print("PASS zero executor calls, zero external requests")


if __name__ == "__main__":
    main()
