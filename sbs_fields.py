# -*- coding: utf-8 -*-
"""
sbs_fields.py — ONE value per SBS field and period: the contract handed downstream.

Rows carry `sbs_label` = WHAT a printed line is. The SBS system needs ONE figure per field and
period. When several exported rows share a field (cash + marketable securities, current + deferred
tax, a cost of sales printed on two lines, a non-current block printed without its own total), this
module decides — deterministically and with provenance — whether to SUM them, take their printed
TOTAL, or PICK one, and proves the choice with the statements' accounting identities whenever
their figures are present:

    totalAssets   = totalCurrentAssets + totalFixedAssets
    totalAssets   = financialLiabilitiesShortTerm + financialLiabilitiesLongTerm + shareholdersFunds
    totalLiabilities = financialLiabilitiesShortTerm + financialLiabilitiesLongTerm
        (USER MAPPING 2026-11-04: financialLiabilitiesShortTerm / LongTerm = the TOTAL current /
        non-current liabilities; shortTermLiabilitiesAmount / longTermLiabilitiesAmount = the short- /
        long-term credits and loans)
    grossProfit   = turnover ± rawMaterialsAndConsumables      (costs printed negative or positive)
    posttaxProfit = pretaxProfit ± incomeTaxExpenseRefund

A held-for-sale line printed OUTSIDE the current / non-current subtotals (IFRS 5: current) joins the
current total where the first two identities prove it (user decision 2026-11-05, HELD_FOR_SALE_FIELD).

Field kinds:
    TOTAL    one printed line expected (totals and results). Several different candidates: their
             printed total if one is the sum of the others, else the alternative an identity proves
             (one of them, or their sum — MBP's non-current assets printed as two block subtotals
             178.256 + 285.932 = total assets − current assets), else the first printed (review).
             Operating profit: the candidate printed BEFORE the financial result (Serasa «RESULT
             ATIVIDADE», not «RESULT OPERACIONAL», which comes after it).
    CURRENT  current-section components (the SBS definition says *_CURRENT): trade debtors / trade
             creditors / stock — a non-current «Contas a receber» is not summed in.
    (other)  components, summed (unless one of them is the printed total of the others); an
             identity may keep a subset (Copasa: the DRE cost line, not its detail line).

Uses the export's own row selection (selection.passing_rows), so the values are those of the
rows the Excel shows. Standard library only. Never changes a row.
"""
import re
from collections import defaultdict
from itertools import combinations, product

from selection import (cell_doubt, consolidado_filter, form_pages, passing_rows, pick_amounts, pick_cells,
                       resolve_doc_type, row_passes, is_small_span)

GROUPS = ["BALANCE_ASSETS_LST", "BALANCE_LIABILITIES_LST", "INCOME_STATEMENT_LST", "CASH_FLOW_LST"]
PERIODS = ("AMOUNT_N", "AMOUNT_N-1")

TOTAL_FIELDS = {
    "totalAssetsAmount", "totalCurrentAssetsAmount", "totalFixedAssetsAmount",
    "financialLiabilitiesShortTerm", "financialLiabilitiesLongTerm", "totalLiabilitiesAmount",
    "shareholdersFundsAmount", "turnoverAmount", "grossProfitAmount", "operatingProfitAmount",
    "ebitdaAmount", "pretaxProfitAmount", "posttaxProfitAmount", "netGroupProfitAmount",
    "operatingCashFlowAmount", "netCashInvestmentAmount",
}
CURRENT_FIELDS = {"tradeDebtorsAmount", "tradeCreditorsAmount", "stockAmount"}
FINANCIAL_RESULT_FIELDS = {"interestIncomeAndSimilarAmount", "interestPaidAmount"}
FINANCIAL_RESULT_CAPTIONS = ("resultado financeiro", "result financeiro", "receitas financeiras",
                             "despesas financeiras")

# (target, terms, mode): "sum" = target == Σ terms; "signed" = target == a + b or a − b
IDENTITIES = [
    ("totalAssetsAmount", ("totalCurrentAssetsAmount", "totalFixedAssetsAmount"), "sum"),
    ("totalAssetsAmount", ("financialLiabilitiesShortTerm", "financialLiabilitiesLongTerm",
                           "shareholdersFundsAmount"), "sum"),
    ("totalLiabilitiesAmount", ("financialLiabilitiesShortTerm", "financialLiabilitiesLongTerm"), "sum"),
    ("grossProfitAmount", ("turnoverAmount", "rawMaterialsAndConsumablesAmount"), "signed"),
    ("posttaxProfitAmount", ("pretaxProfitAmount", "incomeTaxExpenseRefundAmount"), "signed"),
]
MAX_SUBSET_ROWS = 5

# Statements whose figure IS the field's value, when narrower than the labelling scope. Income tax
# is labelled in the DRE and in the DFC (double-home), but the DFC line is an indirect-method
# ADD-BACK (the expense with the opposite sign: +147.177 for a (147.177) expense) or the tax PAID —
# never the expense of the period. São Salvador (audit 2026-11-04, P9): the pre-tax line was not
# labelled, so its Correntes / Diferidos components were not either, and the field silently took
# the DFC adjustment; the «±» net-income identity cannot see a sign.
VALUE_STATEMENTS = {"incomeTaxExpenseRefundAmount": ["INCOME_STATEMENT_LST"]}

