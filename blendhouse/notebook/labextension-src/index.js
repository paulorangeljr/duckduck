// blendhouse's bridge into JupyterLab (the web app's Notebook tab embeds JupyterLab in an iframe).
//
// The page posts, from the same origin and only as the iframe's parent:
//   {type: 'blendhouse:insert', id, code, sql?} → a code cell below the active one (the active cell itself when it's an
//                                          empty code cell; after the last cell when the active one is the intro
//                                          or a session-setup cell), scrolled into view; never run
//   {type: 'blendhouse:open', id, path}    → opens that notebook
// and gets back {type: 'blendhouse:inserted' | 'blendhouse:opened', id, ok, path, error}. JupyterLab tells the page
// {type: 'blendhouse:ready'} once restored and {type: 'blendhouse:current', path, kernel} when the notebook changes.
//
// The notebook toolbar gets a PySpark / SQL / SQL · blendhouse switch for the active cell (convert() in toggle.js).
// An SQL cell holds only its SQL; the cell's metadata ("blendhouse": {language: "sql", engine, name}) makes it SQL,
// and the blendhouse kernel runs it as name = spark.sql(...). SQL cells are highlighted as SQL, and the DataFrame they
// leave is named on the cell itself, in a strip under the SQL (dfBar: ↳ DataFrame [name]). A table clicked in the page
// arrives as SQL ({sql}) when the cell it goes to is an SQL cell, or the switch was last set to SQL.
import { autocompletion, moveCompletionSelection } from '@codemirror/autocomplete';
import { Prec } from '@codemirror/state';
import { hoverTooltip, keymap } from '@codemirror/view';
import { EditorExtensionRegistry, IEditorExtensionRegistry } from '@jupyterlab/codemirror';
import { INotebookTracker, NotebookActions } from '@jupyterlab/notebook';
import { LabIcon } from '@jupyterlab/ui-components';
import { Widget } from '@lumino/widgets';
import { Chart, registerables } from 'chart.js';
import { EDITS, KEY, NAME, autoNames, checkName, convert, editsCell, editsDiff, editsSummary, freeName, isAuto,
  isEdits, isTable, keyCandidates, modeOf, nameOf, pythonNames, tableCell } from './toggle';

// how a cell's results are shown (▾ Hide), kept on the cell next to — not inside — its SQL/table metadata
const VIEW_KEY = 'blendhouse_view';

// a cell that reads as a card, its editor hidden: a table (rows in the metadata) or edits recorded as steps
function isCard(meta) {
  return isTable(meta) || isEdits(meta);
}

// the cell-language switch differs per kernel. The local DuckDB kernel is plain Python + DuckDB SQL (pandas);
// the Glue kernels have PySpark, Spark SQL, and blendhouse (reader.sql). modesFor(panel) picks the set.
const GLUE_MODES = [
  ['python', 'PySpark', 'Python code, run in the session'],
  ['sql', 'SQL', 'Spark SQL in the session, the result kept as a DataFrame (df = spark.sql(...))'],
  ['blendhouse', 'SQL · blendhouse', 'read through blendhouse (reader.sql), the result kept as a DataFrame']
];
const LOCAL_MODES = [
  ['python', 'Python', 'Python with pandas — an SQL cell becomes name = duck.sql(...).df()'],
  ['duckdb', 'SQL', 'DuckDB SQL (duck.sql), the result kept as a pandas DataFrame — like the SQL tab'],
  ['table', 'Table', 'rows you edit in a grid, kept in the cell itself instead of a wall of pandas code']
];
const ALL_MODES = ['python', 'sql', 'blendhouse', 'duckdb', 'table'];

function kernelName(panel) {
  const session = panel && panel.sessionContext && panel.sessionContext.session;
  return (session && session.kernel && session.kernel.name) || '';
}
// the local DuckDB kernel (not blendhouse_local_pyspark, which is Spark)
function isLocalDuck(panel) {
  return kernelName(panel) === 'blendhouse_local';
}
function modesFor(panel) {
  return isLocalDuck(panel) ? LOCAL_MODES : GLUE_MODES;
}
// map a mode to one this kernel offers (a notebook's kept choice, or a clicked table's engine, may be the other set)
function modeForPanel(panel, mode) {
  if (isLocalDuck(panel)) {
    return mode === 'sql' || mode === 'blendhouse' ? 'duckdb' : mode;
  }
  // a table cell is the local kernel's (it rebuilds the frame with pandas): elsewhere it reads as Python
  return mode === 'table' ? 'python' : mode === 'duckdb' ? 'blendhouse' : mode;
}
// SQL cells in their own colour (amber, readable in light and dark themes): a tinted editor, an amber edge, and
// "SQL → df" by the prompt; the change animates when the switch turns a cell into SQL
const STYLE = `
.jp-CodeCell.blendhouse-sql { --blendhouse-sql: #d97706; --blendhouse-sql-bg: rgba(245, 158, 11, 0.10); }
[data-jp-theme-light='false'] .jp-CodeCell.blendhouse-sql { --blendhouse-sql: #fbbf24; --blendhouse-sql-bg: rgba(251, 191, 36, 0.12); }
.jp-CodeCell.blendhouse-sql .jp-InputArea-editor { background: var(--blendhouse-sql-bg) !important;
  border: 1px solid var(--blendhouse-sql) !important; border-left-width: 4px !important;
  transition: background-color 0.25s ease, border-color 0.25s ease; }
.jp-CodeCell.blendhouse-sql .jp-InputArea-editor .cm-editor,
.jp-CodeCell.blendhouse-sql .jp-InputArea-editor .cm-gutters { background: transparent !important; }
.jp-CodeCell.blendhouse-sql .jp-InputPrompt { color: var(--blendhouse-sql); }
.jp-CodeCell.blendhouse-sql .jp-InputPrompt::after { content: 'SQL'; display: block;
  font-size: 9px; color: var(--blendhouse-sql); font-weight: 700; white-space: nowrap; overflow: hidden;
  text-overflow: ellipsis; }
.jp-CodeCell .jp-InputArea-editor { transition: background-color 0.25s ease, border-color 0.25s ease; }
.jp-CodeCell.blendhouse-table .jp-InputArea-editor { display: none !important; }
.blendhouse-tablecard { display: flex; align-items: center; gap: 9px; flex: 1 1 auto; min-width: 0;
  padding: 6px 150px 6px 10px;
  border: 1px solid var(--jp-border-color2); border-left: 3px solid var(--jp-brand-color1); border-radius: 6px;
  background: var(--jp-layout-color2); }
.blendhouse-tc-icon { color: var(--jp-brand-color1); font-size: 14px; line-height: 1; }
.blendhouse-tc-name { font-family: var(--jp-code-font-family); font-size: 13px; font-weight: 600;
  color: var(--jp-ui-font-color1); }
.blendhouse-tc-size { font-size: 11px; color: var(--jp-ui-font-color2); min-width: 0; overflow: hidden;
  text-overflow: ellipsis; white-space: nowrap; }
.blendhouse-tablecard.is-edits { border-left-color: var(--blendhouse-sql); }
.blendhouse-tablecard.is-edits .blendhouse-tc-icon { color: var(--blendhouse-sql); }
.blendhouse-tc-src { font-family: var(--jp-code-font-family); color: var(--jp-ui-font-color1); }
.blendhouse-tablebtn:disabled { opacity: .45; cursor: not-allowed; }
.blendhouse-gridmode { display: flex; flex-wrap: wrap; gap: 6px 14px; align-items: center; font-size: 11.5px;
  color: var(--jp-ui-font-color2); margin: 0 0 8px; padding: 6px 8px; border-radius: 4px;
  background: var(--jp-layout-color2); }
.blendhouse-gridmode label { display: inline-flex; gap: 4px; align-items: center; cursor: pointer; }
.blendhouse-gridmode code { font-family: var(--jp-code-font-family); color: var(--jp-ui-font-color1); }
.blendhouse-gridmode select { font: inherit; font-size: 11.5px; }
.blendhouse-tablebtn { font: inherit; font-size: 11px; padding: 3px 10px; cursor: pointer; border-radius: 4px;
  border: 1px solid var(--jp-border-color2); background: var(--jp-layout-color1); color: var(--jp-ui-font-color1); }
.blendhouse-tablebtn:hover { border-color: var(--jp-brand-color1); color: var(--jp-brand-color1); }
/* the DataFrame an SQL cell leaves, named on the cell: ↳ DataFrame [name] (auto) — and what's wrong with a name */
.blendhouse-dfbar { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; min-height: 24px;
  margin: 2px 0 2px calc(var(--jp-cell-collapser-width, 8px) + var(--jp-cell-prompt-width, 64px));
  font-size: 11.5px; color: var(--jp-ui-font-color2); }
.blendhouse-dfarrow { color: var(--blendhouse-sql); font-weight: 700; font-size: 13px; line-height: 1; }
.blendhouse-dflabel { color: var(--jp-ui-font-color2); }
.blendhouse-dfname { font-family: var(--jp-code-font-family); font-size: 12px; font-weight: 600;
  color: var(--jp-ui-font-color0); background: var(--blendhouse-sql-bg); border: 1px solid transparent;
  border-radius: 4px; padding: 1px 7px; min-width: 4ch; box-sizing: content-box; cursor: text; }
.blendhouse-dfname:hover { border-color: var(--blendhouse-sql); }
.blendhouse-dfname:focus { outline: none; border-color: var(--blendhouse-sql); background: var(--jp-layout-color0); }
.blendhouse-dfbar.is-auto .blendhouse-dfname:not(:focus) { font-style: italic; font-weight: 500; }
.blendhouse-dfbar.is-error .blendhouse-dfname { border-color: var(--jp-error-color1); }
.blendhouse-dfbar.is-warn .blendhouse-dfname { border-color: var(--jp-warn-color1); }
.blendhouse-dfauto { font-size: 10px; padding: 0 6px; border-radius: 8px; border: 1px solid var(--jp-border-color2);
  color: var(--jp-ui-font-color2); line-height: 15px; }
.blendhouse-dfbar:not(.is-auto) .blendhouse-dfauto { display: none; }
.blendhouse-dfmsg:empty { display: none; }
.blendhouse-dfmsg.auto { color: var(--jp-ui-font-color2); }
.blendhouse-dfmsg.warn { color: var(--jp-warn-color1); }
.blendhouse-dfmsg.error { color: var(--jp-error-color1); }
.blendhouse-dfuse { font: inherit; font-size: 11px; padding: 1px 8px; cursor: pointer; border-radius: 10px;
  border: 1px solid var(--jp-border-color2); background: var(--jp-layout-color1); color: var(--jp-ui-font-color1); }
.blendhouse-dfuse code { font-family: var(--jp-code-font-family); font-weight: 600; }
.blendhouse-dfuse:hover { border-color: var(--jp-brand-color1); color: var(--jp-brand-color1); }
.blendhouse-dfbar.shake .blendhouse-dfname { animation: blendhouse-shake 0.3s; }
@keyframes blendhouse-shake { 25% { transform: translateX(-3px); } 75% { transform: translateX(3px); } }
.blendhouse-gridname { display: flex; align-items: center; gap: 8px; min-height: 20px; margin: 0 0 8px;
  font-size: 11.5px; }
.blendhouse-gridname:empty { display: none; }
.blendhouse-preview { padding: 7px 9px; font-size: 11.5px; max-width: min(92vw, 1100px); color: var(--jp-ui-font-color1); }
/* the whole table: every column, scrolled inside the popup (it stays open while the pointer is on it) */
.blendhouse-preview-scroll { max-width: min(90vw, 1080px); max-height: min(55vh, 420px); overflow: auto; }
.blendhouse-preview-head { margin: 0 0 6px; color: var(--jp-ui-font-color2); }
.blendhouse-preview-head code { font-weight: 700; color: var(--jp-ui-font-color0); }
.blendhouse-preview table { border-collapse: collapse; font-family: var(--jp-code-font-family); font-size: 11px; }
.blendhouse-preview th, .blendhouse-preview td { padding: 2px 7px; text-align: left; white-space: nowrap;
  border-bottom: 1px solid var(--jp-border-color2); max-width: 260px; overflow: hidden; text-overflow: ellipsis; }
.blendhouse-preview th { position: sticky; top: 0; background: var(--jp-layout-color1); }
.blendhouse-preview th div { font-weight: normal; color: var(--jp-ui-font-color2); font-size: 10px; }
.blendhouse-preview-null { color: var(--jp-ui-font-color3); }
.blendhouse-preview-more { margin-top: 4px; color: var(--jp-ui-font-color2); }
/* the cell you are on, drawn inside its borders — the browser's default ring spills over the grid lines */
.blendhouse-grid input:focus { outline: 2px solid var(--jp-brand-color1); outline-offset: -2px; }
.blendhouse-grid input:focus::selection { background: var(--jp-brand-color1); color: var(--jp-layout-color1); }
.blendhouse-langswitch select.blendhouse-on { border-color: #d97706; color: #d97706; font-weight: 600; }
.blendhouse-langswitch { display: flex; align-items: center; gap: 4px; }
.blendhouse-langswitch select { height: 24px; }
.blendhouse-langswitch input { width: 90px; height: 20px; font-family: var(--jp-code-font-family); font-size: 12px; }
.blendhouse-langswitch .blendhouse-arrow { color: var(--jp-ui-font-color2); font-size: 12px; }
.blendhouse-tables-panel { display: flex; flex-direction: column; min-width: 240px; overflow: hidden;
  background: var(--jp-layout-color1); color: var(--jp-ui-font-color1); }
.blendhouse-tp-head { font-size: var(--jp-ui-font-size0); font-weight: 600; text-transform: uppercase;
  letter-spacing: 0.06em; color: var(--jp-ui-font-color2); padding: 8px 12px 4px; }
.blendhouse-tp-search { margin: 0 10px 6px; padding: 4px 6px; font-size: var(--jp-ui-font-size1);
  background: var(--jp-input-background); color: var(--jp-ui-font-color1);
  border: 1px solid var(--jp-border-color2); border-radius: 3px; }
.blendhouse-tp-search:focus { outline: none; border-color: var(--jp-brand-color1); }
.blendhouse-tp-empty { padding: 8px 12px; color: var(--jp-ui-font-color2); font-size: var(--jp-ui-font-size0); }
.blendhouse-tp-new { margin: 0 10px 6px; padding: 4px 8px; font-size: var(--jp-ui-font-size1); cursor: pointer;
  background: var(--jp-layout-color1); color: var(--jp-ui-font-color1); border: 1px solid var(--jp-border-color2);
  border-radius: 3px; text-align: left; }
.blendhouse-tp-new:hover { border-color: var(--jp-brand-color1); color: var(--jp-brand-color1); }
.blendhouse-tp-list { flex: 1; overflow: auto; padding-bottom: 8px; }
.blendhouse-tp-group { display: flex; align-items: center; gap: 6px; width: 100%; border: 0; cursor: pointer;
  padding: 5px 10px 3px; font-size: var(--jp-ui-font-size0); font-weight: 600; text-align: left;
  color: var(--jp-ui-font-color2); position: sticky; top: 0; background: var(--jp-layout-color1); }
.blendhouse-tp-group:hover { color: var(--jp-ui-font-color1); }
.blendhouse-tp-caret { width: 10px; font-size: 9px; color: var(--jp-ui-font-color2); }
.blendhouse-tp-svc { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.blendhouse-tp-count { font-weight: 400; color: var(--jp-ui-font-color3); background: var(--jp-layout-color2);
  border-radius: 8px; padding: 0 6px; font-size: var(--jp-ui-font-size0); }
.blendhouse-tp-row { display: block; width: 100%; text-align: left; border: 0; background: transparent;
  color: var(--jp-ui-font-color1); font-size: var(--jp-ui-font-size1); padding: 3px 12px 3px 26px; cursor: pointer;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.blendhouse-tp-row::before { content: '▦'; margin-right: 6px; color: var(--jp-brand-color1); font-size: 11px; opacity: .75; }
.blendhouse-tp-row:hover { background: var(--jp-layout-color2); }
.blendhouse-tp-kind { color: var(--jp-ui-font-color3); font-size: var(--jp-ui-font-size0); }
`;

