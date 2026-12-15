'use strict';

const assert = require('node:assert/strict');
const {test} = require('node:test');
const {setTimeout: wait} = require('node:timers/promises');
const {legacy, page} = require('./harness/frontend.cjs');

const FIRST = 'sched_0123456789ab';
const SCRIPT = 'sched_bcdef0123456';
const RUN = 'srun_0123456789abcdef';
const SESSION = '00000000-0000-4000-8000-000000000001';
const TRAE = '00000000-0000-4000-8000-000000000002';
const INTEGRATOR = '00000000-0000-4000-8000-000000000003';

function fixtureDocument() {
  class Element {
    constructor(tag) {
      this.tag = tag;
      this.children = [];
      this.value = '';
      this.dataset = {};
      this.attributes = new Map();
      this.listeners = new Map();
    }

    append(...children) {
      for (const child of children) {
        child.parent = this;
        this.children.push(child);
      }
    }

    remove() {
      if (this.parent) this.parent.children = this.parent.children.filter(child => child !== this);
    }

    replaceChildren(...children) {
      this.children = [];
      this.text = '';
      this.append(...children);
    }

    set textContent(text) { this.replaceChildren(); this.text = String(text); }
    get textContent() { return (this.text || '') + this.children.map(child => child.textContent).join(''); }
    get firstElementChild() { return this.children[0]; }
    get options() { return this.children; }
    setAttribute(key, value) { this.attributes.set(key, value); }
    getAttribute(key) { return this.attributes.get(key); }
    addEventListener(type, callback) { this.listeners.set(type, callback); }
    removeEventListener(type) { this.listeners.delete(type); }
    showModal() { this.open = true; }
    close() { this.open = false; }
    focus() { doc.activeElement = this; }
    contains(node) { return node === this || this.children.some(child => child.contains(node)); }
    matches(predicate) {
      return [...(predicate(this) ? [this] : []), ...this.children.flatMap(child => child.matches(predicate))];
    }

    querySelectorAll(selector) {
      assert.equal(selector, 'details[open]');
      return this.matches(node => node.tag === 'details' && node.open);
    }

    fire(type) {
      return this.listeners.get(type)?.({target: this, currentTarget: this, preventDefault() {}});
    }

    click() {
      assert.ok(!this.hidden && !this.disabled);
      return this.fire('click');
    }

    change(value) {
      this.value = value;
      this.fire('input');
      return this.fire('change');
    }
  }

  const doc = new Element('document');
  doc.body = new Element('body');
  doc.append(doc.body);
  doc.createElement = tag => new Element(tag);
  doc.createTextNode = text => Object.assign(new Element('text'), {text});
  doc.getElementById = id => doc.matches(node => node.id === id)[0] || null;
  for (const id of ['open-schedules', 'schedules-badge', 'session-schedule-btn', 'console-modal-root']) {
    doc.body.append(Object.assign(new Element('fixture'), {id}));
  }
  return doc;
}

