"""Sonda temporária: roda frasle_randon.py em modo diagnóstico e mostra o resumo do JSON."""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
subprocess.run([sys.executable, str(ROOT / "frasle_randon.py"), "--diag"], check=False)
d = json.loads((ROOT / "alerts" / "frasle_randon.json").read_text(encoding="utf-8"))
for t, v in (d.get("receita") or {}).items():
    print("RECEITA", t, json.dumps(v.get("meses"))[:1500])
for k, v in ((d.get("abcr") or {}).get("series") or {}).items():
    print("ABCR", k, v[:2], v[-3:])
c = d.get("comex") or {}
print("COMEX", c.get("ultimo"), json.dumps(c.get("meses", [])[-3:])[:1200])
print("ACT", json.dumps(d.get("reboques_eua"))[:1500])