function addStyle() {
  if (document.getElementById('blendhouse-notebook-style')) {
    return;
  }
  const style = document.createElement('style');
  style.id = 'blendhouse-notebook-style';
  style.textContent = STYLE;
  document.head.appendChild(style);
}

// the "Tables" panel in JupyterLab's own left sidebar — the blendhouse catalog, inside the IDE instead of a second
// list beside it. The page (window.parent) sends the tables (blendhouse:tables) and inserts the one clicked
// (blendhouse:use-table → the page's notebookInsert); works only embedded in the blendhouse app (it has the catalog).
const tablesIcon = new LabIcon({
  name: 'blendhouse:tables',
  // a database cylinder (three stacked discs), so the sidebar tab doesn't read as the Table of Contents icon
  svgstr: '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16">'
    + '<g class="jp-icon3" fill="#616161">'
    + '<path d="M8 1.5c-2.76 0-5 .95-5 2.12S5.24 5.75 8 5.75s5-.96 5-2.13S10.76 1.5 8 1.5Z"/>'
    + '<path d="M3 6.1v2.4c0 1.17 2.24 2.12 5 2.12s5-.95 5-2.12V6.1c-1.06.82-3.05 1.15-5 1.15S4.06 6.92 3 6.1Z"/>'
    + '<path d="M3 10.1v2.3c0 1.17 2.24 2.1 5 2.1s5-.93 5-2.1v-2.3c-1.06.82-3.05 1.15-5 1.15S4.06 10.92 3 10.1Z"/>'
    + '</g></svg>'
});

function escText(s) {
  return String(s == null ? '' : s).replace(/[&<>]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]));
}
function escAttr(s) {
  return escText(s).replace(/"/g, '&quot;');
}

// embedded in the blendhouse app's iframe (there's a parent window) vs. a standalone JupyterLab window
const EMBEDDED = typeof window !== 'undefined' && window.parent && window.parent !== window;
let gApp = null;  // the JupyterLab app, for inserting a cell locally in a standalone window

// a /api/tables row → the shape the panel shows (same flattening the page's nbTables() does)
function flattenTables(rows) {
  return (rows || []).map(t => ({
    name: t.saved_name || t.name,
    label: t.saved_name || t.address || t.name,
    kind: t.kind || 'table',
    service: t.service || 'other',
    saved: !!t.saved,
    sql: t.usage || ('SELECT * FROM ' + (t.saved_name || t.name) + ' LIMIT 100')
  }));
}

// a clicked table: embedded → ask the page to insert it; standalone → fetch the cell code and insert it here
function useTable(sql) {
  if (EMBEDDED) {
    post({ type: 'blendhouse:use-table', sql });
    return;
  }
  fetch('/api/notebook/code', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ sql })
  })
    .then(r => (r.ok ? r.json() : Promise.reject(new Error(String(r.status)))))
    .then(res => { if (gApp && gTracker) { insert(gApp, gTracker, res.code, res.sql); } })
    .catch(() => {});
}

class TablesPanel extends Widget {
  constructor() {
    super();
    this.id = 'blendhouse-tables';
    this.title.caption = 'blendhouse — tables';
    this.title.icon = tablesIcon;
    this.addClass('blendhouse-tables-panel');
    this.tables = [];
    this.filter = '';
    this.collapsed = new Set();  // services folded shut (by name)
    const head = document.createElement('div');
    head.className = 'blendhouse-tp-head';
    head.textContent = 'Tables';
    const search = document.createElement('input');
    search.type = 'search';
    search.placeholder = 'Filter tables';
    search.className = 'blendhouse-tp-search';
    search.addEventListener('input', () => {
      this.filter = search.value.trim().toLowerCase();
      this.renderList();
    });
    const newBtn = document.createElement('button');
    newBtn.type = 'button';
    newBtn.className = 'blendhouse-tp-new';
    newBtn.textContent = '＋ New table';
    newBtn.title = 'Build a new table in a grid and insert it as a DataFrame';
    newBtn.addEventListener('click', () => openGridEditor({
      title: 'New table', columns: ['col1', 'col2', 'col3'], rows: [], suggestName: 'new_table'
    }));
    this.empty = document.createElement('div');
    this.empty.className = 'blendhouse-tp-empty';
    this.empty.textContent = 'Loading tables…';
    this.list = document.createElement('div');
    this.list.className = 'blendhouse-tp-list';
    this.list.addEventListener('click', event => {
      const group = event.target.closest('[data-group]');
      if (group) {
        const svc = group.getAttribute('data-group');
        if (this.collapsed.has(svc)) {
          this.collapsed.delete(svc);
        } else {
          this.collapsed.add(svc);
        }
        this.renderList();
        return;
      }
      const row = event.target.closest('[data-sql]');
      if (row) {
        useTable(row.getAttribute('data-sql'));
      }
    });
    this.node.append(head, search, newBtn, this.empty, this.list);
    this.requestTables();
  }

  // embedded: the page pushes the catalog (blendhouse:tables); standalone: fetch /api/tables directly (same origin)
  requestTables() {
    if (EMBEDDED) {
      post({ type: 'blendhouse:tables?' });
      return;
    }
    fetch('/api/tables', { headers: { 'Content-Type': 'application/json' } })
      .then(r => (r.ok ? r.json() : Promise.reject(new Error(r.status === 401 ? 'token' : String(r.status)))))
      .then(rows => this.setTables(flattenTables(rows)))
      .catch(err => {
        this.empty.textContent = err && err.message === 'token'
          ? 'This server needs a token — open the Notebook tab in the blendhouse app to see your tables.'
          : 'Couldn’t load tables here — open the Notebook tab in the blendhouse app.';
        this.setTables([]);
      });
  }

  setTables(tables) {
    this.tables = Array.isArray(tables) ? tables : [];
    this.renderList();
  }

  // a plain registered name is "<service>_<table>"; the group header already shows the service, so drop the prefix
  shortLabel(t) {
    const label = t.label || t.name || '';
    const svc = t.service || '';
    if (svc && label.toLowerCase().startsWith(svc.toLowerCase() + '_')) {
      return label.slice(svc.length + 1);
    }
    return label;
  }

  renderList() {
    this.empty.style.display = this.tables.length ? 'none' : '';
    const f = this.filter;
    const shown = this.tables.filter(
      t => !f || `${t.name || ''} ${t.label || ''} ${t.service || ''}`.toLowerCase().includes(f)
    );
    const groups = {};
    shown.forEach(t => {
      (groups[t.service || 'other'] = groups[t.service || 'other'] || []).push(t);
    });
    const html = Object.keys(groups)
      .sort()
      .map(svc => {
        const open = !!f || !this.collapsed.has(svc);  // a filter force-opens every matching group
        const rows = open
          ? groups[svc]
              .map(t =>
                `<button type="button" class="blendhouse-tp-row" data-sql="${escAttr(t.sql)}" ` +
                `title="${escAttr(t.sql)}">${escText(this.shortLabel(t))}` +
                (t.kind && t.kind !== 'table' ? ` <span class="blendhouse-tp-kind">${escText(t.kind)}</span>` : '') +
                '</button>'
              )
              .join('')
          : '';
        return (
          `<button type="button" class="blendhouse-tp-group${open ? '' : ' collapsed'}" ` +
          `data-group="${escAttr(svc)}" aria-expanded="${open}">` +
          `<span class="blendhouse-tp-caret">${open ? '▾' : '▸'}</span>` +
          `<span class="blendhouse-tp-svc">${escText(svc)}</span>` +
          `<span class="blendhouse-tp-count">${groups[svc].length}</span></button>` +
          rows
        );
      })
      .join('');
    this.list.innerHTML = html || (f && this.tables.length ? '<div class="blendhouse-tp-empty">Nothing matches.</div>' : '');
  }

  onAfterShow() {
    this.requestTables();  // in case the catalog changed while the panel was hidden
  }
}

// ---- inline autocomplete in SQL cells: the DataFrames the notebook's SQL cells leave + the catalog tables -------
// A CodeMirror 6 completion source, scoped to SQL cells (model mimeType text/x-sql). It reads live: the other SQL
// cells' DataFrame names (their metadata) and the Tables panel's catalog, so `FROM `/`JOIN ` offers them; and the
// columns of the tables this query reads — learned from the SQL cells' result outputs, which the kernel tags with
// each result's columns (so a column shows up once its cell has run, the same as the SQL tab's column memory).
let gTracker = null;  // the notebook tracker, for the current notebook's SQL-cell names
let gPanel = null;    // the Tables panel, for the catalog names

const SQL_KEYWORDS = ['SELECT', 'FROM', 'WHERE', 'JOIN', 'LEFT JOIN', 'INNER JOIN', 'GROUP BY', 'ORDER BY',
  'LIMIT', 'UNION ALL', 'UNION', 'ON', 'USING', 'AS', 'AND', 'OR', 'NOT', 'IN', 'DISTINCT', 'COUNT(*)',
  'HAVING', 'WITH'];

