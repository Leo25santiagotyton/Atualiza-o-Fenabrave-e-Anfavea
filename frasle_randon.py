"""
Frasle e Randoncorp: indicadores mensais para a aba Monitoramento
-----------------------------------------------------------------
Junta em alerts/frasle_randon.json:

- receita: receita líquida consolidada mensal (preliminar) que a Frasle Mobility (FRAS3) e a Randoncorp
  (RAPT4) divulgam em Comunicado ao Mercado na CVM (dados abertos IPE + PDF do RAD). A Frasle encerra a
  divulgação mensal com o mês de referência novembro/2026.
- abcr: Índice ABCR (fluxo pedagiado de veículos leves e pesados, ABCR/Tendências), planilha histórica
  "abcr_MMAA.xlsx" linkada em abcr.org.br.
- comex: exportação e importação (Comex Stat) de material de fricção (SH4 6813: pastilhas e lonas) e de
  freios e servofreios e suas partes (SH6 8708.30).
- receita_tri: receita líquida consolidada por trimestre de Tupy, Frasle e Randoncorp (CVM, dados abertos ITR/DFP).
- cambio: médias mensais do dólar (PTAX/SGS 3698, Banco Central) e do peso mexicano em reais (dólar ÷ MXN por US$, FRED).
- reboques_eua: pedidos líquidos e carteira de reboques nos EUA (ACT Research), lidos das notícias listadas
  na página de manchetes da ACT.

Uso:
  python frasle_randon.py          # atualiza
  python frasle_randon.py --diag   # imprime detalhes de cada fonte
"""

import argparse
import csv
import io
import json
import re
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).parent
OUT = ROOT / "alerts" / "frasle_randon.json"
BRT = timezone(timedelta(hours=-3))
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36", "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8"}
EMPRESAS = {"FRAS3": (r"FRAS.?LE", "Frasle Mobility"), "RAPT4": (r"RANDON", "Randoncorp")}
MESES_PT = {"jan": 1, "fev": 2, "mar": 3, "abr": 4, "mai": 5, "jun": 6, "jul": 7, "ago": 8, "set": 9, "out": 10, "nov": 11, "dez": 12}
MESES_EN = {"january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6, "july": 7, "august": 8,
            "september": 9, "october": 10, "november": 11, "december": 12}
RAD_HDR = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
           "Upgrade-Insecure-Requests": "1", "Connection": "keep-alive"}
COMEX_API = "https://api-comexstat.mdic.gov.br"
COMEX_GRUPOS = {"fric": ("Material de fricção (pastilhas, lonas) · SH 6813", "6813"),
                "freio": ("Freios e suas partes · SH 8708.30", "870830")}
ANO_INI = 2023
DIAG = False


def log(*a):
    print(*a, flush=True)


