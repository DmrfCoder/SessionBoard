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