async function fixture(t, {guest = false} = {}) {
  const {createSchedules} = await import('../web/src/schedules/index.js');
  const {createI18n} = await import('../web/src/i18n/index.js');
  const doc = fixtureDocument();
  const calls = [];
  const opened = [];
  const future = 2000000000;
  const common = {
    status: 'active', schedule_kind: 'interval', interval_seconds: 900, timezone: 'UTC',
    next_run_at: future, last_run_at: future - 900, last_run_status: 'failed',
    max_consecutive_failures: 3, misfire_policy: 'skip', misfire_grace_seconds: 300,
    overlap_policy: 'skip', notify_policy: 'on_trigger',
  };
  const jobs = [
    {...common, job_id: FIRST, name: '每日报告', target_kind: 'session_followup', consecutive_failures: 0,
      target_config: {session_id: SESSION, prompt: '查昨日数据'}},
    {...common, job_id: SCRIPT, name: '<script>alert(1)</script>', target_kind: 'script_check',
      status: 'paused_error', consecutive_failures: 3, last_error: '巡检超时',
      target_config: {script_type: 'py', timeout_seconds: 10, condition: 'stderr_regex', pattern: 'error', cwd: '/jobs'},
      script_content: 'print("hello")'},
  ];
  const runs = [{
    run_id: RUN, status: 'running', trigger_source: 'manual', scheduled_for: future, duration_ms: 2400,
    notify_status: 'sent', summary: '巡检输出', stdout_tail: '<b>stdout</b>', stderr_tail: 'stderr', target_session_id: SESSION,
  }];
  const summary = () => ({
    active: jobs.filter(job => job.status === 'active').length,
    paused_error: jobs.filter(job => job.status === 'paused_error').length,
  });
  const respond = (payload, status = 200) => ({ok: status < 400, status, json: async () => structuredClone(payload)});
  const net = {
    transport: {},
    async request(path, opts) {
      const data = opts.body ? JSON.parse(opts.body) : undefined;
      calls.push({path, data, ...opts});
      if (opts.method !== 'GET') assert.equal(opts.headers['Content-Type'], 'application/json');
      if (path === '/api/summary') return respond({schedules: summary()});
      if (path.startsWith('/api/projects')) return respond({projects: [{rootPath: '/jobs', name: '巡检项目'}]});
      if (path === '/api/teams/catalog') return respond({presets: [{id: 'preset', name: '研发梯队'}]});
      if (path === '/api/schedules/preview') {
        return data.cron_expr === 'invalid' ? respond({error: 'Cron 表达式必须包含 5 段'}, 400)
          : respond({next_runs: [{local_iso: '2033-05-18T03:33:20+00:00'}]});
      }
      if (path.endsWith('/cancel')) {
        runs[0].status = 'canceled';
        return respond({run: runs[0]});
      }
      const [base] = path.split('?');
      const [, , , id, action] = base.split('/');
      const job = jobs.find(item => item.job_id === id);
      if (action === 'runs') return respond({runs});
      if (action === 'run-now') return respond({run: runs[0], job}, 202);
      if (action === 'pause') job.status = 'paused';
      if (action === 'resume') job.status = 'active';
      if (action === 'delete') jobs.splice(jobs.indexOf(job), 1);
      if (action) return respond({job});
      if (opts.method === 'PUT') return respond({job: Object.assign(job, data)});
      if (opts.method === 'POST') return respond({job: data}, 201);
      if (job) return respond({job, next_runs: []});
      return respond({jobs, timezone: 'UTC', summary: summary()});
    },
  };
  const module = createSchedules({net, i18n: createI18n(), document: doc, previewDelay: 1});
  const tasks = [
    {session_id: SESSION, title: '可定时会话', provider: 'codex'},
    {session_id: TRAE, title: 'TRAE 会话', provider: 'trae'},
    {session_id: INTEGRATOR, title: '集成会话', is_repo_integrator: true},
  ];
  module.bindBoard({isGuest: () => guest, sessions: () => tasks, openSession: id => opened.push(id)});
  t.after(() => module.destroy());
  const $ = doc.getElementById;
  const find = predicate => doc.matches(predicate)[0];
  const button = (label, within = doc) => within.matches(node => node.tag === 'button' && node.textContent === label)[0];
  const field = name => find(node => node.name === name);
  const display = () => $('schedules-dialog')?.textContent || '';
  const poll = async predicate => {
    for (let i = 0; i < 40; i++) {
      if (predicate()) return;
      await wait(5);
    }
    assert.ok(predicate(), display());
  };
  return {module, doc, $, find, button, field, display, poll, calls, opened, tasks};
}

test('lists and filters jobs and applies the summary error badge', async t => {
  const f = await fixture(t);
  await f.poll(() => f.$('schedules-badge').dataset.tone === 'error');
  assert.equal(f.$('open-schedules').hidden, false);
  assert.equal(f.$('schedules-badge').textContent, '1');
  await f.$('open-schedules').click();
  assert.match(f.display(), /每日报告.*每 15 分钟.*下次触发.*2033-05-18/s);
  assert.match(f.display(), /异常熔断.*连续失败 3 次.*巡检超时/s);
  assert.match(f.display(), /<script>alert\(1\)<\/script>/);
  assert.equal(f.doc.matches(node => node.tag === 'script').length, 0);
  f.button('活跃').click();
  assert.doesNotMatch(f.display(), /巡检超时/);
  f.button('全部').click();
  f.field('session_filter').change(SESSION);
  assert.match(f.display(), /每日报告/);
  assert.doesNotMatch(f.display(), /巡检超时/);
});

