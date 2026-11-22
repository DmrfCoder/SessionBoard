import { ERROR_NAMES } from './constants.js';

// A protocol violation or failed verification. `code` is an ErrorCode value; messages are fixed
// strings and never carry key material or peer data.
export class RelayProtocolError extends Error {
  constructor(code, detail = '') {
    const name = ERROR_NAMES[code] ?? `error_${code}`;
    super(detail ? `${name}: ${detail}` : name);
    this.name = 'RelayProtocolError';
    this.code = code;
    this.detail = detail;
  }
}

// WebCrypto is missing: not a secure context (plain http), or an embedded browser without crypto.subtle.
export class CryptoUnavailableError extends Error {
  constructor() {
    super('当前浏览器环境不支持加密连接（需要 HTTPS 页面和 WebCrypto）');
    this.name = 'CryptoUnavailableError';
  }
}
