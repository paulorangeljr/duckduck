"""
SQL cells in a Glue PySpark notebook: what the blendhouse kernel sends the session for a ``%%sql`` cell, and how the
answer comes back as a table.

A cell made SQL by the notebook toolbar's PySpark / SQL switch holds only its SQL; its metadata says so
(``"blendhouse": {"language": "sql", "engine": "spark" | "blendhouse", "name": "df"}``, sent with each execution, read by
``from_metadata``). Written by hand, ``%%sql [name] [--blendhouse] [--show N]`` on the first line does the same. It
runs in the session as

    name = spark.sql(<the cell's SQL>)        # --blendhouse: reader.sql(…), through blendhouse's connectors
    _sqldf = name                             # the last SQL cell's DataFrame, whatever its name

so the next PySpark cell uses ``name`` (``df`` when none is given) as a DataFrame. The other way round, a DataFrame
variable named in the SQL (``SELECT * FROM assets`` with ``assets`` a DataFrame in the session) becomes a temporary
view of that name first — so a PySpark cell's result is a table for the next SQL cell. A variable shadows an
unqualified table of the same name; ``database.table`` still reaches the table.

The session's answer is printed between ``MARK`` and ``END`` (columns, types, the first ``show`` rows as JSON),
and the kernel shows it as an HTML table (``split_output`` / ``render``). Only this module's ``session_code`` runs
in the session, and it needs nothing there but PySpark (and ``reader`` for ``--blendhouse``).
"""

import html
import json
import re
from typing import Any, Dict, List, Optional, Tuple

HEADER = "%%sql"
DEFAULT_NAME = "df"
DEFAULT_SHOW = 100
MARK = "__BLENDHOUSE_SQL_RESULT__"
END = "__BLENDHOUSE_SQL_END__"
_NAME = re.compile(r"^[A-Za-z_]\w*$")
_RESULT = re.compile(re.escape(MARK) + r"(.*?)" + re.escape(END) + r"\n?", re.S)


class SqlCellError(ValueError):
    """A ``%%sql`` header that can't be read — the message says how to write it."""


def parse_header(line: str) -> Dict[str, Any]:
    """``%%sql [name] [--blendhouse] [--show N]`` → ``{name, engine, show}``."""
    words = line.strip()[len(HEADER):].split()
    out: Dict[str, Any] = {"name": DEFAULT_NAME, "engine": "spark", "show": DEFAULT_SHOW}
    i = 0
    while i < len(words):
        word = words[i]
        if word == "--blendhouse":
            out["engine"] = "blendhouse"
        elif word == "--show":
            if i + 1 >= len(words) or not words[i + 1].isdigit():
                raise SqlCellError("--show takes a number of rows: %%sql df --show 20 (0: show nothing)")
            out["show"] = int(words[i + 1])
            i += 1
        elif _NAME.match(word) and i == 0:
            out["name"] = word
        else:
            raise SqlCellError(f"%%sql doesn't take {word!r} — it's %%sql [name] [--blendhouse] [--show N]")
        i += 1
    if out["name"].startswith("__"):
        raise SqlCellError("the DataFrame's name can't start with __")
    return out


def split_cell(lines: List[str]) -> Tuple[str, str]:
    """A cell's lines → (its ``%%sql`` header, the SQL after it). Comments and blank lines may come first."""
    for i, line in enumerate(lines):
        if line.startswith(HEADER):
            return line, "\n".join(lines[i + 1:])
        if line.strip() and not line.lstrip().startswith("#"):
            break
    raise SqlCellError("an SQL cell starts with %%sql")


_SESSION_HELPER = '''
def __blendhouse_sql(query, name, engine, show):
    import json as _json, re as _re
    from pyspark.sql import DataFrame as _DataFrame
    scope = globals()
    views = []
    if engine == "blendhouse":
        if "reader" not in scope:
            raise NameError("reader isn't defined: run the cell with connect(...) first")
        result = scope["reader"].sql(query)
    else:
        for var, value in list(scope.items()):
            if (isinstance(value, _DataFrame) and not var.startswith("_")
                    and _re.search(r"(?<![\\w.`])" + _re.escape(var) + r"(?![\\w`])", query)):
                value.createOrReplaceTempView(var)
                views.append(var)
        result = scope["spark"].sql(query)
    scope[name] = result
    scope["_sqldf"] = result
    columns = [[f.name, f.dataType.simpleString()] for f in result.schema.fields]
    rows = []
    if show and columns:
        def cell(v):
            if v is None or isinstance(v, (bool, int, float)):
                return v
            if hasattr(v, "asDict"):
                v = v.asDict(recursive=True)
            if isinstance(v, (dict, list, tuple)):
                return _json.dumps(v, default=str)[:2000]
            return str(v)[:2000]
        rows = [[cell(v) for v in r] for r in result.limit(show + 1).collect()]
    print("{mark}" + _json.dumps({{"name": name, "engine": engine, "columns": columns, "rows": rows[:show],
                                   "more": len(rows) > show, "show": show, "views": views}}) + "{end}")
'''.format(mark=MARK, end=END)


def session_code(header: str, sql: str) -> str:
    """The Python the session runs for one ``%%sql`` cell (self-contained: PySpark and nothing else)."""
    options = parse_header(header)
    query = sql.strip().rstrip(";").strip()
    if not query:
        raise SqlCellError("the cell has no SQL after %%sql")
    return (_SESSION_HELPER
            + f"__blendhouse_sql({query!r}, {options['name']!r}, {options['engine']!r}, {options['show']!r})\n")


def split_output(text: str) -> List[Tuple[str, Any]]:
    """The session's printed output → ``[("text", str) | ("result", dict)]``, in order (text pieces may be empty)."""
    out: List[Tuple[str, Any]] = []
    at = 0
    for match in _RESULT.finditer(text):
        out.append(("text", text[at:match.start()]))
        try:
            out.append(("result", json.loads(match.group(1))))
        except ValueError:
            out.append(("text", match.group(0)))
        at = match.end()
    out.append(("text", text[at:]))
    return out


def _value(v: Any) -> str:
    if v is None:
        return '<span class="blendhouse-null">null</span>'
    return html.escape(str(v))


