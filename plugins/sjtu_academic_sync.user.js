// ==UserScript==
// @name         第二课堂 token 自动同步
// @namespace    sjtu-academic-sync
// @version      1.6
// @description  把 activity.sjtu.edu.cn 的登录 token 自动推给本机 QQ 机器人；token 过期时自动刷新页面换取新的（端口/密钥已预填）
// @match        https://activity.sjtu.edu.cn/*
// @run-at       document-idle
// @updateURL    http://127.0.0.1:__PORT__/sjtu_academic_sync.user.js
// @downloadURL  http://127.0.0.1:__PORT__/sjtu_academic_sync.user.js
// @grant        GM_xmlhttpRequest
// @grant        unsafeWindow
// @connect      127.0.0.1
// ==/UserScript==
(function () {
  'use strict';
  var PORT = __PORT__;
  var KEY  = '__KEY__';
  var ENDPOINT = 'http://127.0.0.1:' + PORT + '/token';
  var FP_COOKIE = 'sjtuSyncFp';   // 去重标记放这里(自己写的 cookie,存哈希)
  var FIX_COOKIE = 'sjtuSyncFix'; // 自动刷新的节流状态(次数.上次时间戳)
  var FIX_MAX_TRIES = 3;                 // 连续刷这么多次还拿不到新 token 就停手
  var FIX_COOLDOWN_MS = 10 * 60 * 1000;  // 两次自动刷新至少间隔 10 分钟
  var FIX_IDLE_MS = 10 * 60 * 1000;      // 页面可见但这么久没操作,也允许刷新
  var TAG = '[第二课堂同步] ';
  // 带 @grant 时脚本跑在沙箱里，用 unsafeWindow 才拿得到页面真正的 localStorage
  var W = (typeof unsafeWindow !== 'undefined') ? unsafeWindow : window;
  var warnedNoToken = false;
  var warnedFixFail = false;

  // 取所有可能可用的存储对象。带 @grant 时脚本跑在 Tampermonkey 的沙箱里，
  // 直接访问 localStorage 和 unsafeWindow.localStorage 哪个能用，跟 TM 版本和
  // 沙箱模式有关 —— 只试一种的话，失败时会静默读不到 token（表现为"脚本明明
  // 跑了却毫无反应"），所以四种全试。
  function stores() {
    var out = [];
    try { if (localStorage) { out.push(localStorage); } } catch (e) {}
    try { if (sessionStorage) { out.push(sessionStorage); } } catch (e) {}
    try { if (W.localStorage) { out.push(W.localStorage); } } catch (e) {}
    try { if (W.sessionStorage) { out.push(W.sessionStorage); } } catch (e) {}
    return out;
  }

  function doc() {
    try { return (W.document) || document; } catch (e) { return document; }
  }

  function readCookie(name) {
    try {
      var parts = (doc().cookie || '').split(';');
      for (var i = 0; i < parts.length; i++) {
        var eq = parts[i].indexOf('=');
        if (eq < 0) { continue; }
        if (parts[i].slice(0, eq).trim() !== name) { continue; }
        var v = parts[i].slice(eq + 1).trim();
        try { return decodeURIComponent(v); } catch (e) { return v; }
      }
    } catch (e) {}
    return '';
  }

  function findToken() {
    // 实测这个平台把 token 放在 **cookie** 里，不是 localStorage —— 这是靠自检
    // 把存储里的键名报回机器人日志才发现的（四种存储都只有 0~2 个键且没有
    // token，cookie 里有一个名为 IMPSA-Token 的）。所以 cookie 优先，存储兜底。
    var ck = readCookie('IMPSA-Token');
    if (ck) { return { token: ck, src: 'cookie' }; }
    var ss = stores();
    for (var i = 0; i < ss.length; i++) {
      try {
        var t = ss[i].getItem('IMPSA-Token');
        if (t) { return { token: t, src: '存储' + i }; }
      } catch (e) {}
    }
    return null;
  }

  // 去重标记：存 token 的短哈希，放在脚本自己写的 cookie 里。
  // 存哈希而不是 token 本身 —— 不能为了去重把凭证再抄一份到别处。
  function fp(t) {
    var h = 5381;
    for (var i = 0; i < t.length; i++) { h = ((h * 33) ^ t.charCodeAt(i)) | 0; }
    return 'h' + (h >>> 0).toString(36);
  }
  function getSentFp() { return readCookie(FP_COOKIE); }
  function setSentFp(v) {
    try { doc().cookie = FP_COOKIE + '=' + v + '; path=/; max-age=604800'; }
    catch (e) {}
  }

  // 解 JWT 的 exp(只读 payload,不验签)。解不出来就返回 0,让调用方别自作主张。
  function jwtExp(t) {
    try {
      var part = t.split('.')[1];
      if (!part) { return 0; }
      part = part.replace(/-/g, '+').replace(/_/g, '/');
      while (part.length % 4) { part += '='; }
      return JSON.parse(atob(part)).exp || 0;
    } catch (e) { return 0; }
  }

  function fixState() {
    var a = (readCookie(FIX_COOKIE) || '').split('.');
    return { n: parseInt(a[0], 10) || 0, t: parseInt(a[1], 10) || 0 };
  }
  function setFixState(n, t) {
    try {
      doc().cookie = FIX_COOKIE + '=' + n + '.' + t + '; path=/; max-age=604800';
    } catch (e) {}
  }

  // 记录用户最后一次操作的时间。自动刷新只在"人没在看/没在动"时才做。
  var lastActive = Date.now();
  ['mousemove', 'keydown', 'click', 'scroll', 'touchstart'].forEach(function (ev) {
    window.addEventListener(ev, function () { lastActive = Date.now(); }, true);
  });

  // token 过期就刷新页面,让前端重新走一遍 OAuth 换新的(登录态还在的话是静默的)。
  // 返回 true 表示已经触发刷新,调用方本轮不要再推旧 token 了。
  function maybeReloadForExpired() {
    var found = findToken();
    if (!found) { return false; }        // 压根没 token 是另一回事,不在这里处理
    var exp = jwtExp(found.token);
    if (!exp) { return false; }          // 解不出来就别乱刷
    var now = Date.now();
    if (now / 1000 < exp) {
      setFixState(0, 0);                 // token 有效,把重试计数清零
      return false;
    }
    // ---- 已过期 ----
    var st = fixState();
    if (st.n >= FIX_MAX_TRIES) {
      // 刷了好几次还是拿不到新的,基本是 jaccount 登录态也没了。
      // 必须停手:否则会变成无限刷新,把用户困在这一页上。
      if (!warnedFixFail) {
        warnedFixFail = true;
        console.warn(TAG + 'token 已过期,但连续 ' + st.n + ' 次自动刷新都没换到新的。'
          + '多半是 jaccount 登录态也失效了,需要你手动登录一次。已停止自动刷新。');
      }
      return false;
    }
    if (now - st.t < FIX_COOLDOWN_MS) { return false; }   // 节流

    // 这站是抢报名的:万一把正在填的报名表刷掉,比 token 过期严重得多。
    // 所以只在"页面在后台"或"前台但 FIX_IDLE_MS 内没人动"时才刷。
    var idle = now - lastActive > FIX_IDLE_MS;
    var hidden = false;
    try { hidden = !!doc().hidden; } catch (e) {}
    if (!hidden && !idle) {
      console.log(TAG + 'token 已过期,但你正在用这个页面,先不自动刷新(免得打断你)');
      return false;
    }

    setFixState(st.n + 1, now);
    console.log(TAG + 'token 已过期,自动刷新页面换取新 token(第 ' + (st.n + 1)
                + ' 次,' + (hidden ? '页面在后台' : '页面已空闲') + ')');
    try { location.reload(); } catch (e) { try { W.location.reload(); } catch (e2) {} }
    return true;
  }

  // 这行是排查用的：控制台里看到它，就说明脚本确实被 Tampermonkey 执行了
  console.log(TAG + '脚本已加载（端口 ' + PORT + '，可用存储 ' + stores().length + ' 种）');

  // 发一个请求给机器人。先走页面自己的 fetch；页面发不出去（浏览器会以
  // Private Network Access / mixed content 等理由拦截，且不给有用的错误信息）
  // 就换 GM_xmlhttpRequest —— 它由 Tampermonkey 扩展发出，不受这些限制。
  // cb(是否成功, 走的哪条通道, 失败原因)
  function send(payload, cb) {
    function gm() {
      if (typeof GM_xmlhttpRequest !== 'function') {
        cb(false, 'none', 'fetch 被浏览器拦了，且 GM_xmlhttpRequest 不可用');
        return;
      }
      GM_xmlhttpRequest({
        method: 'POST',
        url: ENDPOINT,
        headers: { 'Content-Type': 'application/json', 'X-Sync-Key': KEY },
        data: JSON.stringify(payload),
        onload: function (r) {
          var j = {};
          try { j = JSON.parse(r.responseText); } catch (e) {}
          cb(r.status === 200 && j.ok, 'GM',
             'HTTP ' + r.status + ' ' + (j.msg || ''));
        },
        onerror: function () {
          cb(false, 'GM', '连不上 127.0.0.1:' + PORT
             + '（机器人开着吗？端口对吗？发 #二课同步 核对）');
        },
        ontimeout: function () { cb(false, 'GM', '请求超时'); }
      });
    }
    fetch(ENDPOINT, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Sync-Key': KEY },
      body: JSON.stringify(payload)
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (j) {
        cb(r.ok && j.ok, 'fetch', 'HTTP ' + r.status + ' ' + (j.msg || ''));
      });
    }).catch(function () { gm(); });
  }

  // 自检上报：把脚本自身状态发回机器人，这样在机器人的日志里就能看到
  // "脚本跑没跑、读没读到 token、哪条通道能用"，不用让人去翻浏览器控制台。
  // 各存储里有多少键、有没有名字像 token 的键。**只报键名不报值** ——
  // 别把凭证写进机器人日志（那正是 #二课token 要脱敏的原因）。
  function storeReport() {
    var ss = stores(), out = [];
    for (var i = 0; i < ss.length; i++) {
      try {
        var names = Object.keys(ss[i]);
        var suspect = names.filter(function (n) {
          return /token|IMPSA|auth/i.test(n);
        });
        out.push(i + ':' + names.length + '键'
                 + (suspect.length ? '(疑似:' + suspect.slice(0, 3).join('|') + ')' : ''));
      } catch (e) { out.push(i + ':读不到'); }
    }
    return out.join(' ');
  }

  function cookieReport() {
    try {
      var ck = (W.document && W.document.cookie) || document.cookie || '';
      if (!ck) { return '空'; }
      var names = ck.split(';').map(function (s) { return s.split('=')[0].trim(); });
      var suspect = names.filter(function (n) {
        return /token|IMPSA|auth|session/i.test(n);
      });
      return names.length + '个'
             + (suspect.length ? '(疑似:' + suspect.join('|') + ')' : '');
    } catch (e) { return '读不到'; }
  }

  function ping() {
    var found = findToken();
    var detail = 'token=' + (found ? ('有' + found.token.length + '字符/源' + found.src)
                                   : '没有')
      + ' | 存储 ' + storeReport()
      + ' | cookie ' + cookieReport()
      + ' | gm=' + (typeof GM_xmlhttpRequest === 'function' ? '可用' : '不可用');
    send({ ping: detail }, function (ok, how, msg) {
      console.log(TAG + '自检：' + detail + ' -> '
                  + (ok ? ('已上报(' + how + ')') : ('上报失败(' + how + ' ' + msg + ')')));
    });
  }
  ping();

  function push(reason) {
    // 先看 token 是不是过期了 —— 过期就触发刷新换新的,本轮不要再推旧的
    if (maybeReloadForExpired()) { return; }
    var found = findToken();
    if (!found) {
      if (!warnedNoToken) {
        warnedNoToken = true;
        console.warn(TAG + 'cookie 和页面存储里都没找到 IMPSA-Token。'
          + '确认已登录 activity.sjtu.edu.cn；如果一直如此，告诉机器人主人。');
      }
      return;
    }
    var token = found.token;
    var mark = fp(token);
    if (getSentFp() === mark) { return; }   // 这个 token 已经推过了

    send({ token: token }, function (ok, how, msg) {
      if (ok) {
        setSentFp(mark);
        console.log(TAG + '✅ 已推送给机器人（' + reason + '，走 ' + how
                    + '，来源 ' + found.src + '）');
      } else {
        console.warn(TAG + '❌ 推送失败（' + reason + '，走 ' + how + '）：' + msg);
      }
    });
  }

  push('页面加载');
  // 登录是跳转后才写 token 的，另外页面开着时 token 也可能被刷新，所以多试几次
  [3, 10, 30, 60, 180].forEach(function (s) {
    setTimeout(function () { push('延时 ' + s + 's'); }, s * 1000);
  });
  setInterval(function () { push('定时'); }, 30 * 60 * 1000);
  document.addEventListener('visibilitychange', function () {
    if (!document.hidden) { push('回到页面'); }
  });
})();
