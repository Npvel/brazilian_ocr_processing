# -*- coding: utf-8 -*-
"""
words_recovery.py — Stage-1 add-on, ON by default (user decision 2026-11-12): recover what the reciTAL
extraction lost, from the OCR words layer (`GET /files/{id}/words/`: every recognized word of every
page + its box; reciTAL confirmed `/production/files/{id}/words/` on 2026-11-05).

Pluggable by design (user decision 2026-11-04). The layer can still be missing (fetch failed, already
deleted after validation), so nothing in the pipeline depends on this module:
    * structure_ocr.process(data)              -> this module is never called; output unchanged
    * structure_ocr.process(data, words=words) -> recover(...) runs once, at the end of Stage 1
    * delete this file                         -> structure_ocr's guarded import turns it off
Every recovered item carries its provenance, so it can be audited, styled or filtered out later:
    cell  `source: "ocr_words"`        row  `source: "ocr_words"`        label  `label_source: "ocr_words"`

Why it is needed: the extraction (values + groups) misses ~8% of the figures printed in the
statement tables (1,024 of 12,568 on the 22-PDF corpus, up to 19% of a page), while the words
layer has all of them, with boxes identical to the extracted value boxes. Three kinds of loss:
  1. CELL  — a row is there but one of its figures is not (Raízen p26: the Consolidado closing
             cash 21.721.393 / 14.819.906; ALUBAR p10: the Consolidado column on ~17 lines).
  2. LINE  — the whole printed line is missing (Guabi p1: the four liability subtotals
             177.359 / 20.973 / 192.927 / 391.259 -> the balance did not close).
  3. LABEL — the figures are there, the name is not (RECONTEC p13: "Lucro líquido antes do
             imposto de renda e contribuição social" 63.964 / 65.095 came out unnamed).

What it NEVER does: change an existing figure or name; add a figure outside the page's
column grid (every recovered figure sits in a column the extraction itself populated — >= 3 figures,
or a column of a Stage-1 header zone, printed in the table header, whatever its count, or a column
step 2c'' found printed under its N / N-1 header item with no extracted figure at all — and takes
that column's period); put a second figure into a column a row already fills; add a figure at
the spot of an extracted one. The only structural edit: a figure-less name line absorbed into
the line it continues (the printed name wrapped — same rule as Stage-1 step 4b), its text kept
in `label_parts`.

The one place where it sets a PERIOD — Stage-1 step 2c'' `apply_header_periods` (2026-11-12, audit of
agent 6051): outside the header zones, a figure takes the period its column's printed header proves
(«2025 | 2024», «30/06/2025 | 31/12/2024», «01/01/2025 à 30/06/2025», «B-31/12/2023 | C-30/09/2024»),
whatever the provider tag; `period_src` keeps the tag, `period_header` the header text. It runs right
after the zones, before the recovery, so the recovery grid inherits the right periods. Same pluggability:
no words layer / no module -> the step does not run.
"""
import re
import statistics
from collections import Counter, defaultdict

# Numbers as printed in BR statements: 1.234 / (1.234.567) / 1.234,56 / 12 / (12) / -80.218.
_BR_AMOUNT = re.compile(r"^[\(\[]?[-−–]?\s?(?:\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?|\d{1,3}(?:,\d{1,2})?)[\)\]]?$")
# US-style documents (number_format == "US": 193,081 / (1,234.5)); build_output rewrites them.
_US_AMOUNT = re.compile(r"^[\(\[]?[-−–]?\s?(?:\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d{1,3}(?:\.\d{1,2})?)[\)\]]?$")
_CODE = re.compile(r"^\d{1,2}(?:\.\d{1,3})+$")          # CVM/B3 row code: 1.01 / 2.02.01 / 6.01.02.01

COLUMN_GAP = 0.02          # x_max gap between two right-aligned columns (= Step 2c PERIOD_GRID_BAND_GAP)
COLUMN_MIN_CELLS = 3       # a column = >= 3 extracted figures with the same right edge
COLUMN_MIN_PURITY = 0.9    # the column's extracted figures agree on ONE period
COLUMN_MARGIN = 0.006      # right-edge jitter of a right-aligned figure around its column
SMALL_COLUMN_SHARE = 0.3   # a column of small figures (holding company: 8 / 6 / 14) admits 1-digit ones
ZONE_MARGIN_PITCHES = 1.5  # recovered figures stay inside the page's table zone (rows' y-extent)
LABEL_GAP = 0.03           # a wider horizontal gap separates label | note-ref | code columns
LABEL_MIN_LETTERS = 3      # recovered label must carry >= 3 letters
WRAP_MAX_PITCHES = 1.6     # a wrapped name continues on the adjacent visual line
LINE_MIN_DIGITS = 3        # a lost line with ONE figure needs a real amount, not '5' of "Acima de 5 anos"


def _yc(b):
    return (b["y_min"] + b["y_max"]) / 2.0


def _xc(b):
    return (b["x_min"] + b["x_max"]) / 2.0


def _inside(px, py, b):
    return b["x_min"] <= px <= b["x_max"] and b["y_min"] <= py <= b["y_max"]


def _same_spot(a, b):
    """The two boxes are the same printed item: the centre of one lies inside the other. A mere
    touch is NOT enough — boxes of adjacent lines overlap by a hair on dense pages (1Q26 p26:
    the name box of line k reached the words of line k+1)."""
    return _inside(_xc(a), _yc(a), b) or _inside(_xc(b), _yc(b), a)


def _union(a, b):
    if a is None:
        return b
    if b is None:
        return a
    return {"x_min": min(a["x_min"], b["x_min"]), "x_max": max(a["x_max"], b["x_max"]),
            "y_min": min(a["y_min"], b["y_min"]), "y_max": max(a["y_max"], b["y_max"])}


def _digits(w):
    return len(re.sub(r"\D", "", w or ""))


def _balanced(w):
    """Both parentheses/brackets or none: '(9' of a '(9 meses)' header is not a figure."""
    return (w[:1] in "([") == (w[-1:] in ")]")


def is_figure(word, number_format="BR"):
    w = (word or "").strip()
    rx = _US_AMOUNT if number_format == "US" else _BR_AMOUNT
    return bool(w) and bool(rx.match(w)) and _balanced(w)


def _note_like(values):
    """A column of note references ('21', '8', '22'), not of amounts: 1-2 digit bare integers."""
    vals = [v.strip() for v in values]
    return bool(vals) and sum(1 for v in vals if re.fullmatch(r"\d{1,2}", v)) >= 0.8 * len(vals)


def _is_continuation(text):
    """A name fragment that continues the line above: lowercase start ('da contribuição social')
    or a bare parenthetical ('(Notas 11.2 e 17.4)')."""
    t = text.strip()
    first = next((ch for ch in t if ch.isalpha()), "")
    return first.islower() or t.startswith("(")


