"""Measure document search, selection and reader switching in two local builds.

Run with Python Playwright and its Chromium installed. All HTTP is intercepted.
"""

import argparse
import json
from pathlib import Path
from statistics import median
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

SETUP = r"""
localStorage.setItem("semantica_access_token", "fixture");
const project = {
  project_id: "kb", name: "业务", status: "active", type: "knowledge_only",
  storage_backend: "postgresql", provision_state: { postgresql: "done" },
};
const permissions = ["knowledge:assets"];
if (window.shell) {
  permissions.push("builds:manage");
  if (!location.search.includes("noask")) permissions.push("ask:chat");
  if (location.pathname.includes("/builds/")) Object.assign(project, { type: "warehouse", status: "archived" });
}
const projects = Array.from({ length: window.projectCount }, (_, i) =>
  i ? { ...project, project_id: "kb" + i, name: "业务" + i } : project);
const session = {
  session_id: "u1",
  user: { user_id: "reader", username: "reader", display_name: "测试阅读者",
          auth_method: "password", status: "active", permissions },
  authorized_projects: projects.map(p => ({ ...p, effective_permissions: permissions })),
};
const extension = window.reader === "raw" ? ".txt" : ".md";
const doc = {
  project_id: "kb", doc_id: "d", folder_path: "", filename: "订单" + extension,
  migration_status: "pending", latest_version_number: 1,
};
const version = {version_id: "v", version_number: 1, content_sha256: "a".repeat(64), migration_status: "pending"};
window.reads = 0;
window.fetch = async request => {
  const url = new URL(String(request), location.href);
  const path = url.pathname.replace("/api/v1/", "");
  const project_id = path.split("/")[1];
  let data;
  if (path === "auth/session") data = session;
  else if (path === "system/version") {
    data = { ...window.__SEMANTICA_BUILD__, web_build: window.__SEMANTICA_BUILD__, build_aligned: true };
  } else if (path === "system/readiness") {
    data = { status: "ready", ready: true, checks: { database: "ok", migrations: "ok" } };
  } else if (path === "projects") data = { items: projects, total: projects.length };
  else if (path === "chat/sessions") {
    const items = Array.from({ length: 10 }, (_, i) => ({
      project_id: "kb", session_id: "s" + i, title: "近期会话" + i, lifecycle: "active",
    }));
    data = { items, page: 1, total: 10, total_pages: 1 };
  }
  else if (path === "knowledge/" + project_id + "/zone-a/tree") {
    const key = url.searchParams.get("search") || "订单";
    data = {
      project_id, folders: [], items: [{ ...doc, project_id, filename: key + extension }],
      status_counts: { all: 1 }, total: 1, total_pages: 1, page_size: 50, page: 1,
    };
  } else if (path === "knowledge/" + project_id + "/zone-a/documents/d") {
    window.reads++;
    const lines = Array.from({ length: window.rows }, (_, i) => ({
      line_no: i + 1,
      text: i % 15 ? "订单 " + i + " 必须**已出票**且 *非测试*，见 [审批说明](#approval)。" :
        "## 出票规范" + (window.projectCount > 1 ? " " + project_id : ""),
    }));
    data = {
      ...doc, project_id, active_version: version, versions: [version], sections: [], lines,
      highlighted_range: { start_line: 2, end_line: 3 }, mentions: [], verification_diffs: [],
    };
    if (window.anchors) {
      for (const line of lines) if ((line.line_no - 1) % 15) line.text = line.text.repeat(3);
      data.highlighted_range = { start_line: 407, end_line: 408 };
    }
  } else data = { items: [], total: 0 };
  return Response.json({ code: "OK", message: "ok", request_id: "r", data });
};
"""