// a top-level `name = <rhs>` in a Python cell whose rhs looks like it yields a DataFrame — so a df built in a
// Python cell (duck.sql(...).df(), pd.DataFrame(...), .toPandas()…) is offered too, not only SQL cells' DataFrames
const PY_ASSIGN = /^([A-Za-z_]\w*)\s*=\s*(.*)$/;
const PY_DATAFRAME = /\b(?:duck|reader|spark)\s*\.\s*sql\(|\.df\(\)|\.toPandas\(\)|\b(?:pd|pandas)\s*\.\s*(?:DataFrame|read_\w+|concat|merge|json_normalize)\b/;

function pythonDataFrames(seen, items) {
  const panel = gTracker && gTracker.currentWidget;
  if (!panel || !panel.content) {
    return;
  }
  panel.content.widgets.forEach(cell => {
    if (!cell.model || cell.model.type !== 'code') {
      return;
    }
    const meta = cell.model.getMetadata ? cell.model.getMetadata(KEY) : undefined;
    if (meta && meta.language === 'sql') {
      return;  // SQL cells are handled by their metadata
    }
    cell.model.sharedModel.getSource().split('\n').forEach(line => {
      const m = PY_ASSIGN.exec(line);  // top-level (no indent): a module-level name, not a local inside a def
      if (m && !m[1].startsWith('_') && !seen.has(m[1]) && PY_DATAFRAME.test(m[2])) {
        seen.add(m[1]);
        items.push({ label: m[1], type: 'variable', detail: 'DataFrame', boost: 2 });
      }
    });
  });
}

// the names you can read in an SQL cell now: the DataFrames the notebook's SQL cells leave (metadata) and the ones
// Python cells build, then the catalog tables
function sqlNames() {
  const items = [];
  const seen = new Set();
  const panel = gTracker && gTracker.currentWidget;
  if (panel && panel.content) {
    panel.content.widgets.forEach(cell => {
      if (!cell.model || cell.model.type !== 'code') {
        return;
      }
      const meta = cell.model.getMetadata ? cell.model.getMetadata(KEY) : undefined;
      if (meta && meta.language === 'sql' && meta.name && !seen.has(meta.name)) {
        seen.add(meta.name);
        items.push({ label: meta.name, type: 'variable', detail: 'DataFrame', boost: 2 });
      }
    });
  }
  pythonDataFrames(seen, items);
  if (gPanel && Array.isArray(gPanel.tables)) {
    gPanel.tables.forEach(t => {
      const label = t.label || t.name;
      if (label && !seen.has(label)) {
        seen.add(label);
        items.push({ label, type: 'class', detail: t.service || 'table', boost: 1 });
      }
    });
  }
  return items;
}

// a SQL string's single-quoted literals and comments blanked (same length), so a word inside one isn't matched
// (double-quoted names are kept — in DuckDB "My Table" is an identifier, which FROM/JOIN may name)
function maskSql(s) {
  return (s || '')
    .replace(/'(?:[^']|'')*'/g, m => ' '.repeat(m.length))
    .replace(/--[^\n]*/g, m => ' '.repeat(m.length))
    .replace(/\/\*[\s\S]*?\*\//g, m => ' '.repeat(m.length));
}

// {DataFrame name: [columns]} learned from the notebook's SQL-cell outputs — the kernel tags each result's
// display_data with its columns, so columns appear once a cell has run (like the SQL tab's own column memory)
function sqlColumns() {
  const map = {};
  const panel = gTracker && gTracker.currentWidget;
  if (!panel || !panel.content) {
    return map;
  }
  panel.content.widgets.forEach(cell => {
    if (!cell.model || cell.model.type !== 'code') {
      return;
    }
    const outputs = cell.model.outputs;
    const meta = cell.model.getMetadata ? cell.model.getMetadata(KEY) : undefined;
    for (let i = 0; outputs && i < outputs.length; i++) {
      const out = outputs.get(i);
      const dd = out && out.metadata && out.metadata[KEY];
      if (dd && Array.isArray(dd.columns) && dd.columns.length) {
        const name = dd.name || (meta && meta.name);
        if (name) {
          map[name] = dd.columns.slice();
        }
      }
    }
  });
  return map;
}

// aliases that are really keywords, never the name after a table (FROM t WHERE …)
const ALIAS_STOP = new Set(['where', 'on', 'using', 'group', 'order', 'limit', 'having', 'join', 'inner', 'left',
  'right', 'full', 'cross', 'natural', 'union', 'and', 'or', 'select', 'as', 'offset', 'window', 'qualify']);
const FROM_REF = new RegExp(
  '\\b(?:from|join)\\s+' +
  '("[^"]+"|`[^`]+`|[A-Za-z_][\\w$]*(?:\\s*\\.\\s*(?:"[^"]+"|`[^`]+`|[A-Za-z_][\\w$]*))*)' +  // the table
  '(?:\\s+(?:as\\s+)?("[^"]+"|`[^`]+`|[A-Za-z_]\\w*))?',                                       // an optional alias
  'gi');

// the tables/DataFrames an SQL query reads → {alias or name (lowercased): the name}. `FROM a.b c` → the last part
function refMap(query) {
  const masked = maskSql(query);
  const map = {};
  let m;
  FROM_REF.lastIndex = 0;
  while ((m = FROM_REF.exec(masked))) {
    const parts = m[1].split('.').map(p => p.trim().replace(/^["`]|["`]$/g, ''));
    const name = parts[parts.length - 1];
    if (!name) {
      continue;
    }
    map[name.toLowerCase()] = name;
    if (m[2]) {
      const alias = m[2].replace(/^["`]|["`]$/g, '');
      if (!ALIAS_STOP.has(alias.toLowerCase())) {
        map[alias.toLowerCase()] = name;
      }
    }
  }
  return map;
}

// a name's columns in the learned map, matched case-insensitively
function columnsOf(name, cols) {
  if (cols[name]) {
    return cols[name];
  }
  const lc = name.toLowerCase();
  const key = Object.keys(cols).find(k => k.toLowerCase() === lc);
  return key ? cols[key] : null;
}

// the columns for a reference used in the query (an alias or a table name)
function columnsForRef(ref, query) {
  return columnsOf(refMap(query)[ref.toLowerCase()] || ref, sqlColumns());
}

// every column of the tables this query reads (that we've learned)
function queryColumns(query) {
  const cols = sqlColumns();
  const out = [];
  const seen = new Set();
  new Set(Object.values(refMap(query))).forEach(name => {
    (columnsOf(name, cols) || []).forEach(c => {
      if (!seen.has(c)) {
        seen.add(c);
        out.push(c);
      }
    });
  });
  return out;
}

// the completion source for one editor (its model is captured so we only fire on SQL cells)
function sqlCompletionSource(model) {
  return context => {
    if (!model || model.mimeType !== 'text/x-sql') {
      return null;  // only SQL cells
    }
    const word = context.matchBefore(/[\w]+/);
    const before = context.state.sliceDoc(Math.max(0, context.pos - 200), context.pos);
    // `alias.`/`name.` → that table's columns (only; an unresolved dotted name offers nothing, rather than table
    // names that would double the prefix into security.security.proxy_logs)
    const dot = /([\w"`]+)\s*\.\s*[\w]*$/.exec(before);
    if (dot) {
      const cols = columnsForRef(dot[1].replace(/["`]/g, ''), context.state.doc.toString());
      if (!cols || !cols.length) {
        return null;
      }
      return {
        from: word ? word.from : context.pos,
        options: cols.map(c => ({ label: c, type: 'property', detail: 'column' })),
        validFor: /^[\w]*$/
      };
    }
    const afterRef = /(?:\bfrom\b|\bjoin\b|,)\s*[\w]*$/i.test(before);  // a table position
    if (!context.explicit && !afterRef && (!word || word.from === word.to)) {
      return null;
    }
    const names = sqlNames();
    // after FROM/JOIN only names; elsewhere names + the columns of the tables this query reads + keywords
    const options = afterRef
      ? names
      : names
          .concat(queryColumns(context.state.doc.toString())
            .map(c => ({ label: c, type: 'property', detail: 'column', boost: 1 })))
          .concat(SQL_KEYWORDS.map(k => ({ label: k, type: 'keyword' })));
    if (!options.length) {
      return null;
    }
    return { from: word ? word.from : context.pos, options, validFor: /^[\w]*$/ };
  };
}

function metaOf(cell) {
  return cell.model.getMetadata ? cell.model.getMetadata(KEY) : undefined;
}

// The project was called duckduck: notebooks saved then keep their SQL / table / edits cells, the hidden results and
// the notebook's last cell language under the old keys. Moved to the new ones when a notebook opens (once; the
// notebook is then saved with the new keys), so every reader below only ever looks at KEY / VIEW_KEY.
const LEGACY_KEYS = [['duckduck', KEY], ['duckduck_view', VIEW_KEY]];

function migrateLegacy(panel) {
  const models = [panel.model, ...panel.content.widgets.map(cell => cell.model)];
  models.forEach(model => {
    if (!model || !model.getMetadata) {
      return;
    }
    LEGACY_KEYS.forEach(([old, key]) => {
      const value = model.getMetadata(old);
      if (value === undefined) {
        return;
      }
      if (model.getMetadata(key) === undefined) {
        model.setMetadata(key, value);
      }
      model.deleteMetadata(old);
    });
  });
}

// a cell's source and metadata replaced together
function setCell(cell, result) {
  const model = cell.model;
  model.sharedModel.transact(() => {
    if (result.meta) {
      model.setMetadata(KEY, result.meta);
    } else if (model.getMetadata(KEY) !== undefined) {
      model.deleteMetadata(KEY);
    }
    if (model.sharedModel.getSource() !== result.source) {
      model.sharedModel.setSource(result.source);
    }
  });
}

// ---- the names a DataFrame could collide with ------------------------------------------------------------------

// "cell 4": a cell by its place in the notebook (execution counts change, the order is what the reader sees)
function cellLabel(notebook, cell) {
  return `cell ${notebook.widgets.indexOf(cell) + 1}`;
}

// the DataFrames the notebook's SQL and table cells leave, except `except`'s own → [{name, label}]
function cellNames(notebook, except) {
  const out = [];
  notebook.widgets.forEach(cell => {
    if (cell === except || cell.model.type !== 'code') {
      return;
    }
    const source = cell.model.sharedModel.getSource();
    const meta = metaOf(cell);
    if (meta && modeOf(source, meta) !== 'python') {
      const name = nameOf(source, meta);
      if (name) {
        out.push({ name, label: cellLabel(notebook, cell) });
      }
    }
  });
  return out;
}

// what the notebook's Python cells set at their top level (read statically: works before anything ran) → {name: label}
function pythonCellNames(notebook) {
  const out = {};
  notebook.widgets.forEach(cell => {
    if (cell.model.type !== 'code') {
      return;
    }
    const source = cell.model.sharedModel.getSource();
    if (modeOf(source, metaOf(cell)) !== 'python') {
      return;
    }
    for (const name of pythonNames(source)) {
      if (!(name in out)) {
        out[name] = cellLabel(notebook, cell);
      }
    }
  });
  return out;
}

// The kernel's own variables, asked of the local kernel with a silent request (nothing printed, no execution count,
// nothing kept in history): {name: [frame | module | code | value, type name]}. base64 so the reply's repr can't be
// misread. Kept a few seconds per notebook and dropped whenever a cell has run. The Glue kernels answer from their
// own process, not the session's, so they're not asked — the notebook's own names still are checked there.
const KERNEL_NAMES = new WeakMap();
const KERNEL_NAMES_EXPR = "__import__('base64').b64encode(__import__('json').dumps({k: [('frame' if type(v).__name__ "
  + "== 'DataFrame' else 'module' if type(v).__name__ == 'module' else 'code' if callable(v) else 'value'), "
  + "type(v).__name__] for k, v in list(globals().items()) if not k.startswith('_') and k not in ('In', 'Out', "
  + "'exit', 'quit', 'get_ipython')}).encode()).decode()";

function knownKernelNames(notebook) {
  const kept = KERNEL_NAMES.get(notebook);
  return kept ? kept.names : null;
}

async function kernelNames(panel, maxAge = 3000) {
  const notebook = panel.content;
  const kept = KERNEL_NAMES.get(notebook);
  if (kept && Date.now() - kept.at < maxAge) {
    return kept.names;
  }
  const session = panel.sessionContext && panel.sessionContext.session;
  const kernel = session && session.kernel;
  if (!kernel || !isLocalDuck(panel)) {
    return null;
  }
  try {
    const future = kernel.requestExecute({
      code: '', silent: true, store_history: false, user_expressions: { names: KERNEL_NAMES_EXPR }
    });
    const reply = await Promise.race([future.done,
      new Promise((_, fail) => setTimeout(() => fail(new Error('the kernel is busy')), 2500))]);
    const got = reply && reply.content && reply.content.user_expressions && reply.content.user_expressions.names;
    if (!got || got.status !== 'ok') {
      return kept ? kept.names : null;
    }
    const names = JSON.parse(atob(String(got.data['text/plain'] || '').replace(/^['"]|['"]$/g, '')));
    KERNEL_NAMES.set(notebook, { at: Date.now(), names });
    return names;
  } catch (e) {
    return kept ? kept.names : null;  // busy or gone: the notebook's own names are still checked
  }
}

// ---- the chart's "Rows: Every row": the kernel reduces the whole DataFrame to what the chart draws ---------------
// The output's chart builder (sqlcells._VIEWER_JS) calls window.__blendhouseChartAll(outputNode, spec). The spec goes to
// blendhouse.notebook.charting.answer in a silent request (user_expressions: nothing printed, no execution count,
// nothing in the history), base64 both ways; the answer is a few summary rows or a capped sample, never the frame.
// Only the local DuckDB kernel has the frame in its own process (the Glue kernels' frames live in a remote session).
function utf8ToBase64(text) {
  let binary = '';
  new TextEncoder().encode(text).forEach(byte => {
    binary += String.fromCharCode(byte);
  });
  return btoa(binary);
}

function base64ToUtf8(text) {
  return new TextDecoder().decode(Uint8Array.from(atob(text), ch => ch.charCodeAt(0)));
}

async function chartEveryRow(node, spec) {
  const panel = (gTracker && node && gTracker.find(p => p.node.contains(node))) || (gTracker && gTracker.currentWidget);
  if (!panel) {
    return { error: 'No notebook holds this output.' };
  }
  if (!isLocalDuck(panel)) {
    return { error: 'Every row is read by the local DuckDB kernel — this notebook runs on another kernel, so the '
      + 'chart uses the rows shown.' };
  }
  const session = panel.sessionContext && panel.sessionContext.session;
  const kernel = session && session.kernel;
  if (!kernel) {
    return { error: 'The kernel isn’t running — start it and run the cell again.' };
  }
  const expression = "__import__('blendhouse.notebook.charting', fromlist=['answer']).answer('"
    + utf8ToBase64(JSON.stringify(spec)) + "', globals())";
  try {
    const future = kernel.requestExecute({
      code: '', silent: true, store_history: false, user_expressions: { chart: expression }
    });
    const reply = await Promise.race([future.done, new Promise((_, fail) => setTimeout(
      () => fail(new Error('The kernel is busy (a cell is still running) — try again when it’s idle.')), 120000))]);
    const got = reply && reply.content && reply.content.user_expressions && reply.content.user_expressions.chart;
    if (!got) {
      return { error: 'The kernel didn’t answer.' };
    }
    if (got.status !== 'ok') {
      return { error: `${got.ename || 'Error'}: ${got.evalue || 'the kernel couldn’t read the DataFrame'}` };
    }
    return JSON.parse(base64ToUtf8(String(got.data['text/plain'] || '').replace(/^['"]|['"]$/g, '')));
  } catch (e) {
    return { error: String((e && e.message) || e) };
  }
}

// ---- hovering a DataFrame's name in an SQL cell: a glance at it --------------------------------------------------
// Point at `orders` in `SELECT … FROM orders` and a small card shows its columns, first rows and size. First from the
// output of the cell that leaves it (its result JSON — instant, no kernel), else from the local kernel, asked only
// about a name it holds as a DataFrame (a silent request; kept until a cell runs). A name nothing holds shows nothing.
const PREVIEWS = new WeakMap();  // notebook → Map(name → preview)

// a silent request to the local kernel: one base64-JSON expression of blendhouse.notebook.charting → its answer
async function askKernel(panel, expression, ms = 4000) {
  const session = panel && panel.sessionContext && panel.sessionContext.session;
  const kernel = session && session.kernel;
  if (!kernel || !isLocalDuck(panel)) {
    return null;
  }
  try {
    const future = kernel.requestExecute({
      code: '', silent: true, store_history: false, user_expressions: { answer: expression }
    });
    const reply = await Promise.race([future.done, new Promise((_, fail) => setTimeout(
      () => fail(new Error('the kernel is busy')), ms))]);
    const got = reply && reply.content && reply.content.user_expressions && reply.content.user_expressions.answer;
    if (!got || got.status !== 'ok') {
      return null;
    }
    return JSON.parse(base64ToUtf8(String(got.data['text/plain'] || '').replace(/^['"]|['"]$/g, '')));
  } catch (e) {
    return null;
  }
}

function panelOfModel(model) {
  return gTracker ? gTracker.find(p => p.content && p.content.widgets.some(c => c.model === model)) : null;
}

// the preview the cell that leaves `name` already shows in its output (null: no cell leaves it)
function outputPreview(notebook, name, except) {
  for (const cell of notebook.widgets) {
    if (cell.model === except || cell.model.type !== 'code') {
      continue;
    }
    const source = cell.model.sharedModel.getSource();
    const meta = metaOf(cell);
    if (!meta || modeOf(source, meta) === 'python' || nameOf(source, meta) !== name) {
      continue;
    }
    const outputs = cell.model.outputs;
    for (let i = 0; outputs && i < outputs.length; i++) {
      const html = outputs.get(i).data && outputs.get(i).data['text/html'];
      const data = html && rowsOfOutput(Array.isArray(html) ? html.join('') : html);
      if (data) {
        return { name, from: cellLabel(notebook, cell), columns: data.columns, rows: data.rows.slice(0, PREVIEW_ROWS),
          total: data.total == null ? (data.more ? null : data.rows.length) : data.total, width: data.columns.length };
      }
    }
    return { name, from: cellLabel(notebook, cell), notRun: true };
  }
  return null;
}

async function dataframePreview(panel, name, except) {
  const notebook = panel.content;
  const local = outputPreview(notebook, name, except);
  if (local && !local.notRun) {
    return local;
  }
  let kept = PREVIEWS.get(notebook);
  if (!kept) {
    kept = new Map();
    PREVIEWS.set(notebook, kept);
  }
  if (!kept.has(name)) {
    const names = await kernelNames(panel);
    let answer = null;
    if (names && names[name] && names[name][0] === 'frame') {
      answer = await askKernel(panel, "__import__('blendhouse.notebook.charting', fromlist=['preview']).preview('"
        + utf8ToBase64(name) + "', globals())");
    }
    kept.set(name, answer && !answer.missing && !answer.error ? answer : null);
  }
  const fromKernel = kept.get(name);
  if (fromKernel) {
    return { ...fromKernel, from: local ? local.from : 'the kernel' };
  }
  return local;  // a cell leaves it but hasn't run yet: say so
}

// rows a hover preview shows (every column — the popup scrolls sideways)
const PREVIEW_ROWS = 8;

function previewCell(value) {
  if (value === null || value === undefined) {
    return '∅';
  }
  const text = typeof value === 'object' ? JSON.stringify(value) : String(value);
  return text.length > 80 ? text.slice(0, 79) + '…' : text;
}

function previewDom(p) {
  const box = document.createElement('div');
  box.className = 'blendhouse-preview';
  const head = document.createElement('div');
  head.className = 'blendhouse-preview-head';
  const title = document.createElement('code');
  title.textContent = p.name;
  const size = document.createElement('span');
  const cols = p.width != null ? p.width : (p.columns || []).length;
  size.textContent = p.notRun ? ` · from ${p.from}, which hasn’t run yet`
    : ` · ${p.total == null ? 'more than ' + (p.rows || []).length : Number(p.total).toLocaleString()} row`
      + `${p.total === 1 ? '' : 's'} × ${cols} column${cols === 1 ? '' : 's'} · from ${p.from}`;
  head.append(title, size);
  box.appendChild(head);
  if (p.notRun || !(p.columns || []).length) {
    return box;
  }
  const table = document.createElement('table');
  const tr = document.createElement('tr');
  p.columns.forEach(([column, type]) => {
    const th = document.createElement('th');
    th.textContent = column;
    const small = document.createElement('div');
    small.textContent = type || '';
    th.appendChild(small);
    tr.appendChild(th);
  });
  table.appendChild(tr);
  (p.rows || []).forEach(row => {
    const line = document.createElement('tr');
    row.slice(0, p.columns.length).forEach(value => {
      const td = document.createElement('td');
      td.textContent = previewCell(value);
      td.title = value === null || value === undefined ? 'NULL'
        : (typeof value === 'object' ? JSON.stringify(value) : String(value));
      if (value === null || value === undefined) {
        td.className = 'blendhouse-preview-null';
      }
      line.appendChild(td);
    });
    table.appendChild(line);
  });
  const scroll = document.createElement('div');
  scroll.className = 'blendhouse-preview-scroll';
  scroll.appendChild(table);
  box.appendChild(scroll);
  if (cols > p.columns.length) {
    const more = document.createElement('div');
    more.className = 'blendhouse-preview-more';
    more.textContent = `+ ${cols - p.columns.length} more column${cols - p.columns.length === 1 ? '' : 's'}`;
    box.appendChild(more);
  }
  return box;
}

function dataframeHover(model) {
  return hoverTooltip(async (view, pos) => {
    if (!model || model.mimeType !== 'text/x-sql') {
      return null;
    }
    const line = view.state.doc.lineAt(pos);
    const text = line.text;
    let start = pos - line.from;
    let end = start;
    while (start > 0 && /\w/.test(text[start - 1])) {
      start--;
    }
    while (end < text.length && /\w/.test(text[end])) {
      end++;
    }
    if (start === end || text[start - 1] === '.' || !NAME.test(text.slice(start, end))) {
      return null;  // nothing, or a column of an alias (t.col)
    }
    const before = text.slice(0, start);
    if ((before.match(/'/g) || []).length % 2 || before.includes('--')) {
      return null;  // inside a string or a comment
    }
    const panel = panelOfModel(model);
    const p = panel && await dataframePreview(panel, text.slice(start, end), model);
    if (!p) {
      return null;
    }
    return { pos: line.from + start, end: line.from + end, above: true, create: () => ({ dom: previewDom(p) }) };
  }, { hoverTime: 300 });
}

// is `value` a good name for `cell`'s DataFrame (except = the cell itself; own = the name it has now)?
function nameCheck(panel, cell, value, own) {
  const notebook = panel.content;
  return checkName(value, {
    own, cells: cellNames(notebook, cell), python: pythonCellNames(notebook), kernel: knownKernelNames(notebook)
  });
}

// automatic DataFrame names (toggle.js autoNames): kept in each SQL cell's metadata, which the kernel reads
function nameCells(notebook) {
  const cells = notebook.widgets.filter(cell => cell.model.type === 'code' && modeOf(cell.model.sharedModel.getSource(),
    metaOf(cell)) !== 'python' && metaOf(cell));
  const names = autoNames(cells.map(cell => ({ source: cell.model.sharedModel.getSource(), meta: metaOf(cell) })),
    Object.keys(pythonCellNames(notebook)));
  cells.forEach((cell, i) => {
    const meta = metaOf(cell);
    if (isAuto(meta) && (meta.name !== names[i] || meta.auto !== true)) {
      cell.model.setMetadata(KEY, { ...meta, name: names[i], auto: true });
    }
  });
}

// SQL cells: their names, a class, the DataFrame's name by the prompt, SQL highlighting (the notebook may set the
// kernel's mime type back: done again on change)
// the buttons a card cell carries. A table: open the grid, or swap the cell for the pandas code that builds it.
// Edits recorded as steps: ✎ Edit adds a stage, ↶ Undo drops the last one, { } SQL shows what they compile to.
function tableBar(cell, panel) {
  const area = cell.node
    && (cell.node.querySelector('.jp-InputArea') || cell.node.querySelector('.jp-Cell-inputWrapper'));
  if (!area) {
    return;
  }
  let bar = cell.node.querySelector('.blendhouse-tablecard');
  const meta = metaOf(cell);
  const kind = isTable(meta) ? 'table' : isEdits(meta) ? EDITS : null;
  if (bar && bar.dataset.kind !== kind) {
    bar.remove();
    bar = null;
  }
  if (!kind) {
    return;
  }
  if (!bar) {
    bar = document.createElement('div');
    bar.className = 'blendhouse-tablecard' + (kind === EDITS ? ' is-edits' : '');
    bar.dataset.kind = kind;
    const label = (cls, text) => {
      const node = document.createElement('span');
      node.className = cls;
      node.textContent = text || '';
      return node;
    };
    const button = (text, title, onclick, cls) => {
      const b = document.createElement('button');
      b.className = 'blendhouse-tablebtn' + (cls ? ' ' + cls : '');
      b.textContent = text;
      b.title = title;
      b.onclick = onclick;
      return b;
    };
    const swap = mode => () => {
      setCell(cell, convert(cell.model.sharedModel.getSource(), metaOf(cell), mode));
      decorate(panel);
    };
    bar.append(label('blendhouse-tc-icon', kind === EDITS ? '✎' : '▦'), label('blendhouse-tc-name'),
      label('blendhouse-tc-size'));
    if (kind === EDITS) {
      bar.append(
        button('✎ Edit', 'Edit the result again — what you change is added as one more step', () => editEditsCell(cell)),
        button('↶ Undo', 'Drop the last step', () => undoEdits(panel, cell), 'blendhouse-tc-undo'),
        button('{ } SQL', 'Replace this cell with the DuckDB SQL the steps compile to', swap('duckdb')));
    } else {
      bar.append(button('✎ Edit', 'Edit this table in a grid', () => editTableCell(cell)),
        button('{ } Code', 'Replace this cell with the pandas code that builds the table', swap('python')));
    }
    area.appendChild(bar);
  }
  bar.querySelector('.blendhouse-tc-name').textContent = meta.name || (kind === EDITS ? 'edited' : 'table');
  const size = bar.querySelector('.blendhouse-tc-size');
  if (kind === EDITS) {
    const stages = meta.stages || [];
    size.textContent = '';
    const src = document.createElement('span');
    src.className = 'blendhouse-tc-src';
    src.textContent = meta.source || '?';
    size.append('← ', src, ' · ' + editsSummary(stages)
      + (stages.length > 1 ? ` · ${stages.length} edits` : ''));
    size.title = `Applied to ${meta.source} as it is whenever this cell runs: ${editsSummary(stages)}`;
    const undo = bar.querySelector('.blendhouse-tc-undo');
    undo.disabled = stages.length < 2;
    undo.title = stages.length < 2 ? 'Only one edit: delete the cell to drop it' : 'Drop the last edit';
  } else {
    const rows = (meta.rows || []).length;
    const cols = (meta.columns || []).length;
    size.textContent = `${rows} row${rows === 1 ? '' : 's'} × ${cols} column${cols === 1 ? '' : 's'}`;
  }
}

// ---- the DataFrame's name, on the cell: ↳ DataFrame [name] (auto) ----------------------------------------------
// It used to sit in the notebook's toolbar, far from the cell and showing only the active one. Now every SQL cell
// carries its own, between the SQL and its result: click it to name the DataFrame (Enter / leaving the field saves,
// Esc puts it back, empty = automatic again). A name another cell already leaves, a keyword, the notebook's own
// duck / spark / pd or a module the kernel holds is refused — with a free name offered; one a Python cell also sets,
// or a variable already in the kernel, is saved with a warning that says what it replaces.

function sizeName(input) {
  input.size = Math.max(4, (input.value || input.placeholder || '').length);  // monospace: one column a letter
}

// a cell's DataFrame renamed ('' → automatic again): the metadata only, the SQL untouched
function renameCell(panel, cell, value) {
  const source = cell.model.sharedModel.getSource();
  const meta = metaOf(cell);
  if (modeOf(source, meta) === 'python' || isCard(meta)) {
    return;
  }
  const sql = convert(source, meta, modeOf(source, meta)); // a %%sql line moves into the metadata
  sql.meta.name = value || null;
  sql.meta.auto = !value;
  setCell(cell, sql);
  decorate(panel);
}

function showNameNote(bar, result) {
  const msg = bar.querySelector('.blendhouse-dfmsg');
  const use = bar.querySelector('.blendhouse-dfuse');
  const level = result ? result.level : 'ok';
  bar.classList.toggle('is-error', level === 'error');
  bar.classList.toggle('is-warn', level === 'warn');
  msg.className = 'blendhouse-dfmsg ' + level;
  msg.textContent = result && result.message ? result.message : '';
  if (result && result.suggestion) {
    use.hidden = false;
    use.dataset.name = result.suggestion;
    use.textContent = 'use ';
    const code = document.createElement('code');
    code.textContent = result.suggestion;
    use.appendChild(code);
  } else {
    use.hidden = true;
  }
}

function buildDfBar(panel, cell) {
  const bar = document.createElement('div');
  bar.className = 'blendhouse-dfbar';
  const arrow = document.createElement('span');
  arrow.className = 'blendhouse-dfarrow';
  arrow.textContent = '↳';
  const label = document.createElement('span');
  label.className = 'blendhouse-dflabel';
  label.textContent = 'DataFrame';
  const input = document.createElement('input');
  input.type = 'text';
  input.className = 'blendhouse-dfname';
  input.spellcheck = false;
  input.placeholder = 'automatic';
  input.setAttribute('aria-label', 'Name of the DataFrame this SQL cell leaves');
  input.title = 'The DataFrame this cell leaves — use it by this name in the cells after it. Click to rename; '
    + 'Enter saves, Esc cancels, empty = named after its table again.';
  const auto = document.createElement('span');
  auto.className = 'blendhouse-dfauto';
  auto.textContent = 'auto';
  auto.title = 'Named after the table this SQL reads. Click the name to choose your own.';
  const msg = document.createElement('span');
  msg.className = 'blendhouse-dfmsg';
  const use = document.createElement('button');
  use.type = 'button';
  use.className = 'blendhouse-dfuse';
  use.hidden = true;
  use.title = 'A name nothing else uses';
  bar.append(arrow, label, input, auto, msg, use);

  // the notebook's own mousedown would take the focus back to the cell; focusin still bubbles, and JupyterLab
  // answers it by making this cell the active one in command mode without moving the focus
  bar.addEventListener('mousedown', event => event.stopPropagation());
  use.addEventListener('mousedown', event => event.preventDefault());  // keep the field's focus: no blur-commit first

  const own = () => nameOf(cell.model.sharedModel.getSource(), metaOf(cell)) || '';
  const check = () => nameCheck(panel, cell, input.value, own());
  const live = () => {
    sizeName(input);
    showNameNote(bar, check());
  };
  const note = (result, ms) => {
    bar.__note = result && { result, until: Date.now() + ms };
    showNameNote(bar, result);
    clearTimeout(bar.__noteTimer);
    if (result) {
      bar.__noteTimer = setTimeout(() => refreshBar(panel, cell), ms + 50);
    }
  };
  // save what's typed, or refuse it; true when the field may be left
  input.__commit = () => {
    const value = input.value.trim();
    if (value === input.__before) {
      note(null, 0);
      return true;  // nothing changed: an automatic name stays automatic
    }
    const result = check();
    if (result.level === 'error') {
      showNameNote(bar, result);
      bar.classList.remove('shake');
      void bar.offsetWidth;  // restart the animation
      bar.classList.add('shake');
      return false;
    }
    input.__before = value;
    renameCell(panel, cell, value);
    note(result.level === 'warn' ? result : null, 9000);
    return true;
  };
  input.__revert = () => {
    input.value = input.__before || '';
    note(null, 0);
    input.__leaving = true;
    input.blur();
  };
  input.__enter = () => {
    if (input.__commit()) {
      input.__leaving = true;
      input.blur();
    }
  };
  input.addEventListener('focus', () => {
    input.__before = input.value.trim();
    input.__leaving = false;
    input.select();
    live();
    kernelNames(panel).then(() => {
      if (document.activeElement === input) {
        live();  // now with the kernel's own variables
      }
    });
  });
  input.addEventListener('input', live);
  input.addEventListener('blur', () => {
    if (input.__leaving) {
      input.__leaving = false;
      refreshBar(panel, cell);
      return;
    }
    if (!input.__commit()) {
      // leaving with a refused name: the cell keeps the one it had, and says why
      const refused = check();
      input.value = input.__before || '';
      note({ ...refused, message: `kept “${own()}” — ${refused.message}` }, 7000);
    }
    refreshBar(panel, cell);
  });
  use.addEventListener('click', () => {
    input.value = use.dataset.name || '';
    input.__before = null;  // a pick always saves
    if (input.__commit()) {
      input.__leaving = true;
      input.blur();
    }
  });
  return bar;
}

// the strip as the cell stands now (a timer may fire after the cell stopped being SQL)
function refreshBar(panel, cell) {
  if (cell.isDisposed || !cell.model) {
    return;
  }
  const meta = metaOf(cell);
  dfBar(panel, cell, !isCard(meta) && modeOf(cell.model.sharedModel.getSource(), meta) !== 'python');
}

// the strip under an SQL cell (removed from any other cell); refreshed by decorate(), never while you type in it
function dfBar(panel, cell, sql) {
  if (!cell.node) {
    return;
  }
  const wrapper = cell.node.querySelector(':scope > .jp-Cell-inputWrapper')
    || cell.node.querySelector('.jp-Cell-inputWrapper');
  let bar = cell.node.querySelector(':scope > .blendhouse-dfbar');
  if (!sql || !wrapper) {
    if (bar) {
      bar.remove();
    }
    return;
  }
  if (!bar) {
    bar = buildDfBar(panel, cell);
  }
  if (bar.previousElementSibling !== wrapper) {
    wrapper.insertAdjacentElement('afterend', bar);  // between the SQL and its result
  }
  const input = bar.querySelector('.blendhouse-dfname');
  if (document.activeElement === input) {
    return;
  }
  const source = cell.model.sharedModel.getSource();
  const meta = metaOf(cell);
  input.value = nameOf(source, meta) || '';
  sizeName(input);
  bar.classList.toggle('is-auto', isAuto(meta));
  // a clash that stands (two cells leaving one name: the later run silently replaces the other) stays visible
  const clash = cellNames(panel.content, cell).find(other => other.name === input.value);
  if (clash) {
    const taken = new Set([...cellNames(panel.content, null).map(c => c.name),
      ...Object.keys(pythonCellNames(panel.content))]);
    showNameNote(bar, {
      level: 'error', suggestion: freeName(input.value, taken),
      message: `${clash.label} leaves a DataFrame with this name too — the one that runs last replaces the other`
    });
  } else if (bar.__note && Date.now() < bar.__note.until) {
    showNameNote(bar, bar.__note.result);
  } else {
    bar.__note = null;
    showNameNote(bar, null);
  }
}

function decorate(panel) {
  const notebook = panel.content;
  const python = notebook.codeMimetype || 'text/x-ipython';
  nameCells(notebook);
  notebook.widgets.forEach(cell => {
    if (cell.model.type !== 'code') {
      return;
    }
    const source = cell.model.sharedModel.getSource();
    const meta = metaOf(cell);
    const table = isCard(meta);
    const sql = !table && modeOf(source, meta) !== 'python';
    cell.toggleClass('blendhouse-sql', sql);
    cell.toggleClass('blendhouse-table', table);
    tableBar(cell, panel);
    dfBar(panel, cell, sql);
    const mime = sql ? 'text/x-sql' : python;
    if (cell.model.mimeType !== mime) {
      cell.model.mimeType = mime;
    }
  });
}

class LanguageSwitch extends Widget {
  constructor(panel) {
    const node = document.createElement('div');
    node.className = 'blendhouse-langswitch';
    const select = document.createElement('select');
    select.className = 'jp-Notebook-toolbarCellTypeDropdown';
    select.title = 'The active cell: code or SQL (an SQL cell keeps its result as a DataFrame)';
    select.setAttribute('aria-label', 'Cell language');
    modesFor(panel).forEach(([value, label, title]) => {
      const option = document.createElement('option');
      option.value = value;
      option.textContent = label;
      option.title = title;
      select.appendChild(option);
    });
    node.append(select);  // the DataFrame's name lives on each SQL cell (dfBar), not up here
    super({ node });
    this.select = select;
    this.panel = panel;
    this.addClass('jp-HTMLSelect');
    this.addClass('jp-DefaultStyle');
    select.addEventListener('change', () => this.apply(select.value));
    const notebook = panel.content;
    notebook.activeCellChanged.connect(this.refresh, this);
    let pending = null;
    notebook.modelContentChanged.connect(() => {
      clearTimeout(pending);
      pending = setTimeout(() => {
        this.refresh();
        decorate(panel);
      }, 150);
    });
    panel.context.ready.then(() => {
      migrateLegacy(panel);
      // the language this notebook's new cells start in: the last one picked, kept in the notebook's metadata
      const kept = panel.model && panel.model.getMetadata ? panel.model.getMetadata(KEY) : undefined;
      if (kept && ALL_MODES.includes(kept.cell_language)) {
        panel.__blendhouseMode = modeForPanel(panel, kept.cell_language);
      }
      panel.model.cells.changed.connect((_, change) => this.newCells(change));
      this.refresh();
      decorate(panel);
    });
    // the kernel decides which languages the switch offers; rebuild them (and the decoration) when it changes
    panel.sessionContext.kernelChanged.connect(() => setTimeout(() => {
      this.fillModes();
      this.refresh();
      decorate(panel);
    }, 500));
  }

  // (re)populate the dropdown from the kernel's language set
  fillModes() {
    const want = modesFor(this.panel);
    if (this.select.options.length === want.length
        && [...this.select.options].every((o, i) => o.value === want[i][0])) {
      return;  // already the right set
    }
    this.select.textContent = '';
    want.forEach(([value, label, title]) => {
      const option = document.createElement('option');
      option.value = value;
      option.textContent = label;
      option.title = title;
      this.select.appendChild(option);
    });
  }

  // a new, empty code cell starts in the language picked last (Shift+Enter at the end, b, the + button…)
  newCells(change) {
    const mode = this.panel.__blendhouseMode;
    // 'table' is not a language an empty cell can start in: a table cell needs rows, which ▦ New table gives it
    if (change.type !== 'add' || !mode || mode === 'python' || mode === 'table') {
      return;
    }
    const models = change.newValues || [];
    setTimeout(() => {  // after whatever added it has filled it (a clicked table, a paste): only empty ones
      let changed = false;
      models.forEach(model => {
        if (model.type !== 'code' || model.sharedModel.getSource().trim() || model.getMetadata(KEY) !== undefined) {
          return;
        }
        model.setMetadata(KEY, convert('', undefined, mode).meta);
        changed = true;
      });
      if (changed) {
        decorate(this.panel);
        this.refresh();
      }
    }, 0);
  }

  refresh() {
    this.fillModes();  // keep the dropdown's languages in step with the current kernel
    const cell = this.panel.content.activeCell;
    const code = cell && cell.model.type === 'code';
    const source = code ? cell.model.sharedModel.getSource() : '';
    const mode = code ? modeOf(source, metaOf(cell)) : 'python';
    this.select.disabled = !cell;
    if (mode === EDITS && ![...this.select.options].some(o => o.value === EDITS)) {
      // edits recorded as steps: not a language a cell is switched into, only out of (SQL shows what they compile to)
      const option = document.createElement('option');
      option.value = EDITS;
      option.textContent = '✎ Steps';
      option.title = 'grid edits recorded as steps over a DataFrame — switch to SQL or Python to see what they run';
      option.disabled = true;
      this.select.appendChild(option);
    }
    this.select.value = modeForPanel(this.panel, mode);  // show it in this kernel's own set
    this.select.classList.toggle('blendhouse-on', mode !== 'python');
  }

  apply(mode) {
    const notebook = this.panel.content;
    if (!notebook.activeCell) {
      return;
    }
    if (notebook.activeCell.model.type !== 'code') {
      NotebookActions.changeCellType(notebook, 'code');
    }
    const cell = notebook.activeCell;
    const source = cell.model.sharedModel.getSource();
    const meta = metaOf(cell);
    if (modeOf(source, meta) !== mode) {
      setCell(cell, convert(source, meta, mode));
    }
    this.panel.__blendhouseMode = mode;
    const kept = this.panel.model.getMetadata(KEY) || {};
    if (kept.cell_language !== mode) {
      this.panel.model.setMetadata(KEY, { ...kept, cell_language: mode });
    }
    decorate(this.panel);
    this.refresh();
    cell.editor && cell.editor.focus();
  }
}

function post(message) {
  if (window.parent && window.parent !== window) {
    window.parent.postMessage(message, window.location.origin);
  }
}

function current(tracker) {
  const panel = tracker.currentWidget;
  if (!panel) {
    return { type: 'blendhouse:current', path: null, kernel: null };
  }
  const session = panel.sessionContext;
  return { type: 'blendhouse:current', path: panel.context.path, kernel: session ? session.kernelDisplayName : null };
}

async function insert(app, tracker, code, sql) {
  const panel = tracker.currentWidget;
  if (!panel) {
    throw new Error('open a notebook first');
  }
  await panel.context.ready;
  app.shell.activateById(panel.id);
  const notebook = panel.content;
  // on the notebook's intro or its session-setup cells (magics, connect): go to the end instead, so the
  // reading cells come after the session is set up
  const setup = cell => {
    if (!cell || cell.model.type !== 'code') {
      return true;
    }
    const source = cell.model.sharedModel.getSource();
    return modeOf(source, metaOf(cell)) === 'python' && /^\s*%|connect\(/.test(source);
  };
  if (setup(notebook.activeCell) && notebook.widgets.length) {
    notebook.activeCellIndex = notebook.widgets.length - 1;
  }
  const active = notebook.activeCell;
  const empty = active && active.model.type === 'code' && active.model.sharedModel.getSource().trim() === '';
  // SQL after an SQL cell, or into an empty cell when the switch was last set to SQL; the page's SQL already
  // names the engine the table needs (Spark SQL for a Glue table, blendhouse for the rest)
  const wanted = active && !empty ? modeOf(active.model.sharedModel.getSource(), metaOf(active))
    : panel.__blendhouseMode || 'python';
  if (!empty) {
    NotebookActions.insertBelow(notebook);
    if (notebook.activeCell && notebook.activeCell.model.type !== 'code') {
      NotebookActions.changeCellType(notebook, 'code');
    }
  }
  const cell = notebook.activeCell;
  // the page's SQL starts with %%sql [name] [--blendhouse]: that line becomes the cell's metadata
  let result = { source: code, meta: null };
  if (sql && wanted !== 'python') {
    // the local DuckDB kernel has one SQL engine (duck.sql); on Glue keep the engine the page's SQL named
    result = convert(sql, undefined, isLocalDuck(panel) ? 'duckdb' : undefined);
    result.meta.auto = true; // named after its table, like a typed one
  } else if (sql && isLocalDuck(panel)) {
    // local kernel, Python mode: the page's `code` is the Spark form (reader.sql) — build the duck.sql(...).df()
    // one from the SQL instead (force the duckdb engine, then to Python), so pandas cells read through duck
    const asSql = convert(sql, undefined, 'duckdb');
    result = convert(asSql.source, asSql.meta, 'python');
  }
  setCell(cell, result);
  decorate(panel);
  notebook.mode = 'command';
  if (cell.node && cell.node.scrollIntoView) {
    cell.node.scrollIntoView({ block: 'nearest' });
  }
  return { path: panel.context.path, index: notebook.activeCellIndex };
}

// ---- the editable grid: edit a result's shown rows into a new DataFrame, or build a new table from scratch —
// both insert a `name = pd.DataFrame(...)` cell for the user to run. The output's ✎ Edit calls the global
// window.__blendhouseEditGrid (set in activate); the Tables panel's ＋ New table calls openGridEditor directly.
// Plain JS, no dependency, like the chart builder. Only the shown rows (≤ the output's limit) travel here.


// The chart's "📌 Add to notebook" button persists the exact chart the user built as a snapshot — a markdown
// cell holding the image as a data URL (`![chart](data:image/png…)` from Chart.js, or the inline SVG of the
// fallback). No code, no libraries, no matplotlib: it matches the preview exactly and survives reopening.
function insertChartImage(dataUrl) {
  const panel = gTracker && gTracker.currentWidget;
  if (!panel || !dataUrl) {
    return false;
  }
  if (gApp) {
    gApp.shell.activateById(panel.id);
  }
  const notebook = panel.content;
  NotebookActions.insertBelow(notebook);
  NotebookActions.changeCellType(notebook, 'markdown');
  const cell = notebook.activeCell;
  cell.model.sharedModel.setSource('![chart](' + dataUrl + ')');
  try { cell.rendered = true; } catch (e) { /* if it can't auto-render, the user presses Shift+Enter */ }
  notebook.mode = 'command';
  if (cell.node && cell.node.scrollIntoView) {
    cell.node.scrollIntoView({ block: 'nearest' });
  }
  return true;
}

// ---- the notebook as a presentation --------------------------------------------------------------------------
// Walk the open notebook in order and collect what it has *rendered*: every result table (our outputs embed
// their rows as a JSON block) and every chart (a pinned chart's markdown image, a matplotlib image/png or
// image/svg+xml output). The page turns them into slides — one each, with a description above and below — via
// POST /api/notebook/present (blendhouse/notebook/present.py). Nothing is read from a kernel: only what is on
// screen, so the deck matches the notebook as it stands.

// a markdown cell that is nothing but an embedded image = a chart pinned with 📌
const MD_IMAGE = /^\s*!\[[^\]]*\]\(\s*(data:image\/[A-Za-z0-9.+-]+;base64,[A-Za-z0-9+/=\s]+?)\s*\)\s*$/;

function rowsOfOutput(html) {
  try {
    const doc = new DOMParser().parseFromString(String(html || ''), 'text/html');
    const node = doc.querySelector('script.blendhouse-rows');
    if (!node) {
      return null;
    }
    const data = JSON.parse(node.textContent || '');
    return data && Array.isArray(data.columns) && Array.isArray(data.rows) && data.rows.length ? data : null;
  } catch (e) {
    return null;
  }
}

function collectSlides() {
  const panel = gTracker && gTracker.currentWidget;
  const items = [];
  if (!panel || !panel.content) {
    return items;
  }
  let charts = 0;
  const chart = src => {
    charts += 1;
    items.push({ kind: 'image', title: 'Chart ' + charts, src });
  };
  panel.content.widgets.forEach(cell => {
    const model = cell.model;
    if (!model) {
      return;
    }
    if (model.type === 'markdown') {
      const found = MD_IMAGE.exec((model.sharedModel && model.sharedModel.getSource()) || '');
      if (found) {
        chart(found[1].replace(/\s+/g, ''));
      }
      return;
    }
    if (model.type !== 'code') {
      return;
    }
    const meta = model.getMetadata ? model.getMetadata(KEY) : undefined;
    const outputs = model.outputs;
    for (let i = 0; outputs && i < outputs.length; i++) {
      const out = outputs.get(i);
      const data = (out && out.data) || {};
      const dd = (out && out.metadata && out.metadata[KEY]) || null;
      const table = rowsOfOutput(data['text/html']);
      if (table) {
        items.push({
          kind: 'table',
          title: (dd && dd.name) || (meta && meta.name) || table.name || 'Table',
          columns: table.columns, rows: table.rows, more: !!table.more
        });
      } else if (typeof data['image/png'] === 'string' && data['image/png']) {
        chart('data:image/png;base64,' + data['image/png'].replace(/\s+/g, ''));
      } else if (typeof data['image/svg+xml'] === 'string' && data['image/svg+xml']) {
        try {
          chart('data:image/svg+xml;base64,' + btoa(unescape(encodeURIComponent(data['image/svg+xml']))));
        } catch (e) { /* an SVG we can't encode is simply left out */ }
      }
    }
  });
  return items;
}

// standalone (/notebook/lab in its own window, no blendhouse page to ask): build the deck ourselves
async function openPresentation(body) {
  const res = await fetch('/api/notebook/present', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body)
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(data.detail || res.statusText || 'the presentation could not be built');
  }
  const win = window.open('', '_blank');
  if (!win) {
    throw new Error('the browser blocked the new window');
  }
  win.document.open();
  win.document.write(data.html);
  win.document.close();
}

// a ▣ Present button in every notebook's toolbar
class PresentButton extends Widget {
  constructor(panel) {
    super();
    this.panel = panel;
    this.node.style.display = 'flex';
    this.node.style.alignItems = 'center';
    const button = document.createElement('button');
    button.className = 'jp-ToolbarButtonComponent jp-Button';
    button.style.cssText = 'font-size:12px;cursor:pointer';
    button.textContent = '▣ Present';
    button.title = "Turn this notebook's tables and charts into a presentation";
    button.onclick = () => this.run(button);
    this.button = button;
    this.node.appendChild(button);
  }

  say(text, hold) {
    const button = this.button;
    button.textContent = text;
    window.setTimeout(() => { button.textContent = '▣ Present'; }, hold || 2400);
  }

  run() {
    const items = collectSlides();
    if (!items.length) {
      this.say('Nothing rendered yet', 3000);
      return;
    }
    const path = (this.panel.context && this.panel.context.path) || '';
    const title = (path.split('/').pop() || '').replace(/\.ipynb$/, '') || 'Presentation';
    const body = { items, title, notebook: path };
    if (EMBEDDED) {
      post({ type: 'blendhouse:present', ...body });
      this.say('▣ Opening…');
      return;
    }
    this.button.textContent = '▣ Building…';
    openPresentation(body).then(() => this.say('▣ Present', 1), err => {
      this.say('✕ ' + String(err.message || err).slice(0, 40), 5000);
    });
  }
}

// insert a plain Python code cell below the active one
// a table cell: the rows go into the cell's metadata, the source is the one short line (see toggle.js)
function insertTableCell(name, columns, rows) {
  return insertCardCell(tableCell(name, columns, rows));
}

// a card cell (a table, or edits as steps) below `after` (else the active cell), shown at once
function insertCardCell(content, after) {
  const panel = gTracker && gTracker.currentWidget;
  if (!panel) {
    return false;
  }
  if (gApp) {
    gApp.shell.activateById(panel.id);
  }
  const notebook = panel.content;
  const at = after ? notebook.widgets.indexOf(after) : -1;
  if (at >= 0) {
    notebook.activeCellIndex = at;
  }
  NotebookActions.insertBelow(notebook);
  if (notebook.activeCell && notebook.activeCell.model.type !== 'code') {
    NotebookActions.changeCellType(notebook, 'code');
  }
  const cell = notebook.activeCell;
  setCell(cell, content);
  decorate(panel);
  runTableCell(panel, cell);
  notebook.mode = 'command';
  if (cell.node && cell.node.scrollIntoView) {
    cell.node.scrollIntoView({ block: 'nearest' });
  }
  return true;
}

// a table cell builds its frame from its own metadata, so running it has no side effect beyond the output
// the user just asked to see — the grid's Save and ＋ New table both run it instead of leaving it unrun
function runTableCell(panel, cell) {
  try {
    const notebook = panel.content;
    const at = notebook.widgets.indexOf(cell);
    if (at >= 0) {
      notebook.activeCellIndex = at;
      NotebookActions.run(notebook, panel.sessionContext);
    }
  } catch (e) { /* no kernel yet: the cell is there for the user to run */ }
}

// the ✎ button on a table cell: the grid opens on its rows and saves back into that same cell
function editTableCell(cell) {
  const meta = metaOf(cell) || {};
  openGridEditor({
    title: 'Edit table', columns: meta.columns || [], rows: meta.rows || [],
    suggestName: meta.name || 'df', cell
  });
}

// the rows a code cell's output shows (our result HTML), or null
function outputOf(cell) {
  const outputs = cell && cell.model && cell.model.outputs;
  for (let i = 0; outputs && i < outputs.length; i++) {
    const out = outputs.get(i);
    const html = out && out.data && out.data['text/html'];
    const data = html ? rowsOfOutput(Array.isArray(html) ? html.join('') : html) : null;
    if (data) {
      return data;
    }
  }
  return null;
}

// ✎ Edit on an edits cell: the grid opens on what the cell shows now, and saves one more stage into it
function editEditsCell(cell) {
  const meta = metaOf(cell) || {};
  const data = outputOf(cell);
  if (!data) {
    const panel = gTracker && gTracker.currentWidget;
    if (panel) {
      runTableCell(panel, cell);  // nothing shown yet: run it, the ✎ Edit on its result takes it from there
    }
    return;
  }
  openGridEditor({
    title: 'Edit — ' + (meta.name || 'result'), columns: data.columns.map(c => c[0]),
    types: data.columns.map(c => c[1]), rows: data.rows, more: !!data.more,
    suggestName: meta.name || 'edited', source: meta.source, editsCell: cell, cell
  });
}

function undoEdits(panel, cell) {
  const meta = metaOf(cell) || {};
  const stages = meta.stages || [];
  if (stages.length < 2) {
    return;
  }
  setCell(cell, editsCell(meta.name, meta.source, stages.slice(0, -1)));
  decorate(panel);
  runTableCell(panel, cell);
}

function insertCodeCell(code) {
  const panel = gTracker && gTracker.currentWidget;
  if (!panel) {
    return false;
  }
  if (gApp) {
    gApp.shell.activateById(panel.id);
  }
  const notebook = panel.content;
  NotebookActions.insertBelow(notebook);
  if (notebook.activeCell && notebook.activeCell.model.type !== 'code') {
    NotebookActions.changeCellType(notebook, 'code');
  }
  const cell = notebook.activeCell;
  if (cell.model.getMetadata(KEY) !== undefined) {
    cell.model.deleteMetadata(KEY);  // a plain Python cell, never SQL
  }
  cell.model.sharedModel.setSource(code);  // synchronous, so newCells() sees it filled and skips it
  decorate(panel);
  notebook.mode = 'command';
  if (cell.node && cell.node.scrollIntoView) {
    cell.node.scrollIntoView({ block: 'nearest' });
  }
  return true;
}

function gridButton(label) {
  const b = document.createElement('button');
  b.type = 'button';
  b.textContent = label;
  b.style.cssText = 'font:inherit;font-size:11px;padding:3px 9px;cursor:pointer;border:1px solid var(--jp-border-color2);'
    + 'border-radius:4px;background:var(--jp-layout-color1);color:var(--jp-ui-font-color1)';
  return b;
}

// a modal shell for the extension's own dialogs (the output has its own in _VIEWER_JS)
function appModal(titleText) {
  const ov = document.createElement('div');
  ov.style.cssText = 'position:fixed;inset:0;z-index:100000;background:rgba(0,0,0,.45);display:flex;'
    + 'align-items:center;justify-content:center;padding:24px';
  const md = document.createElement('div');
  md.style.cssText = 'background:var(--jp-layout-color1);color:var(--jp-ui-font-color1);border-radius:8px;'
    + 'max-width:95vw;max-height:90vh;min-width:360px;display:flex;flex-direction:column;box-shadow:0 10px 40px rgba(0,0,0,.4)';
  const head = document.createElement('div');
  head.style.cssText = 'display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:10px 12px;'
    + 'border-bottom:1px solid var(--jp-border-color2)';
  const title = document.createElement('strong');
  title.style.cssText = 'font-size:13px;margin-right:auto';
  title.textContent = titleText;
  head.appendChild(title);
  const body = document.createElement('div');
  body.style.cssText = 'overflow:auto;padding:12px';
  md.append(head, body);
  ov.appendChild(md);
  // Focus trap. JupyterLab reclaims the keyboard when its notebook panel is activated (onActivateRequest →
  // _ensureFocus → the active cell's node), which lands focus outside a modal of ours seconds after it opened —
  // the grid's arrows then drove the notebook instead of the grid. A modal keeps its focus, with a guard so this
  // never ping-pongs with another focus manager.
  let last = null;
  let bounces = 0;
  let bounceAt = 0;
  function trap(e) {
    if (!ov.isConnected || ov.contains(e.target)) {
      return;
    }
    const now = Date.now();
    if (now - bounceAt > 1000) {
      bounces = 0;  // a one-off steal, not a fight
    }
    bounceAt = now;
    bounces += 1;
    if (bounces > 10) {
      return;
    }
    const back = last && ov.contains(last) ? last : (md.querySelector('input, button, select, textarea') || md);
    if (back && back.focus) {
      back.focus();
    }
  }
  ov.addEventListener('focusin', e => { last = e.target; });
  document.addEventListener('focusin', trap, true);
  const cleanups = [];
  function close() {
    document.removeEventListener('focusin', trap, true);
    document.removeEventListener('keydown', onkey);
    cleanups.forEach(f => f());
    ov.remove();
  }
  function onkey(e) {
    if (e.key === 'Escape') {
      close();
    }
  }
  const closeBtn = gridButton('✕ Close');
  closeBtn.onclick = close;
  ov.addEventListener('click', e => {
    if (e.target === ov) {
      close();
    }
  });
  document.addEventListener('keydown', onkey);
  return {
    overlay: ov, head, title, body, close, closeBtn,
    onClose: f => cleanups.push(f),  // runs whichever way the modal is closed
    open: () => document.body.appendChild(ov)
  };
}

// the editable grid. columns: string[], rows: any[][]. "Use as DataFrame" inserts a pd.DataFrame cell.
function openGridEditor(opts) {
  const columns = opts.columns && opts.columns.length ? opts.columns.map(String) : ['col1', 'col2'];
  const rows = opts.rows && opts.rows.length
    ? opts.rows.map(r => columns.map((_, ci) => (r[ci] == null ? '' : r[ci])))
    : [columns.map(() => ''), columns.map(() => ''), columns.map(() => '')];
  // Steps (opts.source: the DataFrame the rows came from, by name): what changes between the rows the grid opens
  // with and the rows it saves becomes operations over that DataFrame (toggle.js editsDiff), not a copy of the rows —
  // so they apply again to whatever it holds when the cell runs. colFrom / rowFrom follow each column and row back to
  // the one it started as (null = added here).
  const steps = !!opts.source;
  const original = steps ? {
    columns: columns.slice(), types: columns.map((_, i) => (opts.types || [])[i] || ''),
    rows: (opts.rows || []).map(r => columns.map((_, ci) => (r[ci] === undefined ? null : r[ci])))
  } : null;
  const colFrom = columns.map((_, i) => i);
  const rowFrom = rows.map((_, i) => (opts.rows && opts.rows.length ? i : null));
  const m = appModal(opts.title || 'Table editor');
  const name = document.createElement('input');
  name.type = 'text';
  name.value = /^[A-Za-z_]\w*$/.test(opts.suggestName || '') ? opts.suggestName : 'df';
  name.style.cssText = 'font:inherit;font-size:12px;padding:3px 6px;border:1px solid var(--jp-border-color2);'
    + 'border-radius:4px;background:var(--jp-layout-color0);color:var(--jp-ui-font-color1);width:160px';
  const nameLab = document.createElement('label');
  nameLab.style.cssText = 'font-size:11px;color:var(--jp-ui-font-color2);display:flex;gap:4px;align-items:center;margin-right:auto';
  nameLab.append(document.createTextNode('DataFrame'), name);
  const addRow = gridButton('＋ Row');
  const addCol = gridButton('＋ Column');
  const use = gridButton(opts.cell ? 'Save' : 'Use as DataFrame');
  use.style.borderColor = use.style.color = 'var(--jp-brand-color1)';
  m.head.append(nameLab, addRow, addCol, use, m.closeBtn);
  const wrap = document.createElement('div');
  wrap.style.cssText = 'overflow:auto;max-height:64vh';
  const table = document.createElement('table');
  table.className = 'blendhouse-grid';
  table.style.cssText = 'border-collapse:collapse;font-size:12px';
  wrap.appendChild(table);
  const note = document.createElement('div');
  note.style.cssText = 'font-size:11px;color:var(--jp-ui-font-color2);margin-top:8px';
  note.textContent = 'Edit cells, rename headers, add/remove rows and columns. ↑ ↓ ← → Tab and Enter move between '
    + 'cells, Enter on the last row adds one, Ctrl/\u2318+Enter saves. A column whose values are all numbers becomes '
    + 'numeric; empty cells become None.';
  // the name is checked like an SQL cell's (nameCheck): another cell's DataFrame, a keyword, the notebook's own
  // duck / spark / pd… are refused with a free name offered; a Python cell's or the kernel's variable is a warning
  const nameNote = document.createElement('div');
  nameNote.className = 'blendhouse-gridname';
  let asSteps = null;
  let keySel = null;
  const mode = document.createElement('div');
  if (steps) {
    mode.className = 'blendhouse-gridmode';
    const radio = (checked, text, title) => {
      const lab = document.createElement('label');
      lab.title = title;
      const input = document.createElement('input');
      input.type = 'radio';
      input.name = 'blendhouse-gridmode';
      input.checked = checked;
      lab.append(input, ...text);
      mode.appendChild(lab);
      return input;
    };
    const src = document.createElement('code');
    src.textContent = opts.source;
    if (opts.editsCell) {
      mode.append('Saved as one more step over ', src, ' — applied again whenever it changes');
    } else {
      asSteps = radio(true, ['Steps over ', src, ' — applied again whenever it changes'],
        'What you change is kept as operations (rows deleted, cells changed, columns renamed…) in DuckDB SQL over '
        + opts.source + ', not as a copy of these rows');
      radio(false, ['A fixed table of these rows'], 'A copy of the rows as they are now (a table cell)');
    }
    // how a step finds its row again: a column whose shown values are all different, or the whole row
    const keys = keyCandidates(original.columns, original.rows);
    const find = document.createElement('label');
    find.title = 'How a changed or deleted row is found again when the steps run. A column must hold different '
      + 'values in every row' + (opts.more ? ' (checked on the rows shown here only — the DataFrame has more)' : '')
      + '; the whole row is the safest.';
    keySel = document.createElement('select');
    [...keys.map(k => [k, k]), ['', 'the whole row']].forEach(([value, text]) => {
      const o = document.createElement('option');
      o.value = value;
      o.textContent = text;
      keySel.appendChild(o);
    });
    // a key keeps finding its row after the source changed other values in it (the whole row wouldn't): an id-like
    // column first, then one holding text (a number unique by chance is a poor key), then any
    const textual = k => original.rows.every(r => isNaN(Number(r[original.columns.indexOf(k)])));
    keySel.value = keys.find(k => /(^|_)id$/i.test(k)) || keys.find(textual) || keys[0] || '';
    find.append('Find rows by ', keySel);
    mode.appendChild(find);
    note.textContent = 'Edit cells, rename headers, add/remove rows and columns. ↑ ↓ ← → Tab and Enter move between '
      + 'cells, Ctrl/\u2318+Enter saves. Rows not shown here are kept as they are'
      + (opts.more ? ' (the DataFrame has more than these)' : '') + '; empty cells become NULL.';
  }
  m.body.append(nameNote, ...(steps ? [mode] : []), wrap, note);
  const gridPanel = gTracker && gTracker.currentWidget;
  const ownName = opts.cell ? ((metaOf(opts.cell) || {}).name || null) : null;
  function gridName() {
    let result = gridPanel ? nameCheck(gridPanel, opts.cell || null, name.value, ownName)
      : checkName(name.value, { own: ownName });
    if (result.level === 'auto') {
      result = { level: 'error', message: 'give the DataFrame a name', suggestion: null };
    }
    name.style.borderColor = result.level === 'error' ? 'var(--jp-error-color1)'
      : result.level === 'warn' ? 'var(--jp-warn-color1)' : 'var(--jp-border-color2)';
    use.disabled = result.level === 'error';
    use.style.opacity = use.disabled ? '.5' : '';
    use.style.cursor = use.disabled ? 'not-allowed' : 'pointer';
    nameNote.textContent = '';
    if (result.message) {
      const text = document.createElement('span');
      text.className = 'blendhouse-dfmsg ' + result.level;
      text.textContent = result.message;
      nameNote.appendChild(text);
    }
    if (result.suggestion) {
      const pick = document.createElement('button');
      pick.type = 'button';
      pick.className = 'blendhouse-dfuse';
      pick.textContent = 'use ';
      const code = document.createElement('code');
      code.textContent = result.suggestion;
      pick.appendChild(code);
      pick.onclick = () => {
        name.value = result.suggestion;
        gridName();
        name.focus();
      };
      nameNote.appendChild(pick);
    }
    return result;
  }
  const first = gridName();
  if (first.level === 'error' && first.suggestion && !opts.cell) {
    name.value = first.suggestion;  // a new table starts on a free name, never on one that's taken
    gridName();
  }
  name.addEventListener('input', gridName);
  if (gridPanel) {
    kernelNames(gridPanel).then(gridName);  // now with the kernel's own variables too
  }
  const cellStyle = 'border:1px solid var(--jp-border-color2);padding:0';
  const inp = 'width:140px;border:0;background:transparent;color:inherit;font:inherit;font-size:12px;padding:3px 6px;box-sizing:border-box';
  function render() {
    let html = '<thead><tr><th style="' + cellStyle + ';background:var(--jp-layout-color2)"></th>';
    columns.forEach((c, ci) => {
      html += '<th style="' + cellStyle + ';background:var(--jp-layout-color2)"><div style="display:flex;align-items:center">'
        + '<input data-col="' + ci + '" value="' + escAttr(c) + '" style="' + inp + ';font-weight:600" />'
        + '<button data-delcol="' + ci + '" title="Remove column" style="border:0;background:transparent;cursor:pointer;'
        + 'color:var(--jp-ui-font-color3);padding:0 6px">✕</button></div></th>';
    });
    html += '</tr></thead><tbody>';
    rows.forEach((r, ri) => {
      html += '<tr><td style="' + cellStyle + ';background:var(--jp-layout-color2);text-align:center;padding:0 6px">'
        + '<button data-delrow="' + ri + '" title="Remove row" style="border:0;background:transparent;cursor:pointer;'
        + 'color:var(--jp-ui-font-color3)">✕</button></td>';
      columns.forEach((_, ci) => {
        html += '<td style="' + cellStyle + '"><input data-r="' + ri + '" data-c="' + ci + '" value="'
          + escAttr(r[ci] == null ? '' : r[ci]) + '" style="' + inp + '" /></td>';
      });
      html += '</tr>';
    });
    table.innerHTML = html + '</tbody>';
  }
  render();
  table.addEventListener('input', e => {
    const t = e.target;
    if (t.hasAttribute('data-r')) {
      rows[+t.getAttribute('data-r')][+t.getAttribute('data-c')] = t.value;
    } else if (t.hasAttribute('data-col')) {
      columns[+t.getAttribute('data-col')] = t.value;
    }
  });
  // Keyboard navigation — a grid you fill in without reaching for the mouse. An <input> does nothing with ↓ or
  // Enter by itself, so every move is wired here; row -1 is the header row, so ↑ from the first row renames a column.
  function fieldAt(ri, ci) {
    return table.querySelector(ri < 0
      ? 'input[data-col="' + ci + '"]'
      : 'input[data-r="' + ri + '"][data-c="' + ci + '"]');
  }
  function focusAt(ri, ci) {
    const el = ci < 0 || ci > columns.length - 1 ? null : fieldAt(ri, ci);
    if (!el) {
      return false;
    }
    el.focus();
    el.select();  // like a spreadsheet: landing on a cell, typing replaces it
    return true;
  }
  function grow(ci) {  // Enter or Tab past the last row adds one and goes on typing in it
    rows.push(columns.map(() => ''));
    rowFrom.push(null);
    render();
    focusAt(rows.length - 1, ci);
  }
  function onKey(e) {
    const t = e.target;
    if (!t || !table.contains(t)) {
      if (t === name && e.key === 'Enter') {  // the DataFrame name: Enter drops into the grid, Ctrl+Enter saves
        e.preventDefault();
        e.stopPropagation();
        if (e.ctrlKey || e.metaKey) {
          use.click();
        } else {
          focusAt(0, 0);
        }
      }
      return;
    }
    const head = t.hasAttribute && t.hasAttribute('data-col');
    const cell = t.hasAttribute && t.hasAttribute('data-r');
    if (!head && !cell) {
      return;
    }
    const ri = cell ? +t.getAttribute('data-r') : -1;
    const ci = cell ? +t.getAttribute('data-c') : +t.getAttribute('data-col');
    const last = rows.length - 1;
    const caret = t.selectionStart === t.selectionEnd;  // ← → only leave the cell from its edge, never mid-word
    let done = true;
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
      use.click();
    } else if (e.key === 'Enter') {
      if (e.shiftKey) {
        done = focusAt(ri - 1, ci);
      } else if (ri >= last) {
        grow(ci);
      } else {
        done = focusAt(ri + 1, ci);
      }
    } else if (e.key === 'ArrowDown') {
      done = ri < last && focusAt(ri + 1, ci);
    } else if (e.key === 'ArrowUp') {
      done = ri > -1 && focusAt(ri - 1, ci);
    } else if (e.key === 'ArrowLeft') {
      done = caret && t.selectionStart === 0 && focusAt(ri, ci - 1);
    } else if (e.key === 'ArrowRight') {
      done = caret && t.selectionStart === t.value.length && focusAt(ri, ci + 1);
    } else if (e.key === 'Tab') {
      const step = e.shiftKey ? -1 : 1;
      let r = ri;
      let c = ci + step;
      if (c < 0) {
        r = ri - 1;
        c = columns.length - 1;
      } else if (c > columns.length - 1) {
        r = ri + 1;
        c = 0;
      }
      if (r > last) {
        grow(0);
      } else {
        done = focusAt(r, c);  // off the top: the browser's own order takes over
      }
    } else {
      done = false;
    }
    if (done) {
      e.preventDefault();
      e.stopPropagation();
    }
  }
  window.addEventListener('keydown', onKey, true);
  m.onClose(() => window.removeEventListener('keydown', onKey, true));
  table.addEventListener('click', e => {
    const dc = e.target.closest('[data-delcol]');
    const dr = e.target.closest('[data-delrow]');
    if (dc && columns.length > 1) {
      const ci = +dc.getAttribute('data-delcol');
      columns.splice(ci, 1);
      colFrom.splice(ci, 1);
      rows.forEach(r => r.splice(ci, 1));
      render();
    } else if (dr) {
      rows.splice(+dr.getAttribute('data-delrow'), 1);
      rowFrom.splice(+dr.getAttribute('data-delrow'), 1);
      render();
    }
  });
  addRow.onclick = () => grow(0);
  addCol.onclick = () => {
    columns.push('col' + (columns.length + 1));
    colFrom.push(null);
    rows.forEach(r => r.push(''));
    render();
    focusAt(-1, columns.length - 1);  // the new column's name is what you type next
  };
  use.onclick = () => {
    if (gridName().level === 'error') {
      name.focus();
      return;  // the note says why, and offers a free name
    }
    const cols = columns.map((c, i) => String(c).trim() || ('col' + (i + 1)));
    const nm = String(name.value).trim();
    if (steps && (opts.editsCell || asSteps.checked)) {
      const stage = editsDiff(original, { columns: cols, colFrom, rows, rowFrom }, keySel.value || null);
      if (!stage.ops.length) {
        note.textContent = 'Nothing changed yet — edit a cell, a header, a row or a column first.';
        note.style.color = 'var(--jp-warn-color1)';
        return;
      }
      const panel = gTracker && gTracker.currentWidget;
      if (opts.editsCell) {  // one more stage on the same cell
        const meta = metaOf(opts.editsCell) || {};
        setCell(opts.editsCell, editsCell(nm, meta.source || opts.source, [...(meta.stages || []), stage]));
        if (panel) {
          decorate(panel);
          runTableCell(panel, opts.editsCell);
        }
        m.close();
      } else if (insertCardCell(editsCell(nm, opts.source, [stage]), opts.after)) {
        m.close();
      }
      return;
    }
    if (opts.cell) {  // editing a table cell: the same cell takes the new rows, nothing is inserted
      setCell(opts.cell, tableCell(nm, cols, rows));
      const panel = gTracker && gTracker.currentWidget;
      if (panel) {
        decorate(panel);
        runTableCell(panel, opts.cell);  // the edited table shows its new rows at once
      }
      m.close();
      return;
    }
    if (insertTableCell(nm, cols, rows)) {
      m.close();
    }
  };
  m.open();
  name.focus();
}

const plugin = {
  id: 'blendhouse-notebook:bridge',
  description: 'Adds the cells the blendhouse page sends to the open notebook.',
  autoStart: true,
  requires: [INotebookTracker, IEditorExtensionRegistry],
  activate: (app, tracker, extensions) => {
    // the blendhouse catalog, as a panel in JupyterLab's own left sidebar (not a second list beside the IDE)
    const tablesPanel = new TablesPanel();
    app.shell.add(tablesPanel, 'left', { rank: 1000 });
    // inline autocomplete in SQL cells: a CodeMirror source fed by the notebook's DataFrames + the catalog
    gApp = app;
    gTracker = tracker;
    gPanel = tablesPanel;
    // the output's ✎ Edit button (in _VIEWER_JS, sandboxed from this module) reaches the editable grid through
    // this global — the extension runs in the JupyterLab page, so it can read the kernel's rows and insert a cell
    window.__blendhouseChartAll = (node, spec) => chartEveryRow(node, spec);
    // the result viewer's cell view: past the 2000 characters an output embeds, the whole value is the kernel's
    window.__blendhouseCell = async (node, spec) => {
      const panel = node ? tracker.find(w => w.node.contains(node)) : null;
      if (!panel || !isLocalDuck(panel)) {
        return { error: 'the whole value is in the kernel, which this notebook can’t ask (not the local kernel)' };
      }
      const answer = await askKernel(panel, "__import__('blendhouse.notebook.charting', fromlist=['cell']).cell('"
        + utf8ToBase64(JSON.stringify(spec)) + "', globals())", 30000);
      return answer || { error: 'the kernel didn’t answer (busy running a cell?)' };
    };
    // ▾ Hide on a result: kept on its cell (VIEW_KEY), so it stays folded when the cell runs again or reopens
    window.__blendhouseHidden = (node, hidden) => {
      const panel = node ? tracker.find(w => w.node.contains(node)) : null;
      const cell = panel ? panel.content.widgets.find(c => c.node.contains(node)) : null;
      if (!cell) {
        return false;
      }
      const view = cell.model.getMetadata(VIEW_KEY) || {};
      if (hidden === undefined) {
        return !!view.hidden;
      }
      const next = { ...view };
      if (hidden) {
        next.hidden = true;
      } else {
        delete next.hidden;
      }
      if (Object.keys(next).length) {
        cell.model.setMetadata(VIEW_KEY, next);
      } else if (cell.model.getMetadata(VIEW_KEY) !== undefined) {
        cell.model.deleteMetadata(VIEW_KEY);
      }
      return !!hidden;
    };
    window.__blendhouseEditGrid = async payload => {
      const p = payload || {};
      const node = p.node || null;
      const panel = node ? tracker.find(w => w.node.contains(node)) : null;
      const cell = panel ? panel.content.widgets.find(c => c.node.contains(node)) : null;
      const meta = cell ? metaOf(cell) : null;
      if (cell && isTable(meta)) {
        editTableCell(cell);  // a table's own rows: edited in place
        return;
      }
      if (cell && isEdits(meta)) {
        editEditsCell(cell);  // one more step on the same cell
        return;
      }
      // Steps need the DataFrame by name, in the local kernel: the variable that holds the very frame this output
      // showed (asked by its token), else the SQL cell's name. Without one (a temporary like df.head(), a Glue
      // session) the grid makes a fixed table, as before.
      let source = null;
      if (panel && isLocalDuck(panel)) {
        if (p.frame) {
          const found = await askKernel(panel, "__import__('blendhouse.notebook.charting', fromlist=['name_of'])"
            + ".name_of('" + utf8ToBase64(String(p.frame)) + "', globals())");
          source = found && found.name ? found.name : null;
        }
        if (!source && !p.plain && NAME.test(p.name || '')) {
          source = p.name;
        }
      }
      const base = /^[A-Za-z_]\w*$/.test(source || p.name || '') ? (source || p.name) : 'df';
      openGridEditor({
        title: 'Edit — ' + (source || p.name || 'result'),
        columns: Array.isArray(p.columns) ? p.columns : [],
        types: Array.isArray(p.types) ? p.types : [],
        rows: Array.isArray(p.rows) ? p.rows : [],
        more: !!p.more, source, after: cell,
        suggestName: base + '_edited'
      });
    };
    // Chart.js, bundled: expose it so the output's ▦ Chart builder (in _VIEWER_JS) draws with it instead of the
    // inline-SVG fallback — many more chart types, real tooltips and legends. And the chart's "📌 Add to notebook"
    // button reaches insertChartImage() through __blendhouseChartImage, saving the chart as a markdown image cell.
    try {
      Chart.register(...registerables);
      window.__blendhouseChart = Chart;
    } catch (e) { /* the SVG fallback stays */ }
    window.__blendhouseChartImage = dataUrl => insertChartImage(dataUrl);
    extensions.addExtension({
      name: 'blendhouse:sql-autocomplete',
      factory: options => EditorExtensionRegistry.createImmutableExtension([
        autocompletion({ activateOnTyping: true, override: [sqlCompletionSource(options.model)] }),
        dataframeHover(options.model),  // point at a DataFrame's name: its columns, first rows and size
        // keep ↑/↓ on the open dropdown — at the highest precedence, so JupyterLab's "arrow at the edge of the
        // editor moves to the next/previous cell" doesn't steal them. moveCompletionSelection acts only while a
        // completion is showing; with the dropdown closed it returns false and the arrow falls through as usual.
        Prec.highest(keymap.of([
          { key: 'ArrowDown', run: moveCompletionSelection(true) },
          { key: 'ArrowUp', run: moveCompletionSelection(false) }
        ]))
      ])
    });
    window.addEventListener('message', async event => {
      if (event.origin !== window.location.origin || event.source !== window.parent) {
        return;
      }
      const data = event.data || {};
      if (data.type === 'blendhouse:insert' && typeof data.code === 'string') {
        try {
          const done = await insert(app, tracker, data.code, typeof data.sql === 'string' ? data.sql : null);
          post({ type: 'blendhouse:inserted', id: data.id, ok: true, ...done });
        } catch (err) {
          post({ type: 'blendhouse:inserted', id: data.id, ok: false, error: String(err.message || err) });
        }
      } else if (data.type === 'blendhouse:open' && typeof data.path === 'string') {
        try {
          await app.commands.execute('docmanager:open', { path: data.path, factory: 'Notebook' });
          post({ type: 'blendhouse:opened', id: data.id, ok: true, path: data.path });
        } catch (err) {
          post({ type: 'blendhouse:opened', id: data.id, ok: false, error: String(err.message || err) });
        }
      } else if (data.type === 'blendhouse:tables' && Array.isArray(data.tables)) {
        tablesPanel.setTables(data.tables);
      } else if (data.type === 'blendhouse:hello') {
        post({ type: 'blendhouse:ready' });
        post(current(tracker));
      }
    });
    addStyle();
    // a key typed into a cell's DataFrame name is the field's: handled here, in the capture phase on window, ahead
    // of Lumino's own listener on document — so a, b, d d, x, m… type letters instead of editing the notebook
    window.addEventListener('keydown', event => {
      const target = event.target;
      if (!target || !target.classList || !target.classList.contains('blendhouse-dfname')) {
        return;
      }
      event.stopPropagation();
      if (event.key === 'Enter') {
        event.preventDefault();
        target.__enter && target.__enter();
      } else if (event.key === 'Escape') {
        event.preventDefault();
        target.__revert && target.__revert();
      }
    }, true);
    NotebookActions.executed.connect((_, args) => {
      if (args && args.notebook) {
        KERNEL_NAMES.delete(args.notebook);  // a run may have set or removed variables
        PREVIEWS.delete(args.notebook);  // … or changed a DataFrame a hover shows
      }
    });
    // names settled just before a cell runs: JupyterLab emits this synchronously, then reads the cell's metadata
    // for the execute request — so a name the debounced decorate() hasn't caught up with yet is still right
    NotebookActions.executionScheduled.connect((_, args) => {
      if (args && args.notebook) {
        nameCells(args.notebook);
      }
    });
    app.docRegistry.addWidgetExtension('Notebook', {
      createNew: panel => {
        const widget = new LanguageSwitch(panel);
        if (!panel.toolbar.insertAfter('cellType', 'blendhouseLanguage', widget)) {
          panel.toolbar.addItem('blendhouseLanguage', widget);
        }
        return widget;
      }
    });
    // ▣ Present: the notebook's tables and charts as a presentation (see PresentButton / present.py)
    app.docRegistry.addWidgetExtension('Notebook', {
      createNew: panel => {
        const widget = new PresentButton(panel);
        if (!panel.toolbar.insertAfter('blendhouseLanguage', 'blendhousePresent', widget)) {
          panel.toolbar.addItem('blendhousePresent', widget);
        }
        return widget;
      }
    });
    tracker.currentChanged.connect(() => {
      post(current(tracker));
      const session = tracker.currentWidget && tracker.currentWidget.sessionContext;
      if (session && !session.__blendhouse) {
        session.__blendhouse = true;
        session.kernelChanged.connect(() => post(current(tracker)));
        session.ready.then(() => post(current(tracker)));
      }
    });
    app.restored.then(() => {
      post({ type: 'blendhouse:ready' });
      post(current(tracker));
    });
  }
};

export default plugin;
