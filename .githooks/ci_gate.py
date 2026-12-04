"""CI brána a přehled testů (stejná kopie v každém repu s testy; jen stdlib, Python >= 3.11).

Podpříkazy:
  prepush   pre-push hook: čte řádky `local_ref local_sha remote_ref remote_sha` ze stdin; během kontrol píše
            na stderr průběh (obsidian-git ruší git po 120 s bez výstupu)
  run       spustí kontroly na pracovním stromu (--all: všechna repa vaultu)
  status    skládá System/Tests/stav.md (jen vault, jen na PC)

Konfigurace: .githooks/ci-tests.toml v každém repu. Pre-push na `main` ji čte z `main` na serveru (remote_sha),
má-li ji – push si kontroly ani sekci `[main_policy]` (výjimka commitů rutin nápadů, AGENTS.md Git) sám neoslabí;
jinak (jiná nebo nová větev, server bez konfigurace) z pushovaného commitu. Pravidlo s `content` navíc ověří obsah
nápadů (plán System/Plans/plan-git-guard.md, U6): nový nápad generátoru bez rozhodnutí a stavu dozoru, dozor nemění
`rozhodnuti` (ani `pr` po Sloučit); nečitelný frontmatter = BLOK.
"""
import argparse
import codecs
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path


@dataclass(frozen=True)
class Check:
    name: str
    command: list[str]
    paths: list[str] = field(default_factory=list)
    timeout_s: int = 900
    subset_of: str = ""  # kontrola, jejíž běh pokrývá i tuto (v témže refu se přeskočí)


def load_config(text: str) -> list[Check]:
    data = tomllib.loads(text)
    checks = [
        Check(
            name=item["name"],
            command=list(item["command"]),
            paths=list(item.get("paths", [])),
            timeout_s=int(item.get("timeout_s", 900)),
            subset_of=str(item.get("subset_of", "")),
        )
        for item in data.get("check", [])
    ]
    by_name = {c.name: c for c in checks}
    for c in checks:
        if not c.subset_of:
            continue
        target = by_name.get(c.subset_of)
        if target is None or target is c:
            raise ValueError(f"subset_of {c.subset_of!r} u {c.name!r}: neexistující cíl")
        if target.subset_of:
            raise ValueError(f"subset_of {c.subset_of!r} u {c.name!r}: cíl má sám subset_of (řetěz nebo cyklus)")
    return checks


