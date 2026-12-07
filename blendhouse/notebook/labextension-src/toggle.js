// A cell's language, and turning it from PySpark into SQL and back (the toolbar's PySpark / SQL switch).
//
// An SQL cell holds only its SQL; what makes it SQL is the cell's metadata:
//   "blendhouse": {"language": "sql", "engine": "spark" | "blendhouse" | "duckdb", "name": "proxy_logs", "auto": true}
// JupyterLab sends a cell's metadata with each execution, and the blendhouse kernel runs such a cell as
// name = spark.sql(<the SQL>) (reader.sql with engine blendhouse; duck.sql(...).df() → pandas with engine duckdb,
// the local DuckDB kernel). A cell whose first line is %%sql (the older
// form, still run as such) counts as SQL too, and loses that line when switched.
// To PySpark, the cell becomes the code it stood for:   name = spark.sql("""\n<sql>\n""")\nname.show(20)
// and such a cell (or reader.sql's) goes back to SQL as it was.

export const DEFAULT_NAME = 'df';
export const KEY = 'blendhouse';

const HEADER = /^%%sql\b(.*)$/;
export const NAME = /^[A-Za-z_]\w*$/;

function headerLine(source) {
  const lines = source.split('\n');
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (line.startsWith('%%sql')) {
      return { index: i, line, lines };
    }
    if (line.trim() && !line.trim().startsWith('#')) {
      return null;
    }
  }
  return null;
}

export function parseHeader(line) {
  const out = { name: DEFAULT_NAME, engine: 'spark', flags: [] };
  const words = (HEADER.exec(line.trim()) || ['', ''])[1].trim().split(/\s+/).filter(Boolean);
  words.forEach((word, i) => {
    if (word === '--blendhouse') {
      out.engine = 'blendhouse';
    } else if (i === 0 && NAME.test(word)) {
      out.name = word;
    } else {
      out.flags.push(word);
    }
  });
  return out;
}

function isSql(meta) {
  return !!meta && meta.language === 'sql';
}

// 'python' | 'sql' | 'blendhouse' | 'duckdb' (duckdb = the local DuckDB kernel: duck.sql(...).df() → pandas)
export function modeOf(source, meta) {
  if (isTable(meta)) {
    return TABLE;
  }
  if (isEdits(meta)) {
    return EDITS;
  }
  if (isSql(meta)) {
    return meta.engine === 'blendhouse' ? 'blendhouse' : meta.engine === 'duckdb' ? 'duckdb' : 'sql';
  }
  const found = headerLine(source || '');
  if (!found) {
    return 'python';
  }
  return parseHeader(found.line).engine === 'blendhouse' ? 'blendhouse' : 'sql';
}

// the DataFrame an SQL cell leaves (null for a PySpark cell)
export function nameOf(source, meta) {
  if (isTable(meta) || isEdits(meta)) {
    return meta.name || DEFAULT_NAME;
  }
  if (isSql(meta)) {
    return meta.name || DEFAULT_NAME;
  }
  const found = headerLine(source || '');
  return found ? parseHeader(found.line).name : null;
}

