"""Sonda temporária: texto de todos os press releases mensais da FENAUTO (para o leitor de modelos)."""
import re
import sys
from pathlib import Path

import requests
from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from monitor import BROWSER_HEADERS  # noqa: E402

s = requests.Session()
s.headers.update(BROWSER_HEADERS)
LISTA = "https://www.fenauto.org.br/news/categoria/press-releases"
urls = []
for pag in (LISTA, LISTA + "?start=10", LISTA + "?start=20", LISTA + "?page=2", LISTA + "/page/2", LISTA + "?page=3"):
    try:
        r = s.get(pag, timeout=40)
    except Exception as e:
        print("ERR", pag, e)
        continue
    print("PAG", pag, r.status_code)
    for a in BeautifulSoup(r.text, "html.parser").find_all("a", href=True):
        h = requests.compat.urljoin(pag, a["href"])
        if "/news/" in h and "categoria" not in h and re.search(r"usad|semin|mercado|vend", h, re.I) and h not in urls:
            urls.append(h)
for u in urls:
    try:
        r = s.get(u, timeout=40)
    except Exception as e:
        print("ERR", u, e)
        continue
    soup = BeautifulSoup(r.text, "html.parser")
    main = soup.find("article") or soup.find("main") or soup.body
    txt = " ".join(main.get_text(" ").split()) if main else ""
    print("URL", u)
    print("TEXT", txt[:12000])