# Assets held for sale are CURRENT (IFRS 5, IAS 1.66) — and so are the liabilities associated with them. A
# document may print the line OUTSIDE both subtotals (Cibra p7: «Ativo mantido para venda» 30.000 between
# «Total do ativo circulante» and «ATIVO NÃO CIRCULANTE» — audit 2026-11-05 O1, user decision 2026-11-05).
# The printed current total + that line is then offered as an ALTERNATIVE (held_for_sale+identity), which
# _resolve takes only where the balance identity proves the line stands outside: total assets = current +
# the line + non-current (assets = ST + LT + equity for the liabilities), the printed total alone failing it.
# A line printed inside the current section leaves the identity holding with the printed total: nothing
# changes, nothing is counted twice.
HELD_FOR_SALE_FIELD = {"BALANCE_ASSETS_LST": "totalCurrentAssetsAmount",
                       "BALANCE_LIABILITIES_LST": "financialLiabilitiesShortTerm"}


# Right-of-use assets (IFRS 16) are NOT fixed / intangible assets — user decision 2026-12-07 (Q1, COBASI audit),
# consistent with «leases are not loans» and «D&A without the right-of-use amortisation»: a CVM form prints the
# right of use as a sub-line of the code the field takes (1.02.03 Imobilizado -> 1.02.03.02 «Direito de Uso em
# Arrendamento»: COBASI 722.601 of 1.353.193; 1.02.04 Intangível -> 1.02.04.01.02 «Ativo de direito de uso»:
# ZAMP), so the field is that line MINUS its right-of-use sub-lines. A DFP prints «Direito de uso» as a line of
# its own, which carries no field: nothing to subtract there.
ROU_EXCLUDED_FIELDS = {"fixedAssetsAmount", "intangibleAssetsAmount"}
_ROU_CAPTION = re.compile(r"\bdireitos? de uso\b")


def _without_right_of_use(cs, seq):
    """(candidates — a coded one with right-of-use sub-lines gets its `net` values —, note or None). The
    sub-lines are the exported rows whose code descends from the candidate's and whose caption names the right
    of use; the shallowest ones only (a sub-line under another sub-line is not subtracted twice)."""
    out, notes = [], []
    for c in cs:
        code = c["row"].get("code")
        rou = [(r, v) for r, v in seq
               if code and str(r.get("code") or "").startswith(code + ".") and _ROU_CAPTION.search(_norm(r.get("label")))]
        rcodes = [r["code"] for r, _ in rou]
        rou = [(r, v) for r, v in rou if not any(r["code"].startswith(o + ".") for o in rcodes if o != r["code"])]
        if not rou:
            out.append(c)
            continue
        net = {}
        for p in PERIODS:
            v = c["values"][p]
            net[p] = None if v is None else v - sum(rv[p] for _, rv in rou if rv[p] is not None)
        out.append(dict(c, net=net))
        for r, rv in rou:
            notes.append(f"{r.get('code')} {r.get('label')} "
                         f"{' / '.join('-' if rv[p] is None else f'{rv[p]:,.0f}'.replace(',', '.') for p in ('AMOUNT_N-1', 'AMOUNT_N'))}")
    note = ("right of use not included (user decision 2026-12-07), subtracted: " + "; ".join(notes)) if notes else None
    return out, note


# The pre-tax profit printed ONLY in the cash flow — user decision 2026-12-07 (Nissan, audit 2026-11-12): the DRE
# goes from the operating lines straight to the net loss (no pre-tax, no tax line), the cash flow starts from
# «Lucro (prejuízo) do exercício antes do imposto de renda e contribuição social diferidos» (875.395) / 37.683 —
# exactly the DRE net result. Taken only when PROVEN: post-tax (DRE) = that line ± tax (DRE; a DRE without a tax
# line leaves 0 — the zero_by_identity rule of _resolve), never as a guess.
_PRETAX_CAPTION = re.compile(r"^(lucro|resultado|prejuizo)\b.*\bantes\b.*\b(imposto|impostos|ir|irpj|csll|tributos|"
                             r"contribuicao)\b")


def _is_held_for_sale(group, label):
    """«Ativo(s) (não circulante(s)) mantido(s) / disponível(is) para venda» on the assets side (not the IAS 39
    «ativos financeiros disponíveis para venda» investments); «Passivo(s) … venda» on the liabilities side."""
    lab = _norm(label)
    if group == "BALANCE_ASSETS_LST":
        return (lab.startswith(("ativo ", "ativos ")) and "para venda" in lab and "financeir" not in lab
                and ("mantid" in lab or "disponive" in lab))
    if group == "BALANCE_LIABILITIES_LST":
        return lab.startswith(("passivo ", "passivos ")) and "venda" in lab
    return False


def _tol(target, n_terms):
    """Printed statements round each figure: ± 1 unit per term — an ABSOLUTE error, whatever the
    size of the total (a relative tolerance let RECONTEC's two equity totals 99.103 / 99.124 both
    «satisfy» total assets 141.720)."""
    return n_terms + 0.5


def _close(a, b, n_terms=1):
    return abs(a - b) <= _tol(b, n_terms)


def _norm(label):
    try:
        from anchors_lib import normalize
        return normalize(label or "")
    except Exception:  # pragma: no cover
        return (label or "").lower()


