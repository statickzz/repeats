"""Automated headless Chromium E2E test for the zero-server Relate WASM web app."""
from __future__ import annotations

import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
PORT = int(os.environ.get("E2E_PORT", "8773"))


def wait_up(url: str, timeout: float = 20.0) -> None:
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200:
                    return
        except Exception:
            time.sleep(0.25)
    raise RuntimeError(f"Static server did not start at {url}")


def main() -> None:
    srv = subprocess.Popen(
        [sys.executable, "-m", "http.server", str(PORT), "--bind", "127.0.0.1", "--directory", str(ROOT / "web")],
        cwd=str(ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        base_url = f"http://127.0.0.1:{PORT}/"
        wait_up(base_url)

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()

            errors: list[str] = []
            bad_http: list[tuple[int, str]] = []
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            page.on(
                "response",
                lambda r: bad_http.append((r.status, r.url))
                if r.status >= 400
                and "/api/health" not in r.url
                and "tile.openstreetmap.org" not in r.url
                and "generativelanguage.googleapis.com" not in r.url
                else None,
            )
            page.on(
                "console",
                lambda m: errors.append(f"console.{m.type}: {m.text}")
                if m.type == "error"
                and "tile.openstreetmap.org" not in m.text
                and "status of 404" not in m.text
                and "status of 500" not in m.text
                else None,
            )

            # 1. Boot Relate WASM + OPFS durable memory & verify 2D scroll-driven runner intro
            page.goto(base_url, wait_until="domcontentloaded")
            page.wait_for_function(
                "() => document.querySelector('#mode-pill') && document.querySelector('#mode-pill').textContent.includes('Browser')",
                timeout=35000,
            )
            pill = page.locator("#mode-pill").inner_text()
            print("WASM ready:", pill)

            # Verify 2D runner depth contrast & scroll progression across the corridor
            x0 = float(page.evaluate("document.getElementById('runner-rig').dataset.x"))
            depth_ok = page.evaluate("""() => {
              const f = document.getElementById('runner-front');
              const b = document.getElementById('runner-back');
              const s = document.getElementById('runner-shadow');
              return f && b && s && f.getAttribute('fill') !== b.getAttribute('fill') && Number(b.getAttribute('opacity')) < 0.7;
            }""")
            assert depth_ok, "Runner front/back limb intensity contrast missing"
            hero_h, lane_h = page.evaluate(
                "[document.getElementById('intro-hero').offsetHeight, document.getElementById('runner-lane').offsetHeight]"
            )
            headline_top = "document.querySelector('.intro-h1').getBoundingClientRect().top"
            top0 = page.evaluate(headline_top)
            target = int((hero_h - lane_h / 2) * 0.9)
            page.evaluate(f"window.scrollTo({{ top: {target}, behavior: 'instant' }})")
            page.wait_for_timeout(120)
            x1 = float(page.evaluate("document.getElementById('runner-rig').dataset.x"))
            assert x1 - x0 > 600, f"Runner did not traverse left-to-right on scroll: {x0} -> {x1}"
            moved = top0 - page.evaluate(headline_top)
            assert abs(moved - target) < 2, f"Intro stayed pinned: the headline moved {moved:.0f} px for a {target} px scroll"
            page.click("#intro-launch")
            page.wait_for_timeout(200)
            print(f"2D scroll runner OK: x={x0:.0f} -> {x1:.0f} with front/back limb depth contrast")

            # 2. Preference-only and avoidance-only prompts must update memory without routing to a bogus place
            page.fill("#prompt", "Remember I always run at night and prefer soft park trails")
            page.click("#ask-coach")
            page.wait_for_selector("#turns li.turn-model", timeout=15000)
            mem_bar = page.locator("#memory-pills").inner_text()
            assert "lit_priority=true" in mem_bar and "surface=soft" in mem_bar, f"Unexpected memory pills: {mem_bar}"
            assert page.locator(".turn-card").count() == 0, "Preference-only prompt should not generate an unrelated workout card"

            page.fill("#prompt", "Never route me through Parc de la mairie")
            page.click("#ask-coach")
            page.wait_for_function("() => document.querySelectorAll('#turns li.turn-model').length >= 2", timeout=15000)
            mem_bar2 = page.locator("#memory-pills").inner_text()
            assert "avoid: parc de la mairie" in mem_bar2.lower(), f"Avoided spot missing: {mem_bar2}"
            assert "surface=soft" in mem_bar2, f"'route' falsely overwrote surface: {mem_bar2}"

            # 3. Reload page to verify durable Relate OPFS / storage persistence across reloads
            page.reload(wait_until="domcontentloaded")
            page.wait_for_function(
                "() => document.querySelector('#mode-pill') && document.querySelector('#mode-pill').textContent.includes('Browser')",
                timeout=35000,
            )
            reloaded_mem = page.locator("#memory-pills").inner_text()
            assert "lit_priority=true" in reloaded_mem and "avoid: parc de la mairie" in reloaded_mem.lower(), (
                f"Memory did not persist across reload: {reloaded_mem}"
            )
            print("Persistent browser memory across reload OK:", reloaded_mem)

            # 4. Run intervals in Paris Buttes-Chaumont and verify interactive option switch + compare toggle
            page.fill("#prompt", "4x4 min intervals near Buttes-Chaumont")
            page.click("#ask-coach")
            page.wait_for_selector(".turn-card .metric-val", timeout=25000)
            if page.locator(".turn-card").last.locator(".opt-row").count() >= 2:
                m1 = page.locator(".turn-card").last.locator(".metric-val").all_inner_texts()
                page.locator(".turn-card").last.locator(".opt-row").nth(1).click()
                page.wait_for_timeout(200)
                m2 = page.locator(".turn-card").last.locator(".metric-val").all_inner_texts()
                assert m1 != m2, f"Option switch did not update metrics: {m1} == {m2}"

            cmp_cb = page.locator(".turn-card").last.locator(".cmp-toggle")
            if cmp_cb.count():
                cmp_cb.uncheck()
                assert cmp_cb.is_checked() is False
                cmp_cb.check()
                assert cmp_cb.is_checked() is True

            # 5. Auto-switch zone to Mirail preserving chat; avoided Parc de la mairie must be skipped
            turns_before = page.locator("#turns li.turn-model").count()
            page.fill("#prompt", "Hill repeats at Parc du Mirail")
            page.click("#ask-coach")
            page.wait_for_selector(".zone-btn[data-zone='mirail'].active", timeout=35000)
            page.wait_for_function(f"() => document.querySelectorAll('#turns li.turn-model').length > {turns_before}", timeout=30000)
            last_turn = page.locator("#turns li.turn-model").last.inner_text()
            assert "inside Parc de la mairie" not in last_turn, f"Avoided park was not skipped in WASM: {last_turn}"
            print("WASM auto-switch + active avoided-spot filtering OK")

            # 6. Manual zone switch clears map layers, clickPoint, and restores empty-state presets
            page.click(".zone-btn[data-zone='centre']")
            page.wait_for_selector(".zone-btn[data-zone='centre'].active", timeout=35000)
            assert page.locator("#empty-state").is_visible(), "Manual zone switch should reveal new zone presets"
            assert page.evaluate("resultsLayer.getLayers().length === 0 && clickPoint === null"), "Map layers were not cleared"
            print("WASM manual zone switch cleanup OK")

            # 7. Long run via direct tool call with lat,lon coordinates works cleanly & out-of-bounds is rejected
            lr_ok = page.evaluate("""async () => {
              const res = await callWorkerTool('plan_session', { where: '44.8440,-0.5738', kind: 'long', length_m: 5000 });
              const oob = await callWorkerTool('plan_session', { where: '40.7128,-74.0060', kind: 'intervals', length_m: 900 });
              const p1 = parseBrowserPrompt('10 km long run in the evening near Bassin de la Villette', null);
              const p2 = parseBrowserPrompt('intervals near Mairie du 19e', { zone: 'paris', where: 'parc des buttes-chaumont', kind: 'intervals', length: 900, lit_priority: false, surface: 'any', reps: null, wants_tracks: false });
              return Boolean(
                res.result && res.result.main && res.result.main.traffic_lights === 0
                && res.result.evidence.some((e) => e.includes('browser demo slice'))
                && oob.result && oob.result.error && oob.result.error.toLowerCase().includes('outside')
                && p1.zone === 'paris' && p1.where === 'bassin de la villette'
                && p2.zone === 'paris' && p2.where === 'mairie du 19e'
              );
            }""")
            assert lr_ok, "Browser lat,lon long run / OOB check / zone parser checks failed"
            print("WASM lat,lon long run, OOB guard & browser zone parser checks OK")

            # 8. Negation parsing in browser: 'paved, not soft trails' must save surface=paved
            page.fill("#prompt", "Remember I prefer paved roads, not soft trails")
            page.click("#ask-coach")
            page.wait_for_function("() => document.querySelector('#memory-pills').textContent.includes('surface=paved')", timeout=15000)
            print("Browser negation preference parsing OK")

            # 9. Concurrent load_zone race resilience (overlapping loads must not raise ConstraintValidationFailed)
            page.evaluate("""() => {
              worker.postMessage({ cmd: 'load_zone', zone: 'paris', memory: browserMemory });
              worker.postMessage({ cmd: 'load_zone', zone: 'mirail', memory: browserMemory });
              worker.postMessage({ cmd: 'load_zone', zone: 'paris', memory: browserMemory });
            }""")
            page.wait_for_selector(".zone-btn[data-zone='paris'].active", timeout=35000)
            page.wait_for_timeout(1500)
            assert page.locator("#error-banner").inner_text().strip() == "", f"Concurrent zone load errored: {page.locator('#error-banner').inner_text()}"
            print("Concurrent WASM zone load serialization OK")

            # 10. Mocked in-browser Gemini REST function-calling loop + thought filtering + error rollback
            gemini_step = {"n": 0}

            def handle_gemini(route):
                gemini_step["n"] += 1
                if gemini_step["n"] == 1:
                    body = {
                        "candidates": [{
                            "content": {
                                "role": "model",
                                "parts": [{"functionCall": {"id": "fc-1", "name": "plan_session", "args": {"where": "Buttes-Chaumont", "kind": "hills", "reps": 6}}}],
                            }
                        }]
                    }
                    route.fulfill(status=200, content_type="application/json", body=__import__("json").dumps(body))
                elif gemini_step["n"] == 2:
                    body = {
                        "candidates": [{
                            "content": {
                                "role": "model",
                                "parts": [
                                    {"thought": True, "text": "HIDDEN_THOUGHT_TOKEN"},
                                    {"text": "Mocked browser Gemini chose Buttes-Chaumont hill repeats."},
                                ],
                            }
                        }]
                    }
                    route.fulfill(status=200, content_type="application/json", body=__import__("json").dumps(body))
                else:
                    route.fulfill(status=500, content_type="application/json", body='{"error": {"message": "Simulated outage"}}')

            page.route("https://generativelanguage.googleapis.com/**", handle_gemini)
            page.click("#toggle-key")
            page.fill("#gemini-key", "fake-browser-key")
            page.click("#toggle-key")
            page.fill("#prompt", "Hill repeats at Buttes-Chaumont")
            page.click("#ask-coach")
            page.wait_for_function("() => document.body.innerText.includes('Mocked browser Gemini chose Buttes-Chaumont')", timeout=25000)
            turn_txt = page.locator("#turns li.turn-model").last.inner_text()
            assert "HIDDEN_THOUGHT_TOKEN" not in turn_txt, "Thought token leaked in browser Gemini UI"
            hist_len_ok = page.evaluate("browserChatContents.length")

            # Next turn hits HTTP 500 -> history rolls back cleanly and fallback answers
            page.fill("#prompt", "4x4 min intervals near Buttes-Chaumont")
            page.click("#ask-coach")
            page.wait_for_function("() => document.body.innerText.includes('Simulated outage')", timeout=25000)
            assert page.evaluate("browserChatContents.length") == hist_len_ok, "browserChatContents was not rolled back on Gemini error"
            print("Mocked browser Gemini tool loop + thought filter + error rollback OK")

            # 11. Graph X-Ray, Relate WASM 1.6.0 What-If Transaction (begin -> rollback), & Live Cypher Console
            page.click("#xray-btn")
            page.wait_for_selector("#xray-panel.open .xray-item", timeout=15000)
            bn_count = page.locator("#xray-list .xray-item").count()
            assert bn_count >= 1, "Graph X-Ray did not render signal bottlenecks in browser WASM"

            # Run transactional What-If simulation in-tab via db.begin() ... db.rollback()
            page.click("#xray-sim-btn")
            page.wait_for_selector("#xray-sim-box.open .sim-badge", timeout=15000)
            sim_txt = page.locator("#xray-sim-box").inner_text()
            assert "Rolled back (0 left)" in sim_txt, f"WASM What-If rollback proof missing: {sim_txt}"
            assert "nonstop (0 signals)" in sim_txt, f"WASM What-If did not unlock nonstop route: {sim_txt}"

            # Verify rollback live inside the Cypher console (remaining_simulated_edges === 0)
            page.click("#sim-verify-cypher")
            page.wait_for_selector("#cypher-backdrop.open .cypher-table tbody tr", timeout=15000)
            rem_val = page.locator("#cypher-results .cypher-table tbody tr td").first.inner_text().strip()
            assert rem_val == "0", f"Expected 0 remaining simulated edges after WASM rollback, got {rem_val!r}"
            page.click("#close-cypher")

            page.click("#xray-open-cypher")
            page.wait_for_selector("#cypher-backdrop.open .cypher-table tr", timeout=15000)
            city_rows = page.locator("#cypher-results .cypher-table tbody tr").count()
            assert city_rows >= 1, "City Cypher Console returned 0 rows for Graph X-Ray query"

            # Switch to Runner Memory OPFS graph in Cypher Console and verify live memory rows
            page.click("#cypher-tab-memory")
            page.wait_for_function("() => document.querySelector('#cypher-store-badge').textContent.includes('browser:')", timeout=10000)
            page.wait_for_selector("#cypher-results .cypher-table tbody tr", timeout=10000)
            mem_rows = page.locator("#cypher-results .cypher-table tbody tr").count()
            assert mem_rows >= 1, "Runner Memory Cypher Console returned 0 rows"

            # Verify write/DDL guard inside browser Cypher Console
            page.fill("#cypher-input", "CREATE (:BlockedWrite {x: 1})")
            page.click("#cypher-run")
            page.wait_for_function("() => document.querySelector('#cypher-err').style.display !== 'none'", timeout=5000)
            assert "not allowed" in page.locator("#cypher-err").inner_text().lower()
            page.click("#close-cypher")
            page.click("#xray-close")
            print(f"Browser WASM Graph X-Ray ({bn_count} bottlenecks) + What-If TX rollback + Live Cypher Console OK")

            assert not bad_http, f"Unexpected HTTP >= 400 responses: {bad_http}"
            assert not errors, f"Browser console/page errors: {errors}"
            browser.close()
            print("ALL BROWSER WASM E2E CHECKS PASSED!")
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=5)
        except Exception:
            srv.kill()


if __name__ == "__main__":
    main()