# --------------------------------------------------------------------------- page model
class _Page:
    """Geometry of one page: rows, panels, column grid per panel, tokens."""

    def __init__(self, S, page, rows, tokens, tol, panels, pitch, number_format, zones=None, header_cols=None):
        self.S, self.page, self.rows, self.tol, self.panels, self.pitch = S, page, rows, tol, panels, pitch
        self.tokens = [t for t in tokens if t.get("coordinates") and (t.get("word") or "").strip()]
        self.number_format = number_format
        self.zones = zones
        self.header_cols = header_cols
        self.figures = [a for r in rows for a in r["amounts"]]
        self.name_boxes = []
        for r in rows:
            if r.get("label") and r.get("name_box") and r.get("name_x_min") is not None:
                lo, hi = r["name_box"]
                self.name_boxes.append({"x_min": r["name_x_min"], "x_max": r.get("name_x_max") or r["name_x_min"],
                                        "y_min": lo, "y_max": hi})
        ys = [S.row_ref_y(r) for r in rows if S.row_ref_y(r) is not None]
        m = ZONE_MARGIN_PITCHES * pitch
        self.zone = (min(ys) - m, max(ys) + m) if ys else None
        self.columns = self._grid()

    def panel(self, x):
        return self.S.panel_of(self.page, x, self.panels)

    def _grid(self):
        """(panel) -> [column {lo, hi, period, small}] from the extracted figures' right edges, plus the
        columns of the Stage-1 header zones (step 2c'): a column the table header prints is a column
        even when the extraction left it almost empty (Cibra p7, audit 2026-11-05 M3: the Consolidado
        2024 column of the liabilities held 1-2 extracted figures -> 'off grid', never recovered); a
        zone column takes the zone's period. Plus the columns of step 2c'' (`header_cols`): a printed N /
        N-1 column the extraction lost ENTIRELY, found in the words under its header item (COBASI DFP
        forms: the 2023 column, 0 of 127 figures extracted) — valid only inside its table (y_lo..y_hi)."""
        by_panel = defaultdict(list)
        for a in self.figures:
            if is_figure(a["value"], self.number_format):     # not 'I' / '-' / '(9' / 'meses)'
                by_panel[self.panel(_xc(a["loc"]))].append(a)
        grid = {}
        for pa, figs in by_panel.items():
            figs.sort(key=lambda a: a["loc"]["x_max"])
            bands = []
            for a in figs:
                x = a["loc"]["x_max"]
                if bands and x - bands[-1][-1]["loc"]["x_max"] <= COLUMN_GAP:
                    bands[-1].append(a)
                else:
                    bands.append([a])
            cols = []
            for b in bands:
                if len(b) < COLUMN_MIN_CELLS or _note_like([a["value"] for a in b]):
                    continue
                cnt = Counter(a["period"] for a in b)
                per, n = cnt.most_common(1)[0]
                cols.append({"lo": b[0]["loc"]["x_max"], "hi": b[-1]["loc"]["x_max"],
                             "period": per if n / len(b) >= COLUMN_MIN_PURITY else None,
                             "small": sum(1 for a in b if _digits(a["value"]) <= 2) >= SMALL_COLUMN_SHARE * len(b)})
            grid[pa] = cols
        for (pg, pa), rec in ((self.zones or {}).get("table") or {}).items():
            if pg != self.page:
                continue
            cols = grid.setdefault(pa, [])
            for z in rec["zones"]:
                hit = [c for c in cols if c["lo"] - COLUMN_MARGIN <= z["xmax"] <= c["hi"] + COLUMN_MARGIN]
                for c in hit:
                    c["period"] = z["period"]
                if not hit:
                    cols.append({"lo": z["lo"], "hi": z["hi"], "period": z["period"], "small": False, "zone": True})
            cols.sort(key=lambda c: c["lo"])
        for (pg, pa), hcols in (self.header_cols or {}).items():
            if pg != self.page:
                continue
            cols = grid.setdefault(pa, [])
            for h in hcols:
                # a column of the extraction / a zone already there wins; two header columns at the same x
                # belong to two tables stacked on the page (1Q26 p34) and are kept apart by their y-range
                if any(_cols_match(cc, h) for cc in cols if "y_lo" not in cc):
                    continue
                cols.append({"lo": h["lo"], "hi": h["hi"], "period": h["period"], "small": h["small"],
                             "header": True, "y_lo": h["y_lo"], "y_hi": h["y_hi"], "text": h.get("text")})
            cols.sort(key=lambda c: c["lo"])
        return grid

    def grid_of(self, pa):
        return self.columns.get(pa, [])

    def column_of(self, x_max, pa, y=None):
        for i, c in enumerate(self.grid_of(pa)):
            if "y_lo" in c and (y is None or not c["y_lo"] < y < c["y_hi"]):
                continue                     # a 2c'' header column holds only inside its own table
            if c["lo"] - COLUMN_MARGIN <= x_max <= c["hi"] + COLUMN_MARGIN:
                return i
        return None

    def known(self, box):
        """The extraction already has a figure at this spot -> never add it again."""
        return any(_same_spot(box, a["loc"]) for a in self.figures)

    def in_name(self, box):
        return any(_same_spot(box, nb) for nb in self.name_boxes)

    def panel_x_range(self, pa):
        edges = self.panels.get(self.page)
        if not edges:
            return 0.0, 1.01
        lo = edges[pa] - 0.01
        hi = edges[pa + 1] - 0.01 if pa + 1 < len(edges) else 1.01
        return lo, hi

    def free_text(self, y, x_lo, x_hi):
        """Label words on one visual line between x_lo and x_hi: not an extracted figure, not part
        of an extracted name. -> (text, code, box) or (None, None, None)."""
        t = self.tol(self.page)
        toks = sorted((tk for tk in self.tokens
                       if abs(_yc(tk["coordinates"]) - y) <= t
                       and tk["coordinates"]["x_min"] >= x_lo and tk["coordinates"]["x_max"] <= x_hi
                       and not self.in_name(tk["coordinates"]) and not self.known(tk["coordinates"])),
                      key=lambda tk: tk["coordinates"]["x_min"])
        if not toks:
            return None, None, None
        clusters = [[toks[0]]]
        for tk in toks[1:]:
            if tk["coordinates"]["x_min"] - clusters[-1][-1]["coordinates"]["x_max"] > LABEL_GAP:
                clusters.append([tk])
            else:
                clusters[-1].append(tk)

        def letters(cl):
            return sum(ch.isalpha() for tk in cl for ch in tk["word"])
        best = max(clusters, key=letters)
        if letters(best) < LABEL_MIN_LETTERS:
            return None, None, None
        code = None
        for cl in clusters:
            if cl is best:
                break
            if len(cl) == 1 and _CODE.match(cl[0]["word"].strip()):
                code = cl[0]["word"].strip()
        box = None
        for tk in best:
            box = _union(box, tk["coordinates"])
        return " ".join(tk["word"].strip() for tk in best), code, box

    def _adjacent_text(self, y, direction, x_lo, x_hi):
        """Free text on the nearest visual line above (direction -1) / below (+1), within reach."""
        t, lim = self.tol(self.page), WRAP_MAX_PITCHES * self.pitch
        ys = [_yc(tk["coordinates"]) for tk in self.tokens
              if 0.6 * t < direction * (_yc(tk["coordinates"]) - y) <= lim
              and tk["coordinates"]["x_min"] >= x_lo and tk["coordinates"]["x_max"] <= x_hi]
        if not ys:
            return None, None, None
        yy = min(ys) if direction > 0 else max(ys)
        return self.free_text(yy, x_lo, x_hi)

    def line_label(self, y, pa, x_hi, name_only):
        """Label of a figures line = free text left of its first figure. A wrapped printed name is
        completed: a continuation fragment takes the line above (a figure-less name row of the
        extraction, absorbed, or free text); a name ending with a connector takes the lowercase
        line below. -> None or {text, code, box, parts, absorbed}."""
        x_lo, _ = self.panel_x_range(pa)
        text, code, box = self.free_text(y, x_lo, x_hi)
        if text is None:
            return None
        parts, absorbed = [text], []
        lim = WRAP_MAX_PITCHES * self.pitch
        if _is_continuation(text):
            above = [r for r in name_only if 0 < y - r["name_y"] <= lim]
            if above:
                a = max(above, key=lambda r: r["name_y"])
                parts.insert(0, a["label"])
                absorbed.append(a)
                code = code or a.get("code")
            else:
                head, code2, box2 = self._adjacent_text(y, -1, x_lo, x_hi)
                if head is not None:
                    parts.insert(0, head)
                    code, box = code or code2, _union(box, box2)
        if self.S._WRAP_CONNECTOR.search(parts[-1]):
            below = [r for r in name_only if 0 < r["name_y"] - y <= lim and r not in absorbed
                     and _is_continuation(r["label"])]
            if below:
                b = min(below, key=lambda r: r["name_y"])
                parts.append(b["label"])
                absorbed.append(b)
            else:
                tail, _c, box2 = self._adjacent_text(y, +1, x_lo, x_hi)
                if tail is not None and _is_continuation(tail):
                    parts.append(tail)
                    box = _union(box, box2)
        return {"text": " ".join(p.strip() for p in parts), "code": code, "box": box,
                "parts": parts if len(parts) > 1 else None, "absorbed": absorbed}


