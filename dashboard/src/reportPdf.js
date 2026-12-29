// Сборка PDF-отчёта в браузере. Стиль повторяет светлую тему дашборда:
// светлый фон, белые карточки, фиолетовый акцент.
import { jsPDF } from 'jspdf';
import {
  LEVELS,
  localizeCweText,
  localizeFindingMessage,
  semgrepSeverityLabel,
  severityLabel,
  typeLabel,
} from './gigachatReport';
import regularFontUrl from './assets/fonts/DejaVuSans.ttf?url';
import boldFontUrl from './assets/fonts/DejaVuSans-Bold.ttf?url';

const FONT = 'DejaVuSans';
const PAGE_W = 595.28;
const PAGE_H = 841.89;
const MARGIN = 40;
const CONTENT_W = PAGE_W - MARGIN * 2;
const BOTTOM = PAGE_H - 52;

const C = {
  bg: [244, 245, 251],
  surface: [255, 255, 255],
  surfaceUp: [243, 238, 255],
  border: [228, 230, 241],
  text: [20, 21, 31],
  white: [255, 255, 255],
  muted: [102, 107, 125],
  accent: [109, 40, 217],
  accentDeep: [109, 40, 217],
  good: [21, 128, 61],
  critical: [220, 38, 38],
  high: [234, 88, 12],
  medium: [217, 119, 6],
  low: [29, 78, 216],
};

// Цвета тёмной шапки: в светлой теме сайта герой остаётся фиолетовым.
const HERO = {
  muted: [212, 203, 234],
  card: [47, 33, 86],
  cardBorder: [104, 84, 154],
  logo: [124, 58, 237],
  gradientFrom: [27, 22, 48],
  gradientTo: [72, 38, 122],
};

const LEVEL_COLORS = {
  critical: C.critical,
  high: C.high,
  medium: C.medium,
  low: C.low,
};

const COMPARISON_LABELS = {
  issues: 'Проблем SonarQube',
  bugs: 'Баги',
  code_smells: 'Код-смеллы',
  vulnerabilities: 'Уязвимости',
  coverage: 'Покрытие тестами',
  sqale_index: 'Технический долг',
  duplicated_lines_density: 'Дублирование кода',
  open_issues: 'Открытые issues репозитория',
  commits_last_90_days: 'Коммиты за 90 дней',
  active_authors_last_90_days: 'Активные авторы',
  contributors: 'Участники',
};

function b64FromBuffer(buffer) {
  const bytes = new Uint8Array(buffer);
  let binary = '';
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
  }
  return btoa(binary);
}

let fontsPromise = null;

function loadFonts() {
  if (!fontsPromise) {
    fontsPromise = Promise.all([fetch(regularFontUrl), fetch(boldFontUrl)])
      .then((responses) => {
        if (responses.some((response) => !response.ok)) {
          throw new Error('не удалось загрузить шрифт для PDF');
        }
        return Promise.all(responses.map((response) => response.arrayBuffer()));
      })
      .then(([regular, bold]) => ({
        regular: b64FromBuffer(regular),
        bold: b64FromBuffer(bold),
      }))
      .catch((error) => {
        fontsPromise = null;
        throw error;
      });
  }
  return fontsPromise;
}

function mix(color, base, alpha) {
  return [
    Math.round(color[0] * alpha + base[0] * (1 - alpha)),
    Math.round(color[1] * alpha + base[1] * (1 - alpha)),
    Math.round(color[2] * alpha + base[2] * (1 - alpha)),
  ];
}

function formatDateTime(timestamp) {
  if (!timestamp) return null;
  const date = new Date(timestamp);
  if (Number.isNaN(date.getTime())) return null;
  return new Intl.DateTimeFormat('ru-RU', {
    day: 'numeric',
    month: 'short',
    hour: '2-digit',
    minute: '2-digit',
  }).format(date);
}

function formatDateTimeFull(timestamp) {
  if (!timestamp) return null;
  const date = new Date(timestamp);
  if (Number.isNaN(date.getTime())) return null;
  return new Intl.DateTimeFormat('ru-RU', {
    day: 'numeric',
    month: 'long',
    year: 'numeric',
  }).format(date);
}

function formatNumber(value, digits = 0) {
  const number = Number(value);
  if (!Number.isFinite(number)) return String(value ?? '—');
  return new Intl.NumberFormat('ru-RU', { maximumFractionDigits: digits }).format(number);
}

function plural(count, one, few, many) {
  const mod10 = count % 10;
  const mod100 = count % 100;
  if (mod10 === 1 && mod100 !== 11) return one;
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return few;
  return many;
}

function comparisonSuffix(key) {
  if (key === 'coverage' || key === 'duplicated_lines_density') return '%';
  if (key === 'sqale_index') return ' мин';
  return '';
}