MEASURE = r"""async () => {
  const extension = window.reader === "raw" ? ".txt" : ".md";
  const input = document.querySelector('[data-testid="zone-a-search-input"]');
  const row = document.querySelector('[data-testid="zone-a-folder-tree"]');
  const article = document.querySelector('[data-testid="zone-a-' + window.reader + '-article"]');
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
  const times = [];
  const originalText = article.textContent;
  for (let i = 0; i < 18; i++) {
    const text = "订单" + i;
    await new Promise(resolve => requestAnimationFrame(resolve));
    await new Promise((resolve, reject) => {
      const id = setTimeout(() => reject(Error("No render after input " + text)), 8000);
      const observer = new MutationObserver(() => {
        const item = row.querySelector('[data-testid="open-doc-d"]');
        if (!item?.textContent.includes(text + extension)) return;
        clearTimeout(id);
        observer.disconnect();
        times.push(performance.now() - start);
        resolve();
      });
      observer.observe(row, { childList: true, characterData: true, subtree: true });
      const start = performance.now();
      setter.call(input, text);
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
  }
  const highlighted = Array.from(article.querySelectorAll('[data-highlighted="true"]'), e => e.dataset.testid);
  const count = article.querySelectorAll('[data-testid^="doc-line-"]').length;
  if (!article.isConnected || originalText !== article.textContent || count !== window.rows ||
      highlighted.join() !== "doc-line-2,doc-line-3" || window.reads !== 1 || input.value !== "订单17")
    throw Error("Reader or input changed unexpectedly");
  // Outside the timed section, exercise the opposite case: changed inputs
  // must refresh the body even when the document version stays the same.
  if (window.reader === "markdown") {
    for (const mode of ["raw", "markdown"]) {
      document.querySelector('[data-testid="btn-view-' + mode + '"]').click();
      await new Promise(resolve => requestAnimationFrame(resolve));
      const body = document.querySelector('[data-testid="zone-a-' + mode + '-article"]');
      const line = body?.querySelector('[data-testid="doc-line-2"]');
      const correctText = mode === "raw" ? line?.textContent.includes("**已出票**") :
        body?.textContent === originalText;
      if (!correctText || line?.dataset.highlighted !== "true" || window.reads !== 1)
        throw Error("Reader failed to update after selecting " + mode);
    }
  }
  return times.slice(3);
}"""


def measure_clicks(page, operation: str):
    page.evaluate("""() => {
      window.samples = [];
      window.original = document.querySelector("article[data-testid^=zone-a-]");
      window.content = original.textContent;
      document.addEventListener("click", e => {
        const target = e.target.closest("button, input");
        if (!e.isTrusted || !target) throw Error("Expected a browser click");
        if (target.dataset.testid === "header-project-context") return;
        const start = performance.now();
        const selected = target.checked;
        const mode = target.dataset.testid.split("-").pop();
        const observer = new MutationObserver(() => {
          const updated = window.projectCount > 1 ?
            document.querySelector('[data-testid="doc-line-1"]')?.textContent.endsWith(" " + mode) :
            target.type === "checkbox" ?
            Boolean(document.querySelector('[data-testid="zone-a-selected-bar"]')) === selected :
            document.querySelector('[data-testid="zone-a-' + mode + '-article"]');
          if (!updated) return;
          samples.push(performance.now() - start);
          observer.disconnect();
        });
        observer.observe(document.body, { childList: true, subtree: true });
      }, true);
    }""")
    for i in range(18):
        target = (
            "checkbox-doc-d"
            if operation == "select"
            else ("btn-view-raw" if i % 2 == 0 else "btn-view-markdown")
        )
        if operation == "project":
            page.get_by_test_id("header-project-context").click()
            target = "project-option-kb" if i % 2 else "project-option-kb1"
        page.get_by_test_id(target).click()
        page.wait_for_function("n => samples.length === n", arg=i + 1)
    return page.evaluate(
        """operation => {
      const article = document.querySelector("article[data-testid^=zone-a-]");
      if ((operation === "select" && article !== original) || article.textContent !== content ||
          article.querySelectorAll('[data-highlighted="true"]').length !== 2 ||
          article.querySelectorAll('[data-testid^="doc-line-"]').length !== rows ||
          document.querySelector('[data-testid="checkbox-doc-d"]').checked ||
          reads !== (operation === "project" ? 19 : 1))
        throw Error("Unexpected reader state after clicks");
      return samples.slice(4);
    }""",
        operation,
    )