# --------------------------------------------------------------------------- recovery
def _cols_match(a, b):
    return a["lo"] - COLUMN_MARGIN <= b["hi"] + COLUMN_MARGIN and b["lo"] - COLUMN_MARGIN <= a["hi"] + COLUMN_MARGIN


def _borrow_columns(P, Q):
    """A statement continued on the next page with one of its columns lost there ENTIRELY has no
    column of its own on that page to recover into (serasa 92644954 p4: the DRE tail kept only the
    2023 column, the 2024 one — net income 3.213 — is in the words only). Take the column from the
    adjacent page Q when both pages print the same statement in the same layout: same statement
    rows, and EVERY column of P is a column of Q at the same x with the same period (P's grid is
    Q's grid minus the lost column). Note tables of neighbouring pages that merely share one
    column x are never mixed (their periods differ: book / fair value, cost / depreciation).
    Returns the number of columns borrowed."""
    if not ({r["statement"] for r in P.rows if r.get("label")} & {r["statement"] for r in Q.rows if r.get("label")}):
        return 0
    n = 0
    for pa, qcols in Q.columns.items():
        pcols = P.columns.get(pa, [])
        if not pcols or not all(p["period"] and any(_cols_match(p, q) and q["period"] == p["period"]
                                                    for q in qcols)
                                for p in pcols):
            continue
        for q in qcols:
            if q.get("borrowed") or q.get("header") or q["period"] is None or any(_cols_match(p, q) for p in pcols):
                continue
            pcols.append(dict(q, borrowed=True))
            n += 1
        P.columns[pa] = pcols
    return n


def _borrow_columns_top_block(P, Q):
    """The statement of the previous page Q continued at the TOP of page P, with a column lost there
    entirely, while a table of another layout follows lower on P — _borrow_columns refuses (P's grid is not Q's
    grid). Audit 2026-11-12, F2, Serasa_25 p3: the DRE tail (DIVIDENDOS / RESULTADO LIQUIDO / GIR DA ATIVIDADE)
    came with its N column only — the N-1 column of p2 lost there — and the «Necessidade de capital de giro»
    analysis below has its own N-1 column (x 0.686). The top block = P's rows from the top that carry the
    statement Q's last named row carries, adjacent lines (<= 2 pitches apart). Every figure of the block must
    stand in a column of Q with its own period; Q's other columns are added to P's grid, valid only inside the
    block (y_lo..y_hi, like the columns of step 2c''). Single-panel pages only. Returns the number added."""
    if P.page in (P.panels or {}) or Q.page in (Q.panels or {}):
        return 0
    S = P.S
    q_named = [r for r in Q.rows if r.get("label")]
    if not q_named:
        return 0
    stmt = max(q_named, key=S.row_ref_y)["statement"]
    block = []
    for r in sorted(P.rows, key=S.row_ref_y):
        if r["statement"] != stmt:
            break
        if block and S.row_ref_y(r) - S.row_ref_y(block[-1]) > 2 * P.pitch:
            break
        block.append(r)
    figs = [a for r in block for a in r["amounts"] if is_figure(a["value"], P.number_format)]
    qcols = [q for q in Q.columns.get(0, []) if q.get("period") and not (q.get("borrowed") or q.get("header")
                                                                        or "y_lo" in q)]
    if not figs or not qcols:
        return 0
    used = set()
    for a in figs:
        hit = [i for i, q in enumerate(qcols)
               if q["lo"] - COLUMN_MARGIN <= a["loc"]["x_max"] <= q["hi"] + COLUMN_MARGIN]
        if len(hit) != 1 or qcols[hit[0]]["period"] != a["period"]:
            return 0                     # the block does not print Q's layout: nothing borrowed
        used.add(hit[0])
    y_lo = S.row_ref_y(block[0]) - P.pitch
    y_hi = S.row_ref_y(block[-1]) + P.pitch
    pcols = P.columns.setdefault(0, [])
    n = 0
    for i, q in enumerate(qcols):
        if i in used or any(_cols_match(p, q) for p in pcols if "y_lo" not in p):
            continue
        pcols.append(dict(q, borrowed=True, y_lo=y_lo, y_hi=y_hi))
        n += 1
    pcols.sort(key=lambda c: c["lo"])
    return n


def _apply_label(row, lab, y, c):
    row["label"] = lab["text"]
    row["label_source"] = "ocr_words"
    box = lab["box"]
    for a in lab["absorbed"]:
        if a.get("name_box") and a.get("name_x_min") is not None:
            lo, hi = a["name_box"]
            box = _union(box, {"x_min": a["name_x_min"], "x_max": a.get("name_x_max") or a["name_x_min"],
                               "y_min": lo, "y_max": hi})
    row["name_x_min"], row["name_x_max"] = box["x_min"], box["x_max"]
    row["name_y"] = y
    row["name_box"] = (box["y_min"], box["y_max"])
    if lab["code"] and not row.get("code"):
        row["code"] = lab["code"]
    if lab["parts"]:
        row["label_parts"] = lab["parts"]
        row["label_wrapped"] = "W"
        c["labels_wrapped"] += 1


