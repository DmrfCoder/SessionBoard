// Zero-dependency ISO/IEC 18004 QR Code encoder (Byte mode, ECC Level M, Versions 1..12)
// and strict-CSP SVG DOM renderer (no inline style attributes, no external libraries).

const GF_EXP = new Uint8Array(512);
const GF_LOG = new Uint8Array(256);
{
  let x = 1;
  for (let i = 0; i < 255; i++) {
    GF_EXP[i] = x;
    GF_LOG[x] = i;
    x <<= 1;
    if (x & 0x100) x ^= 0x11d;
  }
  for (let i = 255; i < 512; i++) GF_EXP[i] = GF_EXP[i - 255];
}

function gfMul(a, b) {
  if (a === 0 || b === 0) return 0;
  return GF_EXP[GF_LOG[a] + GF_LOG[b]];
}

function rsGeneratorPoly(degree) {
  let poly = new Uint8Array([1]);
  for (let i = 0; i < degree; i++) {
    const next = new Uint8Array(poly.length + 1);
    const factor = GF_EXP[i];
    for (let j = 0; j < poly.length; j++) {
      next[j] ^= poly[j];
      next[j + 1] ^= gfMul(poly[j], factor);
    }
    poly = next;
  }
  return poly;
}

function rsComputeEcc(data, ecCount) {
  const gen = rsGeneratorPoly(ecCount);
  const rem = new Uint8Array(ecCount);
  for (let i = 0; i < data.length; i++) {
    const factor = data[i] ^ rem[0];
    for (let j = 0; j < ecCount - 1; j++) rem[j] = rem[j + 1];
    rem[ecCount - 1] = 0;
    if (factor !== 0) {
      for (let j = 0; j < ecCount; j++) {
        rem[j] ^= gfMul(gen[j + 1], factor);
      }
    }
  }
  return rem;
}

// ISO/IEC 18004 Table 9 for Error Correction Level M (index = version 1..12):
// [ecPerBlock, g1Blocks, g1Data, g2Blocks, g2Data]
const VERSION_M = [
  null,
  [10, 1, 16, 0, 0],   // V1  (21x21)  16 data codewords (14 bytes)
  [16, 1, 28, 0, 0],   // V2  (25x25)  28 data codewords (26 bytes)
  [26, 1, 44, 0, 0],   // V3  (29x29)  44 data codewords (42 bytes)
  [18, 2, 32, 0, 0],   // V4  (33x33)  64 data codewords (62 bytes)
  [24, 2, 43, 0, 0],   // V5  (37x37)  86 data codewords (84 bytes)
  [16, 4, 27, 0, 0],   // V6  (41x41) 108 data codewords (106 bytes)
  [18, 4, 31, 0, 0],   // V7  (45x45) 124 data codewords (122 bytes)
  [22, 2, 38, 2, 39],  // V8  (49x49) 154 data codewords (152 bytes)
  [22, 3, 36, 2, 37],  // V9  (53x53) 182 data codewords (180 bytes)
  [26, 4, 43, 1, 44],  // V10 (57x57) 216 data codewords (213 bytes)
  [30, 1, 50, 4, 51],  // V11 (61x61) 254 data codewords (251 bytes)
  [22, 6, 36, 2, 37],  // V12 (65x65) 290 data codewords (287 bytes)
];

// Alignment pattern center positions per version (ISO/IEC 18004 Annex E).
const ALIGNMENT_POS = [
  null,
  [],
  [6, 18],
  [6, 22],
  [6, 26],
  [6, 30],
  [6, 34],
  [6, 22, 38],
  [6, 24, 42],
  [6, 26, 46],
  [6, 28, 50],
  [6, 30, 54],
  [6, 32, 58],
];

function utf8Bytes(text) {
  if (typeof TextEncoder === 'function') {
    return new TextEncoder().encode(String(text));
  }
  const str = unescape(encodeURIComponent(String(text)));
  const out = new Uint8Array(str.length);
  for (let i = 0; i < str.length; i++) out[i] = str.charCodeAt(i);
  return out;
}

function chooseVersion(byteLen) {
  for (let ver = 1; ver < VERSION_M.length; ver++) {
    const [, g1b, g1d, g2b, g2d] = VERSION_M[ver];
    const totalDataCodewords = g1b * g1d + g2b * g2d;
    const countBits = ver < 10 ? 8 : 16;
    const neededBits = 4 + countBits + byteLen * 8;
    if (neededBits <= totalDataCodewords * 8) return ver;
  }
  throw new Error('QR 内容超出支持长度上限（287 字节）');
}

