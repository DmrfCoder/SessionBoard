'use strict';

const assert = require('node:assert/strict');
const {test} = require('node:test');
const vm = require('node:vm');
const {setTimeout: wait} = require('node:timers/promises');
const {legacy, page} = require('./harness/frontend.cjs');

const FIRST = 'sched_0123456789ab';
const SCRIPT = 'sched_bcdef0123456';
const WATCH = 'sched_abcdef012345';
const PRIOR = 'sched_ffffffffffff';
const ROOT = 'watch_0123456789ab';
const UNSAFE = '<img src=x onerror=alert(1)>';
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

    set innerHTML(value) { assert.ok(!value.includes(UNSAFE), 'unsafe content reached an HTML sink'); }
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
      if (selector === '.async-watch-check-history') return this.matches(node => node.className === 'async-watch-check-history');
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
  for (const id of ['open-schedules', 'schedules-badge', 'session-schedule-btn', 'detail-watches', 'console-modal-root']) {
    doc.body.append(Object.assign(new Element('fixture'), {id}));
  }
  return doc;
}

async function fixture(t, {guest = false, withWatches = false, locale = 'zh-CN'} = {}) {
  const {createSchedules} = await import('../web/src/schedules/index.js');
  const {createI18n, ZH_CN} = await import('../web/src/i18n/index.js');
  const {EN_US} = await import('../web/src/i18n/en-US.js');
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
  if (withWatches) {
    const watch = {...common, job_id: WATCH, name: UNSAFE, root_run_id: ROOT,
      target_kind: 'script_check', job_kind: 'async_watch', created_by_session_id: SESSION,
      created_at: 2, expires_at: future, max_wakeups: 6, wakeup_count: 0, interval_seconds: 120,
      target_config: {escalate_target: {target_config: {session_id: SESSION}}},
      watch_meta: {stage: '阶段 B', external_ids: [UNSAFE, 'B2', 'B3', 'B4', 'B5'],
        check_count: 7, last_check_excerpt: UNSAFE, paused_reason: UNSAFE}};
    jobs.push(watch, {...watch, job_id: PRIOR, name: '第一阶段', created_at: 1, status: 'completed',
      wakeup_count: 1, watch_meta: {stage: '阶段 A'}});
  }
  const runs = [{
    run_id: RUN, status: 'running', trigger_source: 'manual', scheduled_for: future, duration_ms: 2400,
    notify_status: 'sent', summary: '巡检输出', stdout_tail: '<b>stdout</b>', stderr_tail: 'stderr', target_session_id: SESSION,
  }];
  const summary = () => ({
    active: jobs.filter(job => job.status === 'active').length,
    paused_error: jobs.filter(job => job.status === 'paused_error').length,
    watching: jobs.filter(job => job.status === 'active' && job.job_kind === 'async_watch').length,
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
      const query = new URLSearchParams(path.split('?')[1]);
      if (query.has('root_run_id')) assert.equal(query.get('root_run_id'), ROOT);
      const matching = jobs.filter(job => (!query.has('job_kind') || job.job_kind === query.get('job_kind')) &&
        (!query.has('root_run_id') || job.root_run_id === query.get('root_run_id')));
      return respond({jobs: matching, timezone: 'UTC', summary: summary()});
    },
  };
  const module = createSchedules({net, i18n: createI18n({locale, locales: {'zh-CN': ZH_CN, 'en-US': EN_US}}), document: doc, previewDelay: 1});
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
  const watchTask = () => ({...tasks[0], async_watches: jobs.filter(job =>
    job.job_kind === 'async_watch' && job.status !== 'completed').map(job => ({
    ...job, ...job.watch_meta, watch_meta: undefined, mode: 'predicate', chain_wakeups: 2,
  }))});
  return {module, doc, $, find, button, field, display, poll, calls, opened, tasks, jobs, watchTask};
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

test('shows task kinds, watch details and stages in a focused chain, and clears the filter', async t => {
  const f = await fixture(t, {withWatches: true});
  f.tasks[0] = f.watchTask();
  await f.poll(() => f.$('open-schedules').title.includes('守望中 1'));
  await f.module.open();
  assert.match(f.display(), /每日报告定时任务/);
  assert.match(f.display(), /异步守望.*阶段 B.*已查 7 次 · 唤醒 2\/6 · 距超时/s);
  const drawerCard = f.find(node => node.dataset.jobId === WATCH);
  assert.doesNotMatch(drawerCard.matches(node => node.className === 'async-watch-progress')[0].textContent, /每 2 分钟检查/);
  assert.equal(f.find(node => node.dataset.jobId === WATCH).textContent.includes(UNSAFE), true);
  assert.equal(f.doc.matches(node => node.tag === 'img').length, 0);

  await f.button('查看链路', f.find(node => node.dataset.jobId === WATCH)).click();
  const url = new URL(f.calls.at(-1).path, 'https://tower.test');
  assert.equal(url.searchParams.get('root_run_id'), ROOT);
  assert.equal(url.searchParams.get('job_kind'), 'async_watch');
  assert.match(f.display(), /守望链路.*阶段 A.*阶段 B/s);
  assert.doesNotMatch(f.display(), /每日报告/);
  await f.button('查看全部').click();
  assert.match(f.display(), /每日报告/);
  assert.equal(f.calls.at(-1).path, '/api/schedules');
});

test('renders both session-row watch badges while keeping the title and time on their own line', () => {
  const doc = fixtureDocument();
  const scope = vm.createContext({
    document: doc, selected: SESSION, boardPath: path => path, cleanTaskTitle: task => task.title,
    dateTime: {format: () => '12:00'}, latestServerMessageMs: () => 0, STALE_RUNNING_SECONDS: 180,
    activeSubagentsOf: () => [], hostIcon: () => doc.createElement('i'),
  });
  vm.runInContext(legacy('task-row.js'), scope);
  const make = (status, statuses) => scope.taskRow({
    session_id: SESSION, status, status_pending: true, title: '任务标题',
    async_watches: statuses.map(status => ({status, check_count: 3, external_ids: [UNSAFE]})),
  });
  const active = make('idle', ['active', 'paused']);
  assert.equal(active.children[0].textContent, '任务标题12:00');
  const badge = active.matches(node => node.textContent === '守望中' && node.tag === 'span')[0];
  assert.equal(badge.dataset.tone, 'watching');
  assert.equal(badge.title, '已查 3 次 · 1 个外部任务');
  assert.doesNotMatch(make('running', ['active', 'paused']).textContent, /守望/);
  assert.match(make('idle', ['paused', 'paused_error']).textContent, /守望已暂停/);
  assert.doesNotMatch(make('idle', []).textContent, /守望/);
  assert.match(legacy('task-list.js'), /JSON\.stringify\(taskWatchBadge\(x\)\)/);

  const reply = scope.taskRow({
    session_id: SESSION, status: 'completed', title: '人工追问回复', unread: true,
    async_watches: [{status: 'active'}], last_activity_at: 1,
  });
  assert.equal(reply.matches(node => node.className === 'unread-dot').length, 1);
  assert.match(reply.textContent, /守望中/);
  assert.equal(reply.matches(node => node.className?.startsWith('spin-dot')).length, 0);
});

test('relay details distinguish the next check from the expiry and omit paused countdowns', async t => {
  const f = await fixture(t);
  const now = Date.now() / 1000;
  const watch = {job_id: WATCH, name: '复查', mode: 'relay', status: 'active',
    next_run_at: now + 8 * 60, expires_at: now + 4 * 3600, check_count: 0, max_wakeups: 6, chain_wakeups: 0};
  const task = () => ({...f.tasks[0], async_watches: [{...watch}]});
  const progress = () => f.$('detail-watches').matches(node => node.className === 'async-watch-progress')[0];
  f.module.syncSessionWatches(task());
  assert.equal(progress().textContent, '8m 后复查 · 已查 0 次 · 唤醒 0/6 · 距超时 4h');
  assert.equal(progress().title, '到达复查时间后自动唤醒会话；「距超时」仅表示本链路最长等待上限');
  watch.next_run_at = Date.now() / 1000 + 30;
  f.module.syncSessionWatches(task());
  assert.match(progress().textContent, /^30s 后复查/);
  watch.next_run_at = now - 1;
  watch.expires_at = now - 1;
  f.module.syncSessionWatches(task());
  assert.equal(progress().textContent, '即将复查 · 已查 0 次 · 唤醒 0/6 · 已到超时上限');
  watch.status = 'paused';
  f.module.syncSessionWatches(task());
  assert.doesNotMatch(progress().textContent, /后复查|即将复查/);
  watch.interval_seconds = 30;
  f.module.syncSessionWatches(task());
  assert.match(progress().textContent, /^每 30 秒检查/);
});

test('renders and updates detail watches with safe text and all four actions', async t => {
  const f = await fixture(t, {withWatches: true});
  const detail = f.$('detail-watches');
  const watch = () => f.jobs.find(job => job.job_id === WATCH);
  let refreshes = 0;
  const refresh = () => {
    refreshes++;
    f.module.syncSessionWatches(f.watchTask(), refresh);
  };
  f.module.syncSessionWatches(f.watchTask(), refresh);
  assert.equal(detail.hidden, false);
  assert.match(detail.textContent, /条件守望守望中阶段 B.*另有 1 个B5.*每 2 分钟检查 · 已查 7 次 · 唤醒 2\/6 · 距超时/s);
  assert.equal(detail.matches(node => node.className === 'async-watch-progress')[0].title,
    '满足条件后会立刻唤醒会话并结束守望；「距超时」仅表示最长等待上限');
  assert.equal(detail.matches(node => node.tag === 'img').length, 0);
  assert.equal(detail.matches(node => node.tag === 'strong')[0].textContent, UNSAFE);
  assert.match(page(), /<\/header><section class="detail-watches" id="detail-watches"/);
  assert.match(legacy('task-view.js'), /syncSessionWatches\?\.\(draft\?null:task/);
  f.module.syncSessionWatches(f.tasks[1], refresh);
  assert.equal(detail.hidden, true);
  assert.equal(detail.textContent, '');
  f.module.syncSessionWatches(f.watchTask(), refresh);
  await f.button('立即复查', detail).click();
  assert.equal(refreshes, 1);

  const observed = f.watchTask();
  observed.async_watches[0].mode = 'observe';
  f.module.syncSessionWatches(observed, refresh);
  assert.match(detail.textContent, /状态观测/);
  watch().last_error = 'SyntaxError: bad probe';
  watch().consecutive_failures = 2;
  f.module.syncSessionWatches(f.watchTask(), refresh);
  assert.match(detail.textContent, /探针异常（连续 2 次）：SyntaxError: bad probe/);
  watch().status = 'paused_error';
  f.module.syncSessionWatches(f.watchTask(), refresh);
  assert.match(detail.textContent, /探针异常/);
  assert.equal(detail.matches(node => node.className === 'detail-watch-card')[0].dataset.tone, 'error');
  assert.equal(detail.matches(node => node.className === 'async-watch-excerpt')[0].textContent, 'SyntaxError: bad probe');
  assert.ok(detail.matches(node => node.className === 'async-watch-tag' && node.dataset.tone === 'error').length);
  watch().last_error = null;
  watch().consecutive_failures = 0;
  watch().status = 'paused';
  f.module.syncSessionWatches(f.watchTask(), refresh);
  assert.match(detail.textContent, /已暂停/);
  assert.equal(detail.matches(node => node.className === 'async-watch-excerpt')[0].textContent, UNSAFE);
  await f.button('恢复守望', detail).click();
  assert.equal(refreshes, 2);
  assert.ok(f.button('立即复查', detail));

  await f.button('查看链路', detail).click();
  assert.ok(f.calls.some(call => call.path.includes(`root_run_id=${ROOT}`)));
  f.module.close();
  watch().root_run_id = null;
  f.module.syncSessionWatches(f.watchTask(), refresh);
  await f.button('查看链路', detail).click();
  assert.equal(f.field('session_filter').value, SESSION);
  assert.equal(f.calls.at(-1).path, '/api/schedules?job_kind=async_watch');
  f.module.close();
  await f.button('取消守望', detail).click();
  assert.equal(refreshes, 3);
  assert.equal(detail.hidden, true);
  assert.deepEqual(f.calls.filter(call => call.method === 'POST').map(call => [call.path, call.body]),
    ['run-now', 'resume', 'delete'].map(action => [`/api/schedules/${WATCH}/${action}`, '{}']));

  const guest = await fixture(t, {guest: true, withWatches: true});
  guest.module.syncSessionWatches(guest.watchTask(), () => assert.fail('guest refresh'));
  assert.equal(guest.$('detail-watches').hidden, true);
  assert.deepEqual(guest.calls, []);
});

for (const [reason, badge] of [
  ['limit_expired', '已达上限·待续期'],
  ['limit_wakeups', '唤醒用尽·待续期'],
  ['limit_stalled', '连续无进展·已熔断'],
]) test(`limit pause ${reason} offers extension in detail and list`, async t => {
  const f = await fixture(t, {withWatches: true});
  const watch = f.jobs.find(job => job.job_id === WATCH);
  watch.status = 'paused';
  watch.watch_meta.paused_by = reason;
  const detail = f.$('detail-watches');
  let refreshed = 0;
  f.module.syncSessionWatches({...f.tasks[0], async_watches: [watch]}, () => { refreshed++; });
  assert.match(detail.textContent, new RegExp(badge));
  assert.equal(detail.matches(n => n.className === 'async-watch-tag' && n.textContent === badge)[0].dataset.tone, 'warning');
  assert.equal(f.button('恢复守望', detail), undefined);
  assert.ok(f.button('结束守望', detail));
  assert.ok(f.button('查看链路', detail));
  const button = f.button('续期继续 (+4h)', detail);
  const pending = button.click();
  assert.equal(button.disabled, true);
  await pending;
  assert.equal(refreshed, 1);
  let call = f.calls.find(c => c.path === `/api/schedules/${WATCH}/extend`);
  assert.equal(call.method, 'POST');
  assert.deepEqual(call.data, {});
  await f.module.open({rootRunId: ROOT, jobKind: 'async_watch'});
  const card = f.find(n => n.dataset.jobId === WATCH);
  assert.match(card.textContent, new RegExp(badge));
  assert.equal(f.button('恢复守望', card), undefined);
  assert.ok(f.button('查看链路', card));
  assert.ok(f.button('结束守望', card));
  await f.button('续期继续 (+4h)', card).click();
  assert.equal(f.calls.filter(c => c.path === `/api/schedules/${WATCH}/extend`).length, 2);
});

test('active watches extend with an empty body on both surfaces and show both deadlines', async t => {
  const f = await fixture(t, {withWatches: true});
  const watch = f.jobs.find(job => job.job_id === WATCH);
  watch.expires_at = Date.now() / 1000 + 3600;
  watch.chain_expires_at = watch.expires_at + 14400;
  const detail = f.$('detail-watches');
  f.module.syncSessionWatches(f.watchTask());
  const progress = () => detail.matches(n => n.className === 'async-watch-progress')[0].textContent;
  assert.match(progress(), /本段距上限 1h · 整链上限 5h/);
  await f.button('加时 +4h', detail).click();
  await f.module.open();
  const card = f.find(n => n.dataset.jobId === WATCH);
  assert.match(card.textContent, /本段距上限 1h · 整链上限 5h/);
  await f.button('加时 +4h', card).click();
  const calls = f.calls.filter(c => c.path === `/api/schedules/${WATCH}/extend`);
  assert.equal(calls.length, 2);
  for (const call of calls) { assert.equal(call.method, 'POST'); assert.deepEqual(call.data, {}); }
  watch.expires_at = Date.now() / 1000 - 1;
  watch.chain_expires_at = watch.expires_at + 7200;
  f.module.syncSessionWatches(f.watchTask());
  assert.match(progress(), /本段已达上限 · 整链上限 2h/);
  watch.chain_expires_at = watch.expires_at + 60;
  f.module.syncSessionWatches(f.watchTask());
  assert.doesNotMatch(progress(), /整链上限/);
});

test('probe errors keep resume and only offer extension when permitted', async t => {
  const f = await fixture(t, {withWatches: true});
  const watch = f.jobs.find(job => job.job_id === WATCH);
  watch.status = 'paused_error';
  for (const canExtend of [true, false]) {
    watch.can_extend = canExtend;
    f.module.syncSessionWatches(f.watchTask());
    const detail = f.$('detail-watches');
    assert.ok(f.button('恢复守望', detail));
    assert.ok(f.button('取消守望', detail));
    assert.equal(Boolean(f.button('加时 +4h', detail)), canExtend);
    await f.module.open();
    const card = f.find(n => n.dataset.jobId === WATCH);
    assert.ok(f.button('恢复守望', card));
    assert.equal(Boolean(f.button('加时 +4h', card)), canExtend);
  }
});

for (const [status, wait_reason, tone] of [
  ['dead_letter', 'archived_needs_confirm', 'error'],
  ['pending', 'checkpoint_blocked', 'error'],
  ['pending', 'session_busy', 'warning'],
]) {
  test(`callback ${status}/${wait_reason} keeps result, blocker and recovery on both surfaces`, async t => {
    const f = await fixture(t, {withWatches: true});
    const watch = f.jobs.find(job => job.job_id === WATCH);
    watch.status = 'callback_pending';
    watch.pending_callback = {status, wait_reason, excerpt: '审批完成 ' + UNSAFE, last_error: '投递受阻 ' + UNSAFE,
      attempt_count: 2, max_attempts: 5, needs_confirm_unarchive: false,
      needs_confirm_restore_worktree: false, feishu_notify_status: 'unconfigured'};
    for (const flags of [{}, {needs_confirm_unarchive: true}, {needs_confirm_restore_worktree: true},
      {needs_confirm_unarchive: true, needs_confirm_restore_worktree: true}]) {
      Object.assign(watch.pending_callback, {needs_confirm_unarchive: false, needs_confirm_restore_worktree: false}, flags);
      const label = flags.needs_confirm_unarchive ? flags.needs_confirm_restore_worktree
        ? '确认解归档、恢复目录并重投' : '确认解归档并重投'
        : flags.needs_confirm_restore_worktree ? '确认恢复目录并重投' : '一键重投';
      const expected = {...(flags.needs_confirm_unarchive ? {allow_unarchive: true} : {}),
        ...(flags.needs_confirm_restore_worktree ? {allow_restore_worktree: true} : {})};
      f.module.syncSessionWatches(f.watchTask());
      const detail = f.$('detail-watches');
      assert.equal(detail.children[0].dataset.tone, tone);
      assert.match(detail.textContent, /审批完成/);
      assert.match(detail.textContent, /投递受阻/);
      assert.match(detail.textContent, /投递 2\/5 次/);
      assert.match(detail.textContent, /飞书未配置/);
      assert.equal(f.button('恢复守望', detail), undefined);
      await f.button(label, detail).click();
      assert.deepEqual(f.calls.findLast(call => call.path.endsWith('/redeliver')).data, expected);
      await f.button('转交新会话', detail).click();
      assert.deepEqual(f.calls.findLast(call => call.path.endsWith('/transfer')).data, {new_session: true});
      await f.module.open({jobKind: 'async_watch'});
      const card = f.find(node => node.dataset?.jobId === WATCH);
      assert.equal(card.dataset.tone, tone);
      assert.match(card.textContent, /审批完成/);
      assert.match(card.textContent, /投递受阻/);
      assert.match(card.textContent, /飞书未配置/);
      await f.button(label, card).click();
      assert.deepEqual(f.calls.findLast(call => call.path.endsWith('/redeliver')).data, expected);
      const refreshed = f.find(node => node.dataset?.jobId === WATCH);
      await f.button('转交新会话', refreshed).click();
      assert.deepEqual(f.calls.findLast(call => call.path.endsWith('/transfer')).data, {new_session: true});
      f.module.close();
    }
  });
}

test('callback badges remain prominent even while the target is running', () => {
  const scope = {Intl, taskClock: () => '', esc: String, t: key => key};
  vm.createContext(scope);
  vm.runInContext(legacy('task-row.js'), scope);
  for (const [callback, label, tone] of [
    [{status: 'dead_letter'}, '回调待处理', 'error'],
    [{status: 'pending', wait_reason: 'checkpoint_blocked'}, '回调待处理', 'error'],
    [{status: 'pending', wait_reason: 'session_busy'}, '回调排队中', 'warning'],
  ]) {
    const badge = scope.taskWatchBadge({status: 'running', async_watches: [
      {status: 'active'}, {status: 'callback_pending', pending_callback: callback}]});
    assert.equal(badge.label, label);
    assert.equal(badge.tone, tone);
  }
});

test('periodic watches show live checks, compact progress and expandable safe history on both surfaces', async t => {
  const f = await fixture(t, {withWatches: true});
  const job = f.jobs.find(job => job.job_id === WATCH);
  Object.assign(job, {mode: 'periodic', target_kind: 'session_followup', checking_now: true,
    check_count: 12, last_check_at: Date.now() / 1000, last_check_excerpt: '审核仍在进行',
    recent_checks: Array.from({length: 12}, (_, i) => ({at: 1700000000 + i * 60,
      outcome: i === 11 ? 'visible' : 'still_waiting', summary: i === 11 ? UNSAFE : `静默巡检 ${i}`}))});
  const task = () => ({...f.tasks[0], async_watches: [{...job}]});
  let refreshes = 0;
  f.module.syncSessionWatches(task(), () => { refreshes++; });
  const detail = f.$('detail-watches');
  assert.match(detail.textContent, /定时守望.*正在静默巡检….*已查 12 次.*最近 .*审核仍在进行.*下次/s);
  const live = detail.matches(node => node.className === 'async-watch-tag async-watch-checking')[0];
  assert.equal(live.getAttribute('role'), 'status');
  const history = detail.matches(node => node.className === 'async-watch-check-history')[0];
  assert.ok(!history.open);
  assert.match(history.textContent, /巡检记录（最近 10 次）.*已汇报.*继续等待/s);
  assert.equal(history.matches(node => node.tag === 'li').length, 10);
  assert.equal(history.matches(node => node.tag === 'img').length, 0);
  history.open = true;
  job.checking_now = false;
  f.module.syncSessionWatches(task(), () => { refreshes++; });
  assert.ok(detail.matches(node => node.className === 'async-watch-check-history')[0].open);
  assert.doesNotMatch(detail.textContent, /正在静默巡检/);
  // The modal can infer periodic mode from the core job contract even without mode.
  delete job.mode;
  await f.module.open();
  const card = f.find(node => node.dataset.jobId === WATCH);
  assert.match(card.textContent, /定时守望.*已查 12 次.*审核仍在进行.*巡检记录/s);
  await f.button('立即复查', detail).click();
  await f.button('取消守望', detail).click();
  assert.ok(f.calls.some(call => call.path === `/api/schedules/${WATCH}/run-now`));
  assert.ok(f.calls.some(call => call.path === `/api/schedules/${WATCH}/delete`));
  assert.equal(refreshes, 2);
});

test('periodic first check gracefully omits absent history and latest progress, and preserves callback recovery', async t => {
  const f = await fixture(t);
  const watch = {job_id: WATCH, name: '审批', mode: 'periodic', status: 'active'};
  const task = () => ({...f.tasks[0], async_watches: [{...watch}]});
  f.module.syncSessionWatches(task());
  const detail = f.$('detail-watches');
  assert.match(detail.textContent, /定时守望.*已查 0 次/);
  assert.doesNotMatch(detail.textContent, /最近|下次|巡检记录|undefined/);
  Object.assign(watch, {status: 'callback_pending', checking_now: true,
    pending_callback: {status: 'dead_letter', last_error: '会话不可用'}});
  f.module.syncSessionWatches(task());
  assert.match(detail.textContent, /回调待处理.*会话不可用.*一键重投.*转交新会话/s);
  assert.doesNotMatch(detail.textContent, /正在静默巡检/);
});

test('watch origins are compact assistant-only badges and silent messages never enter conversation rendering', () => {
  const doc = fixtureDocument();
  const scope = {document: doc, selected: SESSION, tasks: [{session_id: SESSION, status: 'running'}],
    selectedProvider: () => 'codex', messageNodes: new Map(), serverMessages: [], finalOnly: false,
    messages: doc.createElement('main'), optimisticBySession: new Map(),
    conversationScroller: {beforeRender() {}, afterRender() {}}, setTimeout, clearTimeout,
    empty: text => Object.assign(doc.createElement('p'), {text}),
  };
  vm.createContext(scope);
  vm.runInContext(legacy('messages.js', 'outbox.js', 'conversation.js'), scope);
  const origin = {summary: UNSAFE, watch_trigger: 'periodic_check'};
  const badge = scope.watchOriginBadgeNode({role: 'assistant', watch_origin: origin});
  assert.equal(badge.className, 'message-watch-origin');
  assert.equal(badge.textContent, '守望自动检查');
  assert.equal(badge.title, `${UNSAFE} · 定时巡检`);
  assert.equal(scope.watchOriginBadgeNode({role: 'user', watch_origin: origin}), null);
  scope.assistantLabel = label => { label.textContent = 'Assistant'; };
  scope.renderMarkdown = (element, text) => { element.textContent = text; };
  const reply = scope.messageNode({role: 'assistant', phase: 'final_answer', text: '审批通过', watch_origin: origin});
  assert.equal(reply.className, 'message assistant');
  assert.ok(reply.children[0].children.some(child => child.className === 'message-watch-origin'));
  assert.equal(reply.matches(node => node.className === 'system-trigger').length, 0);
  const hidden = scope.messageNode({role: 'assistant', watch_silent_in_progress: true, text: UNSAFE});
  assert.equal(hidden.hidden, true);
  assert.equal(hidden.textContent, '');
  // Exercise the real grouping/filtering and synthetic thinking-card path.
  scope.syncConversationChildren = (container, nodes) => container.replaceChildren(...nodes);
  scope.messageNode = item => Object.assign(doc.createElement('section'), {dataset: {}, text: item.text});
  scope.liveTurnMetricsInfo = () => ({text: 'thinking'});
  scope.liveThinkingCardNode = () => { throw new Error('quiet watch flashed a thinking card'); };
  scope.serverMessages = [{role: 'assistant', phase: 'final_answer', text: '已有正常回复'},
    {role: 'event', kind: 'system_trigger', watch_silent_in_progress: true, request_id: 'check'},
    {role: 'assistant', text: '自动巡检步骤', watch_silent_in_progress: true, request_id: 'check'}];
  scope.renderConversation();
  assert.equal(scope.messages.textContent, '已有正常回复');
  assert.equal(scope.messages.children.length, 1);

  let thinkingCards = 0;
  scope.liveThinkingCardNode = () => {
    thinkingCards++;
    return Object.assign(doc.createElement('section'), {text: 'thinking'});
  };
  for (const [active, silent, expectedCards] of [
    [{client_request_id: 'check', request_id: 'unrelated'},
      {watch_silent_request_id: 'check', request_id: 'host-id'}, 0],
    [{client_request_id: 'human-followup', request_id: 'check'},
      {watch_silent_request_id: 'check', request_id: 'human-followup'}, 1],
    [{client_request_id: 'check'}, {request_id: 'check'}, 0],
    [{client_request_id: 'human-followup'}, {request_id: 'check'}, 1],
    [{client_request_id: 'check'}, {}, 1],
    [null, {watch_silent_request_id: 'check'}, 0],
  ]) {
    scope.followup = active && {...active, status: 'running'};
    scope.serverMessages = [{role: 'assistant', phase: 'final_answer', text: '已有正常回复'},
      {role: 'assistant', text: '自动巡检步骤', watch_silent_in_progress: true, ...silent}];
    scope.messageNodes.clear();
    thinkingCards = 0;
    scope.renderConversation();
    assert.equal(thinkingCards, expectedCards, JSON.stringify({active, silent}));
    assert.doesNotMatch(scope.messages.textContent, /自动巡检步骤/);
  }
});

for (const [locale, report, needsHuman, error] of [
  ['zh-CN', '已汇报', '待处理', '异常'],
  ['en-US', 'Reported', 'Needs attention', 'Error'],
]) test(`periodic report and needs-human history labels and tones in ${locale}`, async t => {
  const f = await fixture(t, {withWatches: true, locale});
  const job = f.jobs.find(job => job.job_id === WATCH);
  Object.assign(job, {mode: 'periodic', target_kind: 'session_followup',
    recent_checks: ['report', 'needs_human', 'error'].map(outcome => ({
      at: 1700000000, outcome, summary: outcome + ' summary',
    }))});
  f.module.syncSessionWatches({...f.tasks[0], async_watches: [{...job}]});
  await f.module.open();
  for (const surface of [f.$('detail-watches'), f.find(node => node.dataset.jobId === WATCH)]) {
    const history = surface.matches(node => node.className === 'async-watch-check-history')[0];
    for (const [label, tone] of [[report, undefined], [needsHuman, 'warning'], [error, 'error']]) {
      const tag = history.matches(node => node.className === 'async-watch-tag' && node.textContent === label)[0];
      assert.ok(tag, `${locale}: missing ${label}`);
      assert.equal(tag.dataset.tone, tone);
    }
  }
});

test('periodic watch labels and check history are localized in English', async t => {
  const f = await fixture(t, {locale: 'en-US'});
  f.module.syncSessionWatches({...f.tasks[0], async_watches: [{job_id: WATCH, name: 'Approval',
    mode: 'periodic', status: 'active', checking_now: true, check_count: 1,
    recent_checks: [{at: 1700000000, outcome: 'still_waiting', summary: 'Approval pending'}]}]});
  const detail = f.$('detail-watches');
  assert.match(detail.textContent, /Periodic Watch.*Checking quietly….*Checked 1 times.*Check history \(latest 1\).*Still waiting/s);
  assert.ok(f.button('Check now', detail));
  assert.ok(f.button('Cancel watch', detail));
  assert.doesNotMatch(detail.textContent, /守望|巡检|复查/);
});