def recover(rows, words, report, S, number_format="BR", zones=None, header_cols=None, serasa=False):
    """
    Recover lost cells, lost lines and lost labels of the Stage-1 `rows` (in place) from the
    OCR words layer `words` (list per page of {word, coordinates}). `S` = the structure_ocr
    module (geometry helpers: tolerance, panels, statement routing). `zones` = Stage-1 header zones
    (step 2c', optional): their columns join the page grid; `header_cols` = the lost columns step 2c''
    found under their printed header (apply_header_periods()["cols"], optional) join it too.
    `serasa` = a Serasa Experian report: a recovered line at the top of a page continues the DRE the
    previous page left open (the routing rule of Stage-1 step 2b, F1). Counters -> report["words"].
    """
    c = report.setdefault("words", Counter())
    if not words:
        c["skipped_no_words"] += 1
        return
    tol = S.make_row_tol(rows)
    panels = S.build_panels(rows, tol)
    pitch, doc_pitch = S.page_line_pitch(rows)
    by_page = defaultdict(list)
    for r in rows:
        if r.get("y") is not None and r.get("page_nb") is not None:
            by_page[r["page_nb"]].append(r)

    pages = {}
    for page in sorted(by_page):
        if 1 <= page <= len(words):
            P = _Page(S, page, by_page[page], words[page - 1] or [], tol, panels,
                      pitch.get(page, doc_pitch), number_format, zones, header_cols)
            if P.zone is not None:
                pages[page] = P
    for page, P in pages.items():
        for nb in (page - 1, page + 1):
            if nb in pages:
                c["columns_borrowed"] += _borrow_columns(P, pages[nb])
    for page, P in pages.items():
        # the statement of the previous page continued at the top of this one, a lost column of it (F2)
        if page - 1 in pages:
            n = _borrow_columns_top_block(P, pages[page - 1])
            if n:
                c["columns_borrowed_top_block"] += n

    new_rows, absorbed_ids = [], set()
    for page, P in pages.items():
        prow = by_page[page]
        t = tol(page)

        def name_only_rows(pa):
            return [r for r in prow if r.get("label") and not r["amounts"] and r.get("name_y") is not None
                    and id(r) not in absorbed_ids and S.row_panel(r, panels) == pa]

        # 1) every figure word of the page grid that the extraction does not have
        lost = []
        for tk in P.tokens:
            b = tk["coordinates"]
            w = tk["word"].strip()
            if not is_figure(w, number_format) or P.known(b) or P.in_name(b):
                continue
            if not (P.zone[0] <= _yc(b) <= P.zone[1]):
                continue
            pa = P.panel(_xc(b))
            col = P.column_of(b["x_max"], pa, _yc(b))
            if col is None:
                c["skip_off_grid"] += 1
                continue
            column = P.grid_of(pa)[col]
            if column["period"] is None:
                c["skip_column_without_period"] += 1
                continue
            if not column["small"] and w != "0" and (_digits(w) == 1 or re.fullmatch(r"\d{2}", w)):
                # in a column of large figures: a dash the OCR read as '1', a footnote marker
                # '(2)', a bare date / note number ('31', '12'). '(27)' / '-45' are kept, and so is a
                # printed zero '0' (CVM forms print 0, never a dash: COBASI 2023 column, 12 zeros).
                c["skip_small_in_large_column"] += 1
                continue
            lost.append({"value": w, "period": column["period"], "loc": dict(b), "src": "ocr_words",
                         "_panel": pa, "_col": col})
            if column.get("header") and column.get("text"):
                # a column step 2c'' found under its printed header item: that header proves the period
                lost[-1]["period_proof"] = column["text"]

        # 2) CELL: the figure's visual line carries a row of its panel -> into that row
        orphans = []
        for f in lost:
            line = [r for r in prow if S.row_ref_y(r) is not None and not r.get("non_figure_line")
                    and abs(S.row_ref_y(r) - _yc(f["loc"])) <= t
                    and S.row_panel(r, panels) == f["_panel"]]
            if not line:
                orphans.append(f)
                continue
            r = min(line, key=lambda r: (abs(S.row_ref_y(r) - _yc(f["loc"])), r.get("label") is None))
            if any(P.column_of(a["loc"]["x_max"], f["_panel"], _yc(a["loc"])) == f["_col"] for a in r["amounts"]):
                c["skip_column_filled"] += 1
                continue
            r["amounts"].append({k: v for k, v in f.items() if not k.startswith("_")})
            c["cells_added"] += 1

        # 3) LINE: figures of a line the extraction lost entirely -> one new row per line
        by_panel = defaultdict(list)
        for f in orphans:
            by_panel[f["_panel"]].append(f)
        for pa, figs in by_panel.items():
            figs.sort(key=lambda f: _yc(f["loc"]))
            clusters = []
            for f in figs:
                last = clusters[-1] if clusters else None
                if (last is not None and _yc(f["loc"]) - _yc(last[0]["loc"]) <= t
                        and all(g["_col"] != f["_col"] for g in last)):
                    last.append(f)
                else:
                    clusters.append([f])
            for cl in clusters:
                cy = statistics.median(_yc(f["loc"]) for f in cl)
                lab = P.line_label(cy, pa, min(f["loc"]["x_min"] for f in cl) - 0.003, name_only_rows(pa))
                if len(cl) < 2 and (lab is None or _digits(cl[0]["value"]) < LINE_MIN_DIGITS):
                    c["skip_lone_figure"] += 1          # one figure: too little evidence of a line
                    continue
                stmt = S._statement_for_orphan(page, cl[0]["loc"], panels, prow, pitch.get(page, doc_pitch),
                                               by_page.get(page - 1, []), serasa)
                if stmt is None:
                    c["skip_no_statement"] += 1
                    continue
                row = {"statement": stmt, "page_nb": page, "label": None, "y": cy,
                       "name_x_max": None, "name_x_min": None, "name_y": None, "name_box": None,
                       "amounts": [{k: v for k, v in f.items() if not k.startswith("_")} for f in cl],
                       "code": None, "source": "ocr_words"}
                if lab is not None:
                    _apply_label(row, lab, cy, c)
                    absorbed_ids.update(id(a) for a in lab["absorbed"])
                new_rows.append(row)
                c["rows_added"] += 1
                c["cells_added_in_new_rows"] += len(cl)

        # 4) LABEL: an unnamed row whose name is printed on its line
        for r in prow:
            if (r.get("label") is not None or not r["amounts"] or r.get("non_figure_line")
                    or id(r) in absorbed_ids):
                continue
            pa = S.row_panel(r, panels)
            y = S.row_ref_y(r)
            lab = P.line_label(y, pa, min(a["loc"]["x_min"] for a in r["amounts"]) - 0.003, name_only_rows(pa))
            if lab is None:
                continue
            _apply_label(r, lab, y, c)
            absorbed_ids.update(id(a) for a in lab["absorbed"])
            c["labels_added"] += 1

    if absorbed_ids:
        c["name_rows_absorbed"] += len(absorbed_ids)
        rows[:] = [r for r in rows if id(r) not in absorbed_ids]
    rows.extend(new_rows)


