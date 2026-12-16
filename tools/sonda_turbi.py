"""Sonda temporária: fontes para a aba Frasle/Randon (CVM IPE, ABCR, ACT reboques, ANP diesel)."""
import csv
import io
import re
import sys
import zipfile
from pathlib import Path

import requests
from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from monitor import BROWSER_HEADERS  # noqa: E402

s = requests.Session()
s.headers.update(BROWSER_HEADERS)


def get(u, **kw):
    try:
        r = s.get(u, timeout=60, **kw)
        print("GET", u, r.status_code, r.headers.get("content-type"), len(r.content))
        return r
    except Exception as e:
        print("ERR", u, e)


def links(r, pat):
    if not r or r.status_code != 200:
        return []
    out = []
    for a in BeautifulSoup(r.text, "html.parser").find_all("a", href=True):
        t = a.get_text(" ", strip=True)
        h = requests.compat.urljoin(r.url, a["href"])
        if re.search(pat, t + " " + h, re.I):
            out.append((t[:120], h))
    for t, h in out[:60]:
        print("  LINK", t, "|", h)
    return out


print("=== CVM IPE ===")
for ano in (2025, 2026):
    r = get(f"https://dados.cvm.gov.br/dados/CIA_ABERTA/DOC/IPE/DADOS/ipe_cia_aberta_{ano}.zip")
    if not r or r.status_code != 200:
        continue
    z = zipfile.ZipFile(io.BytesIO(r.content))
    for n in z.namelist():
        rows = list(csv.DictReader(io.TextIOWrapper(z.open(n), encoding="latin-1"), delimiter=";"))
        print("FILE", n, len(rows), list(rows[0].keys()) if rows else "")
        sel = [x for x in rows if re.search(r"FRAS|RANDON", x.get("Nome_Companhia", ""), re.I)
               and re.search(r"receita", (x.get("Assunto") or "") + (x.get("Especie") or "") + (x.get("Tipo") or ""), re.I)]
        for x in sel[-14:]:
            print("  IPE", x.get("Nome_Companhia"), x.get("Data_Referencia"), x.get("Data_Entrega"), x.get("Categoria"), "|", x.get("Tipo"), "|", x.get("Especie"), "|", (x.get("Assunto") or "")[:150], "|", x.get("Link_Download"))
        if ano == 2026:
            for x in sel[-2:]:
                pr = get(x.get("Link_Download"))
                if pr and pr.status_code == 200:
                    try:
                        import pdfplumber
                        with pdfplumber.open(io.BytesIO(pr.content)) as pdf:
                            txt = "\n".join((p.extract_text() or "") for p in pdf.pages)
                        print("  PDFTEXT", txt[:3500].replace("\n", " ¶ "))
                    except Exception as e:
                        print("  PDFERR", e, pr.content[:200])

print("=== ABCR ===")
for u in ("https://abcr.org.br", "https://abcr.org.br/indice-abcr", "https://www.abcr.org.br/indice-abcr",
          "https://abcr.org.br/estatisticas", "https://melhoresrodovias.org.br/indice-abcr/"):
    links(get(u), r"[íi]ndice|xls|\.pdf|estat|fluxo")

print("=== ACT reboques ===")
r = get("https://www.actresearch.net/resources/trends-headlines")
for t, h in links(r, r"trailer"):
    rr = get(h)
    if rr and rr.status_code == 200:
        print("  TEXT", " ".join(BeautifulSoup(rr.text, "html.parser").get_text(" ").split())[:2500])
        break

print("=== ANP diesel ===")
for u in ("https://www.gov.br/anp/pt-br/centrais-de-conteudo/dados-abertos/vendas-de-derivados-de-petroleo-e-biocombustiveis",
          "https://dados.gov.br/dados/conjuntos-dados/vendas-de-derivados-de-petroleo-e-biocombustiveis"):
    links(get(u), r"\.csv|diesel|uf|segmento")
