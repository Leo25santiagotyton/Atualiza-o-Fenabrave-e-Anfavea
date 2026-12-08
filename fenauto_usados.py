"""
Mercado de veículos usados e seminovos (FENAUTO)
------------------------------------------------
A FENABRAVE parou de publicar o "Informativo - Usados" em junho de 2025; o dado mensal de
transferências de usados e seminovos hoje sai nos press releases da FENAUTO (Federação
Nacional das Associações dos Revendedores de Veículos Automotores), no começo de cada mês,
com o resultado do mês anterior.

Lê a página de press releases, abre os textos de resultado mensal e extrai: total do mês,
variação sobre o mês anterior, acumulado do ano (e o do ano anterior), volume por segmento,
seminovos (0 a 3 anos) e os modelos mais negociados. Guarda o histórico em
alerts/usados_fenauto.json, que entra na aba Monitoramento (monitoramento.py).

Uso:
  python fenauto_usados.py              # atualiza o histórico
  python fenauto_usados.py --arquivo X  # lê o texto de um press release salvo (teste)
"""

import argparse
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

from monitor import BROWSER_HEADERS

OUT = Path(__file__).parent / "alerts" / "usados_fenauto.json"
LISTA = "https://www.fenauto.org.br/news/categoria/press-releases"
BRT = timezone(timedelta(hours=-3))
MESES = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto",
         "setembro", "outubro", "novembro", "dezembro"]
SEGMENTOS = {"automóveis": "Automóveis", "autos": "Automóveis", "comerciais leves": "Comerciais leves",
             "motos": "Motos", "comerciais pesados": "Comerciais pesados"}
NUM = r"(\d{1,3}(?:\.\d{3})+)"
PCT = r"([+\-−–]?\s?\d+(?:,\d+)?)\s?%"


def _n(s):
    return int(s.replace(".", ""))


def _p(s):
    return float(s.replace(" ", "").replace("−", "-").replace("–", "-").replace(",", "."))


def referencia(texto):
    """Mês de referência: o press release sai no começo do mês seguinte ("06 Outubro 2026" → setembro/2026)."""
    m = re.search(r"\b(\d{1,2}) (" + "|".join(MESES) + r") (\d{4})\b", texto, re.I)
    if not m:
        return None
    mes, ano = MESES.index(m.group(2).lower()) + 1, int(m.group(3))
    mes, ano = (12, ano - 1) if mes == 1 else (mes - 1, ano)
    return f"{ano}-{mes:02d}", int(m.group(1))