# --------------------------------------------------------------------------- metadata
_SERASA_MONTHS = re.compile(r"COMPREENDE\s+(\d{1,2})\s+MES", re.IGNORECASE)


def recover_metadata(metadata, words, report):
    """DURATION the extraction did not return, from the words: Serasa states the length of the
    income-statement period only in its «Observações» («A DEMONSTRACAO DE RESULTADOS COMPREENDE 09
    MES(ES)», serasa2 p4). Fills metadata["DURATION"] only when it is missing / empty."""
    c = report.setdefault("words", Counter())
    du = metadata.get("DURATION")
    if not words or (du and du.get("value")):
        return
    for pi, page in enumerate(words):
        text = " ".join((t.get("word") or "") for t in page or [])
        m = _SERASA_MONTHS.search(text)
        if m:
            n = int(m.group(1))
            metadata["DURATION"] = {"value": f"{n:02d} meses", "raw": m.group(0), "page_nb": pi + 1,
                                    "confidence": None, "normalized_months": n, "source": "ocr_words"}
            c["metadata_duration"] += 1
            return


# --------------------------------------------------------------------------- step 2c'': header periods
# The period of a figure is a property of its COLUMN, and every primary statement prints it in the table
# header: «2025 | 2024», «Trimestre Atual 30/06/2025 | Exercício Anterior 31/12/2024» (ITR balance),
# «01/01/2025 à 30/06/2025» (ITR DRE / DFC), «B-31/12/2023 | C-30/09/2024» (Serasa). Agent 6051
# (AMOUNT_N-1 made a primary label of ONLY_AMOUNT: every figure its own subgroup) tags every figure on its
# own, without binding it to the column header; in tables of FOUR figure columns it loses the
# N | N-1 | N | N-1 alternation in the two inner columns, for runs of consecutive lines (audit 2026-11-12:
# ALUBAR p10 17 Consolidado 2025 figures tagged N-1, Cibra 11 Controladora 2023 tagged N + 8 Consolidado
# 2024 tagged N-1 — 37 of 38 errors in the inner columns; 0 errors on the 602 figures of 2-column tables).
# Only the Stage-1 header zones (step 2c': DFP pages with Controladora / Consolidado headers + CLOSING_DATE
# frames) corrected those tags — Step 2c ignores the singletons on purpose (S2 rejected 2026-11-05). This
# step reads the header itself: every figure OUTSIDE a zone whose column header prints its year / date
# takes the column's period (`period_src` = the provider tag, `period_header` = the header text). Measured
# before the change on the 5 documents of the 6051 series: 47 / 47 columns resolved right, 0 wrong.
# A header LINE counts only when its columns' periods include N and N-1 and alternate (no two adjacent
# columns with the same period — a «2024 | 2023 | 01/01/2023» restated balance keeps the old behaviour and
# step 2d); a header item over two columns, or two items over one column, resolves nothing.
_HDR_DATE = re.compile(r"(?<!\d)(\d{1,2})/(\d{1,2})/(\d{4})(?!\d)")
_HDR_YEAR = re.compile(r"^[\(\[]?((?:19|20)\d{2})[\)\]]?[*:.,;]?$")
# «Jun/25», «Dez/24», «Dezembro/2024» — a month name and its year (Braskem 4316809, manual test 2026-12-07 T1:
# «Jun/25 | Dez/24» over the balance, «Jun/25 | Jun/24» over the half-year DRE / DFC, read nowhere before)
_HDR_MONTH = re.compile(r"^[\(\[]?([A-Za-zÀ-ÿ]{3,9})\.?[/\-.]((?:19|20)?\d{2})[\)\]]?[*:.,;]?$")
_HDR_MONTHS = {"jan": 1, "janeiro": 1, "fev": 2, "fevereiro": 2, "mar": 3, "marco": 3, "março": 3, "abr": 4,
               "abril": 4, "mai": 5, "maio": 5, "jun": 6, "junho": 6, "jul": 7, "julho": 7, "ago": 8,
               "agosto": 8, "set": 9, "setembro": 9, "out": 10, "outubro": 10, "nov": 11, "novembro": 11,
               "dez": 12, "dezembro": 12}


def _month_year(word):
    """(year, month) of a «Jun/25» / «Dezembro/2024» header word, or None."""
    m = _HDR_MONTH.match((word or "").strip())
    if not m or m.group(1).lower() not in _HDR_MONTHS:
        return None
    y = int(m.group(2))
    return (y + 2000 if y < 100 else y, _HDR_MONTHS[m.group(1).lower()])


# Sub-period labels: a quarter «2ºTrim.2025» / «2T25» / «1Tri/23» / «4T24», a semester «1S25», n months «06M25»
# (user decision 2026-12-07, D1 — Braskem 4316809 p3: «2ºTrim.2025 | 2ºTrim.2024 | Jun/25 | Jun/24», the quarter
# next to the half-year; read nowhere before, so the header line was rejected and the words grid took the
# quarter column for N). Calendar months: quarter q = months 3q-2..3q, semester s = 6s-5..6s, «nnM» = 1..nn.
_HDR_QUARTER = re.compile(r"^[\(\[]?([1-4])\s*[ºo°ª]?\s*(?:t|tri|trim|trimestre)\.?\s*[/\-.]?\s*((?:19|20)?\d{2})"
                          r"[\)\]]?[*:.,;]?$", re.IGNORECASE)
_HDR_SEMESTER = re.compile(r"^[\(\[]?([12])\s*[ºo°ª]?\s*(?:s|sem|semestre)\.?\s*[/\-.]?\s*((?:19|20)?\d{2})"
                           r"[\)\]]?[*:.,;]?$", re.IGNORECASE)
_HDR_NMONTHS = re.compile(r"^[\(\[]?(\d{1,2})\s*m\s*((?:19|20)?\d{2})[\)\]]?[*:.,;]?$", re.IGNORECASE)
HEADER_SUB_GAP = 0.01   # «2º Trim. 2025» printed as 2-3 words: at most this apart (DUTRA «1° SEM | 2023»: 0.068)


def _sub_period(text):
    """(year, first month, last month) of a sub-period label, or None."""
    t = (text or "").strip()
    for rx, span in ((_HDR_QUARTER, 3), (_HDR_SEMESTER, 6)):
        m = rx.match(t)
        if m:
            k, y = int(m.group(1)), int(m.group(2))
            return (y + 2000 if y < 100 else y, span * (k - 1) + 1, span * k)
    m = _HDR_NMONTHS.match(t)
    if m and 1 <= int(m.group(1)) <= 12:
        y = int(m.group(2))
        return (y + 2000 if y < 100 else y, 1, int(m.group(1)))
    return None


def _sub_label(toks, i):
    """(item, words used) of a sub-period label starting at word i — one word, or 2-3 adjacent ones
    («2º Trim. 2025»: then its year is no year item of its own) — else (None, 0)."""
    for k in (3, 2, 1):
        part = toks[i:i + k]
        if len(part) < k or any(part[j + 1]["coordinates"]["x_min"] - part[j]["coordinates"]["x_max"] > HEADER_SUB_GAP
                                for j in range(k - 1)):
            continue
        sp = _sub_period("".join(t["word"].strip() for t in part))
        if sp:
            box = None
            for t in part:
                box = _union(box, t["coordinates"])
            return ({"kind": "sub", "year": sp[0], "m_start": sp[1], "m_end": sp[2], "box": box,
                     "text": " ".join(t["word"].strip() for t in part)}, k)
    return None, 0