# --------------------------------------------------------------------------- candidates
def _candidates(output, mapping_fields):
    statements = output.get("statements", {})
    dt = resolve_doc_type(output)
    cons = consolidado_filter(statements, dt)
    cand = defaultdict(list)
    fin_order = {}           # group -> print order of its first financial-result line
    seq = defaultdict(list)  # group -> the exported rows in print order (for the hierarchy test)
    held = defaultdict(list)  # current-total field -> its held-for-sale lines (HELD_FOR_SALE_FIELD)
    order = 0
    for g in GROUPS:
        for r, nm1, n in passing_rows(statements, dt, g, cons):
            order += 1
            seq[g].append((r, {"AMOUNT_N": n, "AMOUNT_N-1": nm1}))
            f = r.get("sbs_label")
            if not f and g in HELD_FOR_SALE_FIELD and _is_held_for_sale(g, r.get("label")):
                held[HELD_FOR_SALE_FIELD[g]].append({"group": g, "order": order, "row": r,
                                                     "values": {"AMOUNT_N": n, "AMOUNT_N-1": nm1}})
            lab = _norm(r.get("label"))
            if g not in fin_order and (f in FINANCIAL_RESULT_FIELDS
                                       or any(lab.startswith(x) for x in FINANCIAL_RESULT_CAPTIONS)):
                fin_order[g] = order
            if f:
                cand[f].append({"group": g, "order": order, "row": r,
                                "values": {"AMOUNT_N": n, "AMOUNT_N-1": nm1}})
    _figures_on_next_line(statements, dt, cons, cand)
    out = {}
    for f, cs in cand.items():
        allowed = VALUE_STATEMENTS.get(f) or (mapping_fields.get(f) or {}).get("allowed_statements") or []
        home = next((s for s in allowed if any(c["group"] == s for c in cs)), None)
        if home is None and allowed:
            # only lines OUTSIDE the field's statements (a cash-flow movement «Empréstimos e
            # financiamentos» for a balance field, a balance «Salários e encargos» payable for
            # the personnel EXPENSE): a flow / a balance is not the other — no value
            continue
        home = home or cs[0]["group"]
        cs = [c for c in cs if c["group"] == home]
        # summed fields only: a TOTAL field picks ONE line (and the cumulative result lines of an
        # income statement — EBIT inside the block that sums to pre-tax — are not components)
        cs, dropped, notes = (cs, [], []) if f in TOTAL_FIELDS else _drop_components(cs, seq[home])
        if f in CURRENT_FIELDS:
            cs, note = _current_only(cs, cand, home)
            notes += [note] if note else []
        if f in ROU_EXCLUDED_FIELDS:
            cs, note = _without_right_of_use(cs, seq[home])
            notes += [note] if note else []
        out[f] = {"statement": home, "cands": cs, "note": "; ".join(notes) or None, "dropped": dropped}
    for f, hs in held.items():
        if f in out:
            out[f]["held_for_sale"] = hs
    if "pretaxProfitAmount" not in out:
        # the DRE prints no pre-tax line: the ONE pre-tax line of the cash flow (its starting profit) is offered —
        # compute() keeps it only where post-tax = pre-tax ± tax holds with the DRE's figures (PRETAX_FROM_CASH_FLOW)
        pre = [(r, v) for r, v in seq.get("CASH_FLOW_LST", []) if _PRETAX_CAPTION.search(_norm(r.get("label")))]
        if len(pre) == 1:
            r, v = pre[0]
            out["pretaxProfitAmount"] = {
                "statement": "CASH_FLOW_LST", "dropped": [], "from_cash_flow": True,
                "cands": [{"group": "CASH_FLOW_LST", "order": order + 1, "row": r, "values": v, "from_cash_flow": True}],
                "note": "the DRE prints no pre-tax line: the cash flow's, proven by post-tax = pre-tax ± tax "
                        "(user decision 2026-12-07)"}
    return out, cons, fin_order


# --------------------------------------------------------------------------- hierarchy
# A line and its own components can carry the same SBS field: the CVM code tree of an ITR (ZAMP
# 1.01.02 Aplicações Financeiras + its 1.01.02.01.03 Títulos e valores mobiliários, WEG 1.01.01 +
# 1.01.01.01 + 1.01.01.02, Unipar 2.01.04 + 2.01.04.01 — audit 2026-11-04) or, without codes, a
# group printed above its detail lines (Uniar DISPONÍVEL = CAIXA + BANCOS + APLICAÇÕES, Benoit
# INTANGÍVEL 465.137,12 = INTANGÍVEL 2.065.303,75 + AMORTIZAÇÃO −1.600.166,63). Summing them counts
# the parent twice («sum of the lines»), and no identity sees it (cash / creditors are in none). A
# candidate that is a COMPONENT of another candidate of the same field is not counted:
#   coded rows — its code descends from the other's (1.01.02.01.03 under 1.01.02);
#   code-less rows — it lies inside a contiguous block (>= 2 lines, same page, right below or right
#   above the other line) whose figures sum to the other line's, in EVERY period the line prints.
MAX_BLOCK_ROWS = 40


def _block_members(seq, i, period):
    """Index sets of the contiguous blocks (>= 2 lines, same page) right below / right above seq[i]
    whose figures sum to seq[i]'s figure for `period`."""
    v = seq[i][1][period]
    if not v:
        return []
    page = seq[i][0].get("page_nb")
    found = []
    for step in (1, -1):
        s, idxs, j = 0.0, [], i + step
        while 0 <= j < len(seq) and seq[j][0].get("page_nb") == page and len(idxs) < MAX_BLOCK_ROWS:
            s += seq[j][1][period] or 0.0
            idxs.append(j)
            if len(idxs) >= 2 and _close(s, v, len(idxs)):
                found.append(set(idxs))
                break
            j += step
    return found