test('presets, time previews and all three execution configurations submit the backend schema', async t => {
  const f = await fixture(t);
  await f.module.open({sessionId: SESSION});
  assert.equal(f.field('target_kind').value, 'session_followup');
  assert.equal(f.field('session_id').value, SESSION);
  assert.deepEqual(f.field('session_id').options.map(node => node.value), ['', SESSION]);
  f.field('name').change('定时测试');
  f.field('prompt').change('执行');
  f.button('5 分钟后').click();
  await f.poll(() => f.display().includes('2033-05-18'));
  let preview = f.calls.find(call => call.path.endsWith('/preview'));
  assert.ok(preview.data.run_at > 0);
  assert.equal(preview.data.count, 5);
  f.find(node => node.tag === 'form').fire('submit');
  const followup = f.calls.find(call => call.method === 'POST' && call.path === '/api/schedules').data;
  assert.deepEqual(followup.target_config, {session_id: SESSION, prompt: '执行'});
  await f.poll(() => f.display().includes('每日报告'));

  await f.module.open({sessionId: SESSION});
  f.field('name').change('定时测试');
  f.field('target_kind').change('new_session');
  f.field('host').change('claude');
  await f.poll(() => f.field('project').options.some(node => node.value === '/jobs'));
  await f.poll(() => f.field('team_id').options.some(node => node.value === 'preset'));
  f.field('project').change('/jobs');
  f.field('team_id').change('preset');
  f.field('launch_prompt').change('新会话提示');
  f.field('schedule_kind').change('cron');
  f.field('cron_expr').change('invalid');
  await f.poll(() => f.display().includes('Cron 表达式必须包含 5 段'));
  f.field('cron_preset').change('weekdays');
  await f.poll(() => f.calls.some(call => call.data?.cron_expr === '0 9 * * 1-5'));
  assert.equal(f.field('cron_expr').value, '0 9 * * 1-5');
  const form = f.find(node => node.tag === 'form');
  form.fire('submit');
  await f.poll(() => f.display().includes('每日报告'));
  const created = f.calls.filter(call => call.method === 'POST' && call.path === '/api/schedules').at(-1).data;
  assert.equal(created.cron_expr, '0 9 * * 1-5');
  assert.equal(created.target_config.host, 'claude');
  assert.equal(created.target_config.team_id, 'preset');
  assert.equal(created.target_config.cwd, '/jobs');
  assert.equal(created.target_config.prompt, '新会话提示');

  await f.module.open({sessionId: SESSION});
  f.field('name').change('异常联动');
  f.field('target_kind').change('script_check');
  f.field('script_type').change('py');
  f.field('script_content').change('print("ok")');
  f.field('condition').change('stdout_regex');
  f.field('pattern').change('ok');
  f.field('script_cwd').change('/jobs');
  f.field('escalate').checked = true;
  f.field('escalate').fire('change');
  f.field('escalate_prompt').change('跟进异常');
  f.field('schedule_kind').change('interval');
  f.field('interval_unit').change('minutes');
  f.field('interval').change('15');
  f.field('quiet_enabled').checked = true;
  f.field('quiet_enabled').fire('input');
  f.find(node => node.tag === 'form').fire('submit');
  const script = f.calls.filter(call => call.method === 'POST' && call.path === '/api/schedules').at(-1).data;
  assert.equal(script.interval_seconds, 900);
  assert.equal(script.misfire_policy, 'skip');
  assert.equal(script.misfire_grace_seconds, 300);
  assert.equal(script.notify_policy, 'on_trigger');
  assert.deepEqual(script.quiet_hours, {start: '23:00', end: '08:00', action: 'defer'});
  assert.equal(script.script_content, 'print("ok")');
  assert.equal(script.target_config.cwd, '/jobs');
  assert.deepEqual(script.target_config.escalate_target, {
    target_kind: 'session_followup', target_config: {session_id: SESSION, prompt: '跟进异常'},
  });
});

