export const MAX_SOURCE_LENGTH = 40000;

const diagrams = new Map([
  ['flowchart', '流程图', 'flowchart', 'graph', 'flowchart-elk'],
  ['sequence', '时序图', 'sequenceDiagram'],
  ['state', '状态图', 'stateDiagram', 'stateDiagram-v2'],
  ['class', '类图', 'classDiagram', 'classDiagram-v2'],
  ['er', 'ER 图', 'erDiagram'],
  ['gantt', '甘特图', 'gantt'],
  ['mindmap', '思维导图', 'mindmap'],
  ['pie', '饼图', 'pie'],
  ['xychart', '统计图', 'xychart', 'xychart-beta'],
  ['gitGraph', 'Git 分支图', 'gitGraph'],
  ['timeline', '时间轴', 'timeline'],
  ['journey', '用户旅程图', 'journey'],
  ['quadrantChart', '四象限图', 'quadrantChart'],
  ['sankey', '桑基图', 'sankey', 'sankey-beta'],
  ['c4', '图表', 'C4Context', 'C4Container', 'C4Component', 'C4Dynamic', 'C4Deployment'],
  ['block', '图表', 'block', 'block-beta'],
  ['architecture', '图表', 'architecture', 'architecture-beta'],
  ['requirement', '图表', 'requirementDiagram'],
  ['kanban', '图表', 'kanban'],
  ['packet', '图表', 'packet', 'packet-beta'],
  ['radar', '图表', 'radar-beta'],
  ['treemap', '图表', 'treemap', 'treemap-beta'],
  ['zenuml', '图表', 'zenuml'],
  ['info', '图表', 'info'],
  ['treeView', '图表', 'treeView-beta'],
  ['eventmodeling', '图表', 'eventmodeling'],
  ['ishikawa', '图表', 'ishikawa', 'ishikawa-beta'],
  ['venn', '图表', 'venn-beta'],
  ['wardley', '图表', 'wardley-beta'],
  ['cynefin', '图表', 'cynefin-beta'],
  ['railroad', '图表', 'railroad-beta', 'railroad-ebnf-beta', 'railroad-abnf-beta', 'railroad-peg-beta'],
  ['swimlanes', '图表', 'swimlanes', 'swimlanes-beta'],
].flatMap(([type, label, ...headers]) => headers.map(header => [header.toLowerCase(), { type, label }])));

function directiveEnd(source) {
  let quote = '';
  for (let i = 3; i < source.length; i++) {
    const char = source[i];
    if (quote) {
      if (char === '\\') i++;
      else if (char === quote) quote = '';
    } else if (char === '"' || char === "'") {
      quote = char;
    } else if (source.startsWith('}%%', i)) {
      return i + 3;
    }
  }
  return -1;
}

export function detectMermaidDiagram(source) {
  if (typeof source !== 'string') return null;
  let body = source.trimStart();
  while (body) {
    if (/^---[\t ]*\r?\n/.test(body)) {
      const frontmatter = /^---[\t ]*\r?\n[\s\S]*?^---[\t ]*(?:\r?\n|$)/m.exec(body);
      if (!frontmatter) return null;
      body = body.slice(frontmatter[0].length).trimStart();
    } else if (body.startsWith('%%{')) {
      const end = directiveEnd(body);
      if (end < 0) return null;
      body = body.slice(end).trimStart();
    } else if (body.startsWith('%%')) {
      const newline = body.indexOf('\n');
      if (newline < 0) return null;
      body = body.slice(newline + 1).trimStart();
    } else {
      const header = /^([a-z][a-z\d-]*)(?=$|[\s;:]|%%)/i.exec(body)?.[1];
      const diagram = header && diagrams.get(header.toLowerCase());
      return diagram ? { ...diagram } : null;
    }
  }
  return null;
}