def _ytd_months(closing, duration_range):
    """Months of the period N: the DURATION range, else the calendar year to the closing month. A fiscal year
    starting in another month (Raízen: April) only makes this SHORTER for a closing before December — then a
    quarter is no longer «shorter than N» and stays OTHER (nothing becomes AMOUNT_N-2 by mistake)."""
    if duration_range:
        (y1, m1, _d1), (y2, m2, _d2) = duration_range
        return (y2 - y1) * 12 + m2 - m1 + 1
    return closing[1]
_HDR_RANGE_JOIN = {"à", "a", "até", "ate", "-", "–", "—"}
_HDR_SENTENCE_WORD = re.compile(r"^[a-zà-ÿ][a-zà-ÿ]+[.,:;]?$")   # «de», «dezembro», «segue:» — not «à» / «a»


def _is_sentence_word(word):
    """A lowercase word of running text over the figure columns: the line is a sentence, not a header."""
    w = (word or "").strip()
    return bool(_HDR_SENTENCE_WORD.match(w)) and w.lower() not in _HDR_RANGE_JOIN
HEADER_LINE_TOL = 0.006        # y tolerance of one printed header line
HEADER_X_MARGIN = 0.012        # a header item stands over its column band (x-overlap with this margin)
HEADER_RANGE_GAP = 0.08        # «01/01/2025 à 30/06/2025»: the two dates of one range, at most this apart


def _shift_year(d, k):
    y, m, dd = d
    return (y + k, m, dd)


def _header_period(item, closing, duration_range):
    """'AMOUNT_N' / 'AMOUNT_N-1' / 'AMOUNT_N-2' / 'OTHER' of one header item ({kind, start, end | date | year}).

    AMOUNT_N-2 = the header PROVES a period that is neither N nor N-1: an older year-end / year («31/12/2022»
    next to «31/12/2024 | 31/12/2023» in every CVM DFP form; Serasa column A), an opening balance
    («01/01/2023 Reapresentado»), a sub-period of N / N-1 (an ITR quarter «01/04/2025 à 30/06/2025» next to the
    half-year of the DURATION) or any other period ending before the closing date. Such a column is never N
    or N-1 (audit 2026-11-12, COBASI DFP form: agent 6051 tagged the 2022 column N-1 — the whole exported N-1
    was 2022). OTHER = unclear, the provider tag stands: a date / year AFTER the closing date (an OCR misread
    or a subsequent event), a range LONGER than the DURATION ending with it (the metadata period may be the
    quarter)."""
    if item["kind"] == "range":
        if duration_range:
            span = (item["start"], item["end"])
            n1 = (_shift_year(duration_range[0], -1), _shift_year(duration_range[1], -1))
            if span == duration_range:
                return "AMOUNT_N"
            if span == n1:
                return "AMOUNT_N-1"
            for ref in (duration_range, n1):
                if span[1] == ref[1]:
                    # same end as N / N-1: a shorter range is a sub-period (quarter) -> provably other; a longer
                    # one may be the real period if the metadata caught the quarter -> unclear
                    return "AMOUNT_N-2" if span[0] > ref[0] else "OTHER"
            return "AMOUNT_N-2" if span[1] < duration_range[1] else "OTHER"
        item = {"kind": "date", "date": item["end"]}          # no period range in the metadata: by the end date
    if item["kind"] == "sub":
        # a quarter / semester / n-months label next to the year-to-date columns of the SAME header line (a date,
        # a month, a year — `mixed`): a period SHORTER than N ending by the closing date is a sub-period of N / N-1
        # -> AMOUNT_N-2, never exported (user decision 2026-12-07, D1: Braskem «2ºTrim.2025 | 2ºTrim.2024 | Jun/25
        # | Jun/24» — N / N-1 = the half-year). Otherwise OTHER, the tag stands: a header of such labels only (a
        # quarterly DRE «1T26 | 1T25», a release table) works as before, and a label as long as N («1S25» next to
        # «2024», Unipar p32) is no sub-period
        if item.get("mixed") and item["m_end"] - item["m_start"] + 1 < _ytd_months(closing, duration_range) \
                and (item["year"], item["m_end"]) <= (closing[0], closing[1]):
            return "AMOUNT_N-2"
        return "OTHER"
    if item["kind"] == "month":
        # «Jun/25» = the month of the closing date; compared as (year, month), so a February closing of a leap
        # year (29/02 against 28/02 one year earlier) is still the same month
        ym, cym = (item["year"], item["month"]), (closing[0], closing[1])
        if ym == cym:
            return "AMOUNT_N"
        if ym == (closing[0] - 1, closing[1]) or ym == (closing[0] - 1, 12):
            return "AMOUNT_N-1"      # the same month one year earlier, or the previous year-end (interim balance)
        return "AMOUNT_N-2" if ym < cym else "OTHER"
    if item["kind"] == "date":
        d = item["date"]
        if d == closing:
            return "AMOUNT_N"
        if d == _shift_year(closing, -1) or d == (closing[0] - 1, 12, 31):
            return "AMOUNT_N-1"      # the same day one year earlier, or the previous year-end (interim balance)
        return "AMOUNT_N-2" if d < closing else "OTHER"
    if item["year"] == closing[0]:
        return "AMOUNT_N"
    if item["year"] == closing[0] - 1:
        return "AMOUNT_N-1"
    return "AMOUNT_N-2" if item["year"] < closing[0] - 1 else "OTHER"


def _duration_range(metadata):
    dates = _HDR_DATE.findall(((metadata or {}).get("DURATION") or {}).get("value") or "")
    if len(dates) != 2:
        return None
    (d1, m1, y1), (d2, m2, y2) = dates
    return ((int(y1), int(m1), int(d1)), (int(y2), int(m2), int(d2)))


def _header_items(line_tokens):
    """The dated items of one printed header line: single dates, months («Jun/25»), years, ranges «d1 à d2»
    and sub-period labels («2ºTrim.2025», «2T25», «1S25», «06M25» — `mixed` when the line also prints one of
    the others: the year-to-date columns)."""
    toks = sorted(line_tokens, key=lambda t: t["coordinates"]["x_min"])
    items, i = [], 0
    while i < len(toks):
        w = toks[i]["word"].strip()
        b = toks[i]["coordinates"]
        sub, k = _sub_label(toks, i)
        if sub:
            items.append(sub)
            i += k
            continue
        m = _HDR_DATE.search(w)
        if m:
            d1 = (int(m.group(3)), int(m.group(2)), int(m.group(1)))
            # a range: date, connector, date on the same line, close together
            if i + 2 < len(toks) and toks[i + 1]["word"].strip().lower() in _HDR_RANGE_JOIN:
                w2 = toks[i + 2]["word"].strip()
                m2 = _HDR_DATE.search(w2)
                b2 = toks[i + 2]["coordinates"]
                if m2 and b2["x_min"] - b["x_max"] <= HEADER_RANGE_GAP:
                    d2 = (int(m2.group(3)), int(m2.group(2)), int(m2.group(1)))
                    items.append({"kind": "range", "start": d1, "end": d2, "box": _union(b, b2),
                                  "text": " ".join((w, toks[i + 1]["word"].strip(), w2))})
                    i += 3
                    continue
            items.append({"kind": "date", "date": d1, "box": b, "text": w})
        else:
            my = _HDR_YEAR.match(w)
            mo = None if my else _month_year(w)
            if my:
                items.append({"kind": "year", "year": int(my.group(1)), "box": b, "text": w})
            elif mo:
                items.append({"kind": "month", "year": mo[0], "month": mo[1], "box": b, "text": w})
        i += 1
    if any(it["kind"] != "sub" for it in items):
        for it in items:
            if it["kind"] == "sub":
                it["mixed"] = True
    return items


