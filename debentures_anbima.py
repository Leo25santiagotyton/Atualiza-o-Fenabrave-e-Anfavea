"""
Debêntures no mercado secundário (ANBIMA)
-----------------------------------------
Baixa o arquivo diário de taxas indicativas de debêntures da ANBIMA, filtra os
papéis dos emissores acompanhados (Simpar, JSL, Movida, Vamos, Automob,
Localiza, Randoncorp, Frasle, Armac, Priner, Tupy, Mills, Iochpe-Maxion, Voke, Vrental) e mantém o histórico dia a dia em
alerts/debentures.json, que alimenta a aba "Crédito" do painel.

Na primeira execução, busca também os últimos ~2 meses para já ter histórico.

Uso:
  python debentures_anbima.py
  python debentures_anbima.py --dias 60   # tenta preencher até 60 dias para trás
"""

import argparse
import json
import os
import re
import sys
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

from alerta_acoes import BRT, HEADERS
from curva_b3 import fetch_taxa_swap
import cra_anbima
from b3_derivativos import fetch_usd_market
from b3_bdi import fetch_bdi_trades
from curvas_anbima import fetch_di_pre, fetch_ettj, fetch_titulos, interp, swap_ipca
from negocios_snd import fetch_agenda, fetch_details, fetch_pu_historico, fetch_registered, fetch_trades
from alerta_acoes import DASHBOARD_URL, br, send_email

OUT_DIR = Path(__file__).parent / "alerts"
DEB_FILE = OUT_DIR / "debentures.json"
URL = "https://www.anbima.com.br/informacoes/merc-sec-debentures/arqs/db{d:%y%m%d}.txt"
KEEP_DAYS = 400
FAVORITES = ["VAMO33", "VAMO34", "VAMO19"]
B3_VERSION = 2  # mude para forçar o recálculo das curvas da B3 já gravadas

# emissor (nome no arquivo, sem acento e em maiúsculas) -> ticker da ação do grupo
ISSUERS = [
    (r"\bSIMPAR\b", "SIMH3", "Simpar"),
    (r"\bJSL\b", "JSLG3", "JSL"),
    (r"\bMOVIDA\b", "MOVI3", "Movida"),
    (r"\bVAMOS\b", "VAMO3", "Vamos"),
    (r"\bAUTOMOB\b", "AMOB3", "Automob"),
    (r"\bLOCALIZA\b", "RENT3", "Localiza"),
    (r"\bRANDON", "RAPT4", "Randoncorp"),
    (r"\bFRAS.?LE\b|\bFRASLE\b", "FRAS3", "Frasle"),
    (r"\bARMAC\b", "ARML3", "Armac"),
    (r"\bPRINER\b", "PRNR3", "Priner"),
    (r"\bTUPY\b", "TUPY3", "Tupy"),
    (r"\bMILLS\b", "MILS3", "Mills"),
    (r"\bIOCHPE\b", "MYPK3", "Iochpe-Maxion"),
    # sem ação listada: o "ticker" é só a chave do grupo (histórico em alerts/historico/<chave>.json)
    (r"\bVOKE\b", "VOKE", "Voke"),
    (r"\bVRENTAL\b", "VRENTAL", "Vrental"),
]

# papéis cujo grupo sai do prefixo do código, não do nome do emissor: as JSML são da Simpar
# (a antiga JSL S.A. virou Simpar; o SND ainda lista algumas com o nome antigo)
CODE_GROUPS = {"JSML": ("SIMH3", "Simpar")}

CODE_RE = re.compile(r"^[A-Z]{3,5}[A-Z0-9]?\d{1,2}$")


def norm(s):
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if not unicodedata.combining(c)).upper().strip()


def num(s):
    s = (s or "").strip()
    if not s or s in {"--", "-", "N/D"}:
        return None
    try:
        return float(s.replace(".", "").replace(",", "."))
    except ValueError:
        return None


def parse_file(text):
    """Lê o txt da ANBIMA (campos separados por '@'). Devolve lista de papéis."""
    cols = None
    section = None
    rows = []
    for line in text.splitlines():
        parts = [p.strip() for p in line.split("@")]
        if len(parts) == 1:
            t = norm(parts[0])
            if t and re.fullmatch(r"[A-Z_ ]{3,40}", t):
                section = t  # ex.: DI_PERCENTUAL, DI_SPREAD, IPCA_SPREAD
            continue
        head = [norm(p) for p in parts]
        if head and head[0].startswith("COD"):
            cols = head
            continue
        if not CODE_RE.match(parts[0]):
            continue

        def col(*names, default=None):
            if cols:
                for n in names:
                    for i, h in enumerate(cols):
                        if h.startswith(n) and i < len(parts):
                            return parts[i]
            return parts[default] if default is not None and default < len(parts) else ""

        rows.append({
            "code": parts[0],
            "name": col("NOME", default=1),
            "maturity": col("REPAC", "VENC", default=2),
            "index": col("INDICE", default=3) or section or "",
            "section": section,
            "rate": num(col("TAXA INDICATIVA", default=6)),
            "rateMin": num(col("INTERVALO INDICATIVO MIN", default=8)),
            "rateMax": num(col("INTERVALO INDICATIVO MAX", default=9)),
            "pu": num(col("PU", default=10)),
            "pctPar": num(col("% PU PAR", default=11)),
            "duration": num(col("DURATION", default=12)),
            "ntnbRef": col("REFERENCIA NTN-B", default=14),
        })
    return rows


MARKET_FILE = OUT_DIR / "debentures_mercado.json"
MARKET_VERSION = 3  # mude para regravar a foto do mercado com o formato novo


def market_kind(r):
    """Tipo de remuneração pelo índice do papel: di (DI +), ipca (IPCA +), pct (% do DI) ou o próprio índice."""
    sec, idx = (r.get("section") or "").upper(), norm(r.get("index") or "")
    if "PERCENTUAL" in sec or ("%" in idx and "DI" in idx and "+" not in idx):
        return "pct"
    if "IPCA" in sec or idx.startswith("IPCA"):
        return "ipca"
    if "DI" in sec or idx.startswith("DI"):
        return "di"
    return idx[:12].lower() or "outro"


def write_market_file(iso, rows):
    """Foto do mercado inteiro de debêntures da ANBIMA (último dia) para os gráficos do painel:
    [código, emissor, seção, taxa, duration em anos, ticker acompanhado ou null, vencimento, % do PU par]."""
    out = []
    for r in rows:
        if r["rate"] is None or r["duration"] is None:
            continue
        ticker, _ = group_of(r)
        out.append([r["code"], (r["name"] or "")[:40], market_kind(r), round(r["rate"], 4),
                    round(r["duration"] / 252, 3), ticker, r["maturity"] or "",
                    round(r["pctPar"], 2) if r.get("pctPar") is not None else None])
    out.sort()
    MARKET_FILE.write_text(json.dumps({"updatedAt": datetime.now(BRT).isoformat(timespec="seconds"), "date": iso, "v": MARKET_VERSION,
                                       "cols": ["code", "name", "kind", "rate", "durYears", "ticker", "maturity", "pctPar"],
                                       "papers": out}, ensure_ascii=False, separators=(",", ":")))
    print(f"[INFO] mercado {iso}: {len(out)} debêntures com taxa e duration em {MARKET_FILE.name}.")