function encodeDataCodewords(bytes, version) {
  const [, g1b, g1d, g2b, g2d] = VERSION_M[version];
  const totalData = g1b * g1d + g2b * g2d;
  const bits = [];
  const pushBits = (val, count) => {
    for (let i = count - 1; i >= 0; i--) bits.push((val >>> i) & 1);
  };
  // Mode 0100 (Byte mode)
  pushBits(0b0100, 4);
  pushBits(bytes.length, version < 10 ? 8 : 16);
  for (let i = 0; i < bytes.length; i++) pushBits(bytes[i], 8);

  const maxBits = totalData * 8;
  const term = Math.min(4, maxBits - bits.length);
  for (let i = 0; i < term; i++) bits.push(0);
  while (bits.length % 8 !== 0) bits.push(0);

  const codewords = new Uint8Array(totalData);
  let idx = 0;
  for (let i = 0; i < bits.length; i += 8) {
    let b = 0;
    for (let j = 0; j < 8; j++) b = (b << 1) | bits[i + j];
    codewords[idx++] = b;
  }
  const pads = [0xec, 0x11];
  let padIdx = 0;
  while (idx < totalData) {
    codewords[idx++] = pads[padIdx];
    padIdx ^= 1;
  }
  return codewords;
}

function interleaveBlocks(dataCodewords, version) {
  const [ecPerBlock, g1b, g1d, g2b, g2d] = VERSION_M[version];
  const dataBlocks = [];
  const ecBlocks = [];
  let offset = 0;
  for (let i = 0; i < g1b; i++) {
    const slice = dataCodewords.slice(offset, offset + g1d);
    offset += g1d;
    dataBlocks.push(slice);
    ecBlocks.push(rsComputeEcc(slice, ecPerBlock));
  }
  for (let i = 0; i < g2b; i++) {
    const slice = dataCodewords.slice(offset, offset + g2d);
    offset += g2d;
    dataBlocks.push(slice);
    ecBlocks.push(rsComputeEcc(slice, ecPerBlock));
  }
  const maxDataLen = Math.max(g1d, g2d);
  const out = [];
  for (let i = 0; i < maxDataLen; i++) {
    for (const blk of dataBlocks) {
      if (i < blk.length) out.push(blk[i]);
    }
  }
  for (let i = 0; i < ecPerBlock; i++) {
    for (const blk of ecBlocks) out.push(blk[i]);
  }
  return new Uint8Array(out);
}

function bchFormatBits(mask) {
  // ECC Level M indicator = 0b00
  const data = (0b00 << 3) | (mask & 0x7);
  let rem = data << 10;
  for (let i = 14; i >= 10; i--) {
    if ((rem >>> i) & 1) rem ^= 0x537 << (i - 10);
  }
  return ((data << 10) | rem) ^ 0x5412;
}

function bchVersionBits(version) {
  let rem = version << 12;
  for (let i = 17; i >= 12; i--) {
    if ((rem >>> i) & 1) rem ^= 0x1f25 << (i - 12);
  }
  return (version << 12) | rem;
}

function createBaseMatrix(version) {
  const size = version * 4 + 17;
  const modules = Array.from({length: size}, () => new Uint8Array(size));
  const isFunc = Array.from({length: size}, () => new Uint8Array(size));

  const setFunc = (r, c, dark) => {
    if (r < 0 || r >= size || c < 0 || c >= size) return;
    modules[r][c] = dark ? 1 : 0;
    isFunc[r][c] = 1;
  };

  // Finder patterns + 1-module white separators
  const drawFinder = (top, left) => {
    for (let dr = -1; dr <= 7; dr++) {
      for (let dc = -1; dc <= 7; dc++) {
        const r = top + dr;
        const c = left + dc;
        if (r < 0 || r >= size || c < 0 || c >= size) continue;
        const inOuter = dr >= 0 && dr <= 6 && dc >= 0 && dc <= 6;
        const onBorder = dr === 0 || dr === 6 || dc === 0 || dc === 6;
        const inCore = dr >= 2 && dr <= 4 && dc >= 2 && dc <= 4;
        setFunc(r, c, inOuter && (onBorder || inCore));
      }
    }
  };
  drawFinder(0, 0);
  drawFinder(0, size - 7);
  drawFinder(size - 7, 0);

  // Alignment patterns
  const centers = ALIGNMENT_POS[version];
  for (const r of centers) {
    for (const c of centers) {
      if (isFunc[r][c]) continue;
      for (let dr = -2; dr <= 2; dr++) {
        for (let dc = -2; dc <= 2; dc++) {
          const dist = Math.max(Math.abs(dr), Math.abs(dc));
          setFunc(r + dr, c + dc, dist !== 1);
        }
      }
    }
  }

  // Timing patterns
  for (let i = 8; i < size - 8; i++) {
    if (!isFunc[6][i]) setFunc(6, i, i % 2 === 0);
    if (!isFunc[i][6]) setFunc(i, 6, i % 2 === 0);
  }

  // Dark module
  setFunc(4 * version + 9, 8, true);

  // Reserve format info strips
  for (let i = 0; i <= 8; i++) {
    if (i !== 6) {
      setFunc(8, i, false);
      setFunc(i, 8, false);
    }
  }
  for (let i = 0; i < 8; i++) setFunc(8, size - 1 - i, false);
  for (let i = 0; i < 7; i++) setFunc(size - 1 - i, 8, false);

  // Version information (version >= 7)
  if (version >= 7) {
    const bits = bchVersionBits(version);
    for (let i = 0; i < 18; i++) {
      const dark = Boolean((bits >>> i) & 1);
      const a = Math.floor(i / 3);
      const b = (i % 3) + size - 11;
      setFunc(a, b, dark);
      setFunc(b, a, dark);
    }
  }

  return {size, modules, isFunc};
}

