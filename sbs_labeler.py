#!/usr/bin/env python3.13
# -*- coding: utf-8 -*-
"""
sbs_labeler.py — Stamp every structured row with its SBS field (`sbs_label`).

Maps each reconstructed line-item `label` to a new SBS Field Name
(primary_sbs_label) using the aliases in `sbs_label_mapping.json`.

Design — a small-stage pipeline over two passes (see CLAUDE.md "Stage-3" for the
authoritative description; this is a summary):

  PASS 1 (per statement bucket):
    0a) CODE-FIRST  — if the row carries a standardized CVM/B3 code (level 1..3,
        mapping.code_map), label it straight from the code (source=code, 100). An
        OCR-robust signal that does not depend on the line text; the text stages
        then skip the row. Codes are present only in ITR/DFP filings.
    0)  MATCH       — DICT-FIRST: exact lookup in the sbs_normalize alias index
        (a clean hit wins, score 100); on a miss, fall back to anchors_lib.
        anchor_match with token_fuzzy=SBS_TOKEN_FUZZY (recall-oriented). A
        before-tax guard (_is_pretax_label) drops the income-tax field from a
        "...antes do imposto..." line (it is token-identical to the tax alias).
    1)  TWIN/SECTION — resolve current/non-current twins matched via a SHARED
        caption (qualifier -> code -> positional section -> needs_review).
    2)  EMPTY-LABEL — recover an SBS field for nameless balance subtotals.

  PASS 2 (document-level — needs every bucket labelled first):
    3)  SCOPE-GATE  — scope is a FILTER, not a tie-breaker: an out-of-statement
        match is BLOCKED if the field is captured in-home elsewhere (no loss),
        else RECOVERED (kept + cross_scope + needs_review). Double-home fields
        (depreciation / dividend / posttax / income-tax) are allowed in two
        statements. (This REPLACED the older "scope is only a tie-breaker" rule.)
    SERASA) NET-INCOME — doc-type-gated: the Serasa template's second net-income
        line ("RESULTADO LIQUIDO" after dividends) is cleared (post-tax profit is
        the before-dividends figure).
    5)  DEDUP       — tag duplicates two ways (both within one bucket, both on the
        full amount signature): (a) same page + name; (b) same sbs_label when the
        rows share a page or a page-kind (catches the same figure re-worded under a
        different caption that (a) misses). The cluster row KEPT is the one best
        respecting the statement's canonical order (income_tier sequence), not
        blindly the first — so a total printed both at the top and at its proper
        bottom keeps the bottom copy; ties / non-income buckets keep the earliest.
    4)  STRUCT-VALIDATE — FLAG-ONLY income-tier order + balance side checks, run
        LAST (since 2026-12-07) on the final labels, duplicates skipped; the Serasa
        template keeps its own tiers (income_tier_serasa).

Tagging philosophy: "tag, never delete". Coverage = all matched rows regardless
of page_class; downstream (the Excel exporter) filters on page_class / doc type.

Public API:
    load_mapping(path) -> dict
    label_statements(statements, mapping, cfg, document_type=None) -> stats dict
    annotate_output(output, mapping, cfg) -> stats dict        (operates on full output)

CLI (post-process an existing structured_output without re-running Stage 1):
    python3.13 sbs_labeler.py structured_output.json -o structured_output.json
    python3.13 sbs_labeler.py structured_output.json --dry-run
"""

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict

from anchors_lib import normalize, anchor_match, parse_amount

# --------------------------------------------------------------------------- #
# Paths & defaults
# --------------------------------------------------------------------------- #
_HERE = os.path.dirname(os.path.abspath(__file__))
MAPPING_PATH = os.path.join(_HERE, "sbs_label_mapping.json")
ANCHORS_PATH = os.path.join(_HERE, "anchors.yaml")

# Fallback matching params if anchors.yaml can't be read (keeps the module
# usable standalone). These mirror the committed anchors.yaml values.
_DEFAULT_STOPWORDS = {
    "de", "do", "da", "dos", "das", "e", "na", "o", "a", "os", "as",
    "para", "com", "em", "ao", "aos",
}
_DEFAULT_BENIGN = {
    "utilizado", "gerado", "consumido", "aplicado", "prejuizo", "prejuizos",
    "liquido", "liquidas", "antes", "pelas", "pela", "pelos", "pelo",
    "nas", "nos",
}
_DEFAULT_THRESHOLD = 85

# Stage-3 is RECALL-oriented (open vocabulary: each company phrases line items
# differently), unlike Stage-2's precision-oriented closed anchor lexicon. So
# the labeller opts the shared matcher into TOKEN-LEVEL fuzzy coverage: a canon
# token counts as present when a line token is an inflection / abbreviation /
# OCR variant of it (credito~creditos, custos~custo), instead of requiring exact
# token equality. The phrase backstop (token_sort_ratio >= threshold) and the
# benign/foreign discipline still apply, so narrowing qualifiers ('circulante')
# keep blocking. 0 would restore Stage-2's strict behaviour. Measured on all 6
# golden outputs: lifts matched rows with no observed false positives.
SBS_TOKEN_FUZZY = 88

# --------------------------------------------------------------------------- #
# SBS-only normalization layer (Stage-3 dict lookup).
# --------------------------------------------------------------------------- #
# The shared normalize() in anchors_lib MUST stay byte-identical (Stage-2 relies
# on it). For the SBS exact-dictionary lookup we add ONE surgical token drop:
# {prejuizo, prejuizos}. Brazilian P&L writes every profit line as
# "Lucro (prejuízo)" = "Profit (loss)" — a dual-sign notation that never
# distinguishes two SBS fields, yet (left in an alias) it BLOCKS the token-
# coverage match for a label that omits it. Measured on the goldens: dropping
# only these two lifts exact-dict reproduction 263->268 and recovers 3 true
# positives the fuzzy engine missed, with zero new wrong hits / conflicts.
# We drop ONLY these two — the rest of the benign set is meaningful
# (e.g. 'liquido' separates receita líquida from bruta).
_SBS_DROP_TOKENS = {"prejuizo", "prejuizos"}


def sbs_normalize(s):
    """normalize() + drop SBS-safe dual-sign tokens. Used for dict lookup only."""
    n = normalize(s)
    if not n:
        return n
    return " ".join(t for t in n.split() if t not in _SBS_DROP_TOKENS)

# --------------------------------------------------------------------------- #
# Current / non-current ambiguity
# --------------------------------------------------------------------------- #
# Some captions are shared by a current/non-current TWIN PAIR of SBS fields:
#   * debt       — shortTermLiabilitiesAmount vs longTermLiabilitiesAmount = short- / long-term
#                  CREDITS AND LOANS (user mapping 2026-11-04; "emprestimos e financiamentos")
#   * securities — cashAndSecuritiesAmount (current) vs financialAssetsAmount
#                  (non-current) ("titulos e valores mobiliarios",
#                  "aplicacoes financeiras", "investimentos")
# The twin pairs and their shared captions are declared in
# sbs_label_mapping.json -> ambiguity_groups (built by build_sbs_mapping.py);
# this module just consumes them, so adding a new pair needs no code change.

# Explicit current / non-current qualifiers carried inside a row's own label.
# A row WITH one of these is trusted as-is; a row matching a shared caption
# WITHOUT any qualifier is inherently ambiguous and MUST go through
# code/positional resolution (never silently take one twin).
_QUAL_NONCURRENT = ("nao circulante", "nao corrente", "longo prazo")
_QUAL_CURRENT = ("circulante", "corrente", "curto prazo")


def _section_qualifier(label_norm):
    """'current' / 'noncurrent' / None from the row's own normalized label."""
    # non-current must be tested first ("nao circulante" contains "circulante")
    if any(q in label_norm for q in _QUAL_NONCURRENT):
        return "noncurrent"
    if any(q in label_norm for q in _QUAL_CURRENT):
        return "current"
    return None


# Section markers for positional resolution, per statement scope. HEADERS lead a
# section (items BELOW belong to it -> look UP); SUBTOTALS close a section
# (items ABOVE belong to it -> look DOWN to the next one). The two layouts
# coexist in real data: ITR is header-led, the annual DFP sample is
# subtotal-led with no headers — so both directions must be handled.
# Keyed by the statement bucket so assets and liabilities use the right words.
_SECTION_MARKERS = {
    "BALANCE_LIABILITIES_LST": {
        "header_current": {
            "passivo circulante", "circulante", "passivo corrente",
            "exigivel a curto prazo",
        },
        "header_noncurrent": {
            "passivo nao circulante", "nao circulante", "passivo nao corrente",
            "exigivel a longo prazo",
        },
        "subtotal_current": {
            "total do passivo circulante", "total do circulante",
            "total do passivo corrente", "total do exigivel a curto prazo",
        },
        "subtotal_noncurrent": {
            "total do passivo nao circulante", "total do nao circulante",
            "total do passivo nao corrente", "total do exigivel a longo prazo",
        },
    },
    "BALANCE_ASSETS_LST": {
        "header_current": {
            "ativo circulante", "circulante", "ativo corrente",
            "realizavel a curto prazo",
        },
        "header_noncurrent": {
            "ativo nao circulante", "nao circulante", "ativo nao corrente",
            "ativo realizavel a longo prazo", "realizavel a longo prazo",
        },
        "subtotal_current": {
            "total do ativo circulante", "total do circulante",
            "total do ativo corrente", "total do realizavel a curto prazo",
        },
        "subtotal_noncurrent": {
            "total do ativo nao circulante", "total do nao circulante",
            "total do ativo nao corrente", "total do realizavel a longo prazo",
        },
    },
}


# --------------------------------------------------------------------------- #
# Config / mapping loaders
# --------------------------------------------------------------------------- #
def load_match_config(anchors_path=ANCHORS_PATH):
    """(stopwords, benign, threshold) from anchors.yaml, with safe fallback."""
    try:
        import yaml
        cfg = yaml.safe_load(open(anchors_path, encoding="utf-8"))
        stop = {x for x in cfg.get("stopwords", []) if isinstance(x, str)}
        benign = set(cfg.get("benign_insertions", []))
        thr = cfg.get("match_threshold", _DEFAULT_THRESHOLD)
        return stop or _DEFAULT_STOPWORDS, benign or _DEFAULT_BENIGN, thr
    except Exception:
        return _DEFAULT_STOPWORDS, _DEFAULT_BENIGN, _DEFAULT_THRESHOLD


def load_mapping(path=MAPPING_PATH):
    """Load sbs_label_mapping.json and pre-index the matchable fields."""
    with open(path, encoding="utf-8") as f:
        mapping = json.load(f)
    # Pre-extract the fields that actually have aliases (only those can match).
    variants = {}
    scope = {}
    for fname, spec in mapping["fields"].items():
        al = spec.get("aliases") or []
        if al:
            variants[fname] = al
            scope[fname] = spec.get("statement_scope")
    mapping["_variants"] = variants
    mapping["_scope"] = scope

    # Index ambiguity groups for fast lookup. Per group we keep the twin fields,
    # the home scope, and the set of normalized shared captions.
    groups = mapping.get("ambiguity_groups", [])
    twin_fields = set()
    groups_by_scope = defaultdict(list)
    for g in groups:
        g = {
            "name": g["name"],
            "scope": g["scope"],
            "current": g["current"],
            "noncurrent": g["noncurrent"],
            "shared": set(g.get("shared_aliases_normalized", [])),
            # caption prefixes of the group (debt: «Financiamento(s) …», user decision 2026-12-07) and the words
            # that keep a prefixed caption out of it (leases, related parties, …)
            "prefixes": set(g.get("shared_prefixes_normalized", [])),
            "prefix_exclude": set(g.get("prefix_exclude_normalized", [])),
        }
        twin_fields.add(g["current"])
        twin_fields.add(g["noncurrent"])
        groups_by_scope[g["scope"]].append(g)
    mapping["_ambiguity_by_scope"] = groups_by_scope
    mapping["_twin_fields"] = twin_fields

    # Exact dictionary index on the SBS-only normalization (Stage-3 primary
    # engine). normalized-alias -> set(fields); split into clean (1 field) and
    # conflict (>1 field, e.g. shared twin captions resolved structurally).
    # Both the fuzzy aliases AND any exact-only aliases feed the dict; exact-only
    # aliases (e.g. 'passivo total') are deliberately absent from `variants`, so
    # they match verbatim here but never via the order-insensitive fuzzy stage.
    dict_idx = defaultdict(set)
    for fname, vlist in variants.items():
        for raw in vlist:
            k = sbs_normalize(raw)
            if k:
                dict_idx[k].add(fname)
    for fname, spec in mapping["fields"].items():
        for raw in spec.get("exact_aliases") or []:
            k = sbs_normalize(raw)
            if k:
                dict_idx[k].add(fname)
    mapping["_dict_clean"] = {k: next(iter(v)) for k, v in dict_idx.items() if len(v) == 1}
    mapping["_dict_conflict"] = {k: sorted(v) for k, v in dict_idx.items() if len(v) > 1}

    # Per-field structural address (canonical_ordinal / income_tier /
    # home_statement / allowed_statements / home_section) — used by the scope-gate
    # and structural-validation stages. Read straight from the mapping fields.
    fc = {}
    for fname, spec in mapping["fields"].items():
        fc[fname] = {
            "canonical_ordinal": spec.get("canonical_ordinal"),
            "income_tier": spec.get("income_tier"),
            "income_tier_serasa": spec.get("income_tier_serasa"),
            "home_statement": spec.get("home_statement"),
            "allowed_statements": spec.get("allowed_statements") or [],
            "home_section": spec.get("home_section"),
            "category": spec.get("category"),
            "strict_scope": bool(spec.get("strict_scope")),
        }
    mapping["_field_config"] = fc

    # CVM/B3 code -> SBS field (ITR/DFP filings). Only levels 1..3 (standardized);
    # consumed by the code-first stage when a row carries a CODE_VALUE.
    mapping["_code_map"] = dict(mapping.get("code_map") or {})
    return mapping