def _drop_components(cs, seq):
    """(candidates without the components of another candidate, the dropped ones, [note])."""
    if len(cs) < 2:
        return cs, [], []
    pos = {id(r): k for k, (r, _) in enumerate(seq)}
    dropped = set()
    for p in sorted(cs, key=lambda c: c["order"]):
        if id(p) in dropped:
            continue
        pcode = p["row"].get("code")
        blocks = None
        for c in cs:
            if c is p or id(c) in dropped:
                continue
            ccode = c["row"].get("code")
            if pcode and ccode:
                if ccode.startswith(pcode + "."):
                    dropped.add(id(c))
                    p["has_components"] = True
                continue
            if pcode or ccode or id(p["row"]) not in pos or id(c["row"]) not in pos:
                continue
            if blocks is None:
                i = pos[id(p["row"])]
                blocks = {per: _block_members(seq, i, per) for per in PERIODS
                          if seq[i][1][per] is not None}
            k = pos[id(c["row"])]
            if blocks and all(any(k in b for b in bl) for bl in blocks.values()):
                dropped.add(id(c))
                p["has_components"] = True
    if not dropped:
        return cs, [], []
    kept = [c for c in cs if id(c) not in dropped]
    # one line left: its method («printed total of its components») already says it
    note = ([] if len(kept) == 1 else
            [f"{len(cs) - len(kept)} component row(s) of another line not counted (hierarchy)"])
    return kept, [c for c in cs if id(c) in dropped], note


def _figures_on_next_line(statements, dt, cons, cand):
    """A TOTAL caption printed WITHOUT figures whose figures sit on the unnamed line right below
    it (Documento1 p2: «Lucro Operacional antes do Resultado Financeiro» / unnamed 74.692 /
    93.662 — EBIT + financial result = pre-tax). Used only when the field has no other candidate;
    flagged for review (`figures_on_next_line`)."""
    fp = form_pages(statements, dt)
    for g in GROUPS:
        rows = statements.get(g) or []
        bypass = is_small_span(rows)
        for a, b in zip(rows, rows[1:]):
            f = a.get("sbs_label")
            if (f not in TOTAL_FIELDS or f in cand or a.get("columns") or b.get("label")
                    or b.get("sbs_label") or b.get("page_nb") != a.get("page_nb")
                    or not row_passes(b, dt, bypass, cons, fp)):
                continue
            nm1, n = pick_amounts(b.get("columns", []), dt, cons)
            cand[f].append({"group": g, "order": 10 ** 6, "row": b, "caption": a.get("label"),
                            "values": {"AMOUNT_N": n, "AMOUNT_N-1": nm1}, "next_line": True})


def _current_only(cs, cand, group):
    """Keep the current-section rows. The Stage-3 `sbs_section` decides wherever it is known (codes,
    section headers / subtotals, arithmetic). Only rows WITHOUT a section fall back to the position
    test «printed before the section's current total on their page» — a total-last layout. The
    fallback used to run over every row as soon as none was non-current, so on a header-led page
    (ITR: 2.01 Passivo Circulante printed ABOVE 2.01.02 Fornecedores) it dropped the CURRENT rows
    and kept a note's line instead (Unipar UNP1, audit 2026-11-04)."""
    kept = [c for c in cs if c["row"].get("sbs_section") not in ("noncurrent", "equity")]
    totals = [t for f in ("totalCurrentAssetsAmount", "financialLiabilitiesShortTerm")
              for t in cand.get(f, []) if t["group"] == group]
    kept = [c for c in kept if c["row"].get("sbs_section") is not None
            or not any(t["row"].get("page_nb") == c["row"].get("page_nb")
                       and t["order"] < c["order"] for t in totals)]
    if kept and len(kept) < len(cs):
        return kept, f"{len(cs) - len(kept)} non-current row(s) not counted (SBS: current only)"
    return cs, None


# --------------------------------------------------------------------------- per-field options
def _option(value, method, rows):
    return {"value": value, "method": method, "rows": rows}


def _total_of_components(vals):
    """(cand, value) whose value is the printed total of all the others, or None."""
    if len(vals) < 3:
        return None
    for i, (c, v) in enumerate(vals):
        rest = [w for j, (_, w) in enumerate(vals) if j != i]
        if _close(sum(rest), v, len(rest)):
            return c, v
    return None


def _options(field, cands, period, fin_order):
    """[default option, alternatives...] for one field and period (None if no value). A candidate's `net`
    values (the right of use subtracted, ROU_EXCLUDED_FIELDS) stand for its printed ones."""
    vals = [(c, (c.get("net") or c["values"])[period]) for c in cands if (c.get("net") or c["values"])[period] is not None]
    if not vals:
        return None
    if len(vals) == 1:
        c, v = vals[0]
        method = ("figures_on_next_line" if c.get("next_line")
                  else "total_of_components" if c.get("has_components") else "single")
        if method == "single" and c.get("net"):
            method = "single_minus_right_of_use"
        elif method == "single" and c.get("from_cash_flow"):
            method = "cash_flow+identity"
        return [_option(v, method, [c])]
    alts = []
    total = _total_of_components(vals)
    if field in TOTAL_FIELDS:
        distinct = []
        for c, v in vals:
            if not any(_close(v, d) for d, _ in distinct):
                distinct.append((v, c))
        if len(distinct) == 1:
            return [_option(vals[0][1], "same_value", [c for c, _ in vals])]
        if total:
            default = _option(total[1], "total_of_components", [total[0]])
        else:
            first = min(vals, key=lambda cv: cv[0]["order"])
            default = _option(first[1], "first_of_several", [first[0]])
            if field == "operatingProfitAmount" and cands[0]["group"] in fin_order:
                before = [cv for cv in vals if cv[0]["order"] < fin_order[cands[0]["group"]]]
                if len(before) == 1:
                    default = _option(before[0][1], "before_financial_result", [before[0][0]])
        alts = [_option(v, "identity", [c]) for v, c in distinct]
        alts.append(_option(sum(v for _, v in vals), "sum+identity", [c for c, _ in vals]))
    else:
        if total:
            default = _option(total[1], "total_of_components", [total[0]])
        else:
            default = _option(sum(v for _, v in vals), "sum", [c for c, _ in vals])
        if len(vals) <= MAX_SUBSET_ROWS:
            for k in range(1, len(vals)):
                for sub in combinations(vals, k):
                    alts.append(_option(sum(v for _, v in sub), "subset+identity", [c for c, _ in sub]))
            alts.append(_option(sum(v for _, v in vals), "sum+identity", [c for c, _ in vals]))
    return [default] + [a for a in alts if not _close(a["value"], default["value"])]