def _ler():
    try:
        return json.loads(OUT.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _br(s):
    return float(s.replace(".", "").replace(",", "."))


# ------------------------------------------------------------------ receita mensal (CVM)
def _ipe(s, ano):
    r = s.get(f"https://dados.cvm.gov.br/dados/CIA_ABERTA/DOC/IPE/DADOS/ipe_cia_aberta_{ano}.zip", timeout=120)
    r.raise_for_status()
    z = zipfile.ZipFile(io.BytesIO(r.content))
    return list(csv.DictReader(io.TextIOWrapper(z.open(z.namelist()[0]), encoding="latin-1"), delimiter=";"))


def _tabela_receita(txt):
    """Tabela 'Receita Líquida Consolidada (R$ Milhões)'. Cabeçalho com meses e, conforme a empresa, colunas de
    trimestre (1T, 2T...) e Total/Acumulado; linhas por ano. Confere as somas (trimestre e total) antes de aceitar."""
    linhas = [l.strip() for l in txt.splitlines() if l.strip()]
    for i, l in enumerate(linhas):
        toks = re.findall(r"[A-Za-zçÇ]+\.?|\b\d[T7]\b", l)  # no OCR o "3T" às vezes vira "37"
        if not toks or not re.match(r"jan", toks[0], re.I):
            continue
        cols = []
        for t in toks:
            t3 = t.rstrip(".").lower()[:3]
            if t3 in MESES_PT:
                cols.append(("m", MESES_PT[t3]))
            elif re.match(r"\d[T7]$", t, re.I):
                cols.append(("q", int(t[0])))
            elif t3 in ("tot", "acu"):
                cols.append(("t", 0))
        out = {}
        for l2 in linhas[i + 1:i + 5]:
            m = re.match(r"^(20\d\d)\D{0,3}\s+(.*)$", l2)
            if not m:
                continue
            # números com uma casa decimal; no OCR a vírgula some ("3609" = 360,9) e a soma confere depois
            nums = [_br(v) if "," in v else int(v) / 10 for v in
                    re.findall(r"-?\d{1,3}(?:\.\d{3})+,\d|-?\d+,\d|(?<![\d,.%])\d{3,6}(?![\d,.%])", m.group(2))]
            if len(nums) < len(cols):
                continue
            vals = dict()
            ok = True
            soma_q, soma_t = 0.0, 0.0
            for (k, n), v in zip(cols, nums):
                if k == "m":
                    vals[n] = v
                    soma_q += v
                    soma_t += v
                elif k == "q":
                    ok &= abs(soma_q - v) <= max(1.0, v * 0.002)
                    soma_q = 0.0
                else:
                    ok &= abs(soma_t - v) <= max(1.5, v * 0.002)
            if not ok:
                log(f"[AVISO] receita {m.group(1)}: somas não batem, linha ignorada: {l2[:160]}")
                continue
            for n, v in vals.items():
                out[f"{m.group(1)}-{n:02d}"] = round(v, 1)
        if out:
            return out
    return {}


def _texto_pdf(conteudo):
    """Texto do PDF; se a tabela vier como imagem, tenta OCR (tesseract) na página."""
    import pdfplumber
    with pdfplumber.open(io.BytesIO(conteudo)) as pdf:
        txt = "\n".join((p.extract_text() or "") for p in pdf.pages)
        if _tabela_receita(txt):
            return txt
        try:
            import pytesseract
            ocr = []
            for p in pdf.pages[:2]:
                img = p.to_image(resolution=300).original
                ocr.append(pytesseract.image_to_string(img, lang="por", config="--psm 6"))
            return txt + "\n" + "\n".join(ocr)
        except Exception as e:
            log(f"[AVISO] OCR indisponível: {type(e).__name__}: {e}")
            return txt


def _baixa_pdf(s, url):
    """PDF do RAD/CVM. O RAD às vezes responde com uma página HTML em vez do arquivo: tenta de novo com pausa."""
    import base64
    import time
    ult = None
    for espera in (0, 4, 10, 20):
        time.sleep(espera)
        try:
            pr = s.get(url, timeout=90, headers=RAD_HDR)
        except Exception as e:
            ult = e
            continue
        if pr.content.startswith(b"%PDF"):
            return pr.content
        mb = re.search(rb"JVBERi0[A-Za-z0-9+/=\s]{200,}", pr.content)  # PDF em base64 dentro da página
        if mb:
            return base64.b64decode(re.sub(rb"\s", b"", mb.group(0)))
        ult = RuntimeError(f"resposta não é PDF ({pr.status_code}, {pr.headers.get('content-type')})")
    raise ult


def receita(s, base):
    """Lê, para cada ano, o comunicado mais novo (ele traz o ano inteiro até o mês, revisado). Se o mais novo não
    tiver a tabela em texto nem OCR legível, usa o anterior. Só baixa comunicados ainda não lidos."""
    res = {t: dict(base.get(t) or {}) for t in EMPRESAS}
    for t in res:
        res[t].setdefault("meses", {})
        res[t]["nome"] = EMPRESAS[t][1]
    ano = datetime.now(BRT).year
    rows = []
    for a in (ano - 1, ano):
        try:
            rows += _ipe(s, a)
        except Exception as e:
            log(f"[AVISO] IPE {a}: {e}")
    for t, (pat, _) in EMPRESAS.items():
        docs = [x for x in rows if re.search(pat, x.get("Nome_Companhia", ""), re.I)
                and re.search(r"receita", x.get("Assunto") or "", re.I) and x.get("Categoria") == "Comunicado ao Mercado"]
        docs.sort(key=lambda x: (x.get("Data_Entrega") or "", x.get("Protocolo_Entrega") or ""), reverse=True)
        lidos = set(res[t].get("protocolos") or [])
        anos_ok, novos = set(), set()
        for x in docs:
            yr = (x.get("Data_Referencia") or x.get("Data_Entrega") or "")[:4]
            prot = x.get("Protocolo_Entrega") or x.get("Link_Download")
            if yr in anos_ok:
                continue
            if prot in lidos:  # o mais novo deste ano já foi lido numa execução anterior
                anos_ok.add(yr)
                continue
            try:
                txt = _texto_pdf(_baixa_pdf(s, x["Link_Download"]))
            except Exception as e:
                log(f"[AVISO] {t} {x.get('Assunto')}: {e}")
                continue  # não marca como lido: tenta de novo na próxima execução
            lidos.add(prot)
            tab = _tabela_receita(txt)
            if DIAG:
                log(f"[DIAG] {t} {x.get('Data_Entrega')} {x.get('Assunto')}: {len(tab)} meses · {txt[:300]!r} … {txt[-1500:]!r}")
            if not tab:
                log(f"[AVISO] {t}: tabela de receita não encontrada em '{x.get('Assunto')}' (imagem?); usando o comunicado anterior.")
                continue
            for k, v in tab.items():
                if k not in novos:  # o comunicado mais novo prevalece
                    res[t]["meses"][k] = v
                    novos.add(k)
            anos_ok.add(yr)
            if not res[t].get("ultimo_comunicado") or (x.get("Data_Entrega") or "") > res[t]["ultimo_comunicado"].get("data", ""):
                res[t]["ultimo_comunicado"] = {"data": x.get("Data_Entrega"), "assunto": x.get("Assunto"), "link": x.get("Link_Download")}
        res[t]["protocolos"] = sorted(lidos)
    for t in res:
        res[t]["meses"] = dict(sorted(res[t]["meses"].items()))
        ms = list(res[t]["meses"])
        res[t]["ultimo"] = ms[-1] if ms else None
        log(f"[INFO] receita {t}: {len(ms)} meses, último {res[t]['ultimo']}.")
    return res


# ------------------------------------------------------------------ Índice ABCR
def abcr(s):
    import openpyxl
    url = None
    for pag in ("https://abcr.org.br", "https://melhoresrodovias.org.br/indice-abcr_2/"):
        try:
            soup = BeautifulSoup(s.get(pag, timeout=60).text, "html.parser")
        except Exception as e:
            log(f"[AVISO] ABCR {pag}: {e}")
            continue
        xs = [requests.compat.urljoin(pag, a["href"]) for a in soup.find_all("a", href=True) if re.search(r"abcr_\d{4}\.xlsx?$", a["href"], re.I)]
        if xs:
            url = xs[0]
            break
    if not url:
        log("[AVISO] ABCR: planilha histórica não encontrada.")
        return None
    r = s.get(url, timeout=90)
    r.raise_for_status()
    wb = openpyxl.load_workbook(io.BytesIO(r.content), data_only=True, read_only=True)
    if DIAG:
        for ws in wb.worksheets:
            log(f"[DIAG] ABCR aba '{ws.title}'")
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                if i < 12:
                    log("   ", [c for c in row[:14]])
    series = {}
    for ws in wb.worksheets:
        rows = list(ws.iter_rows(values_only=True))
        # acha a linha de cabeçalho com "leves" e "pesados"
        hi = next((i for i, row in enumerate(rows[:30]) if row and sum(1 for c in row if isinstance(c, str) and re.search(r"leve|pesad|total", c, re.I)) >= 2), None)
        if hi is None:
            continue
        hdr = [str(c or "").strip() for c in rows[hi]]
        cols = {}
        for j, h in enumerate(hdr):
            hl = h.lower()
            for k in ("leves", "pesados", "total"):
                if k[:4] in hl and k not in cols:
                    cols[k] = j
        if "pesados" not in cols:
            continue
        nome = ws.title.strip()
        pts = []
        for row in rows[hi + 1:]:
            d = row[0] if row else None
            if isinstance(d, datetime):
                k = f"{d.year}-{d.month:02d}"
            elif isinstance(d, str) and re.match(r"^\d{1,2}/\d{4}$|^\d{4}-\d{2}", d.strip()):
                dd = d.strip()
                k = f"{dd[-4:]}-{int(dd.split('/')[0]):02d}" if "/" in dd else dd[:7]
            else:
                continue
            p = {"mes": k}
            for c, j in cols.items():
                v = row[j] if j < len(row) else None
                if isinstance(v, (int, float)):
                    p[c] = round(float(v), 2)
            if "pesados" in p:
                pts.append(p)
        if pts:
            series[nome] = pts
    log(f"[INFO] ABCR: {url} · abas com série: {', '.join(f'{k} ({len(v)})' for k, v in series.items()) or 'nenhuma'}.")
    return {"fonte": url, "series": series} if series else None


# ------------------------------------------------------------------ Comex Stat
def _comex_post(body):
    r = requests.post(COMEX_API + "/general", json=body, timeout=90, headers={"Accept": "application/json"})
    if r.status_code != 200:
        raise RuntimeError(f"{r.status_code} {r.text[:300]}")
    return r.json()["data"]["list"]


def comex():
    agora = datetime.now(BRT)
    upd = requests.get(COMEX_API + "/general/dates/updated", timeout=40).json()["data"]
    meses = {}
    for flow in ("export", "import"):
        for g, (_, cod) in COMEX_GRUPOS.items():
            filtro = ("heading" if len(cod) == 4 else "subHeading")
            lista = None
            for fname in (filtro, "sh4" if len(cod) == 4 else "sh6"):
                body = {"flow": flow, "monthDetail": True, "period": {"from": f"{ANO_INI}-01", "to": f"{agora.year}-12"},
                        "filters": [{"filter": fname, "values": [cod]}], "metrics": ["metricFOB", "metricKG"]}
                try:
                    lista = _comex_post(body)
                    break
                except Exception as e:
                    log(f"[AVISO] Comex {flow} {cod} filtro {fname}: {e}")
            if lista is None:
                continue
            for x in lista:
                k = f"{x['year']}-{int(x['monthNumber']):02d}"
                e = meses.setdefault(k, {"mes": k})
                p = ("exp_" if flow == "export" else "imp_") + g
                e[p + "_fob"] = e.get(p + "_fob", 0) + float(x.get("metricFOB") or 0)
                e[p + "_kg"] = e.get(p + "_kg", 0) + float(x.get("metricKG") or 0)
    log(f"[INFO] Comex Stat (fricção/freios): {len(meses)} meses; base até {upd.get('monthNumber')}/{upd.get('year')}.")
    if not meses:
        return None
    return {"atualizado": upd.get("updated"), "ultimo": f"{upd.get('year')}-{int(upd.get('monthNumber')):02d}",
            "grupos": {g: v[0] for g, v in COMEX_GRUPOS.items()}, "meses": [meses[k] for k in sorted(meses)]}


# ------------------------------------------------------------------ ACT: reboques nos EUA
def _mes_ref(texto, titulo, hoje):
    for src in (titulo, texto[:3000]):
        ms = list(re.finditer(r"\b(" + "|".join(MESES_EN) + r")\b", src, re.I))
        m = ms[-1] if ms else None  # o mês citado mais perto do número
        if m:
            mm = MESES_EN[m.group(1).lower()]
            y = hoje.year if mm <= hoje.month + 1 else hoje.year - 1
            m2 = re.search(m.group(1) + r"\s+(20\d\d)", src, re.I)
            if m2:
                y = int(m2.group(1))
            return f"{y}-{mm:02d}"
    return None


def reboques_eua(s, base):
    hoje = datetime.now(BRT)
    dados = dict(base or {})
    try:
        soup = BeautifulSoup(s.get("https://www.actresearch.net/resources/trends-headlines", timeout=40).text, "html.parser")
    except Exception as e:
        log(f"[AVISO] ACT: {e}")
        return dados
    links = []
    for a in soup.find_all("a", href=True):
        t = a.get_text(" ", strip=True)
        h = re.sub(r"[?&]utm_[^#]*$", "", a["href"])
        if h.startswith("http") and re.search(r"trailer", t, re.I) and re.search(r"order|backlog", t, re.I) and h not in [x[1] for x in links]:
            links.append((t, h))
    for titulo, href in links[:12]:
        try:
            r = s.get(href, timeout=40)
            if r.status_code != 200:
                continue
            texto = " ".join(BeautifulSoup(r.text, "html.parser").get_text(" ").split())
        except Exception:
            continue
        # recorta o miolo da matéria (a partir da primeira menção a ACT + trailer)
        i = texto.lower().find("trailer", max(0, texto.find(titulo[:40]) if titulo[:40] in texto else 0))
        corpo = texto[max(0, i - 400):i + 3000]
        mes = None
        prelim = bool(re.search(r"prelim", titulo + corpo[:600], re.I))
        mo = re.search(r"net (?:trailer )?orders?\D{0,40}?(?:totaled|totalled|of|at|reached|were|came in at|hit)\s+(?:about\s+|nearly\s+|approximately\s+)?([\d,]{4,7})", corpo, re.I) \
            or re.search(r"([\d,]{5,7})\s+(?:units\s+)?(?:in\s+)?net (?:trailer )?orders", corpo, re.I)
        mb = re.search(r"backlog\D{0,40}?(?:reached|to|of|at|totaled|stood at)\s+([\d,]{5,7})", corpo, re.I)
        mr = re.search(r"backlog[- ]to[- ]build[^.]{0,60}?(\d+(?:\.\d)?)\s*months", corpo, re.I)
        if mo:
            # mês: o do título; senão, o citado logo antes do número de pedidos (evita pegar outro mês da matéria)
            mes = _mes_ref("", titulo, hoje) if re.search("|".join(MESES_EN), titulo, re.I) else _mes_ref(corpo[max(0, mo.start() - 250):mo.end()], "", hoje)
        if DIAG:
            log(f"[DIAG] ACT '{titulo}' mês={mes} prelim={prelim} pedidos={mo and mo.group(1)} backlog={mb and mb.group(1)} ratio={mr and mr.group(1)}")
        if not mes or not mo:
            continue
        ped = int(mo.group(1).replace(",", ""))
        if not 2000 <= ped <= 80000:
            continue
        cur = dados.get(mes) or {}
        if cur.get("final") and prelim:
            continue
        novo = {"pedidos": ped, "final": not prelim, "fonte": href}
        if mb:
            b = int(mb.group(1).replace(",", ""))
            if 20000 <= b <= 400000:
                novo["carteira"] = b
        if mr:
            novo["meses_carteira"] = float(mr.group(1))
        for k in ("carteira", "meses_carteira"):
            if k not in novo and cur.get(k) is not None:
                novo[k] = cur[k]
        dados[mes] = novo
    log(f"[INFO] ACT reboques: {len(dados)} meses ({', '.join(sorted(dados)[-4:])}).")
    return dict(sorted(dados.items()))


# ------------------------------------------------------------------ câmbio (BCB)
def cambio(s):
    """Médias mensais: dólar (PTAX venda, SGS 3698) e peso mexicano em reais (dólar ÷ MXN por US$ do FRED/Fed)."""
    out = {}
    try:
        r = s.get("https://api.bcb.gov.br/dados/serie/bcdata.sgs.3698/dados", params={"formato": "json", "dataInicial": f"01/01/{ANO_INI - 1}"}, timeout=60)
        r.raise_for_status()
        out["usd"] = {f"{x['data'][6:10]}-{x['data'][3:5]}": round(float(x["valor"]), 4) for x in r.json()}
    except Exception as e:
        log(f"[AVISO] câmbio USD: {e}")
    # peso mexicano em reais = (R$/US$) ÷ (MXN/US$); MXN/US$ é a média mensal do Fed (FRED, série EXMXUS)
    try:
        r = s.get("https://fred.stlouisfed.org/graph/fredgraph.csv", params={"id": "EXMXUS", "cosd": f"{ANO_INI - 1}-01-01"}, timeout=150)
        r.raise_for_status()
        mxus = {}
        for linha in r.text.splitlines()[1:]:
            d, _, v = linha.partition(",")
            try:
                mxus[d[:7]] = float(v)
            except ValueError:
                continue
        usd = out.get("usd") or {}
        mx = {k: round(usd[k] / v, 5) for k, v in sorted(mxus.items()) if k in usd and v}
        if mx:
            out["mxn"] = mx
    except Exception as e:
        log(f"[AVISO] câmbio MXN (FRED): {e}")
    log(f"[INFO] câmbio: " + ", ".join(f"{k} {len(v)} meses (último {max(v)})" for k, v in out.items()))
    return out or None


# ------------------------------------------------------------------ receita trimestral (CVM ITR/DFP)
TRI_EMP = {"TUPY3": r"\bTUPY\b", "FRAS3": r"FRAS.?LE", "RAPT4": r"RANDON"}


def _dre_rows(s, tipo, ano):
    """Linhas da conta 3.01 (receita líquida) da DRE consolidada nos dados abertos da CVM (ITR ou DFP)."""
    r = s.get(f"https://dados.cvm.gov.br/dados/CIA_ABERTA/DOC/{tipo.upper()}/DADOS/{tipo}_cia_aberta_{ano}.zip", timeout=240)
    if r.status_code == 404:
        return []
    r.raise_for_status()
    z = zipfile.ZipFile(io.BytesIO(r.content))
    nome = next((n for n in z.namelist() if "DRE_con" in n), None)
    if not nome:
        return []
    out = []
    for x in csv.DictReader(io.TextIOWrapper(z.open(nome), encoding="latin-1"), delimiter=";"):
        if x.get("CD_CONTA") != "3.01" or x.get("ORDEM_EXERC") not in ("ÚLTIMO", "ULTIMO"):
            continue
        emp = next((t for t, pat in TRI_EMP.items() if re.search(pat, x.get("DENOM_CIA", ""), re.I)), None)
        if emp:
            out.append((emp, x))
    return out


def receita_trimestral(s, base):
    """Receita líquida consolidada por trimestre (R$ mi). ITR traz o 1º ao 3º trimestre; o 4º é o ano (DFP) menos os
    três primeiros. Baixa os arquivos no máximo uma vez por dia."""
    hoje = datetime.now(BRT)
    if base and (base.get("lido_em") or "")[:10] == hoje.date().isoformat():
        return base
    tri = {t: {} for t in TRI_EMP}
    anual = {t: {} for t in TRI_EMP}
    escolhido = {}
    for ano in range(ANO_INI - 1, hoje.year + 1):
        for tipo in ("itr", "dfp"):
            try:
                rows = _dre_rows(s, tipo, ano)
            except Exception as e:
                log(f"[AVISO] CVM {tipo.upper()} {ano}: {e}")
                continue
            for emp, x in rows:
                ini, fim = x.get("DT_INI_EXERC", ""), x.get("DT_FIM_EXERC", "")
                try:
                    v = float(x["VL_CONTA"])
                except (KeyError, ValueError):
                    continue
                esc = (x.get("ESCALA_MOEDA") or "").upper()
                v = v / 1000 if esc.startswith("MIL") else v / 1e6  # → R$ milhões
                chave = (emp, tipo, ini, fim)
                ver = int(x.get("VERSAO") or 0)
                if chave in escolhido and escolhido[chave] > ver:
                    continue
                escolhido[chave] = ver
                d0 = datetime.strptime(ini, "%Y-%m-%d")
                d1 = datetime.strptime(fim, "%Y-%m-%d")
                meses = (d1.year - d0.year) * 12 + d1.month - d0.month + 1
                if tipo == "itr" and meses == 3:
                    tri[emp][f"{d1.year}T{(d1.month - 1) // 3 + 1}"] = round(v, 1)
                elif tipo == "dfp" and meses == 12:
                    anual[emp][d1.year] = v
    for emp in TRI_EMP:
        for a, v in anual[emp].items():
            q = [tri[emp].get(f"{a}T{i}") for i in (1, 2, 3)]
            if all(x is not None for x in q):
                tri[emp][f"{a}T4"] = round(v - sum(q), 1)
        tri[emp] = dict(sorted(tri[emp].items()))
    log("[INFO] receita trimestral: " + ", ".join(f"{t} {len(v)} tri (último {max(v) if v else '–'})" for t, v in tri.items()))
    if not any(tri.values()):
        return base
    return {"lido_em": hoje.isoformat(timespec="seconds"), "empresas": tri}


def main():
    global DIAG
    ap = argparse.ArgumentParser()
    ap.add_argument("--diag", action="store_true")
    DIAG = ap.parse_args().diag
    base = _ler()
    s = requests.Session()
    s.headers.update(UA)
    out = dict(base)
    for nome, fn in (("receita", lambda: receita(s, base.get("receita") or {})), ("abcr", lambda: abcr(s)),
                     ("comex", comex), ("reboques_eua", lambda: reboques_eua(s, base.get("reboques_eua"))),
                     ("cambio", lambda: cambio(s)), ("receita_tri", lambda: receita_trimestral(s, base.get("receita_tri")))):
        try:
            v = fn()
            if v:
                out[nome] = v
        except Exception as e:
            log(f"[ERRO] {nome}: {type(e).__name__}: {e}")
    out["updatedAt"] = datetime.now(BRT).isoformat(timespec="seconds")
    OUT.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    log(f"[OK] {OUT.name}: {', '.join(k for k in ('receita', 'abcr', 'comex', 'reboques_eua', 'cambio', 'receita_tri') if out.get(k))}.")


if __name__ == "__main__":
    main()