def fetch_day(session, d):
    r = session.get(URL.format(d=d), timeout=30)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    text = r.content.decode("latin-1")
    rows = parse_file(text)
    if not rows:
        print(f"[AVISO] {d}: arquivo sem papéis reconhecidos. Início do arquivo:\n{text[:600]}")
    return rows


def group_of(row):
    n = norm(row["name"])
    for pat, ticker, label in ISSUERS:
        if re.search(pat, n):
            return ticker, label
    return None, None


def _brnum(v):
    try:
        return float(str(v).replace("R$", "").replace(".", "").replace(",", ".").strip())
    except (TypeError, ValueError):
        return None


def issue_summary(p):
    """Resumo da emissão para o e-mail: número/série, volume, remuneração, prazo e amortização."""
    det = p.get("details") or {}
    qty, vn = _brnum(det.get("Emitida")), _brnum(det.get("Nominal na Emissão"))
    vol = qty * vn if qty and vn else None
    tipo = det.get("Tipo de Remuneração") or p.get("index") or ""
    spread = next((det.get(k) for k in ("Juros/Spread", "Taxa de Juros", "% Multiplicador/Rentabilidade")
                   if det.get(k) and det.get(k) not in ("-", "0")), None)
    if spread:  # o SND traz "6,3605 252 6 MES 15/12/2021": fica só a taxa
        m = re.match(r"\s*(\d+(?:,\d+)?)", spread)
        spread = m.group(1) if m else spread
    rate = lastv = None
    s = [x for x in p.get("series", []) if x[1] is not None]
    if s:
        lastv = s[-1][1]
    remu = " ".join(x for x in (tipo, f"+ {spread}%" if spread and "%" not in spread and tipo.upper().startswith(("IPCA", "DI")) else spread) if x)
    if lastv is not None:
        remu += f" (ANBIMA hoje: {br(lastv)}%)"
    em, venc = det.get("Emissão"), det.get("Data do Novo Vencimento") or det.get("Vencimento") or p.get("maturity")
    prazo = None
    try:
        a, b = datetime.strptime(em, "%d/%m/%Y"), datetime.strptime(venc, "%d/%m/%Y")
        prazo = (b - a).days / 365.25
    except (TypeError, ValueError):
        pass
    amort = [e for e in p.get("agenda", []) if any("AMORTIZ" in norm(str(x)) for x in e[1:])]
    if not p.get("agenda"):
        amort_txt = "a confirmar (agenda ainda não publicada no SND)"
    elif not amort:
        amort_txt = "Bullet (amortização no vencimento)"
    else:
        n_parc = len({e[0] for e in amort}) + (1 if any("VENCIMENTO" in norm(str(x)) for e in p["agenda"] for x in e[1:]) else 0)
        amort_txt = f"Amortização em {n_parc} parcelas, a partir de {datetime.fromisoformat(amort[0][0]).strftime('%d/%m/%Y')}"
    return {"serie": det.get("Série/Emissão") or "—", "vol": vol, "remu": remu or "a confirmar",
            "venc": venc or "—", "prazo": prazo, "amort": amort_txt,
            "incent": det.get("Deb. Incent. (Lei 12.431)"), "coord": det.get("Coordenador Líder")}


def use_of_proceeds(session, issuer):
    """Manchetes recentes sobre a emissão e a destinação dos recursos (Google News)."""
    from urllib.parse import quote_plus
    import xml.etree.ElementTree as ET
    q = f'"{issuer}" (debêntures OR debênture OR emissão) (recursos OR destinação OR "uso dos recursos" OR refinanciamento OR captação) when:30d'
    try:
        r = session.get("https://news.google.com/rss/search?q=" + quote_plus(q) + "&hl=pt-BR&gl=BR&ceid=BR:pt-419", timeout=20)
        r.raise_for_status()
        items = [(it.findtext("title") or "", it.findtext("link") or "") for it in ET.fromstring(r.content).iter("item")]
    except Exception as e:
        print(f"[AVISO] notícias da emissão {issuer}: {e}")
        return []
    return items[:3]


def send_new_issues(codes, papers, session=None):
    from email_layout import MUTED, data_table, button, page, esc, row
    rows, text = [], []
    for c in codes:
        p = papers.get(c, {})
        x = issue_summary(p)
        news = use_of_proceeds(session, p.get("issuer") or p.get("name") or c) if session else []
        uop = "<br>".join(f'<a href="{esc(l)}" style="color:#1a73e8">{esc(t)}</a>' for t, l in news) or \
            f'<span style="color:{MUTED}">Sem notícia sobre a destinação ainda; ver escritura/anúncio de início na CVM.</span>'
        rows.append([f"<b>{esc(c)}</b><div style='font-size:12px;color:{MUTED}'>{esc(p.get('issuer') or '')}</div>",
                     esc(x["serie"]),
                     f"R$ {br(x['vol'] / 1e6)} mi" if x["vol"] else "a confirmar",
                     esc(x["remu"]),
                     esc(x["venc"]) + (f"<div style='font-size:12px;color:{MUTED}'>{br(x['prazo'], 1)} anos</div>" if x["prazo"] else ""),
                     esc(x["amort"]) + (f"<div style='font-size:12px;color:{MUTED}'>Lei 12.431: {esc(x['incent'])}</div>" if x["incent"] else ""),
                     uop])
        text.append(f"{c} ({p.get('issuer')}): emissão/série {x['serie']}, volume "
                    + (f"R$ {br(x['vol'] / 1e6)} mi" if x["vol"] else "a confirmar")
                    + f", remuneração {x['remu']}, vencimento {x['venc']}"
                    + (f" ({br(x['prazo'], 1)} anos)" if x["prazo"] else "") + f", {x['amort']}"
                    + "".join(f"\n  - {t}: {l}" for t, l in news))
    html_body = page("NOVA EMISSÃO DE DEBÊNTURE", f"{len(codes)} papel(éis) novo(s) dos emissores acompanhados",
                     "Detectado na lista de emissões registradas do SND",
                     data_table(["Papel", "Emissão/série", "Volume", "Remuneração", "Vencimento", "Amortização", "Uso dos recursos (notícias)"],
                                rows, ["left"] * 7)
                     + row(f'<span style="color:{MUTED};font-size:12px">Volume = quantidade emitida × valor nominal na emissão (ficha do SND). '
                           f'Bullet/amortização pela agenda de eventos do SND. O uso dos recursos vem de notícias recentes; a fonte oficial é a escritura.</span>')
                     + button(DASHBOARD_URL, "Abrir aba Dívida"),
                     "Aviso automático: o papel apareceu hoje na lista de debêntures registradas do SND (debentures.com.br).")
    send_email(f"[Crédito] Nova emissão: {', '.join(codes)}", "Nova emissão de debênture\n\n" + "\n\n".join(text) + f"\n\nPainel: {DASHBOARD_URL}", html_body)
    print("[INFO] e-mail de nova emissão enviado.")


