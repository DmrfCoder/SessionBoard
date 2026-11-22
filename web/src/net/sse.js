// text/event-stream parser (HTML Living Standard, "Server-sent events", event stream interpretation).
// Fed with decoded text in arbitrary pieces; lines may end in CRLF, LF or CR, also across pieces.
//   onEvent({type, data, lastEventId})   a complete event (blank line after at least one data field)
//   onRetry(milliseconds)                 a valid `retry:` field
// At the end of the stream an unterminated event is discarded, as the standard says.

export class EventStreamParser {
  #buffer = ''; #skipLF = false; #first = true;
  #data = ''; #hasData = false; #type = ''; #lastEventId = '';

  constructor({onEvent = () => {}, onRetry = () => {}, lastEventId = ''} = {}) {
    this.onEvent = onEvent;
    this.onRetry = onRetry;
    this.#lastEventId = lastEventId;
  }

  get lastEventId() { return this.#lastEventId; }

  push(text) {
    if (!text) return;
    if (this.#first) {
      this.#first = false;
      if (text.charCodeAt(0) === 0xfeff) text = text.slice(1);
    }
    if (this.#skipLF && text[0] === '\n') text = text.slice(1);
    this.#skipLF = false;
    this.#buffer += text;
    let start = 0;
    for (let i = 0; i < this.#buffer.length; i++) {
      const ch = this.#buffer[i];
      if (ch !== '\n' && ch !== '\r') continue;
      this.#line(this.#buffer.slice(start, i));
      if (ch === '\r') {
        if (i + 1 === this.#buffer.length) this.#skipLF = true;
        else if (this.#buffer[i + 1] === '\n') i++;
      }
      start = i + 1;
    }
    this.#buffer = this.#buffer.slice(start);
  }

  // The stream ended: whatever was not terminated by a blank line is dropped.
  end() {
    this.#buffer = '';
    this.#data = '';
    this.#hasData = false;
    this.#type = '';
  }

  #line(line) {
    if (line === '') return this.#dispatch();
    if (line[0] === ':') return;
    const colon = line.indexOf(':');
    const field = colon < 0 ? line : line.slice(0, colon);
    let value = colon < 0 ? '' : line.slice(colon + 1);
    if (value[0] === ' ') value = value.slice(1);
    if (field === 'data') {
      this.#data += value + '\n';
      this.#hasData = true;
    } else if (field === 'event') {
      this.#type = value;
    } else if (field === 'id') {
      if (!value.includes('\0')) this.#lastEventId = value;
    } else if (field === 'retry') {
      if (/^[0-9]+$/.test(value)) this.onRetry(Number(value));
    }
  }

  #dispatch() {
    const hasData = this.#hasData, data = this.#data, type = this.#type || 'message';
    this.#data = '';
    this.#hasData = false;
    this.#type = '';
    if (!hasData) return;
    this.onEvent({type, data: data.endsWith('\n') ? data.slice(0, -1) : data, lastEventId: this.#lastEventId});
  }
}