function writeFormatInfo(modules, size, mask) {
  const bits = bchFormatBits(mask);
  const bit = (i) => ((bits >>> i) & 1);
  // First copy around top-left finder
  for (let i = 0; i <= 5; i++) modules[8][i] = bit(14 - i);
  modules[8][7] = bit(8);
  modules[8][8] = bit(7);
  modules[7][8] = bit(6);
  for (let i = 0; i <= 5; i++) modules[5 - i][8] = bit(5 - i);

  // Second copy split across bottom-left and top-right
  for (let i = 0; i < 7; i++) modules[size - 1 - i][8] = bit(14 - i);
  for (let i = 0; i < 8; i++) modules[8][size - 8 + i] = bit(7 - i);
}

function maskBit(mask, r, c) {
  switch (mask) {
    case 0: return ((r + c) % 2) === 0;
    case 1: return (r % 2) === 0;
    case 2: return (c % 3) === 0;
    case 3: return ((r + c) % 3) === 0;
    case 4: return ((Math.floor(r / 2) + Math.floor(c / 3)) % 2) === 0;
    case 5: return (((r * c) % 2) + ((r * c) % 3)) === 0;
    case 6: return ((((r * c) % 2) + ((r * c) % 3)) % 2) === 0;
    case 7: return ((((r + c) % 2) + ((r * c) % 3)) % 2) === 0;
    default: return false;
  }
}

function placeCodewords(modules, isFunc, size, codewords) {
  let bitIndex = 0;
  const totalBits = codewords.length * 8;
  let upward = true;
  for (let right = size - 1; right >= 1; right -= 2) {
    if (right === 6) right = 5;
    for (let step = 0; step < size; step++) {
      const r = upward ? (size - 1 - step) : step;
      for (let dx = 0; dx < 2; dx++) {
        const c = right - dx;
        if (isFunc[r][c]) continue;
        let dark = 0;
        if (bitIndex < totalBits) {
          dark = (codewords[bitIndex >>> 3] >>> (7 - (bitIndex & 7))) & 1;
          bitIndex++;
        }
        modules[r][c] = dark;
      }
    }
    upward = !upward;
  }
}

