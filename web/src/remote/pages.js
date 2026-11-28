// The shell's own screens (DOM): the pairing page, and the explanation pages shown instead of the board
// when there is no usable pairing. All text comes from copy.js; the logic lives in pairing.js.

import { COPY } from './copy.js';
import { h } from './dom.js';
import { formatRemaining } from './pairing.js';

// Shown pairings of other computers, each a button that opens it.
function otherComputers(doc, records, onOpen) {
  if (!records.length) return null;
  return h(doc, 'div', {class: 'tatai-others'},
    h(doc, 'p', {text: COPY.otherComputers}),
    ...records.map((r) => h(doc, 'button', {class: 'subtle-button', type: 'button', text: COPY.openComputer(r.agentName || COPY.computerFallback),
      onclick: () => onOpen(r)})));
}

export function needPairingPage(layer, doc, {records = [], onOpen = () => {}, title = COPY.needPairingTitle, lead = null} = {}) {
  layer.show(
    h(doc, 'h2', {text: title}),
    lead ? h(doc, 'p', {class: 'tatai-lead', text: lead}) : null,
    h(doc, 'p', {text: COPY.needPairingBody}),
    h(doc, 'p', {class: 'tatai-hint', text: COPY.needPairingHint}),
    otherComputers(doc, records, onOpen),
  );
}

// One-time 6-digit PIN unlock screen for custom URL access (`https://jofun.net/tower/<slug>`).
export function pinUnlockPage(layer, doc, {
  initialSlug = '',
  defaultName = '远程浏览器',
  lead = null,
  records = [],
  onOpen = () => {},
  onSubmit = async () => {},
  storageWarning = null,
} = {}) {
  let busy = false;
  let slugVal = initialSlug || '';
  let pinVal = '';
  let nameVal = defaultName;
  let errText = '';

  const render = () => {
    const hasFixedSlug = Boolean(initialSlug);
    const slugInput = hasFixedSlug
      ? null
      : h(doc, 'input', {
          id: 'tatai-slug-input',
          class: 'tatai-input',
          maxlength: '128',
          autocomplete: 'off',
          autocapitalize: 'none',
          spellcheck: 'false',
          placeholder: COPY.pin.slugPlaceholder,
          value: slugVal,
          disabled: busy ? 'disabled' : null,
        });
    const pinInput = h(doc, 'input', {
      id: 'tatai-pin-input',
      class: 'tatai-input tatai-pin-input',
      type: 'password',
      inputmode: 'numeric',
      pattern: '[0-9]*',
      maxlength: '6',
      autocomplete: 'one-time-code',
      placeholder: COPY.pin.pinPlaceholder,
      value: pinVal,
      disabled: busy ? 'disabled' : null,
    });
    const nameInput = h(doc, 'input', {
      id: 'tatai-device-name',
      class: 'tatai-input',
      maxlength: '96',
      autocomplete: 'off',
      value: nameVal,
      disabled: busy ? 'disabled' : null,
    });
    const errorEl = h(doc, 'div', {class: 'modal-error', role: 'alert', text: errText});
    const submitBtn = h(doc, 'button', {
      class: 'send',
      type: 'button',
      text: busy ? COPY.pin.unlockingButton : COPY.pin.unlockButton,
      disabled: busy ? 'disabled' : null,
    });

    const submit = async () => {
      if (busy) return;
      slugVal = slugInput ? slugInput.value : initialSlug;
      pinVal = pinInput.value.replace(/\D+/g, '').slice(0, 6);
      nameVal = nameInput.value;
      busy = true;
      errText = '';
      render();
      try {
        await onSubmit({slug: slugVal, pin: pinVal, deviceName: nameVal});
      } catch (err) {
        busy = false;
        errText = err?.userMessage || err?.message || COPY.pin.errors.failed;
        pinVal = '';
        render();
      }
    };

    if (slugInput) {
      slugInput.addEventListener('input', (e) => { slugVal = e.target.value; });
      slugInput.addEventListener('keydown', (e) => { if (e.key === 'Enter') pinInput.focus?.(); });
    }
    pinInput.addEventListener('input', (e) => {
      const digits = String(e.target.value || '').replace(/\D+/g, '').slice(0, 6);
      if (e.target.value !== digits) e.target.value = digits;
      pinVal = digits;
      if (digits.length === 6 && (hasFixedSlug || slugVal.trim())) submit();
    });
    pinInput.addEventListener('keydown', (e) => { if (e.key === 'Enter') submit(); });
    nameInput.addEventListener('input', (e) => { nameVal = e.target.value; });
    submitBtn.addEventListener('click', submit);

    layer.show(
      h(doc, 'h2', {text: hasFixedSlug ? COPY.pin.titleWithSlug(initialSlug) : COPY.pin.titleNoSlug}),
      lead ? h(doc, 'p', {class: 'tatai-lead', text: lead}) : null,
      h(doc, 'p', {text: hasFixedSlug ? COPY.pin.introWithSlug : COPY.pin.introNoSlug}),
      storageWarning ? h(doc, 'p', {class: 'tatai-hint', text: storageWarning}) : null,
      slugInput ? h(doc, 'label', {class: 'tatai-field-label', for: 'tatai-slug-input', text: COPY.pin.slugLabel}) : null,
      slugInput,
      h(doc, 'label', {class: 'tatai-field-label', for: 'tatai-pin-input', text: COPY.pin.pinLabel}),
      pinInput,
      h(
        doc,
        'details',
        {class: 'tatai-details'},
        h(doc, 'summary', {text: `${COPY.pin.deviceNameLabel}：${nameVal}`}),
        nameInput,
      ),
      errorEl,
      h(doc, 'div', {class: 'modal-actions'}, submitBtn),
      otherComputers(doc, records, onOpen),
    );
    (slugInput && !slugVal ? slugInput : pinInput).focus?.();
  };

  render();
}