def _column_bands(figs):
    """Right-aligned figure columns of one panel (>= COLUMN_MIN_CELLS figures, not note references)."""
    figs = sorted(figs, key=lambda a: a["loc"]["x_max"])
    bands = []
    for a in figs:
        if bands and a["loc"]["x_max"] - bands[-1][-1]["loc"]["x_max"] <= COLUMN_GAP:
            bands[-1].append(a)
        else:
            bands.append([a])
    return [b for b in bands if len(b) >= COLUMN_MIN_CELLS and not _note_like([a["value"] for a in b])]


def _line_assignment(items, spans, closing, duration_range):
    """({band index: (period, header text)}, [item index over no band]) of one header line, or None when the
    line is not an unambiguous column header: its dated items (left to right, N-2 / OTHER ones aside) must
    include N and N-1 and alternate — checked on the HEADER, not on the bands, so a column the extraction left
    almost empty (Cibra p7 Consolidado 2024) or EMPTY (COBASI: the whole 2023 column of every DFP form) does not
    void the header — and every figure column must stand under exactly one item. The items over no band are
    the printed columns the extraction lost entirely: apply_header_periods hands them to the words grid."""
    periods = [_header_period(it, closing, duration_range) for it in items]
    seq = [p for p in periods if p in ("AMOUNT_N", "AMOUNT_N-1")]
    if "AMOUNT_N" not in seq or "AMOUNT_N-1" not in seq or any(p == q for p, q in zip(seq, seq[1:])):
        return None
    over = defaultdict(list)       # band -> items over it
    cover = defaultdict(list)      # item -> bands under it
    for k, it in enumerate(items):
        for j, (lo, hi) in enumerate(spans):
            if it["box"]["x_min"] <= hi + HEADER_X_MARGIN and it["box"]["x_max"] >= lo - HEADER_X_MARGIN:
                over[j].append(k)
                cover[k].append(j)
    assign = {}
    for j, ks in over.items():
        if len(ks) == 1 and len(cover[ks[0]]) == 1:
            assign[j] = (periods[ks[0]], items[ks[0]]["text"])
    if len(assign) != len(spans):
        # header items printed tight (Braskem 4316809 p3, manual test 2026-12-07 T1: «2ºTrim.2025» 0.646-0.716
        # and «2ºTrim.2024» 0.722-0.791, 0.006 apart: the column ending at 0.716 stood within the margin of both,
        # so the whole line was rejected) -> right-aligned figures under right-aligned items, matched by the
        # RIGHT EDGE, one item per column and one column per item
        assign = _right_edge_assignment(items, spans, periods)
        if assign is None:
            # the header must name EVERY figure column of its table: a «2024 | 2023» line over two columns of a
            # matrix of provision types (Nissan p38: Tributárias | Cível | Trabalhista | Consumidores | Total) is
            # not that table's header
            return None
    return assign, [k for k in range(len(items)) if not cover[k]]


def _right_edge_assignment(items, spans, periods):
    """{band index: (period, header text)} when every band's right edge has exactly ONE header item ending
    within HEADER_X_MARGIN of it and no item serves two bands, else None."""
    assign, used = {}, set()
    for j, (_lo, hi) in enumerate(spans):
        ks = [k for k, it in enumerate(items) if abs(it["box"]["x_max"] - hi) <= HEADER_X_MARGIN]
        if len(ks) != 1 or ks[0] in used:
            return None
        used.add(ks[0])
        assign[j] = (periods[ks[0]], items[ks[0]]["text"])
    return assign


