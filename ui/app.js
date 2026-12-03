(function () {
  'use strict';

  const THEME_KEY = 'zero-theme';
  const themeBtn = document.getElementById('themeToggle');

  function syncThemeBtn() {
    const cur = document.documentElement.getAttribute('data-theme') || 'light';
    themeBtn.textContent = cur === 'dark' ? 'LIGHT' : 'DARK';
  }
  themeBtn.addEventListener('click', function () {
    const cur = document.documentElement.getAttribute('data-theme') || 'light';
    const next = cur === 'dark' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-theme', next);
    localStorage.setItem(THEME_KEY, next);
    syncThemeBtn();
  });
  syncThemeBtn();

  function el(tag, attrs, text) {
    const node = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        if (k === 'className') node.className = attrs[k];
        else node.setAttribute(k, attrs[k]);
      });
    }
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  async function apiGet(path) {
    const res = await fetch(path, { headers: { Accept: 'application/json' } });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
    return data;
  }

  async function apiPost(path, payload) {
    const res = await fetch(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
    return data;
  }

  async function loadSamples() {
    const data = await apiGet('/api/samples');
    document.getElementById('kvForbidden').textContent =
      data.forbidden_word_count + ' kw / ' + data.forbidden_fn_count + ' fn';

    const guardBtns = document.getElementById('guardPresetBtns');
    guardBtns.replaceChildren();
    data.guard_probes.slice(0, 4).forEach(function (p) {
      const b = el('button', { className: 'btn ghost sm', type: 'button' }, p.label);
      b.addEventListener('click', function () {
        document.getElementById('guardSql').value = p.sql;
        runGuard();
      });
      guardBtns.appendChild(b);
    });

    const scenBtns = document.getElementById('sampleScenarioBtns');
    scenBtns.replaceChildren();
    data.scenarios.forEach(function (s) {
      const b = el('button', { className: 'btn ghost sm', type: 'button' }, s.label);
      b.addEventListener('click', function () {
        document.getElementById('advQuery').value = s.query;
        document.getElementById('advSeqScan').value = s.seq_scan;
        document.getElementById('advLiveTup').value = s.n_live_tup;
        document.getElementById('advHasIdx').value = String(s.has_index);
        document.getElementById('advBeforeMs').value = s.before_ms;
        runAdvisor(false);
      });
      scenBtns.appendChild(b);
    });
  }

  async function runGuard() {
    const status = document.getElementById('guardStatus');
    const out = document.getElementById('guardOutput');
    const tagHost = document.getElementById('guardVerdictTag');
    status.textContent = 'CHECKING...';
    try {
      const res = await apiPost('/api/guard', { sql: document.getElementById('guardSql').value });
      tagHost.replaceChildren();
      tagHost.appendChild(el('span', { className: 'tag ' + (res.allowed ? 'ok' : 'bad') }, res.allowed ? 'ALLOWED' : 'REJECTED'));
      const lines = [
        'verdict   : ' + (res.allowed ? 'ALLOWED (single read-only SELECT)' : 'REJECTED (SqlRejected)'),
        'reason    : ' + (res.reason || 'passed all tokenizer & denylist checks'),
        'normalized: ' + (res.normalized || '(rejected)'),
        'code words: ' + (res.words && res.words.length ? res.words.join(', ') : '(none)'),
        'quoted ids: ' + (res.quoted && res.quoted.length ? res.quoted.join(', ') : '(none)'),
      ];
      out.textContent = lines.join('\n');
      status.textContent = res.allowed ? 'ALLOWED' : 'BLOCKED';
    } catch (err) {
      status.textContent = 'ERROR';
      out.textContent = 'Guard error: ' + err.message;
    }
  }

  async function runSuite() {
    const tbody = document.getElementById('suiteBody');
    const res = await apiPost('/api/guard', { run_suite: true });
    tbody.replaceChildren();
    let blocked = 0;
    let passed = 0;
    res.suite.forEach(function (item) {
      if (!item.allowed) blocked += 1;
      if (item.matched_expectation) passed += 1;
      const tr = el('tr');
      tr.appendChild(el('td', { className: 'mono-raw' }, item.label));
      tr.appendChild(el('td', { className: 'mono-raw' }, item.expected));
      const tdV = el('td');
      tdV.appendChild(el('span', { className: 'tag ' + (item.allowed ? 'ok' : 'bad') }, item.allowed ? 'ALLOW' : 'BLOCK'));
      tr.appendChild(tdV);
      tr.appendChild(el('td', { className: 'mute mono-raw' }, item.reason));
      tbody.appendChild(tr);
    });
    document.getElementById('kvBlocked').textContent = passed + '/' + res.suite.length + ' OK (' + blocked + ' blocked)';
  }

  async function runDdl() {
    const table = document.getElementById('ddlTable').value;
    const colsRaw = document.getElementById('ddlCols').value;
    const cols = colsRaw.split(',').map(function (s) { return s.trim(); }).filter(Boolean);
    const res = await apiPost('/api/ddl', { table: table, columns: cols });
    const out = document.getElementById('ddlOutput');
    if (res.valid) {
      out.textContent = 'VALID DDL\nindex_name: ' + res.index_name + '\nstatement : ' + res.ddl;
    } else {
      out.textContent = 'REJECTED BY TOOLS.PROPOSE_INDEX\nerror     : ' + res.error;
    }
  }

  async function runAdvisor(logToDb) {
    const status = document.getElementById('advisorStatus');
    const out = document.getElementById('advOutput');
    status.textContent = 'ANALYZING...';
    try {
      const payload = {
        query: document.getElementById('advQuery').value,
        seq_scan: Number(document.getElementById('advSeqScan').value),
        n_live_tup: Number(document.getElementById('advLiveTup').value),
        has_index: document.getElementById('advHasIdx').value === 'true',
        before_ms: Number(document.getElementById('advBeforeMs').value),
        auto_approve: document.getElementById('advApprove').value === 'true',
        log: Boolean(logToDb),
      };
      const res = await apiPost('/api/analyze', payload);
      const lines = [
        '1. sql_guard  : ' + (res.guard_allowed ? 'ALLOWED' : 'REJECTED — ' + res.guard_reason),
        '2. target     : table=' + (res.table || 'none') + ', column=' + (res.column || 'none'),
        '3. action     : ' + res.decision.action,
        '4. reasoning  : ' + res.decision.reasoning,
      ];
      if (res.proposed_ddl) lines.push('5. ddl        : ' + res.proposed_ddl);
      if (res.rewrite_note) lines.push('5. rewrite    : ' + res.rewrite_note);
      if (res.simulated_after_ms !== null && res.simulated_after_ms !== undefined) {
        lines.push('6. benchmark  : ' + res.before_ms.toFixed(2) + 'ms -> ' + res.simulated_after_ms.toFixed(2) + 'ms (offline estimate)');
      }
      if (res.logged) lines.push('7. sqlite log : RECORDED into session decision_log');
      out.textContent = lines.join('\n');
      status.textContent = res.logged ? 'LOGGED' : 'ANALYZED';
      if (res.logged) await loadDecisions();
    } catch (err) {
      status.textContent = 'ERROR';
      out.textContent = 'Advisor error: ' + err.message;
    }
  }

  async function loadDecisions() {
    const data = await apiGet('/api/decisions');
    document.getElementById('kvDecisions').textContent = String(data.decisions.length);
    const tbody = document.getElementById('decisionsBody');
    tbody.replaceChildren();
    data.decisions.forEach(function (d) {
      const tr = el('tr');
      tr.appendChild(el('td', { className: 'mono-raw' }, '#' + d.id));
      tr.appendChild(el('td', { className: 'mono-raw' }, d.action));
      tr.appendChild(el('td', { className: 'mono-raw' }, d.query));
      tr.appendChild(el('td', { className: 'mute' }, d.reasoning));
      let perf = '—';
      if (d.benchmark_before && d.benchmark_after) {
        perf = d.benchmark_before.mean_ms.toFixed(2) + 'ms -> ' + d.benchmark_after.mean_ms.toFixed(2) + 'ms';
      } else if (d.benchmark_before) {
        perf = d.benchmark_before.mean_ms.toFixed(2) + 'ms';
      }
      tr.appendChild(el('td', { className: 'mono-raw' }, perf));
      const tdS = el('td');
      let cls = 'tag';
      let lbl = 'RECORDED';
      if (d.rolled_back) { cls = 'tag bad'; lbl = 'ROLLED BACK'; }
      else if (d.action === 'skipped') { cls = 'tag bad'; lbl = 'SKIPPED'; }
      else if (d.approved) { cls = 'tag ok'; lbl = 'APPROVED'; }
      else if (d.action !== 'none') { cls = 'tag acc'; lbl = 'AWAITING'; }
      tdS.appendChild(el('span', { className: cls }, lbl));
      tr.appendChild(tdS);
      tbody.appendChild(tr);
    });
    document.getElementById('weeklyReport').textContent = data.weekly_report;
  }

  async function resetDecisions() {
    await apiPost('/api/decisions/reset', {});
    await loadDecisions();
  }

  document.getElementById('runGuardBtn').addEventListener('click', runGuard);
  document.getElementById('runSuiteBtn').addEventListener('click', runSuite);
  document.getElementById('runDdlBtn').addEventListener('click', runDdl);
  document.getElementById('evilDdlBtn').addEventListener('click', function () {
    document.getElementById('ddlTable').value = 'orders';
    document.getElementById('ddlCols').value = 'a); DROP TABLE orders; --';
    runDdl();
  });
  document.getElementById('runAdvBtn').addEventListener('click', function () { runAdvisor(false); });
  document.getElementById('logAdvBtn').addEventListener('click', function () { runAdvisor(true); });
  document.getElementById('resetLogBtn').addEventListener('click', resetDecisions);

  loadSamples().then(function () {
    runGuard();
    runSuite();
    runDdl();
    runAdvisor(false);
    loadDecisions();
  });
})();