function formatComparisonValue(value, key) {
  if (value === null || value === undefined) return '—';
  const number = Number(value);
  const text = Number.isFinite(number) ? formatNumber(number, 2) : String(value);
  return `${text}${comparisonSuffix(key)}`;
}

function formatPercent(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return '—';
  const sign = number > 0 ? '+' : '';
  return `${sign}${formatNumber(number, 1)}%`;
}

function formatComparisonDelta(item) {
  if (item.delta === null || item.delta === undefined) return '—';
  const delta = Number(item.delta);
  if (!Number.isFinite(delta)) return '—';
  const sign = delta > 0 ? '+' : '';
  const deltaText = `${sign}${formatNumber(delta, 2)}${comparisonSuffix(item.key)}`;
  if (item.delta_percent === null || item.delta_percent === undefined) return deltaText;
  return `${deltaText} (${formatPercent(item.delta_percent)})`;
}

function heroLead(report, data) {
  if (!data) {
    return 'История проверок пуста. Запустите проверку репозитория, и результат появится в отчёте.';
  }
  if (!report) {
    return 'GigaChat-объяснения для этой проверки не сохранены — показаны метрики и проблемы из отчётов SonarQube и Semgrep.';
  }
  if (report.counts.total > 0) {
    return `GigaChat объяснил ${report.counts.total} ${plural(report.counts.total, 'проблему', 'проблемы', 'проблем')} из отчётов SonarQube и Semgrep и расставил их по важности — от критичных к косметическим.`;
  }
  return 'SonarQube и Semgrep не нашли проблем в этом проекте — проверка чистая.';
}

class ReportBuilder {
  constructor(doc, projectLabel) {
    this.doc = doc;
    this.projectLabel = projectLabel;
    this.y = MARGIN;
    this.page = 1;
  }

  paintPage() {
    this.doc.setFillColor(...C.bg);
    this.doc.rect(0, 0, PAGE_W, PAGE_H, 'F');
  }

  newPage() {
    this.doc.addPage();
    this.page += 1;
    this.paintPage();
    this.y = MARGIN;
  }

  ensure(height) {
    if (this.y + height > BOTTOM) this.newPage();
  }

  font(bold, size, color) {
    this.doc.setFont(FONT, bold ? 'bold' : 'normal');
    this.doc.setFontSize(size);
    if (color) this.doc.setTextColor(...color);
  }

  // Разбивает массив отрезков текста на строки по ширине.
  wrap(segments, width, size) {
    const doc = this.doc;
    doc.setFontSize(size);
    const lines = [];
    let line = [];
    let lineWidth = 0;

    const flush = () => {
      if (line.length) lines.push({ tokens: line, width: lineWidth });
      line = [];
      lineWidth = 0;
    };

    const pushToken = (text, bold, color) => {
      doc.setFont(FONT, bold ? 'bold' : 'normal');
      const spaceWidth = doc.getTextWidth(' ');
      let token = text;
      // Слишком длинное слово режем по символам, чтобы оно влезло в строку.
      while (token) {
        let part = token;
        while (part.length > 1 && doc.getTextWidth(part) > width) {
          part = part.slice(0, -1);
        }
        const w = doc.getTextWidth(part);
        const advance = w + spaceWidth;
        if (line.length && lineWidth + advance - spaceWidth > width) flush();
        line.push({ text: part, bold, color, advance });
        lineWidth += advance;
        token = token.slice(part.length);
      }
    };

    for (const segment of segments) {
      const words = String(segment.text ?? '').split(/\s+/).filter(Boolean);
      for (const word of words) pushToken(word, segment.bold, segment.color || C.text);
    }
    flush();
    return lines;
  }

  drawLines(lines, x, size, lh) {
    this.doc.setFontSize(size);
    for (const line of lines) {
      if (this.y + lh > BOTTOM) this.newPage();
      let cursor = x;
      for (const token of line.tokens) {
        this.doc.setFont(FONT, token.bold ? 'bold' : 'normal');
        this.doc.setTextColor(...token.color);
        this.doc.text(token.text, cursor, this.y + size);
        cursor += token.advance;
      }
      this.y += lh;
    }
  }

  paragraph(segments, { x = MARGIN, width = CONTENT_W, size = 9, lh = size * 1.42, after = 5, color = C.text } = {}) {
    const normalized = segments.map((s) => ({ ...s, color: s.color || color }));
    const lines = this.wrap(normalized, width, size);
    this.drawLines(lines, x, size, lh);
    this.y += after;
    return lines.length;
  }

  paragraphHeight(segments, { width = CONTENT_W, size = 9, lh = size * 1.42, after = 5, color = C.text } = {}) {
    const normalized = segments.map((s) => ({ ...s, color: s.color || color }));
    return this.wrap(normalized, width, size).length * lh + after;
  }