def _held_for_sale_option(opts, held, period):
    """Append «printed current total + the held-for-sale line(s)» to a field's options for `period`
    (see HELD_FOR_SALE_FIELD): only an ALTERNATIVE, so _resolve takes it where the balance identity proves
    it and the printed total alone fails — never by default."""
    if not opts:
        return
    lines = [h for h in held if h["values"][period]]
    if not lines:
        return
    base = opts[0]
    alt = _option(base["value"] + sum(h["values"][period] for h in lines), "held_for_sale+identity",
                  base["rows"] + lines)
    if not any(_close(alt["value"], o["value"]) for o in opts):
        opts.append(alt)


# --------------------------------------------------------------------------- identities
def _holds(mode, target, terms):
    if mode == "sum":
        return _close(sum(terms), target, len(terms))
    a, b = terms
    return _close(a + b, target, 2) or _close(a - b, target, 2)


def _resolve(choice, opts, period, checks, skip=()):
    """Apply the identities in order: keep the defaults when they hold; otherwise switch the
    fewest unlocked fields to the alternatives that make the identity hold (unique minimum)."""
    locked = set()
    for target, terms, mode in IDENTITIES:
        if target in skip:
            continue
        names = (target,) + terms
        missing = [f for f in names if opts.get(f) is None]
        if len(missing) == 1 and missing[0] != target:
            # the one block nobody printed is ZERO when the identity leaves nothing for it
            # (Serasa 105563483: no long-term liabilities — assets = current + equity; MBP: no
            # income tax — net income = pre-tax profit)
            need = choice[target]["value"] - sum(choice[f]["value"] for f in terms if f != missing[0])
            if abs(need) <= _tol(choice[target]["value"], len(terms)):
                choice[missing[0]] = _option(0.0, "zero_by_identity", [])
                opts[missing[0]] = [choice[missing[0]]]
                missing = []
        if missing:
            continue
        cur = [choice[f]["value"] for f in names]
        label = f"{target} = " + (" + ".join(terms) if mode == "sum" else " ± ".join(terms))
        if _holds(mode, cur[0], cur[1:]):
            checks.append({"identity": label, "period": period, "ok": True, "lhs": cur[0],
                           "rhs": sum(cur[1:]) if mode == "sum" else None})
            for f in names:
                choice[f].setdefault("verified", []).append(label)
            locked.update(names)
            continue
        spaces = [[choice[f]] if f in locked else [choice[f]] + opts[f][1:] for f in names]
        best, best_n, answers = None, None, set()
        for combo in product(*spaces):
            if not _holds(mode, combo[0]["value"], [o["value"] for o in combo[1:]]):
                continue
            changed = sum(1 for f, o in zip(names, combo) if o is not choice[f])
            # two alternatives giving the SAME figures are one answer (two lines printing the same
            # cost of sales are not an ambiguity — WEG9 «ambiguous» on −13.534.197 twice)
            answer = tuple(round(o["value"], 2) for o in combo)
            if best_n is None or changed < best_n:
                best, best_n, answers = combo, changed, {answer}
            elif changed == best_n:
                answers.add(answer)
        n_best = len(answers)
        if best is not None and n_best == 1:
            for f, o in zip(names, best):
                if o is not choice[f]:
                    choice[f] = dict(o)
                choice[f].setdefault("verified", []).append(label)
            locked.update(names)
            checks.append({"identity": label, "period": period, "ok": True, "lhs": best[0]["value"],
                           "rhs": sum(o["value"] for o in best[1:]) if mode == "sum" else None,
                           "resolved": [f for f, o in zip(names, best) if o["method"].endswith("identity")]})
        else:
            checks.append({"identity": label, "period": period, "ok": False, "lhs": cur[0],
                           "rhs": sum(cur[1:]) if mode == "sum" else None,
                           "note": "ambiguous" if n_best > 1 else "no alternative satisfies it"})


# --------------------------------------------------------------------------- public
_OPEN_CASH = re.compile(r"\b(inicio|inicial)\b")
_CLOSE_CASH = re.compile(r"\b(fim|final)\b")
_CASH_WORD = re.compile(r"(caixa|disponib|disponivel)")
PERIOD_LINK = "cash at the start of N = cash at the end of N-1 (cash flow)"


def _cash_line(row, opening):
    """The cash-flow line of the cash at the start (opening) / the end of the period: CVM 6.05.01 / 6.05.02, or a
    caption «Caixa e equivalentes de caixa no início / no fim do exercício», «Saldo inicial / final de caixa»,
    «No início / No fim do exercício» (under the cash heading)."""
    code = row.get("code") or ""
    if code:
        return code == ("6.05.01" if opening else "6.05.02")
    lab = _norm(row.get("label"))
    word = _OPEN_CASH if opening else _CLOSE_CASH
    starts = ("no inicio", "inicio") if opening else ("no fim", "no final", "fim")
    return bool(word.search(lab)) and (bool(_CASH_WORD.search(lab)) or lab.startswith(starts))


