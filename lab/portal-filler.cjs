// 客户函证门户浏览器采集驱动：通过真实页面完成登录、逐页填报、核对、提交与查询。
// 业务动作只走页面；job.faults 仅用于演练故障注入（如登录过期），不作为业务入口。
// 每次运行使用全新浏览器上下文，不同客户、不同运行的浏览器状态互不混用。
// 用法：node lab/portal-filler.cjs <job.json>，结果以单行 JSON 写 stdout，证据写 evidence_dir。
const { chromium } = require('playwright');
const fs = require('fs');
const path = require('path');

const PORTAL_USER = 'operator';
const PORTAL_PASSWORD = 'local-demo';

function canonical(value) {
  if (Array.isArray(value)) return '[' + value.map(canonical).join(',') + ']';
  if (value && typeof value === 'object') {
    return '{' + Object.keys(value).sort().map(key => JSON.stringify(key) + ':' + canonical(value[key])).join(',') + '}';
  }
  return JSON.stringify(value === undefined ? null : value);
}

const job = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const evidenceDir = job.evidence_dir;
fs.mkdirSync(evidenceDir, { recursive: true });
const observations = [];
let shotSequence = 0;

function note(step, data) {
  observations.push({ step, at: new Date().toISOString(), ...data });
}

async function shot(page, name) {
  shotSequence += 1;
  const file = path.join(evidenceDir, String(shotSequence).padStart(2, '0') + '-' + name + '.png');
  await page.screenshot({ path: file, fullPage: true });
  note('screenshot', { name, file });
}

function flush() {
  fs.writeFileSync(path.join(evidenceDir, 'observations.json'), JSON.stringify(observations, null, 2));
}

async function login(page) {
  await page.locator('#user').fill(PORTAL_USER);
  await page.locator('#password').fill(PORTAL_PASSWORD);
  await page.locator('#login').click();
  await page.locator('#session').filter({ hasText: '已登录' }).waitFor();
  note('login', { session: (await page.locator('#session').textContent()).trim() });
}

async function fillRow(page, index, row) {
  const field = name => page.locator('[data-index="' + index + '"][data-field="' + name + '"]');
  await field('key').fill(row.key);
  await field('key').press('Tab');
  await field('currency').selectOption(row.currency);
  await field('amount').fill(row.amount);
  await field('amount').press('Tab');
  if (row.difference) {
    // 勾选差异后说明字段才可用，二者是联动字段。
    await field('difference').check();
    await field('reason').fill(row.reason);
    await field('reason').press('Tab');
  }
  note('row_filled', { index, key: row.key, currency: row.currency, amount: row.amount, difference: row.difference });
}

async function reviewAndVerify(page, application, expectedTotals) {
  await page.locator('#review').click();
  try {
    await page.waitForFunction(() => {
      const preview = document.getElementById('preview');
      const submit = document.getElementById('submit');
      return preview.textContent.trim().length > 0 && !submit.disabled;
    }, null, { timeout: 10000 });
  } catch (e) {
    return { ok: false, outcome: 'review_failed', message: 'portal review did not enable submission' };
  }
  const preview = JSON.parse(await page.locator('#preview').textContent());
  const displayed = {
    request_id: await page.locator('#request_id').inputValue(),
    party: await page.locator('#party').inputValue(),
    cutoff: await page.locator('#cutoff').inputValue(),
    source_digest: await page.locator('#source_digest').inputValue(),
  };
  note('review', { preview, displayed });
  const expectedHeader = {
    request_id: application.request_id,
    party: application.party,
    cutoff: application.cutoff,
    source_digest: application.source_digest,
  };
  if (canonical(displayed) !== canonical(expectedHeader)) {
    return { ok: false, outcome: 'preview_mismatch', message: 'displayed header differs', displayed };
  }
  if (canonical(preview.application) !== canonical(application)) {
    return { ok: false, outcome: 'preview_mismatch', message: 'displayed rows differ', displayed_application: preview.application };
  }
  if (canonical(preview.totals) !== canonical(expectedTotals)) {
    return { ok: false, outcome: 'totals_mismatch', message: 'displayed totals differ', displayed_totals: preview.totals };
  }
  return { ok: true, preview };
}