export function messagePage(layer, doc, {title, body, actions = []}) {
  layer.show(
    h(doc, 'h2', {text: title}),
    h(doc, 'p', {text: body}),
    actions.length ? h(doc, 'div', {class: 'modal-actions'}, ...actions.map(([label, action, primary]) =>
      h(doc, 'button', {class: primary ? 'send' : 'subtle-button', type: 'button', text: label, onclick: action}))) : null,
  );
}

// The pairing page for one QR fragment. `flow` is a PairingFlow; `onDone(record)` enters the board.
export function pairingPage(layer, doc, flow, {defaultName, onDone, storageWarning = null, timers = globalThis}) {
  let countdown = null;
  const stopCountdown = () => { if (countdown !== null) timers.clearInterval(countdown); countdown = null; };

  const render = (state, view) => {
    stopCountdown();
    if (state === 'ready') {
      const input = h(doc, 'input', {id: 'tatai-device-name', class: 'tatai-input', maxlength: '96', autocomplete: 'off', value: view.name || defaultName});
      const error = h(doc, 'div', {class: 'modal-error', role: 'alert'});
      const start = () => {
        error.textContent = '';
        flow.start(input.value).catch(() => { error.textContent = COPY.deviceNameInvalid; });
      };
      input.addEventListener('keydown', (e) => { if (e.key === 'Enter') start(); });
      layer.show(
        h(doc, 'h2', {text: COPY.pairTitle}),
        h(doc, 'p', {text: COPY.pairIntro}),
        storageWarning ? h(doc, 'p', {class: 'tatai-hint', text: storageWarning}) : null,
        h(doc, 'label', {for: 'tatai-device-name', text: COPY.deviceNameLabel}),
        input,
        error,
        h(doc, 'div', {class: 'modal-actions'}, h(doc, 'button', {class: 'send', type: 'button', text: COPY.startPairing, onclick: start})),
      );
    } else if (state === 'connecting') {
      layer.show(
        h(doc, 'h2', {text: COPY.connectingTitle}),
        h(doc, 'div', {class: 'tatai-spinner', 'aria-hidden': 'true'}),
        h(doc, 'div', {class: 'modal-actions'}, h(doc, 'button', {class: 'subtle-button', type: 'button', text: COPY.cancel, onclick: () => flow.cancel()})),
      );
    } else if (state === 'confirm') {
      const left = h(doc, 'div', {class: 'tatai-remaining', role: 'timer'});
      const update = () => {
        const seconds = flow.remaining() ?? 0;
        left.textContent = seconds > 0 ? COPY.remaining(formatRemaining(seconds)) : COPY.waitingOverdue;
      };
      update();
      countdown = timers.setInterval(update, 1000);
      layer.show(
        h(doc, 'h2', {text: COPY.confirmTitle}),
        h(doc, 'p', {text: COPY.confirmBody}),
        h(doc, 'div', {class: 'tatai-code-label', text: COPY.codeLabel}),
        h(doc, 'div', {class: 'tatai-code', 'aria-label': `${COPY.codeLabel} ${view.display}`, text: view.display}),
        left,
        h(doc, 'p', {class: 'tatai-warning', text: COPY.confirmWarning}),
        h(doc, 'div', {class: 'modal-actions'}, h(doc, 'button', {class: 'subtle-button', type: 'button', text: COPY.cancel, onclick: () => flow.cancel()})),
      );
    } else if (state === 'success') {
      const name = view.record.agentName || COPY.computerFallback;
      layer.show(
        h(doc, 'h2', {text: COPY.successTitle}),
        h(doc, 'p', {text: COPY.successBody(name)}),
        view.persisted ? null : h(doc, 'p', {class: 'tatai-hint', text: COPY.persistDenied}),
        h(doc, 'div', {class: 'modal-actions'}, h(doc, 'button', {class: 'send', type: 'button', text: COPY.backToBoard, onclick: () => onDone(view.record)})),
      );
      if (view.persisted) timers.setTimeout(() => onDone(view.record), 1500);
    } else if (state === 'failed') {
      const {title, body, retry} = view.outcome;
      layer.show(
        h(doc, 'h2', {text: title}),
        h(doc, 'p', {text: body}),
        retry ? h(doc, 'div', {class: 'modal-actions'}, h(doc, 'button', {class: 'send', type: 'button', text: COPY.tryAgain,
          onclick: () => flow.start(view.name).catch(() => {})})) : null,
      );
    }
  };
  flow.subscribe(render);
  render(flow.state, flow.view);
}

