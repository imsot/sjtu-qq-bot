// ==UserScript==
// @name         知途好课 token 自动同步
// @namespace    aihaoke-sync
// @version      1.0
// @description  把 sjtu.aihaoke.net 的登录 token 自动推给本机 QQ 机器人（端口/密钥已预填）
// @match        https://sjtu.aihaoke.net/*
// @run-at       document-idle
// @updateURL    http://127.0.0.1:__PORT__/aihaoke_sync.user.js
// @downloadURL  http://127.0.0.1:__PORT__/aihaoke_sync.user.js
// @grant        GM_xmlhttpRequest
// @grant        unsafeWindow
// @connect      127.0.0.1
// ==/UserScript==
(function () {
  'use strict';
  var PORT = __PORT__;
  var KEY  = '__KEY__';
  var ENDPOINT = 'http://127.0.0.1:' + PORT + '/token';
  var FPC = 'haokeSyncFp';        // 去重标记(存 token 的短哈希,不存 token 本身)
  var REPUSH_MS = 6 * 3600 * 1000; // 即使 token 没变,也每 6 小时重推一次(防机器人侧丢配置)
  var TAG = '[好课同步] ';
  // 带 @grant 时脚本跑在沙箱里,用 unsafeWindow 才拿得到页面真正的 fetch
  var W = (typeof unsafeWindow !== 'undefined') ? unsafeWindow : window;

  function readOwn(name) {
    var parts = (document.cookie || '').split(';');
    for (var i = 0; i < parts.length; i++) {
      var eq = parts[i].indexOf('=');
      if (eq > 0 && parts[i].slice(0, eq).trim() === name) {
        return parts[i].slice(eq + 1).trim();
      }
    }
    return '';
  }
  function writeOwn(name, val) {
    try {
      document.cookie = name + '=' + val + '; path=/; max-age=' + (30 * 86400) + '; SameSite=Lax';
    } catch (e) {}
  }
  function fp(t) {                       // djb2 短哈希:只为去重,不复制凭证
    var h = 5381;
    for (var i = 0; i < t.length; i++) { h = ((h * 33) ^ t.charCodeAt(i)) >>> 0; }
    return h.toString(16);
  }
  function uuid() {
    try { return crypto.randomUUID(); }
    catch (e) { return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, function (c) {
      var r = Math.random() * 16 | 0; return (c === 'x' ? r : (r & 0x3 | 0x8)).toString(16); }); }
  }

  // 在页面上下文里替调一次接口。关键就是 credentials:'include' ——
  // 浏览器会自动带上 HttpOnly 的 haoke-token，脚本自己读不到它。
  function fetchToken() {
    return W.fetch('/api/auth/queryCurrentUserInfo', {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json', 'X-Language': 'zh-CN' },
      body: JSON.stringify({ requestId: uuid() })
    }).then(function (r) { return r.json(); }).then(function (o) {
      var d = o && o.data;
      var t = d && d.token;
      return (typeof t === 'string' && t.length > 100) ? t : null;
    }).catch(function () { return null; });
  }

  // 推送。**只有机器人明确回 ok 才记去重标记** —— 否则机器人临时没在跑时,
  // 脚本会以为自己推过了,要等 REPUSH_MS(6 小时)才重试,白白多停摆半天。
  function push(token, note, onOk) {
    GM_xmlhttpRequest({
      method: 'POST',
      url: ENDPOINT,
      headers: { 'Content-Type': 'application/json', 'X-Sync-Key': KEY },
      data: JSON.stringify({ token: token, ping: TAG + note }),
      onload: function (r) {
        var ok = false;
        try { ok = !!(JSON.parse(r.responseText || '{}').ok); } catch (e) {}
        console.log(TAG + '推送结果 ' + r.status + ' ' + r.responseText);
        if (ok && onOk) { onOk(); }
      },
      onerror: function () {
        console.warn(TAG + '推送失败:机器人没在跑,或端口 ' + PORT + ' 不通(下次进页面会重试)');
      }
    });
  }

  function run() {
    fetchToken().then(function (token) {
      if (!token) {
        // 没拿到 token 说明当前没登录 —— 报一次自检,方便在机器人日志里看到原因。
        // 诊断信息走 ping 通道,不占服务端限频。
        push('', '没取到 token(未登录?)');
        return;
      }
      var now = Date.now();
      var cur = readOwn(FPC) || '';
      var parts = cur.split(':');
      var lastFp = parts[0] || '', lastAt = parseInt(parts[1] || '0', 10) || 0;
      var h = fp(token);
      if (h === lastFp && (now - lastAt) < REPUSH_MS) { return; }   // 没变且不久,跳过
      push(token, (h === lastFp ? '定期重推' : 'token 有变化') + ' 长度' + token.length,
           function () { writeOwn(FPC, h + ':' + Date.now()); });
    });
  }

  run();                                        // 进页面就来一次
  setInterval(function () { if (!document.hidden) { run(); } }, 30 * 60 * 1000);
})();