def check_shell(page):
    # Verify the desktop layout with the generated CSS.
    sizes = [(1152, 720), (1280, 720), (1366, 800), (1440, 900), (1920, 1080)]
    for width, height in sizes:
        page.set_viewport_size({"width": width, "height": height})
        sidebar = page.get_by_test_id("desktop-sidebar")
        sidebar.wait_for()
        sidebar.evaluate("""rail => {
          const header = document.querySelector('header.workbench-top');
          if (document.documentElement.scrollWidth > innerWidth ||
              rail.getBoundingClientRect().right > header.getBoundingClientRect().left)
            throw Error("Desktop navigation overlaps the workspace or exceeds the viewport");
          const brand = getComputedStyle(rail.querySelector(".wb-brand-mark"));
          const main = getComputedStyle(document.querySelector("main > div"));
          if (brand.width !== "30px" || brand.backgroundColor === "rgba(0, 0, 0, 0)" ||
              main.maxWidth !== "1490px") throw Error("Missing layout utilities");
          const probe = document.createElement("section");
          probe.innerHTML = "<div><button class='wb-btn bg-[var(--rose)] border-[var(--accent)]'>probe</button></div>";
          header.append(probe);
          const style = getComputedStyle(probe.querySelector("button"));
          const nested = style.padding;
          if (style.backgroundColor === "rgba(0, 0, 0, 0)" || style.borderColor === style.color)
            throw Error("Missing status color utility");
          document.body.append(probe);
          const outside = getComputedStyle(probe.querySelector("button")).padding;
          probe.remove();
          if (nested !== outside) throw Error("Header selector reached a nested dialog");
        }""")
        for index in (0, 9):
            trigger = sidebar.get_by_role("button", name=f"近期会话{index}的会话操作")
            # Session menus intentionally close on scroll. Let automatic
            # positioning finish before opening the menu with a pointer.
            trigger.scroll_into_view_if_needed()
            page.evaluate(
                "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
            )
            trigger.click()
            menu = sidebar.get_by_role("group", name="会话操作")
            menu.wait_for()
            menu.evaluate("""box => {
              const r = box.getBoundingClientRect();
              if (getComputedStyle(box).position !== "fixed" || r.left < 0 || r.top < 0 ||
                  r.right > innerWidth || r.bottom > innerHeight ||
                  !box.contains(document.elementFromPoint(r.left + 12, r.bottom - 12)))
                throw Error("Popup is clipped at " + innerWidth + "x" + innerHeight + " " + JSON.stringify(r));
            }""")
            page.keyboard.press("Escape")
            menu.wait_for(state="detached")
            if not trigger.evaluate("button => document.activeElement === button"):
                raise AssertionError("Closing the menu did not return focus")
    for search in ("", "?noask=1"):
        page.goto("https://bench.invalid/p/kb/builds/dtb-pull" + search)
        fallback = page.get_by_test_id("workbench-restricted")
        fallback.wait_for()
        fallback.get_by_test_id("state-forbidden").wait_for()
        links = fallback.locator("a").evaluate_all(
            "items => items.map(a => a.pathname)"
        )
        if links != ([] if search else ["/p/kb"]):
            raise AssertionError("Unexpected archived-project return route")
    return {"viewports": len(sizes), "menus": 2 * len(sizes), "restricted_routes": 2}


def check_anchors(page):
    # Wrapping changes line heights. Compare each layout with its first complete render.
    async_sample = r"""async mode => {
      const frame = () => new Promise(resolve => requestAnimationFrame(resolve));
      await frame(); await frame();
      const article = document.querySelector('[data-testid="zone-a-' + mode + '-article"]');
      const line = n => article.querySelector('[data-testid="doc-line-' + n + '"]');
      const highlights = [...article.querySelectorAll('[data-highlighted="true"]')].map(n => n.dataset.testid);
      if (highlights.join() !== "doc-line-407,doc-line-408" || reads !== 1 ||
          article.querySelectorAll('[data-testid^="doc-line-"]').length !== 450)
        throw Error("Document selection or text changed");
      const height = article.getBoundingClientRect().height;
      const positions = [];
      for (const n of [407, 5, 449, 225, 407]) {
        const target = line(n);
        if (positions.length) target.scrollIntoView({block:"center"});
        await frame(); await frame();
        const {top, bottom} = target.getBoundingClientRect();
        if (top >= innerHeight || bottom <= document.querySelector("main").getBoundingClientRect().top ||
            height !== article.getBoundingClientRect().height)
          throw Error("Anchor moved or is outside viewport at line " + n);
        positions.push([top,bottom]);
      }
      return [article.textContent, height, positions.slice(1)];
    }"""

    def sample(mode):
        layout = page.evaluate(async_sample, mode)
        # Paint containment can change text antialiasing even at identical coordinates.
        image = page.get_by_test_id("doc-line-407").screenshot(animations="disabled")
        return layout, image

    expected = {(1440, True, "markdown"): sample("markdown")}
    for width in (1440, 1152, 1440):
        page.set_viewport_size({"width": width, "height": 960})
        for toggle in ("", "", "收起侧栏", "展开侧栏"):
            for mode in ("raw", "markdown"):
                if mode == "markdown" and toggle:
                    page.get_by_role("button", name=toggle).click()
                page.get_by_test_id("btn-view-" + mode).click()
                page.get_by_test_id("zone-a-" + mode + "-article").wait_for()
                actual = sample(mode)
                key = (width, page.get_by_test_id("desktop-sidebar").is_visible(), mode)
                if expected.setdefault(key, actual) != actual:
                    raise AssertionError(
                        f"Changed text, layout or highlighted pixels at {key}"
                    )
    # A resize should preserve the same reading position as a fresh render.
    positions = []
    for cached in (False, True):
        page.set_viewport_size({"width": 1152, "height": 960})
        page.reload()
        page.get_by_test_id("zone-a-markdown-article").wait_for()
        if cached:
            for mode in ("raw", "markdown"):
                page.get_by_test_id("btn-view-" + mode).click()
                page.get_by_test_id("zone-a-" + mode + "-article").wait_for()
        line = page.get_by_test_id("doc-line-225")
        line.evaluate("row => row.scrollIntoView({block: 'center'})")
        settle = """async row => {
          for (let i = 0; i < 4; i++) await new Promise(resolve => requestAnimationFrame(resolve));
          return [row.closest("main").scrollTop, row.getBoundingClientRect().top];
        }"""
        start = line.evaluate(settle)
        page.set_viewport_size({"width": 1440, "height": 960})
        positions.append((start, line.evaluate(settle)))
    if positions[0] != positions[1]:
        raise AssertionError(
            f"Resize changed the scroll offset after a round trip: {positions}"
        )
    return {
        "widths": [1440, 1152, 1440],
        "samples": 25,
        "anchors_per_sample": 5,
        "resize": True,
    }