def render(result: Dict[str, Any]) -> Dict[str, str]:
    """One SQL cell's answer → ``{"text/html": …, "text/plain": …}``."""
    name, columns, rows = result.get("name", DEFAULT_NAME), result.get("columns") or [], result.get("rows") or []
    ncols = len(columns)
    info: List[str] = []  # how the result was made — behind the ⓘ, not a line of its own above every table
    via = {"blendhouse": "reader.sql", "duckdb": "duck.sql"}.get(result.get("engine"), "spark.sql")
    if result.get("plain") or result.get("total") is not None:
        # the size, plainly: N rows × M columns (· first n shown)
        total = int(result.get("total", len(rows)))
        note = [f"{total:,} row{'s' if total != 1 else ''} × {ncols} column{'s' if ncols != 1 else ''}"
                + (f" · first {len(rows)} shown" if result.get("more") else "")]
    elif not columns:
        note = ["no columns (a statement, not a query)"]
    else:
        note = [f"first {len(rows)} rows" if result.get("more") else f"{len(rows)} row{'s' if len(rows) != 1 else ''}"]
    if not result.get("plain"):
        info.append(f"{name} = {via}(…)" + ("" if name == "_sqldf" else " — also in _sqldf"))
        if result.get("views"):
            info.append("temp views from DataFrames: " + ", ".join(result["views"]))
    icon = (f' <span class="blendhouse-info" tabindex="0" title="{html.escape(chr(10).join(info))}">ⓘ</span>'
            if info else "")
    # SQL that runs but probably doesn't say what was meant (a missing comma: `host os` is `host AS os`): a ⚠ next
    # to the ⓘ, the messages on hover — the result stays as clean as the ⓘ keeps it
    messages = [h.get("message", "") for h in (result.get("hints") or []) if h.get("message")]
    warn = (f' <span class="blendhouse-hint" tabindex="0" title="{html.escape(chr(10).join(messages))}" '
            f'aria-label="{html.escape(chr(10).join(messages))}">⚠</span>' if messages else "")
    head = "".join(f'<th title="{html.escape(t)}">{html.escape(c)}<div class="blendhouse-type">{html.escape(t)}</div></th>'
                   for c, t in columns)
    body = "".join("<tr>" + "".join(f"<td>{_value(v)}</td>" for v in r) + "</tr>" for r in rows)
    style = ("<style>.blendhouse-sqlres{font-size:12px}.blendhouse-sqlres .blendhouse-note{color:var(--jp-ui-font-color2);"
             "margin:2px 0 6px}.blendhouse-sqlres table{border-collapse:collapse}.blendhouse-sqlres th,.blendhouse-sqlres td"
             "{border-bottom:1px solid var(--jp-border-color2);padding:3px 10px;text-align:left;white-space:nowrap;"
             "max-width:420px;overflow:hidden;text-overflow:ellipsis}.blendhouse-type{font-weight:normal;"
             "color:var(--jp-ui-font-color2);font-size:11px}.blendhouse-null{color:var(--jp-ui-font-color3);"
             "font-style:italic}.blendhouse-scroll{max-height:420px;overflow:auto}"
             ".blendhouse-bar{display:flex;gap:6px;margin:2px 0 6px}.blendhouse-bar button{font:inherit;font-size:11px;"
             "padding:2px 8px;cursor:pointer;border:1px solid var(--jp-border-color2);border-radius:4px;"
             "background:var(--jp-layout-color1);color:var(--jp-ui-font-color1)}.blendhouse-bar button:hover"
             "{border-color:var(--jp-brand-color1)}.blendhouse-info{cursor:help;margin-left:2px;"
             "color:var(--jp-ui-font-color2)}.blendhouse-info:hover,.blendhouse-info:focus{color:var(--jp-brand-color1);"
             "outline:none}.blendhouse-hint{cursor:help;margin-left:4px;color:var(--jp-warn-color1)}"
             ".blendhouse-hint:hover,.blendhouse-hint:focus{outline:none;filter:brightness(1.2)}</style>")
    table = (f'<div class="blendhouse-scroll"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'
             if columns and result.get("show") else "")
    # the result data for the Expand modal / CSV / Excel buttons (the viewer script injects the toolbar). Only the
    # shown rows travel here (the full DataFrame lives in the kernel) — the buttons say so when there are more.
    extras = ""
    if columns and rows:
        data = {"name": name, "columns": columns, "rows": rows, "more": bool(result.get("more"))}
        # what lets the chart read every row in the kernel (charting.py): the frame's token, its size, and
        # whether the name means anything there (a Python cell's shown frame has no name of its own)
        for key in ("frame", "total"):
            if result.get(key) is not None:
                data[key] = result[key]
        if result.get("plain"):
            data["plain"] = True
        data_json = json.dumps(data, default=str).replace("<", "\\u003c")
        extras = f'<script type="application/json" class="blendhouse-rows">{data_json}</script><script>{_VIEWER_JS}</script>'
    markup = (f'{style}<div class="blendhouse-sqlres"><div class="blendhouse-note">{" · ".join(note)}{icon}{warn}</div>'
              f'{table}{extras}</div>')
    plain_head = note[0] if result.get("plain") else f"{name} = {via}(…)"
    plain = [plain_head] + [f"! {h.get('message', '')}" for h in (result.get("hints") or [])]
    plain += ["\t".join(c for c, _ in columns)]
    plain += ["\t".join("null" if v is None else str(v) for v in r) for r in rows]
    return {"text/html": markup, "text/plain": "\n".join(plain)}


