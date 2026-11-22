/* Tatai (塔台) Product Landing Page Interactive Controller
 * Zero external dependencies — pure browser DOM + ES6.
 * Drives:
 *   1. 30-second 4-act interactive Mission Control simulator (with live Feishu approval buttons)
 *   2. 7-endpoint capability matrix filter
 *   3. E2EE relay-vs-client packet perspective switcher
 *   4. Reproducible web shell SHA-256 command copy button
 */
(function () {
  'use strict';

  const ACT_DURATION_MS = 7500;
  const TOTAL_ACTS = 4;
  const TICK_MS = 120;

  const ACTS = [
    {
      beacon: 'LIVE · ACT 01/04',
      beaconTone: '',
      linkStatus: '本机 3 会话活跃',
      claudeState: { text: '运行中', cls: 'state-running', holding: false },
      codexState: { text: '运行中', cls: 'state-running' },
      mobileTag: '手机 · 尚未离开电脑',
      mobileBadge: '本机直连',
      caption: '① 电脑发起任务：同时开着 Codex App、Claude Code CLI 与 Antigravity 会话，塔台在菜单栏零阻塞实时汇总状态，绝不打断桌面端原对话。',
      feed: [
        ['14:02:11', '已挂载 Codex App / Claude CLI / Antigravity 观测'],
        ['14:02:14', 'Claude CLI · 权限档位：每次询问（ask）'],
        ['14:02:18', '正在分析发布流水线并准备执行集成测试…'],
      ],
      renderMobile: function () {
        return (
          '<div class="sim-card">' +
            '<div class="sim-card-head is-cyan"><span>塔台菜单栏已就绪</span><span>127.0.0.1</span></div>' +
            '<p class="sim-meta">准备出门前，无需停掉长任务。打开设置页生成一次性配对二维码，手机浏览器扫码即可随时接管。</p>' +
            '<div class="sim-cmd">会话列表：3 个进行中 / 1 个已完成<br>本机鉴权：HttpOnly Cookie + 0600 令牌</div>' +
            '<div class="sim-result-pill sim-result-ok">桌面原会话零阻塞 · 准备离席</div>' +
          '</div>'
        );
      },
    },
    {
      beacon: 'PAIR · ACT 02/04',
      beaconTone: '',
      linkStatus: 'WSS 国内中继已连',
      claudeState: { text: '运行中', cls: 'state-running', holding: false },
      codexState: { text: '运行中', cls: 'state-running' },
      mobileTag: '手机 · 4G 直连（免代理）',
      mobileBadge: 'P-256 握手完成',
      caption: '② 出门 4G 扫码：手机不装 App、不挂代理，直开国内中继链接；# 片段一次性密钥打开即抹除，核对 6 位校验码一致后在电脑点确认即可加密上线。',
      feed: [
        ['14:08:02', '收到新设备配对请求：iPhone · 飞书内置浏览器'],
        ['14:08:05', '6 位校验码 482 917 已在电脑端核对并确认'],
        ['14:08:06', 'ECDH P-256 + AES-256-GCM 前向保密通道已建立'],
      ],
      renderMobile: function () {
        return (
          '<div class="sim-card">' +
            '<div class="sim-card-head is-cyan"><span>安全配对校验码</span><span>剩余 112s</span></div>' +
            '<div class="sim-sas" aria-label="6位校验码 482 917">482 · 917</div>' +
            '<p class="sim-meta">只在电脑与手机两边数字完全一致时点「允许配对」。私钥不可导出，仅存本机浏览器 IndexedDB。</p>' +
            '<div class="sim-result-pill sim-result-ok">✓ 电脑已确认 · 端到端加密通道已锁绿</div>' +
          '</div>'
        );
      },
    },
    {
      beacon: 'HOLD · ACT 03/04',
      beaconTone: 'is-amber',
      linkStatus: '待审批 · 1 票据',
      claudeState: { text: '待审批', cls: 'state-approval', holding: true },
      codexState: { text: '运行中', cls: 'state-running' },
      mobileTag: '飞书 · 企业自建应用长连接',
      mobileBadge: '卡片 JSON 2.0',
      caption: '③ 飞书一键审批：Claude Code 请求执行终端命令，审批卡同时推到看板与飞书。试着直接点击右侧的「批准本次」或「拒绝」按钮体验实时联动！',
      feed: [
        ['14:15:30', 'Claude CLI 请求工具审批：Bash（票据 apr_8f31…）'],
        ['14:15:30', '已同步推送至手机网页与飞书长连接卡片'],
        ['14:15:31', '等待用户决定（60 分钟超时自动安全拒绝）…'],
      ],
      renderMobile: function (decision) {
        if (decision === 'approved') {
          return (
            '<div class="sim-card">' +
              '<div class="sim-card-head is-emerald"><span>飞书审批卡 · 已处理</span><span>Claude CLI</span></div>' +
              '<div class="sim-cmd">$ make test &amp;&amp; macos/scripts/sign-app.sh --ad-hoc</div>' +
              '<div class="sim-result-pill sim-result-ok">✓ 已批准（仅这一次）· 来自飞书长连接</div>' +
              '<p class="sim-meta">卡片在 3 秒内原地刷新，电脑端进程已收到放行指令继续执行。</p>' +
            '</div>'
          );
        }
        if (decision === 'denied') {
          return (
            '<div class="sim-card">' +
              '<div class="sim-card-head is-amber"><span>飞书审批卡 · 已拒绝</span><span>Claude CLI</span></div>' +
              '<div class="sim-cmd">$ make test &amp;&amp; macos/scripts/sign-app.sh --ad-hoc</div>' +
              '<div class="sim-result-pill sim-result-deny">✕ 已安全拒绝 · 命令未执行</div>' +
              '<p class="sim-meta">本机看板与手机网页同步更新状态，模型已收到拒绝反馈。点击下方「重播」或切至 ④ 查看通过流程。</p>' +
            '</div>'
          );
        }
        return (
          '<div class="sim-card">' +
            '<div class="sim-card-head is-amber"><span>⚠️ 需要命令审批</span><span>Claude CLI</span></div>' +
            '<p class="sim-meta">项目：release-dmg-pipeline · 风险：执行 Shell 命令</p>' +
            '<div class="sim-cmd">$ make test &amp;&amp; macos/scripts/sign-app.sh --ad-hoc</div>' +
            '<div class="sim-actions">' +
              '<button type="button" class="sim-btn sim-btn-approve" data-sim-decision="approved">批准本次</button>' +
              '<button type="button" class="sim-btn sim-btn-deny" data-sim-decision="denied">拒绝</button>' +
            '</div>' +
          '</div>'
        );
      },
    },
    {
      beacon: 'CLEAR · ACT 04/04',
      beaconTone: 'is-emerald',
      linkStatus: '全部就绪 · 0 待办',
      claudeState: { text: '已完成', cls: 'state-done', holding: false },
      codexState: { text: '已完成', cls: 'state-done' },
      mobileTag: '手机 / 飞书 · 实时同步',
      mobileBadge: '摘要已回传',
      caption: '④ 实时完成同步：命令在 Mac 上秒级跑通，飞书推送完成卡片并附直达链接；回到电脑在原 App 继续对话时，看板期间的增量结论会自动回传。',
      feed: [
        ['14:15:33', '收到飞书审批决定：allow_once（operator: ou_owner）'],
        ['14:15:52', 'Claude CLI 回合完成：全量测试通过，签名校验 OK'],
        ['14:15:53', '增量摘要已登记，回桌面 App 发言时自动注入一次'],
      ],
      renderMobile: function () {
        return (
          '<div class="sim-card">' +
            '<div class="sim-card-head is-emerald"><span>✓ 任务已完成</span><span>耗时 22s</span></div>' +
            '<p class="sim-meta"><strong>release-dmg-pipeline</strong>（Claude Code 命令行）已完成：</p>' +
            '<div class="sim-cmd">• 840+ 测试全部通过，Guard log: empty<br>• 由内向外签名与 DMG SHA-256 校验通过</div>' +
            '<div class="sim-result-pill sim-result-ok">飞书与看板状态已同步 · 点击直达会话</div>' +
          '</div>'
        );
      },
    },
  ];

  const PACKET_VIEWS = {
    relay: [
      '// 中继服务器（国内云节点）在 /v1/agent <-> /v1/client 实际看到的全部内容：',
      '{',
      '  "route": "agent -> client",',
      '  "agent_id": "b7f2c9a18e44d013...7a6e9c1a",',
      '  "session_id": "s_09f8a21c",',
      '  "frame_type": "0x02 ENCRYPTED_RECORD",',
      '  "payload_bytes": 1420,',
      '  "ciphertext_preview": "9f4a e10c 8b21 66d0 43a7 09bc e512 ... [AES-256-GCM 16B TAG]",',
      '  "http_path": "<不可见 — 已加密>",',
      '  "session_title": "<不可见 — 已加密>",',
      '  "prompt_or_command": "<不可见 — 已加密>"',
      '}',
    ].join('\n'),
    client: [
      '// 你的 Mac 与已配对手机浏览器解密后看到的业务内容（仅在两端内存中明文存在）：',
      '{',
      '  "method": "POST",',
      '  "path": "/api/approvals/apr_8f31c09e2a.../decide",',
      '  "principal": { "via": "remote", "device_id": "dev_iPhone_Safari" },',
      '  "body": {',
      '    "decision": "allow_once"',
      '  },',
      '  "local_guard": {',
      '    "whitelist_matched": true,',
      '    "remote_cap": "ask",',
      '    "cap_allowed": true',
      '  }',
      '}',
    ].join('\n'),
  };

  function initDemo() {
    const beaconEl = document.getElementById('demo-beacon');
    const progressBar = document.getElementById('demo-progress-bar');
    const progressTrack = document.querySelector('.demo-progress-track');
    const playToggle = document.getElementById('demo-play-toggle');
    const resetBtn = document.getElementById('demo-reset');
    const actTabs = Array.prototype.slice.call(document.querySelectorAll('.act-tab'));
    const macLinkStatus = document.getElementById('mac-link-status');
    const stateCodex = document.getElementById('state-codex');
    const stateClaude = document.getElementById('state-claude');
    const claudeRow = document.querySelector('[data-flight="claude"]');
    const macFeed = document.getElementById('mac-feed');
    const mobileTag = document.getElementById('mobile-pane-tag');
    const mobileBadge = document.getElementById('mobile-net-badge');
    const mobileViewport = document.getElementById('mobile-viewport');
    const captionEl = document.getElementById('demo-caption');

    if (!beaconEl || !mobileViewport) {
      return;
    }

    const prefersReduced =
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches;

    let currentAct = 0;
    let elapsedInAct = 0;
    let isPlaying = !prefersReduced;
    let act3Decision = null;
    let timerId = null;

    function updatePlayButton() {
      if (!playToggle) {
        return;
      }
      playToggle.textContent = isPlaying ? '暂停演示' : '继续演示';
      playToggle.setAttribute('aria-pressed', isPlaying ? 'true' : 'false');
    }

    function updateProgress() {
      const totalMs = ACT_DURATION_MS * TOTAL_ACTS;
      const elapsedTotal = currentAct * ACT_DURATION_MS + elapsedInAct;
      const pct = Math.min(100, Math.max(0, (elapsedTotal / totalMs) * 100));
      if (progressBar) {
        progressBar.style.width = pct.toFixed(1) + '%';
      }
      if (progressTrack) {
        progressTrack.setAttribute('aria-valuenow', String(Math.round((elapsedTotal / 1000))));
      }
    }

    function renderAct(index) {
      currentAct = ((index % TOTAL_ACTS) + TOTAL_ACTS) % TOTAL_ACTS;
      const act = ACTS[currentAct];

      beaconEl.textContent = act.beacon;
      beaconEl.className = 'beacon-pill' + (act.beaconTone ? ' ' + act.beaconTone : '');
      if (macLinkStatus) {
        macLinkStatus.textContent = act.linkStatus;
      }

      if (stateCodex) {
        stateCodex.textContent = act.codexState.text;
        stateCodex.className = 'flight-state ' + act.codexState.cls;
      }

      if (stateClaude) {
        if (currentAct === 2 && act3Decision === 'denied') {
          stateClaude.textContent = '已拒绝';
          stateClaude.className = 'flight-state state-denied';
        } else if (currentAct === 2 && act3Decision === 'approved') {
          stateClaude.textContent = '已放行';
          stateClaude.className = 'flight-state state-done';
        } else {
          stateClaude.textContent = act.claudeState.text;
          stateClaude.className = 'flight-state ' + act.claudeState.cls;
        }
      }

      if (claudeRow) {
        claudeRow.classList.toggle('is-holding', Boolean(act.claudeState.holding && !act3Decision));
      }

      if (macFeed) {
        macFeed.innerHTML = act.feed
          .map(function (entry) {
            return (
              '<div class="feed-line"><span class="feed-ts">' +
              entry[0] +
              '</span><span>' +
              entry[1] +
              '</span></div>'
            );
          })
          .join('');
      }

      if (mobileTag) {
        mobileTag.textContent = act.mobileTag;
      }
      if (mobileBadge) {
        mobileBadge.textContent = act.mobileBadge;
      }
      if (captionEl) {
        captionEl.textContent = act.caption;
      }

      mobileViewport.innerHTML = act.renderMobile(act3Decision);

      actTabs.forEach(function (tab, idx) {
        const active = idx === currentAct;
        tab.classList.toggle('is-active', active);
        tab.setAttribute('aria-selected', active ? 'true' : 'false');
      });

      updateProgress();
    }

    function tick() {
      if (!isPlaying) {
        return;
      }
      elapsedInAct += TICK_MS;
      if (elapsedInAct >= ACT_DURATION_MS) {
        elapsedInAct = 0;
        if (currentAct === TOTAL_ACTS - 1) {
          act3Decision = null;
        }
        renderAct(currentAct + 1);
      } else {
        updateProgress();
      }
    }

    actTabs.forEach(function (tab) {
      tab.addEventListener('click', function () {
        const target = Number(tab.getAttribute('data-act') || '0');
        elapsedInAct = 0;
        if (target < 2) {
          act3Decision = null;
        }
        renderAct(target);
      });
    });

    if (playToggle) {
      playToggle.addEventListener('click', function () {
        isPlaying = !isPlaying;
        updatePlayButton();
      });
    }

    if (resetBtn) {
      resetBtn.addEventListener('click', function () {
        act3Decision = null;
        elapsedInAct = 0;
        isPlaying = !prefersReduced;
        updatePlayButton();
        renderAct(0);
      });
    }

    mobileViewport.addEventListener('click', function (event) {
      const btn = event.target.closest('[data-sim-decision]');
      if (!btn) {
        return;
      }
      const decision = btn.getAttribute('data-sim-decision');
      act3Decision = decision;
      renderAct(2);
      if (decision === 'approved') {
        // Advance smoothly into Act 4 after short confirmation moment.
        isPlaying = false;
        updatePlayButton();
        window.setTimeout(function () {
          if (currentAct === 2 && act3Decision === 'approved') {
            elapsedInAct = 0;
            renderAct(3);
          }
        }, 1400);
      } else {
        isPlaying = false;
        updatePlayButton();
      }
    });

    updatePlayButton();
    renderAct(0);
    timerId = window.setInterval(tick, TICK_MS);
    window.addEventListener('beforeunload', function () {
      if (timerId !== null) {
        window.clearInterval(timerId);
      }
    });
  }

  function initMatrixFilter() {
    const buttons = Array.prototype.slice.call(document.querySelectorAll('.filter-btn'));
    const rows = Array.prototype.slice.call(document.querySelectorAll('#matrix-body tr'));
    if (!buttons.length || !rows.length) {
      return;
    }

    buttons.forEach(function (btn) {
      btn.addEventListener('click', function () {
        const filter = btn.getAttribute('data-filter') || 'all';
        buttons.forEach(function (other) {
          const active = other === btn;
          other.classList.toggle('is-active', active);
          other.setAttribute('aria-pressed', active ? 'true' : 'false');
        });
        rows.forEach(function (row) {
          const tags = (row.getAttribute('data-tags') || '').split(/\s+/);
          const visible = filter === 'all' || tags.indexOf(filter) !== -1;
          row.classList.toggle('is-hidden', !visible);
        });
      });
    });
  }

  function initPacketInspector() {
    const out = document.getElementById('inspector-output');
    const buttons = Array.prototype.slice.call(document.querySelectorAll('.toggle-btn'));
    if (!out || !buttons.length) {
      return;
    }

    function setView(viewKey) {
      out.textContent = PACKET_VIEWS[viewKey] || PACKET_VIEWS.relay;
      buttons.forEach(function (btn) {
        const active = btn.getAttribute('data-view') === viewKey;
        btn.classList.toggle('is-active', active);
        btn.setAttribute('aria-pressed', active ? 'true' : 'false');
      });
    }

    buttons.forEach(function (btn) {
      btn.addEventListener('click', function () {
        setView(btn.getAttribute('data-view') || 'relay');
      });
    });

    setView('relay');
  }

  function initCopyButton() {
    const copyBtn = document.getElementById('copy-verify-cmd');
    const cmdEl = document.getElementById('verify-cmd');
    if (!copyBtn || !cmdEl) {
      return;
    }

    copyBtn.addEventListener('click', function () {
      const text = cmdEl.textContent || '';
      if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        navigator.clipboard.writeText(text).then(function () {
          copyBtn.textContent = '已复制';
          window.setTimeout(function () {
            copyBtn.textContent = '复制命令';
          }, 1600);
        });
      }
    });
  }

  document.addEventListener('DOMContentLoaded', function () {
    initDemo();
    initMatrixFilter();
    initPacketInspector();
    initCopyButton();
  });
})();