test('edits managed source and clears optional config via PUT', async t => {
  const f = await fixture(t);
  await f.module.open();
  const card = f.find(node => node.dataset.jobId === SCRIPT);
  f.button('编辑', card).click();
  await f.poll(() => !!f.field('script_content'));
  assert.equal(f.field('script_content').value, 'print("hello")');
  f.field('condition').change('exit_nonzero');
  f.field('script_cwd').change('');
  f.find(node => node.tag === 'form').fire('submit');
  const call = f.calls.find(call => call.method === 'PUT');
  assert.equal(call.path, '/api/schedules/' + SCRIPT);
  assert.equal(call.data.target_config.pattern, null);
  assert.equal(call.data.target_config.cwd, null);
  assert.equal(call.data.target_config.escalate_target, null);
  assert.equal(call.data.interval_seconds, undefined);
});

test('runs immediately, opens history, cancels a script, and jumps to the linked session', async t => {
  const f = await fixture(t);
  await f.module.open();
  f.button('立即试跑', f.find(node => node.dataset.jobId === SCRIPT)).click();
  await f.poll(() => f.display().includes('巡检输出'));
  assert.match(f.display(), /运行中.*手动试跑.*耗时 2.40 秒.*飞书回执 · 已发送/s);
  assert.equal(f.find(node => node.tag === 'pre').textContent, '<b>stdout</b>');
  f.button('取消运行').click();
  await f.poll(() => f.display().includes('已取消'));
  f.button('打开关联会话 →').click();
  assert.deepEqual(f.opened, [SESSION]);
  assert.equal(f.$('schedules-dialog'), null);
  for (const call of f.calls.filter(call => call.method === 'POST')) assert.equal(call.body, '{}');
  assert.ok(f.calls.some(call => call.path === `/api/schedules/runs/${RUN}/cancel`));
});

test('pauses and resumes then deletes after inline confirmation', async t => {
  const f = await fixture(t);
  await f.module.open();
  const card = () => f.find(node => node.dataset.jobId === FIRST);
  f.button('暂停', card()).click();
  await f.poll(() => card() && f.button('恢复', card()));
  f.button('恢复', card()).click();
  await f.poll(() => card() && f.button('暂停', card()));
  f.button('删除', card()).click();
  assert.equal(f.calls.filter(call => call.path.endsWith('/delete')).length, 0);
  f.button('取消', card()).click();
  f.button('删除', card()).click();
  f.button('确认删除', card()).click();
  await f.poll(() => !card() && f.display().includes('巡检超时'));
  assert.deepEqual(f.calls.filter(call => call.method === 'POST').map(call => [call.path.split('/').at(-1), call.body]),
    [['pause', '{}'], ['resume', '{}'], ['delete', '{}']]);
});

test('guards guests and ineligible sessions, and wires both mount points', async t => {
  const f = await fixture(t, {guest: true});
  f.module.syncSessionButton(f.tasks[0]);
  await f.module.open({sessionId: SESSION});
  assert.equal(f.$('open-schedules').hidden, true);
  assert.equal(f.$('session-schedule-btn').hidden, true);
  assert.equal(f.$('schedules-dialog'), null);
  assert.deepEqual(f.calls, []);

  const owner = await fixture(t);
  for (const [task, visible] of [[owner.tasks[0], true], [owner.tasks[1], false], [owner.tasks[2], false], [null, false]]) {
    owner.module.syncSessionButton(task);
    assert.equal(owner.$('session-schedule-btn').hidden, !visible);
  }
  assert.match(page(), /id="open-schedules"[^>]*aria-haspopup="dialog"/);
  assert.match(page(), /id="session-schedule-btn"[^>]*aria-haspopup="dialog"/);
  assert.match(legacy('draft-composer.js'), /\$\('session-schedule-btn'\)\.hidden=true/);
  assert.match(legacy('detail-bindings.js'), /schedules\.open\(\{sessionId:selected\}\)/);
});