PANEL_FILE = OUT_DIR / "debentures_painel.json"
CRA_LIST = OUT_DIR / "cras_lista.json"
FICHAS_FILE = OUT_DIR / "debentures_fichas.json"
HIST_DIR = OUT_DIR / "historico"
PANEL_DETAILS = {"Série/Emissão", "ISIN", "Emissão", "Vencimento", "Data do Novo Vencimento", "Emitida", "Nominal na Emissão",
                 "Tipo de Remuneração", "% Multiplicador/Rentabilidade", "Juros/Spread", "Taxa de Juros", "Garantia/Espécie",
                 "Deb. Incent. (Lei 12.431)", "Coordenador Líder", "Amortização", "Tipo de Amortização",
                 "Securitizadora", "Remuneração na emissão", "Volume", "Fonte", "Confiança do levantamento"}
PANEL_LIMIT = 250_000  # o banco do painel aceita até 256 KB por documento
CURV_HIST_FILE = OUT_DIR / "curvas_hist.json"
CURV_GRID = list(range(63, 2521, 63))  # vértices em dias úteis (3 meses a 10 anos)
CURV_GRID_DC = list(range(91, 3651, 91))  # vértices em dias corridos para as curvas em dólar (3 meses a 10 anos)


def _lin(pts, x):
    """Interpolação linear em [[x, y], ...] ordenado; fora da faixa usa a ponta."""
    pts = [p for p in pts if p[1] is not None]
    if not pts:
        return None
    if x <= pts[0][0]:
        return pts[0][1]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x <= x1:
            return y0 if x1 == x0 else y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return pts[-1][1]


def write_curv_hist_file():
    """Histórico diário das curvas num grid fixo de vértices, para o gráfico de curvas × debêntures IPCA+ do painel:
    PRE = DI futuro (DI x Pré da B3), DIC = cupom de IPCA do swap B3, REAL/NOM/INFL = ETTJ IPCA, prefixada e
    inflação implícita da ANBIMA; USD (em dias corridos) = cupom cambial limpo dos FRC (DOC) e Treasury (UST)."""
    full = json.loads(DEB_FILE.read_text())
    curves = full.get("curves") or {}
    out = {"updatedAt": full.get("updatedAt"), "du": CURV_GRID, "dates": [], "PRE": [], "DIC": [], "REAL": [], "NOM": [], "INFL": [],
           "dc": CURV_GRID_DC, "DOC": [], "UST": []}
    for iso in sorted(curves):
        c = curves[iso] or {}
        b3, ettj = c.get("b3") or {}, c.get("ettj") or []
        if not ettj and not b3.get("PRE"):
            continue
        out["dates"].append(iso)
        for key, pts in (("PRE", b3.get("PRE") or []), ("DIC", b3.get("DIC") or []),
                         ("REAL", [[e[0], e[1]] for e in ettj]), ("NOM", [[e[0], e[2]] for e in ettj]),
                         ("INFL", [[e[0], e[3]] for e in ettj])):
            pts = sorted([p[0], p[1]] for p in pts if p and p[0] and p[0] > 0)
            out[key].append([_r(_lin(pts, du), 4) if pts else None for du in CURV_GRID])
        for key, pts in (("DOC", c.get("doc") or (c.get("usd") or {}).get("DOC") or []), ("UST", c.get("ust") or [])):
            pts = sorted([p[0], p[-1]] for p in pts if p and p[0] and p[0] > 0)
            out[key].append([_r(_lin(pts, dc), 4) if pts else None for dc in CURV_GRID_DC])
    CURV_HIST_FILE.write_text(json.dumps(out, separators=(",", ":")))
    print(f"[INFO] histórico de curvas: {len(out['dates'])} dias, {CURV_HIST_FILE.stat().st_size // 1024} KB.")


UST_CSV = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/{y}/all"
           "?type=daily_treasury_yield_curve&field_tdr_date_value={y}&page&_format=csv")
FRED_UST = {"DGS1MO": 30, "DGS3MO": 91, "DGS6MO": 182, "DGS1": 365, "DGS2": 730, "DGS3": 1095, "DGS5": 1826,
            "DGS7": 2557, "DGS10": 3652, "DGS20": 7305, "DGS30": 10957}


def fetch_ust(session, anos):
    """Curva par do Tesouro americano por dia: {iso: [[dias corridos, yield %], ...]}.
    Fonte: CSV diário do U.S. Treasury; se falhar, as séries DGS* do FRED (St. Louis Fed)."""
    out = {}
    for y in anos:
        try:
            r = session.get(UST_CSV.format(y=y), timeout=60, headers={"Accept": "text/csv,*/*"})
            r.raise_for_status()
            linhas = r.text.strip().splitlines()
            cab = [c.strip().strip('"') for c in linhas[0].split(",")]
            prazo = {}
            for i, c in enumerate(cab):
                m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(Mo|Month|Months|Yr|Year|Years)", c)
                if m:
                    prazo[i] = round(float(m.group(1)) * (30.4375 if m.group(2).startswith("Mo") else 365.25))
            for ln in linhas[1:]:
                v = [x.strip().strip('"') for x in ln.split(",")]
                md = re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})", v[0])
                if not md:
                    continue
                pts = sorted([dc, float(v[i])] for i, dc in prazo.items() if i < len(v) and re.fullmatch(r"-?\d+(\.\d+)?", v[i]))
                if len(pts) >= 5:
                    out[f"{md.group(3)}-{md.group(1)}-{md.group(2)}"] = pts
        except Exception as e:
            print(f"[AVISO] Treasury {y}: {e}")
    if out:
        return out
    try:
        r = session.get("https://fred.stlouisfed.org/graph/fredgraph.csv?id=" + ",".join(FRED_UST), timeout=60)
        r.raise_for_status()
        linhas = r.text.strip().splitlines()
        cab = linhas[0].split(",")
        ini = f"{min(anos)}-01-01"
        for ln in linhas[1:]:
            v = ln.split(",")
            if v[0] < ini:
                continue
            pts = sorted([FRED_UST[c], float(x)] for c, x in zip(cab[1:], v[1:]) if c in FRED_UST and re.fullmatch(r"-?\d+(\.\d+)?", x))
            if len(pts) >= 5:
                out[v[0]] = pts
        print(f"[INFO] Treasury pelo FRED: {len(out)} dias.")
    except Exception as e:
        print(f"[AVISO] Treasury pelo FRED: {e}")
    return out


def _r(v, n):
    return round(v, n) if isinstance(v, float) else v