# Income-tax expense must never be assigned to a "before-tax" line. A pre-tax
# profit caption ("Lucro/Resultado antes do imposto ... e contribuição social")
# is token-set-IDENTICAL to the income-tax alias ("imposto de renda e
# contribuição social ...") — the only distinguishing word is "antes" ("before"),
# which is a whitelisted benign insertion, so a bag-of-tokens match silently
# flips the pre-tax profit line into the tax field (verified on the DFP cash-flow
# EBT line). This semantic guard drops the tax field from the candidate set
# whenever the label carries a pre-tax marker. Validated on all goldens: the only
# tax-labelled row carrying a marker is exactly the mislabel being corrected.
_PRETAX_MARKERS = (
    "antes do imposto", "antes dos impostos", "antes dos tributos",
    "antes da provisao", "antes do ir", "antes da contribuicao",
    "antes da cs", "antes ir",
)
_INCOME_TAX_FIELD = "incomeTaxExpenseRefundAmount"


def _is_pretax_label(label):
    """True if the label is a 'before-tax' caption (never the tax-expense line)."""
    n = normalize(label)
    return any(mk in n for mk in _PRETAX_MARKERS)


# --------------------------------------------------------------------------- #
# Core matching — DICT-FIRST, then fuzzy fallback.
# --------------------------------------------------------------------------- #
# Primary engine: an exact lookup in the SBS dictionary (built on sbs_normalize).
# A clean hit short-circuits with score 100 (the dictionary carries ~86% of all
# labels and never drifts). A dict CONFLICT (a caption shared by a twin pair)
# returns all conflict fields so the twin stage can resolve them structurally.
# Only on a dict miss do we run the (unchanged) fuzzy anchor_match — measured as
# the right fallback (IDF / stemmer add nothing on this corpus).
def _match_all(label, variants, stop, benign, thr,
               dict_clean=None, dict_conflict=None):
    """
    All SBS fields matching `label`, sorted by score desc, plus the match source.
    Returns (hits, source) with source in {dict, dict_conflict, fuzzy, none}.
    dict_clean / dict_conflict are the prebuilt sbs_normalize indices (optional;
    when omitted the function is pure fuzzy, preserving older call sites).
    """
    pretax = _is_pretax_label(label)

    def _guard(hits, source):
        # Semantic guard: a before-tax line is never the income-tax expense.
        if pretax and any(f == _INCOME_TAX_FIELD for f, _ in hits):
            hits = [(f, s) for f, s in hits if f != _INCOME_TAX_FIELD]
        return (hits, source) if hits else ([], "none")

    if dict_clean is not None:
        n = sbs_normalize(label)
        if n in dict_clean:
            return _guard([(dict_clean[n], 100.0)], "dict")
        if dict_conflict and n in dict_conflict:
            return _guard([(f, 100.0) for f in dict_conflict[n]], "dict_conflict")
    hits = []
    for fname, vlist in variants.items():
        ok, score = anchor_match(vlist, label, stop, benign, thr,
                                 token_fuzzy=SBS_TOKEN_FUZZY)
        if ok:
            hits.append((fname, score))
    hits.sort(key=lambda t: -t[1])
    return _guard(hits, "fuzzy")


def _resolve_twin(group, label_qualifier, code, positional_section):
    """
    Resolve a current/non-current twin ambiguity for one group. Returns
        (field | None, method, reason)
    field is None when undecidable (caller flags needs_review). Priority:
    explicit label qualifier -> CODE_VALUE prefix -> positional section.
    """
    cur, non = group["current"], group["noncurrent"]
    # 1) Explicit qualifier in the row's own label — strongest, self-describing.
    if label_qualifier == "current":
        return cur, "qualifier", "label says current (circulante / curto prazo)"
    if label_qualifier == "noncurrent":
        return non, "qualifier", "label says non-current (nao circulante / longo prazo)"
    # 2) CODE_VALUE prefix (ITR hierarchical codes): x.01 = current, x.02 = non-current.
    if code:
        seg = code.split(".")
        if len(seg) >= 2:
            two = ".".join(seg[:2])
            if two.endswith(".01"):
                return cur, "code", f"code {code} -> current (x.01)"
            if two.endswith(".02"):
                return non, "code", f"code {code} -> non-current (x.02)"
    # 3) Positional section (two-pass scan over the statement's rows).
    if positional_section == "current":
        return cur, "positional", "within current section"
    if positional_section == "noncurrent":
        return non, "positional", "within non-current section"
    # 4) Undecidable.
    return None, "unresolved", "no qualifier, code, or section marker resolvable"


# The section-total SBS field for each (scope, section). A label_null row that
# arithmetically equals the sum of its section's detail rows is that subtotal.
# The liabilities side has THREE blocks (current / non-current / equity), not two
# — a nameless equity subtotal (Total do Patrimônio Líquido) must map to
# shareholdersFundsAmount, never to the non-current total (financialLiabilitiesLongTerm).
# USER MAPPING 2026-11-04: the liabilities SECTION TOTALS are financialLiabilitiesShortTerm /
# financialLiabilitiesLongTerm; shortTermLiabilitiesAmount / longTermLiabilitiesAmount are the
# credits and loans (a detail line, resolved by the debt twin group).
_SECTION_TOTAL_FIELD = {
    ("BALANCE_ASSETS_LST", "current"): "totalCurrentAssetsAmount",
    ("BALANCE_ASSETS_LST", "noncurrent"): "totalFixedAssetsAmount",
    ("BALANCE_LIABILITIES_LST", "current"): "financialLiabilitiesShortTerm",
    ("BALANCE_LIABILITIES_LST", "noncurrent"): "financialLiabilitiesLongTerm",
    ("BALANCE_LIABILITIES_LST", "equity"): "shareholdersFundsAmount",
}

# Equity (Patrimônio Líquido) line-item keywords. A liabilities subtotal whose
# feeding detail rows are equity items is the equity total, not a liability one.
# Validated present across all sample documents.
_EQUITY_KEYWORDS = (
    "capital social", "reserva", "reservas",
    "lucros acumulados", "prejuizos acumulados", "lucros prejuizos acumulados",
    "patrimonio liquido", "acoes em tesouraria", "ajuste de avaliacao",
    "ajustes de avaliacao patrimonial", "participacao dos acionistas nao control",
    "participacao dos nao controladores", "adiantamento para futuro aumento de capital",
    # Result-of-the-period and its appropriations live INSIDE the equity block
    # (they move retained earnings). Without these, an equity subtotal whose
    # detail rows include them fails the all-equity content test and is wrongly
    # ordinal-classified non-current. Only consulted in BALANCE_LIABILITIES scope.
    "resultado do exercicio", "ajustes de exercicios anteriores",
    "distribuicao de lucros", "dividendos distribuidos", "dividendos propostos",
    "lucro liquido do exercicio", "prejuizo do exercicio",
    # Equity lines of the IFRS templates (manual test 2026-12-07, T4 — Braskem 4316809 p2: the unnamed equity total
    # (3.258) failed the all-equity test on «Ágio na aquisição de controlada sob controle comum», «Outros resultados
    # abrangentes» and «Participação de acionistas não controladores em controladas» and took the NON-CURRENT
    # total). Phrases found in the liabilities of the 22 + 21 documents: OCI (8 documents), capital-transaction
    # goodwill, share premium / issue costs, the equity subtotal «Total atribuível aos acionistas …»
    "outros resultados abrangentes", "agio na aquisicao de controlada",
    "transacao de capital", "transacoes de capital", "emissao de acoes",
    "total atribuivel aos acionistas",
)
# «Participação(ões) de / dos (acionistas) não controladores» — the minority interests inside equity; NOT a bare
# «acionistas não controladores»: «Dividendos a pagar a acionistas não controladores» is a current liability, and
# «Mútuo de acionista não controlador» a loan from one (Braskem 4316809, not equity)
_EQUITY_PATTERNS = (
    re.compile(r"\bparticipac(?:ao|oes) (?:de|dos) (?:acionistas )?nao controlador"),
)


def _is_equity_label(label_norm):
    return any(kw in label_norm for kw in _EQUITY_KEYWORDS) or any(p.search(label_norm) for p in _EQUITY_PATTERNS)


def _is_small_span(rows):
    """True if a group's labelled rows span <=2 consecutive pages — then it is a
    short, self-contained statement (no segment-copy risk). Mirrors the Excel
    exporter's rule so empty-label resolution runs on the same rows the report
    will actually show, and never on multi-page NOTE-table noise."""
    pages = sorted({r.get("page_nb") for r in rows
                    if r.get("label") and r.get("page_nb") is not None})
    if len(pages) <= 1:
        return True
    return len(pages) == 2 and pages[1] == pages[0] + 1


def _resolve_empty_label(rows, idx, scope, sections, tree=None, period="AMOUNT_N"):
    """
    Try to assign an SBS field to a label_null row (a subtotal whose name the OCR
    dropped) — balance scopes only, conservative. Returns (field|None, method,
    reason). Never guesses: only an arithmetic section-subtotal match counts.

    Signal: the row's AMOUNT_N equals the running sum of the immediately
    preceding *detail* rows (named, non-subtotal) of the same positional section.
    That marks it as the section total -> the matching totalCurrent/Fixed or
    short/longTerm field. A value equal to an adjacent row (OCR duplicate/shift)
    is explicitly NOT assigned. `period` = AMOUNT_N-1 for a row whose N figure is
    missing (_lost_n), with `tree` built on the N-1 figures.
    """
    if scope not in {"BALANCE_ASSETS_LST", "BALANCE_LIABILITIES_LST"}:
        return None, None, None
    # The sum runs inside ONE account perspective (Controladora and Consolidado figures are
    # never added together): the page's perspective first (consolidated if presented), then
    # any other the row carries. Taking "the first AMOUNT_N cell" of each row mixed them as
    # soon as a row's Controladora cell was empty (a dash) and another's was not.
    page_rows = [r for r in rows if r.get("page_nb") == rows[idx].get("page_nb")]
    order = [_perspective(page_rows, period)] + [_at_key(c) for c in rows[idx].get("columns", [])
                                                 if c.get("period") == period]
    results = [_resolve_empty_label_in(rows, idx, scope, sections, at, tree, period)
               for at in dict.fromkeys(order)]
    return next((res for res in results if res[0] is not None), results[0])


# Subtotal tree of a balance page. A balance nests: details -> block subtotal (e.g. «Realizável a
# longo prazo») -> SECTION total (current / non-current / equity) -> grand total. Only a section
# total is an SBS field; an intermediate block subtotal equals the running sum of its own details
# just as well, so the running-sum test alone cannot tell them apart (Raízen p20: the long-term
# receivables subtotal 22.881.939 took totalFixedAssetsAmount next to the printed «Total do ativo
# não circulante» 79.879.300; 1Q26 p21: two block subtotals of the non-current assets). The tree
# can: a subtotal consumed by a section-level subtotal is intermediate.
_TREE_TOL_ABS = 2.0          # thousands rounding of printed statements
_TREE_TOL_REL = 0.0002


def _subtotal_tree(rows, period="AMOUNT_N"):
    """Stack parse of every page of a balance bucket in print order, inside the page's account
    perspective: a row equal to the sum of the last k>=2 open items (details or subtotals already
    closed) closes them. A subtotal that closes EVERYTHING still open on the page and has a
    subtotal among its children is the page's GRAND total (total assets / total liabilities +
    equity): it sums the section totals, it is not one of them (Guabi p1: unnamed 391.259 =
    231.003 + 160.256). Returns {"parent", "children", "grand", "at": {page: at}}. Built on the
    AMOUNT_N figures; `period` = AMOUNT_N-1 for the rows whose N figure is missing (_lost_n)."""
    parent, children, persp, grand = {}, {}, {}, set()
    pages = defaultdict(list)
    for i, r in enumerate(rows):
        pages[r.get("page_nb")].append(i)
    for pg, idxs in pages.items():
        at = persp[pg] = _perspective([rows[i] for i in idxs], period)
        stack = []
        for i in idxs:
            v = _amount_n(rows[i], at, period)
            if v is None:
                continue
            s, best = 0.0, None
            for k in range(1, len(stack) + 1):
                s += stack[-k][0]
                if k >= 2 and v != 0 and abs(v - s) <= max(_TREE_TOL_ABS, _TREE_TOL_REL * abs(v)):
                    best = k
            if (best is None and stack and not rows[i].get("label") and v != 0
                    and stack[-1][1] not in children and rows[stack[-1][1]].get("label")
                    and abs(v - stack[-1][0]) <= _TREE_TOL_ABS):
                # an UNNAMED row repeating the named line just above = the subtotal of a one-line
                # block (DUTRA p1: «Imobilizado» 7.179 / unnamed 7.179 = «Permanente»; total assets
                # 198.132 = 167.392 + 23.561 + 7.179). As a 1-child node it keeps every sum intact.
                best = 1
            if best:
                kids = [stack[-k][1] for k in range(best, 0, -1)]
                del stack[-best:]
                for kd in kids:
                    parent[kd] = i
                children[i] = kids
                if not stack and any(kd in children for kd in kids):
                    grand.add(i)
            stack.append((v, i))
    return {"parent": parent, "children": children, "grand": grand, "at": persp}