def parse(texto):
    """Números de um press release de resultado mensal; None se o texto não for desse tipo."""
    t = " ".join(texto.split())
    ref = referencia(t)
    if not ref:
        return None
    ref, _ = ref
    nome = MESES[int(ref[5:]) - 1]
    d = {"ref": ref, "mes": f"{nome}/{ref[:4]}"}
    # total do mês: número grande na mesma frase do nome do mês, fora das frases de acumulado
    for frase in re.split(r"(?<=[.!?])\s", t):
        if re.search(r"acumul|mesmo período|janeiro a|entre janeiro|primeiros", frase, re.I):
            continue
        for m in re.finditer(NUM + r"\s(?:de\s)?(?:unidades|veículos)", frase):
            v = _n(m.group(1))
            if v < 500_000:
                continue
            antes, depois = frase[:m.start()], frase[m.end():m.end() + 60]
            if re.search(r"\bcontra\b", antes[-25:], re.I) or re.search(r"\(\s*$", antes):
                continue
            if nome in (antes + depois).lower() or "total" not in d and re.search(r"comercializad|negociad|trocaram|registrou|Ao todo", frase, re.I):
                d.setdefault("total", v)
        m = re.search(r"contra\s" + NUM + r"\s(?:registrad[ao]s\s)?(?:em\s)?(" + "|".join(MESES) + r")", frase, re.I)
        if m and m.group(2).lower() != nome:
            d.setdefault("total_ant", _n(m.group(1)))
        m = re.search(r"superando os\s" + NUM + r"[^.]*?em\s(" + "|".join(MESES) + r")", frase, re.I)
        if m and m.group(2).lower() != nome:
            d.setdefault("total_ant", _n(m.group(1)))
        m = re.search(r"\(\s*" + NUM + r"\s*\)", frase)
        if m and "total_ant" not in d and re.search(r"em relação|recuo|sobre", frase, re.I):
            d["total_ant"] = _n(m.group(1))
    m = re.search(r"Total de unidades \(Nominal\):\s" + NUM, t)
    if m:
        d["total"] = _n(m.group(1))
    m = re.search(r"(?:acumul\w*|janeiro (?:e|a) \w+|primeiros \w+ meses)[^.]*?" + NUM + r"\s(?:de\s)?(?:unidades|veículos)", t, re.I)
    if m:
        d["acum"] = _n(m.group(1))
    m = re.search(r"contra\s" + NUM + r"\sno mesmo período", t, re.I)
    if m:
        d["acum_aa"] = _n(m.group(1))
    if d.get("acum") and d.get("acum_aa"):
        d["acum_var"] = round((d["acum"] / d["acum_aa"] - 1) * 100, 2)
    else:
        m = re.search(r"acumul.{0,250}?" + PCT, t, re.I)
        if m:
            d["acum_var"] = _p(m.group(1))
    if d.get("total") and d.get("total_ant"):
        d["mm"] = round((d["total"] / d["total_ant"] - 1) * 100, 2)
    m2 = re.search(r"(?:Comparativo|Quando confrontado)[^.]*?" + PCT, t, re.I)
    if m2:
        d["aa"] = _p(m2.group(1))
    seg = {}
    for m in re.finditer(r"(Automóveis|Autos|Comerciais Leves|Motos|Comerciais Pesados):\s" + NUM + r"\sunidades\s\(\s?" + PCT, t):
        seg[SEGMENTOS[m.group(1).lower()]] = {"unidades": _n(m.group(2)), "mm": _p(m.group(3))}
    if seg:
        d["segmentos"] = seg
    m = re.search(r"Seminovos\s\(0 a 3 anos\)[^.]*?" + PCT + r"[^.]*?" + NUM + r"\sunidades", t, re.I)
    if m:
        aa = re.search(r"em relação a \w+ de 20\d\d|vs\.\s?\w{3}/\d\d", t[m.start():m.end()])
        d["seminovos"] = {"aa" if aa else "mm": _p(m.group(1)), "unidades": _n(m.group(2))}
    m = re.search(r"(?:acumulado desse grupo|seminovos \(0 a 3 anos de uso\))[^.]*?" + PCT, t, re.I)
    if m:
        d.setdefault("seminovos", {})["acum_var"] = _p(m.group(1))
    lideres = {}
    for cat, pad in (("Automóveis", r"Automóveis:\s(?:O\s|A\s)?([^,.;]+?)\s(?:manteve|liderou|garantiu|segue|assumiu)[^.]*?" + NUM),
                     ("Comerciais leves", r"Comerciais Leves:\s(?:O\s|A\s)?(?:picape\s)?([^,.;]+?)\s(?:manteve|liderou|garantiu|segue|assumiu)[^.]*?" + NUM),
                     ("Motos", r"Motos:\s(?:O\s|A\s)?([^,.;]+?)\s(?:manteve|liderou|garantiu|segue|assumiu)[^.]*?" + NUM),
                     ("Comerciais pesados", r"Comerciais Pesados:\s(?:O\s|A\s)?(?:caminhão\s)?([^,.;]+?)\s(?:manteve|liderou|garantiu|segue|assumiu)[^.]*?" + NUM)):
        m = re.search(pad, t)
        if m:
            lideres[cat] = {"modelo": m.group(1).strip(), "unidades": _n(m.group(2))}
    if not lideres:  # formato "Autos VW Gol (67.461 unidades)" ou "AUTOS VW - GOL 70.874"
        for cat, rot in (("Automóveis", r"Autos"), ("Comerciais leves", r"Comerciais Leves"), ("Motos", r"Motos"), ("Comerciais pesados", r"Comerciais Pesados")):
            m = re.search(r"\b" + rot + r"\s([A-Z][\w\.]*(?:\s-)?\s[\w\-]+)\s\(?" + NUM, t, re.I)
            if m:
                lideres[cat] = {"modelo": m.group(1).replace(" - ", " ").strip(), "unidades": _n(m.group(2))}
    if lideres:
        d["lideres"] = lideres
    # segmentos sem variação mensal no texto ("Automóveis: 965.441 unidades em novembro (+3,4% vs. nov/25)";
    # "Automóveis liderou ... com 997.008 unidades, seguida por Motos (349.347)"): só unidades; a m/m sai do histórico
    for m in re.finditer(r"(Automóveis|Autos|Comerciais Leves|Motos|Comerciais Pesados):\s" + NUM + r"\sunidades\sem\s\w+", t):
        seg.setdefault(SEGMENTOS[m.group(1).lower()], {"unidades": _n(m.group(2))})
    m = re.search(r"categoria de (Automóveis|Motos|Comerciais Leves|Comerciais Pesados) liderou[^.]*?" + NUM + r"\sunidades(.{0,140})", t)
    if m:
        seg.setdefault(SEGMENTOS[m.group(1).lower()], {"unidades": _n(m.group(2))})
        for m2 in re.finditer(r"(Automóveis|Motos|Comerciais Leves|Comerciais Pesados)\s\(\s?" + NUM + r"\s?\)", m.group(3)):
            seg.setdefault(SEGMENTOS[m2.group(1).lower()], {"unidades": _n(m2.group(2))})
    if seg:
        d["segmentos"] = seg
    if "unidades" not in d.get("seminovos", {}):
        m = re.search(r"Seminovos\s\(0 a 3 anos\)[^.]*?" + NUM + r"\sunidades", t, re.I)
        if m:
            sm = d.setdefault("seminovos", {})
            sm["unidades"] = _n(m.group(1))
            if re.search(r"em relação a \w+ de 20\d\d|vs\.\s?\w{3}/\d\d", t[m.start():m.end()]):
                sm.pop("mm", None)  # a % do texto é contra o mesmo mês do ano anterior; a m/m sai do histórico
    m = re.search(r"Velhinhos[^.]*?(?:\(\s?|totalizando\s)" + NUM + r"\s(?:unidades|transfer)", t, re.I)
    if m:
        d["velhinhos"] = {"unidades": _n(m.group(1))}
    mods = modelos(t)
    if mods:
        d["modelos"] = mods
    elif lideres:
        d["modelos"] = {k: [{"modelo": nome_modelo(v["modelo"]), "unidades": v["unidades"]}] for k, v in lideres.items()}
    return d if d.get("total") or d.get("acum") else None