# The result toolbar injected into a cell's output: Expand (a searchable modal), CSV, Excel, and a visual Chart
# builder (pick a type + X/Y columns → it draws the chart in plain inline SVG, no dependency, works offline).
# JupyterLab evaluates <script> only in trusted HTML outputs, so an untrusted notebook just shows the plain table
# (the toolbar never appears). Everything works off the rows shown in the output (the full DataFrame lives in the
# kernel: df.to_csv(...) for everything). Excel is an HTML-table .xls (opens in Excel, no dependency). Theming uses
# JupyterLab's own CSS variables. Self-contained and defensive; finds its own result via document.currentScript.
_VIEWER_JS = r"""
(function(){try{
var s=document.currentScript,box=s&&s.closest?s.closest('.blendhouse-sqlres'):null;
if(!box){var a=document.querySelectorAll('.blendhouse-sqlres:not([data-ddwired])');box=a[a.length-1];}
if(!box||box.getAttribute('data-ddwired'))return;box.setAttribute('data-ddwired','1');
var d=box.querySelector('script.blendhouse-rows');if(!d)return;var data=JSON.parse(d.textContent);
var cols=(data.columns||[]).map(function(c){return c[0];}),rows=data.rows||[],name=data.name||'result';
if(!cols.length)return;
function h(v){return v===null||v===undefined?'':String(v).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
function dl(t,m,f){var b=new Blob([t],{type:m}),u=URL.createObjectURL(b),a=document.createElement('a');
a.href=u;a.download=f;document.body.appendChild(a);a.click();document.body.removeChild(a);
setTimeout(function(){URL.revokeObjectURL(u);},1000);}
function btn(l){var b=document.createElement('button');b.type='button';b.textContent=l;
b.style.cssText='font:inherit;font-size:11px;padding:2px 8px;cursor:pointer;border:1px solid var(--jp-border-color2);'+
'border-radius:4px;background:var(--jp-layout-color1);color:var(--jp-ui-font-color1)';return b;}
function nv(v){if(v===null||v===undefined||v==='')return NaN;return Number(v);}
function numCol(i){var any=false;for(var k=0;k<rows.length;k++){var v=rows[k][i];
if(v===null||v===undefined||v==='')continue;if(isNaN(Number(v)))return false;any=true;}return any;}
var bar=document.createElement('div');bar.className='blendhouse-bar';
var more=data.more?' (shown rows only — df.to_csv(...) for all)':'';
var eExp=btn('⤢ Expand'),eChart=btn('▦ Chart'),eCsv=btn('⬇ CSV'),eXls=btn('⬇ Excel');
var eEdit=window.__blendhouseEditGrid?btn('✎ Edit'):null;  // only in the embedded JupyterLab extension
eCsv.title=eXls.title='Download the '+rows.length+' shown row'+(rows.length===1?'':'s')+more;
bar.appendChild(eExp);bar.appendChild(eChart);if(eEdit)bar.appendChild(eEdit);bar.appendChild(eCsv);bar.appendChild(eXls);
// ▾ Hide folds the result away (the toolbar stays, so it opens again with one click); inside JupyterLab the choice
// is kept on the cell (window.__blendhouseHidden), so it stays folded when the cell runs again or the notebook reopens
var eHide=btn('▾ Hide');eHide.style.marginLeft='auto';bar.appendChild(eHide);
var total=data.total!=null?data.total:rows.length;
function folded(on){Array.prototype.forEach.call(box.children,function(el){
if(el!==bar&&el.tagName!=='SCRIPT'&&el.tagName!=='STYLE')el.style.display=on?'none':'';});
eHide.textContent=on?'▸ Show · '+Number(total).toLocaleString()+' row'+(total===1?'':'s'):'▾ Hide';
eHide.title=on?'Show this result again':'Hide this result (the toolbar stays)';box.setAttribute('data-ddhidden',on?'1':'');}
eHide.onclick=function(){var on=!box.getAttribute('data-ddhidden');folded(on);
if(window.__blendhouseHidden)try{window.__blendhouseHidden(box,on);}catch(e){}};
folded(false);
(function kept(n){if(!window.__blendhouseHidden)return;if(!box.isConnected){if(n<40)setTimeout(function(){kept(n+1);},50);return;}
try{if(window.__blendhouseHidden(box))folded(true);}catch(e){}})(0);
box.insertBefore(bar,box.firstChild);
if(eEdit){eEdit.title='Edit these rows: kept as steps over this DataFrame, applied again whenever it changes';
eEdit.onclick=function(){window.__blendhouseEditGrid({name:name,columns:cols,rows:rows,types:(data.columns||[]).map(function(c){return c[1];}),frame:data.frame||null,plain:!!data.plain,more:!!data.more,node:box});};}
function cell(v){if(v===null||v===undefined)return '';v=String(v);return /[",\n\r]/.test(v)?'"'+v.replace(/"/g,'""')+'"':v;}
eCsv.onclick=function(){var o=[cols.map(cell).join(',')];rows.forEach(function(r){o.push(r.map(cell).join(','));});
dl('﻿'+o.join('\r\n'),'text/csv;charset=utf-8',name+'.csv');};
eXls.onclick=function(){var t='<table><thead><tr>'+cols.map(function(c){return '<th>'+h(c)+'</th>';}).join('')+
'</tr></thead><tbody>'+rows.map(function(r){return '<tr>'+r.map(function(v){return '<td>'+h(v)+'</td>';}).join('')+
'</tr>';}).join('')+'</tbody></table>';
dl('<html><head><meta charset="utf-8"></head><body>'+t+'</body></html>','application/vnd.ms-excel',name+'.xls');};
// a modal shell (overlay + card + header with a Close button); the caller fills the header and the body
function modal(titleText){
var ov=document.createElement('div');
ov.style.cssText='position:fixed;inset:0;z-index:100000;background:rgba(0,0,0,.45);display:flex;'+
'align-items:center;justify-content:center;padding:24px';
var md=document.createElement('div');
md.style.cssText='background:var(--jp-layout-color1);color:var(--jp-ui-font-color1);border-radius:8px;'+
'max-width:95vw;max-height:90vh;min-width:320px;display:flex;flex-direction:column;box-shadow:0 10px 40px rgba(0,0,0,.4)';
var hd=document.createElement('div');
hd.style.cssText='display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:10px 12px;'+
'border-bottom:1px solid var(--jp-border-color2)';
var tt=document.createElement('strong');tt.style.cssText='font-size:13px;margin-right:auto';tt.textContent=titleText;
var cx=btn('✕ Close');hd.appendChild(tt);
var bd=document.createElement('div');bd.style.cssText='overflow:auto;padding:12px';
md.appendChild(hd);md.appendChild(bd);ov.appendChild(md);
function close(){document.removeEventListener('keydown',onkey);ov.remove();var i=STACK.indexOf(ov);if(i>=0)STACK.splice(i,1);}
function onkey(e){if(e.key==='Escape'&&STACK[STACK.length-1]===ov){e.stopPropagation();close();}}
cx.onclick=close;ov.addEventListener('click',function(e){if(e.target===ov)close();});
document.addEventListener('keydown',onkey);
return {ov:ov,head:hd,title:tt,body:bd,close:cx,open:function(){document.body.appendChild(ov);STACK.push(ov);}};
}
var STACK=[],CUT=2000;
function copyText(t){if(navigator.clipboard&&navigator.clipboard.writeText){return navigator.clipboard.writeText(t);}
var a=document.createElement('textarea');a.value=t;document.body.appendChild(a);a.select();
try{document.execCommand('copy');}finally{a.remove();}return Promise.resolve();}
// the whole value of one cell: what the output embeds (up to 2000 characters), and past that, inside JupyterLab,
// the rest asked of the kernel (window.__blendhouseCell → charting.cell). JSON is shown indented.
function showCell(ri,ci){var v=rows[ri]?rows[ri][ci]:null;
var m=modal(cols[ci]+' · row '+(ri+1));
var info=document.createElement('span');info.style.cssText='font-size:11px;color:var(--jp-ui-font-color2)';
var cp=btn('⧉ Copy');var raw=v===null||v===undefined?null:(typeof v==='object'?JSON.stringify(v):String(v));
var pre=document.createElement('pre');
pre.style.cssText='margin:0;white-space:pre-wrap;word-break:break-word;font-family:var(--jp-code-font-family);'+
'font-size:12px;max-width:80vw;min-width:280px;user-select:text';
function put(t){var x=t;if(/^\s*[\[{]/.test(t)){try{x=JSON.stringify(JSON.parse(t),null,2);}catch(e){}}pre.textContent=x;
info.textContent=t.length.toLocaleString()+' character'+(t.length===1?'':'s');}
if(raw===null){pre.textContent='NULL';pre.style.opacity='.6';cp.disabled=true;}else put(raw);
cp.onclick=function(){if(raw===null)return;copyText(raw).then(function(){cp.textContent='✓ Copied';
setTimeout(function(){cp.textContent='⧉ Copy';},1200);});};
m.head.appendChild(info);m.head.appendChild(cp);m.head.appendChild(m.close);m.body.appendChild(pre);m.open();
if(raw!==null&&raw.length>=CUT){
if(window.__blendhouseCell&&(data.frame||!data.plain)){info.textContent='cut at 2000 characters — reading the whole value…';
window.__blendhouseCell(box,{frame:data.frame||null,name:data.plain?null:name,row:ri,column:ci,cname:cols[ci]}).then(function(r){
if(r&&r.value!==undefined&&r.value!==null){raw=r.value;put(r.value);if(r.cut)info.textContent+=' (the first '+r.value.length.toLocaleString()+')';}
else info.textContent='cut at 2000 characters'+(r&&r.error?' — '+r.error:'');},function(){info.textContent='cut at 2000 characters';});}
else info.textContent='cut at 2000 characters';}}
// a cell of the result itself opens the same view (not while text is being selected)
var tbody=box.querySelector('.blendhouse-scroll tbody');
if(tbody){tbody.style.cursor='zoom-in';tbody.title='Click a cell to see its whole value';
tbody.addEventListener('click',function(e){var td=e.target.closest('td');if(!td||!tbody.contains(td))return;
var sel=window.getSelection&&window.getSelection();if(sel&&String(sel).length)return;
var tr=td.parentNode;showCell(Array.prototype.indexOf.call(tbody.children,tr),Array.prototype.indexOf.call(tr.children,td));});}
eExp.onclick=function(){
var m=modal(name+' — '+rows.length+' row'+(rows.length===1?'':'s')+(data.more?' (shown)':''));
var q=document.createElement('input');q.type='search';q.placeholder='Filter';
q.style.cssText='font:inherit;font-size:12px;padding:3px 6px;border:1px solid var(--jp-border-color2);'+
'border-radius:4px;background:var(--jp-layout-color0);color:var(--jp-ui-font-color1)';
var wb=btn('↵ Wrap'),wrap=false;wb.title='Show long values whole, wrapped over several lines';
var hint=document.createElement('span');hint.style.cssText='font-size:11px;color:var(--jp-ui-font-color2)';
hint.textContent='click a cell to see all of it';
m.head.appendChild(hint);m.head.appendChild(q);m.head.appendChild(wb);m.head.appendChild(m.close);
var tb=document.createElement('table');tb.style.cssText='border-collapse:collapse;font-size:12px;width:100%';
m.body.appendChild(tb);
tb.addEventListener('click',function(e){var td=e.target.closest('td[data-r]');if(!td)return;
var sel=window.getSelection&&window.getSelection();if(sel&&String(sel).length)return;
showCell(+td.getAttribute('data-r'),+td.getAttribute('data-c'));});
wb.onclick=function(){wrap=!wrap;wb.textContent=wrap?'↔ No wrap':'↵ Wrap';draw(q.value);};
function draw(f){f=(f||'').toLowerCase();var b=rows.map(function(r,i){return [r,i];});
if(f)b=b.filter(function(p){return p[0].some(function(v){return v!==null&&v!==undefined&&String(v).toLowerCase().indexOf(f)>=0;});});
tb.innerHTML='<thead><tr>'+cols.map(function(c){return '<th style="position:sticky;top:0;background:var(--jp-layout-color1);'+
'border-bottom:1px solid var(--jp-border-color1);padding:4px 10px;text-align:left;white-space:nowrap">'+h(c)+'</th>';}).join('')+
'</tr></thead><tbody>'+b.map(function(p){return '<tr>'+p[0].map(function(v,ci){return '<td data-r="'+p[1]+'" data-c="'+ci+
'" style="border-bottom:1px solid var(--jp-border-color2);padding:3px 10px;cursor:zoom-in;vertical-align:top;'+
(wrap?'white-space:pre-wrap;word-break:break-word;min-width:80px;max-width:640px':
'white-space:nowrap;max-width:480px;overflow:hidden;text-overflow:ellipsis')+'">'+
(v===null||v===undefined?'<span style="opacity:.5;font-style:italic">null</span>':h(v))+'</td>';}).join('')+'</tr>';}).join('')+
'</tbody>';}
draw('');q.addEventListener('input',function(){draw(q.value);});m.open();q.focus();};
eChart.onclick=function(){
var CJ=window.__blendhouseChart;  // Chart.js if the extension bundled it (richer); else the inline-SVG fallback
var m=modal('Chart — '+name+(data.more?' (shown rows)':''));
var nums=cols.map(function(_,i){return numCol(i);});
function sel(){var s=document.createElement('select');
s.style.cssText='font:inherit;font-size:12px;padding:2px 4px;border:1px solid var(--jp-border-color2);'+
'border-radius:4px;background:var(--jp-layout-color0);color:var(--jp-ui-font-color1)';return s;}
function opt(s,v,t){var o=document.createElement('option');o.value=v;o.textContent=t;s.appendChild(o);}
// one setting per row in the right-hand panel: a checkbox sits inline with its name, anything else gets a
// small caption above a full-width control — so a name and its control are never half a panel apart and a
// long one ('Count/agg') can't wrap into the row below it
function row(t,el,tip){var w=document.createElement('label');var box=(el.type==='checkbox');
w.style.cssText=box?'display:flex;gap:7px;align-items:center;font-size:11.5px;'+
'color:var(--jp-ui-font-color1);margin:0 0 7px;cursor:pointer':'display:block;margin:0 0 8px';
w.__disp=box?'flex':'block';  // what to put back when the row is shown again (never '', which is inline)
var s=document.createElement('span');s.textContent=t;
if(box){w.appendChild(el);s.style.cssText='white-space:nowrap';w.appendChild(s);}
else{s.style.cssText='display:block;margin:0 0 3px;white-space:nowrap;font-size:10px;font-weight:600;'+
'letter-spacing:.05em;text-transform:uppercase;color:var(--jp-ui-font-color2)';
w.appendChild(s);w.appendChild(el);}
if(tip)w.title=tip;return w;}
// two inputs that belong together (the axis range) under one caption, side by side
function pair(t,a,b,tip){var w=document.createElement('div');w.style.cssText='margin:0 0 8px';w.__disp='block';
var s=document.createElement('span');
s.style.cssText='display:block;margin:0 0 3px;white-space:nowrap;font-size:10px;font-weight:600;'+
'letter-spacing:.05em;text-transform:uppercase;color:var(--jp-ui-font-color2)';
s.textContent=t;w.appendChild(s);
var line=document.createElement('div');line.style.cssText='display:flex;gap:6px';
line.appendChild(a);line.appendChild(b);w.appendChild(line);
if(tip)w.title=tip;return w;}
function group(t){var g=document.createElement('div');g.style.cssText='margin:0 0 11px';
var hh=document.createElement('div');
hh.style.cssText='font-size:10px;font-weight:600;letter-spacing:.07em;text-transform:uppercase;'+
'color:var(--jp-ui-font-color2);margin:0 0 6px;padding-bottom:3px;border-bottom:1px solid var(--jp-border-color2)';
hh.textContent=t;g.appendChild(hh);return g;}
var tSel=sel(),aSel=sel(),xSel=sel(),ySel=sel();
var TYPES=CJ?[['bar','Bar'],['hbar','Horizontal bar'],['line','Line'],['area','Area'],['time','Time series'],['scatter','Scatter'],
['pie','Pie'],['doughnut','Doughnut'],['radar','Radar'],['polarArea','Polar area']]
:[['bar','Bar'],['line','Line'],['area','Area'],['scatter','Scatter'],['pie','Pie']];
TYPES.forEach(function(t){opt(tSel,t[0],t[1]);});
[['count','Count'],['sum','Sum'],['avg','Average'],['none','None (raw)']].forEach(function(a){opt(aSel,a[0],a[1]);});
cols.forEach(function(c,i){opt(xSel,String(i),c);});
cols.forEach(function(c,i){if(nums[i])opt(ySel,String(i),c);});
if(!ySel.options.length){cols.forEach(function(c,i){opt(ySel,String(i),c);});}
var hasNum=nums.indexOf(true)>=0;
var firstCat=nums.indexOf(false);xSel.value=String(firstCat>=0?firstCat:0);
ySel.selectedIndex=0;aSel.value=hasNum?'none':'count';  // all-text data → count rows per category by default
function chk(on){var c=document.createElement('input');c.type='checkbox';c.checked=!!on;c.style.margin='0';return c;}
var logCb=chk(false),valCb=chk(false),legCb=chk(true),gridCb=chk(true),zeroCb=chk(true),smoothCb=chk(true);
var palSel=sel();[['default','Default'],['warm','Warm'],['cool','Cool'],['green','Green'],
['purple','Purple'],['gray','Gray'],['rainbow','Rainbow']].forEach(function(p){opt(palSel,p[0],p[1]);});
var bktSel=sel();[['none','None'],['hour','Hour'],['day','Day'],['week','Week'],
['month','Month'],['year','Year']].forEach(function(b){opt(bktSel,b[0],b[1]);});
function num(ph){var n=document.createElement('input');n.type='number';n.step='any';n.placeholder=ph;
n.style.cssText='font:inherit;font-size:12px;width:100%;padding:3px 5px;border:1px solid '+
'var(--jp-border-color2);border-radius:4px;background:var(--jp-layout-color0);color:var(--jp-ui-font-color1)';
return n;}
var thr=num('none'),ymin=num('min'),ymax=num('max');
// Rows: the ones shown in this output, or every row of the DataFrame — read in the kernel, which sends back only
// what the chart draws (charting.py). Offered when there are more rows than shown and the extension can reach a
// kernel that still has the frame (its token, or an SQL cell's name).
var ALLFN=window.__blendhouseChartAll,ALL=null,PENDING=null,CACHE={};
var srcSel=null;
if(ALLFN&&data.more&&(data.frame||!data.plain)){srcSel=sel();
opt(srcSel,'shown','Shown rows ('+rows.length.toLocaleString()+')');
opt(srcSel,'all','Every row'+(data.total?' ('+Number(data.total).toLocaleString()+')':''));}
// every control fills its row, so the panel reads as one column of settings
[tSel,aSel,xSel,ySel,palSel,bktSel,srcSel].forEach(function(s){if(s){s.style.width='100%';s.style.padding='3px 4px';}});
var dBtn=btn(CJ?'⬇ PNG':'⬇ SVG');
var ePin=window.__blendhouseChartImage?btn('📌 Add to notebook'):null;  // persist as an image in a markdown cell
if(ePin)ePin.title='Save this exact chart as an image cell in the notebook';
m.head.appendChild(dBtn);if(ePin)m.head.appendChild(ePin);m.head.appendChild(m.close);
var cap=document.createElement('div');cap.style.cssText='font-size:11px;color:var(--jp-ui-font-color2);margin:0 0 6px';
var host=document.createElement('div');host.style.cssText='width:100%;min-width:0';
// the chart on the left, every setting in a panel on the right (the header keeps only the actions)
var wrap=document.createElement('div');
wrap.style.cssText='display:flex;gap:14px;align-items:flex-start;flex-wrap:wrap;width:90vw;max-width:1060px';
var left=document.createElement('div');left.style.cssText='flex:1 1 420px;min-width:290px';
var side=document.createElement('div');
side.style.cssText='flex:0 0 212px;width:212px;border:1px solid var(--jp-border-color2);border-radius:6px;'+
'padding:11px 12px;background:var(--jp-layout-color0);max-height:560px;overflow:auto';
left.appendChild(cap);left.appendChild(host);
wrap.appendChild(left);wrap.appendChild(side);m.body.appendChild(wrap);
var rSrc=srcSel?row('Rows',srcSel,'Chart the rows shown in this output, or every row of the DataFrame — '+
'counted, summed and bucketed in the kernel, which sends back only what the chart draws'):null;
var gData=group('Data'),rType=row('Type',tSel),rX=row('X',xSel),rY=row('Y',ySel),
rAgg=row('Count/agg',aSel,'Collapse the rows by X: count them, or sum / average Y'),
rBkt=row('Bucket',bktSel,'Group the timestamps by hour, day, week, month or year');
[rSrc,rType,rX,rY,rAgg,rBkt].forEach(function(r){if(r)gData.appendChild(r);});
side.appendChild(gData);
var gLook=null,gAxis=null,rPal,rVal,rLeg,rGrid,rSmooth,rZero,rLog,rThr,rRange;
if(CJ){gLook=group('Look');
rPal=row('Colors',palSel);rVal=row('Values',valCb,'Draw each value on the chart, not only on hover');
rLeg=row('Legend',legCb);rGrid=row('Grid',gridCb);rSmooth=row('Smooth',smoothCb,'Curved or straight lines');
[rPal,rVal,rLeg,rGrid,rSmooth].forEach(function(r){gLook.appendChild(r);});
// everything about the value axis: where it starts and ends, how it is scaled, and the line drawn on it
gAxis=group('Axis');
rZero=row('Y from 0',zeroCb,'Start the value axis at zero');rLog=row('Log Y',logCb,'Logarithmic value axis');
rRange=pair('Y range',ymin,ymax,'Where the value axis starts and ends — empty is automatic');
rThr=row('Threshold',thr,'Draw a dashed reference line at this value');
[rZero,rLog,rRange,rThr].forEach(function(r){gAxis.appendChild(r);});
side.appendChild(gLook);side.appendChild(gAxis);}
// show only the settings this chart really uses: a counted chart has no Y column, a pie has no axes,
// Bucket is time-only, Smooth is for lines, and Y-from-0 means nothing on a log axis
// a row is put back with its own display (flex for a checkbox, block otherwise): clearing it would
// leave the <label> inline, and the settings would run together on one line
function shown(el,on){if(el)el.style.display=on?(el.__disp||'block'):'none';}
function relevant(){var t=tSel.value;
var cartesian=(t==='bar'||t==='hbar'||t==='line'||t==='area'||t==='scatter'||t==='time');
var eagg=(t==='time'&&bktSel.value!=='none'&&aSel.value==='none')?'count':aSel.value;
shown(rAgg,t!=='scatter');                 // scatter is always raw X vs Y
shown(rY,t==='scatter'||eagg!=='count');   // counting rows needs no Y column
shown(rBkt,t==='time');
shown(rSmooth,t==='line'||t==='area'||t==='time');
shown(rGrid,cartesian);shown(rLog,cartesian);shown(rZero,cartesian);
shown(rRange,cartesian);shown(rThr,cartesian);
// a pie/doughnut/radar/polar has no axes, so neither group applies to it
if(gAxis)gAxis.style.display=cartesian?'block':'none';
if(rZero){zeroCb.disabled=logCb.checked;rZero.style.opacity=logCb.checked?'.45':'';}}
var PAL=['#2563eb','#d97706','#059669','#db2777','#7c3aed','#0891b2','#ca8a04','#dc2626'];
// selectable palettes (the Colors control): categorical for Default/Warm/Cool/Rainbow,
// single-hue light→dark shades for Green/Purple/Gray (so one-hue charts stay distinguishable)
var PALETTES={'default':PAL,
warm:['#dc2626','#ea580c','#d97706','#ca8a04','#b45309','#9a3412','#f59e0b','#fb7185'],
cool:['#2563eb','#0891b2','#7c3aed','#0d9488','#4f46e5','#0284c7','#6366f1','#14b8a6'],
green:['#bbf7d0','#86efac','#4ade80','#22c55e','#16a34a','#15803d','#166534','#14532d'],
purple:['#e9d5ff','#d8b4fe','#c084fc','#a855f7','#9333ea','#7e22ce','#6b21a8','#581c87'],
gray:['#d1d5db','#9ca3af','#6b7280','#4b5563','#374151','#1f2937','#111827','#030712'],
rainbow:['#e11d48','#ea580c','#ca8a04','#16a34a','#0891b2','#2563eb','#7c3aed','#db2777']};
function selY(){return [Number(ySel.value||(ySel.options[0]||{}).value||0)];}
// group the rows by the X value → one point per category: count rows, or sum/avg a numeric Y
function grouped(xi,yi,agg){
if(ALL&&ALL.kind==='category')return ALL.rows.map(function(r){return {k:r[0],v:val(agg,r[1],r[2],r[3])};});
var m2={},order=[];
rows.forEach(function(r){var k=String(r[xi]==null?'':r[xi]);
if(!Object.prototype.hasOwnProperty.call(m2,k)){m2[k]={s:0,c:0,cy:0};order.push(k);}
m2[k].c++;if(agg==='sum'||agg==='avg'){var n=nv(r[yi]);if(!isNaN(n)){m2[k].s+=n;m2[k].cy++;}}});
return order.map(function(k){var gg=m2[k];return {k:k,v:val(agg,gg.c,gg.cy,gg.s)};});}
// one group's value: how many rows, or the sum / average of the ones that had a number
function val(agg,n,ny,ys){return agg==='count'?n:agg==='avg'?(ny?ys/ny:0):(ys||0);}
function numOf(input){if(!input||input.value==='')return null;var v=Number(input.value);return isFinite(v)?v:null;}
function fmt(v){if(v===null||!isFinite(v))return '';var a=Math.abs(v);
if(a!==0&&(a>=1e5||a<1e-3))return v.toExponential(1);return (Math.round(v*1000)/1000).toString();}
// parse a date/time value to a UTC epoch ms — deterministic, so Safari and pandas' space-separated,
// 6-digit-microsecond strings ('2026-11-26 10:30:00.123456') parse the same as Chrome. tz-aware
// strings (Z or ±hh:mm) fall through to the engine's own Date.parse so their offset is honoured.
function toTime(x){if(x==null||x==='')return NaN;
if(typeof x==='number'&&isFinite(x))return x<1e12?x*1000:x;  // epoch seconds vs ms (best effort)
var s=String(x).trim();
if(!/(Z|[+\-]\d{2}:?\d{2})$/.test(s)){
var m=s.match(/^(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2})(?::(\d{2})(?:[.,](\d+))?)?)?$/);
if(m){var ms=m[7]?Number((m[7]+'000').slice(0,3)):0;
return Date.UTC(+m[1],+m[2]-1,+m[3],+(m[4]||0),+(m[5]||0),+(m[6]||0),ms);}}
var t=Date.parse(s);return isNaN(t)?NaN:t;}
// floor a UTC epoch ms to the start of its hour/day/week(Mon)/month/year — time-series bucketing
function bucketStart(ts,u){var d=new Date(ts);var Y=d.getUTCFullYear(),M=d.getUTCMonth(),D=d.getUTCDate(),H=d.getUTCHours();
if(u==='hour')return Date.UTC(Y,M,D,H);if(u==='day')return Date.UTC(Y,M,D);
if(u==='week'){var t0=Date.UTC(Y,M,D),dow=(new Date(t0).getUTCDay()+6)%7;return t0-dow*864e5;}
if(u==='month')return Date.UTC(Y,M,1);if(u==='year')return Date.UTC(Y,0,1);return ts;}
function capText(type,agg,xi,yi){return type==='scatter'?'Raw '+cols[yi]+' vs '+cols[xi]
:type==='time'?(agg==='none'?cols[yi]+' over time ('+cols[xi]+')'
:(agg==='count'?'Count of rows':(agg==='avg'?'Average of ':'Sum of ')+cols[yi])+' over time ('+cols[xi]+')')
:agg==='none'?'Raw '+cols[yi]+' by '+cols[xi]
:(agg==='count'?'Count of rows':(agg==='avg'?'Average of ':'Sum of ')+cols[yi])+' by '+cols[xi];}
function themeVar(v,f){var c=getComputedStyle(document.body).getPropertyValue(v);return (c&&c.trim())||f;}
var chart=null;
// Chart.js render (when the extension bundled it): more types, native tooltips/legend, log scale, PNG export
function drawCjs(){try{
var type=tSel.value,xi=Number(xSel.value),yi=selY()[0],agg=aSel.value;
cap.textContent=capText(type,agg,xi,yi);
var grid=themeVar('--jp-border-color2','rgba(128,128,128,.3)');
var ink=themeVar('--jp-ui-font-color1','#333');CJ.defaults.color=ink;
var fam=themeVar('--jp-ui-font-family','sans-serif');
var PAL=PALETTES[palSel.value]||PALETTES['default'];  // the Colors control
var thrv=numOf(thr),horiz=(type==='hbar');
// draw each value onto the chart (bars, points, slices) — Chart.js shows them only on hover otherwise
var valuePlugin={id:'ddvals',afterDatasetsDraw:function(ch){var c=ch.ctx;c.save();
c.fillStyle=ink;c.textAlign='center';c.textBaseline='bottom';c.font='11px '+fam;
ch.data.datasets.forEach(function(ds,di){var meta=ch.getDatasetMeta(di);if(meta.hidden)return;
meta.data.forEach(function(el,i){var raw=ds.data[i];var v=(raw&&typeof raw==='object')?raw.y:raw;
if(v==null||!isFinite(v))return;var p=el.tooltipPosition();c.fillText(fmt(v),p.x,p.y-2);});});c.restore();}};
// a dashed reference line at the Threshold value (cartesian charts only)
var thrPlugin={id:'ddthr',afterDraw:function(ch){if(thrv==null||!isFinite(thrv))return;
var sc=ch.scales[horiz?'x':'y'];if(!sc)return;var ar=ch.chartArea,c=ch.ctx,p=sc.getPixelForValue(thrv);
c.save();c.strokeStyle='#dc2626';c.lineWidth=1.5;c.setLineDash([5,4]);c.beginPath();
if(horiz){c.moveTo(p,ar.top);c.lineTo(p,ar.bottom);}else{c.moveTo(ar.left,p);c.lineTo(ar.right,p);}
c.stroke();c.setLineDash([]);c.fillStyle='#dc2626';c.font='11px '+fam;c.textBaseline='bottom';
if(horiz){c.textAlign='center';c.fillText(fmt(thrv),p,ar.top+11);}
else{c.textAlign='right';c.fillText(fmt(thrv),ar.right-2,p-2);}c.restore();}};
var isCat=(type==='pie'||type==='doughnut'||type==='polarArea'||type==='radar');
var cjsType=type==='hbar'?'bar':(type==='area'||type==='time')?'line':type;
// the value axis (y, or x for a horizontal bar) carries the Scale settings; the other one only its grid
function cart(){var va=horiz?'x':'y',vs={grid:{display:gridCb.checked,color:grid}};
if(logCb.checked)vs.type='logarithmic';else if(zeroCb.checked)vs.beginAtZero=true;
var lo=numOf(ymin),hi=numOf(ymax);
if(lo!==null)vs.min=lo;if(hi!==null)vs.max=hi;
var o={responsive:true,maintainAspectRatio:false,plugins:{legend:{display:legCb.checked}},scales:{}};
o.scales[va]=vs;o.scales[horiz?'y':'x']={grid:{display:gridCb.checked,color:grid}};
if(type==='hbar')o.indexAxis='y';
return o;}
var cfg;
if(type==='time'){
// Y over a real, proportional time axis: parse X as dates, feed numeric timestamps to a linear scale
// and format the ticks ourselves — a true time axis with no Chart.js date-adapter dependency.
// Count/agg applies to the time value too: Count rows / Sum / Average of Y per timestamp (None = raw).
function warn(msg){host.innerHTML='<div style="padding:18px;color:var(--jp-ui-font-color2);font-size:12px">'+
msg+'</div>';cap.textContent='';if(chart){chart.destroy();chart=null;}}
var xr=ALL?[]:rows.map(function(r){return toTime(r[xi]);});
if(!ALL&&!xr.some(function(t){return !isNaN(t);})){
warn('Couldn’t read dates in <b>'+h(cols[xi])+'</b> — pick a date/time column for X.');return;}
var unit=bktSel.value,eagg=(agg==='none')?'count':agg,doAgg=(agg!=='none'||unit!=='none');
var pts;
if(ALL&&ALL.kind==='time'){pts=ALL.rows.map(function(r){return {x:r[0],y:val(eagg,r[1],r[2],r[3])};})
.filter(function(p){return isFinite(p.y);});}
else if(ALL&&ALL.kind==='timeraw'){pts=ALL.rows.map(function(r){return {x:r[0],y:r[1]};});}
else if(doAgg){var gm={},order=[];  // group rows into time buckets (or the exact timestamp), then count / sum / avg
rows.forEach(function(r){var t=toTime(r[xi]);if(isNaN(t))return;var b=unit==='none'?t:bucketStart(t,unit);
if(!Object.prototype.hasOwnProperty.call(gm,b)){gm[b]={s:0,c:0,cy:0};order.push(b);}
gm[b].c++;if(eagg==='sum'||eagg==='avg'){var n=nv(r[yi]);if(!isNaN(n)){gm[b].s+=n;gm[b].cy++;}}});
pts=order.map(function(b){var g=gm[b];return {x:Number(b),y:val(eagg,g.c,g.cy,g.s)};})
.filter(function(p){return isFinite(p.y);}).sort(function(a,b){return a.x-b.x;});}
else{pts=rows.map(function(r,i){return {x:xr[i],y:nv(r[yi])};})
.filter(function(p){return !isNaN(p.x)&&!isNaN(p.y);}).sort(function(a,b){return a.x-b.x;});}
if(!pts.length){warn(!doAgg
?'<b>'+h(cols[yi])+'</b> has no numbers — pick a numeric Y, or set <b>Count/agg = Count</b> (or a Bucket) to plot rows over time.'
:'Nothing to plot over time.');return;}
var per=(unit==='none')?'':' per '+unit;
cap.textContent=(!doAgg?cols[yi]:(eagg==='count'?'Count of rows':(eagg==='avg'?'Average of ':'Sum of ')+cols[yi]))+per+' over time ('+cols[xi]+')';
var span=pts[pts.length-1].x-pts[0].x;
function tfmt(v){var d=new Date(v);if(isNaN(d))return '';
return span<=2*864e5?d.toLocaleString(undefined,{timeZone:'UTC',month:'short',day:'numeric',hour:'2-digit',minute:'2-digit'})
:d.toLocaleDateString(undefined,{timeZone:'UTC',year:'numeric',month:'short',day:'numeric'});}
var o=cart();o.scales.x={type:'linear',grid:{display:gridCb.checked,color:grid},
ticks:{maxRotation:0,autoSkip:true,maxTicksLimit:8,callback:function(v){return tfmt(v);}}};
o.plugins.tooltip={callbacks:{title:function(it){return it.length?tfmt(it[0].parsed.x):'';}}};
cfg={type:'line',data:{datasets:[{label:(doAgg&&eagg==='count')?'Count':cols[yi],data:pts,borderColor:PAL[0],
backgroundColor:'rgba(37,99,235,.18)',borderWidth:2,pointRadius:2,fill:false,tension:smoothCb.checked?.35:0}]},options:o};
}else if(type==='scatter'){
var sp=ALL?ALL.rows.map(function(r){return {x:r[0],y:r[1]};})
:rows.map(function(r){return {x:nv(r[xi]),y:nv(r[yi])};}).filter(function(p){return !isNaN(p.x)&&!isNaN(p.y);});
cfg={type:'scatter',data:{datasets:[{label:cols[yi]+' vs '+cols[xi],data:sp,backgroundColor:PAL[0]}]},options:cart()};
}else if(isCat){
var gp=grouped(xi,yi,agg==='none'?'count':agg).filter(function(o){return isFinite(o.v);});
if(type!=='radar')gp.sort(function(a,b){return b.v-a.v;});
if(gp.length>12){if(type==='radar'){gp=gp.slice(0,12);}
else{var rest=gp.slice(11).reduce(function(s,o){return s+o.v;},0);gp=gp.slice(0,11);gp.push({k:'(others)',v:rest});}}
var colors=gp.map(function(_,i){return PAL[i%PAL.length];});
cfg={type:cjsType,data:{labels:gp.map(function(o){return o.k;}),datasets:[{label:cols[yi],
data:gp.map(function(o){return o.v;}),backgroundColor:type==='radar'?'rgba(37,99,235,.2)':colors,
borderColor:type==='radar'?PAL[0]:colors,borderWidth:1}]},
options:{responsive:true,maintainAspectRatio:false,plugins:{legend:{display:legCb.checked,position:'right'}},
scales:(type==='radar'||type==='polarArea')?{r:{beginAtZero:true,suggestedMin:0}}:undefined}};
}else{
var labels,vals;
if(agg!=='none'){var g2=grouped(xi,yi,agg);labels=g2.map(function(o){return o.k;});vals=g2.map(function(o){return o.v;});}
else if(ALL&&ALL.kind==='raw'){labels=ALL.rows.map(function(r){return r[0];});
vals=ALL.rows.map(function(r){return r[1];});}
else{labels=rows.map(function(r){return String(r[xi]==null?'':r[xi]);});
vals=rows.map(function(r){var n=nv(r[yi]);return isNaN(n)?null:n;});}
var isBar=(type==='bar'||type==='hbar');
cfg={type:cjsType,data:{labels:labels,datasets:[{label:cols[yi],data:vals,
backgroundColor:isBar?labels.map(function(_,i){return PAL[i%PAL.length];}):'rgba(37,99,235,.2)',
borderColor:PAL[0],borderWidth:isBar?0:2,fill:type==='area',tension:smoothCb.checked?.35:0,
pointRadius:(type==='line'||type==='area')?2:0}]},options:cart()};
}
var plg=[];if(valCb.checked)plg.push(valuePlugin);
if(thrv!=null&&isFinite(thrv)&&!isCat)plg.push(thrPlugin);
if(plg.length)cfg.plugins=(cfg.plugins||[]).concat(plg);
host.innerHTML='';host.style.position='relative';host.style.height='440px';
var cv=document.createElement('canvas');host.appendChild(cv);
if(chart)chart.destroy();
chart=new CJ(cv.getContext('2d'),cfg);
if(ALL){cap.textContent+=' · every row ('+Number(ALL.total).toLocaleString()+')'+(ALL.note?' — '+ALL.note:'');}
}catch(e){host.textContent='Couldn’t draw this — try other columns.';}}
function drawSvg(){try{
var type=tSel.value,xi=Number(xSel.value),yis=selY(),agg=aSel.value;
cap.textContent=type==='scatter'?'Raw '+cols[yis[0]]+' vs '+cols[xi]
:agg==='none'?'Raw '+cols[yis[0]]+' by '+cols[xi]
:(agg==='count'?'Count of rows':(agg==='avg'?'Average of ':'Sum of ')+cols[yis[0]])+' by '+cols[xi];
var W=760,H=420,L=56,R=16,T=16,B=78,pw=W-L-R,ph=H-T-B;
var ink='var(--jp-ui-font-color1)',mut='var(--jp-ui-font-color2)',ax='var(--jp-border-color1)',gd='var(--jp-border-color2)';
function ln(x1,y1,x2,y2,c){return '<line x1="'+x1+'" y1="'+y1+'" x2="'+x2+'" y2="'+y2+'" style="stroke:'+c+'"/>';}
function tx(x,y,t,c,an,rot){return '<text x="'+x+'" y="'+y+'" style="fill:'+(c||ink)+'" text-anchor="'+(an||'middle')+'"'+
(rot?' transform="rotate('+rot+' '+x+' '+y+')"':'')+'>'+h(t)+'</text>';}
var g='<svg viewBox="0 0 '+W+' '+H+'" style="width:100%;height:auto;font:11px var(--jp-ui-font-family,sans-serif)" '+
'xmlns="http://www.w3.org/2000/svg">';
if(type==='pie'){
var pv=grouped(xi,yis[0],agg==='none'?'count':agg).filter(function(o){return o.v>0;}).sort(function(a,b){return b.v-a.v;});
if(!pv.length){host.innerHTML='<div style="padding:18px;color:var(--jp-ui-font-color2);font-size:12px">Nothing to chart '+
'here. Text columns have no values to sum — set <b>Count/agg = Count</b> to chart how many rows per category.</div>';
cap.textContent='';return;}
if(pv.length>12){var rest=pv.slice(11).reduce(function(s,o){return s+o.v;},0);pv=pv.slice(0,11);pv.push({k:'(others)',v:rest});}
var tot=pv.reduce(function(s,o){return s+o.v;},0)||1,cx=L+ph/2,cy=T+ph/2,rr=ph/2-4,an=-Math.PI/2;
pv.forEach(function(o,i){var a2=an+o.v/tot*2*Math.PI,x1=cx+rr*Math.cos(an),y1=cy+rr*Math.sin(an),
x2=cx+rr*Math.cos(a2),y2=cy+rr*Math.sin(a2),big=(a2-an)>Math.PI?1:0;
g+='<path d="M'+cx+' '+cy+' L'+x1+' '+y1+' A'+rr+' '+rr+' 0 '+big+' 1 '+x2+' '+y2+' Z" fill="'+PAL[i%PAL.length]+
'" style="stroke:var(--jp-layout-color1);stroke-width:1"/>';an=a2;});
var lx=L+ph+24,ly=T+12;
pv.forEach(function(o,i){g+='<rect x="'+lx+'" y="'+(ly-9)+'" width="10" height="10" fill="'+PAL[i%PAL.length]+'"/>'+
tx(lx+15,ly,o.k+' ('+Math.round(o.v/tot*100)+'%)',ink,'start');ly+=16;});
host.innerHTML=g+'</svg>';return;}
var labels,series;
if(agg!=='none'&&type!=='scatter'){var gp=grouped(xi,yis[0],agg);
labels=gp.map(function(d){return d.k;});series=[gp.map(function(d){return d.v;})];}
else{labels=rows.map(function(r){return String(r[xi]==null?'':r[xi]);});
series=yis.map(function(yi){return rows.map(function(r){var n=nv(r[yi]);return isNaN(n)?null:n;});});}
var vals=[].concat.apply([],series).filter(function(v){return v!==null;});
var ymax=Math.max.apply(null,vals.concat([0])),ymin=Math.min.apply(null,vals.concat([0]));if(ymax===ymin)ymax=ymin+1;
function Y(v){return T+ph-(v-ymin)/(ymax-ymin)*ph;}
for(var t=0;t<=5;t++){var vv=ymin+(ymax-ymin)*t/5,yy=Y(vv);g+=ln(L,yy,L+pw,yy,gd)+tx(L-6,yy+3,fmt(vv),mut,'end');}
g+=ln(L,T,L,T+ph,ax)+ln(L,Y(0),L+pw,Y(0),ax);
var n=labels.length||1,band=pw/n,step=Math.ceil(n/18);
if(type==='scatter'){
var xn=rows.map(function(r){var x=nv(r[xi]);return isNaN(x)?null:x;}),xs=xn.filter(function(v){return v!==null;});
var xmax=Math.max.apply(null,xs),xmin=Math.min.apply(null,xs);if(xmax===xmin)xmax=xmin+1;
function X(v){return L+(v-xmin)/(xmax-xmin)*pw;}
for(var t2=0;t2<=5;t2++){var xv=xmin+(xmax-xmin)*t2/5;g+=tx(X(xv),T+ph+16,fmt(xv),mut);}
series.forEach(function(ser,si){ser.forEach(function(v,i){if(v===null||xn[i]===null)return;
g+='<circle cx="'+X(xn[i])+'" cy="'+Y(v)+'" r="3.2" fill="'+PAL[si%PAL.length]+'" fill-opacity="0.8"/>';});});
}else{
labels.forEach(function(lb,i){if(i%step)return;var xc=L+band*(i+0.5),sx=lb.length>12?lb.slice(0,11)+'…':lb;
g+=tx(xc,T+ph+14,sx,mut,'end',-40);});
series.forEach(function(ser,si){var c=PAL[si%PAL.length];
if(type==='bar'){var bw=band*0.8/series.length;ser.forEach(function(v,i){if(v===null)return;
var x0=L+band*i+band*0.1+si*bw,y1=Y(Math.max(v,0)),y2=Y(Math.min(v,0));
g+='<rect x="'+x0+'" y="'+y1+'" width="'+Math.max(1,bw-1)+'" height="'+Math.max(0,y2-y1)+'" fill="'+c+'"/>';});
}else{var pts=ser.map(function(v,i){return v===null?null:[L+band*(i+0.5),Y(v)];}).filter(function(p){return p;});
var pd=pts.map(function(p,i){return (i?'L':'M')+p[0]+' '+p[1];}).join(' ');
if(type==='area'&&pts.length)g+='<path d="'+pd+' L'+pts[pts.length-1][0]+' '+Y(0)+' L'+pts[0][0]+' '+Y(0)+
' Z" fill="'+c+'" fill-opacity="0.18"/>';
g+='<path d="'+pd+'" fill="none" stroke="'+c+'" stroke-width="2"/>';}});}
if(series.length>1){var lx=L+6;yis.forEach(function(yi,si){g+='<rect x="'+lx+'" y="'+(T+2)+'" width="10" height="10" fill="'+
PAL[si%PAL.length]+'"/>'+tx(lx+14,T+11,cols[yi],ink,'start');lx+=cols[yi].length*7+34;});}
host.innerHTML=g+'</svg>';
}catch(e){host.textContent='Couldn’t draw this — try other columns.';}}
function paint(){if(CJ){drawCjs();}else{drawSvg();}}
// what the kernel must send for these settings, or null when the shown rows are used
function want(){if(!srcSel||srcSel.value!=='all')return null;
var t=tSel.value,xi=Number(xSel.value),yi=selY()[0],agg=aSel.value,unit=bktSel.value;
var isCat=(t==='pie'||t==='doughnut'||t==='polarArea'||t==='radar'),kind;
if(t==='scatter')kind='scatter';else if(t==='time')kind=(agg==='none'&&unit==='none')?'timeraw':'time';
else if(isCat||agg!=='none')kind='category';else kind='raw';
var eagg=agg==='none'?'count':agg;
var needY=(kind==='scatter'||kind==='raw'||kind==='timeraw'||eagg==='sum'||eagg==='avg');
return {frame:data.frame||null,name:data.plain?null:name,kind:kind,x:xi,xname:cols[xi],
y:needY?yi:null,yname:needY?cols[yi]:null,agg:eagg,unit:kind==='time'?unit:'none'};}
function waiting(text,err){if(chart){chart.destroy();chart=null;}cap.textContent='';
host.innerHTML='<div style="padding:18px;font-size:12px;color:var(--jp-'+(err?'error-color1':'ui-font-color2')+
')">'+h(text)+'</div>';}
function draw(){relevant();var w=want();
m.title.textContent='Chart — '+name+(w?' (every row)':(data.more?' (shown rows)':''));
if(!w){ALL=null;PENDING=null;paint();return;}
var key=JSON.stringify(w);
if(CACHE[key]){ALL=CACHE[key];PENDING=null;paint();return;}
ALL=null;PENDING=key;waiting('⏳ Reading every row in the kernel…');
Promise.resolve(ALLFN(box,w)).then(function(ans){
if(ans&&!ans.error)CACHE[key]=ans;
if(PENDING!==key)return;  // the settings changed meanwhile: a newer request draws
PENDING=null;
if(!ans||ans.error){waiting((ans&&ans.error)||'The kernel didn’t answer.',true);return;}
ALL=ans;paint();},
function(e){if(PENDING===key){PENDING=null;waiting(String((e&&e.message)||e),true);}});}
[srcSel,tSel,aSel,xSel,ySel,logCb,valCb,legCb,gridCb,palSel,zeroCb,smoothCb,thr,bktSel,ymin,ymax].forEach(function(el){if(!el)return;el.addEventListener('change',draw);el.addEventListener('input',draw);});
dBtn.onclick=function(){
if(CJ){if(chart){var a=document.createElement('a');a.href=chart.toBase64Image();a.download=name+'.png';
document.body.appendChild(a);a.click();document.body.removeChild(a);}}
else{var sv=host.querySelector('svg');if(sv)dl('<?xml version="1.0"?>\n'+sv.outerHTML,'image/svg+xml',name+'.svg');}};
if(ePin)ePin.onclick=function(){
var url=null;
if(CJ&&chart){try{url=chart.toBase64Image();}catch(e){}}  // Chart.js canvas → a PNG data URL
else{var sv=host.querySelector('svg');  // the SVG fallback → an svg data URL
if(sv)url='data:image/svg+xml;base64,'+btoa(unescape(encodeURIComponent(sv.outerHTML)));}
if(!url)return;
window.__blendhouseChartImage(url);
var t0=ePin.textContent;ePin.textContent='✓ Added';setTimeout(function(){ePin.textContent=t0;},1400);};
m.close.addEventListener('click',function(){if(chart)chart.destroy();});
draw();m.open();};
}catch(e){}})();
"""