def apply_header_periods(rows, words, metadata, report, S):
    """Step 2c'' (right after the header zones): the period of every figure OUTSIDE a zone whose column
    header prints its year / date, from the OCR words layer. Changes `period` only — never a figure, a
    name or a perspective. A column whose header proves another period (an older year, an opening balance,
    a quarter — see _header_period) leaves N / N-1: AMOUNT_N-2, never exported.
    Returns {"cols": {(page, panel): [column]}}: the printed N / N-1 columns of an accepted header that the
    extraction lost entirely, for the words grid (recover(header_cols=...)), or None.
    Counters -> report["words"]: header_period_lines / _columns / _older_columns / _set,
    header_columns_for_words, header_zone_agree / header_zone_conflict (zone figures are never changed here)."""
    c = report.setdefault("words", Counter())
    closing = S.closing_date(metadata)
    if not words or not closing:
        return None
    header_cols = defaultdict(list)
    duration_range = _duration_range(metadata)
    panels = S.build_panels(rows, S.make_row_tol(rows))
    by_page = defaultdict(list)
    for r in rows:
        if r.get("page_nb") is not None and r.get("amounts"):
            by_page[r["page_nb"]].append(r)
    for page, prow in sorted(by_page.items()):
        if not 1 <= page <= len(words):
            continue
        figures = [a for r in prow for a in r["amounts"]]
        name_boxes = []
        for r in prow:
            if r.get("label") and r.get("name_box") and r.get("name_x_min") is not None:
                lo, hi = r["name_box"]
                name_boxes.append({"x_min": r["name_x_min"], "x_max": r.get("name_x_max") or r["name_x_min"],
                                   "y_min": lo, "y_max": hi})
        tokens = [t for t in (words[page - 1] or []) if t.get("coordinates") and (t.get("word") or "").strip()]
        # header candidates: printed dates / years that are neither an extracted figure nor part of a name
        cand = [t for t in tokens
                if (_HDR_DATE.search(t["word"]) or _HDR_YEAR.match(t["word"].strip()) or _month_year(t["word"]))
                and not any(_same_spot(t["coordinates"], a["loc"]) for a in figures)
                and not any(_same_spot(t["coordinates"], nb) for nb in name_boxes)]
        if not cand:
            continue
        # the page's visual lines (ALL tokens, by y): header lines, table rows, running text
        lines = []
        for t in sorted(tokens, key=lambda t: _yc(t["coordinates"])):
            y = _yc(t["coordinates"])
            if lines and y - lines[-1]["y"] <= HEADER_LINE_TOL:
                lines[-1]["tokens"].append(t)
            else:
                lines.append({"y": y, "tokens": [t]})
        by_panel = defaultdict(list)
        for a in figures:
            by_panel[S.panel_of(page, _xc(a["loc"]), panels)].append(a)
        for pa, figs in sorted(by_panel.items(), key=lambda kv: (kv[0] is None, kv[0])):
            x_lo = min(a["loc"]["x_min"] for a in figs) - HEADER_X_MARGIN
            x_hi = max(a["loc"]["x_max"] for a in figs) + HEADER_X_MARGIN
            # per line, over this panel's figure area: dated items / figures / words of running text. A HEAD
            # = >= 2 dated items and nothing else there (no figure: a data row; no lowercase word: a sentence
            # — «A movimentação das provisões em 31 de dezembro de 2024 e 2023 é como segue», Nissan p38,
            # stood over a matrix of provision types). A BOUNDARY ends the table of the head above it: another
            # header-like line (even ONE dated item: «Ano | 2024 (*)», Cibra p33, the next table) or a line of
            # running text over the figure area.
            heads, bounds = [], []
            for ln in lines:
                inside = [u for u in ln["tokens"] if x_lo <= _xc(u["coordinates"]) <= x_hi
                          and S.panel_of(page, _xc(u["coordinates"]), panels) == pa]
                if not inside:
                    continue
                if any(is_figure(u["word"], "BR") or is_figure(u["word"], "US") or any(_same_spot(u["coordinates"], a["loc"]) for a in figs)
                       for u in inside):
                    continue                                   # a table row
                items = [it for it in _header_items(inside)
                         if not any(_same_spot(it["box"], nb) for nb in name_boxes)]
                sentence = any(_is_sentence_word(u["word"]) for u in inside)
                if len(items) >= 2 and not sentence:
                    heads.append((ln["y"], items))
                    bounds.append(ln["y"])
                elif items or sentence:
                    bounds.append(ln["y"])
            if not heads:
                continue
            # one TABLE per head: the figures printed below it, down to the next boundary — columns of tables
            # stacked on one page are never merged into one band (Nissan p38: a matrix and the 2024 | 2023
            # columns of the table above share a right edge within COLUMN_GAP)
            for y, items in heads:
                y_next = min([b for b in bounds if b > y + HEADER_LINE_TOL] or [2.0])
                seg = [a for a in figs if y < a["loc"]["y_min"] and a["loc"]["y_min"] < y_next]
                bands = _column_bands(seg)
                if not bands:
                    continue
                spans = [(min(a["loc"]["x_min"] for a in b), max(a["loc"]["x_max"] for a in b)) for b in bands]
                res = _line_assignment(items, spans, closing, duration_range)
                if not res:
                    continue
                assign, uncovered = res
                c["header_period_lines"] += 1
                c["header_period_columns"] += sum(1 for v in assign.values() if v[0] in ("AMOUNT_N", "AMOUNT_N-1"))
                c["header_period_older_columns"] += sum(1 for v in assign.values() if v[0] == "AMOUNT_N-2")
                # a printed column the extraction lost ENTIRELY (an N / N-1 header item over no band) -> a column
                # of the words grid, so the recovery can restore it (COBASI: 127 figures of 2023, every DFP form)
                for k in uncovered:
                    col = _words_column(items, k, tokens, figures, name_boxes, spans, y, y_next, page, pa, panels,
                                        S, closing, duration_range)
                    if col is not None:
                        header_cols[(page, pa)].append(col)
                        c["header_columns_for_words"] += 1
                for j, b in enumerate(bands):
                    if j not in assign or assign[j][0] == "OTHER":
                        continue
                    period, text = assign[j]
                    for a in b:
                        if a.get("zone") is not None:      # the header zone (step 2c') stands; agreement counted
                            c["header_zone_agree" if a["zone"][1] == period else "header_zone_conflict"] += 1
                            continue
                        provider = a.get("period_src", a["period"])
                        if a["period"] != period:
                            c["header_period_set"] += 1
                            if period == "AMOUNT_N-2":
                                c["header_period_older_set"] += 1
                        a["period"] = period
                        # the printed header PROVES the period — kept whether it agreed with the tag or not
                        # (2026-12-07: the N-1 check of CVM forms reads it; before, an agreeing header left no trace)
                        a["period_proof"] = text
                        c["header_period_proven"] += 1
                        if period != provider:
                            a["period_src"] = provider
                            a["period_header"] = text
                        else:
                            a.pop("period_src", None)
                            a.pop("period_header", None)
    return {"cols": dict(header_cols)} if header_cols else None


def _words_column(items, k, tokens, figures, name_boxes, spans, y_head, y_next, page, pa, panels, S, closing,
                  duration_range):
    """The column printed under header item `k` (N / N-1) that the extraction lost entirely, read in the words
    layer -> {lo, hi, period, small, y_lo, y_hi, text} or None. Its figures: words below the head and above the
    table's next boundary, in the panel, not an extracted figure nor part of a name, standing under item `k`
    (x-overlap) and under no other item. Accepted only as ONE right-aligned band (x_max within COLUMN_GAP) of
    >= COLUMN_MIN_CELLS figures, not note references, clear of the extracted columns."""
    period = _header_period(items[k], closing, duration_range)
    if period not in ("AMOUNT_N", "AMOUNT_N-1"):
        return None

    def under(box, it):
        return box["x_min"] <= it["box"]["x_max"] + HEADER_X_MARGIN and box["x_max"] >= it["box"]["x_min"] - HEADER_X_MARGIN
    toks = [t for t in tokens
            if (is_figure(t["word"], "BR") or is_figure(t["word"], "US"))
            and y_head < _yc(t["coordinates"]) < y_next
            and S.panel_of(page, _xc(t["coordinates"]), panels) == pa
            and under(t["coordinates"], items[k])
            and not any(under(t["coordinates"], it) for j, it in enumerate(items) if j != k)
            and not any(_same_spot(t["coordinates"], a["loc"]) for a in figures)
            and not any(_same_spot(t["coordinates"], nb) for nb in name_boxes)]
    if len(toks) < COLUMN_MIN_CELLS:
        return None
    toks.sort(key=lambda t: t["coordinates"]["x_max"])
    bands = []
    for t in toks:
        if bands and t["coordinates"]["x_max"] - bands[-1][-1]["coordinates"]["x_max"] <= COLUMN_GAP:
            bands[-1].append(t)
        else:
            bands.append([t])
    bands = [b for b in bands if len(b) >= COLUMN_MIN_CELLS]
    if len(bands) != 1 or _note_like([t["word"] for t in bands[0]]):
        return None
    b = bands[0]
    lo = min(t["coordinates"]["x_max"] for t in b)
    hi = max(t["coordinates"]["x_max"] for t in b)
    x0 = min(t["coordinates"]["x_min"] for t in b)
    if any(s0 <= hi and x0 <= s1 for s0, s1 in spans):
        return None                                  # overlaps a column the extraction has: not a lost one
    return {"lo": lo, "hi": hi, "period": period, "y_lo": y_head, "y_hi": y_next, "text": items[k]["text"],
            "small": sum(1 for t in b if _digits(t["word"]) <= 2) >= SMALL_COLUMN_SHARE * len(b)}
