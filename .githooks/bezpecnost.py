"""Statická analýza kódu (SAST) a kontrola závislostí proti CVE (stejná kopie v každém repu s bránou; jen stdlib,
Python >= 3.11). Plán: System/Plans/plan-staticka-analyza-cve.md, dokumentace System/Docs/bezpecnost-kontrola.md.

Nástroje: ruff s pravidly `S` (Python), PSScriptAnalyzer (Windows PowerShell 5.1), osv-scanner (CVE online, jen
názvy a verze balíčků; databáze CVE se nestahuje). Výstup nikdy neobsahuje text zdrojového řádku, jen
`soubor:řádek`, nástroj, pravidlo a hlášku nástroje; otisk řádku je SHA-256.

Návratové kódy: 0 bez nových nálezů SAST (varování povolena), 1 nové nálezy SAST, 2 chyba nebo chybějící nástroj.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

# Složky, do kterých se nesestupuje (pravidlo Náhrady textu v AGENTS.md, cizí a generovaný kód, archiv).
VYNECHAT = (".nahrady/", "node_modules/", ".venv/", "Library/", "Archive/", ".git/", "__pycache__/")
_VYNECHAT_JMENA = frozenset(v.rstrip("/") for v in VYNECHAT)
VLASTNI = ".githooks/bezpecnost.py"
RUFF_DAVKA = 100  # souborů na jedno volání ruff

# S101 assert (testy); S603/S607 hlásí každé volání procesu se seznamem argumentů – bezpečný vzor skriptů vaultu,
# 487 z 587 nálezů auditu; nebezpečné varianty hlídají S602, S605, S606 (uživatel 2026-12-03, plán Rozhodnutí 11)
RUFF_ARGS = ["check", "--isolated", "--select", "S", "--ignore", "S101,S603,S607", "--ignore-noqa",
             "--output-format", "json"]
PS_PRAVIDLA = (
    "PSAvoidUsingInvokeExpression",
    "PSAvoidUsingPlainTextForPassword",
    "PSAvoidUsingConvertToSecureStringWithPlainText",
    "PSAvoidUsingUsernameAndPasswordParams",
    "PSUsePSCredentialType",
    "PSAvoidUsingWMICmdlet",
)

# Obal PSScriptAnalyzeru: cesty čte ze souboru UTF-8 s BOM (žádné skládání -Command), výstup JSON s počtem
# zpracovaných souborů, aby tichá chyba nevypadala jako „bez nálezů“.
PS_OBAL = """param([Parameter(Mandatory = $true)][string]$Seznam)
$ErrorActionPreference = 'Stop'
try {
    [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
    Import-Module PSScriptAnalyzer
    $pravidla = @(%PRAVIDLA%)
    $cesty = @(Get-Content -LiteralPath $Seznam -Encoding UTF8 | Where-Object { $_ })
    $nalezy = New-Object System.Collections.ArrayList
    $n = 0
    foreach ($c in $cesty) {
        $vysledky = Invoke-ScriptAnalyzer -Path $c -IncludeRule $pravidla -IncludeSuppressed
        $n++
        foreach ($d in $vysledky) {
            [void]$nalezy.Add([pscustomobject]@{ pravidlo = [string]$d.RuleName; cesta = [string]$d.ScriptPath;
                                                 radek = [int]$d.Line; zprava = [string]$d.Message })
        }
    }
    ConvertTo-Json -InputObject @{ zpracovano = $n; nalezy = @($nalezy) } -Depth 4 -Compress
    exit 0
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
"""


class NastrojChybi(Exception):
    """Nástroj SAST není nainstalovaný (rc 2)."""


class NastrojSelhal(Exception):
    """Nástroj SAST selhal nebo jeho výsledek nejde ověřit (rc 2)."""


@dataclass(frozen=True)
class Nalez:
    nastroj: str
    pravidlo: str
    soubor: str  # relativně k rootu, lomítka /
    radek: int
    zprava: str
    otisk: str


# --- procházení disku --------------------------------------------------------------------------------------------

def _vynechano(rel: str) -> bool:
    return any(cast in _VYNECHAT_JMENA for cast in Path(rel).parts)


def submoduly(root: Path) -> frozenset[str]:
    """Cesty submodulů z `<root>/.gitmodules` (relativně, lomítka /); mají vlastní bránu, repo je nekontroluje."""
    gm = Path(root) / ".gitmodules"
    if not gm.is_file():
        return frozenset()
    out = set()
    for radek in gm.read_text(encoding="utf-8", errors="replace").splitlines():
        klic, _, hodnota = radek.strip().partition("=")
        if klic.strip() == "path" and hodnota.strip():
            out.add(hodnota.strip().strip("/"))
    return frozenset(out)


def projdi(root: Path) -> Iterator[Path]:
    """Všechny soubory pod `root`; složky z VYNECHAT a submoduly odebere z `dirnames` před sestupem (nikdy je
    neotevře)."""
    root = Path(root)
    subm = submoduly(root)
    for slozka, dirnames, filenames in os.walk(root):
        rel = Path(slozka).relative_to(root).as_posix()
        dirnames[:] = sorted(d for d in dirnames if d not in _VYNECHAT_JMENA
                             and (f"{rel}/{d}" if rel != "." else d) not in subm)
        for f in sorted(filenames):
            yield Path(slozka) / f


def soubory_kodu(root: Path, cesty: list[str] | None) -> tuple[list[Path], list[Path]]:
    """Soubory .py a .ps1: celé repo přes `projdi`, nebo jen zadané relativní `cesty` (bez VYNECHAT, existující)."""
    if cesty is None:
        kandidati = list(projdi(root))
    else:
        kandidati = [root / c for c in cesty if not _vynechano(c) and (root / c).is_file()]
    # skener nekontroluje sám sebe: jeho volání nástrojů (git, ruff, osv-scanner) jsou záměrná a kopie v submodulech
    # by jinak potřebovaly vlastní položky baseline; kdo skript změní, obejde bránu i bez toho (běží z pushe)
    kandidati = [p for p in kandidati if _rel(root, p) != VLASTNI]
    py = [p for p in kandidati if p.suffix.lower() == ".py"]
    ps1 = [p for p in kandidati if p.suffix.lower() == ".ps1"]
    return py, ps1


def _rel(root: Path, cesta: str | Path) -> str:
    p = Path(cesta)
    try:
        return p.resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return p.as_posix()


# --- otisky a baseline -------------------------------------------------------------------------------------------

def text_radku(soubor: Path, radek: int) -> str:
    """Text řádku `radek` (od 1) bez konce řádku; utf-8-sig, jinak cp1250; mimo rozsah prázdný."""
    data = Path(soubor).read_bytes()
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1250", errors="replace")
    radky = text.splitlines()
    return radky[radek - 1] if 1 <= radek <= len(radky) else ""


def otisk(nastroj: str, pravidlo: str, soubor: str, radek_text: str) -> str:
    return hashlib.sha256(f"{nastroj}|{pravidlo}|{soubor}|{''.join(radek_text.split())}".encode()).hexdigest()


def _nalez(root: Path, nastroj: str, pravidlo: str, cesta: str | Path, radek: int, zprava: str) -> Nalez:
    rel = _rel(root, cesta)
    try:
        text = text_radku(Path(root) / rel, radek)
    except OSError:
        text = ""
    return Nalez(nastroj, pravidlo, rel, radek, zprava, otisk(nastroj, pravidlo, rel, text))


def nacti_baseline(cesta: Path) -> dict[str, int]:
    """Otisk → přijatý počet výskytů; chybějící soubor = prázdná baseline."""
    if not Path(cesta).is_file():
        return {}
    data = json.loads(Path(cesta).read_text(encoding="utf-8"))
    return {k: int(v["pocet"]) for k, v in data.get("polozky", {}).items()}


def nove(nalezy: list[Nalez], baseline: dict[str, int]) -> list[Nalez]:
    """Nálezy nad rámec baseline; každý otisk smí mít nejvýš tolik výskytů, kolik baseline přijala."""
    zbyva = dict(baseline)
    out = []
    for n in sorted(nalezy, key=lambda x: (x.soubor, x.radek, x.pravidlo)):
        if zbyva.get(n.otisk, 0) > 0:
            zbyva[n.otisk] -= 1
        else:
            out.append(n)
    return out


def format_nalez(n: Nalez) -> str:
    return f"{n.soubor}:{n.radek} [{n.nastroj} {n.pravidlo}] {n.zprava} (otisk {n.otisk[:16]})"


# --- SAST ----------------------------------------------------------------------------------------------------------

def sast_python(root: Path, soubory: list[Path], run=subprocess.run) -> list[Nalez]:
    """ruff `S` bez potlačení v kódu; chyba nástroje, nečitelný výstup nebo neparsovatelný soubor = NastrojSelhal."""
    out = []
    # po dávkách: příkazový řádek Windows má limit 32 767 znaků (Games má ~300 souborů v dlouhé cestě worktree)
    for i in range(0, len(soubory), RUFF_DAVKA):
        out += _ruff_davka(root, soubory[i:i + RUFF_DAVKA], run)
    return out


def _ruff_davka(root: Path, soubory: list[Path], run) -> list[Nalez]:
    # absolutní cesty: relativní root + cwd=root by cestu zdvojil
    try:
        proc = run([sys.executable, "-m", "ruff", *RUFF_ARGS, *[str(Path(p).resolve()) for p in soubory]],
                   capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=str(Path(root).resolve()))
    except OSError as e:
        raise NastrojSelhal(f"ruff nejde spustit: {e}") from None
    if "No module named ruff" in (proc.stderr or ""):
        raise NastrojChybi("ruff")
    if proc.returncode not in (0, 1):
        raise NastrojSelhal(f"ruff rc {proc.returncode}: {(proc.stderr or '').strip()[:300]}")
    if "Failed to lint" in (proc.stderr or ""):
        vadne = [r for r in (proc.stderr or "").splitlines() if "Failed to lint" in r]
        raise NastrojSelhal(f"ruff: {len(vadne)} souborů nejde zpracovat, první: {vadne[0].strip()[:300]}")
    try:
        data = json.loads(proc.stdout or "")
    except json.JSONDecodeError as e:
        raise NastrojSelhal(f"ruff: nečitelný JSON ({e})") from None
    out = []
    for d in data:
        kod = d.get("code")
        if not kod or kod == "invalid-syntax":
            raise NastrojSelhal(f"ruff: soubor nejde parsovat: {_rel(root, d.get('filename', '?'))}")
        out.append(_nalez(root, "ruff", kod, d["filename"], int(d["location"]["row"]), d.get("message", "")))
    return out


def sast_powershell(root: Path, soubory: list[Path], run=subprocess.run) -> list[Nalez] | None:
    """PSScriptAnalyzer (jen Windows; jinde None); výstup musí potvrdit počet zpracovaných souborů."""
    if os.name != "nt":
        return None
    if not soubory:
        return []
    with tempfile.TemporaryDirectory(prefix="bezpecnost-") as tmp:
        obal = Path(tmp) / "obal.ps1"
        pravidla = ", ".join(f"'{p}'" for p in PS_PRAVIDLA)
        obal.write_bytes(b"\xef\xbb\xbf" + PS_OBAL.replace("%PRAVIDLA%", pravidla).encode("utf-8"))
        seznam = Path(tmp) / "seznam.txt"
        seznam.write_bytes(b"\xef\xbb\xbf" + "\n".join(str(p) for p in soubory).encode("utf-8"))
        try:
            proc = run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-File", str(obal), "-Seznam", str(seznam)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
        except FileNotFoundError:
            raise NastrojChybi("powershell") from None
    if proc.returncode != 0:
        chyba = (proc.stderr or "").strip()
        if "PSScriptAnalyzer" in chyba and ("not loaded" in chyba or "was not found" in chyba):
            raise NastrojChybi("PSScriptAnalyzer")
        raise NastrojSelhal(f"PSScriptAnalyzer rc {proc.returncode}: {chyba[:300]}")
    try:
        data = json.loads(proc.stdout or "")
        zpracovano, polozky = int(data["zpracovano"]), list(data["nalezy"] or [])
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as e:
        raise NastrojSelhal(f"PSScriptAnalyzer: nečitelný výstup ({e})") from None
    if zpracovano != len(soubory):
        raise NastrojSelhal(f"PSScriptAnalyzer: zpracováno {zpracovano} z {len(soubory)} souborů")
    return [_nalez(root, "psscriptanalyzer", d["pravidlo"], d["cesta"], int(d["radek"]), d.get("zprava", ""))
            for d in polozky]


# --- CVE online (osv-scanner) --------------------------------------------------------------------------------------

OSV_TIMEOUT_S = 120
MANIFESTY = ("pyproject.toml", "package-lock.json")  # + requirements*.txt


@dataclass(frozen=True)
class Cve:
    id: str          # CVE-…, jinak první id skupiny (GHSA-…, PYSEC-…)
    balicek: str
    verze: str
    opraveno: str    # první opravená verze, nebo ""
    zdroj: str       # cesta manifestu relativně k rootu, nebo „pip freeze“
    zavaznost: str = ""  # max_severity skupiny (CVSS), nebo ""


@dataclass
class CveVysledek:
    stav: Literal["ok", "nalezy", "neovereno"]
    cve: list[Cve]
    duvod: str = ""


def najdi_osv() -> Path | None:
    """osv-scanner: proměnná OSV_SCANNER → PATH → %LOCALAPPDATA%/Programs/osv-scanner/osv-scanner.exe."""
    kandidati = [os.environ.get("OSV_SCANNER", ""), shutil.which("osv-scanner") or ""]
    lad = os.environ.get("LOCALAPPDATA")
    if lad:
        kandidati.append(str(Path(lad) / "Programs" / "osv-scanner" / "osv-scanner.exe"))
    for k in kandidati:
        if k and Path(k).is_file():
            return Path(k)
    return None


def manifesty(root: Path) -> list[Path]:
    return [p for p in projdi(root)
            if p.name in MANIFESTY or (p.name.startswith("requirements") and p.suffix == ".txt")]


def _opraveno(vuln: dict, balicek: str) -> str:
    for a in vuln.get("affected") or []:
        if (a.get("package") or {}).get("name", "").lower() != balicek.lower():
            continue
        for r in a.get("ranges") or []:
            if r.get("type") != "ECOSYSTEM":
                continue
            for e in r.get("events") or []:
                if e.get("fixed"):
                    return str(e["fixed"])
    return ""


def _parsuj_osv(data: dict, root: Path, zdroj: str | None) -> list[Cve]:
    out = []
    for vysledek in data.get("results") or []:
        src = zdroj or _rel(root, (vysledek.get("source") or {}).get("path", "?"))
        for pkg in vysledek.get("packages") or []:
            balicek = (pkg.get("package") or {}).get("name", "?")
            verze = (pkg.get("package") or {}).get("version", "?")
            vulns = {v.get("id"): v for v in pkg.get("vulnerabilities") or []}
            skupiny = pkg.get("groups") or [{"ids": [i], "aliases": [i]} for i in vulns]
            for g in skupiny:
                ids = list(g.get("ids") or [])
                cve_id = next((a for a in g.get("aliases") or [] if str(a).startswith("CVE-")), ids[0] if ids else "?")
                opraveno = next((o for o in (_opraveno(vulns[i], balicek) for i in ids if i in vulns) if o), "")
                out.append(Cve(cve_id, balicek, verze, opraveno, src, str(g.get("max_severity") or "")))
    return out


def _spust_osv(soubory: list[Path], root: Path, run, zdroj: str | None = None) -> CveVysledek:
    osv = najdi_osv()
    if osv is None:
        return CveVysledek("neovereno", [], "osv-scanner chybí (OSV_SCANNER, PATH, %LOCALAPPDATA%/Programs/osv-scanner)")
    args = [str(osv), "scan", "source", "--format", "json"]
    for s in soubory:
        args += ["-L", str(s)]
    try:
        proc = run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=OSV_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return CveVysledek("neovereno", [], f"osv-scanner neodpověděl do {OSV_TIMEOUT_S} s")
    except OSError as e:
        return CveVysledek("neovereno", [], f"osv-scanner nejde spustit: {e}")
    if proc.returncode not in (0, 1):
        return CveVysledek("neovereno", [], f"osv-scanner rc {proc.returncode}: {(proc.stderr or '').strip()[-200:]}")
    try:
        data = json.loads(proc.stdout or "")
    except json.JSONDecodeError:
        return CveVysledek("neovereno", [], f"osv-scanner rc {proc.returncode}: nečitelný JSON")
    cve = _parsuj_osv(data, root, zdroj)
    return CveVysledek("nalezy" if cve else "ok", cve)


def cve_manifesty(root: Path, run=subprocess.run) -> CveVysledek:
    soubory = manifesty(root)
    if not soubory:
        return CveVysledek("ok", [])
    return _spust_osv(soubory, root, run)


def cve_prostredi(run=subprocess.run) -> CveVysledek:
    """Balíčky Pythonu, kterým běží skripty (`pip freeze`, jen řádky `název==verze`), přes dočasný manifest."""
    try:
        proc = run([sys.executable, "-m", "pip", "freeze"], capture_output=True, text=True, encoding="utf-8",
                   errors="replace", timeout=OSV_TIMEOUT_S)
    except (subprocess.TimeoutExpired, OSError) as e:
        return CveVysledek("neovereno", [], f"pip freeze: {e}")
    if proc.returncode != 0:
        return CveVysledek("neovereno", [], f"pip freeze rc {proc.returncode}")
    radky = [r.strip() for r in (proc.stdout or "").splitlines()
             if "==" in r and not r.startswith(("-", "#")) and " @ " not in r]
    if not radky:
        return CveVysledek("ok", [])
    with tempfile.TemporaryDirectory(prefix="bezpecnost-") as tmp:
        manifest = Path(tmp) / "requirements.txt"
        manifest.write_text("\n".join(radky) + "\n", encoding="utf-8")
        return _spust_osv([manifest], Path(tmp), run, zdroj="pip freeze")


# --- baseline: přijaté nálezy --------------------------------------------------------------------------------------

BASELINE = Path(".githooks") / "bezpecnost-baseline.json"
BASELINE_REF = "origin/main"


def _nacti_data(cesta: Path) -> dict:
    if not Path(cesta).is_file():
        return {"verze": 1, "polozky": {}}
    try:
        data = json.loads(Path(cesta).read_text(encoding="utf-8"))
        if not isinstance(data.get("polozky"), dict):
            raise TypeError("chybí `polozky`")
        return data
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError, AttributeError) as e:
        raise NastrojSelhal(f"baseline {BASELINE.as_posix()} nejde přečíst ({e})") from None


def _baseline_na_main(root: Path) -> dict:
    try:
        proc = subprocess.run(["git", "-C", str(root), "show", f"{BASELINE_REF}:{BASELINE.as_posix()}"],
                              check=False, capture_output=True, text=True, encoding="utf-8", errors="replace")
    except OSError as e:
        raise NastrojSelhal(f"git nejde spustit: {e}") from None
    if proc.returncode != 0:
        return {}
    try:
        return json.loads(proc.stdout).get("polozky", {})
    except json.JSONDecodeError:
        return {}


def ucinna_baseline(root: Path) -> tuple[dict[str, int], int]:
    """Baseline pracovního stromu porovnaná s `origin/main`: přidaná nebo navýšená položka platí jen s neprázdným
    `schvaleno`, které se liší od citace téže položky na main; jinak platí počet z main. Vrací (otisk → počet,
    počet položek bez schválení)."""
    ted = _nacti_data(Path(root) / BASELINE).get("polozky", {})
    main = _baseline_na_main(root)
    out, neschvaleno = {}, 0
    for o, e in ted.items():
        b = main.get(o)
        pocet, pocet_main = int(e.get("pocet", 0)), int(b.get("pocet", 0)) if b else 0
        schvaleno = str(e.get("schvaleno") or "").strip()
        if pocet <= pocet_main or (schvaleno and (b is None or schvaleno != str(b.get("schvaleno") or "").strip())):
            ucinny = pocet
        else:
            ucinny, neschvaleno = pocet_main, neschvaleno + 1
        if ucinny > 0:
            out[o] = ucinny
    return out, neschvaleno


# --- CLI -----------------------------------------------------------------------------------------------------------

def _git_vypis(root: Path, args: list[str]) -> list[str]:
    exclude = [f":(exclude,glob)**/{v.rstrip('/')}/**" for v in VYNECHAT]
    try:
        proc = subprocess.run(["git", "-C", str(root), "-c", "core.quotePath=false", *args, "--", ".", *exclude],
                              check=False, capture_output=True, text=True, encoding="utf-8", errors="replace")
    except OSError as e:
        raise NastrojSelhal(f"git nejde spustit: {e}") from None
    if proc.returncode != 0:
        raise NastrojSelhal(f"git {args[0]}: {(proc.stderr or '').strip()[:200]}")
    return [c for c in proc.stdout.split("\0") if c]


def zmenene(root: Path, od: str) -> list[str]:
    """Soubory změněné od `od` (bez smazaných) + nesledované; git cesty z VYNECHAT vůbec nevypíše."""
    zmeny = _git_vypis(root, ["diff", "-z", "--name-only", "--diff-filter=ACMR", od])
    nove_soubory = _git_vypis(root, ["ls-files", "-z", "--others", "--exclude-standard"])
    return sorted(set(zmeny) | set(nove_soubory))


def sast(root: Path, cesty: list[str] | None) -> tuple[list[Nalez], list[str]]:
    """SAST nad repem nebo cestami; vrací (nálezy, poznámky). Výjimky NastrojChybi/NastrojSelhal propouští."""
    py, ps1 = soubory_kodu(root, cesty)
    nalezy = sast_python(root, py)
    poznamky = []
    ps = sast_powershell(root, ps1)
    if ps is None:
        if ps1:
            poznamky.append(f"PSScriptAnalyzer: přeskočeno (není Windows), {len(ps1)} souborů .ps1")
    else:
        nalezy += ps
    return nalezy, poznamky


def _format_cve(c: Cve) -> str:
    oprava = f" → {c.opraveno}" if c.opraveno else ""
    zav = f", CVSS {c.zavaznost}" if c.zavaznost else ""
    return f"{c.id} {c.balicek} {c.verze}{oprava} ({c.zdroj}{zav})"


def _cmd_scan(root: Path, od: str | None, gate: bool) -> int:
    try:
        cesty = zmenene(root, od) if od else None
        nalezy, poznamky = sast(root, cesty)
        baseline, neschvaleno = ucinna_baseline(root)
    except NastrojChybi as e:
        print(f"CHYBA: chybí nástroj {e} (kontrola neproběhla)")
        return 2
    except NastrojSelhal as e:
        print(f"CHYBA: {e} (kontrola neproběhla)")
        return 2
    nove_nalezy = nove(nalezy, baseline)
    for p in poznamky:
        print(p)
    for n in nove_nalezy:
        print(format_nalez(n))
    if neschvaleno:
        print(f"baseline: {neschvaleno} položek bez schválení (přidané nebo navýšené proti {BASELINE_REF} "
              "bez nové citace v `schvaleno`) – nepočítají se")
    if cesty is None:  # zastaralost jde posoudit jen nad celým repem
        zastarale = len(_zastarale(nalezy, _nacti_data(Path(root) / BASELINE).get("polozky", {})))
        if zastarale:
            print(f"VAROVÁNÍ: baseline: {zastarale} položek už neodpovídá žádnému nálezu "
                  "(odeber `bezpecnost.py baseline --vycistit`)")
    rozsah = f"{len(cesty)} změněných souborů" if cesty is not None else "celé repo"
    print(f"SAST ({rozsah}): {len(nove_nalezy)} nových nálezů, {len(nalezy)} celkem")
    if gate:
        v = cve_manifesty(root)
        if v.stav == "neovereno":
            print(f"VAROVÁNÍ: CVE neověřeno: {v.duvod}")
        for c in v.cve:
            print(f"VAROVÁNÍ: {_format_cve(c)}")
    return 1 if nove_nalezy else 0


def _cmd_cve(root: Path, prostredi: bool) -> int:
    v = cve_prostredi() if prostredi else cve_manifesty(root)
    if v.stav == "neovereno":
        print(f"CVE neověřeno: {v.duvod}")
    for c in v.cve:
        print(_format_cve(c))
    print(f"CVE: {v.stav}, {len(v.cve)} zranitelností")
    return 0


def _cmd_baseline(root: Path, otisky: list[str], vse: bool, duvod: str, schvaleno: str) -> int:
    if not duvod.strip() or not schvaleno.strip() or not (vse or otisky):
        print("CHYBA: baseline --zapis potřebuje --duvod, --schvaleno (citace uživatele s časem) a --otisk nebo --vse")
        return 2
    try:
        nalezy, _ = sast(root, None)
    except (NastrojChybi, NastrojSelhal) as e:
        print(f"CHYBA: {e}")
        return 2
    pocty: dict[str, int] = {}
    for n in nalezy:
        pocty[n.otisk] = pocty.get(n.otisk, 0) + 1
    if vse:
        vybrane = sorted(pocty)
    else:
        vybrane = []
        for prefix in otisky:
            shoda = [o for o in pocty if o.startswith(prefix.lower())]
            if len(shoda) != 1:
                print(f"CHYBA: otisk {prefix}: {'nenalezen' if not shoda else 'nejednoznačný'} mezi současnými nálezy")
                return 2
            vybrane.append(shoda[0])
    cesta = Path(root) / BASELINE
    data = _nacti_data(cesta)
    datum = datetime.date.today().isoformat()
    for o in vybrane:
        data["polozky"][o] = {"pocet": pocty[o], "duvod": duvod.strip(), "schvaleno": schvaleno.strip(), "datum": datum}
    data["polozky"] = dict(sorted(data["polozky"].items()))
    cesta.parent.mkdir(parents=True, exist_ok=True)
    cesta.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(f"baseline: zapsáno {len(vybrane)} položek do {BASELINE.as_posix()}")
    return 0


def _pocty(nalezy: list[Nalez]) -> dict[str, int]:
    out: dict[str, int] = {}
    for n in nalezy:
        out[n.otisk] = out.get(n.otisk, 0) + 1
    return out


def _zastarale(nalezy: list[Nalez], polozky: dict) -> dict[str, int]:
    """Otisk → nový (nižší) počet u položek baseline, které převyšují současné výskyty nálezu."""
    pocty = _pocty(nalezy)
    return {o: pocty.get(o, 0) for o, e in polozky.items() if int(e.get("pocet", 0)) > pocty.get(o, 0)}


def _cmd_vycistit(root: Path) -> int:
    """Sníží počty v baseline na současné výskyty a odebere opravené položky (jen zpřísnění)."""
    try:
        nalezy, _ = sast(root, None)
    except (NastrojChybi, NastrojSelhal) as e:
        print(f"CHYBA: {e}")
        return 2
    cesta = Path(root) / BASELINE
    data = _nacti_data(cesta)
    zmeny = _zastarale(nalezy, data["polozky"])
    for o, pocet in zmeny.items():
        if pocet:
            data["polozky"][o]["pocet"] = pocet
        else:
            del data["polozky"][o]
    if zmeny:
        cesta.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(f"baseline: vyčištěno {len(zmeny)} položek, zbývá {len(data['polozky'])}")
    return 0


def _md(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _cmd_audit(vystup: Path, roots: list[Path]) -> int:
    datum = datetime.date.today().isoformat()
    souhrn, casti, rc = [], [], 0
    for root in roots:
        nazev = root.resolve().name
        try:
            nalezy, poznamky = sast(root, None)
        except (NastrojChybi, NastrojSelhal) as e:
            souhrn.append(f"| {nazev} | chyba | – | – |")
            casti.append(f"## {nazev}\n\nCHYBA: {_md(e)}\n")
            rc = 2
            continue
        baseline, _ = ucinna_baseline(root)
        v = cve_manifesty(root)
        cve_txt = f"neověřeno ({_md(v.duvod)})" if v.stav == "neovereno" else str(len(v.cve))
        souhrn.append(f"| {nazev} | {len(nalezy)} | {len(nove(nalezy, baseline))} | {cve_txt} |")
        radky = [f"## {nazev}", ""] + [f"- {_md(p)}" for p in poznamky]
        radky += ["", "### SAST", "", "| Soubor:řádek | Nástroj | Pravidlo | Hláška |", "|---|---|---|---|"]
        radky += [f"| {_md(n.soubor)}:{n.radek} | {n.nastroj} | {n.pravidlo} | {_md(n.zprava)} |"
                  for n in sorted(nalezy, key=lambda x: (x.soubor, x.radek))]
        radky += ["", "### CVE", "", "| Id | Balíček | Verze | Opraveno | CVSS | Zdroj |", "|---|---|---|---|---|---|"]
        radky += [f"| {c.id} | {_md(c.balicek)} | {_md(c.verze)} | {_md(c.opraveno)} | {c.zavaznost} | {_md(c.zdroj)} |"
                  for c in v.cve]
        casti.append("\n".join(radky) + "\n")
    text = (f"# Audit bezpečnosti {datum}\n\nVýstup `.githooks/bezpecnost.py audit` (plán "
            "System/Plans/plan-staticka-analyza-cve.md). Bez textu zdrojových řádků.\n\n## Souhrn\n\n"
            "| Repo | Nálezy SAST | Nové proti baseline | CVE |\n|---|---|---|---|\n" + "\n".join(souhrn) + "\n\n"
            + "\n".join(casti))
    Path(vystup).parent.mkdir(parents=True, exist_ok=True)
    Path(vystup).write_text(text, encoding="utf-8", newline="\n")
    print(f"audit: {vystup} ({len(roots)} rep)")
    return rc


def main(argv: list[str] | None = None) -> int:
    import argparse
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="prikaz", required=True)
    p = sub.add_parser("scan", help="SAST celého repa nebo změn od commitu, nové nálezy proti baseline")
    p.add_argument("--root", type=Path, default=Path.cwd())
    p.add_argument("--od", help="jen soubory změněné od tohoto commitu + nesledované")
    p = sub.add_parser("cve", help="CVE závislostí online (osv-scanner)")
    p.add_argument("--root", type=Path, default=Path.cwd())
    p.add_argument("--prostredi", action="store_true", help="balíčky Pythonu z `pip freeze` místo manifestů")
    sub.add_parser("gate", help="brána ci_gate.py: scan celého repa v cwd + CVE jako varování")
    p = sub.add_parser("baseline", help="zápis přijatých nálezů (jen se souhlasem uživatele)")
    p.add_argument("--root", type=Path, default=Path.cwd())
    akce = p.add_mutually_exclusive_group(required=True)
    akce.add_argument("--zapis", action="store_true", help="přidat nálezy (--duvod, --schvaleno, --otisk/--vse)")
    akce.add_argument("--vycistit", action="store_true",
                      help="odebrat položky, které už neodpovídají žádnému nálezu (zpřísnění, bez souhlasu)")
    p.add_argument("--otisk", action="append", default=[], help="otisk (nebo jeho začátek) nálezu ze `scan`")
    p.add_argument("--vse", action="store_true", help="všechny současné nálezy (jen úvodní audit)")
    p.add_argument("--duvod", default="")
    p.add_argument("--schvaleno", default="", help="doslovná citace souhlasu uživatele s časem")
    p = sub.add_parser("audit", help="Markdown report nálezů a CVE pro jedno nebo víc rep")
    p.add_argument("--vystup", type=Path, required=True)
    p.add_argument("--root", type=Path, action="append", required=True)
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    if a.prikaz == "scan":
        return _cmd_scan(a.root, a.od, gate=False)
    if a.prikaz == "gate":
        return _cmd_scan(Path.cwd(), None, gate=True)
    if a.prikaz == "cve":
        return _cmd_cve(a.root, a.prostredi)
    if a.prikaz == "baseline" and a.vycistit:
        if a.otisk or a.vse or a.duvod or a.schvaleno:
            print("CHYBA: --vycistit nebere --otisk, --vse, --duvod ani --schvaleno")
            return 2
        return _cmd_vycistit(a.root)
    if a.prikaz == "baseline":
        return _cmd_baseline(a.root, a.otisk, a.vse, a.duvod, a.schvaleno)
    return _cmd_audit(a.vystup, a.root)


if __name__ == "__main__":
    sys.exit(main())