_SECTION_TOTAL_FIELDS = set(_SECTION_TOTAL_FIELD.values())


def _is_intermediate(rows, idx, tree):
    """An unnamed subtotal consumed by a SECTION-level subtotal (one that is itself consumed by a
    higher total, or a printed section total) is an intermediate block subtotal, not an SBS field.
    Except under a printed «Total do passivo» (liabilities only): that line groups the SECTION
    totals (current + non-current liabilities) and is itself summed with the equity total into the
    grand total — its children are the section totals, not blocks (DIMENSIONAL p1, audit 2026-11-04:
    the unnamed 214.180 / 50.606 were taken for block subtotals, so neither section total nor the
    total liabilities got a field and the balance identity never ran)."""
    p = tree["parent"].get(idx)
    if p is None:
        return None
    if normalize(rows[p].get("label") or "") in _TOTAL_LIAB_CAPS:
        return None
    if p in tree["parent"] or rows[p].get("sbs_label") in _SECTION_TOTAL_FIELDS:
        return p
    return None


def _leaf_labels(rows, idx, tree):
    out = []
    for k in tree["children"].get(idx, []):
        if k in tree["children"]:
            out += _leaf_labels(rows, k, tree)
        elif rows[k].get("label"):
            out.append(normalize(rows[k]["label"]))
    return out


def _resolve_empty_label_in(rows, idx, scope, sections, at, tree=None, period="AMOUNT_N"):
    """_resolve_empty_label within one account perspective `at` (an _at_key), on the `period` figures."""
    field_for = _SECTION_TOTAL_FIELD

    def amt_n(r):
        return _amount_n(r, at, period)

    target = amt_n(rows[idx])
    if target is None:
        return None, "empty_label_unresolved", f"no {period} value"

    # OCR duplicate/shift guard: identical to an immediate neighbour's value — unless the subtotal
    # tree proves it is the subtotal of a one-line block summed by the page's grand total.
    tr = tree or {}
    block_of_grand = (tr.get("children", {}).get(idx) == [idx - 1]
                      and tr.get("parent", {}).get(idx) in tr.get("grand", set()))
    for j in (idx - 1, idx + 1):
        if 0 <= j < len(rows) and rows[j].get("label") and not block_of_grand:
            if amt_n(rows[j]) == target:
                return (None, "empty_label_unresolved",
                        f"value {target:g} duplicates neighbour — likely OCR shift")

    # Running sum of preceding contiguous DETAIL rows in the same section,
    # stopping at the previous subtotal/section boundary or a section change.
    # Keep their normalized labels too — their CONTENT identifies the section.
    sect = sections[idx] if idx < len(sections) else None
    run = []
    run_labels = []
    for j in range(idx - 1, -1, -1):
        rj = rows[j]
        if not rj.get("label"):
            break  # hit a previous subtotal (also label_null) -> boundary
        if sections[j] != sect:
            break  # crossed into another section
        v = amt_n(rj)
        if v is not None:
            run.append(v)
            run_labels.append(normalize(rj.get("label") or ""))
    s = sum(run)
    tol = max(2.0, 0.01 * abs(target))
    kids = (tree or {}).get("children", {}).get(idx)
    if run and abs(s - target) <= tol:
        pass
    elif kids and tree["at"].get(rows[idx].get("page_nb")) == at:
        # a section total printed after block subtotals (1Q26 p21: non-current = long-term
        # receivables subtotal + fixed-assets subtotal): the tree proves the sum
        run = [_amount_n(rows[k], at, period) for k in kids]
        run_labels = _leaf_labels(rows, idx, tree)
        s = sum(run)
    elif not run:
        return (None, "empty_label_unresolved",
                "no preceding detail rows to sum")
    else:
        return (None, "empty_label_unresolved",
                f"value {target:g} != sum of preceding items ({s:g})")

    # Arithmetic confirms a section subtotal. Identify WHICH section:
    #   1) CONTENT — if the feeding detail rows are equity items (capital social,
    #      reservas, lucros/prejuizos acumulados, ...), this is the equity total
    #      -> shareholdersFundsAmount. (The liabilities side has 3 blocks, so a
    #      pure current/non-current ordinal would wrongly call equity 'non-current'.)
    #   2) positional marker, if Stage-1 found section headers;
    #   3) ordinal fallback — for docs that lost ALL subheadings, the Nth NON-EQUITY
    #      balance subtotal maps current-then-non-current.
    chosen, note = None, ""
    if scope == "BALANCE_LIABILITIES_LST" and run_labels and \
            all(_is_equity_label(lbl) for lbl in run_labels):
        chosen = "equity"
        note = f"; equity block by content ({len(run_labels)} equity items)"
    elif sect is not None:
        chosen = sect
    else:
        # ordinal among NON-equity subtotals only (equity ones are content-tagged)
        n_before = 0
        for j in range(idx):
            rj = rows[j]
            if rj.get("label") or amt_n(rj) is None:
                continue
            # was that earlier subtotal an equity one? (re-derive cheaply)
            pj = []
            for k in range(j - 1, -1, -1):
                if not rows[k].get("label"):
                    break
                if rows[k].get("label"):
                    pj.append(normalize(rows[k]["label"]))
            if pj and all(_is_equity_label(x) for x in pj):
                continue  # skip equity subtotals in the ordinal count
            n_before += 1
        chosen = "current" if n_before == 0 else "noncurrent"
        note = f"; ordinal fallback (non-equity subtotal #{n_before + 1}, no section markers)"

    field = field_for.get((scope, chosen))
    if field:
        return (field, "empty_label_arith",
                f"= sum of {len(run)} preceding items ({s:g}){note}")
    return (None, "empty_label_unresolved",
            f"subtotal of section {chosen!r} has no SBS total field")


def _at_key(c):
    """Account perspective of a cell: 'consolidado' / 'controladora' / raw lower-cased / ''."""
    a = (c.get("account_type") or "").lower()
    if a.startswith("consolidad"):
        return "consolidado"
    if a.startswith("controlad") or a.startswith("individ"):
        return "controladora"
    return a


def _perspective(rows, period="AMOUNT_N"):
    """The ONE account perspective balance arithmetic runs in for these rows: consolidated if
    presented (user rule 2026-11-04), else the most frequent among their `period` (AMOUNT_N) cells."""
    cnt = Counter(_at_key(c) for r in rows for c in r.get("columns", []) if c.get("period") == period)
    if not cnt:
        return ""
    return "consolidado" if "consolidado" in cnt else cnt.most_common(1)[0][0]


def _amount_n(row, at=None, period="AMOUNT_N"):
    """AMOUNT_N (or `period`) value of a row as a float, or None. `at` (an _at_key) restricts it to one
    account perspective — Controladora and Consolidado figures must never be summed together."""
    for c in row.get("columns", []):
        if c.get("period") == period and (at is None or _at_key(c) == at):
            v = parse_amount(c.get("value"))
            if v is not None:
                return v
    return None


def _lost_n(row):
    """True when a row has no AMOUNT_N figure at all (in any perspective) but an AMOUNT_N-1 one — the
    extraction lost its N cell (audit 2026-11-12, G2, GUABI words-free: agent 6051 lost the 2025 column of the
    right panel — four unnamed liability subtotals came with their N-1 only), or N is printed as a dash. The
    N arithmetic cannot say anything about such a row; its subtotal arithmetic runs in N-1: same rule, same
    subtotal tree, built on the N-1 figures."""
    return _amount_n(row) is None and _amount_n(row, period="AMOUNT_N-1") is not None


def _has_dash(row):
    """A figure line printed with a dash («-»: Stage 1 sign_proof turns a dash the OCR read as «1» into
    one) — not a header line without figures."""
    return any(str(c.get("value") or "").strip() in ("-", "–", "—") for c in row.get("columns", []))


def _fill_sections_by_arithmetic(rows, idxs, scope, sect):
    """
    Page-local, GAP-FILL-ONLY section assignment from the numeric structure,
    for layouts whose section boundaries the marker vocabulary can't read
    (abbreviated subtotals like `PASSIVO CIRC` / `EXIGIVEL L PRAZO` in the
    SERASA/provider dump). A row whose AMOUNT_N equals the running sum of the
    preceding contiguous detail rows is a SUBTOTAL closing a block; blocks are
    labelled in order (1st non-equity = current, next = non-current) with an
    equity block recognised by content (so the liabilities equity total is not
    mislabelled non-current). NEVER overrides a section the marker passes set —
    only fills `None` gaps, so working docs (ITR, annual DFP) are untouched.
    Mutates `sect` in place for the given page's `idxs`.
    """
    at = _perspective([rows[i] for i in idxs])        # one perspective, never Contr + Conso
    vals = [_amount_n(rows[i], at) for i in idxs]
    norms = [normalize(rows[i].get("label") or "") for i in idxs]
    run, run_pos, nonequity = [], [], 0
    last = None          # (value, section) of the block closed last
    for pos, i in enumerate(idxs):
        v = vals[pos]
        if v is None:
            if _amount_n(rows[i]) is None and not _has_dash(rows[i]):
                run, run_pos = [], []      # a line without figures (header) ends the block
            continue                       # a dash (in this perspective or any): contributes 0
        s = sum(run)
        if run and abs(s - v) <= max(2.0, 0.01 * abs(v)):
            # this row closes a block: classify it + its feeding detail rows
            block_labels = [norms[p] for p in run_pos]
            if (scope == "BALANCE_LIABILITIES_LST" and block_labels
                    and all(_is_equity_label(l) for l in block_labels)):
                block = "equity"
            else:
                block = "current" if nonequity == 0 else "noncurrent"
                nonequity += 1
            for p in run_pos + [pos]:
                if sect[idxs[p]] is None:        # gap-fill only — never override
                    sect[idxs[p]] = block
            run, run_pos = [], []
            last = (v, block)
        elif run and last and abs(s + last[0] - v) <= max(2.0, 0.01 * abs(v)):
            # a section total printed AFTER a block subtotal of its own section closes that block +
            # the lines since it (Serasa GRANJA FARIA p3: ATIVO NAO CIRCULANTE 1.419.078 = REALIZAVEL
            # L PRAZO 62.634 + TOT INVESTIMENTOS + IMOBILIZADO + INTANGIVEL — audit 2026-11-04, S1)
            for p in run_pos + [pos]:
                if sect[idxs[p]] is None:
                    sect[idxs[p]] = last[1]
            run, run_pos = [], []
            last = (v, last[1])
        else:
            run.append(v)
            run_pos.append(pos)


# Document types whose balance is a SERASA/provider-style dump: all-caps, no
# CVM codes, abbreviated section markers, frequently split across pages. On these
# the section logic switches to bucket-wide arithmetic (see _compute_sections).
_SERASA_SHAPE_DOC_TYPES = {"SERASA", "UPPERCASE"}


def _has_total_do_markers(rows, scope):
    """True if any row's normalized label is a lexical `total do ...` section
    subtotal (the marker vocabulary the bucket-wide arithmetic replaces). Present
    in DFP / sample2 (full `Total do ativo circulante` wording), absent in the
    SERASA/provider dump (abbreviated `ATIVO CIRCULANTE` / `PASSIVO CIRC`). Used
    as a second, shape-based guard so a code-less DFP-style doc can never slip
    into the bucket-wide branch."""
    markers = _SECTION_MARKERS.get(scope)
    if not markers:
        return False
    total_markers = markers["subtotal_current"] | markers["subtotal_noncurrent"]
    return any(normalize(r.get("label") or "") in total_markers for r in rows)


def _is_serasa_shape(rows, scope, document_type):
    """Whether `_compute_sections` should run BUCKET-WIDE arithmetic for this
    balance bucket instead of the page-local marker passes.

    Combined gate (must satisfy ALL): the doc type is a SERASA/provider dump
    (clean Stage-1 signal), AND no row carries a CVM/B3 `code` (ITR/DFP are
    code-driven and never this shape), AND no lexical `total do ...` subtotal is
    present (DFP/sample2 carry these; their sections must stay page-local so the
    annual DFP's repeated balance copies are never summed across pages). The
    doc-type clause alone would suffice today, but the code/marker clauses are a
    cheap defence-in-depth that keeps DFP/ITR structurally out of this branch."""
    if document_type not in _SERASA_SHAPE_DOC_TYPES:
        return False
    if scope not in _BALANCE_SCOPES:
        return False
    if any(r.get("code") for r in rows):
        return False
    if _has_total_do_markers(rows, scope):
        return False
    if _is_total_first(rows):
        return False
    return True