  pill(x, y, text, color) {
    const doc = this.doc;
    this.font(true, 7, color);
    const w = doc.getTextWidth(text) + 12;
    doc.setFillColor(...mix(color, C.surface, 0.2));
    doc.roundedRect(x, y, w, 14, 7, 7, 'F');
    doc.setTextColor(...color);
    doc.text(text, x + 6, y + 9.6);
    return w;
  }

  sectionTitle(title, subtitle) {
    this.ensure(46);
    if (this.y > MARGIN + 6) this.y += 8;
    const doc = this.doc;
    this.font(true, 11, C.muted);
    doc.text('▾', MARGIN, this.y + 12);
    this.font(true, 14, C.text);
    doc.text(title, MARGIN + 15, this.y + 12);
    this.y += 22;
    if (subtitle) {
      this.paragraph([{ text: subtitle, color: C.muted }], { size: 8.5, after: 9 });
    } else {
      this.y += 3;
    }
  }

  banner(lead, meta, kpis) {
    const pad = 24;
    const innerX = MARGIN + pad;
    const innerW = CONTENT_W - pad * 2;
    const title = 'Технический долг человеческим языком';
    const doc = this.doc;

    // Заранее считаем высоту шапки: фон, KPI и текст рисуются одним блоком.
    const leadLH = 9.5 * 1.45;
    const leadLines = this.wrap([{ text: lead, color: HERO.muted }], innerW, 9.5);
    const metaBlocks = meta.map((line) =>
      this.wrap(
        line.map((part) => ({
          text: part.text,
          bold: Boolean(part.bold),
          color: part.bold ? C.white : HERO.muted,
        })),
        innerW,
        8.5,
      ),
    );
    const metaH = metaBlocks.reduce((sum, lines) => sum + lines.length * 11.5, 0) + (metaBlocks.length ? 8 : 0);

    const cols = 3;
    const gap = 10;
    const cardW = (innerW - gap * (cols - 1)) / cols;
    const cardH = 58;
    const rows = kpis?.length ? Math.ceil(kpis.length / cols) : 0;
    const kpiH = rows ? rows * cardH + (rows - 1) * gap : 0;

    const height =
      pad + 34 + 14 + metaH + 12 + 34 + leadLines.length * leadLH + (rows ? 16 + kpiH : 0) + pad;

    this.ensure(height);
    const top = this.y;

    // Градиентный фон героя, обрезанный по скруглённому прямоугольнику.
    doc.saveGraphicsState();
    doc.roundedRect(MARGIN, top, CONTENT_W, height, 18, 18);
    doc.clip();
    doc.discardPath();
    const strips = 60;
    for (let i = 0; i < strips; i += 1) {
      const t = i / (strips - 1);
      doc.setFillColor(
        Math.round(HERO.gradientFrom[0] + (HERO.gradientTo[0] - HERO.gradientFrom[0]) * t),
        Math.round(HERO.gradientFrom[1] + (HERO.gradientTo[1] - HERO.gradientFrom[1]) * t),
        Math.round(HERO.gradientFrom[2] + (HERO.gradientTo[2] - HERO.gradientFrom[2]) * t),
      );
      doc.rect(MARGIN + (CONTENT_W * i) / strips - 0.5, top, CONTENT_W / strips + 1, height, 'F');
    }
    doc.restoreGraphicsState();

    // Логотип и название.
    doc.setFillColor(...HERO.logo);
    doc.roundedRect(innerX, top + pad, 34, 34, 10, 10, 'F');
    this.font(true, 12, C.white);
    doc.text('TD', innerX + 17, top + pad + 21.5, { align: 'center' });
    this.font(true, 13, C.white);
    doc.text('TechDebtManager', innerX + 44, top + pad + 14.5);
    this.font(false, 6.8, HERO.muted);
    doc.text('SONARQUBE + SEMGREP → GIGACHAT → REACT', innerX + 44, top + pad + 27);

    // Дата формирования.
    this.font(false, 8, HERO.muted);
    const formed = `Отчёт сформирован ${formatDateTimeFull(Date.now())}`;
    doc.text(formed, MARGIN + CONTENT_W - pad, top + pad + 14.5, { align: 'right' });

    // Параметры проверки.
    this.y = top + pad + 34 + 14;
    for (const lines of metaBlocks) {
      this.drawLines(lines, innerX, 8.5, 11.5);
    }
    if (metaBlocks.length) this.y += 8;

    this.y += 12;
    this.font(true, 20, C.white);
    doc.text(title, innerX, this.y + 15);
    this.y += 34;

    this.drawLines(leadLines, innerX, 9.5, leadLH);

    // Карточки KPI внутри тёмной шапки.
    if (rows) {
      this.y += 16;
      const gridTop = this.y;
      kpis.forEach((item, index) => {
        const col = index % cols;
        const row = Math.floor(index / cols);
        const x = innerX + col * (cardW + gap);
        const y = gridTop + row * (cardH + gap);
        doc.setFillColor(...HERO.card);
        doc.roundedRect(x, y, cardW, cardH, 10, 10, 'F');
        doc.setDrawColor(...HERO.cardBorder);
        doc.setLineWidth(0.6);
        doc.roundedRect(x, y, cardW, cardH, 10, 10, 'S');
        this.font(false, 7.5, HERO.muted);
        doc.text(String(item.label), x + 11, y + 17);
        this.font(true, 14, C.white);
        const value = String(item.value);
        const maxW = cardW - 22;
        if (doc.getTextWidth(value) > maxW) {
          this.font(true, 11, C.white);
        }
        doc.text(value, x + 11, y + 36);
        this.font(false, 7, HERO.muted);
        doc.text(String(item.hint || ''), x + 11, y + 50);
      });
      this.y = gridTop + kpiH;
    }

    this.y = top + height + 18;
  }