#: the cell metadata key the notebook's PySpark / SQL switch writes: {"language": "sql", "engine", "name"}
METADATA_KEY = "blendhouse"
#: the key cells saved while the project was called duckduck carry (the extension moves it when a notebook opens)
LEGACY_METADATA_KEY = "duckduck"


#: a cell whose rows live in its metadata, edited in the grid instead of written as pandas code
TABLE_LANGUAGE = "table"
#: a cell holding edits made in the grid as steps over a live DataFrame (compiled to DuckDB SQL by the extension)
EDITS_LANGUAGE = "edits"


def _numeric_column(rows: Any, index: int) -> bool:
    """A column is numeric when every value it has reads as a number (the grid's own rule, in toggle.js)."""
    seen = False
    for row in rows:
        value = row[index] if index < len(row) else None
        if value is None or value == "":
            continue
        try:
            float(value)
        except (TypeError, ValueError):
            return False
        seen = True
    return seen


def _py_value(value: Any, numeric: bool) -> str:
    """One grid cell as a Python literal: a number in a numeric column, None when empty, else text."""
    if value is None or value == "":
        return "None"
    if numeric:
        number = float(value)
        return repr(int(number) if number.is_integer() else number)
    return repr(str(value))


def table_code(name: str, columns: Any, rows: Any) -> str:
    """A table cell's metadata → the pandas that rebuilds it. The same frame the cell's "Show the code" writes,
    so what runs and what the code says are one thing."""
    names = [str(c) for c in (columns or [])]
    body = [list(r) if isinstance(r, (list, tuple)) else [r] for r in (rows or [])]
    numeric = [_numeric_column(body, i) for i in range(len(names))]
    lines = ",\n".join("    [" + ", ".join(_py_value(row[i] if i < len(row) else None, numeric[i])
                                           for i in range(len(names))) + "]" for row in body)
    data = "[\n" + lines + "\n]" if body else "[]"
    return f"{name} = pd.DataFrame({data}, columns=[{', '.join(repr(c) for c in names)}])\n{name}"