CATS = [(r"AUTOS?|AUTOMÓVEIS", "Automóveis"), (r"COMERCIAIS LEVES", "Comerciais leves"),
        (r"MOTOS|MOTOCICLETAS", "Motos"), (r"COMERCIAIS PESADOS", "Comerciais pesados")]


def nome_modelo(s):
    """Nome canônico de um modelo, para casar o mesmo carro entre releases com grafias diferentes."""
    s = re.sub(r"\(.*?\)|unidades|•", " ", s, flags=re.I).upper().replace("–", "-")
    s = re.sub(r"MERCEDES[\s-]*BENZ|M\.\s?BENZ|MB\b", "M.BENZ", s)
    s = re.sub(r"\bCHEVROLET\b", "GM", s)
    s = re.sub(r"\s+-\s+|\s+-|-\s+", " ", s)
    s = re.sub(r"\b([A-Z]{2,3})\s(\d{3})\b", r"\1\2", s)  # CG 150 → CG150, NXR 150 → NXR150
    return " ".join(s.replace(":", " ").split())


def modelos(t):
    """Os 3 modelos mais negociados de cada categoria, na lista do fim do release (vários formatos)."""
    i = max((t.find(k) for k in ("modelos mais", "Modelos Mais", "modelos preferidos", "Ranking dos Modelos", "mais vendidos por categoria", "mais comercializados")), default=-1)
    if i < 0:
        return {}
    fim = t.find("Na Imprensa", i)
    sec = t[i:fim if fim > 0 else None]
    pad = r"\b(" + "|".join(c for c, _ in CATS) + r")\b"
    partes = re.split(pad, sec, flags=re.I)
    out = {}
    for k in range(1, len(partes) - 1, 2):
        cat = next(n for c, n in CATS if re.fullmatch(c, partes[k], re.I))
        corpo = re.sub(r"\(\s?\d+,\d+%[^)]*\)", " ", partes[k + 1])  # tira "(6,17% de participação)"
        corpo = re.sub(r"\bunidades\b|•", " ", corpo)
        lst = []
        for m in re.finditer(r"([A-Za-z][\w.\- ]*?)\s*[:(]?\s*(\d{1,3}(?:\.\d{3})+)", corpo):
            nome = m.group(1).strip()
            if not nome[:1].isupper():  # frase ("... somando 66.789 unidades"), não lista
                continue
            ps = nome.split(" - ")
            if len(ps) > 2:  # "FORD - CARGO M. BENZ - ATEGO 1.557": o primeiro veio sem número
                nome = ps[-2].split(" ", 1)[-1] + " - " + ps[-1]
            nome = nome_modelo(nome)
            if nome and len(nome) <= 30:
                lst.append({"modelo": nome, "unidades": _n(m.group(2))})
        if lst and cat not in out:
            out[cat] = lst[:5]
    return out