function penaltyScore(modules, size) {
  let score = 0;
  // N1: 5+ consecutive same-color modules in rows/cols
  for (let r = 0; r < size; r++) {
    let runColor = modules[r][0];
    let runLen = 1;
    for (let c = 1; c < size; c++) {
      if (modules[r][c] === runColor) {
        runLen++;
      } else {
        if (runLen >= 5) score += 3 + (runLen - 5);
        runColor = modules[r][c];
        runLen = 1;
      }
    }
    if (runLen >= 5) score += 3 + (runLen - 5);
  }
  for (let c = 0; c < size; c++) {
    let runColor = modules[0][c];
    let runLen = 1;
    for (let r = 1; r < size; r++) {
      if (modules[r][c] === runColor) {
        runLen++;
      } else {
        if (runLen >= 5) score += 3 + (runLen - 5);
        runColor = modules[r][c];
        runLen = 1;
      }
    }
    if (runLen >= 5) score += 3 + (runLen - 5);
  }
  // N2: 2x2 same-color blocks
  for (let r = 0; r < size - 1; r++) {
    for (let c = 0; c < size - 1; c++) {
      const v = modules[r][c];
      if (v === modules[r][c + 1] && v === modules[r + 1][c] && v === modules[r + 1][c + 1]) {
        score += 3;
      }
    }
  }
  // N3: finder-like pattern 1011101 with 4 white modules on either side
  const matchFinderLike = (arr, start) => {
    const a = arr[start] === 1 && arr[start + 1] === 0 && arr[start + 2] === 1 && arr[start + 3] === 1
      && arr[start + 4] === 1 && arr[start + 5] === 0 && arr[start + 6] === 1
      && arr[start + 7] === 0 && arr[start + 8] === 0 && arr[start + 9] === 0 && arr[start + 10] === 0;
    const b = arr[start] === 0 && arr[start + 1] === 0 && arr[start + 2] === 0 && arr[start + 3] === 0
      && arr[start + 4] === 1 && arr[start + 5] === 0 && arr[start + 6] === 1 && arr[start + 7] === 1
      && arr[start + 8] === 1 && arr[start + 9] === 0 && arr[start + 10] === 1;
    return a || b;
  };
  const colBuf = new Uint8Array(size);
  for (let r = 0; r < size; r++) {
    for (let c = 0; c <= size - 11; c++) {
      if (matchFinderLike(modules[r], c)) score += 40;
    }
  }
  for (let c = 0; c < size; c++) {
    for (let r = 0; r < size; r++) colBuf[r] = modules[r][c];
    for (let r = 0; r <= size - 11; r++) {
      if (matchFinderLike(colBuf, r)) score += 40;
    }
  }
  // N4: dark ratio balance
  let dark = 0;
  for (let r = 0; r < size; r++) {
    for (let c = 0; c < size; c++) dark += modules[r][c];
  }
  const pct = (dark * 100) / (size * size);
  const k = Math.floor(Math.abs(pct - 50) / 5);
  score += k * 10;
  return score;
}

export function encodeQrMatrix(text) {
  const bytes = utf8Bytes(text);
  const version = chooseVersion(bytes.length);
  const dataCodewords = encodeDataCodewords(bytes, version);
  const allCodewords = interleaveBlocks(dataCodewords, version);
  const {size, modules, isFunc} = createBaseMatrix(version);
  placeCodewords(modules, isFunc, size, allCodewords);

  let bestMask = 0;
  let bestScore = Infinity;
  let bestGrid = null;

  for (let mask = 0; mask < 8; mask++) {
    const trial = modules.map((row) => new Uint8Array(row));
    for (let r = 0; r < size; r++) {
      for (let c = 0; c < size; c++) {
        if (!isFunc[r][c] && maskBit(mask, r, c)) trial[r][c] ^= 1;
      }
    }
    writeFormatInfo(trial, size, mask);
    const sc = penaltyScore(trial, size);
    if (sc < bestScore) {
      bestScore = sc;
      bestMask = mask;
      bestGrid = trial;
    }
  }

  return {
    version,
    size,
    mask: bestMask,
    modules: bestGrid,
    isDark(r, c) {
      return Boolean(bestGrid[r]?.[c]);
    },
  };
}

export function qrSvgPath(matrix, quietZone = 4) {
  const {size, modules} = matrix;
  const parts = [];
  for (let r = 0; r < size; r++) {
    const row = modules[r];
    let c = 0;
    while (c < size) {
      if (!row[c]) {
        c++;
        continue;
      }
      const start = c;
      while (c < size && row[c]) c++;
      const run = c - start;
      parts.push(`M${start + quietZone} ${r + quietZone}h${run}v1h-${run}z`);
    }
  }
  return parts.join('');
}

export function createQrSvgElement(doc, text, {
  quietZone = 4,
  label = '手机配对二维码',
  className = 'tatai-qr-svg',
} = {}) {
  const matrix = encodeQrMatrix(text);
  const viewSize = matrix.size + quietZone * 2;
  const svgNS = 'http://www.w3.org/2000/svg';
  const make = (tag) => (typeof doc.createElementNS === 'function'
    ? doc.createElementNS(svgNS, tag)
    : doc.createElement(tag));

  const svg = make('svg');
  svg.setAttribute('viewBox', `0 0 ${viewSize} ${viewSize}`);
  svg.setAttribute('role', 'img');
  svg.setAttribute('aria-label', label);
  svg.setAttribute('class', className);
  svg.setAttribute('shape-rendering', 'crispEdges');

  const bg = make('rect');
  bg.setAttribute('x', '0');
  bg.setAttribute('y', '0');
  bg.setAttribute('width', String(viewSize));
  bg.setAttribute('height', String(viewSize));
  bg.setAttribute('fill', '#ffffff');

  const path = make('path');
  path.setAttribute('d', qrSvgPath(matrix, quietZone));
  path.setAttribute('fill', '#111827');

  svg.append(bg, path);
  return svg;
}