def read_config_at(root, sha: str) -> list[Check] | None:
    """Config z commitu `sha`; None = commit soubor nemá (repo bez brány)."""
    proc = subprocess.run(
        ["git", "-C", str(root), "show", f"{sha}:.githooks/ci-tests.toml"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return None
    return load_config(proc.stdout)


@dataclass(frozen=True)
class MainRule:
    subject: str      # regulární výraz celého předmětu commitu
    pattern: str      # regulární výraz celé cesty, kterou commit smí změnit
    statuses: str     # povolené stavy z git diff-tree (A přidání, M změna)
    content: str = ""  # kontrola obsahu nápadu: "" žádná, "napad-novy" (generátor F1), "napad-zmena" (dozor F2)


CONTENT_RULES = ("", "napad-novy", "napad-zmena")


@dataclass(frozen=True)
class MainPolicy:
    guarded: str = ""                # předmět, který musí splnit některé pravidlo (rutiny)
    cloud_only_rules: bool = False   # v cloud session smí do main jen commity podle pravidel
    rules: tuple[MainRule, ...] = ()


# rozbitá konfigurace: syntaxe TOML (TOMLDecodeError je ValueError), chybějící nebo špatný klíč, neplatný regex
CONFIG_ERRORS = (ValueError, KeyError, TypeError, re.error)


def load_policy(text: str) -> MainPolicy | None:
    data = tomllib.loads(text).get("main_policy")
    if not data:
        return None
    rules = tuple(MainRule(r["subject"], r["pattern"], r.get("statuses", "AM"), r.get("content", ""))
                  for r in data.get("rule", []))
    policy = MainPolicy(data.get("guarded", ""), bool(data.get("cloud_only_rules", False)), rules)
    for expr in [policy.guarded, *(x for r in rules for x in (r.subject, r.pattern))]:
        re.compile(expr)  # neplatný regex = rozbitá konfigurace hned při čtení (CONFIG_ERRORS)
    for rule in rules:
        if rule.content not in CONTENT_RULES:
            raise ValueError(f"neznámá kontrola obsahu {rule.content!r} (povoleno: {CONTENT_RULES})")
    return policy


# --- obsah nápadů (U6): parser bez importu napady_filtr (ci_gate.py je i v submodulech bez nápadů) ---

_FM_KEY = re.compile(r"^([^\s:#][^:]*):(.*)$")  # jako napady_filtr._KLIC (shodu drží test_ci_gate.py)
_FM_MULTILINE = re.compile(r"^[|>](?:[+-]\d?|\d[+-]?)?$")


def _fm_scalar(raw: str) -> str:
    raw = raw.strip()
    return raw[1:-1] if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'" else raw


def _fm_value(raw: str):
    raw = raw.strip()
    if _FM_MULTILINE.match(raw):
        raise ValueError("víceřádkový skalár")
    if raw.startswith("[") and raw.endswith("]"):
        return [_fm_scalar(x) for x in raw[1:-1].split(",") if x.strip()]
    return _fm_scalar(raw)


def frontmatter_napadu(text: str) -> dict:
    """Frontmatter nápadu jako {klíč: hodnota}; přísně – chybějící frontmatter, duplicitní klíč, víceřádkový skalár
    nebo neznámý řádek = ValueError (brána pak commit zastaví). Odsazené `- x` = seznam předchozího klíče."""
    text = unicodedata.normalize("NFC", text)
    m = re.match(r"^---\r?\n(.*?)\r?\n---(?:\r?\n|$)", text, re.DOTALL)
    if not m:
        raise ValueError("chybí frontmatter")
    data: dict = {}
    last = None
    for line in m.group(1).splitlines():
        line = line.rstrip("\r")
        if not line.strip():
            continue
        if line[0].isspace() or (line.startswith("- ") and last is not None):  # seznam i bez odsazení (YAML)
            item = line.strip()
            if last is None or not item.startswith("-"):
                raise ValueError(f"odsazený řádek bez klíče: {item[:40]!r}")
            if not isinstance(data[last], list):
                if data[last] != "":
                    raise ValueError(f"seznam po hodnotě u {last}")
                data[last] = []
            data[last].append(_fm_scalar(item[1:]))
            continue
        km = _FM_KEY.match(line)
        if not km:
            raise ValueError(f"neznámý řádek: {line[:40]!r}")
        key = _fm_scalar(km.group(1))
        if key in data:
            raise ValueError(f"duplicitní klíč {key}")
        data[key] = _fm_value(km.group(2))
        last = key
    return data


def napad_obsah_chyby(text_pred: str | None, text_po: str | None, pravidlo: str) -> list[str]:
    """Chyby obsahu nápadu podle pravidla rutiny: napad-novy (generátor) / napad-zmena (dozor)."""
    try:
        po = frontmatter_napadu(text_po) if text_po is not None else None
        pred = frontmatter_napadu(text_pred) if pravidlo == "napad-zmena" and text_pred is not None else None
    except ValueError as e:
        return [f"nečitelný nápad ({e})"]
    if po is None or (pravidlo == "napad-zmena" and pred is None):
        return ["nečitelný nápad (soubor chybí)"]
    chyby = []
    if pravidlo == "napad-novy":
        if po.get("stav", "") not in ("navrh", "zahozeno"):
            chyby.append(f"nový nápad má stav {po.get('stav', '')!r} (smí navrh, zahozeno)")
        if po.get("kde", "") == "cyklus":
            chyby.append("nápad cyklu jen přes PR (kde: cyklus)")
        for key in ("rozhodnuti", "kontrola", "pr"):
            if po.get(key, "") != "":
                chyby.append(f"nový nápad má vyplněné {key}")
        if "aktualizovano" in po:
            chyby.append("nový nápad má klíč aktualizovano (zapisuje jen dozor)")
    elif pravidlo == "napad-zmena":
        if pred.get("rozhodnuti", "") != po.get("rozhodnuti", ""):
            chyby.append("dozor změnil rozhodnuti (píše jen uživatel)")
        if pred.get("rozhodnuti", "") == "sloučit" and pred.get("pr", "") != po.get("pr", ""):
            chyby.append("dozor změnil pr nápadu se Sloučit")
    return chyby


def file_at(root, rev: str, path: str) -> str | None:
    """Obsah souboru v revizi (`git show rev:path`); chybí-li, None."""
    proc = subprocess.run(["git", "-C", str(root), "show", f"{rev}:{path}"],
                          check=False, capture_output=True, text=True, encoding="utf-8", errors="replace")
    return proc.stdout if proc.returncode == 0 else None


def read_policy_at(root, sha: str) -> MainPolicy | None:
    """[main_policy] z ci-tests.toml commitu `sha` (u pushe na main: stav serveru, ne pushovaný commit)."""
    proc = subprocess.run(["git", "-C", str(root), "show", f"{sha}:.githooks/ci-tests.toml"],
                          check=False, capture_output=True, text=True, encoding="utf-8")
    return load_policy(proc.stdout) if proc.returncode == 0 else None


def commits_between(root, old: str, new: str) -> list[tuple[str, int, str]]:
    """(sha, počet rodičů, předmět) commitů old..new."""
    out = subprocess.run(["git", "-C", str(root), "log", "--format=%H%x1f%P%x1f%s", f"{old}..{new}"],
                         check=True, capture_output=True, text=True, encoding="utf-8").stdout
    rows = []
    for line in out.splitlines():
        sha, parents, subject = line.split("\x1f", 2)
        rows.append((sha, len(parents.split()), subject))
    return rows


def commit_changes(root, sha: str) -> list[tuple[str, str]]:
    """(stav, cesta) změn commitu; přejmenování jako D + A (--no-renames)."""
    out = subprocess.run(["git", "-C", str(root), "diff-tree", "--no-commit-id", "-r", "--no-renames",
                          "--name-status", "-z", "--root", sha],
                         check=True, capture_output=True, text=True, encoding="utf-8").stdout
    parts = [p for p in out.split("\0") if p]
    return [(parts[i][0], parts[i + 1]) for i in range(0, len(parts) - 1, 2)]


def policy_violations(policy: MainPolicy, commits, changes_of, cloud: bool, text_of=None) -> list[str]:
    """Čistá funkce: porušení [main_policy] u commitů (sha, rodiče, předmět); changes_of(sha) -> [(stav, cesta)];
    text_of(rev, cesta) -> obsah nebo None (kontrola obsahu u pravidla s `content`; bez text_of = BLOK)."""
    out = []
    for sha, parents, subject in commits:
        rule = next((r for r in policy.rules if re.fullmatch(r.subject, subject)), None)
        if rule is None:
            if policy.guarded and re.match(policy.guarded, subject):
                out.append(f"{sha[:7]} „{subject}“: předmět rutiny neodpovídá žádnému pravidlu")
            elif cloud and policy.cloud_only_rules:
                out.append(f"{sha[:7]} „{subject}“: z cloudu jde do main jen commit rutiny nápadů, jinak PR")
            continue
        if parents != 1:
            out.append(f"{sha[:7]} „{subject}“: commit rutiny nesmí být merge")
            continue
        for status, path in changes_of(sha):
            if status not in rule.statuses or not re.fullmatch(rule.pattern, path):
                out.append(f"{sha[:7]} „{subject}“: {status} {path} mimo povolené změny")
                continue
            if not rule.content:
                continue
            if text_of is None:
                out.append(f"{sha[:7]} „{subject}“: {path}: obsah nejde ověřit")
                continue
            pred = text_of(f"{sha}^", path) if rule.content == "napad-zmena" else None
            for chyba in napad_obsah_chyby(pred, text_of(sha, path), rule.content):
                out.append(f"{sha[:7]} „{subject}“: {path}: {chyba}")
    return out


@dataclass(frozen=True)
class Result:
    name: str
    passed: bool
    counts: tuple[int, int] | None
    first_error: str
    log: Path
    sha: str


def parse_counts(text: str) -> tuple[int, int] | None:
    """(passed, failed) z posledního souhrnného řádku pytestu; None, když žádný není."""
    lines = [line for line in text.splitlines() if re.search(r"\b(passed|failed)\b", line)]
    if not lines:
        return None
    last = lines[-1]
    passed = re.search(r"(\d+) passed", last)
    failed = re.search(r"(\d+) failed", last)
    return (int(passed.group(1)) if passed else 0, int(failed.group(1)) if failed else 0)


def first_error(text: str) -> str:
    lines = text.splitlines()
    for line in lines:
        if line.startswith(("FAILED ", "ERROR ")):
            return line
    return "\n".join(lines[-3:])


def pick_python(root, default: str) -> str:
    """Interpret z `.venv` v kořeni repa (není v gitu, proto ne v worktree); jinak `default`."""
    for rel in ("Scripts/python.exe", "bin/python"):
        candidate = Path(root) / ".venv" / rel
        if candidate.exists():
            return str(candidate)
    return default


# Testy běžící v worktree: git-crypt filtry jen jako čistý text (klíč se nečte ani nekopíruje).
CRYPT_OFF_ENV = {
    "GIT_CONFIG_COUNT": "3",
    "GIT_CONFIG_KEY_0": "filter.git-crypt.smudge", "GIT_CONFIG_VALUE_0": "cat",
    "GIT_CONFIG_KEY_1": "filter.git-crypt.clean", "GIT_CONFIG_VALUE_1": "cat",
    "GIT_CONFIG_KEY_2": "filter.git-crypt.required", "GIT_CONFIG_VALUE_2": "false",
}


_STROMY: set = set()  # (root, tmp) rozdělaných pracovních stromů run_at_commit: úklid při ukončení po zmizení rodiče
_AKTIVNI: set = set()  # procesy kontrol, které tento běh spustil (jen ty smí sledování rodiče ukončit)


def _kill_tree(proc: subprocess.Popen) -> None:
    """Zabije proces i jeho potomky (pytest může spustit další procesy)."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()


def _safe_name(name: str) -> str:
    """Název kontroly pro výpis na stderr: konfigurace pushované větve nesmí do terminálu vložit řídicí znaky."""
    return re.sub(r"[^A-Za-z0-9_-]", "", name)


class Progress:
    """Průběh kontroly na `out` každých `interval_s`: obsidian-git ruší git po 120 s bez výstupu.

    Vypisuje jen název kontroly, čas a počty z řádků teček pytestu, nikdy text výstupu testů. Po `max_s` ztichne,
    aby zaseknutý git mimo timeout kontroly zase ukončil obsidian-git. Chyba zápisu jen vypne výpis.
    """

    _DONE = re.compile(r"([.FEsxX]+)(?: +\[ *(\d+)%\])?")
    _PARTIAL = re.compile(r"([.FEsxX]+)(?: *\[[ \d%\]]*)?")

    def __init__(self, name: str, out, interval_s: float = 30.0, max_s: float | None = None, clock=time.monotonic):
        self.name, self.out, self.interval_s, self.max_s, self.clock = _safe_name(name), out, interval_s, max_s, clock
        self._start = clock()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._partial = ""
        self._done = 0
        self._bad = 0
        self._percent = None
        self._summary = False  # po prvním „=…“ jdou tracebacky, ty se nepočítají
        self._dead = False

    def feed(self, text: str) -> None:
        with self._lock:
            *lines, rest = (self._partial + text).split("\n")
            for line in lines:
                if self._summary or line.startswith("="):
                    self._summary = True
                    continue
                match = self._DONE.fullmatch(line.rstrip())
                if match:
                    self._done += len(match[1])
                    self._bad += match[1].count("F") + match[1].count("E")
                    self._percent = int(match[2]) if match[2] else self._percent
            self._partial = rest if len(rest) <= 200 else "?"  # dlouhý řádek bez konce není řádek teček

    def line(self) -> str:
        with self._lock:
            done, bad = self._done, self._bad
            match = None if self._summary else self._PARTIAL.fullmatch(self._partial)
            if match:
                done += len(match[1])
                bad += match[1].count("F") + match[1].count("E")
            percent = self._percent
        minutes, seconds = divmod(int(self.clock() - self._start), 60)
        text = f"ci-gate: {self.name} bezi {minutes}:{seconds:02d}"
        if done:
            text += f", hotovo {done} testu, chyb {bad}"
        if percent is not None:
            text += f", {percent} %"
        return text

    def _write(self) -> None:
        if self._dead:
            return
        try:
            self.out.write(self.line() + "\n")
            self.out.flush()
        except (OSError, ValueError):  # zavřená roura: verdikt kontroly se tím nemění
            self._dead = True

    def _tick(self) -> None:
        while not self._stop.wait(self.interval_s):
            if self.max_s is not None and self.clock() - self._start > self.max_s:
                return
            self._write()

    def __enter__(self):
        self._start = self.clock()
        self._write()
        self._thread = threading.Thread(target=self._tick, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join(timeout=5)


def _read_output(stream, chunks: list[str], progress) -> None:
    """Čte rouru po kouscích do `chunks` (UTF-8, konce řádků jako v textovém režimu) a hlásí je průběhu."""
    decoder = io.IncrementalNewlineDecoder(codecs.getincrementaldecoder("utf-8")(errors="replace"), translate=True)
    while True:
        try:
            data = stream.read(65536)
        except (OSError, ValueError):
            data = b""
        text = decoder.decode(data or b"", final=not data)
        if text:
            chunks.append(text)
            if progress is not None:
                try:
                    progress.feed(text)
                except Exception:  # výpis průběhu nesmí zastavit čtení ani změnit verdikt
                    progress = None
        if not data:
            return


def run_check(check: Check, tree, python: str, log_dir, sha: str, extra_env: dict | None = None,
              progress=None) -> Result:
    """Spustí kontrolu v adresáři `tree`; výstup jde do logu, selhání nebo timeout = passed False."""
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    log = log_dir / f"{stamp}-{check.name}.log"
    env = {**os.environ, **(extra_env or {})}
    proc = subprocess.Popen(
        [python, "-u", *check.command],  # -u: pytest jinak tečky do roury zadržuje
        cwd=tree,
        stdin=subprocess.DEVNULL,  # pojistka: z tlačítka (Shell commands) nesmí potomek čekat na vstup rodiče
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,  # read() vrací hned, co přišlo
        env=env,
        start_new_session=(os.name != "nt"),
    )
    _AKTIVNI.add(proc)
    chunks: list[str] = []
    reader = threading.Thread(target=_read_output, args=(proc.stdout, chunks, progress), daemon=True)
    reader.start()
    deadline = time.monotonic() + check.timeout_s
    reader.join(check.timeout_s)
    if not reader.is_alive():
        try:
            proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
    timed_out = reader.is_alive() or proc.poll() is None
    if timed_out:
        _kill_tree(proc)
        reader.join(10)  # vnuk může držet rouru: nečekat donekonečna a rouru čtenáři nezavírat
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
    if not reader.is_alive() and proc.stdout:
        proc.stdout.close()
    _AKTIVNI.discard(proc)
    out = "".join(chunks)
    log.write_text(out, encoding="utf-8")
    if timed_out:
        return Result(check.name, False, None, f"timeout po {check.timeout_s} s", log, sha)
    passed = proc.returncode == 0
    return Result(
        check.name,
        passed,
        parse_counts(out),
        "" if passed else first_error(out),
        log,
        sha,
    )


def run_at_commit(check: Check, root, sha: str, python: str, log_dir, progress=None) -> Result:
    """Otestuje přesně commit `sha` v dočasném git worktree (má .git, takže testy s gitem uvnitř fungují).

    Worktree se po běhu odstraní i po timeoutu nebo selhání; chyba při vytvoření je selhání kontroly.
    """
    tmp = Path(tempfile.mkdtemp(prefix="ci-gate-"))
    dest = tmp / "wt"
    _STROMY.add((str(root), str(tmp)))
    try:
        added = subprocess.run(
            # git-crypt: klíč se nečte ani nekopíruje; soubory v šifře zůstanou šifrovaný text (testy je nepoužívají)
            ["git", "-C", str(root), "-c", "filter.git-crypt.smudge=cat", "-c", "filter.git-crypt.required=false",
             "worktree", "add", "--detach", "--quiet", str(dest), sha],
            capture_output=True,
            text=True,
        )
        if added.returncode != 0:
            log = Path(log_dir) / "worktree-error.log"
            Path(log_dir).mkdir(parents=True, exist_ok=True)
            log.write_text(added.stderr or "", encoding="utf-8")
            return Result(check.name, False, None, f"worktree nejde vytvořit: {added.stderr.strip()}", log, sha)
        return run_check(check, dest, pick_python(root, python), log_dir, sha, extra_env=CRYPT_OFF_ENV,
                         progress=progress)
    finally:
        subprocess.run(["git", "-C", str(root), "worktree", "remove", "--force", str(dest)], capture_output=True)
        shutil.rmtree(tmp, ignore_errors=True)  # zámek na Windows: co zůstane, uklidí prune níže nebo příští běh
        subprocess.run(["git", "-C", str(root), "worktree", "prune"], capture_output=True)
        _STROMY.discard((str(root), str(tmp)))


BLOCKING_REF = "refs/heads/main"


def _is_zero(sha: str) -> bool:
    return set(sha) == {"0"}


def changed_paths(root, old: str, new: str) -> list[str]:
    out = subprocess.run(
        ["git", "-C", str(root), "diff", "--name-only", old, new],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [line for line in out.splitlines() if line]


def _touches(paths: list[str], check: Check) -> bool:
    if not check.paths:
        return True
    return any(f.startswith(p) for f in paths for p in check.paths)


def _config_for(local_sha: str, remote_ref: str, remote_sha: str, root) -> list[Check] | None:
    """Kontroly pushe: na main z commitu na serveru (remote_sha), takže push kontroly sám neoslabí ani nesmaže
    (změna konfigurace platí od dalšího pushe); server bez konfigurace (brána se zavádí), jiná nebo nová větev:
    z pushovaného commitu. Konfigurace pushe se načte vždy: rozbitá = výjimka = na main BLOK, takže se na server
    nedostane a nezablokuje další pushe. Rozbitou konfiguraci na serveru (push bez hooků) brána bere jako chybějící,
    aby oprava pushem prošla."""
    pushed = read_config_at(root, local_sha)
    if remote_ref == BLOCKING_REF and not _is_zero(remote_sha):
        try:
            server = read_config_at(root, remote_sha)
        except CONFIG_ERRORS:
            server = None
        if server is not None:
            return server
    return pushed


def _policy_ref(local_sha: str, remote_ref: str, remote_sha: str, root, err, env) -> int:
    """Výjimka commitů rutin nápadů (AGENTS.md, Git) podle [main_policy] z main na serveru; jen push na main.
    Pravidla z pushe se jen ověří (rozbitá = výjimka = BLOK); rozbitá pravidla na serveru = platí ta z pushe."""
    if remote_ref != BLOCKING_REF or _is_zero(local_sha) or _is_zero(remote_sha):
        return 0
    pushed = read_policy_at(root, local_sha)
    try:
        policy = read_policy_at(root, remote_sha)
    except CONFIG_ERRORS:
        policy = pushed
    if policy is None:
        return 0
    bad = policy_violations(policy, commits_between(root, remote_sha, local_sha),
                            lambda s: commit_changes(root, s), env.get("CLAUDE_CODE_REMOTE") == "true",
                            lambda rev, path: file_at(root, rev, path))
    for line in bad:
        err.write(f"ci-gate BLOK (výjimka nápadů, AGENTS.md Git): {line}\n")
    return 1 if bad else 0


def _check_ref(local_sha: str, remote_ref: str, remote_sha: str, root, runner, err, failed: list[str]) -> int:
    if _is_zero(local_sha):
        return 0  # smazání větve: nic se netestuje
    checks = _config_for(local_sha, remote_ref, remote_sha, root)
    if not checks:
        return 0  # repo bez brány
    new_branch = _is_zero(remote_sha)
    changed = [] if new_branch else changed_paths(root, remote_sha, local_sha)
    worst = 0
    by_name = {c.name: c for c in checks}
    for check in checks:
        if not new_branch and not _touches(changed, check):
            continue
        target = by_name.get(check.subset_of) if check.subset_of else None
        # per ref a v paměti (ne podle last.json): běží-li v tomto refu cíl, tato kontrola je jeho podmnožina
        if target is not None and (new_branch or _touches(changed, target)):
            skip = getattr(runner, "skip", None)
            if skip is not None:
                skip(check, local_sha, remote_ref)
            continue
        result = runner(check, local_sha, remote_ref)
        if result.passed:
            continue
        if remote_ref == BLOCKING_REF:
            worst = 1
            failed.append(_safe_name(check.name))
            err.write(f"ci-gate BLOK: {check.name} na {remote_ref}: {result.first_error}\n")
            err.write("  návod: oprav příčinu a pushni znovu (commity zůstávají lokálně, záloha obsidian-git je "
                      "zkusí příště); kontrola ručně: python .githooks/ci_gate.py run; postup: "
                      "System/Docs/kontroly-vaultu.md\n")
        else:
            err.write(f"ci-gate WARN: {check.name} na {remote_ref} selhal, push pokračuje: {result.first_error}\n")
        err.write(f"  log: {result.log}\n")
        if remote_ref == BLOCKING_REF and result.first_error.startswith("timeout"):
            # P8 (plán brana-casti): push na main je po timeoutu části zablokovaný, další části by jen prodloužily čekání
            err.write("ci-gate: po timeoutu se další části nespouští (kontrola ručně: python .githooks/ci_gate.py run)\n")
            break
    return worst


def prepush(lines, root, runner, err, env=None) -> int:
    """Pre-push: pro každou aktualizovanou větev spustí kontroly (config viz `_config_for`) a na main
    ověří commity rutin nápadů podle `[main_policy]` (`_policy_ref`; `env` = proměnné prostředí, CLAUDE_CODE_REMOTE).

    `runner(check, sha, branch) -> Result` běží kontrolu (v `main` s zápisem last.json).
    Selhání na `refs/heads/main` vrací 1; na jiných větvích jen varování a push pokračuje.
    Chyba samotné brány (rozbitý config, chybějící commit) se chová stejně: na main blokuje se zprávou,
    jinde jen varuje, aby nezablokovala rozdělanou práci.
    """
    env = os.environ if env is None else env
    worst = 0
    failed: list[str] = []
    for line in lines:
        parts = line.split()
        if len(parts) != 4:
            continue
        local_ref, local_sha, remote_ref, remote_sha = parts
        try:
            worst = max(worst, _policy_ref(local_sha, remote_ref, remote_sha, root, err, env))
            worst = max(worst, _check_ref(local_sha, remote_ref, remote_sha, root, runner, err, failed))
        except Exception as exc:  # brána sama nesmí tiše zablokovat větev
            if remote_ref == BLOCKING_REF:
                worst = 1
                err.write(f"ci-gate BLOK: chyba brány na {remote_ref}: {exc}\n")
            else:
                err.write(f"ci-gate WARN: chyba brány na {remote_ref}, push pokračuje: {exc}\n")
    if failed:  # poslední řádek: nad ním může být mnoho řádků průběhu
        err.write(f"ci-gate BLOK: selhalo {', '.join(failed)} (duvod a log vyse)\n")
    return worst


def state_dir() -> Path:
    """Logy a last.json mimo git: %LOCALAPPDATA%\\ci-gate (Windows), jinak ~/.local/state/ci-gate; CI_GATE_STATE_DIR přepíše."""
    override = os.environ.get("CI_GATE_STATE_DIR")
    if override:
        return Path(override)
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return base / "ci-gate"


def make_runner(root, python: str, out=None):
    name = Path(root).resolve().name
    log_dir = state_dir() / "logs" / name

    first = _first_check_name(root)
    known = _check_names(root)

    def run(check: Check, sha: str, branch: str) -> Result:
        if out is None:
            res = run_at_commit(check, root, sha, python, log_dir)
        else:  # obaluje i worktree add/remove, nejen testy
            with Progress(check.name, out, max_s=check.timeout_s + 120) as progress:
                res = run_at_commit(check, root, sha, python, log_dir, progress=progress)
        write_last(state_dir(), name, res, branch=branch.removeprefix("refs/heads/"), flat_name=first, known=known)
        return res

    def skip(check: Check, sha: str, branch: str) -> None:
        res = Result(check.name, True, None, "", Path(""), sha)
        write_last(state_dir(), name, res, branch=branch.removeprefix("refs/heads/"), flat_name=first,
                   known=known, skipped=check.subset_of)

    run.skip = skip  # type: ignore[attr-defined]
    return run


def _check_names(root) -> set[str] | None:
    """Názvy položek konfigurace repa v pracovním stromu (None = nečitelná: nic se nezahazuje)."""
    path = Path(root) / ".githooks" / "ci-tests.toml"
    try:
        return {c.name for c in load_config(path.read_text(encoding="utf-8"))}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _first_check_name(root) -> str:
    """Název první položky konfigurace repa (pod ním se čte starý plochý last.json)."""
    path = Path(root) / ".githooks" / "ci-tests.toml"
    try:
        return load_config(path.read_text(encoding="utf-8"))[0].name
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return "vault"


class GhUnavailable(Exception):
    """gh chybí, je offline nebo nevrátil výsledek; přehled pak ukáže předchozí hodnotu."""


def _entries(data) -> dict[str, dict]:
    """Položky last.json: nový formát {"checks": {název: výsledek}}; starý plochý (kopie ci_gate.py v ostatních
    repech) je jedna položka pod názvem `_flat`. Poškozené nebo cizí tvary = prázdné (začít znovu)."""
    if not isinstance(data, dict):
        return {}
    checks = data.get("checks")
    if isinstance(checks, dict):
        return {str(k): v for k, v in checks.items() if isinstance(v, dict) and "sha" in v}
    if "sha" in data and "passed" in data:
        return {"_flat": data}
    return {}


def _read_entries(path: Path) -> dict[str, dict]:
    try:
        return _entries(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def write_last(state, repo: str, result: Result, now: str | None = None, branch: str = "",
               flat_name: str = "vault", known: set[str] | None = None, skipped: str = "") -> None:
    """Zapíše výsledek jedné položky do last.json (po položkách, atomicky přes dočasný soubor a os.replace).
    Selhání zápisu jen varuje na stderr a nemění verdikt kontroly. Položky mimo `known` se zahodí.
    Čtení-úprava-zápis je pod zámkem (`last.json.lock`), takže souběžné zápisy (pre-push zálohy a týdenní
    `run --all`) neztratí položky jeden druhému."""
    try:
        folder = Path(state) / repo
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "last.json"
        with _zamek(folder / "last.json.lock"):
            _write_last_locked(path, folder, result, now, branch, flat_name, known, skipped)
    except OSError as exc:
        print(f"ci-gate WARN: last.json se nezapsal ({exc.__class__.__name__})", file=sys.stderr)


class _zamek:
    """Jednoduchý zámek přes `O_EXCL` souboru; po 10 s čekání se osiřelý zámek (pád procesu) převezme."""

    def __init__(self, path: Path, cekej_s: float = 10.0):
        self.path, self.cekej_s = path, cekej_s

    def __enter__(self):
        konec = time.monotonic() + self.cekej_s
        while True:
            try:
                os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                return self
            except FileExistsError:
                if time.monotonic() > konec:
                    return self  # osiřelý zámek: pokračuj (nejhůř se ztratí jedna položka, brána tím neselže)
                time.sleep(0.02)

    def __exit__(self, *exc):
        try:
            os.unlink(self.path)
        except OSError:
            pass


def _write_last_locked(path, folder, result, now, branch, flat_name, known, skipped) -> None:
    entries = _read_entries(path)
    if "_flat" in entries:
        entries.setdefault(flat_name, entries["_flat"])
        del entries["_flat"]
    if known is not None:
        entries = {k: v for k, v in entries.items() if k in known}
    entry = {
        "sha": result.sha,
        "branch": branch,
        "passed": result.passed,
        "counts": list(result.counts) if result.counts else None,
        "time": now or datetime.now().strftime("%Y-%m-%d %H:%M"),
    }
    if skipped:
        entry["skipped"] = skipped
    entries[result.name] = entry
    payload = json.dumps({"checks": entries})
    fd, tmp = tempfile.mkstemp(prefix="last-", suffix=".tmp", dir=str(folder))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.1)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def read_last_checks(state, repo: str) -> dict[str, dict]:
    """Položky last.json po názvech (starý plochý formát jako `_flat`); prázdný slovník = nic čitelného."""
    return _read_entries(Path(state) / repo / "last.json")


def read_last(state, repo: str) -> dict | None:
    """Souhrn všech položek: passed = všechny, SHA, větev a čas z nejnovější nepřeskočené položky (jsou-li všechny
    přeskočené, z nejnovější; položka bez času je nejstarší), počty součtem; `checks` nese položky pro výpis po
    jednotlivých kontrolách. None, když last.json nemá nic čitelného."""
    entries = read_last_checks(state, repo)
    if not entries:
        return None
    vlastni = [e for e in entries.values() if not e.get("skipped")] or list(entries.values())
    first = max(vlastni, key=lambda e: str(e.get("time") or ""))  # max bere při shodě první (pořadí souboru)
    counted = [e["counts"] for e in entries.values() if e.get("counts")]
    return {
        "sha": first["sha"], "branch": first.get("branch", ""), "time": first.get("time", ""),
        "passed": all(bool(e.get("passed")) for e in entries.values()),
        "counts": [sum(c[0] for c in counted), sum(c[1] for c in counted)] if counted else None,
        "checks": entries,
    }


def gh_rows(repo: str, workflow: str, runner=subprocess.run) -> list[dict]:
    """Běhy workflow (nejnovější první) přes gh; jiná chyba než nedostupnost gh se také hlásí jako GhUnavailable."""
    args = [
        "gh", "run", "list", "-R", repo, "--workflow", workflow,
        "--limit", "10", "--json", "headBranch,conclusion,status,url,createdAt",
    ]
    try:
        proc = runner(args, capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise GhUnavailable("gh není nainstalované") from exc
    if proc.returncode != 0:
        raise GhUnavailable(proc.stderr.strip() or "gh selhal")
    return json.loads(proc.stdout or "[]")


@dataclass(frozen=True)
class Row:
    repo: str
    local: str
    gh: str
    counts: str
    link: str


STAV_BEGIN = "<!-- tests:begin -->"
STAV_END = "<!-- tests:end -->"
STAV_HEADER = "| Repo | Lokálně (poslední běh) | GitHub (poslední běhy) | Počty | Odkaz |\n|---|---|---|---|---|"


def _gh_summary(runs: list[dict]) -> tuple[str, str]:
    """Nejnovější běh na každé z nejvýš tří větví; odkaz na nejnovější běh."""
    seen: dict[str, dict] = {}
    for run in runs:
        seen.setdefault(run.get("headBranch", "?"), run)
        if len(seen) == 3:
            break
    if not seen:
        return "žádný běh", ""
    text = "; ".join(f"{b}: {r.get('conclusion') or r.get('status')}" for b, r in seen.items())
    return text, next(iter(seen.values())).get("url", "")


def _counts_text(last: dict) -> str:
    """Počty: jedna položka beze jména; víc položek po jednotlivých kontrolách (vč. přeskočených)."""
    def one(e: dict) -> str:
        if e.get("skipped"):
            return f"přeskočeno (pokryto {e['skipped']})"
        return f"{e['counts'][0]} passed, {e['counts'][1]} failed" if e.get("counts") else "bez souhrnu"

    checks = last.get("checks") or {}
    if len(checks) <= 1:
        return one(next(iter(checks.values()))) if checks else "bez souhrnu"
    return "; ".join(f"{name.lstrip('_')}: {one(e)}" for name, e in checks.items())


def build_rows(entries, state, gh_fn, previous: dict[str, tuple[str, str]]) -> list[Row]:
    """entries: (repo, workflow nebo None[, has_tests]). Při výpadku gh zůstanou předchozí hodnoty (gh i odkaz)."""
    rows = []
    for entry in entries:
        name, workflow = entry[0], entry[1]
        has_tests = entry[2] if len(entry) > 2 else True
        if workflow is None:
            rows.append(Row(name, "–", "–", "bez testů", ""))
            continue
        last = read_last(state, name) if has_tests else None
        if not has_tests:
            local, counts = "–", "bez testů (jen CI)"
        elif last is None:
            local, counts = "nezkontrolováno", "–"
        else:
            verdict = "PASS" if last["passed"] else "FAIL"
            sha = last["sha"] if "+" in last["sha"] else last["sha"][:7]  # "+dirty" se nesmí oříznout
            local = " ".join(p for p in (sha, last.get("branch", ""), verdict, last["time"]) if p)
            counts = _counts_text(last)
        try:
            gh, link = _gh_summary(gh_fn(name, workflow))
        except GhUnavailable:
            gh, link = previous.get(name, ("neznámý", ""))
        rows.append(Row(name, local, gh, counts, link))
    return rows


def render_table(rows: list[Row]) -> str:
    lines = [STAV_HEADER] + [f"| {r.repo} | {r.local} | {r.gh} | {r.counts} | {r.link} |" for r in rows]
    return "\n".join(lines)


def read_previous_gh(text: str) -> dict[str, tuple[str, str]]:
    """Předchozí sloupce GitHub a Odkaz podle repa (kvůli výpadku gh)."""
    out: dict[str, tuple[str, str]] = {}
    inside = False
    for line in text.splitlines():
        if line.strip() == STAV_BEGIN:
            inside = True
            continue
        if line.strip() == STAV_END:
            break
        if inside and line.startswith("|"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) >= 3 and cells[0] != "Repo" and not cells[0].startswith("---"):
                out[cells[0]] = (cells[2], cells[4] if len(cells) >= 5 else "")
    return out


def write_stav(path, rows: list[Row]) -> bool:
    """Přepíše jen blok mezi značkami; vrací True, jen když se obsah změnil (bez zápisu = žádný commit)."""
    path = Path(path)
    old = path.read_text(encoding="utf-8") if path.exists() else "# Stav testů\n"
    if STAV_BEGIN not in old or STAV_END not in old:
        old = old.rstrip() + f"\n\n{STAV_BEGIN}\n{STAV_END}\n"
    head, rest = old.split(STAV_BEGIN, 1)
    _, tail = rest.split(STAV_END, 1)
    new = f"{head}{STAV_BEGIN}\n{render_table(rows)}\n{STAV_END}{tail}"
    if new == old:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(new, encoding="utf-8")
    return True


def on_pc(env=None) -> bool:
    """Stejná podmínka jako on_pc() ve vault_git.py: Windows a ne cloud session."""
    env = os.environ if env is None else env
    return os.name == "nt" and env.get("CLAUDE_CODE_REMOTE") != "true"


def _submodules(root: Path) -> list[tuple[str, Path]]:
    listed = subprocess.run(
        ["git", "-C", str(root), "config", "-f", ".gitmodules", "--get-regexp", r"^submodule\..*\.path$"],
        capture_output=True,
        text=True,
    ).stdout
    out = []
    for line in listed.splitlines():
        key, _, rel = line.partition(" ")
        name = key[len("submodule."):-len(".path")]
        update = subprocess.run(
            ["git", "-C", str(root), "config", "-f", ".gitmodules", "--get", f"submodule.{name}.update"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        if update != "none":  # archivní submoduly (update = none) se nekontrolují
            out.append((Path(rel).name, root / rel))
    return out


def cmd_status(root, env=None) -> int:
    """Přepíše System/Tests/stav.md. Jen ve vaultu a jen na PC; jinde nic nezapíše."""
    root = Path(root)
    if not on_pc(env):
        return 0
    if not (root / "System").is_dir():
        print("ci-gate status: spusť v kořeni vaultu (chybí System/)")
        return 0
    cfg = root / ".githooks" / "ci-tests.toml"
    overview = tomllib.loads(cfg.read_text(encoding="utf-8")).get("overview", {}) if cfg.exists() else {}
    entries = [("Obsidian", "tests.yml" if cfg.exists() else None, True)]
    for name, path in _submodules(root):
        if (path / ".githooks" / "ci-tests.toml").exists():
            entries.append((name, "tests.yml", True))
        else:
            entries.append((name, overview.get(name), False))
    stav = root / "System" / "Tests" / "stav.md"
    previous = read_previous_gh(stav.read_text(encoding="utf-8")) if stav.exists() else {}
    rows = build_rows(entries, state_dir(), lambda n, wf: gh_rows(f"dkNykita/{n}", wf), previous)
    changed = write_stav(stav, rows)
    print(f"stav.md: {len(rows)} repos, {'aktualizováno' if changed else 'beze změny'}")
    return 0


def _worktree_label(root) -> tuple[str, str]:
    """(sha[+dirty], větev) pracovního stromu: `run` nezapisuje obecné WORKTREE, ale skutečný stav."""
    def git_out(*args: str) -> str:
        return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True).stdout.strip()

    sha = git_out("rev-parse", "--short=7", "HEAD") or "?"
    if git_out("status", "--porcelain"):
        sha += "+dirty"
    return sha, git_out("branch", "--show-current") or "(detached)"


def run_working_tree(root) -> int:
    """Spustí kontroly z ci-tests.toml na pracovním stromu aktuálního repa (bez exportu)."""
    path = Path(root) / ".githooks" / "ci-tests.toml"
    if not path.exists():
        print("ci-gate: repo nemá .githooks/ci-tests.toml (bez brány)")
        return 0
    checks = load_config(path.read_text(encoding="utf-8"))
    log_dir = state_dir() / "logs" / Path(root).resolve().name
    label, branch = _worktree_label(root)
    worst = 0
    for check in checks:
        res = run_check(check, root, pick_python(root, sys.executable), log_dir, label)
        status = "PASS" if res.passed else "FAIL"
        counts = f"{res.counts[0]} passed, {res.counts[1]} failed" if res.counts else "bez souhrnu"
        if os.environ.get("CI") != "true":  # v CI se stav nezapisuje
            write_last(state_dir(), Path(root).resolve().name, res, branch=branch,
                       flat_name=checks[0].name, known={c.name for c in checks})
        print(f"{status} {check.name}: {counts} (log: {res.log})")
        if not res.passed:
            # všechna selhání (ne jen první), aby šly diagnostikovat z logu běhu na GitHubu
            lines = res.log.read_text(encoding="utf-8", errors="replace").splitlines()
            failed = [ln for ln in lines if ln.startswith(("FAILED ", "ERROR "))]
            for ln in failed[:60]:
                print(f"  {ln}")
            if not failed:
                print(f"  {res.first_error}")
            # kde a proč (pytest řádky „E   …“ a „soubor.py:NN: …“), aby šla chyba diagnostikovat z logu CI
            detail = [ln for ln in lines if ln.startswith("E ") or re.match(r"^\S+\.py:\d+: ", ln)]
            for ln in detail[:150]:
                print(f"  {ln}")
            worst = 1
    return worst


def run_all(root, refresh: bool = True) -> int:
    """Týdenní kontrola: kontroly všech repos vaultu (včetně inicializovaných submodulů), pak přehled."""
    root = Path(root)
    if not (root / "System").is_dir():
        print("ci-gate run --all: spusť v kořeni vaultu (chybí System/)")
        return 2
    worst = 0
    for name, path in [("Obsidian", root), *_submodules(root)]:
        if path != root and not (path / ".git").exists():
            print(f"{name}: nezkontrolováno (submodul není inicializovaný)")
            continue
        worst = max(worst, run_working_tree(path))
    log = state_dir() / "weekly.log"  # týdenní běh z Plánovače nemá konzoli: stopa o výsledku zůstane tady
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M} run --all exit={worst}\n")
    if refresh:
        cmd_status(root)
    return worst


# Zámek proti souběhu běhů brány (plán brana-casti, Task 5): `prepush` a `run` (ruční, týdenní, tlačítko) se nesmí
# prolínat – tři celé sady najednou (CPU, git-crypt, sdílené logy) dávaly timeouty. Zámek je jen ve vstupu `main()`
# a leží ve `state_dir()`: testy uvnitř běžící brány (conftest.py nastaví CI_GATE_STATE_DIR) mají vlastní adresář
# a na zámek brány, která je spustila, nečekají.
LOCK_WAIT_MAX_S = 1800.0  # nejdelší oprávněný držitel je `run --all` (~15–25 min); po této mezi se čekání vzdá
LOCK_HLAS_S = 30.0        # výpis při čekání (obsidian-git ruší push po 120 s bez výstupu)


def _proc_start(pid: int) -> float | None:
    """Čas vytvoření procesu (epoch s); None = proces neexistuje; 0.0 = žije, čas se nezjistil (POSIX)."""
    if pid <= 0:
        return None
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = wintypes.HANDLE
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return None
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != 259:  # STILL_ACTIVE
                return None
            c, e, kt, ut = (wintypes.FILETIME() for _ in range(4))
            if not k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(kt), ctypes.byref(ut)):
                return 0.0
            ticks = (c.dwHighDateTime << 32) | c.dwLowDateTime
            return ticks / 1e7 - 11644473600.0
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except OSError:
        return 0.0
    return 0.0


class RunLock:
    """Souborový zámek běhu brány. `with RunLock(...) as z:` – `z.drzi` říká, zda ho běh získal (jinak vypršelo čekání).

    Soubor nese pid, čas vytvoření procesu a název příkazu držitele. Osiřelý zámek (proces neexistuje nebo má jiný čas
    vytvoření, tedy pid převzal jiný proces) se převezme. Čekající běh vypisuje držitele každých `hlas_s` a po `max_s`
    se vzdá. Úzké souběžné převzetí dvou čekajících o osiřelý zámek zbývá (nejhůř poběží dva běhy, jako dnes).
    """

    def __init__(self, path: Path, err, prikaz: str, max_s: float | None = None, hlas_s: float | None = None,
                 clock=time.monotonic, sleep=time.sleep):
        self.path, self.err, self.prikaz = Path(path), err, _safe_name(prikaz)
        self.max_s = LOCK_WAIT_MAX_S if max_s is None else max_s
        self.hlas_s = LOCK_HLAS_S if hlas_s is None else hlas_s
        self.clock, self.sleep = clock, sleep
        self.drzi = False
        self.drzitel: dict | None = None

    def _drzitel(self) -> dict | None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    @staticmethod
    def _osirely(d: dict | None) -> bool:
        if d is None:
            return True  # nečitelný nebo prázdný soubor zámku (pád při zápisu); stáří ověřuje `_drzitel_nebo_cerstvy`
        try:
            pid = int(d["pid"])
        except (KeyError, TypeError, ValueError):
            return True
        start = _proc_start(pid)
        if start is None:
            return True
        puvodni = d.get("start")
        return bool(puvodni) and bool(start) and abs(float(puvodni) - start) > 2.0

    def _cerstvy(self, max_stari_s: float = 5.0) -> bool:
        try:
            st = self.path.stat()
            return st.st_size == 0 and time.time() - st.st_mtime < max_stari_s  # jen prázdný = držitel právě zapisuje
        except OSError:
            return False

    def _zkus(self) -> bool:
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return False
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid(), "start": _proc_start(os.getpid()) or 0.0, "prikaz": self.prikaz,
                       "od": time.time()}, f)
        return True

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        zacatek = self.clock()
        posledni_hlas = None
        while True:
            if self._zkus():
                self.drzi = True
                return self
            d = self._drzitel()
            if d is None and self._cerstvy():
                if self.clock() - zacatek >= self.max_s:
                    return self
                self.sleep(0.05)  # držitel právě zapisuje JSON (mezi O_EXCL a zápisem): nepřebírat
                continue
            if self._osirely(d):
                try:
                    os.unlink(self.path)
                except OSError:
                    pass
                continue
            self.drzitel = d
            ted = self.clock()
            if ted - zacatek >= self.max_s:
                return self
            if posledni_hlas is None or ted - posledni_hlas >= self.hlas_s:
                posledni_hlas = ted
                od = datetime.fromtimestamp(float(d.get("od", 0))).strftime("%H:%M") if d.get("od") else "?"
                self.err.write(f"ci-gate: čekám na jiný běh brány (pid {int(d['pid'])}, {_safe_name(str(d.get('prikaz', '')))}, "
                               f"od {od}); čekání {int(ted - zacatek)} s z {int(self.max_s)} s\n")
                try:
                    self.err.flush()
                except (OSError, ValueError, AttributeError):
                    pass
            self.sleep(min(2.0, max(0.01, self.max_s / 10)))

    def __exit__(self, *exc):
        if self.drzi:
            d = self._drzitel()
            if d is not None and d.get("pid") != os.getpid():
                return False  # zámek mezitím převzal jiný běh (souběžné převzetí osiřelého): cizí nemazat
            try:
                os.unlink(self.path)
            except OSError:
                pass
        return False


def _ukonci_vlastni_beh() -> None:
    """Ukončí kontroly, které spustil tento běh (jen vlastní potomky z `_AKTIVNI`, nikdy podle jména), a skončí."""
    for proc in list(_AKTIVNI):
        _kill_tree(proc)
    for root, tmp in list(_STROMY):  # os._exit přeskočí `finally` v run_at_commit: dočasný strom uklidit tady
        subprocess.run(["git", "-C", root, "worktree", "remove", "--force", str(Path(tmp) / "wt")], capture_output=True)
        shutil.rmtree(tmp, ignore_errors=True)
        subprocess.run(["git", "-C", root, "worktree", "prune"], capture_output=True)
    os._exit(143)


def _hlidej_rodice(ppid: int, pstart: float, interval_s: float = 5.0, zije=_proc_start, ukonci=None,
                   sleep=time.sleep, max_kol: int | None = None) -> bool:
    """Po zmizení rodiče (nebo převzetí jeho pid jiným procesem) ukončí vlastní běh: tlačítko dashboardu (Shell
    commands) při zastavení zabije jen shell a `run --all` by jinak běžel dál do timeoutu. Vrací True, když ukončil."""
    kol = 0
    while max_kol is None or kol < max_kol:
        kol += 1
        sleep(interval_s)
        start = zije(ppid)
        if start is None or (pstart and start and abs(start - pstart) > 2.0):
            (ukonci or _ukonci_vlastni_beh)()
            return True
    return False


def spust_sledovani_rodice(interval_s: float = 5.0) -> threading.Thread | None:
    """Spustí hlídání rodiče na pozadí; rodič, který už při startu neexistuje (odpojený běh), se nesleduje.
    `CI_GATE_BEZ_SLEDOVANI=1` ho vypne."""
    if os.environ.get("CI_GATE_BEZ_SLEDOVANI") == "1":
        return None
    ppid = os.getppid()
    pstart = _proc_start(ppid) if ppid > 1 else None
    if pstart is None:
        return None
    vlakno = threading.Thread(target=_hlidej_rodice, args=(ppid, pstart, interval_s), daemon=True)
    vlakno.start()
    return vlakno


def _locked(cmd: str, blocking: bool, fn) -> int:
    """Spustí `fn()` pod zámkem běhu. Nezíská-li ho `LOCK_WAIT_MAX_S`: blokující cíl (main, ruční run) končí 1,
    ostatní jen varují a běží bez zámku (rozdělanou práci brána nezablokuje)."""
    if os.environ.get("CI") == "true":
        return fn()
    with RunLock(state_dir() / "run.lock", sys.stderr, cmd) as zamek:
        if zamek.drzi:
            return fn()
        if blocking:
            sys.stderr.write(f"ci-gate BLOK: jiný běh brány drží zámek déle než {int(zamek.max_s)} s; zkus znovu "
                             "po jeho skončení (stav: python .githooks/ci_gate.py status)\n")
            return 1
        sys.stderr.write("ci-gate WARN: jiný běh brány drží zámek, tento běh pokračuje bez zámku\n")
        return fn()


# Přepočet dashboardu po běhu brány (plan-brana-dashboard): jen spustí odpojený skript vaultu a nečeká na něj.
PREPOCET = Path("System") / "Scripts" / "dashboard_prepocet.py"


def _otisk_last(state) -> dict[str, tuple]:
    """{cesta last.json: (mtime, {kontrola: (passed, counts)})} pro všechna repa ve `state`."""
    out: dict[str, tuple] = {}
    for p in sorted(Path(state).glob("*/last.json")):
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        out[str(p)] = (mtime, {k: (bool(e.get("passed")), _pocty(e.get("counts"))) for k, e in _read_entries(p).items()})
    return out


def _pocty(counts) -> tuple | None:
    """Počty položky jako n-tice; poškozená hodnota (ne seznam) = None, hook kvůli ní nespadne."""
    return tuple(counts) if isinstance(counts, (list, tuple)) else None


def _nadrazene_repo(root) -> Path | None:
    """Kořen nadřazeného repa (vault pro submodul), nebo None."""
    r = subprocess.run(["git", "-C", str(root), "rev-parse", "--show-superproject-working-tree"],
                       capture_output=True, text=True, check=False)
    s = r.stdout.strip()
    return Path(s) if r.returncode == 0 and s else None


def _spust_prepocet(root, pred: dict, po: dict, env=None, popen=subprocess.Popen) -> None:
    """Spustí `System/Scripts/dashboard_prepocet.py` (repa, nebo nadřazeného vaultu), jen když v běhu proběhla
    kontrola (`pred != po` – jinak by zálohy výstupů obsidian-gitem a přepočet tvořily smyčku), jen na PC a ne
    v testech (`CI_GATE_STATE_DIR`). `--vysledky-zmeneny`, změnil-li se výsledek některé kontroly. Selhání jen
    varuje; verdikt brány se nemění."""
    env = os.environ if env is None else env
    if pred == po or env.get("CI_GATE_STATE_DIR") or not on_pc(env):
        return
    kde = Path(root)
    if not (kde / PREPOCET).is_file():
        kde = _nadrazene_repo(root)
        if kde is None or not (kde / PREPOCET).is_file():
            return
    zmena = {k: v[1] for k, v in pred.items()} != {k: v[1] for k, v in po.items()}
    args = [sys.executable, str(kde / PREPOCET)] + (["--vysledky-zmeneny"] if zmena else [])
    try:
        popen(args, cwd=str(kde), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
              close_fds=True)
    except OSError as exc:
        print(f"ci-gate WARN: přepočet dashboardu nespuštěn ({exc.__class__.__name__})", file=sys.stderr)


def main(argv=None) -> int:
    # Git hook nastavuje GIT_DIR na repo, ze kterého se push děje; testy s `git -C tmp` by pak psaly do tohoto repa.
    for key in [k for k in os.environ if k.startswith("GIT_")]:
        del os.environ[key]
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("prepush", help="pre-push hook: řádky ze stdin")
    run_p = sub.add_parser("run", help="kontroly repa na pracovním stromu")
    run_p.add_argument("--all", action="store_true", help="všechna repa vaultu")
    sub.add_parser("status", help="přepíše System/Tests/stav.md (vault, jen PC)")
    args = ap.parse_args(argv)
    if args.cmd in ("run", "prepush"):
        spust_sledovani_rodice()
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=True)
    root = Path(top.stdout.strip())
    if args.cmd == "status":
        return cmd_status(root)
    pred = _otisk_last(state_dir())
    if args.cmd == "run":
        if args.all:
            rc = _locked("run", True, lambda: run_all(root))
        else:
            rc = _locked("run", True, lambda: run_working_tree(root))
    elif args.cmd == "prepush":
        lines = sys.stdin.read().splitlines()
        na_main = any(len(r.split()) == 4 and r.split()[2] == BLOCKING_REF for r in lines)
        rc = _locked("prepush", na_main,
                     lambda: prepush(lines, root, make_runner(root, sys.executable, out=sys.stderr), sys.stderr))
    else:
        return 2
    _spust_prepocet(root, pred, _otisk_last(state_dir()))
    return rc


if __name__ == "__main__":
    sys.exit(main())