def variacoes(meses):
    """Variação mês a mês por segmento, seminovos e modelo (mesmo nome canônico na mesma categoria)."""
    for i, d in enumerate(meses[:-1]):
        a = meses[i + 1]
        if a["ref"] != (f"{int(d['ref'][:4]) - 1}-12" if d["ref"][5:] == "01" else f"{d['ref'][:4]}-{int(d['ref'][5:]) - 1:02d}"):
            continue
        for k, v in (d.get("segmentos") or {}).items():
            u0 = (a.get("segmentos") or {}).get(k, {}).get("unidades")
            if u0 and v.get("unidades") and v.get("mm") is None:
                v["mm"] = round((v["unidades"] / u0 - 1) * 100, 2)
        for k in ("seminovos", "velhinhos"):
            v, u0 = d.get(k) or {}, (a.get(k) or {}).get("unidades")
            if u0 and v.get("unidades") and v.get("mm") is None:
                v["mm"] = round((v["unidades"] / u0 - 1) * 100, 2)
        for cat, lst in (d.get("modelos") or {}).items():
            ant = {x["modelo"]: x["unidades"] for x in (a.get("modelos") or {}).get(cat, [])}
            for x in lst:
                if ant.get(x["modelo"]):
                    x["ant"] = ant[x["modelo"]]
                    x["mm"] = round((x["unidades"] / ant[x["modelo"]] - 1) * 100, 2)


def coletar(s):
    urls = []
    for pag in (LISTA, LISTA + "?start=10", LISTA + "?start=20", LISTA + "?page=2", LISTA + "/page/2"):
        try:
            r = s.get(pag, timeout=40)
        except requests.RequestException as e:
            print(f"[AVISO] {pag}: {e}")
            continue
        if r.status_code != 200:
            continue
        for a in BeautifulSoup(r.text, "html.parser").find_all("a", href=True):
            h = requests.compat.urljoin(pag, a["href"])
            if "/news/" in h and "categoria" not in h and re.search(r"usad|semin|mercado|vend", h, re.I) and h not in urls:
                urls.append(h)
    meses = []
    for h in urls:
        try:
            r = s.get(h, timeout=40)
            texto = BeautifulSoup(r.text, "html.parser").get_text(" ")
        except requests.RequestException as e:
            print(f"[AVISO] {h}: {e}")
            continue
        d = parse(texto)
        if d:
            d["fonte"] = h
            meses.append(d)
            print(f"[INFO] {d['mes']}: total {d.get('total')}, acumulado {d.get('acum')} · {h}")
    return meses


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--arquivo", help="texto de um press release salvo (teste do leitor)")
    args = ap.parse_args()
    if args.arquivo:
        print(json.dumps(parse(Path(args.arquivo).read_text(encoding="utf-8")), ensure_ascii=False, indent=1))
        return 0
    s = requests.Session()
    s.headers.update(BROWSER_HEADERS)
    novos = coletar(s)
    hist = {}
    if OUT.exists():
        hist = {m["ref"]: m for m in json.loads(OUT.read_text(encoding="utf-8")).get("meses", [])}
    for d in novos:
        hist[d["ref"]] = {**hist.get(d["ref"], {}), **d}
    # o total do mês anterior citado no release completa meses sem release lido
    for d in list(hist.values()):
        if d.get("total_ant"):
            a, m = int(d["ref"][:4]), int(d["ref"][5:])
            a, m = (a - 1, 12) if m == 1 else (a, m - 1)
            ref = f"{a}-{m:02d}"
            hist.setdefault(ref, {"ref": ref, "mes": f"{MESES[m - 1]}/{a}", "parcial": True}).setdefault("total", d["total_ant"])
    meses = sorted(hist.values(), key=lambda x: x["ref"], reverse=True)
    for i, d in enumerate(meses[:-1]):
        if d.get("total") and meses[i + 1].get("total") and "mm" not in d:
            d["mm"] = round((d["total"] / meses[i + 1]["total"] - 1) * 100, 2)
    variacoes(meses)
    if not meses:
        print("[ERRO] Nenhum resultado mensal lido da FENAUTO.", file=sys.stderr)
        return 1
    OUT.write_text(json.dumps({"updatedAt": datetime.now(BRT).isoformat(timespec="seconds"), "fonte": "FENAUTO (press releases)",
                               "meses": meses}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[INFO] {len(meses)} meses em {OUT.name}; último {meses[0]['mes']}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