def _is_total_first(rows):
    """True for an accounting-system «balancete» dump that prints every group total ABOVE its lines
    (Benoit / Uniar, audit 2026-11-04): on every balance page the first line with figures is the
    side's grand total (ATIVO / PASSIVO = the page's largest figure). There the section HEADERS lead
    (CIRCULANTE / PASSIVO NÃO CIRCULANTE carry their totals and open their block), so the page-local
    marker passes apply; the SERASA-shape arithmetic (a block CLOSED by its running-sum subtotal)
    finds no block at all and left every section empty (Benoit: a non-current «FORNECEDORES» summed
    into trade creditors)."""
    pages = defaultdict(list)
    for r in rows:
        v = _amount_n(r)
        if v is not None:
            pages[r.get("page_nb")].append(abs(v))
    return bool(pages) and all(len(v) >= 3 and v[0] >= max(v) for v in pages.values())


_CODE_SECTION = {"1.01": "current", "1.02": "noncurrent", "2.01": "current", "2.02": "noncurrent",
                 "2.03": "equity"}


def _code_section(code):
    """Balance section from a CVM account code ('2.01.04.01' -> current), or None."""
    seg = str(code or "").split(".")
    return _CODE_SECTION.get(".".join(seg[:2])) if len(seg) >= 2 else None


def _compute_sections(rows, scope, serasa_shape=False):
    """
    Assign each row a positional balance section ('current'/'noncurrent'/None)
    using BOTH header-led and subtotal-led layouts, page-locally. `scope`
    selects the asset vs liability marker vocabulary.

    Three passes per page:
      * forward    — a HEADER sets the section for itself and rows below it.
      * backward   — a SUBTOTAL claims itself and rows above it that the forward
                     pass left unset (subtotal-led layout, e.g. annual DFP).
      * arithmetic — gap-fill ONLY: for rows still None, infer the section from
                     the numeric subtotal structure (handles abbreviated /
                     OCR-mangled boundary wording the markers can't read, e.g.
                     provider's `PASSIVO CIRC` / `EXIGIVEL L PRAZO`). Never
                     overrides a marker-derived section.

    `serasa_shape` (see _is_serasa_shape) switches to a single, BUCKET-WIDE
    arithmetic pass: on that shape the page-local passes are unsafe — the logical
    balance is split across pages (so a block's detail rows and its subtotal land
    on different pages, defeating page-local arithmetic) and a bare `ativo
    circulante` line is a CLOSING subtotal carrying the block sum, not an opening
    header, so the forward pass would wrongly stamp `current` on the non-current
    rows below it. Summing the whole bucket in document order sidesteps both.
    Returns list[str|None] aligned to `rows`.
    """
    markers = _SECTION_MARKERS.get(scope)
    n = len(rows)
    sect = [None] * n
    if not markers:
        return sect
    # CVM codes ARE the section (x.01 current, x.02 non-current, 2.03 equity — the twin stage already
    # trusts them): authoritative where present, the marker / arithmetic passes fill the rest. Without
    # it a header-led ITR page lost its sections wherever the marker wording differs (audit
    # 2026-11-04, P6: Unipar trade creditors).
    for i, r in enumerate(rows):
        sect[i] = _code_section(r.get("code"))

    # SERASA/provider shape: bucket-wide arithmetic is the AUTHORITATIVE (not
    # gap-fill) section source. Blocks close at their running-sum subtotal,
    # ordered current -> non-current, with an equity block recognised by content.
    if serasa_shape:
        _fill_sections_by_arithmetic(rows, list(range(n)), scope, sect)
        return sect

    h_cur = markers["header_current"]
    h_non = markers["header_noncurrent"]
    s_cur = markers["subtotal_current"]
    s_non = markers["subtotal_noncurrent"]

    norms = [normalize(r.get("label") or "") for r in rows]
    pages = [r.get("page_nb") for r in rows]

    # group row indices by page (sections never cross a page break)
    page_spans = defaultdict(list)
    for i in range(n):
        page_spans[pages[i]].append(i)

    for _, idxs in page_spans.items():
        # forward: headers lead (never over a code-given section)
        cur = None
        for i in idxs:
            nm = norms[i]
            if nm in h_cur:
                cur = "current"
            elif nm in h_non:
                cur = "noncurrent"
            if sect[i] is None:
                sect[i] = cur
        # backward: subtotals close (fill gaps the forward pass left None)
        cur = None
        for i in reversed(idxs):
            nm = norms[i]
            if nm in s_cur:
                cur = "current"
            elif nm in s_non:
                cur = "noncurrent"
            if sect[i] is None:
                sect[i] = cur
        # arithmetic: fill any remaining None from the numeric subtotal structure
        if scope in ("BALANCE_ASSETS_LST", "BALANCE_LIABILITIES_LST") \
                and any(sect[i] is None for i in idxs):
            _fill_sections_by_arithmetic(rows, idxs, scope, sect)
    return sect


# --------------------------------------------------------------------------- #
# Stage-3 pipeline — six small, independently-testable stages.
# --------------------------------------------------------------------------- #
# label_statements orchestrates them in two passes:
#   PASS 1 (per statement bucket)
#     _stage_code_match      code-first labelling (CVM codes, ITR/DFP)  [pt.ITR]
#     _stage_match           dict-first match + scope tie-break (non-twin path)
#     _stage_twin_section    current/non-current twin resolution
#     _stage_empty_label     nameless balance subtotal recovery
#   PASS 2 (document-level — needs every bucket labelled first)
#     _stage_scope_gate      block out-of-scope (keep if no in-home copy)  [pt.1]
#     _stage_struct_validate income tier order + balance side check (flag) [pt.5]
#     _stage_balance_liability_totals  arithmetic totalLiabilities (ST+LT) +
#                            equity-in-long-term fix, per balance identity  [pt.TL]
#     _stage_dedup           tag same name+account_type+value duplicates   [pt.6]
_BALANCE_SCOPES = {"BALANCE_ASSETS_LST", "BALANCE_LIABILITIES_LST"}


def _amount_token(value):
    """A figure as compared by the dedup: the PARSED number when it parses ('-13.534.197' and
    '(13.534.197)' are one figure — WEG p14 / p48, audit 2026-11-04), else the token as printed."""
    v = parse_amount(value)
    return repr(v) if v is not None else (value or "")       # exact: EPS 0,66015 != 0,65999


def _row_amounts_key(row):
    """(account_type, period, value) signature of a row's columns — dedup key."""
    return tuple(sorted(
        (c.get("account_type") or "", c.get("period") or "", _amount_token(c.get("value")))
        for c in row.get("columns", [])))


def _stage_code_match(rows, stmt_name, mapping, stats):
    """Stage 0a — code-first labelling for filings that carry CVM/B3 codes.

    A row whose `code` is in the standardized level-1..3 map (mapping._code_map)
    is labelled directly from the code: an authoritative, OCR-robust signal that
    does not depend on the line text. Sets sbs_match_source='code', score 100,
    and marks the row resolved so the downstream text stages leave it alone. Rows
    without a mapped code are untouched and flow on to text matching. The code is
    trusted as-is even where its home statement differs from the current bucket
    (cross_scope is annotated); the document-level scope-gate still applies.
    """
    code_map = mapping.get("_code_map") or {}
    if not code_map:
        return stats
    scope_of = mapping["_scope"]
    fc = mapping.get("_field_config", {})
    for row in rows:
        field = code_map.get(row.get("code"))
        if not field:
            continue
        row["sbs_label"] = field
        row["sbs_match_method"] = "code"
        row["sbs_match_source"] = "code"
        row["sbs_match_score"] = 100.0
        row["_sbs_code_locked"] = True  # internal: text stages skip this row
        allowed = fc.get(field, {}).get("allowed_statements") or []
        home = scope_of.get(field)
        in_scope = (home is None or home == stmt_name or stmt_name in allowed)
        row["sbs_scope"] = "in_scope" if in_scope else "cross_scope"
        stats["scope_in" if in_scope else "scope_cross"] += 1
        stats["row_matched"] += 1
        stats["method_code"] += 1
        stats[f"field_{field}"] += 1
    return stats


def _stage_match(rows, stmt_name, mapping, match_cfg, stats):
    """Stage 0 — dict-first match + the non-twin scope tie-break. Sets sbs_label,
    sbs_match_method, sbs_match_score, sbs_match_source, sbs_scope."""
    variants = mapping["_variants"]
    scope_of = mapping["_scope"]
    fc = mapping.get("_field_config", {})
    dict_clean = mapping.get("_dict_clean")
    dict_conflict = mapping.get("_dict_conflict")
    stop, benign, thr = match_cfg

    for row in rows:
        if row.get("_sbs_code_locked"):
            continue  # already labelled by the code-first stage
        label = row.get("label")
        if not label:
            continue
        hits, source = _match_all(label, variants, stop, benign, thr,
                                  dict_clean, dict_conflict)
        if not hits:
            stats["row_unmatched"] += 1
            continue

        decided = method = candidates = None
        tie = None
        if len(hits) == 1:
            decided, method = hits[0][0], ("dict" if source == "dict" else "unique")
        else:
            # Tie: statement scope first, then a clear top score, else flag.
            scoped = [(f, s) for f, s in hits if scope_of.get(f) == stmt_name]
            if len(scoped) == 1:
                decided, method, hits = scoped[0][0], "scope", scoped
            else:
                pool = scoped or hits
                top = pool[0][1]
                leaders = [f for f, s in pool if s >= top - 1e-9]
                if len(leaders) == 1:
                    decided, method, hits = leaders[0], "scope", pool
                else:
                    method = "unresolved_ambiguous"
                    candidates = sorted({f for f, _ in pool})
                    hits = pool
                    # A tie is NOT flagged here: the twin stage may still resolve it (qualifier / CVM code /
                    # section), and a tie of fields none of which belongs to this statement (a cash-flow
                    # «Aplicações financeiras»: cash vs non-current financial assets, both balance fields) is
                    # a scope question for the scope gate. Flagging it here made the review permanent
                    # («needs_review is never cleared»): COBASI p21 / ITR_15 1.01.02, audit 2026-11-12.
                    allowed_here = [f for f in candidates
                                    if scope_of.get(f) == stmt_name
                                    or stmt_name in (fc.get(f, {}).get("allowed_statements") or [])]
                    tie = "pending" if allowed_here else "out_of_scope"

        row["sbs_label"] = decided
        row["sbs_match_method"] = method
        row["sbs_match_source"] = source
        if decided is not None:
            best = max((s for f, s in hits if f == decided), default=None)
            if best is not None:
                row["sbs_match_score"] = round(best, 1)
            fsc = scope_of.get(decided)
            in_scope = (fsc is None or fsc == stmt_name)
            row["sbs_scope"] = "in_scope" if in_scope else "cross_scope"
            stats["scope_in" if in_scope else "scope_cross"] += 1
            stats["row_matched"] += 1
            stats[f"method_{method}"] += 1
            stats[f"field_{decided}"] += 1
        if candidates is not None:
            row["sbs_candidates"] = candidates
        if tie:
            row["_sbs_tie"] = tie
    return stats


def _stage_settle_ties(rows, stats, clear_positional=False):
    """End of PASS 1 for one bucket: a tie of the match stage the twin stage did not settle is flagged now. A
    twin resolved by its own qualifier («circulante») or by its CVM code (x.01 / x.02) is decided — no review, no
    candidates left (ITR_15 1.01.02 «Aplicações Financeiras» -> current by its code, audit 2026-11-12, I3); one
    resolved by the positional section keeps the review (a section from markers / arithmetic), except on a
    SERASA-shape bucket where that section is the deterministic bucket-wide arithmetic (`clear_positional`).
    Out-of-scope ties wait for the scope gate (PASS 2)."""
    for row in rows:
        if row.get("_sbs_tie") != "pending":
            continue
        row.pop("_sbs_tie")
        method = row.get("sbs_match_method")
        if row.get("sbs_label") is None:
            row["needs_review"] = True
            stats["row_sbs_needs_review"] += 1
        elif method in ("qualifier", "code") or (method == "positional" and clear_positional):
            row.pop("sbs_candidates", None)
            stats["twin_tie_settled"] += 1
        else:
            row["needs_review"] = True
            stats["row_sbs_needs_review"] += 1
    return stats


_TAX_COMPONENTS = {"corrente", "correntes", "diferido", "diferidos", "corrente e diferido",
                   "correntes e diferidos"}
