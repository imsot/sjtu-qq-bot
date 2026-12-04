// ==UserScript==
// @name         交大课表 · 给 QQ Bot 授权
// @namespace    qq-companion.sjtu
// @version      1.0.0
// @description  从教学信息服务网打开本机 QQ Bot 的官方 jAccount 课表授权。
// @match        https://i.sjtu.edu.cn/*
// @noframes
// @grant        GM_registerMenuCommand
// @grant        GM_openInTab
// ==/UserScript==

(() => {
    "use strict";

    GM_registerMenuCommand("给 QQ Bot 授权读取课表", () => {
        GM_openInTab("http://127.0.0.1:37220/start", { active: true, insert: true });
    });
})();