def _period_link(output, dt, cons):
    """The cross-period identity: every identity of IDENTITIES holds INSIDE one period, so a whole column of
    another year passes them all (audit 2026-11-12, COBASI: agent 6051 exported the 31/12/2022 column of a
    three-year CVM DFP form as N-1 — every check OK, every N-1 value wrong). The cash flow links the periods:
    the cash at the start of N IS the cash at the end of N-1. Compared within the cash flow only (one cash
    definition: the balance line may differ — Eztec ITR, cash 71.381 vs the cash flow's 69.477) and only for an
    annual comparison (DURATION 12 months: an interim N-1 ends at the interim date of N-1, not at the start of
    N). -> a check dict, or None when the lines are not printed / not unique."""
    months = ((output.get("metadata") or {}).get("DURATION") or {}).get("normalized_months")
    if months != 12:
        return None
    opening, closing = set(), set()
    for r, nm1, n in passing_rows(output.get("statements", {}), dt, "CASH_FLOW_LST", cons):
        if n is not None and _cash_line(r, True):
            opening.add(n)
        if nm1 is not None and _cash_line(r, False):
            closing.add(nm1)
    if len(opening) != 1 or len(closing) != 1:
        return None
    a, b = next(iter(opening)), next(iter(closing))
    ok = _close(a, b, 1)

    def br(v):
        return f"{v:,.0f}".replace(",", ".")
    return {"identity": PERIOD_LINK, "period": "AMOUNT_N-1", "ok": ok, "lhs": a, "rhs": b,
            "note": "" if ok else f"the N-1 column is NOT the previous period: cash {br(a)} at the start of N, "
                                  f"{br(b)} at the end of N-1"}


def period_link_failed(sbs):
    """True when the sbs_fields checks prove the N-1 column is not the previous period (Excel / Streamlit)."""
    return any(c.get("identity") == PERIOD_LINK and not c.get("ok") for c in (sbs or {}).get("checks", []))


# --------------------------------------------------------------------------- N-1 check of CVM forms
# CVM forms (documents carrying account codes): AMOUNT_N is reliable on every form, AMOUNT_N-1 is NOT on the annual
# DFP form, which prints three year columns (Último | Penúltimo | Antepenúltimo Exercício): agent 6051 took the 1st and
# the 3rd (COBASI: the whole N-1 = 2022). Risk accepted by the user 2026-12-07 (no reciTAL ticket) — we check it
# ourselves (CLAUDE.md #36). The year of each statement's N-1 column is CONFIRMED, WRONG or DOUBTFUL by:
#   1. the printed column header (OCR words, step 2c''): every exported N-1 cell carries `period_proof`;
#   2. cross-period cash: the cash flow's 6.05.01 N = 6.05.02 N-1 (annual: the start of N is the end of N-1) — a
#      failure proves another year; the balance's 1.01.01 N-1 = the cash flow's 6.05.01 N confirms the balance (only
#      confirms: the two cash definitions may differ — Eztec 71.381 / 69.477 with a right column);
#   3. same-period links carry the cash flow's status: the DRE when the cash flow's 6.01.01.01 N-1 (its starting
#      profit) = the DRE's 3.07 N-1 (caption «… antes …») or 3.11 N-1 (net) — 14 / 14 runs of the 7 CVM documents;
#      the balance (annual) when 1.01.01 N-1 = 6.05.02 N-1.
# Review on the annual DFP form only (user decision 2026-12-07): every N-1 value of a statement whose N-1 is wrong or
# doubtful. Quarterly ITR forms: the status is reported, never flagged (no N-1 error was ever seen there).
N1_SHEETS = {"balance": ("BALANCE_ASSETS_LST", "BALANCE_LIABILITIES_LST"), "income": ("INCOME_STATEMENT_LST",),
             "cash_flow": ("CASH_FLOW_LST",)}
N1_GROUP_SHEET = {g: s for s, gs in N1_SHEETS.items() for g in gs}