const CALL =
  /^\s*([A-Za-z_]\w*)\s*=\s*(spark|reader|duck)\.sql\(\s*[rR]?("""|''')([\s\S]*?)\3\s*\)(?:\.df\(\))?[ \t]*(?:#[^\n]*)?(?:\n[ \t]*\1(?:\.(?:show|head)\([^)\n]*\))?[ \t]*(?:#[^\n]*)?)?\s*$/;

// the engine a `<name> = <x>.sql(...)` call stands for
function callEngine(x) {
  return x === 'reader' ? 'blendhouse' : x === 'duck' ? 'duckdb' : 'spark';
}

function trimmed(text) {
  return text.replace(/^\n+|\s+$/g, '');
}

// → {source, meta}: the SQL alone, the language in the metadata. engine: 'sql' | 'blendhouse' (undefined: keep
// what the cell said)
export function toSql(source, meta, engine) {
  let text = source || '';
  let name = isSql(meta) ? meta.name || null : null;
  let auto = isSql(meta) ? isAuto(meta) : true;
  let was = isSql(meta) ? meta.engine : undefined;
  const found = headerLine(text);
  if (found) {
    const h = parseHeader(found.line);
    auto = !/^%%sql\s+[A-Za-z_]/.test(found.line.trim()); // a name written on the line is kept
    name = auto ? null : h.name;
    was = h.engine;
    found.lines.splice(found.index, 1);
    text = trimmed(found.lines.join('\n'));
  } else if (!isSql(meta)) {
    // drop a leading "# fill in the '<…>' values first" note
    const body = text.replace(/^# fill in[^\n]*\n/, '');
    const call = CALL.exec(body);
    if (call) {
      name = call[1];
      auto = false;
      was = callEngine(call[2]);
      text = trimmed(call[4]);
    }
  }
  const wanted = engine === undefined ? was || 'spark'
    : engine === 'blendhouse' ? 'blendhouse' : engine === 'duckdb' ? 'duckdb' : 'spark';
  if (auto) {
    // a first guess: decorate() makes it unique in the notebook
    name = name || baseName(text) || 'df_1';
  }
  return { source: text, meta: { language: 'sql', engine: wanted, name, auto } };
}

// → {source, meta: null}
export function toPython(source, meta) {
  let text = source || '';
  let name = DEFAULT_NAME;
  let engine = 'spark';
  let before = '';
  const found = headerLine(text);
  if (found) {
    const h = parseHeader(found.line);
    name = h.name;
    engine = h.engine;
    before = found.lines.slice(0, found.index).join('\n');
    text = found.lines.slice(found.index + 1).join('\n');
  } else if (isSql(meta)) {
    name = meta.name || DEFAULT_NAME;
    engine = meta.engine === 'blendhouse' ? 'blendhouse' : meta.engine === 'duckdb' ? 'duckdb' : 'spark';
  } else {
    return { source: text, meta: null };
  }
  const sql = trimmed(text);
  if (!sql) {
    return { source: before, meta: null };
  }
  const quote = sql.includes('"""') ? "'''" : '"""';
  // the local DuckDB kernel: pandas via duck.sql(...).df(), the DataFrame shown as the last expression
  const code = engine === 'duckdb'
    ? `${name} = duck.sql(${quote}\n${sql}\n${quote}).df()\n${name}`
    : `${name} = ${engine === 'blendhouse' ? 'reader' : 'spark'}.sql(${quote}\n${sql}\n${quote})\n${name}.show(20)`;
  return { source: before ? before + '\n' + code : code, meta: null };
}

// ---- automatic DataFrame names ---------------------------------------------------------------------------------
// An SQL cell's name is automatic (meta.auto) until someone types one: named after the first table it reads —
// security.proxy_logs → proxy_logs; an unqualified name (a DataFrame of the session, perhaps) → hosts_df, so the
// result never replaces what it reads — else df_1, df_2…; unique in the notebook (proxy_logs_2…). A name already
// given stays while it still fits (other cells changing never rename it).

const FROM = /\bfrom\s+((?:`[^`]+`|"[^"]+"|[A-Za-z_][\w$]*)(?:\s*\.\s*(?:`[^`]+`|"[^"]+"|[A-Za-z_][\w$]*))*)/i;

function withoutComments(sql) {
  return sql.replace(/--[^\n]*/g, ' ').replace(/\/\*[\s\S]*?\*\//g, ' ').replace(/'(?:[^']|'')*'/g, "''");
}

// the name an SQL cell's DataFrame is named after (null: no table)
export function baseName(sql) {
  const match = FROM.exec(withoutComments(sql || ''));
  if (!match) {
    return null;
  }
  const parts = match[1].split('.').map(p => p.trim().replace(/^[`"]|[`"]$/g, ''));
  let name = parts[parts.length - 1].replace(/\W+/g, '_').replace(/^_+|_+$/g, '').toLowerCase();
  if (!name) {
    return null;
  }
  if (/^\d/.test(name)) {
    name = 't_' + name;
  }
  return parts.length === 1 ? name + '_df' : name;
}

export function isAuto(meta) {
  return isSql(meta) && (meta.auto === true || (meta.auto === undefined && (meta.name || DEFAULT_NAME) === DEFAULT_NAME));
}

function escaped(text) {
  return text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

// cells: [{source, meta}] of the notebook's SQL cells, in order → their names (the given ones kept).
// reserved: names something else already holds (a Python cell's assignments, the kernel's own duck/spark/pd) — an
// automatic name steps around them, except a name a cell already carries (a Python cell reworking `orders` must
// not rename the SQL cell that made it).
export function autoNames(cells, reserved = []) {
  const held = new Set(cells.map(c => c.meta && c.meta.name).filter(Boolean));
  const taken = new Set(cells.filter(c => !isAuto(c.meta)).map(c => c.meta.name || DEFAULT_NAME));
  [...RUNTIME_NAMES.keys(), ...reserved].forEach(name => {
    if (!held.has(name)) {
      taken.add(name);
    }
  });
  return cells.map(cell => {
    if (!isAuto(cell.meta)) {
      return cell.meta.name || DEFAULT_NAME;
    }
    const base = baseName(cell.source);
    const now = cell.meta.name;
    const fits = now && !taken.has(now) &&
      (base ? new RegExp('^' + escaped(base) + '(_\\d+)?$').test(now) : /^df_\d+$/.test(now));
    let name = now;
    if (!fits) {
      if (base) {
        name = base;
        for (let n = 2; taken.has(name); n++) {
          name = `${base}_${n}`;
        }
      } else {
        let n = 1;
        while (taken.has(`df_${n}`)) {
          n++;
        }
        name = `df_${n}`;
      }
    }
    taken.add(name);
    return name;
  });
}

export function convert(source, meta, mode) {
  if (isEdits(meta)) {
    // edits recorded as steps: themselves, the SQL they compile to (an SQL cell), or that SQL run from pandas
    const name = meta.name || DEFAULT_NAME;
    const sql = meta.sql || editsSql(meta.source, meta.stages || []);
    if (mode === 'python') {
      return { source: `${name} = duck.sql("""\n${sql}\n""").df()\n${name}`, meta: null };
    }
    if (mode === 'sql' || mode === 'duckdb' || mode === 'blendhouse') {
      return { source: sql, meta: { language: 'sql', engine: 'duckdb', name, auto: false } };
    }
    return { source: source || '', meta };
  }
  if (mode === TABLE) {
    return toTable(source, meta);
  }
  if (isTable(meta)) {
    // a table cell has two readings only: itself, or the pandas code that builds it
    return mode === 'python'
      ? { source: tableCode(meta.name || DEFAULT_NAME, meta.columns || [], meta.rows || []), meta: null }
      : { source: source || '', meta };
  }
  return mode === 'python' ? toPython(source, meta) : toSql(source, meta, mode);
}


// ---- table cells: the rows live in the cell, not in a wall of code ---------------------------------------------
// A table cell keeps its rows in the cell's metadata and shows one short line of source, so a notebook reads
// "▦ owners — 3 rows × 2 columns" instead of a screenful of pd.DataFrame literals. The kernel rebuilds the frame
// from that metadata (sqlcells.table_code), the ▦ button opens the grid on it, and "Show the code" turns it back
// into the plain pandas cell — the same conversion the language switch does.
export const TABLE = 'table';

export function isTable(meta) {
  return !!meta && meta.language === TABLE;
}

export function tableSource(name, columns, rows) {
  const r = (rows || []).length;
  const c = (columns || []).length;
  return `# ▦ ${name} — ${r} row${r === 1 ? '' : 's'} × ${c} column${c === 1 ? '' : 's'}`;
}

export function tableCell(name, columns, rows) {
  const nm = NAME.test(String(name || '')) ? String(name) : DEFAULT_NAME;
  const cols = (columns || []).map(String);
  const body = (rows || []).map(r => cols.map((_, ci) => (r[ci] == null ? '' : String(r[ci]))));
  return { source: tableSource(nm, cols, body), meta: { language: TABLE, name: nm, columns: cols, rows: body } };
}

// a column is numeric when every value it has reads as a number (empty cells become None)
export function columnIsNumeric(rows, ci) {
  let any = false;
  for (const r of rows || []) {
    const v = r[ci];
    if (v === '' || v == null) {
      continue;
    }
    if (isNaN(Number(v))) {
      return false;
    }
    any = true;
  }
  return any;
}

export function pyStr(s) {
  return "'" + String(s == null ? '' : s)
    .replace(/\\/g, '\\\\').replace(/'/g, "\\'").replace(/\n/g, '\\n').replace(/\r/g, '\\r').replace(/\t/g, '\\t') + "'";
}

function pyCell(v, isNum) {
  if (v === '' || v == null) {
    return 'None';
  }
  return isNum ? String(Number(v)) : pyStr(v);
}

export function tableCode(name, columns, rows) {
  const cols = (columns || []).map(String);
  const body = rows || [];
  const nums = cols.map((_, ci) => columnIsNumeric(body, ci));
  const lines = body.map(r => '    [' + cols.map((_, ci) => pyCell(r[ci], nums[ci])).join(', ') + ']').join(',\n');
  const data = body.length ? '[\n' + lines + '\n]' : '[]';
  return `${name} = pd.DataFrame(${data}, columns=[${cols.map(pyStr).join(', ')}])\n${name}`;
}

// a Python list literal as tableCode writes it → the value, or null for anything else (never an eval)
function pyLiteral(text) {
  const s = String(text || '');
  let out = '';
  let i = 0;
  while (i < s.length) {
    const ch = s[i];
    if (ch === "'" || ch === '"') {
      let value = '';
      i += 1;
      while (i < s.length && s[i] !== ch) {
        if (s[i] === '\\') {
          const next = s[i + 1];
          value += next === 'n' ? '\n' : next === 'r' ? '\r' : next === 't' ? '\t' : next;
          i += 2;
        } else {
          value += s[i];
          i += 1;
        }
      }
      if (i >= s.length) {
        return null;  // unterminated
      }
      i += 1;
      out += JSON.stringify(value);
    } else if (/[A-Za-z_]/.test(ch)) {
      let word = '';
      while (i < s.length && /\w/.test(s[i])) {
        word += s[i];
        i += 1;
      }
      if (word === 'None') {
        out += 'null';
      } else if (word === 'True') {
        out += 'true';
      } else if (word === 'False') {
        out += 'false';
      } else {
        return null;  // a name we did not write
      }
    } else {
      out += ch;
      i += 1;
    }
  }
  try {
    return JSON.parse(out);
  } catch (e) {
    return null;
  }
}

export function parseTableCode(source) {
  const text = String(source || '').trim();
  const m = /^([A-Za-z_]\w*)\s*=\s*pd\.DataFrame\(([\s\S]*),\s*columns\s*=\s*(\[[\s\S]*?\])\s*\)\s*(?:\n\s*\1\s*)?$/.exec(text);
  if (!m) {
    return null;
  }
  const rows = pyLiteral(m[2]);
  const columns = pyLiteral(m[3]);
  if (!Array.isArray(rows) || !Array.isArray(columns) || !columns.length || !rows.every(r => Array.isArray(r))) {
    return null;
  }
  return {
    name: m[1],
    columns: columns.map(String),
    rows: rows.map(r => columns.map((_, ci) => (r[ci] == null ? '' : String(r[ci]))))
  };
}

// only the code a table cell writes can become one again; anything else is left exactly as it is
export function toTable(source, meta) {
  if (isTable(meta)) {
    return { source: source || '', meta };
  }
  const read = parseTableCode(source);
  return read ? tableCell(read.name, read.columns, read.rows) : { source: source || '', meta: meta || null };
}


// ---- naming a DataFrame: what a name may be, and what it would collide with -----------------------------------

const KEYWORDS = new Set(('False None True and as assert async await break class continue def del elif else except '
  + 'finally for from global if import in is lambda nonlocal not or pass raise return try while with yield').split(' '));

// names the notebook itself relies on: a DataFrame called so would break every cell after it
export const RUNTIME_NAMES = new Map([
  ['duck', 'the DuckDB connection the SQL cells run on'],
  ['spark', 'the Spark session'],
  ['reader', "blendhouse's Spark reader"],
  ['sc', 'the Spark context'],
  ['glueContext', 'the Glue context'],
  ['pd', 'pandas'],
  ['pandas', 'pandas'],
]);

// Python's own names a DataFrame would hide (allowed, with a warning)
const BUILTINS = new Set(('abs all any bool bytes callable chr dict dir divmod enumerate eval exec filter float '
  + 'format frozenset getattr globals hasattr hash help hex id input int isinstance iter len list locals map max '
  + 'min next object oct open ord pow print range repr reversed round set slice sorted str sum super tuple type '
  + 'vars zip').split(' '));

// Python source with the text of its strings and comments blanked (offsets kept), so an '=' inside a SQL string
// or a '(' in a comment never counts
function blanked(source) {
  let out = '';
  let i = 0;
  const text = source || '';
  while (i < text.length) {
    const ch = text[i];
    if (ch === '#') {
      while (i < text.length && text[i] !== '\n') {
        out += ' ';
        i++;
      }
      continue;
    }
    if (ch === '"' || ch === "'") {
      const triple = text.startsWith(ch.repeat(3), i);
      const close = triple ? ch.repeat(3) : ch;
      out += close;
      i += close.length;
      while (i < text.length && !text.startsWith(close, i)) {
        if (!triple && text[i] === '\n') {
          break;  // an unclosed one-line string ends with its line
        }
        if (text[i] === '\\' && i + 1 < text.length) {
          out += text[i + 1] === '\n' ? ' \n' : '  ';
          i += 2;
          continue;
        }
        out += text[i] === '\n' ? '\n' : ' ';
        i++;
      }
      if (text.startsWith(close, i)) {
        out += close;
        i += close.length;
      }
      continue;
    }
    out += ch;
    i++;
  }
  return out;
}

// the logical lines of (blanked) Python: a line goes on while a bracket is open or it ends in a backslash
function logicalLines(code) {
  const lines = [];
  let depth = 0;
  let current = '';
  for (let i = 0; i < code.length; i++) {
    const ch = code[i];
    if ('([{'.includes(ch)) {
      depth++;
    } else if (')]}'.includes(ch)) {
      depth = Math.max(0, depth - 1);
    }
    if (ch === '\n' && depth === 0 && !current.endsWith('\\')) {
      lines.push(current);
      current = '';
    } else {
      current += ch;
    }
  }
  lines.push(current);
  return lines;
}

// the '=' signs that assign (not ==, !=, <=, >=, +=, :=, nor a keyword argument inside brackets)
function assignmentParts(line) {
  const parts = [];
  let depth = 0;
  let start = 0;
  for (let i = 0; i < line.length; i++) {
    const ch = line[i];
    if ('([{'.includes(ch)) {
      depth++;
    } else if (')]}'.includes(ch)) {
      depth = Math.max(0, depth - 1);
    } else if (ch === '=' && depth === 0 && line[i + 1] !== '=' && !'=!<>+-*/%&|^@:'.includes(line[i - 1] || ' ')) {
      parts.push(line.slice(start, i));
      start = i + 1;
    }
  }
  parts.push(line.slice(start));
  return parts;
}

function addTargets(names, target) {
  target.replace(/[()[\]*]/g, ' ').split(',').forEach(part => {
    const name = part.split(':')[0].trim();  // x: int = 1
    if (NAME.test(name)) {
      names.add(name);
    }
  });
}

// The names a Python cell gives at its top level: assignments (a = …, a, b = …, a = b = …), imports, def, class,
// for and with targets. A static reading — no kernel needed, so the check works before anything has run.
export function pythonNames(source) {
  const names = new Set();
  for (const line of logicalLines(blanked(source))) {
    if (!line.trim() || /^\s/.test(line) || /^[%!]/.test(line)) {
      continue;  // blank, nested (inside a def/if/for…), or an IPython magic / shell line
    }
    let m;
    if ((m = /^import\s+(.+)$/.exec(line))) {
      m[1].split(',').forEach(part => {
        const [what, as] = part.trim().split(/\s+as\s+/);
        const name = (as || what.split('.')[0]).trim();
        if (NAME.test(name)) {
          names.add(name);
        }
      });
    } else if ((m = /^from\s+\S+\s+import\s+([\s\S]+)$/.exec(line))) {
      m[1].replace(/[()\\]/g, ' ').split(',').forEach(part => {
        const [what, as] = part.trim().split(/\s+as\s+/);
        const name = (as || what || '').trim();
        if (NAME.test(name)) {
          names.add(name);
        }
      });
    } else if ((m = /^(?:async\s+)?def\s+([A-Za-z_]\w*)/.exec(line)) || (m = /^class\s+([A-Za-z_]\w*)/.exec(line))) {
      names.add(m[1]);
    } else if ((m = /^(?:async\s+)?for\s+(.+?)\s+in\s/.exec(line))) {
      addTargets(names, m[1]);
    } else if (/^(?:async\s+)?with\s/.test(line)) {
      for (const as of line.matchAll(/\bas\s+([A-Za-z_]\w*)/g)) {
        names.add(as[1]);
      }
    } else if (!/^(?:if|elif|else|while|try|except|finally|return|assert|del|raise|print|lambda)\b/.test(line)) {
      const parts = assignmentParts(line);
      parts.slice(0, -1).forEach(target => addTargets(names, target));
    }
  }
  return names;
}

// value, value_2, value_3… — the first one nothing holds
export function freeName(value, taken) {
  let base = String(value || '').trim().replace(/\W+/g, '_').replace(/^_+|_+$/g, '') || DEFAULT_NAME;
  if (/^\d/.test(base)) {
    base = 'df_' + base;
  }
  if (KEYWORDS.has(base) || RUNTIME_NAMES.has(base)) {
    base = base + '_df';
  }
  if (!taken.has(base)) {
    return base;
  }
  const root = base.replace(/_\d+$/, '');
  for (let n = 2; ; n++) {
    if (!taken.has(`${root}_${n}`)) {
      return `${root}_${n}`;
    }
  }
}

// Is `value` a good name for this cell's DataFrame? ctx:
//   own     — the name the cell has now (keeping it is always fine)
//   cells   — [{name, label}] the DataFrames the notebook's other SQL and table cells leave
//   python  — {name: label} names a Python cell gives (pythonNames)
//   kernel  — {name: [kind, type]} the kernel's variables (kind: frame | module | code | value), or null unknown
// → {level: auto | ok | warn | error, message, suggestion}. An error is never saved; a warning is, and says why.
export function checkName(value, ctx = {}) {
  const name = String(value || '').trim();
  const cells = ctx.cells || [];
  const python = ctx.python || {};
  const kernel = ctx.kernel || {};
  const taken = new Set([...cells.map(c => c.name), ...Object.keys(python), ...Object.keys(kernel),
    ...RUNTIME_NAMES.keys(), ...KEYWORDS]);
  taken.delete(ctx.own);
  const suggest = () => freeName(name, taken);
  if (!name) {
    return { level: 'auto', message: 'automatic: named after the table it reads', suggestion: null };
  }
  if (!NAME.test(name)) {
    return { level: 'error', suggestion: suggest(),
      message: `“${name}” isn't a Python name: letters, digits and _, not starting with a digit` };
  }
  if (name.startsWith('__')) {
    return { level: 'error', suggestion: suggest(), message: 'names starting with __ are Python’s own' };
  }
  if (KEYWORDS.has(name)) {
    return { level: 'error', suggestion: suggest(), message: `“${name}” is a Python keyword` };
  }
  if (RUNTIME_NAMES.has(name)) {
    return { level: 'error', suggestion: suggest(),
      message: `“${name}” is ${RUNTIME_NAMES.get(name)} — a DataFrame called so would replace it` };
  }
  if (name === ctx.own) {
    return { level: 'ok', message: '', suggestion: null };
  }
  const cell = cells.find(c => c.name === name);
  if (cell) {
    return { level: 'error', suggestion: suggest(),
      message: `${cell.label} already leaves a DataFrame called “${name}”` };
  }
  const held = kernel[name];
  if (held && held[0] === 'module') {
    return { level: 'error', suggestion: suggest(),
      message: `“${name}” is a module in the kernel — the code using it would break` };
  }
  if (held && held[0] === 'code') {
    return { level: 'error', suggestion: suggest(),
      message: `“${name}” is a ${held[1] === 'type' ? 'class' : 'function'} in the kernel — the code using it would break` };
  }
  if (python[name]) {
    return { level: 'warn', suggestion: suggest(),
      message: `${python[name]} (Python) also sets “${name}” — whichever runs last wins` };
  }
  if (held) {
    return { level: 'warn', suggestion: suggest(),
      message: (held[0] === 'frame' ? `“${name}” is already a DataFrame in the kernel`
        : `“${name}” already holds a value in the kernel (${held[1]})`) + ' — running this cell replaces it' };
  }
  if (BUILTINS.has(name)) {
    return { level: 'warn', suggestion: suggest(), message: `hides Python's built-in “${name}”` };
  }
  return { level: 'ok', message: '', suggestion: null };
}


// ---- edits recorded as steps over a live DataFrame ---------------------------------------------------------------
// The grid's ✎ Edit no longer has to freeze the rows it shows: what changed between the rows it opened with and the
// rows it closes with becomes operations — rows deleted, cells changed, columns dropped, renamed or added, rows added —
// and those compile to DuckDB SQL over the source DataFrame by name, so they apply again to whatever it holds when the
// cell runs. A cell keeps them as stages (each ✎ Edit adds one; the last can be undone):
//   "blendhouse": {"language": "edits", "name", "source", "stages": [{key, types, ops}], "sql"}
// Rows are found by a key column whose shown values are unique (keyCandidates), else by the whole row.

export const EDITS = 'edits';

export function isEdits(meta) {
  return !!meta && meta.language === EDITS;
}

// a pandas dtype (as an output names it) → the DuckDB type a typed value is cast to
export function duckType(dtype) {
  const t = String(dtype || '').toLowerCase();
  if (/^u?int\d*$/.test(t)) {
    return 'BIGINT';
  }
  if (/^float\d*$/.test(t)) {
    return 'DOUBLE';
  }
  if (t === 'bool' || t === 'boolean') {
    return 'BOOLEAN';
  }
  if (/^datetime64\[\w+,/.test(t)) {
    return 'TIMESTAMPTZ';
  }
  if (/^datetime64/.test(t)) {
    return 'TIMESTAMP';
  }
  return 'VARCHAR';
}

export function quoteName(name) {
  return '"' + String(name).replace(/"/g, '""') + '"';
}

function sqlText(value) {
  return "'" + String(value).replace(/'/g, "''") + "'";
}

function blank(value) {
  return value === null || value === undefined || value === '';
}

// a value as a literal of a column's DuckDB type (an empty cell is NULL; a number stays bare in a number column)
export function typedLiteral(value, type) {
  if (blank(value)) {
    return 'NULL';
  }
  if (typeof value === 'object') {
    return sqlText(JSON.stringify(value));
  }
  if (type === 'VARCHAR' || !type) {
    return sqlText(value);
  }
  if ((type === 'BIGINT' || type === 'DOUBLE') && typeof value === 'number' && isFinite(value)) {
    return String(value);
  }
  if (type === 'BOOLEAN' && typeof value === 'boolean') {
    return value ? 'TRUE' : 'FALSE';
  }
  return `CAST(${sqlText(value)} AS ${type})`;
}

function same(a, b) {
  if (blank(a) && blank(b)) {
    return true;
  }
  if (blank(a) || blank(b)) {
    return false;
  }
  const x = Number(a);
  const y = Number(b);
  if (String(a).trim() !== '' && String(b).trim() !== '' && isFinite(x) && isFinite(y)) {
    return x === y;
  }
  return String(a) === String(b);
}

// columns whose shown values are all present and all different: they can find a row on their own
export function keyCandidates(columns, rows) {
  return (columns || []).filter((_, ci) => {
    const seen = new Set();
    for (const row of rows || []) {
      const v = row[ci];
      if (blank(v) || typeof v === 'object' || seen.has(String(v))) {
        return false;
      }
      seen.add(String(v));
    }
    return (rows || []).length > 0;
  });
}

// the values that find one original row: its key's, or (no key, or a key that repeats here) the whole row's
function matchOf(original, ri, key) {
  const row = original.rows[ri];
  const ki = key ? original.columns.indexOf(key) : -1;
  if (ki >= 0 && !blank(row[ki])) {
    const value = String(row[ki]);
    const repeats = original.rows.filter(r => String(r[ki]) === value).length > 1;
    if (!repeats) {
      return { [key]: row[ki] };
    }
  }
  const match = {};
  original.columns.forEach((column, ci) => {
    if (typeof row[ci] !== 'object' || row[ci] === null) {
      match[column] = row[ci] === undefined ? null : row[ci];
    }
  });
  return match;
}

function inferType(values) {
  const present = values.filter(v => !blank(v));
  if (present.length && present.every(v => String(v).trim() !== '' && isFinite(Number(v)))) {
    return present.every(v => Number.isInteger(Number(v))) ? 'BIGINT' : 'DOUBLE';
  }
  return 'VARCHAR';
}

// What changed between the rows the grid opened with and the rows it closes with, as operations.
//   original: {columns: [name], types: [pandas dtype], rows: [[value]]}
//   final:    {columns: [name], colFrom: [original column index | null], rows: [[value]], rowFrom: [original row index | null]}
//   key:      a column of original that finds a row (keyCandidates), or null for the whole row
// → a stage {key, types: {column: DuckDB type}, ops}, ops in the order they apply:
//   delete {match} · set {column, match, value} · add_column {column, type, values: [{match, value}]}
//   · drop {column} · rename {from, to} · add_row {values}
export function editsDiff(original, final, key = null) {
  const types = {};
  original.columns.forEach((column, ci) => {
    types[column] = duckType((original.types || [])[ci]);
  });
  const ops = [];
  const keptRows = new Set(final.rowFrom.filter(i => i !== null && i !== undefined));
  original.rows.forEach((_, ri) => {
    if (!keptRows.has(ri)) {
      ops.push({ op: 'delete', match: matchOf(original, ri, key) });
    }
  });
  final.rows.forEach((row, fi) => {
    const ri = final.rowFrom[fi];
    if (ri === null || ri === undefined) {
      return;
    }
    final.columns.forEach((_, fc) => {
      const oc = final.colFrom[fc];
      if (oc === null || oc === undefined || same(original.rows[ri][oc], row[fc])) {
        return;
      }
      ops.push({ op: 'set', column: original.columns[oc], match: matchOf(original, ri, key), value: row[fc] });
    });
  });
  final.columns.forEach((column, fc) => {
    if (final.colFrom[fc] !== null && final.colFrom[fc] !== undefined) {
      return;
    }
    const values = [];
    final.rows.forEach((row, fi) => {
      const ri = final.rowFrom[fi];
      if (ri !== null && ri !== undefined && !blank(row[fc])) {
        values.push({ match: matchOf(original, ri, key), value: row[fc] });
      }
    });
    const type = inferType(final.rows.map(row => row[fc]));
    types[column] = type;
    ops.push({ op: 'add_column', column, type, values });
  });
  const keptCols = new Set(final.colFrom.filter(i => i !== null && i !== undefined));
  original.columns.forEach((column, oc) => {
    if (!keptCols.has(oc)) {
      ops.push({ op: 'drop', column });
    }
  });
  final.columns.forEach((column, fc) => {
    const oc = final.colFrom[fc];
    if (oc !== null && oc !== undefined && original.columns[oc] !== column) {
      ops.push({ op: 'rename', from: original.columns[oc], to: column });
    }
  });
  final.rows.forEach((row, fi) => {
    if (final.rowFrom[fi] !== null && final.rowFrom[fi] !== undefined) {
      return;
    }
    const values = {};
    final.columns.forEach((column, fc) => {
      if (!blank(row[fc])) {
        const oc = final.colFrom[fc];
        values[column] = { value: row[fc], type: oc === null || oc === undefined ? types[column] : types[original.columns[oc]] };
      }
    });
    if (Object.keys(values).length) {
      ops.push({ op: 'add_row', values });
    }
  });
  return { key: key || null, types, ops };
}

function matchSql(match, types) {
  const parts = Object.entries(match).map(([column, value]) =>
    `${quoteName(column)} IS NOT DISTINCT FROM ${typedLiteral(value, types[column])}`);
  return parts.length ? parts.join(' AND ') : 'FALSE';
}

function plural(n, word) {
  return `${n} ${word}${n === 1 ? '' : 's'}`;
}

// one stage → its CTEs (deleted → changed → reshaped → added), each read by the next
function stageSql(stage, input, suffix) {
  const types = stage.types || {};
  const ctes = [];
  let from = input;
  const step = (name, comment, body) => {
    ctes.push(`-- ${comment}\n${name}${suffix} AS (\n${body}\n)`);
    from = name + suffix;
  };
  const deletes = stage.ops.filter(o => o.op === 'delete');
  if (deletes.length) {
    step('deleted', plural(deletes.length, 'row') + ' deleted',
      `  SELECT * FROM ${from}\n  WHERE ` + deletes.map(o => `NOT (${matchSql(o.match, types)})`).join('\n    AND '));
  }
  const sets = stage.ops.filter(o => o.op === 'set');
  const adds = stage.ops.filter(o => o.op === 'add_column');
  if (sets.length || adds.length) {
    const byColumn = new Map();
    sets.forEach(o => {
      if (!byColumn.has(o.column)) {
        byColumn.set(o.column, []);
      }
      byColumn.get(o.column).push(o);
    });
    const replace = [...byColumn.entries()].map(([column, list]) =>
      `CASE ${list.map(o => `WHEN ${matchSql(o.match, types)} THEN ${typedLiteral(o.value, types[column])}`).join(' ')}`
      + ` ELSE ${quoteName(column)} END AS ${quoteName(column)}`);
    const extra = adds.map(o => (o.values.length
      ? `CASE ${o.values.map(v => `WHEN ${matchSql(v.match, types)} THEN ${typedLiteral(v.value, o.type)}`).join(' ')} END`
      : `CAST(NULL AS ${o.type})`) + ` AS ${quoteName(o.column)}`);
    const star = replace.length ? `* REPLACE (\n    ${replace.join(',\n    ')}\n  )` : '*';
    const said = [sets.length ? plural(sets.length, 'cell') + ' changed' : '',
      adds.length ? plural(adds.length, 'column') + ' added' : ''].filter(Boolean).join(', ');
    step('changed', said, `  SELECT ${star}${extra.length ? ',\n    ' + extra.join(',\n    ') : ''}\n  FROM ${from}`);
  }
  const drops = stage.ops.filter(o => o.op === 'drop');
  const renames = stage.ops.filter(o => o.op === 'rename');
  if (drops.length || renames.length) {
    const said = [drops.length ? 'dropped ' + drops.map(o => o.column).join(', ') : '',
      renames.length ? 'renamed ' + renames.map(o => `${o.from} → ${o.to}`).join(', ') : ''].filter(Boolean).join('; ');
    step('reshaped', said, '  SELECT *'
      + (drops.length ? ` EXCLUDE (${drops.map(o => quoteName(o.column)).join(', ')})` : '')
      + (renames.length ? ` RENAME (${renames.map(o => `${quoteName(o.from)} AS ${quoteName(o.to)}`).join(', ')})` : '')
      + ` FROM ${from}`);
  }
  const rows = stage.ops.filter(o => o.op === 'add_row');
  if (rows.length) {
    step('added', plural(rows.length, 'row') + ' added', `  SELECT * FROM ${from}\n` + rows.map(o =>
      '  UNION ALL BY NAME SELECT ' + Object.entries(o.values).map(([column, v]) =>
        `${typedLiteral(v.value, v.type)} AS ${quoteName(column)}`).join(', ')).join('\n'));
  }
  return { ctes, from };
}

// every stage, in order, over the source DataFrame (by its name: whatever it holds when the cell runs)
export function editsSql(source, stages) {
  const ctes = [];
  let from = source && NAME.test(source) ? source : quoteName(source || DEFAULT_NAME);
  (stages || []).forEach((stage, i) => {
    const out = stageSql(stage, from, (stages.length > 1 ? `_${i + 1}` : ''));
    ctes.push(...out.ctes);
    from = out.from;
  });
  const head = `-- ✎ edits of ${source}, recorded in the grid — applied to ${source} as it is when this cell runs`;
  return ctes.length ? `${head}\nWITH\n${ctes.join(',\n')}\nSELECT * FROM ${from}` : `${head}\nSELECT * FROM ${from}`;
}

// what the stages do, in a few words (the cell's card)
export function editsSummary(stages) {
  const n = { delete: 0, set: 0, add_column: 0, drop: 0, rename: [], add_row: 0 };
  (stages || []).forEach(stage => stage.ops.forEach(o => {
    if (o.op === 'rename') {
      n.rename.push(`${o.from} → ${o.to}`);
    } else if (o.op in n) {
      n[o.op] += 1;
    }
  }));
  return [n.delete ? plural(n.delete, 'row') + ' deleted' : '', n.set ? plural(n.set, 'cell') + ' changed' : '',
    ...n.rename, n.drop ? plural(n.drop, 'column') + ' dropped' : '', n.add_column ? plural(n.add_column, 'column') + ' added' : '',
    n.add_row ? plural(n.add_row, 'row') + ' added' : ''].filter(Boolean).join(' · ') || 'no changes';
}

export function editsCell(name, source, stages) {
  const nm = NAME.test(String(name || '')) ? String(name) : DEFAULT_NAME;
  const list = (stages || []).filter(stage => stage.ops.length);
  return {
    source: `# ✎ ${nm} — edits of ${source}: ${editsSummary(list)}`,
    meta: { language: EDITS, name: nm, source, stages: list, sql: editsSql(source, list) },
  };
}