# Words of an income-tax line. Between the pre-tax and the post-tax line a DRE prints only the tax
# and, sometimes, profit sharing / minority interests (no tax word): a line carrying one of these is
# a tax line whatever its wording — «Despesa de imposto de renda e contribuição social correntes»
# (DIMENSIONAL p2), «(-) DESPESA COM IMPOSTOS» + «-PROVISÃO P/ IR» / «-PROVISÃO P/ CS» (Benoit p4),
# bare «Correntes» / «Diferidos» (São Salvador p22, Raízen p22, 1Q26 p23) — audit 2026-11-04.
_TAX_WORDS = {"imposto", "impostos", "ir", "irpj", "cs", "csll", "cssl", "contribuicao", "tributos",
              "tributo", "corrente", "correntes", "diferido", "diferidos"}


def _stage_tax_components(rows, stmt_name, stats):
    """Income tax printed as a header + component lines. Between the pre-tax line and the next
    post-tax line (same page), every line WITH figures whose caption carries a tax word (and no
    «antes») is an income-tax line, and an unnamed line equal to the sum of the tax lines just above
    is their printed total. A total printed ABOVE its components is one of the tax lines itself;
    sbs_fields then counts the printed total, not total + components (hierarchy). Positional and
    arithmetic — the words alone match nothing (the pre-tax caption is token-identical to the tax
    alias, see _is_pretax_label)."""
    if stmt_name != "INCOME_STATEMENT_LST":
        return stats
    at = _perspective(rows)
    for i, r in enumerate(rows):
        if r.get("sbs_label") != "pretaxProfitAmount":
            continue
        comps = []
        for j in range(i + 1, len(rows)):
            rj = rows[j]
            if rj.get("page_nb") != r.get("page_nb") or rj.get("sbs_label") == "posttaxProfitAmount":
                break
            if not rj.get("columns"):
                continue
            lab = normalize(rj.get("label") or "")
            toks = set(lab.split())
            if rj.get("label") and toks & _TAX_WORDS and "antes" not in toks                     and rj.get("sbs_label") in (None, _INCOME_TAX_FIELD):
                if not rj.get("sbs_label"):
                    rj["sbs_label"] = _INCOME_TAX_FIELD
                    rj["sbs_scope"] = "in_scope"
                    rj["sbs_match_method"] = "tax_component"
                    rj["sbs_review_reason"] = ("bare current / deferred line between pre-tax and net income"
                                               if lab in _TAX_COMPONENTS else
                                               "tax line between pre-tax and net income")
                    stats["tax_component"] += 1
                comps.append(rj)
            elif not rj.get("label") and comps and not rj.get("sbs_label"):
                vals = [_amount_n(c, at) for c in comps]
                v = _amount_n(rj, at)
                if v is not None and None not in vals and abs(sum(vals) - v) <= len(vals) + 0.5:
                    rj["sbs_label"] = _INCOME_TAX_FIELD
                    rj["sbs_scope"] = "in_scope"
                    rj["sbs_match_method"] = "tax_component_total"
                    rj["sbs_review_reason"] = f"= sum of the {len(comps)} tax components above"
                    stats["tax_component_total"] += 1
                break
    return stats


# Bare asset classes printed in the INVESTING section of a cash-flow statement: the line is the
# acquisition of that class (WEG 6.02.02 «Imobilizado» −1.122.990, 6.02.03 «Intangível» −81.652 —
# audit 2026-11-04, WEG14). The dictionary matches them to the BALANCE fields, which the scope-gate
# rightly blocks in the cash flow; as an outflow of the investing section they are CAPEX.
_BARE_ASSET_CAPTIONS = {"imobilizado", "intangivel", "intangiveis", "imobilizado e intangivel",
                        "ativo imobilizado", "ativo intangivel", "imobilizados", "bens do imobilizado"}


def _stage_capex_asset_lines(statements, stats):
    cf = statements.get("CASH_FLOW_LST") or []
    investing, open_at = set(), None
    for i, r in enumerate(cf):
        code = str(r.get("code") or "")
        if code.startswith("6.02."):
            investing.add(i)
            continue
        if r.get("sbs_label") == "operatingCashFlowAmount":
            open_at = r.get("page_nb")
        elif r.get("sbs_label") == "netCashInvestmentAmount":
            open_at = None
        elif open_at is not None and not code and r.get("page_nb") == open_at:
            investing.add(i)
    for i in sorted(investing):
        r = cf[i]
        if r.get("sbs_label") or not r.get("label") or normalize(r["label"]) not in _BARE_ASSET_CAPTIONS:
            continue
        v = _amount_n(r, _perspective([r]))
        if v is None or v >= 0:
            continue          # a positive asset line in investing is a disposal, not CAPEX
        r.pop("sbs_blocked_reason", None)
        r["sbs_label"] = "capitalExpenditureAmount"
        r["sbs_scope"] = "in_scope"
        r["sbs_match_method"] = "investing_asset_line"
        r["sbs_review_reason"] = "bare asset class in the investing section = its acquisition (outflow)"
        stats["capex_asset_line"] += 1
    return stats


# EBIT = the operating result BEFORE the financial result (user decision 2026-11-04). A «Resultado
# operacional» printed AFTER the financial lines includes them (Uniar «RESULTADO OPERACIONAL» =
# pre-tax; Serasa «RESULT OPERACIONAL» after «RES FINANCEIRO») — not EBIT: its label is withdrawn.
_FIN_RESULT_CAPTIONS = ("resultado financeiro", "result financeiro", "res financeiro",
                        "receitas financeiras", "receita financeira", "rec financeiras",
                        "despesas financeiras", "despesa financeira", "desp financeiras")
_FIN_RESULT_FIELDS = {"interestPaidAmount", "interestIncomeAndSimilarAmount"}
# The top lines of an income statement: a row with one of these fields starts the NEXT statement (a
# Controladora / Consolidado copy on the next page, or a second DRE further down the same page)
_DRE_TOP_FIELDS = {"turnoverAmount", "rawMaterialsAndConsumablesAmount", "grossProfitAmount"}


def _stage_ebit_before_financial(statements, stats):
    """The flag «a financial-result line was printed» runs over the income bucket in print order ACROSS
    pages — a DRE continued on the next page keeps it (Serasa 3029806, 2026-12-07: «RESULT FINANCEIRO» at the
    foot of p3, «RESULT OPERACIONAL» at the top of p4 kept the EBIT label; sbs_fields was right, the Excel
    label was not) — and it is reset by the top lines of the next statement (turnover / COGS / gross profit):
    a second DRE on the same or the next page has its own EBIT (before: the flag was per page — it never
    crossed a page and was never reset inside one)."""
    seen_fin = False
    for r in statements.get("INCOME_STATEMENT_LST") or []:
        lab = normalize(r.get("label") or "")
        if r.get("sbs_label") in _DRE_TOP_FIELDS:
            seen_fin = False
        if r.get("sbs_label") == "operatingProfitAmount" and seen_fin and not r.get("code"):
            r["sbs_label"] = None
            r.pop("sbs_scope", None)
            r["sbs_blocked_reason"] = "after_financial_result"
            r["sbs_review_reason"] = ("operating result printed after the financial result: not EBIT "
                                      "(user rule 2026-11-04)")
            r["needs_review"] = True
            stats["ebit_after_financial"] += 1
            continue
        if r.get("columns") and (r.get("sbs_label") in _FIN_RESULT_FIELDS
                                 or lab.startswith(_FIN_RESULT_CAPTIONS)):
            seen_fin = True
    return stats


def _stage_twin_section(rows, stmt_name, mapping, match_cfg, sections, stats,
                        clear_review=False):
    """Stage 1 — resolve current/non-current twins that matched via a SHARED
    caption (qualifier -> code -> positional section -> needs_review).

    `clear_review` (SERASA-shape buckets only): when a twin is resolved by the
    positional section, the section came from deterministic bucket-wide
    arithmetic, so the resolution is NOT a guess. Clear the ambiguity
    needs_review the match stage raised on a shared-caption (dict_conflict) row
    and drop its now-stale sbs_candidates. The only deliberate exception to the
    project's "needs_review is never cleared" rule, and the reason it is gated to
    the SERASA document type (the lone UPPERCASE golden keeps its flags)."""
    groups_here = mapping.get("_ambiguity_by_scope", {}).get(stmt_name, [])
    if not groups_here:
        return stats
    variants = mapping["_variants"]
    scope_of = mapping["_scope"]
    dict_clean = mapping.get("_dict_clean")
    dict_conflict = mapping.get("_dict_conflict")
    stop, benign, thr = match_cfg

    def shared_match(group, label):
        return anchor_match(sorted(group["shared"]), label, stop, benign, thr,
                            token_fuzzy=SBS_TOKEN_FUZZY)[0]

    for idx, row in enumerate(rows):
        if row.get("_sbs_code_locked"):
            continue  # the code already resolved which twin (e.g. 2.01.04=ST)
        label = row.get("label")
        if not label:
            continue
        hits, _src = _match_all(label, variants, stop, benign, thr,
                                dict_clean, dict_conflict)
        hit_fields = {f for f, _ in hits}
        twin_group = None
        for g in groups_here:
            if hit_fields & {g["current"], g["noncurrent"]} and shared_match(g, label):
                twin_group = g
                break
        by_prefix = False
        if twin_group is None and not hits and not row.get("sbs_label"):
            # a caption matching NO field that starts with a prefix of the group — «Financiamentos Braskem Idesa»
            # (manual test 2026-12-07, T5: user decision, every «Financiamento(s) …» line of the liabilities is a
            # loan) — unless a word of the caption keeps it out (a lease, a related party, a tax instalment, …)
            toks = normalize(label).split()
            for g in groups_here:
                if (toks and toks[0] in g["prefixes"] and not set(toks) & g["prefix_exclude"]
                        and any(parse_amount(c.get("value")) is not None for c in row.get("columns", []))):
                    twin_group, by_prefix = g, True
                    break
        if twin_group is None:
            continue

        qual = _section_qualifier(normalize(label))
        decided, method, reason = _resolve_twin(
            twin_group, qual, row.get("code"), sections[idx])
        if by_prefix and decided is None:
            continue          # a prefixed caption with no section to tell current from non-current: left alone
        row["sbs_review_reason"] = reason
        if decided is None:
            row["sbs_label"] = None
            row["sbs_match_method"] = "unresolved_ambiguous"
            row["sbs_candidates"] = sorted({twin_group["current"], twin_group["noncurrent"]})
            row["needs_review"] = True
            row.pop("sbs_scope", None)
            stats["twin_unresolved"] += 1
        else:
            row["sbs_label"] = decided
            row["sbs_match_method"] = method
            if by_prefix:
                row["sbs_match_source"] = "prefix"
                row.pop("sbs_match_score", None)
                stats["twin_by_prefix"] += 1
            fsc = scope_of.get(decided)
            row["sbs_scope"] = "in_scope" if (fsc is None or fsc == stmt_name) else "cross_scope"
            # Deterministic positional resolution on a SERASA-shape bucket is not a guess: the tie of the
            # match stage is settled without review (_stage_settle_ties, clear_positional) — a needs_review
            # already on the row comes from another stage and stays
            stats["twin_resolved"] += 1
    return stats


def _stage_empty_label(rows, stmt_name, sections, stats):
    """Stage 2 — recover an SBS field for nameless balance subtotals (label
    dropped by OCR), conservatively and arithmetically."""
    if stmt_name not in _BALANCE_SCOPES:
        return stats
    small_span = _is_small_span(rows)
    tree = _subtotal_tree(rows)
    tree_n1 = None
    for idx, row in enumerate(rows):
        if row.get("label"):
            continue
        stats["row_no_label"] += 1
        shown = small_span or str(row.get("page_class", "")).startswith("PRIMARY")
        if not shown:
            continue
        period, tr, on = "AMOUNT_N", tree, ""
        if _lost_n(row):
            # no N figure (lost by the extraction, or a dash): the same arithmetic on the N-1 figures,
            # with the subtotal tree of the N-1 figures (audit 2026-11-12, G2)
            if tree_n1 is None:
                tree_n1 = _subtotal_tree(rows, "AMOUNT_N-1")
            period, tr, on = "AMOUNT_N-1", tree_n1, " (on AMOUNT_N-1: the row has no AMOUNT_N figure)"
            stats["empty_label_on_n1"] += 1
        if idx in tr["grand"]:
            # the page's grand total, printed without a name: on the assets side it IS total
            # assets; on the liabilities side (liabilities + equity) it has no SBS field
            # (totalLiabilitiesAmount = ST + LT, derived in PASS 2 — never the grand total)
            held = any(r.get("sbs_label") == "totalAssetsAmount" and r.get("page_nb") == row.get("page_nb")
                       for r in rows)
            if stmt_name == "BALANCE_ASSETS_LST" and not held:
                row["sbs_label"] = "totalAssetsAmount"
                row["sbs_scope"] = "in_scope"
                row["sbs_match_method"] = "empty_label_arith"
                row["sbs_review_reason"] = "grand total = sum of the section totals" + on
                stats["empty_label_resolved"] += 1
                stats["field_totalAssetsAmount"] += 1
            else:
                row["sbs_match_method"] = "empty_label_grand_total"
                row["sbs_review_reason"] = "grand total (sum of the section totals) — no SBS field" + on
                stats["empty_label_grand_total"] += 1
            continue
        p = _is_intermediate(rows, idx, tr)
        if p is not None:
            # a block subtotal inside a section (e.g. «Realizável a longo prazo»): it has no SBS
            # field, like a detail line — not a review case
            row["sbs_match_method"] = "empty_label_intermediate"
            row["sbs_review_reason"] = (f"intermediate subtotal: part of the subtotal "
                                        f"{rows[p].get('label') or rows[p].get('sbs_label') or 'unnamed'!r}" + on)
            stats["empty_label_intermediate"] += 1
            continue
        ef, em, er = _resolve_empty_label(rows, idx, stmt_name, sections, tr, period)
        if er and on:
            er += on
        if em is None:
            continue
        row["sbs_match_method"] = em
        if er:
            row["sbs_review_reason"] = er
        if ef is not None:
            row["sbs_label"] = ef
            row["sbs_scope"] = "in_scope"
            stats["empty_label_resolved"] += 1
            stats[f"field_{ef}"] += 1
        else:
            row["needs_review"] = True
            stats["empty_label_unresolved"] += 1
    return stats