def _n1_check(output, dt, cons):
    """{"form", "annual", "statements": {sheet: {"status", "evidence"}}} for a CVM form, else None."""
    statements = output.get("statements", {})
    rows = {g: list(passing_rows(statements, dt, g, cons)) for g in GROUPS}
    if not any(r.get("code") for g in GROUPS for r, _, _ in rows[g]):
        return None
    annual = ((output.get("metadata") or {}).get("DURATION") or {}).get("normalized_months") == 12

    def val(g, code, period):
        for r, nm1, n in rows[g]:
            if r.get("code") == code:
                return n if period == "AMOUNT_N" else nm1
        return None

    def caption(g, code):
        return next((_norm(r.get("label")) for r, _, _ in rows[g] if r.get("code") == code), "")

    def header(sheet):
        proven = total = 0
        for g in N1_SHEETS[sheet]:
            for r, nm1, _ in rows[g]:
                if nm1 is None or r.get("sbs_derived"):
                    continue
                cell = pick_cells(r.get("columns", []), dt, cons)[0]
                if cell is not None:
                    total += 1
                    proven += bool(cell.get("period_proof"))
        return proven, total

    def same(a, b):
        return None if a is None or b is None else _close(a, b, 1)

    def br(x):
        return f"{x:,.0f}".replace(",", ".")

    cf_g, inc_g = "CASH_FLOW_LST", "INCOME_STATEMENT_LST"
    open_n, close_n1 = val(cf_g, "6.05.01", "AMOUNT_N"), val(cf_g, "6.05.02", "AMOUNT_N-1")
    cash_n1 = val("BALANCE_ASSETS_LST", "1.01.01", "AMOUNT_N-1")
    dre_code = "3.07" if "antes" in caption(cf_g, "6.01.01.01") else "3.11"
    start_n1, dre_n1 = val(cf_g, "6.01.01.01", "AMOUNT_N-1"), val(inc_g, dre_code, "AMOUNT_N-1")
    res = {}
    for sheet in ("cash_flow", "income", "balance"):
        proven, total = header(sheet)
        if not total:
            continue
        if proven == total:
            res[sheet] = {"status": "confirmed", "evidence": f"printed column header ({proven}/{total} N-1 cells)"}
            continue
        cf = res.get("cash_flow")
        if sheet == "cash_flow":
            link = same(open_n, close_n1) if annual else None
            if link is True:
                status, ev = "confirmed", f"cash at the start of N = cash at the end of N-1 (6.05.01 / 6.05.02: {br(open_n)})"
            elif link is False:
                status, ev = "wrong", (f"cash at the start of N {br(open_n)} ≠ cash at the end of N-1 {br(close_n1)} "
                                       f"(6.05.01 / 6.05.02): the N-1 column is another year")
            else:
                status, ev = "doubtful", ("no proof: no printed header, the cash lines 6.05.01 / 6.05.02 not printed"
                                          if annual else "no proof: no printed header (an interim cash flow has no "
                                                         "cross-period link)")
        elif sheet == "income":
            if cf and same(start_n1, dre_n1) is True:
                status, ev = cf["status"], (f"the cash flow's period (6.01.01.01 N-1 = {dre_code} N-1: {br(dre_n1)}) — "
                                            + cf["evidence"])
            else:
                status, ev = "doubtful", "no proof: no printed header, no same-period link to the cash flow"
        else:
            if same(cash_n1, open_n) is True:
                status, ev = "confirmed", (f"cash at the end of N-1 = cash at the start of N (1.01.01 N-1 / 6.05.01 N: "
                                           f"{br(cash_n1)})")
            elif annual and cf and same(cash_n1, close_n1) is True:
                status, ev = cf["status"], (f"the cash flow's period (1.01.01 N-1 = 6.05.02 N-1: {br(cash_n1)}) — "
                                            + cf["evidence"])
            else:
                status, ev = "doubtful", "no proof: no printed header; the balance cash N-1 matches no cash line"
        if proven:
            ev += f"; printed header on {proven}/{total} N-1 cells only"
        res[sheet] = {"status": status, "evidence": ev}
    return {"form": "CVM DFP (annual)" if annual else "CVM ITR (interim)", "annual": annual, "statements": res}