def write_panel_file():
    """Versão enxuta de debentures.json para o painel: sem o histórico de curvas, com números arredondados
    e, se ainda passar do limite, menos dias de negócios e de PU da curva."""
    full = json.loads(DEB_FILE.read_text())
    today = datetime.now(BRT).date().isoformat()

    def slim_agenda(ag, n):
        """[data, evento, detalhe] sem a data repetida nem o nome do emissor; eventos futuros primeiro."""
        rows = []
        for e in ag:
            rest = [x for x in e[1:] if not re.fullmatch(r"\d{2}/\d{2}/\d{4}", str(x)) and not (len(str(x)) > 25 and str(x).isupper())]
            rows.append([e[0]] + [str(x)[:30] for x in rest[:2]])
        fut = [r for r in rows if r[0] >= today]
        return ([r for r in rows if r[0] < today][-2:] + fut)[:n]

    # histórico de negócios por grupo (alerts/historico/<TICKER>.json → debentures/hist_<TICKER> no painel),
    # com a taxa, o PU e a duration da ANBIMA no dia de cada negócio
    HIST_DIR.mkdir(exist_ok=True)
    groups = {}
    for p in full["papers"]:
        if not p.get("trades") and not p.get("ticks"):
            continue
        anb = {x[0]: x for x in p.get("series", []) if x[1] is not None}
        rows = []
        for t in p.get("trades", []):
            a = anb.get(t[0])
            rows.append([t[0]] + [_r(x, 2) for x in t[1:7]] + ([_r(a[1], 4), _r(a[2], 2), a[3]] if a else [None, None, None]))
        ticks = [[t[0], t[1], _r(t[2], 0), _r(t[3], 4), _r(t[4], 2), _r(t[5], 4), t[6], t[7]] for t in p.get("ticks", [])]
        groups.setdefault(p.get("ticker") or "OUTROS", {})[p["code"]] = {
            "issuer": p.get("issuer"), "index": p.get("index"), "maturity": p.get("maturity"), "section": p.get("section"),
            "rows": rows, "ticks": ticks}
    for tk, papers_h in groups.items():
        doc = {"updatedAt": full.get("updatedAt"), "ticker": tk, "papers": papers_h}
        txt = json.dumps(doc, ensure_ascii=False, separators=(",", ":"))
        while len(txt.encode()) > PANEL_LIMIT:  # corta os dias mais antigos até caber
            oldest = min([r[0] for v in papers_h.values() for r in v["rows"]] + [t[0] for v in papers_h.values() for t in v["ticks"]])
            for v in papers_h.values():
                v["rows"] = [r for r in v["rows"] if r[0] > oldest]
                v["ticks"] = [t for t in v["ticks"] if t[0] > oldest]
            txt = json.dumps(doc, ensure_ascii=False, separators=(",", ":"))
        (HIST_DIR / f"{tk}.json").write_text(txt)
    print(f"[INFO] histórico de negócios: {', '.join(f'{k} {len(v)} papéis' for k, v in sorted(groups.items()))}")

    fichas = {}
    for p in full["papers"]:
        if p.get("section") in ("CRA", "CRI"):
            continue
        f = {}
        if p.get("details"):
            det = {k: str(v)[:70] for k, v in p["details"].items() if k in PANEL_DETAILS}
            if det.get("Data do Novo Vencimento") == det.get("Vencimento"):
                det.pop("Data do Novo Vencimento", None)
            f["details"] = det
        if p.get("agenda"):
            f["agenda"] = slim_agenda(p["agenda"], 40)
        if f:
            fichas[p["code"]] = f
    ftext = json.dumps({"updatedAt": full.get("updatedAt"), "fichas": fichas}, ensure_ascii=False, separators=(",", ":"))
    if len(ftext.encode()) > PANEL_LIMIT:  # corta agendas até caber
        for n in (24, 12, 6, 0):
            for f in fichas.values():
                if "agenda" in f:
                    f["agenda"] = f["agenda"][:n]
            ftext = json.dumps({"updatedAt": full.get("updatedAt"), "fichas": fichas}, ensure_ascii=False, separators=(",", ":"))
            if len(ftext.encode()) <= PANEL_LIMIT:
                break
    if len(ftext.encode()) <= PANEL_LIMIT:
        FICHAS_FILE.write_text(ftext)
        print(f"[INFO] fichas do painel: {len(ftext.encode()) // 1024} KB ({len(fichas)} papéis).")

    # por último encurta o histórico de taxas (series) para caber no limite do banco
    for keep_trades, keep_pu, keep_ser in ((60, 60, 0), (40, 40, 0), (25, 25, 0), (15, 15, 0), (10, 10, 0),
                                           (5, 5, 0), (10, 10, 30), (5, 5, 30), (5, 5, 23)):
        papers = []
        for p in full["papers"]:
            q = {k: p[k] for k in ("code", "name", "issuer", "ticker", "index", "section", "maturity", "ntnbRef", "anbima", "status", "kind", "devedor", "securitizadora")
                 if k in p}
            q["series"] = [[s[0]] + [_r(x, 4) for x in s[1:]] for s in p.get("series", [])][-keep_ser:]
            q["trades"] = [[t[0]] + [_r(x, 2) for x in t[1:]] for t in p.get("trades", [])][-keep_trades:]
            q["puCurve"] = [[x[0], _r(x[1], 2)] for x in p.get("puCurve", [])][-keep_pu:]
            # CRI/CRA levam a ficha no arquivo principal (a taxa de emissão é usada nas abas);
            # as fichas e agendas das debêntures vão para debentures_fichas.json
            if p.get("details") and p.get("section") in ("CRA", "CRI"):
                q["details"] = {k: v for k, v in p["details"].items() if k in PANEL_DETAILS}
            papers.append(q)
        cl = full.get("curveLatest") or {}
        panel = {k: full.get(k) for k in ("updatedAt", "source", "lastDate", "favoritesDefault", "newIssues")}
        panel["papers"] = papers
        panel["curveLatest"] = {**cl, "b3": {k: [[du, _r(v, 4)] for du, v in pts] for k, pts in (cl.get("b3") or {}).items()},
                                "usd": {k: [[dc, du, _r(v, 4)] for dc, du, v in pts] for k, pts in (cl.get("usd") or {}).items()}}
        text = json.dumps(panel, ensure_ascii=False, separators=(",", ":"))
        if len(text.encode()) <= PANEL_LIMIT:
            break
    if len(text.encode()) > PANEL_LIMIT:
        print(f"[ERRO] painel com {len(text.encode()) // 1024} KB passa do limite; mantendo o arquivo anterior.")
        return
    PANEL_FILE.write_text(text)
    try:
        write_curv_hist_file()
    except Exception as e:  # o gráfico de histórico não pode derrubar o painel
        print(f"[AVISO] histórico de curvas não gerado: {e}")
    print(f"[INFO] painel: {len(text.encode()) // 1024} KB ({keep_trades} dias de negócios por papel).")


def is_ipca(p):
    return (p.get("index") or "").strip().upper().startswith("IPCA")


def atualizar_bdi(db, session):
    """Negócio a negócio da B3 (Boletim Diário, tabela Trade) nos papéis acompanhados. A tabela do dia corrente
    sai parcial ao longo do pregão, então um dia só conta como completo quando foi lido depois de terminar
    (bdiAt guarda quando cada dia foi lido); até lá é relido a cada rodada."""
    bdi_days = set(db.get("bdiDays", []))
    bdi_at = dict(db.get("bdiAt") or {})
    codes = set(db["papers"])
    agora = datetime.now(BRT).isoformat(timespec="minutes")
    for d in sorted(business_days_back(20 if len(bdi_days) < 5 else 6)):
        iso = d.isoformat()
        if iso in bdi_days and bdi_at.get(iso, "") > iso + "T23:59":
            continue  # lido depois do fim do dia: completo
        try:
            got = fetch_bdi_trades(session, d, codes)
        except Exception as e:
            print(f"[AVISO] BDI {iso}: {e}")
            continue
        if got is None:
            continue
        for code, ticks in got.items():
            p = db["papers"][code]
            old = [t for t in p.get("ticks", []) if t[0] != iso]
            p["ticks"] = sorted(old + ticks, key=lambda t: (t[0], t[1]))[-600:]
        bdi_days.add(iso)
        bdi_at[iso] = agora
    db["bdiDays"] = sorted(bdi_days)[-60:]
    db["bdiAt"] = {k: v for k, v in bdi_at.items() if k in db["bdiDays"]}