# CVM 6.01.02 «Variações nos Ativos e Passivos» (indirect cash flow): its lines are the period's CHANGES of
# balance items — receivables, inventories, suppliers, salaries / taxes payable — never an SBS field (audit
# 2026-11-12, I2 = UNP11 of 2026-11-04: Unipar 6.01.02.06 «Salários e Encargos Sociais» took
# totalRemunWagesAmount and 6.01.02.08 «Imposto de Renda e Contribuição Social» incomeTaxExpenseRefundAmount —
# false labels in the Excel; sbs_fields values those fields from the DRE only). Enabled only when the document
# prints the 6.01.02 line itself as «Variações …»: the code is the CVM standard, the caption proves it.
_WC_CODE = "6.01.02"


def _stage_working_capital_changes(statements, stats):
    cf = statements.get("CASH_FLOW_LST") or []
    if not any(r.get("code") == _WC_CODE and normalize(r.get("label") or "").startswith("variac") for r in cf):
        return stats
    for r in cf:
        if str(r.get("code") or "").startswith(_WC_CODE + ".") and r.get("sbs_label"):
            r["sbs_label"] = None
            r.pop("sbs_scope", None)
            r["sbs_blocked_reason"] = "working_capital_change"
            stats["working_capital_blocked"] += 1
    return stats


def _stage_scope_gate(statements, mapping, stats):
    """Stage 3 (точка 1) — block out-of-scope matches. A match whose bucket is
    not in the field's allowed_statements is BLOCKED (sbs_label -> None,
    sbs_blocked_reason set) ONLY if that field is also captured in-home elsewhere
    in this document (no data lost); otherwise the label is KEPT and flagged
    needs_review (recover). Double-home fields are allowed in two statements.
    A `strict_scope` field (mapping, build_sbs_mapping.STRICT_SCOPE — provisions,
    user decision 2026-11-05) is ALWAYS blocked outside its statements: the cash
    flow repeats the balance caption as a flow, never the balance figure."""
    fc = mapping.get("_field_config", {})
    # in-home index: field -> set of buckets where it sits in an allowed statement
    in_home = defaultdict(set)
    for bucket, rows in statements.items():
        for r in rows:
            f = r.get("sbs_label")
            if f and f in fc and bucket in fc[f]["allowed_statements"]:
                in_home[f].add(bucket)

    for bucket, rows in statements.items():
        for r in rows:
            if r.get("_sbs_tie") == "out_of_scope":
                # a tie of fields none of which belongs to this statement: blocked like any out-of-scope match
                # when one of them is held in-home (no data lost) — the flow line is not the balance figure
                r.pop("_sbs_tie")
                cands = r.get("sbs_candidates") or []
                if any(in_home.get(c) or fc.get(c, {}).get("strict_scope") for c in cands):
                    r["sbs_blocked_reason"] = "out_of_scope"
                    stats["scope_blocked_tie"] += 1
                else:
                    r["needs_review"] = True
                    r["sbs_review_reason"] = (f"out-of-scope ({bucket}): {' / '.join(cands)}; "
                                              f"no in-home copy — kept for review")
                    stats["row_sbs_needs_review"] += 1
                continue
            f = r.get("sbs_label")
            if not f or f not in fc:
                continue
            allowed = fc[f]["allowed_statements"]
            if not allowed or bucket in allowed:
                continue
            if in_home.get(f) or fc[f].get("strict_scope"):
                r["sbs_blocked_reason"] = "out_of_scope"
                r["sbs_label"] = None
                r.pop("sbs_scope", None)
                stats["scope_blocked"] += 1
            else:
                r["sbs_scope"] = "cross_scope"
                r["needs_review"] = True
                r["sbs_review_reason"] = (
                    f"out-of-scope ({bucket}); no in-home copy — kept for review")
                stats["scope_recovered"] += 1
    return stats


def _stage_struct_validate(statements, mapping, stats, document_type=None):
    """Stage 4 (точка 5) — FLAG-ONLY structural checks. Income tier order
    (a later tier above an earlier one) and balance asset/liability side
    mismatch raise needs_review; a label is NEVER stripped (order anomalies are
    often OCR row-shuffle, not a wrong label). On a SERASA document the tiers of
    the Serasa template stand where they differ (`income_tier_serasa`: other
    operating income after the EBIT line, EBITDA printed last — audit F4)."""
    fc = mapping.get("_field_config", {})
    side_of = {"BALANCE_ASSETS_LST": "asset", "BALANCE_LIABILITIES_LST": "liab"}

    def tier(f):
        if document_type == "SERASA" and fc[f].get("income_tier_serasa") is not None:
            return fc[f]["income_tier_serasa"]
        return fc[f].get("income_tier")

    # income tier monotonicity, per page-run — on the rows that stay: this stage runs after dedup, and a
    # duplicate (never exported) printed out of place no longer flags its neighbours (Alvorada p4: the net
    # income printed at the top of the DRE flagged the turnover line, audit F4)
    inc = statements.get("INCOME_STATEMENT_LST", [])
    by_page = defaultdict(list)
    for idx, r in enumerate(inc):
        f = r.get("sbs_label")
        if r.get("sbs_duplicate_of") is not None:
            continue
        if f and f in fc and tier(f) \
                and fc[f]["home_statement"] == "INCOME_STATEMENT_LST":
            by_page[r.get("page_nb")].append((idx, tier(f)))
    for _pg, seq in by_page.items():
        for i in range(len(seq) - 1):
            if seq[i][1] > seq[i + 1][1]:
                for j in (seq[i][0], seq[i + 1][0]):
                    inc[j]["needs_review"] = True
                    inc[j].setdefault("sbs_review_reason",
                                      "income tier order anomaly (possible OCR row shuffle)")
                stats["tier_anomaly"] += 1

    # balance asset/liability side mismatch
    for bucket, rows in statements.items():
        if bucket not in side_of:
            continue
        for r in rows:
            f = r.get("sbs_label")
            if not f or f not in fc or r.get("sbs_duplicate_of") is not None:
                continue
            if not fc[f].get("home_section"):
                continue
            home = fc[f].get("home_statement")
            if home in side_of and home != bucket:
                r["needs_review"] = True
                r.setdefault("sbs_review_reason",
                             f"{fc[f].get('category')} field in {bucket} (section mismatch)")
                stats["section_anomaly"] += 1
    return stats


def _stage_serasa_net_income(statements, stats):
    """Stage 5b (SERASA template) — the income statement carries TWO net-income
    lines: 'RESULT EXERCICIO' (profit for the period) followed by 'DIVIDENDOS'
    and then 'RESULTADO LIQUIDO' (= the period profit minus dividends, i.e.
    retained). Both match posttaxProfitAmount, doubling the field. Per the agreed
    semantics, post-tax profit IS the profit for the period (before dividends),
    so the SECOND posttax line — the one appearing AFTER a dividendAmount row —
    is the after-dividend retained figure and is cleared (it has no SBS home).

    Gated to the SERASA document type by the caller, and further guarded to fire
    only on the posttax-after-dividend ordering, so a single net-income statement
    is never touched. The kept (first) posttax line is left untouched.
    """
    inc = statements.get("INCOME_STATEMENT_LST", [])
    seen_dividend = False
    kept_posttax = False
    for r in inc:
        field = r.get("sbs_label")
        if field == "dividendAmount":
            seen_dividend = True
        elif field == "posttaxProfitAmount":
            if seen_dividend and kept_posttax:
                # after-dividend retained profit — not an SBS field.
                r["sbs_label"] = None
                r["sbs_blocked_reason"] = "net_after_dividends"
                r.pop("sbs_scope", None)
                r["needs_review"] = True
                stats["serasa_net_after_dividends"] += 1
            else:
                kept_posttax = True
    return stats


# --------------------------------------------------------------------------- #
# Balance liability totals — arithmetic resolution of totalLiabilitiesAmount.
# --------------------------------------------------------------------------- #
# USER MAPPING 2026-11-04: the section totals are financialLiabilitiesShortTerm (current) and
# financialLiabilitiesLongTerm (non-current); "ST" / "LT" below = those TOTALS (the loans fields
# shortTermLiabilitiesAmount / longTermLiabilitiesAmount play no part here).
# totalLiabilitiesAmount (SBS #23) is "Total liabilities (short-term + long-term
# + provisions)" — liabilities ONLY, EXCLUDING equity. It is therefore NOT the
# Portuguese balance bottom line ("Total do passivo e patrimônio líquido" /
# "Passivo Total"), which is the GRAND TOTAL (liabilities + equity == total
# assets). Text-aliasing the bottom line mislabels the grand total as total
# liabilities, so this field carries NO aliases (see build_sbs_mapping.py) and is
# resolved here, arithmetically, from the identity
#       total assets  ==  short-term + long-term liabilities  +  equity.
# This stage does two related things per balance "cell" (one account_type +
# period — each is its own self-balancing statement):
#   RC#2 fix — some templates (notably Serasa) print a "PASSIVO NÃO CIRCULANTE"
#     subtotal that ALREADY INCLUDES equity. The marker/arithmetic section logic
#     then labels that inflated figure as the non-current total (financialLiabilitiesLongTerm since
#     the user mapping 2026-11-04) and leaves the
#     real long-term line ("EXIGÍVEL A LONGO PRAZO") unlabelled, double-counting
#     equity and breaking the balance identity by exactly the equity amount. When
#     the labelled long-term value equals (assets − short-term) AND a non-zero
#     equity exists AND it differs from (assets − short-term − equity), the long-
#     term label is on the wrong (equity-inclusive) line: demote it and promote
#     the unlabelled line whose value equals the true long-term (assets − ST − EQ).
#   totalLiabilities — relabel a real printed "Total do passivo" line to
#     totalLiabilitiesAmount IFF its value equals short-term + long-term (the true
#     liabilities total); never the grand total. If no such line is printed (the
#     common case — most templates print only the grand total), SYNTHESIZE a
#     derived row carrying ST + LT per cell (sbs_match_method='derived').
# Grand-total captions: liabilities + equity == total assets. A row carrying one
# of these is NEVER total liabilities — used as an explicit exclusion guard so the
# relabel step can never promote a grand-total line even if its value coincides
# with ST + LT (e.g. when long-term liabilities are zero).
_GRAND_TOTAL_CAPS = {
    "total do passivo e patrimonio liquido",
    "total do passivo e do patrimonio liquido",
    "total passivo e patrimonio liquido",
    "total do passivo e patrimonio liquido consolidado",
    "passivo total",
    "passivo e patrimonio liquido",
}
# Captions a true "total liabilities" (ST + LT, equity excluded) line can carry.
_TOTAL_LIAB_CAPS = {
    "total do passivo",
    "total do exigivel",
    "total do passivo exigivel",
    "passivo exigivel",
    "total das obrigacoes",
}


def _cell_value(row, account_type, period):
    """The row's value for one (account_type, period) cell, or None."""
    for c in row.get("columns", []):
        if (c.get("account_type") or "") == account_type and c.get("period") == period:
            return parse_amount(c.get("value"))
    return None


def _cell_keys(row):
    """The (account_type, period) keys a row carries a parseable value for."""
    out = []
    for c in row.get("columns", []):
        if parse_amount(c.get("value")) is not None:
            out.append((c.get("account_type") or "", c.get("period")))
    return out


def _fmt_amount(value):
    """Render a float back to the project's amount string (dot = thousands), so a
    synthesized row round-trips through parse_amount. Integers get dotted
    thousands; a fractional value keeps two decimals with a comma (BR style)."""
    neg = value < 0
    av = abs(value)
    if abs(av - round(av)) < 1e-6:
        s = f"{int(round(av)):,}".replace(",", ".")
    else:
        s = f"{av:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"({s})" if neg else s