// Passcode + optional guest nickname gate for protected single-session share links.
export function sharePasscodePage(layer, doc, {
  initialNickname = '',
  canChat = false,
  errorText = '',
  onSubmit = () => {},
} = {}) {
  let busy = false;
  let passcodeVal = '';
  let nicknameVal = initialNickname || '';
  let errMsg = errorText || '';

  const render = () => {
    const passInput = h(doc, 'input', {
      id: 'tatai-share-passcode',
      class: 'tatai-input',
      type: 'password',
      maxlength: '64',
      autocomplete: 'off',
      placeholder: COPY.share.passcodePlaceholder,
      value: passcodeVal,
      disabled: busy ? 'disabled' : null,
    });
    const nickInput = canChat
      ? h(doc, 'input', {
          id: 'tatai-share-nickname',
          class: 'tatai-input',
          maxlength: '32',
          autocomplete: 'off',
          placeholder: COPY.share.nicknamePlaceholder,
          value: nicknameVal,
          disabled: busy ? 'disabled' : null,
        })
      : null;
    const errorEl = h(doc, 'div', {class: 'modal-error', role: 'alert', text: errMsg});
    const submitBtn = h(doc, 'button', {
      class: 'send',
      type: 'button',
      text: busy ? COPY.share.enteringButton : COPY.share.enterButton,
      disabled: busy ? 'disabled' : null,
    });
    const submit = () => {
      if (busy) return;
      passcodeVal = String(passInput.value || '').trim();
      nicknameVal = nickInput ? String(nickInput.value || '').trim() : nicknameVal;
      if (!passcodeVal) {
        errMsg = '请输入访问口令';
        render();
        return;
      }
      busy = true;
      errMsg = '';
      render();
      onSubmit({passcode: passcodeVal, nickname: nicknameVal});
    };
    passInput.addEventListener('input', (e) => { passcodeVal = e.target.value; });
    passInput.addEventListener('keydown', (e) => { if (e.key === 'Enter') submit(); });
    if (nickInput) {
      nickInput.addEventListener('input', (e) => { nicknameVal = e.target.value; });
      nickInput.addEventListener('keydown', (e) => { if (e.key === 'Enter') submit(); });
    }
    submitBtn.addEventListener('click', submit);

    layer.show(
      h(doc, 'h2', {text: COPY.share.passcodeTitle}),
      h(doc, 'p', {text: COPY.share.passcodeIntro}),
      h(doc, 'label', {class: 'tatai-field-label', for: 'tatai-share-passcode', text: COPY.share.passcodeLabel}),
      passInput,
      nickInput ? h(doc, 'label', {class: 'tatai-field-label', for: 'tatai-share-nickname', text: COPY.share.nicknameLabel}) : null,
      nickInput,
      errorEl,
      h(doc, 'div', {class: 'modal-actions'}, submitBtn),
    );
    passInput.focus?.();
  };

  render();
}
