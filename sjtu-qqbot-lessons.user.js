// ==UserScript==
// @name         交大课表 · 给 QQ Bot 授权
// @namespace    qq-companion.sjtu
// @version      1.2.0
// @description  用教学信息服务网当前登录状态，本地同步课表到 QQ Bot。
// @match        https://i.sjtu.edu.cn/*
// @grant        GM_registerMenuCommand
// @grant        GM_openInTab
// @grant        GM_getValue
// @grant        GM_setValue
// @run-at       document-idle
// ==/UserScript==

(() => {
    "use strict";

    const timetablePage = "/kbcx/xskbcx_cxXskbcxIndex.html";
    const filename = "sjtu_timetable.txt";
    const autumn2026 = "2026:3";
    const schoolChanges = new Map([
        ["2026-09-25", []], ["2026-09-26", []], ["2026-09-27", []],
        ["2026-10-01", []], ["2026-10-02", ["2026-09-20"]], ["2026-10-03", []],
        ["2026-10-04", []], ["2026-10-05", []], ["2026-10-06", ["2026-10-10"]],
        ["2026-10-07", []], ["2026-09-20", []], ["2026-10-10", []],
    ]);

    if (window === window.top) {
        GM_registerMenuCommand("打开个人课表并同步到 QQ Bot", () => {
            GM_openInTab(new URL(`${timetablePage}?gnmkdm=N2151`, location.origin).href, {
                active: true, insert: true,
            });
        });
        GM_registerMenuCommand("给 QQ Bot 授权读取课表", () => {
            GM_openInTab("http://127.0.0.1:37220/start", { active: true, insert: true });
        });
    }
    if (location.pathname !== timetablePage) return;

    async function requestTimetable(action, params) {
        let response;
        try {
            response = await fetch(`/kbcx/xskbcx_${action}.html?gnmkdm=N2151`, {
                method: "POST",
                credentials: "same-origin",
                redirect: "error",
                signal: AbortSignal.timeout(12000),
                headers: { "X-Requested-With": "XMLHttpRequest" },
                body: new URLSearchParams(params),
            });
        } catch {
            throw new Error("课表网页请求失败，请刷新个人课表页，确认已登录后重试。");
        }
        if (!response.ok || !(response.headers.get("content-type") || "").includes("json")) {
            throw new Error("课表网页未返回数据，请确认已登录并能看到个人课表。");
        }
        return response.json();
    }

    function teachingWeeks(value) {
        const weeks = new Set();
        const parts = String(value).normalize("NFKC").replace(/[–—~～至]/g, "-").split(/[,、;；]/);
        for (const part of parts) {
            const match = part.match(/^\s*(?:第\s*)?(\d+)\s*周?(?:\s*-\s*(?:第\s*)?(\d+)\s*周?)?\s*(?:\(\s*(单|双)\s*周?\s*\))?\s*$/);
            if (!match) throw new Error(`无法识别周次 ${value}`);
            const first = Number(match[1]);
            const last = Number(match[2] || match[1]);
            if (first < 1 || last < first || last > 30) throw new Error(`周次超出范围 ${value}`);
            for (let week = first; week <= last; week++) {
                if (!match[3] || week % 2 === Number(match[3] === "单")) weeks.add(week);
            }
        }
        return weeks;
    }

    function clock(value) {
        const match = String(value ?? "").trim().match(/^(\d{1,2}):?(\d{2})(?::\d{2})?$/);
        if (!match || Number(match[1]) > 23 || Number(match[2]) > 59) return "";
        return `${match[1].padStart(2, "0")}:${match[2]}`;
    }

    function dateInWeek(firstMonday, week, weekday) {
        const date = new Date(`${firstMonday}T00:00:00Z`);
        date.setUTCDate(date.getUTCDate() + (week - 1) * 7 + weekday - 1);
        return date.toISOString().slice(0, 10);
    }

    function textField(value) {
        return String(value ?? "").replaceAll("|", "｜").replace(/\s+/g, " ").trim();
    }

    function termChanges(term, monday) {
        const overrides = GM_getValue("changes:" + term + ":" + monday, null);
        if (overrides) return new Map(overrides);
        return term === autumn2026 && monday === "2026-09-14" ? schoolChanges : new Map();
    }

    async function readClasses(xnm, xqm, firstMonday) {
        const term = { xnm, xqm };
        const changes = termChanges(xnm + ":" + xqm, firstMonday);
        const timetable = await requestTimetable("cxXsgrkb", {
            ...term, kzlx: "ck", xsdm: "", kclbdm: "", kclxdm: "",
        });
        if (!Array.isArray(timetable?.kbList)) throw new Error("未识别到个人课表，请重新登录后重试。");
        const meetings = timetable.kbList.filter(course => course.zcd && (course.jcs || course.jc));
        const omitted = timetable.kbList.length - meetings.length;
        const campuses = new Set(meetings.map(course => course.xqh_id).filter(Boolean).map(String));
        const defaultCampus = campuses.size === 1 ? [...campuses][0] : "02";
        const schedules = new Map();
        for (const campus of new Set(meetings.map(course => String(course.xqh_id || defaultCampus)))) {
            const periods = await requestTimetable("cxRjc", { ...term, xqh_id: campus });
            if (!Array.isArray(periods) || !periods.length) throw new Error("学校没有返回有效的节次时间。");
            schedules.set(campus, new Map(periods.map(period => [Number(period.jcmc), period])));
        }
        const rows = new Set();
        for (const course of meetings) {
            const periods = String(course.jcs || course.jc).match(/\d+/g)?.map(Number) || [];
            const day = Number(course.xqj);
            const name = textField(course.kcmc);
            const schedule = schedules.get(String(course.xqh_id || defaultCampus));
            const start = clock(schedule.get(periods[0])?.qssj);
            const end = clock(schedule.get(periods.at(-1))?.jssj);
            if (!name || !Number.isInteger(day) || day < 1 || day > 7 || !start || !end || end <= start) {
                throw new Error(`课表缺少可识别的上课时间（${name || "未命名课程"}），请核对网页课表。`);
            }
            const room = [textField(course.xqmc), textField(course.cdmc)].filter(Boolean).join(" ");
            for (const week of teachingWeeks(course.zcd)) {
                const date = dateInWeek(firstMonday, week, day);
                const dates = changes.get(date) ?? [date];
                for (const classDate of dates) rows.add([classDate, start, end, name, room].join(" | "));
            }
        }
        if (!rows.size) throw new Error("这个学期没有可同步的排课，请核对学年和学期。");
        return { rows: [...rows].sort(), omitted };
    }

    function downloadTimetable(data) {
        const link = document.createElement("a");
        link.href = URL.createObjectURL(new Blob([data], { type: "text/plain;charset=utf-8" }));
        link.download = filename;
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    }

    const controls = document.createElement("div");
    controls.style.cssText = "position:fixed;bottom:16px;right:16px;z-index:10000;padding:10px 12px;"
        + "border:1px solid #ccc;border-radius:8px;background:#fff;color:#222;max-width:340px";
    const dateLabel = document.createElement("label");
    dateLabel.textContent = "第一教学周周一 ";
    const firstMonday = document.createElement("input");
    firstMonday.type = "date";
    dateLabel.append(firstMonday);
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = "同步课表到 QQ Bot";
    button.style.marginLeft = "8px";
    const status = document.createElement("div");
    status.setAttribute("role", "status");
    controls.append(dateLabel, button, status);
    document.body.append(controls);

    const getTerm = () => [document.querySelector("#xnm")?.value, document.querySelector("#xqm")?.value];
    function fillFirstMonday() {
        const key = getTerm().join(":");
        firstMonday.value = GM_getValue(`firstMonday:${key}`, key === autumn2026 ? "2026-09-14" : "");
    }
    GM_registerMenuCommand("设置当前学期调休", () => {
        const monday = firstMonday.value;
        if (!monday) return alert("请先选择学期和第一教学周周一。");
        const term = getTerm().join(":");
        const input = prompt("每行填写原日期=调至日期，停课留空。补课日原有课需另设停课。输入 default 恢复默认。",
            [...termChanges(term, monday)].map(([day, dates]) => day + "=" + dates.join(",")).join("\n"));
        if (input == null) return;
        const key = "changes:" + term + ":" + monday;
        if (input.trim() === "default") return GM_setValue(key, null);
        const changes = [];
        for (const line of input.split(/\r?\n/).filter(s => s.trim())) {
            const pair = line.split("=").map(s => s.trim());
            if (pair.length !== 2) return alert("请用等号分隔日期。");
            const days = pair[1] ? pair[1].split(",").map(s => s.trim()) : [];
            for (const d of [pair[0], ...days]) {
                if (!/^\d{4}-\d{2}-\d{2}$/.test(d) || !Number.isFinite(Date.parse(d)) ||
                    new Date(d).toISOString().slice(0, 10) !== d) return alert("无效日期 " + d);
            }
            changes.push([pair[0], days]);
        }
        GM_setValue(key, changes);
        status.textContent = "调休规则已保存，请重新同步课表。";
    });
    fillFirstMonday();
    document.addEventListener("change", event => {
        if (["xnm", "xqm"].includes(event.target.id)) fillFirstMonday();
    });

    button.addEventListener("click", async () => {
        const [xnm, xqm] = getTerm();
        const date = firstMonday.value;
        if (!xnm || !xqm || !date || new Date(`${date}T00:00:00Z`).getUTCDay() !== 1) {
            status.textContent = "请先选择学年和学期，并填写校历上第一教学周的周一。";
            return;
        }
        button.disabled = true;
        try {
            let handle;
            if (typeof window.showSaveFilePicker === "function") {
                status.textContent = "请选择 QQ Bot 的 data 文件夹。";
                try {
                    handle = await window.showSaveFilePicker({
                        id: "qqbot-sjtu-timetable",
                        suggestedName: filename,
                        types: [{ description: "本地课表", accept: { "text/plain": [".txt"] } }],
                    });
                } catch (error) {
                    if (error.name !== "SecurityError") throw error;
                }
                if (handle && handle.name !== filename) throw new Error(`请以 ${filename} 为文件名保存。`);
            }
            status.textContent = "正在读取个人课表…";
            const { rows, omitted } = await readClasses(xnm, xqm, date);
            const data = rows.join("\n") + "\n";
            const note = omitted ? `，另有 ${omitted} 条没有固定排课时间` : "";
            if (handle) {
                const writable = await handle.createWritable();
                try {
                    await writable.write(data);
                    await writable.close();
                } catch (error) {
                    await writable.abort().catch(() => {});
                    throw error;
                }
                status.textContent = `已保存 ${rows.length} 次上课安排${note}。`;
            } else {
                downloadTimetable(data);
                status.textContent = `已导出 ${rows.length} 次上课安排${note}，请存到 QQ Bot 的 data 文件夹。`;
            }
            GM_setValue(`firstMonday:${xnm}:${xqm}`, date);
        } catch (error) {
            status.textContent = error.name === "AbortError" ? "已取消。" : error.message || "同步失败，请重试。";
        } finally {
            button.disabled = false;
        }
    });
})();
