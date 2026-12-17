// Only a running case polls. A page with an answer or approval form stays untouched.
(function watch(live) {
    "use strict";
    if (!live) return;

    const link = live.querySelector("#progress-link");
    const url = link.pathname;
    const details = live.querySelector("details");
    const log = details.querySelector("pre");
    const latest = live.querySelector("#show-latest");
    const notice = live.querySelector("#progress-notice");
    const stop = live.querySelector("form");
    const key = "progress:" + url;
    let cursor = live.dataset.cursor;
    let pending;
    let timer, active = false, finished = false, delay = 3000;

    // Manual refresh should restore only the view, never business data or form values.
    // On reload Chromium may move a focused scroll container during teardown.
    // Take the visible position before that starts. Keep pagehide as a fallback.
    let leaving = false;
    function captureBeforeUnload() {
        remember();
        leaving = true;
    }
    function remember() {
        if (leaving) return;
        try {
            sessionStorage.setItem(key, JSON.stringify([live.dataset.run, details.open, log.scrollTop, window.scrollY]));
        } catch (_) { /* Storage may be disabled. */ }
    }
    try {
        const [run, open, top, y] = JSON.parse(sessionStorage.getItem(key) || "[]");
        if (run === live.dataset.run) {
            details.open = open;
            log.scrollTop = top;
            window.scrollTo(0, y);
        }
    } catch (_) { /* A fresh view is sufficient. */ }

    function show(node, text) {
        if (node.textContent !== text) node.textContent = text;
        node.hidden = !text;
    }
    function reading() {
        const selection = window.getSelection();
        return details.open && (log.scrollTop > 0 || (selection && !selection.isCollapsed && selection.containsNode(log, true)));
    }
    function flush() {
        if (pending === undefined) return;
        show(log, pending);
        pending = undefined;
        latest.hidden = true;
        log.scrollTop = 0;
    }
    latest.addEventListener("click", flush);
    details.addEventListener("toggle", () => { if (!details.open) flush(); });

    function update(data) {
        for (const node of live.querySelectorAll("[data-progress]")) {
            const name = node.dataset.progress;
            if (name !== "log") show(node, data.fields[name]);
        }
        if (stop) stop.hidden = !data.can_stop;
        if ("log" in data) {
            pending = data.log;
            cursor = data.cursor;
            if (reading()) latest.hidden = false;
            else flush();
        }
    }
    function finish() {
        finished = true;
        clearTimeout(timer);
        document.removeEventListener("visibilitychange", schedule);
        window.removeEventListener("beforeunload", captureBeforeUnload);
        window.removeEventListener("pagehide", remember);
        link.removeEventListener("click", refresh);
        if (stop) stop.hidden = true;
    }
    async function get(path, signal) {
        const response = await fetch(path, {cache: "no-store", signal});
        if (response.redirected || response.status === 401 || response.status === 403) {
            finish();
            show(notice, "登录已过期，请重新登录查看当前进度。");
            link.href = "/login?next=" + encodeURIComponent(url);
            link.textContent = "重新登录";
            return null;
        }
        if (!response.ok) throw new Error("Progress unavailable");
        return response;
    }
    async function nextView(signal) {
        if (stop) stop.hidden = true;
        if (reading()) {
            finish();
            show(live.querySelector('[data-progress="title"]'), "本轮已结束");
            show(live.querySelector('[data-progress="message"]'), "当前记录已保留，请查看下一步。");
            show(notice, "本轮已结束。点下方链接查看下一步。");
            link.textContent = "查看本轮结果或待办";
            return;
        }
        const response = await get(url, signal);
        if (!response) return;
        const page = new DOMParser().parseFromString(await response.text(), "text/html");
        const main = page.querySelector("main");
        if (!main) throw new Error("Missing case");
        finish();
        document.querySelector("main").replaceWith(main);
        // Another tab may have already started the next round.
        watch(main.querySelector("#case-live"));
    }
    async function poll() {
        if (active || finished || document.hidden) return;
        active = true;
        clearTimeout(timer);
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 30000);
        try {
            const response = await get(url + "/progress?seen=" + encodeURIComponent(cursor), controller.signal);
            if (!response) return;
            const data = await response.json();
            if (!data.running || data.run_id !== live.dataset.run) {
                await nextView(controller.signal);
                return;
            }
            update(data);
            show(notice, "");
            delay = 3000;
        } catch (_) {
            show(notice, "暂时无法获取进度，保留上次显示的内容，稍后自动重试。");
            delay = Math.min(delay * 2, 30000);
        } finally {
            clearTimeout(timeout);
            active = false;
            if (!finished && !document.hidden) timer = setTimeout(poll, delay);
        }
    }
    function refresh(event) {
        if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        poll();
    }
    function schedule() {
        clearTimeout(timer);
        if (!document.hidden) poll();
    }
    link.addEventListener("click", refresh);
    window.addEventListener("beforeunload", captureBeforeUnload);
    window.addEventListener("pageshow", () => { leaving = false; });
    window.addEventListener("pagehide", remember);
    document.addEventListener("visibilitychange", schedule);
    if (!document.hidden) timer = setTimeout(poll, delay);
})(document.getElementById("case-live"));