async function submitMode(page) {
  const application = job.application;
  await login(page);
  await page.locator('#request_id').fill(application.request_id);
  await page.locator('#party').selectOption(application.party);
  await page.locator('#cutoff').fill(application.cutoff);
  await page.locator('#source_digest').fill(application.source_digest);
  await page.locator('#source_digest').press('Tab');
  // 明细每页两条，逐页填报，不假设只有第一页可见。
  for (let index = 0; index < application.rows.length; index++) {
    if (index > 0) await page.locator('#add').click();
    const expectedPage = Math.floor(index / 2) + 1;
    await page.locator('#page').filter({ hasText: '第 ' + expectedPage + ' 页' }).waitFor();
    await fillRow(page, index, application.rows[index]);
    if (index % 2 === 1 || index === application.rows.length - 1) {
      await shot(page, 'filled-page-' + expectedPage);
    }
  }
  note('filled', { rows: application.rows.length });
  let review = await reviewAndVerify(page, application, job.expected_totals);
  if (!review.ok) {
    await shot(page, 'review-failed');
    return review;
  }
  await shot(page, 'review');
  if (job.faults && job.faults.expire_sessions_before_submit) {
    await page.evaluate(async () => {
      await fetch('/control', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ expire_sessions: true }),
      });
    });
    note('drill_fault', { kind: 'expire_sessions_before_submit' });
  }
  for (let attempt = 1; attempt <= 3; attempt++) {
    await page.locator('#submit').click();
    let text;
    try {
      await page.waitForFunction(
        () => document.getElementById('result').textContent.trim().length > 0,
        null,
        { timeout: 15000 }
      );
      text = (await page.locator('#result').textContent()).trim();
    } catch (e) {
      await shot(page, 'submit-no-result');
      return { ok: false, outcome: 'unknown', result_text: '提交后未等到页面结果', attempt };
    }
    note('submit_result', { attempt, text });
    await shot(page, 'submit-result-' + attempt);
    const matched = text.match(/^回执 (\S+) 摘要 ([0-9a-f]{64})$/);
    if (matched) {
      return { ok: true, outcome: 'submitted', receipt: matched[1], digest: matched[2], result_text: text, preview: review.preview };
    }
    if (text.includes('会话已失效')) {
      // 会话过期：服务端未保存本次提交，重新登录并重新核对后继续。
      note('session_expired', { attempt });
      await login(page);
      review = await reviewAndVerify(page, application, job.expected_totals);
      if (!review.ok) return review;
      continue;
    }
    if (/Failed to fetch|NetworkError|Load failed/i.test(text)) {
      // 响应丢失：提交可能已保存，结果不明，交由查询页核实。
      return { ok: false, outcome: 'unknown', result_text: text, attempt };
    }
    return { ok: false, outcome: 'rejected', result_text: text, attempt };
  }
  return { ok: false, outcome: 'unknown', result_text: '会话恢复次数用尽', attempt: 3 };
}

async function lookupMode(page) {
  await page.locator('#lookup_id').fill(job.request_id);
  await page.locator('#lookup').click();
  await page.waitForFunction(
    () => document.getElementById('receipt').textContent.trim().length > 0,
    null,
    { timeout: 15000 }
  );
  const lookup = JSON.parse(await page.locator('#receipt').textContent());
  note('lookup', lookup);
  await shot(page, 'lookup-result');
  return { ok: true, outcome: 'lookup', lookup };
}

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  try {
    const context = await browser.newContext();
    const page = await context.newPage();
    await page.goto(job.url, { waitUntil: 'load' });
    await page.locator('h1').filter({ hasText: '客户函证门户' }).waitFor();
    const result = job.mode === 'lookup' ? await lookupMode(page) : await submitMode(page);
    flush();
    process.stdout.write(JSON.stringify(result) + '\n');
  } finally {
    await browser.close();
  }
})().catch(e => {
  flush();
  process.stderr.write(String((e && e.stack) || e) + '\n');
  process.exit(1);
});