def from_metadata(code: str, cell_meta: Optional[Dict[str, Any]]) -> str:
    """A cell made SQL by its metadata (the switch keeps only the SQL in the cell) → the cell as ``%%sql`` code;
    a table cell → the pandas that rebuilds its rows; anything else as it is. JupyterLab sends a cell's metadata
    with its execution (``cell_meta``)."""
    options = (cell_meta or {}).get(METADATA_KEY)
    if options is None:
        options = (cell_meta or {}).get(LEGACY_METADATA_KEY)
    if isinstance(options, dict) and options.get("language") == TABLE_LANGUAGE:
        name = options.get("name")
        name = name if isinstance(name, str) and _NAME.match(name) else DEFAULT_NAME
        return table_code(name, options.get("columns"), options.get("rows"))
    if isinstance(options, dict) and options.get("language") == EDITS_LANGUAGE:
        # edits recorded in the grid: the extension compiled them to DuckDB SQL over the source DataFrame (by
        # name), kept in the metadata next to the steps; the cell's own text is only a one-line summary
        name = options.get("name") if isinstance(options.get("name"), str) and _NAME.match(options["name"]) else None
        sql = options.get("sql")
        if not isinstance(sql, str) or not sql.strip():
            return "raise RuntimeError('this edits cell has no SQL — open ✎ Edit and save it again')"
        return header_for(name) + "\n" + sql
    if not isinstance(options, dict) or options.get("language") != "sql":
        return code
    lines = code.splitlines()
    if any(line.startswith(HEADER) for line in lines[:1]):
        return code  # written as %%sql already
    name = options.get("name") if isinstance(options.get("name"), str) and _NAME.match(options["name"]) else None
    header = header_for(name, "blendhouse" if options.get("engine") == "blendhouse" else "spark")
    if isinstance(options.get("show"), int) and options["show"] != DEFAULT_SHOW:
        header += f" --show {options['show']}"
    return header + "\n" + code