def so_negocios():
    """Rodada leve (de hora em hora no pregão): só relê os negócios da B3 e refaz o histórico e o painel."""
    full = json.loads(DEB_FILE.read_text())
    db = {"papers": {p["code"]: p for p in full.get("papers", [])}, "bdiDays": full.get("bdiDays", []), "bdiAt": full.get("bdiAt", {})}
    session = requests.Session()
    atualizar_bdi(db, session)
    full["bdiDays"], full["bdiAt"] = db["bdiDays"], db["bdiAt"]
    # updatedAt novo: a sincronização do painel (de hora em hora, às :25) só grava o que mudou de updatedAt
    full["ticksAt"] = full["updatedAt"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    DEB_FILE.write_text(json.dumps(full, ensure_ascii=False))
    write_panel_file()


def business_days_back(n):
    d = datetime.now(BRT).date()
    out = []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= timedelta(days=1)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dias", type=int, default=45, help="quantos dias úteis para trás tentar preencher")
    ap.add_argument("--negocios", action="store_true", help="só os negócios da B3 (rodada de hora em hora)")
    args = ap.parse_args()
    if args.negocios:
        return so_negocios()
    OUT_DIR.mkdir(exist_ok=True)

    db = {"papers": {}, "dates": []}
    _orig_deb = DEB_FILE.read_bytes() if DEB_FILE.exists() else None
    if DEB_FILE.exists():
        try:
            old = json.loads(DEB_FILE.read_text())
            db["papers"] = {p["code"]: p for p in old.get("papers", [])}
            for q in db["papers"].values():  # limpa agendas antigas inchadas
                if len(q.get("agenda") or []) > 400:
                    q.pop("agenda", None); q.pop("agendaAt", None)
            db["dates"] = old.get("dates", [])
            db["curves"] = old.get("curves", {})
            db["curveLatestOld"] = old.get("curveLatest", {})
            db["tradeDays"] = old.get("tradeDays", [])
            db["knownCodes"] = old.get("knownCodes", [])
            db["newIssues"] = old.get("newIssues", [])
            db["craDates"] = old.get("craDates", [])
            db["issuersKey"] = old.get("issuersKey")
            db["bdiDays"] = old.get("bdiDays", [])
            db["bdiAt"] = old.get("bdiAt", {})
        except json.JSONDecodeError:
            pass
    have = set(db["dates"])
    # emissor novo na lista (ex.: Tupy): relê os arquivos já baixados para trazer o histórico dele
    issuers_key = ",".join(t for _, t, _ in ISSUERS)
    if db.get("issuersKey") != issuers_key and have:
        print(f"[INFO] lista de emissores mudou; relendo o histórico da ANBIMA e do SND.")
        refetch = {x for x in have if x >= (datetime.now(BRT).date() - timedelta(days=120)).isoformat()}
        db["tradeDays"] = [x for x in db.get("tradeDays", []) if x not in refetch]
    else:
        refetch = set()
    db["issuersKey"] = issuers_key

    session = requests.Session()
    session.headers.update({**HEADERS, "Accept": "text/plain,*/*"})

    # na primeira vez preenche o histórico; depois só os dias que faltam
    days = business_days_back(args.dias if len(have) < 5 else 7)
    if refetch:
        days = sorted(set(days) | {date.fromisoformat(x) for x in refetch})
    # completa a ANBIMA para trás até o 1º negócio guardado (para a taxa implícita e a linha ANBIMA do histórico)
    first_trade = min((t[0] for p in db["papers"].values() for t in p.get("trades", [])), default=None)
    if first_trade and have and first_trade < min(have):
        d0, d1 = date.fromisoformat(first_trade), date.fromisoformat(min(have))
        back = [d0 + timedelta(days=i) for i in range((d1 - d0).days) if (d0 + timedelta(days=i)).weekday() < 5]
        print(f"[INFO] completando a ANBIMA de {first_trade} a {min(have)} ({len(back)} dias úteis)")
        days = sorted(set(days) | set(back))
    fetched, errors = 0, 0
    market = None  # (data, linhas) do dia mais recente baixado, para a foto do mercado
    for d in sorted(days):
        iso = d.isoformat()
        if iso in have and iso not in refetch:
            continue
        try:
            rows = fetch_day(session, d)
        except Exception as e:
            errors += 1
            print(f"[ERRO] {d}: {e}")
            continue
        if rows is None:
            continue  # feriado ou arquivo ainda não publicado
        fetched += 1
        if market is None or iso > market[0]:
            market = (iso, rows)
        n_match = 0
        for row in rows:
            ticker, label = group_of(row)
            if not ticker and row["code"] not in FAVORITES:
                continue
            n_match += 1
            p = db["papers"].setdefault(row["code"], {"code": row["code"], "series": []})
            p.update({k: row[k] for k in ("name", "maturity", "index", "section", "ntnbRef")})
            p["ticker"], p["issuer"] = ticker, label or row["name"]
            p["series"] = [s for s in p["series"] if s[0] != iso]
            p["series"].append([iso, row["rate"], row["pu"], row["duration"], row["rateMin"], row["rateMax"]])
            p["series"].sort()
        have.add(iso)
        print(f"[INFO] {d}: {len(rows)} papéis no arquivo, {n_match} dos emissores acompanhados.")
        if n_match == 0 and rows:  # noqa
            print("[AVISO] Nenhum emissor reconhecido. Exemplos de nomes:", sorted({r['name'] for r in rows})[:15])

    # foto do mercado inteiro: do dia mais recente; se esse dia já estava guardado, baixa de novo só ele
    last_day = max(have) if have else None
    old = json.loads(MARKET_FILE.read_text()) if MARKET_FILE.exists() else {}
    old_market = old.get("date") if old.get("v") == MARKET_VERSION else None
    if last_day and (market is None or market[0] < last_day) and old_market != last_day:
        try:
            rows = fetch_day(session, date.fromisoformat(last_day))
            if rows:
                market = (last_day, rows)
        except Exception as e:
            print(f"[AVISO] mercado {last_day}: {e}")
    if market and market[0] != old_market:
        write_market_file(*market)

    # CRI/CRA (API oficial da ANBIMA): ligados ao grupo pelo devedor; mesmo formato de série das debêntures
    cra_have = set(db.get("craDates", []))
    if cra_anbima.enabled():
        for d in sorted(days):
            iso = d.isoformat()
            if iso in cra_have:
                continue
            try:
                rows = cra_anbima.fetch_cras(session, d)
            except Exception as e:
                print(f"[ERRO] CRI/CRA {iso}: {e}")
                break
            if rows is None:
                continue
            n = 0
            for row in rows:
                ticker, label = cra_anbima.matches(row, group_of)
                if not ticker:
                    continue
                n += 1
                p = db["papers"].setdefault(row["code"], {"code": row["code"], "series": []})
                p.update({k: row[k] for k in ("name", "maturity", "index", "section", "ntnbRef", "kind", "devedor", "securitizadora")})
                p["ticker"], p["issuer"] = ticker, label
                p["series"] = [x for x in p["series"] if x[0] != iso]
                p["series"].append([iso, row["rate"], row["pu"], row["duration"], row["rateMin"], row["rateMax"]])
                p["series"].sort()
            cra_have.add(iso)
            print(f"[INFO] CRI/CRA {iso}: {len(rows)} papéis, {n} com devedor acompanhado.")
    else:
        print("[INFO] CRI/CRA: sem ANBIMA_CLIENT_ID/ANBIMA_CLIENT_SECRET, pulando.")
    db["craDates"] = sorted(cra_have)[-400:]

    # lista de CRI/CRA por devedor (alerts/cras_lista.json, levantada nas páginas da ANBIMA Data):
    # entram na aba Dívida mesmo sem taxa diária; a taxa chega quando a API da ANBIMA estiver ligada
    n_list = 0
    for c in (json.loads(CRA_LIST.read_text()) if CRA_LIST.exists() else []):
        group = next(((t, l) for _, t, l in ISSUERS if l.lower() == (c.get("group") or "").lower()), None)
        if not group:
            group = group_of({"name": c.get("devedor") or ""})
        if not group or not group[0] or not c.get("code"):
            continue
        p = db["papers"].setdefault(c["code"], {"code": c["code"], "series": []})
        kind = (c.get("kind") or c["code"][:3]).upper()
        p.update({"ticker": group[0], "issuer": group[1], "section": kind, "kind": kind,
                  "name": c.get("devedor") or p.get("name") or "", "devedor": c.get("devedor"),
                  "securitizadora": c.get("securitizadora")})
        if not p.get("index"):
            idx = (c.get("indexador") or "").upper()
            p["index"] = "IPCA +" if idx.startswith("IPCA") else "% DI" if "%" in idx else "DI +" if idx.startswith("DI") else idx
        if not p.get("maturity") and c.get("vencimento"):
            p["maturity"] = c["vencimento"]
        p["status"] = p.get("status") or ("CRA" if kind == "CRA" else "CRI") + " (devedor)"
        det = {k: v for k, v in {"Securitizadora": c.get("securitizadora"),
                                 "Série/Emissão": " / ".join(x for x in (c.get("serie"), c.get("emissao")) if x) or None,
                                 "Emissão": c.get("dataEmissao"), "Vencimento": c.get("vencimento"),
                                 "Remuneração na emissão": c.get("remuneracao"), "Volume": c.get("volume"),
                                 "ISIN": c.get("isin"), "Fonte": c.get("fonte"),
                                 "Confiança do levantamento": c.get("confianca")}.items() if v}
        p["details"] = {**det, **{k: v for k, v in (p.get("details") or {}).items() if k not in det}}
        p["detailsV"] = 2
        n_list += 1
    listed = {c.get("code") for c in (json.loads(CRA_LIST.read_text()) if CRA_LIST.exists() else [])}
    for code in [k for k, v in db["papers"].items() if v.get("section") in ("CRA", "CRI") and k not in listed and not v.get("series")]:
        db["papers"].pop(code)  # saiu da lista (resgatado) e não tem taxa ANBIMA
    print(f"[INFO] CRI/CRA da lista por devedor: {n_list}")

    if not have:
        print("[ERRO] Nenhum arquivo da ANBIMA foi obtido.")
        sys.exit(1)

    # negócios do SND: volume, número de negócios e PU médio por papel e dia.
    # Também inclui papéis dos emissores que não têm taxa indicativa na ANBIMA.
    traded_days = set(db.get("tradeDays", []))
    for d in sorted(set(business_days_back(args.dias if len(traded_days) < 5 else 7)) | {date.fromisoformat(x) for x in refetch}):
        iso = d.isoformat()
        if iso in traded_days and iso != sorted(have)[-1]:
            continue
        try:
            trades = fetch_trades(session, d)
        except Exception as e:
            print(f"[ERRO] negócios SND {iso}: {e}")
            continue
        if not trades:
            continue
        n = 0
        for t in trades:
            ticker, label = group_of({"name": t["issuer"]})
            if not ticker and t["code"] not in FAVORITES:
                continue
            p = db["papers"].setdefault(t["code"], {"code": t["code"], "series": [], "name": t["issuer"],
                                                   "issuer": label or t["issuer"], "ticker": ticker, "index": "", "maturity": ""})
            p.setdefault("trades", [])
            p["trades"] = [x for x in p["trades"] if x[0] != iso]
            p["trades"].append([iso, t["qty"], t["deals"], t["puMin"], t["puAvg"], t["puMax"], t["pctCurve"]])
            p["trades"].sort()
            p["isin"] = t["isin"]
            n += 1
        traded_days.add(iso)
        print(f"[INFO] negócios {iso}: {len(trades)} linhas no SND, {n} dos emissores acompanhados.")
    db["tradeDays"] = sorted(traded_days)

    # negócio a negócio da B3 (Boletim Diário, tabela Trade): debêntures e CRI/CRA, com horário, preço e taxa
    atualizar_bdi(db, session)

    # IPCA+: taxa trocada em NTN-B + e CDI + (ambas em %), posições 6 e 7 da série
    curves = db.get("curves", {})
    need = sorted({s[0] for p in db["papers"].values() if is_ipca(p)
                   for s in p["series"] if len(s) < 8 or s[6] is None or s[7] is None
                   or curves.get(s[0], {}).get("b3v") != B3_VERSION})
    for iso in need[-60:]:
        d = date.fromisoformat(iso)
        try:
            tit = fetch_titulos(session, d)
        except Exception as e:
            print(f"[ERRO] títulos públicos {iso}: {e}")
            tit = None
        di = []  # a curva DI x Pré da B3 saiu da página antiga; usa a ETTJ prefixada da ANBIMA
        try:
            ettj = fetch_ettj(session, d)
        except Exception as e:
            print(f"[ERRO] ETTJ {iso}: {e}")
            ettj = []
        if not tit:
            continue
        try:
            b3 = fetch_taxa_swap(session, d)
        except Exception as e:
            print(f"[AVISO] TaxaSwap {iso}: {e}")
            b3 = {}
        if b3:
            print(f"[INFO] B3 {iso}: curvas {sorted(b3)}; PRE 252du={interp(b3.get('PRE', []), 252)} 756du={interp(b3.get('PRE', []), 756)}; "
                  f"DIC 252du={interp(b3.get('DIC', []), 252)} 756du={interp(b3.get('DIC', []), 756)}")
        # mantém o que já havia do dia (curvas de dólar, Treasury); a curva de dólar nova só entra se veio cheia
        old = {k: v for k, v in (curves.get(iso) or {}).items() if k in ("usd", "usdMkt", "doc", "ust") and v}
        curves[iso] = {**old, "ntnb": tit["ntnb"], "ettj": ettj, "b3": {k: b3[k] for k in ("PRE", "DIC") if k in b3}, "b3v": B3_VERSION}
        if (b3.get("usd") or {}).get("DOC"):
            curves[iso]["usd"] = b3["usd"]
        n = 0
        for p in db["papers"].values():
            if not is_ipca(p):
                continue
            for srow in p["series"]:
                if srow[0] != iso:
                    continue
                while len(srow) < 8:
                    srow.append(None)
                sp, cdi = swap_ipca(srow[1], srow[3], p.get("ntnbRef"), tit, di, ettj, curves[iso]["b3"])
                srow[6] = round(sp, 4) if sp is not None else None
                srow[7] = round(cdi, 4) if cdi is not None else None
                n += srow[6] is not None
        print(f"[INFO] {iso}: {len(tit['ntnb'])} NTN-B, {len(tit['pre'])} pré, ETTJ {len(ettj)} vértices; {n} papéis IPCA+ trocados.")

    # curva NTN-B/ETTJ: tenta o dia de hoje e os últimos dias úteis; só troca a curva
    # quando vem completa (se a ANBIMA ainda não publicou, fica a última boa)
    for d in sorted(business_days_back(4)):
        iso = d.isoformat()
        cur = curves.get(iso) or {}
        if cur.get("ntnb") and cur.get("ettj") and cur.get("b3v") == B3_VERSION and (cur.get("b3") or {}).get("PRE"):
            continue
        try:
            tit = fetch_titulos(session, d)
            ettj = fetch_ettj(session, d) if tit and tit.get("ntnb") else []
        except Exception as e:
            print(f"[AVISO] curva {iso}: {e}")
            continue
        if tit and tit.get("ntnb") and ettj:
            b3 = (curves.get(iso) or {}).get("b3") or {}
            if not b3 or (curves.get(iso) or {}).get("b3v") != B3_VERSION:
                try:
                    b3 = {k: v for k, v in fetch_taxa_swap(session, d).items() if k in ("PRE", "DIC")}
                except Exception as e:
                    print(f"[AVISO] TaxaSwap {iso}: {e}")
            old = {k: v for k, v in (curves.get(iso) or {}).items() if k in ("usd", "usdMkt", "doc", "ust") and v}
            curves[iso] = {**old, "ntnb": tit["ntnb"], "ettj": ettj, "b3": b3, "b3v": B3_VERSION}
            print(f"[INFO] curva {iso}: {len(tit['ntnb'])} NTN-B e {len(ettj)} vértices ETTJ.")
        else:
            print(f"[INFO] curva {iso}: ainda não publicada pela ANBIMA.")
    good = sorted(k for k, v in curves.items() if v.get("ntnb") and v.get("ettj"))
    curve_day = good[-1] if good else None
    # curvas de dólar (cupom cambial limpo dos FRC) do último dia com curva, para a aba Swap Dólar +
    if curve_day and not (curves[curve_day].get("usd") or {}).get("DOC"):
        for tentativa in range(3):  # o arquivo da B3 às vezes volta vazio; tenta de novo antes de desistir
            try:
                usd = fetch_taxa_swap(session, date.fromisoformat(curve_day)).get("usd") or {}
            except Exception as e:
                print(f"[AVISO] TaxaSwap dólar {curve_day}: {e}")
                usd = {}
            if usd.get("DOC"):
                curves[curve_day]["usd"] = usd
                break
        else:
            # sem curva nova: usa a do último dia que tem, para a calculadora do bond não ficar sem CDI +
            ant = [k for k in sorted(curves) if k < curve_day and (curves[k].get("usd") or {}).get("DOC")]
            if ant:
                curves[curve_day]["usd"] = curves[ant[-1]]["usd"]
                print(f"[AVISO] TaxaSwap dólar {curve_day}: vazio; usando a curva de {ant[-1]}.")
    # histórico do cupom cambial limpo (DOC, formado pelos FRC) e da curva do Tesouro americano, para
    # comparar a YTM dos bonds no painel; só os dias que ainda não têm
    hist_ini = (datetime.now(BRT).date() - timedelta(days=KEEP_DAYS)).isoformat()
    for iso in [k for k in sorted(curves) if k >= hist_ini and not curves[k].get("doc")][-60:]:
        usd = curves[iso].get("usd") or {}
        if not usd.get("DOC"):
            try:
                usd = fetch_taxa_swap(session, date.fromisoformat(iso)).get("usd") or {}
            except Exception as e:
                print(f"[AVISO] cupom cambial {iso}: {e}")
                continue
        if usd.get("DOC"):
            curves[iso]["doc"] = [[dc, _r(v, 4)] for dc, _du, v in usd["DOC"]]
    falta_ust = [k for k in sorted(curves) if k >= hist_ini and not curves[k].get("ust")]
    if falta_ust:
        ust = fetch_ust(session, sorted({int(k[:4]) for k in falta_ust}))
        datas_ust = sorted(ust)
        for iso in falta_ust:
            ant = [d for d in datas_ust if d <= iso]  # feriado nos EUA: usa o último dia útil americano
            if ant and (date.fromisoformat(iso) - date.fromisoformat(ant[-1])).days <= 4:
                curves[iso]["ust"] = ust[ant[-1]]
        print(f"[INFO] Treasury: {len(ust)} dias lidos; {sum(1 for k in falta_ust if curves[k].get('ust'))} de {len(falta_ust)} dias preenchidos.")
    # ajustes de DOL e FRC do Boletim de Preços da B3 (mesmo dia da curva)
    if curve_day and not (curves[curve_day].get("usdMkt") or {}).get("DOL"):
        try:
            curves[curve_day]["usdMkt"] = fetch_usd_market(session, date.fromisoformat(curve_day))
        except Exception as e:
            print(f"[AVISO] DOL/FRC B3 {curve_day}: {e}")
    prev_day = good[-2] if len(good) > 1 else None

    # todos os papéis registrados dos emissores (SND), mesmo sem ANBIMA nem negócio
    try:
        regs = fetch_registered(session)
    except Exception as e:
        print(f"[ERRO] lista de emissões SND: {e}")
        regs = []
    n_new = 0
    for rg in regs:
        ticker, label = group_of({"name": rg["issuer"]})
        if not ticker:
            continue
        if rg["code"] not in db["papers"]:
            n_new += 1
        pp = db["papers"].setdefault(rg["code"], {"code": rg["code"], "series": [], "trades": [], "index": "", "maturity": ""})
        pp.setdefault("name", rg["issuer"])
        pp["ticker"], pp["issuer"] = ticker, label
        pp["status"] = rg["status"]
    print(f"[INFO] SND: {len(regs)} emissões registradas; {n_new} papéis dos emissores sem ANBIMA/negócio adicionados.")

    # nova emissão: papel dos emissores que não estava na lista conhecida
    tk = {rg["code"]: group_of({"name": rg["issuer"]})[0] for rg in regs}
    ours = sorted(c for c, t in tk.items() if t)
    known = set(db.get("knownCodes", []))
    # emissor recém-incluído na lista: os papéis dele entram na base sem virar "nova emissão"
    known_iss = set(db.get("knownIssuers") or {db["papers"][c].get("ticker") for c in known if c in db["papers"]})
    fresh = [c for c in ours if c not in known and tk[c] in known_iss] if known else []  # 1ª execução só grava a base
    db["knownIssuers"] = sorted(t for t in known_iss | {tk[c] for c in ours} if t)
    today_iso = datetime.now(BRT).date().isoformat()
    if fresh:
        for c in fresh:
            pp = db["papers"].get(c, {})
            db["newIssues"].append({"code": c, "issuer": pp.get("issuer"), "ticker": pp.get("ticker"), "detectedAt": today_iso})
        print(f"[INFO] NOVAS EMISSÕES: {', '.join(fresh)}")
    db["knownCodes"] = sorted(known | set(ours))
    db["newIssues"] = [x for x in db["newIssues"] if x["detectedAt"] >= (datetime.now(BRT).date() - timedelta(days=30)).isoformat()]

    # ficha (emissão, vencimento, valor nominal, remuneração) e agenda de juros/amortizações
    n_det = 0
    # ficha (SND, parâmetro selecao=) e agenda: favoritos e emissões novas primeiro, até 40 por execução
    fresh_set = set(fresh) | {x["code"] for x in db.get("newIssues", [])[-20:]}
    order = sorted(db["papers"].values(), key=lambda q: (q["code"] not in FAVORITES, q["code"] not in fresh_set, q["code"]))
    budget = 40
    for pp in order:
        if not pp.get("ticker") or pp.get("section") in ("CRA", "CRI"):
            continue
        if budget <= 0:
            break
        refresh_agenda = pp.get("agendaAt", "") < (datetime.now(BRT).date() - timedelta(days=7)).isoformat()
        if pp.get("details") and pp.get("detailsV") == 2 and not refresh_agenda:
            continue
        try:
            budget -= 1
            if not pp.get("details") or pp.get("detailsV") != 2:
                pp["details"] = fetch_details(session, pp["code"])
                pp["detailsV"] = 2
            n_det += 1
        except Exception as e:
            print(f"[AVISO] ficha {pp['code']}: {e}")
        try:
            pp["agenda"] = fetch_agenda(session, pp["code"])
        except Exception as e:
            print(f"[AVISO] agenda {pp['code']}: {e}")
        pp["agendaAt"] = today_iso
    print(f"[INFO] fichas/agendas atualizadas: {n_det}")
    sample = db["papers"].get("VAMO33", {})
    print("[INFO] exemplo ficha VAMO33:", dict(list((sample.get("details") or {}).items())[:25]))
    print("[INFO] exemplo agenda VAMO33:", (sample.get("agenda") or [])[:8])

    if fresh and os.environ.get("SMTP_HOST"):
        try:
            send_new_issues(fresh, db["papers"], session)
        except Exception as e:
            print(f"[ERRO] e-mail de nova emissão: {e}")

    # PU da curva (SND) para papéis sem taxa ANBIMA: dá um gráfico mesmo sem mercado
    start = (datetime.now(BRT).date() - timedelta(days=90))
    for pp in db["papers"].values():
        if pp.get("series") and any(x[1] is not None for x in pp["series"]):
            continue
        if not pp.get("ticker") or (pp.get("status") and not pp["status"].upper().startswith("REG")):
            continue
        try:
            hist = fetch_pu_historico(session, pp["code"], start, datetime.now(BRT).date())
        except Exception as e:
            print(f"[AVISO] PU histórico {pp['code']}: {e}")
            continue
        pp["puCurve"] = hist[-90:]

    # favoritos sempre aparecem, mesmo sem taxa ANBIMA nem negócio no período
    for f in FAVORITES:
        db["papers"].setdefault(f, {"code": f, "series": [], "trades": [], "name": "", "index": "", "maturity": "",
                                    "issuer": next((pp.get("issuer") for pp in db["papers"].values()
                                                    if pp["code"][:4] == f[:4] and pp.get("issuer")), f[:4]),
                                    "ticker": next((pp.get("ticker") for pp in db["papers"].values()
                                                    if pp["code"][:4] == f[:4] and pp.get("ticker")), None)})

    cutoff = (datetime.now(BRT).date() - timedelta(days=KEEP_DAYS)).isoformat()
    papers = []
    for p in db["papers"].values():
        g = CODE_GROUPS.get(p["code"][:4])
        if g and p.get("section") not in ("CRA", "CRI"):
            p["ticker"], p["issuer"] = g
        p["series"] = [s for s in p["series"] if s[0] >= cutoff]
        p["trades"] = [t for t in p.get("trades", []) if t[0] >= cutoff]
        p["anbima"] = bool(p["series"])
        if p["series"] or p["trades"] or p.get("puCurve") or p.get("status") or p["code"] in FAVORITES:
            papers.append(p)
    papers.sort(key=lambda p: (p.get("issuer") or "", p["code"]))
    dates = sorted(d for d in have if d >= cutoff)

    DEB_FILE.write_text(json.dumps({
        "updatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": "ANBIMA - taxas indicativas de debêntures",
        "lastDate": dates[-1] if dates else None,
        "dates": dates,
        "favoritesDefault": FAVORITES,
        "curves": {k: (v if k == curve_day else {kk: vv for kk, vv in v.items() if kk not in ("usd", "usdMkt")}) for k, v in curves.items() if k >= cutoff},
        "curveLatest": ({"date": curve_day, **curves[curve_day],
                         "prevDate": prev_day, "prevNtnb": curves[prev_day]["ntnb"] if prev_day else []}
                        if curve_day else (old_latest if (old_latest := (db.get("curveLatestOld") or {})) else {})),
        "tradeDays": sorted(d for d in db.get("tradeDays", []) if d >= cutoff),
        "knownCodes": db.get("knownCodes", []),
        "craDates": db.get("craDates", []),
        "issuersKey": db.get("issuersKey"),
        "bdiDays": db.get("bdiDays", []),
        "bdiAt": db.get("bdiAt", {}),
        "newIssues": db.get("newIssues", []),
        "papers": papers,
    }, ensure_ascii=False))
    if DEB_FILE.stat().st_size > 50_000_000:  # proteção: arquivo inchado não vai para o repositório
        print(f"[ERRO] debentures.json com {DEB_FILE.stat().st_size // 1_000_000} MB; restaurando a versão anterior.")
        if _orig_deb is not None:
            DEB_FILE.write_bytes(_orig_deb)
        sys.exit(1)
    write_panel_file()
    print(f"[INFO] {len(papers)} papéis salvos; {fetched} arquivo(s) novo(s); último dia {dates[-1] if dates else '-'}.")
    for f in FAVORITES:
        p = db["papers"].get(f)
        last = p["series"][-1] if p and p["series"] else None
        ntr = len(p.get("trades", [])) if p else 0
        print(f"[INFO] favorito {f}: {'sem taxa ANBIMA' if not last else f'{last[0]} taxa {last[1]} PU {last[2]}'}; {ntr} dia(s) com negócio")


if __name__ == "__main__":
    main()