def _stage_balance_liability_totals(statements, mapping, stats, document_type=None):
    """Stage 5c — arithmetic totalLiabilitiesAmount + the equity-in-long-term fix.

    Runs over the liabilities bucket using the balance identity
    (assets == current + non-current liabilities + equity) per (account_type, period) cell.
    See the module-level note above for the two corrections it makes. Pure
    arithmetic, self-gating: a no-op on a balance that is already internally
    consistent (DFP/ITR/2-col), active only where a figure double-counts equity
    or where the true liabilities total is not printed as its own line.
    """
    liab = statements.get("BALANCE_LIABILITIES_LST")
    assets = statements.get("BALANCE_ASSETS_LST")
    if not liab:
        return stats

    def tol(v):
        return max(2.0, 0.01 * abs(v))

    # The rows the export shows (selection.row_passes — the single source of truth shared with the Excel,
    # Streamlit and sbs_fields) are preferred when several rows carry the same cell, so the derived total
    # and the identity fills use the very rows the workbook and sbs_fields use. The old proxy «a PRIMARY
    # page» picked a release table the ITR export never shows (COBASI p44, audit 2026-11-12: the derived
    # total liabilities N-1 1.414.146 next to sbs_fields 1.257.379). Without a document type: the proxy.
    import selection as _sel
    if document_type:
        fp = _sel.form_pages(statements, document_type)
        bypass = {id(r): _sel.is_small_span(rows) for rows in statements.values() for r in rows}

        def shown(row):
            return _sel.row_passes(row, document_type, bypass.get(id(row), False), cons_only=False, form_pages=fp)
    else:
        def shown(row):
            return str(row.get("page_class") or "").startswith("PRIMARY")

    def pick(rows, field, key):
        """Value of `field` for cell `key`: the instance the export shows if any, else
        the first in-bucket occurrence (so segment-copy NOTE rows never override the
        real balance)."""
        chosen = None
        for r in rows:
            if r.get("sbs_label") != field:
                continue
            v = _cell_value(r, key[0], key[1])
            if v is None:
                continue
            if shown(r):
                return v
            if chosen is None:
                chosen = v
        return chosen

    # Every cell that the balance is expressed in (from the short-term line — it
    # is always printed, even in the Serasa shape).
    keys = set()
    for r in liab:
        if r.get("sbs_label") == "financialLiabilitiesShortTerm":
            keys.update(_cell_keys(r))
    if not keys:
        return stats

    derived_cols = []  # (key, total_liab_value) to synthesize if not printed
    for key in sorted(keys):
        at, period = key
        ST = pick(liab, "financialLiabilitiesShortTerm", key)
        LT = pick(liab, "financialLiabilitiesLongTerm", key)
        EQ = pick(liab, "shareholdersFundsAmount", key)
        G = pick(assets or [], "totalAssetsAmount", key)

        # RC#2: the labelled long-term value equals (assets − ST) — i.e. it is the
        # equity-inclusive non-current subtotal, not the real long-term liability.
        if (LT is not None and EQ not in (None, 0) and G is not None
                and ST is not None
                and abs(LT - (G - ST)) <= tol(G - ST)
                and abs(LT - (G - ST - EQ)) > tol(EQ)):
            lt_true = G - ST - EQ
            # demote the equity-inclusive long-term row for this cell
            for r in liab:
                if (r.get("sbs_label") == "financialLiabilitiesLongTerm"
                        and _cell_value(r, at, period) is not None
                        and abs(_cell_value(r, at, period) - LT) <= tol(LT)):
                    r["sbs_label"] = None
                    r["sbs_blocked_reason"] = "includes_equity"
                    r["sbs_review_reason"] = (
                        "non-current subtotal includes equity (assets-ST); "
                        "true long-term liabilities relabelled separately")
                    r["needs_review"] = True
                    r.pop("sbs_scope", None)
                    stats["liab_longterm_demoted"] += 1
            # promote the unlabelled line whose value == true long-term
            for r in liab:
                if (r.get("sbs_label") is None and not r.get("sbs_blocked_reason")
                        and _cell_value(r, at, period) is not None
                        and abs(_cell_value(r, at, period) - lt_true) <= tol(lt_true)):
                    r["sbs_label"] = "financialLiabilitiesLongTerm"
                    r["sbs_match_method"] = "balance_identity"
                    r["sbs_match_source"] = "arithmetic"
                    r["sbs_match_score"] = 100.0
                    r["sbs_scope"] = "in_scope"
                    r["sbs_review_reason"] = (
                        "long-term liabilities = assets - short-term - equity")
                    stats["liab_longterm_promoted"] += 1
                    break
            LT = lt_true

        # RC#3: one block of the identity printed but not labelled (1Q26 p22: the equity total
        # 2.106.440 stays unresolved — «Reserva de lucros» is printed WITH its total above its
        # components, so no running sum matches): the unlabelled liabilities line whose value is
        # exactly what the identity leaves for it takes the field.
        def fill(field, need):
            if abs(need) <= 2.0:
                # the identity leaves NOTHING for this block: it is absent (zero), never a printed line
                # — a dash the OCR read as «1» passed the ±2 test and took the field (São Salvador p21
                # «Outras obrigações», audit 2026-11-04, SSA7); sbs_fields values it zero_by_identity
                return None
            for r in liab:
                if (r.get("sbs_label") is None and not r.get("sbs_blocked_reason")
                        and not r.get("sbs_duplicate_of")
                        and _cell_value(r, at, period) is not None
                        and abs(_cell_value(r, at, period) - need) <= 2.0):
                    r["sbs_label"] = field
                    r["sbs_match_method"] = "balance_identity"
                    r["sbs_match_source"] = "arithmetic"
                    r["sbs_match_score"] = 100.0
                    r["sbs_scope"] = "in_scope"
                    r["sbs_review_reason"] = (
                        "= total assets - short-term - long-term" if field == "shareholdersFundsAmount"
                        else "= total assets - short-term - equity")
                    stats[f"liab_identity_fill_{field}"] += 1
                    return need
            return None
        if G is not None and ST is not None:
            if EQ is None and LT is not None:
                EQ = fill("shareholdersFundsAmount", G - ST - LT)
            elif LT is None and EQ is not None:
                LT = fill("financialLiabilitiesLongTerm", G - ST - EQ)

        # totalLiabilitiesAmount = ST + LT (liabilities only, equity excluded).
        if ST is None and LT is None:
            continue
        total_liab = (ST or 0.0) + (LT or 0.0)
        # If a long-term line was never labelled for this cell, the total may be
        # incomplete (the doc may simply have no non-current liabilities, or OCR
        # dropped it) — carry it but flag for a human rather than assert it.
        partial = LT is None

        # relabel a printed "Total do passivo"-type line whose value matches.
        relabelled = False
        for r in liab:
            if r.get("sbs_label") not in (None, "totalLiabilitiesAmount"):
                continue
            if r.get("sbs_blocked_reason"):
                continue
            nlab = normalize(r.get("label") or "")
            v = _cell_value(r, at, period)
            if v is None or nlab not in _TOTAL_LIAB_CAPS or nlab in _GRAND_TOTAL_CAPS:
                continue
            if abs(v - total_liab) <= tol(total_liab):
                if r.get("sbs_label") != "totalLiabilitiesAmount":
                    r["sbs_label"] = "totalLiabilitiesAmount"
                    r["sbs_match_method"] = "balance_identity"
                    r["sbs_match_source"] = "arithmetic"
                    r["sbs_match_score"] = 100.0
                    r["sbs_scope"] = "in_scope"
                    r["sbs_review_reason"] = "total liabilities = current + non-current liabilities"
                    if partial:
                        r["needs_review"] = True
                    stats["total_liab_relabelled"] += 1
                relabelled = True
                break
        if not relabelled:
            derived_cols.append((key, total_liab, partial))

    # Synthesize a single derived totalLiabilitiesAmount row carrying every cell
    # that had no printed total-liabilities line (the common case). One row holds
    # all (account_type, period) cells, mirroring how real total rows are shaped.
    if derived_cols:
        columns = [{"account_type": (at or None), "period": period,
                    "value": _fmt_amount(v)} for (at, period), v, _p in derived_cols]
        partial_any = any(p for _k, _v, p in derived_cols)
        liab.append({
            "label": "Total liabilities (derived = current + non-current)",
            "page_nb": None,
            "page_class": None,
            "columns": columns,
            "needs_review": partial_any,
            "sbs_label": "totalLiabilitiesAmount",
            "sbs_match_method": "derived",
            "sbs_match_source": "arithmetic",
            "sbs_match_score": 100.0,
            "sbs_scope": "in_scope",
            "sbs_review_reason": (
                "derived total liabilities (current + non-current liabilities); "
                "no explicit liabilities-total line in the source"),
            "sbs_derived": True,
        })
        stats["total_liab_derived"] += 1
    return stats


def _page_kind(row):
    """Coarse page class of a row — PRIMARY | NOTE | JUNK | '' — for cross-page
    duplicate matching. NOTE_segment collapses to NOTE; a PRIMARY copy and a NOTE
    copy of the same line therefore keep DIFFERENT kinds, so the SBS dedup never
    merges a note copy onto a primary line (that separation is what the exporter's
    page_class filter relies on). Empty when page_class is missing/unknown."""
    pc = str(row.get("page_class") or "")
    for k in ("PRIMARY", "NOTE", "JUNK"):
        if pc.startswith(k):
            return k
    return ""


def _income_tier_positions(rows, fc):
    """[(idx, tier_float)] for rows labelled with an income field that carries an
    income_tier whose home IS the income statement — the canonical top-to-bottom
    sequence (turnover=1 ... posttaxProfit=9). Used to pick the duplicate-cluster
    survivor that best respects that order. Empty for non-income buckets / fields
    without a tier, so dedup there keeps its first-occurrence behaviour."""
    out = []
    for idx, r in enumerate(rows):
        f = r.get("sbs_label")
        if not f:
            continue
        c = fc.get(f)
        if not c or c.get("home_statement") != "INCOME_STATEMENT_LST":
            continue
        t = c.get("income_tier")
        if t is None:
            continue
        try:
            out.append((idx, float(t)))
        except (TypeError, ValueError):
            continue
    return out


def _seq_inversions(idx, tier, tier_positions):
    """How many other tier-bearing rows sit on the WRONG side of `idx` for its
    tier: an earlier row with a higher tier, or a later row with a lower tier. A
    row in its canonical place (e.g. net income LAST) scores 0; an OCR-displaced
    copy of the same field (net income FIRST) scores many. Lower = better-placed.
    Returns 0 when the row has no tier (so it never biases a non-income cluster)."""
    if tier is None:
        return 0
    bad = 0
    for q, u in tier_positions:
        if q == idx:
            continue
        if (q < idx and u > tier) or (q > idx and u < tier):
            bad += 1
    return bad


def _stage_dedup(statements, mapping, stats):
    """Stage 5 (точка 6) — tag duplicate rows; physical removal is the exporter's
    job (sbs_duplicate_of -> the kept row's index). Two complementary keys, both
    scoped to one statement bucket and both keyed on the same
    (account_type, period, value) amount signature — so Individual vs Consolidado
    perspectives are NEVER merged (they share a name + value but are distinct).

      (a) NAME duplicate — same page + same normalized label + same amounts.
          Catches an OCR re-print of an identical line (incl. one differing only
          by a stripped '(-)' sign); rows the OCR left unlabelled are skipped.

      (b) SBS duplicate  — same sbs_label + same amounts, when the two rows sit on
          the SAME page OR share the SAME page kind (PRIMARY/NOTE/JUNK). Catches
          the same figure RE-WORDED under a different caption that (a) misses
          (e.g. 'CUSTOS DE REVENDA DE MERCADORIAS' vs 'CUSTOS DE MERCADORIAS
          REVENDIDAS', both rawMaterialsAndConsumablesAmount, same amount). The
          page-OR-kind scope extends dedup across the pages of ONE statement copy
          (a note re-stating its own bottom line two pages on) while still NEVER
          merging a NOTE copy onto a PRIMARY line (different kind) — preserving
          the primary-vs-segment-copy separation the exporter depends on.

    SURVIVOR CHOICE — within every duplicate cluster the row KEPT (and shown in
    Excel) is the one BEST RESPECTING the statement's canonical order, not blindly
    the first in document order: the income field's `income_tier` gives that order
    (turnover -> ... -> net income), and we keep the row with the fewest sequence
    inversions (_seq_inversions); ties (and every non-income bucket, where no tier
    exists) fall back to the earliest index, preserving prior behaviour. This fixes
    OCR layouts that print a total (e.g. net income) BOTH at the top and in its
    correct place at the bottom — the bottom copy now survives. The two passes
    share one `survivor()` so removal targets are consistent.

    The SBS pass skips rows already removed by (a) so it never builds chains."""
    fc = mapping.get("_field_config", {})
    for bucket, rows in statements.items():
        tier_positions = _income_tier_positions(rows, fc)
        tier_by_idx = dict(tier_positions)

        def survivor(idxs):
            """Cluster member to KEEP: fewest sequence inversions, then earliest."""
            return min(idxs, key=lambda i: (
                _seq_inversions(i, tier_by_idx.get(i), tier_positions), i))

        dupes = {}  # idx -> kept idx (so the SBS pass skips already-removed rows)

        def tag_cluster(idxs):
            rep = survivor(idxs)
            for i in idxs:
                if i == rep:
                    continue
                rows[i]["sbs_duplicate_of"] = rep
                rows[i]["needs_review"] = True
                dupes[i] = rep
            return rep

        # (a) name-based, page-scoped: cluster by (page, name, amounts).
        name_clusters = defaultdict(list)
        for idx, r in enumerate(rows):
            label = r.get("label")
            if not label:
                continue
            amt = _row_amounts_key(r)
            if not amt or all(v == "" for _, _, v in amt):
                continue
            # two lines with different CVM codes are two lines of the form, never a re-print (ZAMP /
            # Unipar diluted vs basic EPS «ON» / «PNB» 3.99.02.01 vs 3.99.01.01 — audit 2026-11-04)
            name_clusters[(r.get("page_nb"), normalize(label), amt, r.get("code"))].append(idx)
        for _k, idxs in name_clusters.items():
            if len(idxs) < 2:
                continue
            tag_cluster(idxs)
            stats["duplicate_tagged"] += len(idxs) - 1

        # (b) SBS-based, same-page-or-same-kind, within the bucket. First split
        # each (sbs_label, amounts) group into page-OR-kind connected clusters
        # (skipping rows already removed by (a)), THEN pick each cluster's survivor
        # by canonical order — so the kept row is the best-placed one, not a seed.
        groups = defaultdict(list)
        for idx, r in enumerate(rows):
            f = r.get("sbs_label")
            if not f:
                continue
            amt = _row_amounts_key(r)
            if not amt or all(v == "" for _, _, v in amt):
                continue
            # a coded parent and its only child carry the same field and figures but are both printed
            # form lines (the Excel shows the form; sbs_fields counts the parent once — hierarchy)
            groups[(f, amt, r.get("code"))].append(idx)
        for _grp_key, idxs in groups.items():
            members = [i for i in idxs if i not in dupes]
            if len(members) < 2:
                continue
            # group members into clusters joined by same page OR same kind
            clusters = []  # list of {"members": [...], "sigs": [(pg, kind), ...]}
            for idx in members:
                pg, kind = rows[idx].get("page_nb"), _page_kind(rows[idx])
                hit = None
                for cl in clusters:
                    if any(pg == cpg or (kind and kind == ck)
                           for cpg, ck in cl["sigs"]):
                        hit = cl
                        break
                if hit is None:
                    clusters.append({"members": [idx], "sigs": [(pg, kind)]})
                else:
                    hit["members"].append(idx)
                    hit["sigs"].append((pg, kind))
            for cl in clusters:
                if len(cl["members"]) < 2:
                    continue
                tag_cluster(cl["members"])
                stats["duplicate_tagged"] += len(cl["members"]) - 1
                stats["duplicate_tagged_sbs"] += len(cl["members"]) - 1
    return stats


