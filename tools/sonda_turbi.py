"""Sonda temporária: conteúdo dos press releases da FENAUTO (rankings por modelo, tabelas, imagens, PDFs)."""
import re
import sys
from pathlib import Path

import requests
from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from monitor import BROWSER_HEADERS  # noqa: E402

Path("sonda_out").mkdir(exist_ok=True)
s = requests.Session()
s.headers.update(BROWSER_HEADERS)
URLS = [
    "https://www.fenauto.org.br/news/mercado-de-veiculos-usados-registra-oscilacao-em-outubro",
    "https://www.fenauto.org.br/news/segmento-de-veiculos-usados-registra-pequena-retracao-em-setembro",
]
lista = "https://www.fenauto.org.br/news/categoria/press-releases"
try:
    r = s.get(lista, timeout=40)
    print("LISTA", r.status_code)
    for a in BeautifulSoup(r.text, "html.parser").find_all("a", href=True):
        h = requests.compat.urljoin(lista, a["href"])
        if "/news/" in h and "categoria" not in h:
            print("NEWS", h, "|", " ".join(a.get_text(" ").split())[:90])
except Exception as e:
    print("lista", e)
for i, u in enumerate(URLS):
    try:
        r = s.get(u, timeout=40)
    except Exception as e:
        print("ERR", u, e)
        continue
    print("=" * 30, u, r.status_code, len(r.text))
    soup = BeautifulSoup(r.text, "html.parser")
    Path(f"sonda_out/rel{i}.html").write_text(r.text, encoding="utf-8")
    for t in soup.find_all("table"):
        print("TABLE", " | ".join(" ".join(td.get_text(" ").split()) for td in t.find_all(["td", "th"]))[:3000])
    for img in soup.find_all("img"):
        src = img.get("src") or img.get("data-src") or ""
        if src and not re.search(r"logo|icon|sprite", src, re.I):
            print("IMG", requests.compat.urljoin(u, src), "|", img.get("alt", "")[:60])
    for a in soup.find_all("a", href=True):
        h = a["href"]
        if re.search(r"\.(pdf|xlsx?|csv)|drive\.google|ranking", h, re.I):
            print("FILE", requests.compat.urljoin(u, h), "|", " ".join(a.get_text(" ").split())[:60])
    main = soup.find("article") or soup.find("main") or soup.body
    txt = " ".join(main.get_text(" ").split()) if main else ""
    i0 = max(0, txt.lower().find("usados") - 300)
    print("TEXT", txt[i0:i0 + 9000])