def header_for(name: Optional[str] = None, engine: str = "spark") -> str:
    """The ``%%sql`` line for a DataFrame name and an engine (``spark`` | ``blendhouse``)."""
    parts = [HEADER] + ([name] if name and name != DEFAULT_NAME else [])
    if engine == "blendhouse":
        parts.append("--blendhouse")
    return " ".join(parts)


def _frame_cell(value: Any) -> Any:
    """One pandas value coerced for the result JSON: scalars kept, NaN/NaT → None, dict/list/array → JSON text."""
    import json as _json

    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return None if isinstance(value, float) and value != value else value  # NaN
    if isinstance(value, str):
        return value[:2000]
    try:
        import numpy as _np

        if isinstance(value, _np.generic):
            value = value.item()
            if isinstance(value, float) and value != value:
                return None
            if isinstance(value, (bool, int, float)):
                return value
            if isinstance(value, str):
                return value[:2000]
        elif isinstance(value, _np.ndarray):
            value = value.tolist()
    except Exception:  # noqa: BLE001 — numpy optional / an odd value
        pass
    if isinstance(value, (dict, list, tuple)):
        return _json.dumps(value, default=str)[:2000]
    try:
        import pandas as _pd

        if _pd.isna(value):  # a scalar NaT / NA
            return None
    except Exception:  # noqa: BLE001 — not a scalar pandas can test, or pandas missing
        pass
    return str(value)[:2000]