# --------------------------------------------------------------------------- #
# Statement-level labelling (orchestrator)
# --------------------------------------------------------------------------- #
def label_statements(statements, mapping, match_cfg, stats=None, document_type=None):
    """
    Stamp `sbs_label` (+ scope / method / score / structural flags) on every row
    in `statements` (mutates in place), via the Stage-3 pipeline. `document_type`
    (from Stage 1) gates type-specific stages; when None, only the generic stages
    run (so older callers keep working unchanged).

    Row fields produced:
      * sbs_label          : resolved SBS Field Name, or None
      * sbs_match_method   : code | dict | unique | scope | qualifier |
                             positional | unresolved_ambiguous |
                             empty_label_arith | empty_label_unresolved |
                             balance_identity | derived
      * sbs_derived        : true on a Stage-3-synthesized total row (no source line)
      * sbs_match_source   : code | dict | dict_conflict | fuzzy  (matched engine)
      * sbs_match_score    : fuzzy score (100 for an exact dict hit)
      * sbs_scope          : in_scope | cross_scope
      * sbs_candidates     : competing fields, only when left unresolved
      * sbs_review_reason  : human-readable note
      * sbs_blocked_reason : 'out_of_scope' when the scope-gate cleared a label
      * sbs_duplicate_of   : index of the kept row this one duplicates (точка 6)
      * needs_review       : OR-ed true on any uncertainty (never cleared)

    Returns a stats Counter-dict.
    """
    if stats is None:
        stats = Counter()
    balance_or_twin = mapping.get("_ambiguity_by_scope", {})

    # Drop any rows a PRIOR run of this stage synthesized (the derived
    # totalLiabilitiesAmount line). They are not source data, so re-labelling an
    # already-labelled output must not accumulate them — keeps the stage idempotent.
    for rows in statements.values():
        rows[:] = [r for r in rows if not r.get("sbs_derived")]

    # Rows outside the statement zone (Serasa analysis sections: indices, evolucao, the
    # Serasa "fluxo de caixa", indicadores — tagged by Stage 1) are NOT statement lines:
    # they are never labelled and never take part in scope-gate / dedup decisions. The
    # stages run on a view without them; rows a stage appends (the derived total) are
    # merged back into the caller's lists at the end. Column-header lines the provider
    # returned as figures (`non_figure_line`, Stage 1 step 4d) are excluded the same way.
    full = statements
    statements = {k: [r for r in rows if not (r.get("serasa_analysis") or r.get("non_figure_line")
                                              or r.get("other_statement"))]
                  for k, rows in full.items()}

    # PASS 1 — per-bucket match + structural resolution.
    for stmt_name, rows in statements.items():
        groups_here = balance_or_twin.get(stmt_name, [])
        serasa_shape = _is_serasa_shape(rows, stmt_name, document_type)
        sections = (_compute_sections(rows, stmt_name, serasa_shape=serasa_shape)
                    if (groups_here or stmt_name in _BALANCE_SCOPES)
                    else [None] * len(rows))
        # On a SERASA-shape bucket the section comes from deterministic
        # arithmetic (the running-sum subtotal proves it), so a positionally
        # resolved twin is NOT a guess -> clear the ambiguity review flag.
        # Restricted to document_type SERASA: the lone UPPERCASE golden keeps
        # its existing positional-twin flags (no regression), while still
        # benefiting from the same bucket-wide sections.
        clear_twin = serasa_shape and document_type == "SERASA"
        _stage_code_match(rows, stmt_name, mapping, stats)
        _stage_match(rows, stmt_name, mapping, match_cfg, stats)
        _stage_twin_section(rows, stmt_name, mapping, match_cfg, sections,
                            stats, clear_review=clear_twin)
        _stage_settle_ties(rows, stats, clear_positional=clear_twin)
        _stage_empty_label(rows, stmt_name, sections, stats)
        _stage_tax_components(rows, stmt_name, stats)
        if stmt_name in _BALANCE_SCOPES:
            # keep the balance section of every labelled row: sbs_fields counts only the
            # CURRENT rows of the *_CURRENT fields (trade debtors / creditors, stock)
            for row, sec in zip(rows, sections):
                if sec and row.get("sbs_label"):
                    row["sbs_section"] = sec
                else:
                    row.pop("sbs_section", None)

    # PASS 2 — document-level stages (need all buckets labelled first).
    _stage_working_capital_changes(statements, stats)     # before the scope gate: no cross-scope review on them
    _stage_scope_gate(statements, mapping, stats)
    _stage_capex_asset_lines(statements, stats)
    _stage_ebit_before_financial(statements, stats)
    if document_type == "SERASA":
        _stage_serasa_net_income(statements, stats)
    # Arithmetic totalLiabilitiesAmount + equity-in-long-term fix. Runs after the
    # ST/LT/EQ labels are stable (scope-gate) and before dedup, so any relabelled
    # or synthesized total participates in deduplication consistently.
    _stage_balance_liability_totals(statements, mapping, stats, document_type)
    _stage_dedup(statements, mapping, stats)
    # FLAG-ONLY order / side checks LAST (since 2026-12-07, audit F4), on the final labels: after the Serasa
    # second net-income line lost its label (RESULT EXERCICIO · DIVIDENDOS · RESULTADO LIQUIDO is the template
    # order, not an anomaly) and after dedup (a duplicate printed out of place is skipped). The stage only
    # sets needs_review — no stage after it reads that flag.
    _stage_struct_validate(statements, mapping, stats, document_type)

    # Strip internal bookkeeping that must not reach the public output.
    for rows in statements.values():
        for row in rows:
            row.pop("_sbs_code_locked", None)
            row.pop("_sbs_tie", None)
    # Merge rows a stage appended to the view (the derived total) back into the caller's lists.
    for k, rows in statements.items():
        have = {id(r) for r in full[k]}
        full[k].extend(r for r in rows if id(r) not in have)
    # sbs_duplicate_of: the stages index the VIEW (without the Serasa analysis / non-figure / other-
    # statement rows); the public field is the index of the kept row in the bucket's FULL list — it
    # pointed at a DVA line before (ZAMP INCOME_STATEMENT_LST[72] -> 40, audit 2026-11-04 P15)
    for k, rows in statements.items():
        pos = {id(r): i for i, r in enumerate(full[k])}
        for r in rows:
            d = r.get("sbs_duplicate_of")
            if isinstance(d, int) and 0 <= d < len(rows):
                r["sbs_duplicate_of"] = pos[id(rows[d])]
    return stats


def annotate_output(output, mapping=None, match_cfg=None):
    """
    Annotate a full structure_ocr output dict (with a 'statements' key).
    Reads `document_type` from the output to gate type-specific stages.
    Returns stats. Mutates output in place.
    """
    if mapping is None:
        mapping = load_mapping()
    if match_cfg is None:
        match_cfg = load_match_config()
    statements = output.get("statements", {})
    return label_statements(statements, mapping, match_cfg,
                            document_type=output.get("document_type"))


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _print_stats(stats, total_rows):
    print("=" * 60)
    print("SBS LABELLING")
    print("=" * 60)
    matched = stats.get("row_matched", 0)
    print(f"  rows total (labeled)   : {total_rows}")
    print(f"  rows matched -> sbs    : {matched}")
    print(f"  rows unmatched         : {stats.get('row_unmatched', 0)}")
    print(f"  rows without a label   : {stats.get('row_no_label', 0)}")
    print(f"  in_scope / cross_scope : {stats.get('scope_in', 0)} / {stats.get('scope_cross', 0)}")
    print(f"  sbs needs_review       : {stats.get('row_sbs_needs_review', 0)}")
    print("  pipeline stages:")
    print(f"      twin resolved/open    : {stats.get('twin_resolved', 0)} / {stats.get('twin_unresolved', 0)}")
    print(f"      empty-label res/open  : {stats.get('empty_label_resolved', 0)} / {stats.get('empty_label_unresolved', 0)}")
    print(f"      scope-gate block/keep : {stats.get('scope_blocked', 0)} / {stats.get('scope_recovered', 0)}")
    print(f"      struct flags tier/side: {stats.get('tier_anomaly', 0)} / {stats.get('section_anomaly', 0)}")
    print(f"      totalLiab relabel/deriv: {stats.get('total_liab_relabelled', 0)} / {stats.get('total_liab_derived', 0)}")
    print(f"      LT promote/demote (RC2): {stats.get('liab_longterm_promoted', 0)} / {stats.get('liab_longterm_demoted', 0)}")
    print(f"      duplicates tagged     : {stats.get('duplicate_tagged', 0)}")
    print("  resolution methods:")
    for k in sorted(stats):
        if k.startswith("method_"):
            print(f"      {k[7:]:22}: {stats[k]}")
    print("  per SBS field:")
    fld = sorted(((k[6:], v) for k, v in stats.items() if k.startswith("field_")),
                 key=lambda t: -t[1])
    for name, n in fld:
        print(f"      {name:34}: {n}")
    print("=" * 60)


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    ap = argparse.ArgumentParser(
        description="Stamp sbs_label on a structured_output JSON.")
    ap.add_argument("input", help="structured_output JSON (from structure_ocr.py)")
    ap.add_argument("-o", "--output",
                    help="output path (default: overwrite input). Ignored with --dry-run.")
    ap.add_argument("--mapping", default=MAPPING_PATH, help="sbs_label_mapping.json")
    ap.add_argument("--dry-run", action="store_true",
                    help="report only; do not write")
    args = ap.parse_args()

    with open(args.input, encoding="utf-8") as f:
        output = json.load(f)

    mapping = load_mapping(args.mapping)
    match_cfg = load_match_config()

    total_rows = sum(
        1 for rows in output.get("statements", {}).values()
        for r in rows if r.get("label")
    )
    stats = annotate_output(output, mapping, match_cfg)
    _print_stats(stats, total_rows)
    # the per-field values depend on the labels just stamped: recompute them (sbs_fields.py)
    try:
        import sbs_fields
        with open(args.mapping, encoding="utf-8") as f:
            output["sbs_fields"] = sbs_fields.compute(output, json.load(f).get("fields", {}))
        chk = output["sbs_fields"]["checks"]
        print(f"  sbs_fields: {len(output['sbs_fields']['fields'])} fields valued, identity checks "
              f"{sum(c['ok'] for c in chk)} ok / {sum(not c['ok'] for c in chk)} failed")
    except Exception as exc:  # pragma: no cover
        print(f"  sbs_fields: not recomputed ({exc})")

    if args.dry_run:
        print("\n(dry-run: nothing written)")
        return

    out_path = args.output or args.input
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
    print(f"\nЗаписано: {out_path}")


if __name__ == "__main__":
    main()