  metricGrid(items, cols = 3) {
    if (!items.length) return;
    const gap = 10;
    const cardW = (CONTENT_W - gap * (cols - 1)) / cols;
    const cardH = 40;
    const doc = this.doc;
    items.forEach((item, index) => {
      const col = index % cols;
      const row = Math.floor(index / cols);
      if (col === 0) this.ensure(cardH + gap);
      const x = MARGIN + col * (cardW + gap);
      const y = this.y;
      doc.setFillColor(...C.surface);
      doc.roundedRect(x, y, cardW, cardH, 8, 8, 'F');
      doc.setDrawColor(...C.border);
      doc.setLineWidth(0.6);
      doc.roundedRect(x, y, cardW, cardH, 8, 8, 'S');
      this.font(true, 6.5, C.muted);
      doc.text(String(item.label).toUpperCase(), x + 10, y + 14);
      this.font(true, 11, C.text);
      doc.text(String(item.value), x + 10, y + 31);
      if (col === cols - 1 || index === items.length - 1) this.y += cardH + gap;
    });
  }

  findingCard(finding) {
    const pad = 12;
    const innerW = CONTENT_W - pad * 2;
    const levelColor = LEVEL_COLORS[finding.level] || C.muted;
    const levelLabel = LEVELS[finding.level]?.label || finding.level || 'Проблема';

    const header = [
      ...(finding.rank ? [{ text: `${finding.rank}. `, bold: true, color: C.accent }] : []),
      { text: `${levelLabel}  `, bold: true, color: levelColor },
      { text: `${finding.typeLabel} · `, color: C.muted },
      { text: finding.file || 'файл не указан', bold: true, color: C.text },
      ...(finding.line ? [{ text: `:${finding.line}`, bold: true, color: C.text }] : []),
    ];

    const paras = [];
    paras.push({ segments: header, size: 9.2, lh: 9.2 * 1.4, after: 5 });
    if (finding.what) {
      paras.push({
        segments: [
          { text: 'Что не так. ', bold: true, color: C.accent },
          { text: finding.what },
        ],
        size: 8.8,
        after: 4,
      });
    }
    if (finding.why) {
      paras.push({
        segments: [
          { text: 'Почему это важно. ', bold: true, color: C.accent },
          { text: finding.why, color: C.muted },
        ],
        size: 8.8,
        after: 4,
      });
    }
    if (finding.reason) {
      paras.push({
        segments: [
          { text: 'Почему такой приоритет. ', bold: true, color: C.accent },
          { text: finding.reason, color: C.muted },
        ],
        size: 8.8,
        after: 4,
      });
    }
    if (finding.recommendation) {
      paras.push({
        segments: [
          { text: 'Рекомендация. ', bold: true, color: C.good },
          { text: finding.recommendation },
        ],
        size: 8.8,
        after: 4,
      });
    }
    if (finding.sonar) {
      const semgrep = finding.sonar.semgrep_severity
        ? ` · ${semgrepSeverityLabel(finding.sonar.semgrep_severity)}`
        : '';
      paras.push({
        segments: [
          {
            text: `${finding.sonar.source === 'semgrep' ? 'Semgrep' : 'SonarQube'}: ${severityLabel(finding.sonar.severity)} · правило ${finding.sonar.rule}${semgrep}`,
            color: C.muted,
          },
        ],
        size: 7.6,
        after: 0,
      });
    }

    const measured = paras.map((p) => ({
      ...p,
      lines: this.wrap(p.segments.map((s) => ({ ...s, color: s.color || C.text })), innerW, p.size),
    }));
    const contentH = measured.reduce((sum, p) => sum + p.lines.length * p.size * 1.42 + p.after, 0);
    const cardH = contentH + pad * 2 - 3;

    // Карточка не должна разрываться между страницами.
    if (cardH < BOTTOM - MARGIN) this.ensure(cardH);
    const doc = this.doc;
    const top = this.y;
    const drawBackground = cardH < BOTTOM - MARGIN;
    if (drawBackground) {
      doc.setFillColor(...C.surface);
      doc.roundedRect(MARGIN, top, CONTENT_W, cardH, 10, 10, 'F');
      doc.setDrawColor(...C.border);
      doc.setLineWidth(0.6);
      doc.roundedRect(MARGIN, top, CONTENT_W, cardH, 10, 10, 'S');
      // Цветная полоска уровня слева.
      doc.setFillColor(...levelColor);
      doc.roundedRect(MARGIN, top + 10, 3, cardH - 20, 1.5, 1.5, 'F');
    }
    this.y = top + pad;
    for (const p of measured) {
      this.drawLines(p.lines, MARGIN + pad, p.size, p.size * 1.42);
      this.y += p.after;
    }
    this.y = top + cardH + 9;
  }

