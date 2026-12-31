#!/usr/bin/env node
/**
 * Real KaTeX compilation validator for Weixue Portable Text items.json / full_book_items.json.
 * Usage: node scripts/check_katex.js <path-to-items.json> [--json]
 * Exit codes:
 *   0 = all formulas compiled cleanly
 *   1 = one or more KaTeX parse errors found
 *   2 = KaTeX runtime inaccessible (e.g. missing install or sandbox EPERM on symlinked node_modules)
 */
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '..');

function loadKatex() {
  const candidates = [
    path.join(ROOT, 'review-app/node_modules/vditor/dist/js/katex/katex.min.js'),
    path.join(ROOT, 'review-app/node_modules/katex/dist/katex.min.js'),
    path.join(ROOT, 'node_modules/katex/dist/katex.min.js'),
  ];
  for (const p of candidates) {
    try {
      if (fs.existsSync(p)) {
        return require(p);
      }
    } catch (e) {
      if (e && (e.code === 'EPERM' || e.code === 'ERR_INVALID_PACKAGE_CONFIG')) {
        return { _blocked: e.message };
      }
    }
  }
  // Fallback: check pnpm store
  const pnpmDir = path.join(ROOT, 'review-app/node_modules/.pnpm');
  try {
    if (fs.existsSync(pnpmDir)) {
      for (const entry of fs.readdirSync(pnpmDir)) {
        if (entry.startsWith('katex@')) {
          const p = path.join(pnpmDir, entry, 'node_modules/katex/dist/katex.min.js');
          try {
            return require(p);
          } catch (e) {
            return { _blocked: e.message };
          }
        }
      }
    }
  } catch (e) {
    return { _blocked: e.message };
  }
  return null;
}

function parseQidFilter(args) {
  const qids = new Set();
  for (let i = 0; i < args.length; i++) {
    const a = args[i];
    if (a === '--qids' && i + 1 < args.length) {
      for (const tok of args[++i].split(/[\s,]+/)) {
        if (tok) qids.add(tok);
      }
    } else if (a.startsWith('--qids=')) {
      for (const tok of a.slice('--qids='.length).split(/[\s,]+/)) {
        if (tok) qids.add(tok);
      }
    } else if (a === '--qids-file' && i + 1 < args.length) {
      const content = fs.readFileSync(path.resolve(args[++i]), 'utf8');
      for (const tok of content.split(/[\s,]+/)) {
        if (tok) qids.add(tok);
      }
    } else if (a.startsWith('--qids-file=')) {
      const content = fs.readFileSync(path.resolve(a.slice('--qids-file='.length)), 'utf8');
      for (const tok of content.split(/[\s,]+/)) {
        if (tok) qids.add(tok);
      }
    }
  }
  return qids.size > 0 ? qids : null;
}

function main() {
  const args = process.argv.slice(2);
  const asJson = args.includes('--json');
  const qidFilter = parseQidFilter(args);
  let target = null;
  for (let i = 0; i < args.length; i++) {
    const a = args[i];
    if (a === '--qids' || a === '--qids-file') {
      i++;
      continue;
    }
    if (!a.startsWith('--')) {
      target = a;
      break;
    }
  }
  if (!target) {
    console.error('Usage: node scripts/check_katex.js <items.json> [--json] [--qids id1,id2] [--qids-file path]');
    process.exit(2);
  }

  const katex = loadKatex();
  if (!katex || katex._blocked) {
    const msg = katex && katex._blocked ? `KaTeX runtime blocked (${katex._blocked})` : 'KaTeX runtime not found';
    if (asJson) {
      console.log(JSON.stringify({ skipped: true, reason: msg, total: 0, errors: [] }));
    } else {
      console.error(`[check_katex] SKIPPED: ${msg}`);
    }
    process.exit(2);
  }

  const raw = JSON.parse(fs.readFileSync(path.resolve(target), 'utf8'));
  const allItems = Array.isArray(raw) ? raw : (raw.items || raw.list || []);
  const items = qidFilter
    ? allItems.filter((it) => qidFilter.has(it.id || (it._meta && it._meta.id) || ''))
    : allItems;

  let total = 0;
  const errors = [];

  function walk(blocks, qid, loc) {
    if (!Array.isArray(blocks)) return;
    for (const b of blocks) {
      if (!b || typeof b !== 'object') continue;
      const t = b._type || b.type;
      if (t === 'latexFormula') {
        total++;
        const tex = b.latex !== undefined ? b.latex : (b.text || '');
        try {
          katex.renderToString(tex, { throwOnError: true, strict: false });
        } catch (e) {
          errors.push({ qid, loc, tex, err: e.message });
        }
      }
      if (Array.isArray(b.children)) walk(b.children, qid, loc);
      if (t === 'table') {
        for (const [ri, row] of (b.rows || []).entries()) {
          for (const [ci, cell] of (row.cells || []).entries()) {
            walk(cell.content, qid, loc + '.table[' + ri + ',' + ci + ']');
          }
        }
      }
    }
  }

  for (const it of items) {
    const qid = it.id || (it._meta && it._meta.id) || '?';
    walk(it.content, qid, 'stem');
    const ex = it.exercise || {};
    for (const sq of (ex.item_list || [])) {
      walk(sq.text, qid, 'sq_text');
      if (Array.isArray(sq.answer)) walk(sq.answer, qid, 'answer');
      walk(sq.analysis, qid, 'analysis');
      for (let oi = 0; oi < (sq.options || []).length; oi++) {
        walk(sq.options[oi].text, qid, `opt_${String.fromCharCode(65 + oi)}`);
      }
    }
  }

  if (asJson) {
    console.log(JSON.stringify({ skipped: false, total, error_count: errors.length, errors: errors.slice(0, 50) }));
  } else {
    console.log(`Total latexFormula nodes: ${total} | KaTeX errors: ${errors.length}`);
    for (const e of errors.slice(0, 40)) {
      console.log(`  [${e.qid}] (${e.loc}) ${JSON.stringify(e.tex)} => ${e.err}`);
    }
  }
  process.exit(errors.length > 0 ? 1 : 0);
}

main();