def compute(output, mapping_fields):
    """{"perspective", "fields": {field: {...}}, "checks": [...]} for a structured output."""
    cands, cons, fin_order = _candidates(output, mapping_fields or {})
    dt = resolve_doc_type(output)
    per_period = {}
    checks = []
    for p in PERIODS:
        opts = {f: _options(f, d["cands"], p, fin_order) for f, d in cands.items()}
        for f, d in cands.items():
            if d.get("held_for_sale"):
                _held_for_sale_option(opts.get(f), d["held_for_sale"], p)
        choice = {f: dict(o[0]) for f, o in opts.items() if o}
        pre = cands.get("pretaxProfitAmount")
        if pre and pre.get("from_cash_flow") and "pretaxProfitAmount" in choice:
            # the cash flow's pre-tax line stands only where the DRE's figures prove it — otherwise it is
            # dropped BEFORE the identities run (an unproven line must not flag the DRE's net income / tax)
            post, tax = choice.get("posttaxProfitAmount"), choice.get("incomeTaxExpenseRefundAmount")
            if not (post and _holds("signed", post["value"],
                                    [choice["pretaxProfitAmount"]["value"], tax["value"] if tax else 0.0])):
                choice.pop("pretaxProfitAmount")
                opts["pretaxProfitAmount"] = None
        derived = _derive_total_liabilities(choice, opts, cands, after=False)
        _resolve(choice, opts, p, checks, skip=("totalLiabilitiesAmount",) if derived else ())
        _derive_total_liabilities(choice, opts, cands, after=True)
        per_period[p] = choice
    link = _period_link(output, resolve_doc_type(output), cons)
    if link is not None:
        checks.append(link)
    # a field taking part in an identity that FAILS in a period is flagged for review in that period —
    # the reviewer is pointed at the figures that do not add up (audit 2026-11-04, P12: ZAMP's failed
    # «posttax = pretax ± tax» left pre-tax unflagged; Dom's wrong N-1 assets carried no REVIEW)
    failed = defaultdict(list)
    for c in checks:
        if not c["ok"]:
            for target, terms, mode in IDENTITIES:
                if c["identity"].startswith(f"{target} = ") and all(t in c["identity"] for t in terms):
                    for f in (target,) + terms:
                        failed[f].append(f"{c['period']}: {c['identity']} does not hold")
    fields = {}
    for f in sorted(set(cands) | {f for ch in per_period.values() for f in ch}):
        d = cands.get(f) or {"statement": ((mapping_fields or {}).get(f, {}).get("allowed_statements") or [None])[0],
                             "cands": [], "note": None}
        if d.get("from_cash_flow") and all(per_period[p].get(f) is None for p in PERIODS):
            continue          # the cash flow's pre-tax line was proven in no period: no field at all
        entry = {"statement": d["statement"]}
        used = set()
        review = False
        doubts = []           # a figure the value is made of may not be its column's (selection.cell_doubt)
        for p in PERIODS:
            ch = per_period[p].get(f)
            if ch is None:
                entry[p] = None
                continue
            entry[p] = ch["value"]
            entry.setdefault("method", {})[p] = ch["method"]
            if ch.get("verified"):
                entry.setdefault("verified", {})[p] = ch["verified"]
            review |= ch["method"] in ("first_of_several", "figures_on_next_line")
            used.update(id(c["row"]) for c in ch["rows"])
            for c in ch["rows"]:
                # the row is red in the Excel (a second column of one perspective and period, two figures for one
                # column): the field made of its figure says so too (manual test 2026-12-07, T1)
                why = cell_doubt(c["row"], p, dt, cons) if isinstance(c.get("row"), dict) else None
                if why:
                    doubts.append(f"{p}: {why} — p{c['row'].get('page_nb')} «{c['row'].get('label') or '(no name)'}»")
        # a held-for-sale line is listed where an identity counted it in (held_for_sale+identity)
        hfs = [h for h in d.get("held_for_sale") or [] if id(h["row"]) in used]
        entry["rows"] = [{"page": c["row"].get("page_nb"), "label": c["row"].get("label") or c.get("caption"),
                          "AMOUNT_N": c["values"]["AMOUNT_N"], "AMOUNT_N-1": c["values"]["AMOUNT_N-1"],
                          "used": id(c["row"]) in used}
                         for c in sorted(d["cands"] + (d.get("dropped") or []) + hfs, key=lambda c: c["order"])]
        if d["note"]:
            entry["note"] = d["note"]
        if failed.get(f) and any(entry.get(p) is not None for p in PERIODS):
            review = True
            entry["review_reason"] = "; ".join(failed[f])
        if link is not None and not link["ok"] and entry.get("AMOUNT_N-1") is not None:
            # the whole N-1 column is another period: every N-1 value is wrong, whatever its own identities say
            review = True
            entry["review_reason"] = "; ".join(x for x in (entry.get("review_reason"), "AMOUNT_N-1: " + link["note"]) if x)
        if doubts:
            review = True
            entry["review_reason"] = "; ".join(x for x in (entry.get("review_reason"), *dict.fromkeys(doubts)) if x)
        if review:
            entry["needs_review"] = True
        fields[f] = entry
    n1 = _n1_check(output, resolve_doc_type(output), cons)
    if n1 and n1["annual"]:
        # the annual DFP form: every N-1 value of a statement whose N-1 year is not proven is flagged (user decision
        # 2026-12-07); a «wrong» the failing cash link already flagged is not repeated
        link_failed = link is not None and not link["ok"]
        for f, entry in fields.items():
            st = n1["statements"].get(N1_GROUP_SHEET.get(entry.get("statement")) or "")
            if not st or st["status"] == "confirmed" or entry.get("AMOUNT_N-1") is None:
                continue
            if st["status"] == "wrong" and link_failed:
                continue
            head = "not confirmed" if st["status"] == "doubtful" else "NOT the previous period"
            entry["needs_review"] = True
            entry["review_reason"] = "; ".join(x for x in (entry.get("review_reason"),
                                                            f"AMOUNT_N-1: {head} (CVM DFP form) — {st['evidence']}") if x)
    _ebit_not_printed(output, fields)
    out = {"perspective": "Consolidado" if cons else "all columns", "fields": dict(sorted(fields.items())),
           "checks": checks}
    if n1:
        out["n1_check"] = n1
    return out


def _ebit_not_printed(output, fields):
    """EBIT = the operating result BEFORE the financial result (user decision 2026-11-04). When the
    only «resultado operacional» is printed after it (Uniar: it includes the financial income; Stage 3
    withdrew its label, `after_financial_result`), the field stays EMPTY and is flagged for review —
    never the pre-tax-like figure."""
    if "operatingProfitAmount" in fields:
        return
    statements = output.get("statements", {})
    dt = resolve_doc_type(output)
    cons = consolidado_filter(statements, dt)
    rows = [(r, nm1, n) for r, nm1, n in passing_rows(statements, dt, "INCOME_STATEMENT_LST", cons)
            if r.get("sbs_blocked_reason") == "after_financial_result"]
    if not rows:
        return
    fields["operatingProfitAmount"] = {
        "statement": "INCOME_STATEMENT_LST", "AMOUNT_N": None, "AMOUNT_N-1": None, "needs_review": True,
        "note": "no operating result printed BEFORE the financial result — EBIT left empty",
        "rows": [{"page": r.get("page_nb"), "label": r.get("label"), "AMOUNT_N": n, "AMOUNT_N-1": nm1,
                  "used": False} for r, nm1, n in rows]}


def _derive_total_liabilities(choice, opts, cands, after):
    """totalLiabilities = current + non-current liabilities by definition (Stage 3 derives a row per balance cell). When no
    printed line holds it, keep it consistent with the FIELD values of ST and LT chosen here (after
    the identities). Returns True when the field is derived."""
    tl = cands.get("totalLiabilitiesAmount")
    if not tl or not all(c["row"].get("sbs_derived") for c in tl["cands"]):
        return False
    st, lt = choice.get("financialLiabilitiesShortTerm"), choice.get("financialLiabilitiesLongTerm")
    if after and st and lt and "totalLiabilitiesAmount" in choice:
        choice["totalLiabilitiesAmount"] = _option(st["value"] + lt["value"], "derived = current + non-current",
                                                   choice["totalLiabilitiesAmount"]["rows"])
        opts["totalLiabilitiesAmount"] = [choice["totalLiabilitiesAmount"]]
    return True