  comparisonTable(comparison) {
    const doc = this.doc;
    const colX = [MARGIN + 10, MARGIN + 232, MARGIN + 322, MARGIN + 402];
    const widths = [212, 80, 72, 105];
    const rowH = 20;

    const drawHead = () => {
      this.ensure(rowH + 2);
      doc.setFillColor(...C.surfaceUp);
      doc.roundedRect(MARGIN, this.y, CONTENT_W, rowH, 5, 5, 'F');
      const heads = ['Метрика', 'До', 'После', 'Изменение'];
      this.font(true, 7.5, C.muted);
      heads.forEach((text, i) => doc.text(text, colX[i], this.y + 13));
      this.y += rowH + 4;
    };
    drawHead();

    const rows = comparison.metrics || [];
    rows.forEach((item, index) => {
      const labelLines = this.wrap([{ text: COMPARISON_LABELS[item.key] || item.key, color: C.text }], widths[0], 8.5);
      const rowHeight = Math.max(rowH, labelLines.length * 11 + 8);
      if (this.y + rowHeight > BOTTOM) {
        this.newPage();
        drawHead();
      }
      const rowTop = this.y;
      if (index % 2 === 0) {
        doc.setFillColor(...C.surface);
        doc.roundedRect(MARGIN, rowTop, CONTENT_W, rowHeight, 5, 5, 'F');
      }
      this.y = rowTop;
      this.drawLines(labelLines, colX[0], 8.5, 11);
      this.font(false, 8.5, C.text);
      doc.setTextColor(...C.text);
      doc.text(formatComparisonValue(item.before, item.key), colX[1], rowTop + 13);
      doc.text(formatComparisonValue(item.after, item.key), colX[2], rowTop + 13);
      const delta = Number(item.delta);
      let deltaColor = C.muted;
      if (Number.isFinite(delta) && delta !== 0) {
        const improved = item.direction === 'up' ? delta > 0 : delta < 0;
        deltaColor = improved ? C.good : C.high;
      }
      this.font(true, 8.5, deltaColor);
      doc.text(formatComparisonDelta(item), colX[3], rowTop + 13);
      this.y = rowTop + rowHeight;
    });
    this.y += 8;
  }

  footer() {
    const doc = this.doc;
    const total = doc.getNumberOfPages();
    for (let i = 1; i <= total; i += 1) {
      doc.setPage(i);
      doc.setDrawColor(...C.border);
      doc.setLineWidth(0.5);
      doc.line(MARGIN, PAGE_H - 40, PAGE_W - MARGIN, PAGE_H - 40);
      this.font(false, 7.5, C.muted);
      doc.text(`TechDebtManager · ${this.projectLabel}`, MARGIN, PAGE_H - 26);
      doc.text(`Страница ${i} из ${total}`, PAGE_W - MARGIN, PAGE_H - 26, { align: 'right' });
    }
  }
}