def frame_result(frame: Any, options: Dict[str, Any]) -> Dict[str, Any]:
    """A pandas DataFrame + a parsed ``%%sql`` header → the dict ``render`` shows. This is the local DuckDB
    kernel's counterpart of the Spark session's printed ``MARK…END`` (``engine`` ``"duckdb"`` → ``duck.sql``)."""
    name = options.get("name") or DEFAULT_NAME
    show = int(options.get("show", DEFAULT_SHOW))
    columns = [[str(c), str(dt)] for c, dt in zip(list(frame.columns), list(frame.dtypes))]
    rows: List[List[Any]] = []
    if show and columns:
        head = frame.head(show + 1)
        rows = [[_frame_cell(v) for v in row] for row in head.itertuples(index=False, name=None)]
    from . import charting

    return {"name": name, "engine": "duckdb", "columns": columns, "rows": rows[:show],
            "more": len(rows) > show, "show": show, "views": list(options.get("views") or []),
            "frame": charting.keep(frame), "total": int(len(frame)), "hints": list(options.get("hints") or [])}


def dataframe_display(frame: Any, rows: int = 200) -> Optional[Dict[str, str]]:
    """A pandas DataFrame shown in the kernel → the same HTML table + toolbar (Expand / Chart / CSV / Excel / Edit)
    that SQL-cell results get, instead of pandas' plain repr. Returns ``None`` for anything that isn't a
    DataFrame with columns, so the caller keeps pandas' own ``_repr_html_`` (never raises — display must not fail)."""
    try:
        columns = [[str(c), str(dt)] for c, dt in zip(list(frame.columns), list(frame.dtypes))]
    except Exception:  # noqa: BLE001 — not a DataFrame-shaped object
        return None
    if not columns:
        return None
    try:
        total = int(len(frame))
        head = frame.head(rows)
        data = [[_frame_cell(v) for v in row] for row in head.itertuples(index=False, name=None)]
    except Exception:  # noqa: BLE001 — an odd frame (object columns, a broken __len__…): leave it to pandas
        return None
    from . import charting

    return render({"name": DEFAULT_NAME, "columns": columns, "rows": data, "show": len(data),
                   "more": total > len(data), "total": total, "plain": True, "frame": charting.keep(frame)})


__all__ = ["DEFAULT_NAME", "END", "HEADER", "MARK", "METADATA_KEY", "SqlCellError", "dataframe_display",
           "frame_result", "from_metadata", "header_for", "parse_header", "render", "session_code", "split_cell",
           "split_output"]