def measure(browser, dist: Path, rows: int, reader: str, operation: str):
    context = browser.new_context(
        viewport={"width": 1440, "height": 960}, service_workers="block"
    )
    errors = []

    def assets(route):
        request = urlsplit(route.request.url)
        path = (dist / request.path.removeprefix("/")).resolve()
        if request.hostname != "bench.invalid":
            errors.append(request.hostname)
            return route.abort()
        if (
            request.path.startswith("/assets/")
            and path.is_relative_to(dist)
            and path.is_file()
        ):
            return route.fulfill(path=path)
        if request.path in ("/p/kb/knowledge/documents", "/p/kb/builds/dtb-pull"):
            return route.fulfill(path=dist / "index.html")
        return route.fulfill(status=404, body="")

    try:
        context.route("**/*", assets)
        page = context.new_page()
        page.add_init_script(
            f'window.rows = {12 if operation == "project" else rows}; window.reader = "{reader}";'
            f"window.projectCount = {rows if operation == 'project' else 1};"
            f"window.anchors = {json.dumps(operation == 'anchors')};"
            f"window.shell = {json.dumps(operation == 'shell')};" + SETUP
        )
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto("https://bench.invalid/p/kb/knowledge/documents")
        page.wait_for_selector(f'[data-testid="zone-a-{reader}-article"]')
        if operation == "shell":
            result = check_shell(page)
        elif operation == "anchors":
            result = check_anchors(page)
        elif operation == "search":
            result = page.evaluate(MEASURE)
        else:
            result = measure_clicks(page, operation)
        if errors:
            raise RuntimeError(errors)
        return result
    finally:
        context.close()


def timing_summary(timings):
    before, after = map(median, timings)
    return {
        "samples": len(timings[0]),
        "baseline_ms": before,
        "candidate_ms": after,
        "speedup": before / after,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline_dist", type=Path)
    parser.add_argument("candidate_dist", type=Path)
    parser.add_argument("--lines", type=int, nargs="+", default=[12, 1500, 3000, 6000])
    parser.add_argument("--projects", type=int, nargs="+", default=[10, 100, 1000])
    parser.add_argument("--repeat", type=int, default=2)
    parser.add_argument("--reader", choices=["markdown", "raw"], default="markdown")
    parser.add_argument(
        "--operation",
        choices=["search", "select", "switch", "project", "shell", "anchors"],
        default="search",
    )
    args = parser.parse_args()
    if args.operation in ("switch", "anchors") and args.reader != "markdown":
        parser.error("Reader mode switching requires a Markdown document")
    if args.repeat < 1 or min(args.lines) < 3 or min(args.projects) < 2:
        parser.error(
            "At least one repetition, three lines and two projects are required"
        )
    builds = [args.baseline_dist.resolve(), args.candidate_dist.resolve()]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            if args.operation in ("shell", "anchors"):
                size = 450 if args.operation == "anchors" else 12
                for dist in builds:
                    print(
                        dist,
                        measure(browser, dist, size, args.reader, args.operation),
                        flush=True,
                    )
                return
            for rows in args.projects if args.operation == "project" else args.lines:
                timings = [[], []]
                for i in range(args.repeat):
                    for j in (i % 2, 1 - i % 2):
                        timings[j].extend(
                            measure(
                                browser, builds[j], rows, args.reader, args.operation
                            )
                        )
                summary = {
                    "chromium": browser.version,
                    "reader": args.reader,
                    "operation": args.operation,
                    "projects" if args.operation == "project" else "rows": rows,
                    **timing_summary(timings),
                }
                if args.operation == "switch":
                    # Each context retains seven full cycles, always starting in Markdown.
                    raw = [v[::2] for v in timings]
                    formatted = [v[1::2] for v in timings]
                    cycles = [
                        [x + y for x, y in zip(a, b, strict=True)]
                        for a, b in zip(raw, formatted)
                    ]
                    summary["to_raw"] = timing_summary(raw)
                    summary["to_markdown"] = timing_summary(formatted)
                    summary["round_trip"] = timing_summary(cycles)
                print(json.dumps(summary), flush=True)
        finally:
            browser.close()


if __name__ == "__main__":
    main()