function safeFileName(text) {
  return String(text || 'project')
    .replace(/[\\/:*?"<>|\s]+/g, '-')
    .replace(/-+/g, '-')
    .replace(/^-|-$/g, '')
    .slice(0, 80) || 'project';
}

export async function downloadReportPdf({
  project,
  projectKey,
  runId,
  report,
  sonar,
  semgrep,
  roadmapData,
  comparisonData,
  repoMetrics,
  kpis,
  qualityGate,
  lastCommit,
  scannedAt,
  scanDuration,
  branchName,
  findings,
  sonarIssues,
  metrics,
}) {
  const fonts = await loadFonts();
  const doc = new jsPDF({ unit: 'pt', format: 'a4' });
  doc.addFileToVFS('DejaVuSans.ttf', fonts.regular);
  doc.addFileToVFS('DejaVuSans-Bold.ttf', fonts.bold);
  doc.addFont('DejaVuSans.ttf', FONT, 'normal');
  doc.addFont('DejaVuSans-Bold.ttf', FONT, 'bold');

  const label = [project?.repo || projectKey, branchName || project?.branch]
    .filter(Boolean)
    .join(' · ') || 'проект';
  const b = new ReportBuilder(doc, label);
  b.paintPage();

  // Шапка: название, описание и краткие параметры проверки.
  const meta = [];
  const metaLine1 = [];
  if (projectKey) metaLine1.push({ text: 'проект: ', bold: false }, { text: projectKey, bold: true });
  if (branchName) metaLine1.push({ text: '   ветка: ', bold: false }, { text: branchName, bold: true });
  const ncloc = metrics?.ncloc;
  if (ncloc !== undefined) metaLine1.push({ text: '   ncloc: ', bold: false }, { text: formatNumber(ncloc), bold: true });
  if (scannedAt) metaLine1.push({ text: '   проверено: ', bold: false }, { text: scannedAt, bold: true });
  if (scanDuration) metaLine1.push({ text: '   сканирование: ', bold: false }, { text: scanDuration, bold: true });
  if (metaLine1.length) meta.push(metaLine1);

  const metaLine2 = [];
  if (lastCommit) metaLine2.push({ text: 'последний коммит: ', bold: false }, { text: lastCommit, bold: true });
  if (qualityGate && qualityGate !== '—') {
    metaLine2.push({ text: '   Quality Gate: ', bold: false }, { text: String(qualityGate), bold: true });
  }
  if (runId) metaLine2.push({ text: '   проверка: ', bold: false }, { text: String(runId), bold: true });
  if (metaLine2.length) meta.push(metaLine2);

  b.banner(heroLead(report, { report, sonar }), meta, kpis);

  // Метрики репозитория.
  if (repoMetrics && Object.keys(repoMetrics).length > 0) {
    const provider = repoMetrics.provider === 'gitlab' ? 'GitLab' : 'GitHub';
    const fetchedAt = repoMetrics.fetched_at
      ? `, получены ${formatDateTime(repoMetrics.fetched_at) || repoMetrics.fetched_at}`
      : '';
    b.sectionTitle('Метрики репозитория', `Источник — ${provider} API${fetchedAt}`);
    const items = [
      ['Звёзды', repoMetrics.stars],
      ['Форки', repoMetrics.forks],
      ['Открытые issues', repoMetrics.open_issues],
      ['Коммиты за 90 дней', repoMetrics.commits_last_90_days],
      ['Активные авторы', repoMetrics.active_authors_last_90_days],
      ['Участники', repoMetrics.contributors],
      [
        'Среднее время до merge',
        repoMetrics.avg_merge_hours === null || repoMetrics.avg_merge_hours === undefined
          ? null
          : `${repoMetrics.avg_merge_hours} ч`,
      ],
      ['Последняя активность', formatDateTimeFull(repoMetrics.pushed_at)],
    ]
      .filter(([, value]) => value !== null && value !== undefined && value !== '')
      .map(([itemLabel, value]) => ({
        label: itemLabel,
        value: typeof value === 'number' ? formatNumber(value) : String(value),
      }));
    b.metricGrid(items);
  }

  // Приоритизация.
  const prioritization = roadmapData?.prioritization || [];
  if (prioritization.length) {
    const source = roadmapData.source?.includes('ml')
      ? 'ML-модель (логистическая регрессия)'
      : 'GigaChat';
    b.sectionTitle(
      'Приоритизация',
      `${source}: технический риск × бизнес-критичность, итог 1–100`,
    );
    for (const item of prioritization) {
      const color = LEVEL_COLORS[item.level] || C.muted;
      const levelLabel = LEVELS[item.level]?.label || item.level;
      const segments = [
        { text: `${item.rank}. `, bold: true, color: C.accent },
        { text: `${levelLabel} · `, bold: true, color },
        { text: item.file || '', bold: true },
        ...(item.line ? [{ text: `:${item.line}`, bold: true }] : []),
      ];
      const titleLines = b.wrap([{ text: item.title, color: C.text }], CONTENT_W - 12, 8.8);
      const metaText = `Риск: ${item.technical_risk}/10 · Бизнес-критичность: ${item.business_criticality}/10 · Приоритет: ${item.score}/100`;
      const reasonSegments = item.reason
        ? [
            { text: 'Почему такой приоритет. ', bold: true, color: C.accent },
            { text: item.reason, color: C.muted },
          ]
        : null;
      const headerLines = b.wrap(segments.map((s) => ({ ...s, color: s.color || C.text })), CONTENT_W - 12, 8.8);
      const metaLines = b.wrap([{ text: metaText, color: C.muted }], CONTENT_W - 12, 7.8);
      const reasonLines = reasonSegments
        ? b.wrap(reasonSegments, CONTENT_W - 12, 8.3)
        : [];
      const cardH =
        14 +
        headerLines.length * 12 +
        titleLines.length * 12 +
        metaLines.length * 11 +
        reasonLines.length * 11.5 +
        (reasonLines.length ? 4 : 0) +
        8;
      b.ensure(cardH);
      const top = b.y;
      doc.setFillColor(...C.surface);
      doc.roundedRect(MARGIN, top, CONTENT_W, cardH, 8, 8, 'F');
      doc.setDrawColor(...C.border);
      doc.setLineWidth(0.6);
      doc.roundedRect(MARGIN, top, CONTENT_W, cardH, 8, 8, 'S');
      b.y = top + 12;
      b.drawLines(headerLines, MARGIN + 10, 8.8, 12);
      b.drawLines(titleLines, MARGIN + 10, 8.8, 12);
      b.drawLines(metaLines, MARGIN + 10, 7.8, 11);
      if (reasonLines.length) {
        b.y += 2;
        b.drawLines(reasonLines, MARGIN + 10, 8.3, 11.5);
      }
      b.y = top + cardH + 8;
    }
  }

  // Roadmap.
  const phases = roadmapData?.roadmap?.phases || [];
  if (phases.length) {
    b.sectionTitle(
      'Roadmap модернизации',
      'План работ от GigaChat: порядок, сроки и ожидаемый эффект',
    );
    if (roadmapData.roadmap.summary) {
      b.paragraph([{ text: roadmapData.roadmap.summary }], { size: 9, after: 8 });
    }
    for (const phase of phases) {
      b.ensure(40);
      const titleSegments = [
        { text: phase.name, bold: true, color: C.text },
        ...(phase.period ? [{ text: `   ${phase.period}`, bold: false, color: C.accent }] : []),
      ];
      b.paragraph(titleSegments, { size: 10.5, after: 3 });
      if (phase.goal) b.paragraph([{ text: phase.goal, color: C.muted }], { size: 8.8, after: 5 });
      for (const item of phase.items || []) {
        const color = LEVEL_COLORS[item.priority] || C.muted;
        const levelLabel = LEVELS[item.priority]?.label || item.priority || '';
        b.paragraph(
          [
            { text: `${levelLabel}  `, bold: true, color },
            { text: item.action, bold: true, color: C.text },
          ],
          { x: MARGIN + 10, width: CONTENT_W - 10, size: 8.8, after: 2 },
        );
        const metaParts = [];
        if (item.file) metaParts.push(`${item.file}${item.line ? `:${item.line}` : ''}`);
        if (item.effort && item.effort !== 'неизвестно') metaParts.push(`трудозатраты: ${item.effort}`);
        if (metaParts.length) {
          b.paragraph([{ text: metaParts.join(' · '), color: C.muted }], {
            x: MARGIN + 10,
            width: CONTENT_W - 10,
            size: 7.8,
            after: item.effect ? 2 : 5,
          });
        }
        if (item.effect) {
          b.paragraph([{ text: item.effect, color: C.text }], {
            x: MARGIN + 10,
            width: CONTENT_W - 10,
            size: 8.3,
            after: 6,
          });
        }
      }
      b.y += 4;
    }
  }

  // Сравнение с предыдущей проверкой.
  const leadComparison = comparisonData?.available ? comparisonData.change_lead_time : null;
  if (comparisonData) {
    b.sectionTitle(
      'Сравнение с предыдущей проверкой',
      comparisonData.available
        ? `Предыдущая проверка ${formatDateTime(comparisonData.previous?.scanned_at) || '—'} → выбранная проверка ${formatDateTime(comparisonData.current?.scanned_at) || '—'}`
        : comparisonData.reason || 'Это первая проверка проекта — сравнивать не с чем.',
    );
    if (comparisonData.available) {
      if (leadComparison) {
        const leadLines = [
          {
            text: `Change lead time: ${leadComparison.before != null ? formatComparisonValue(leadComparison.before, 'lead') : '—'} ч до → ${leadComparison.after != null ? formatComparisonValue(leadComparison.after, 'lead') : '—'} ч после`,
            bold: true,
            color: C.text,
          },
          {
            text: leadComparison.target_met ? '   Цель −15% достигнута' : '   Цель −15%',
            bold: true,
            color: leadComparison.target_met ? C.good : C.muted,
          },
        ];
        b.paragraph(leadLines, { size: 8.8, after: 3 });
        b.paragraph(
          [
            {
              text:
                leadComparison.before != null && leadComparison.after != null
                  ? 'Среднее время от создания PR/MR до слияния. Цель пилота: снижение на 15% и более после внедрения рекомендаций.'
                  : 'Нет данных о слиянии PR/MR в GitHub/GitLab API хотя бы в одной из проверок — Change lead time не рассчитан.',
              color: C.muted,
            },
          ],
          { size: 8, after: 8 },
        );
      }
      if (comparisonData.metrics?.length) b.comparisonTable(comparisonData);
    }
  }

  // Semgrep.
  if (semgrep) {
    const semgrepFindings = semgrep.findings || [];
    const summary = semgrep.summary || {};
    const version = semgrep.version ? ` · Semgrep ${semgrep.version}` : '';
    b.sectionTitle(
      'Semgrep',
      `Статический анализ безопасности кода · находок: ${summary.total ?? semgrepFindings.length}${version}`,
    );
    b.metricGrid(
      [
        ['Находок', summary.total ?? semgrepFindings.length],
        ['Ошибки', summary.by_semgrep_severity?.ERROR ?? 0],
        ['Предупреждения', summary.by_semgrep_severity?.WARNING ?? 0],
        ['Информация', summary.by_semgrep_severity?.INFO ?? 0],
        ['Файлов проверено', summary.files_scanned ?? 0],
        ['Ошибок сканирования', summary.errors ?? 0],
      ].map(([itemLabel, value]) => ({ label: itemLabel, value: formatNumber(Number(value) || 0) })),
    );
    if (semgrepFindings.length) {
      for (const item of semgrepFindings) {
        const severity = semgrepSeverityLabel(item.semgrep_severity || item.severity);
        const cwe = item.cwe?.length ? ` · ${item.cwe.map(localizeCweText).join(', ')}` : '';
        const headerSegments = [
          { text: `${severity}  `, bold: true, color: C.accent },
          { text: item.file || '', bold: true, color: C.text },
          ...(item.line ? [{ text: `:${item.line}`, bold: true, color: C.text }] : []),
          { text: ` · ${typeLabel(item.type)}`, color: C.muted },
        ];
        const innerWidth = CONTENT_W - 20;
        const msgLines = b.wrap([{ text: localizeFindingMessage(item), color: C.text }], innerWidth, 8.5);
        const ruleLines = b.wrap(
          [{ text: `Semgrep: правило ${item.rule || '—'}${cwe}`, color: C.muted }],
          innerWidth,
          7.8,
        );
        const headerLines = b.wrap(headerSegments, innerWidth, 8.8);
        const cardH = headerLines.length * 12 + msgLines.length * 11.5 + ruleLines.length * 10.5 + 14;
        b.ensure(cardH);
        const top = b.y;
        doc.setFillColor(...C.surface);
        doc.roundedRect(MARGIN, top, CONTENT_W, cardH, 8, 8, 'F');
        b.y = top + 10;
        b.drawLines(headerLines, MARGIN + 10, 8.8, 12);
        b.drawLines(msgLines, MARGIN + 10, 8.5, 11.5);
        b.drawLines(ruleLines, MARGIN + 10, 7.8, 10.5);
        b.y = top + cardH + 7;
      }
      b.y += 3;
    } else {
      b.paragraph([{ text: 'Semgrep не нашёл проблем безопасности в этом проекте.', color: C.muted }], {
        size: 8.8,
        after: 8,
      });
    }
  }

  // Ранжированные проблемы из отчёта GigaChat.
  if (report) {
    b.sectionTitle(
      'Ранжированные проблемы',
      'Объяснения и приоритеты — от GigaChat, severity и правила — из SonarQube и Semgrep',
    );
    if (report.hasStructure && report.counts.total > 0) {
      for (const finding of findings || []) b.findingCard(finding);
    } else if (report.counts.total > 0 && report.raw) {
      b.paragraph([{ text: report.raw }], { size: 8.8, after: 8 });
    } else {
      b.paragraph(
        [{ text: 'SonarQube и Semgrep не нашли проблем в этом проекте — технический долг не обнаружен.', color: C.muted }],
        { size: 8.8, after: 8 },
      );
    }
    if (report.generalRecommendations?.length) {
      b.sectionTitle('Общие рекомендации');
      for (const item of report.generalRecommendations) {
        b.paragraph([{ text: item.title, bold: true, color: C.text }], { size: 9.5, after: 2 });
        b.paragraph([{ text: item.text }], { size: 8.8, after: 8 });
      }
    }
  } else if (sonarIssues?.length) {
    b.sectionTitle(
      'Проблемы SonarQube и Semgrep',
      'Отчёт GigaChat за эту проверку не сохранился — показаны исходные находки SonarQube и Semgrep',
    );
    for (const issue of sonarIssues) {
      b.findingCard({
        typeLabel: typeLabel(issue.type),
        level: ['CRITICAL', 'BLOCKER'].includes(String(issue.severity).toUpperCase())
          ? 'critical'
          : String(issue.severity).toUpperCase() === 'MAJOR'
            ? 'high'
            : String(issue.severity).toUpperCase() === 'MINOR'
              ? 'medium'
              : 'low',
        file: issue.file,
        line: issue.line,
        what: localizeFindingMessage(issue),
        sonar: { source: 'sonarqube', severity: issue.severity, rule: issue.rule },
      });
    }
  }

  b.footer();

  const datePart = new Date().toISOString().slice(0, 10);
  const fileName = `techdebt-report-${safeFileName(projectKey || label)}-${datePart}.pdf`;
  doc.save(fileName);
  return fileName;
}

