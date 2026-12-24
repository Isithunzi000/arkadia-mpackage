"""Reczny, nieblokujacy walidator pakietow .mpackage przed katalogiem Mudlet.

Narzedzie wylacznie do recznego uruchamiania przez uzytkownika:
- NIE jest podpinane pod CI, sync.py, make_variant.py ani state.json,
- NIE publikuje i NIE wysyla zadnych zadan innych niz publiczne GET (bez kluczy),
- domyslnie dziala w 100% offline (indeks katalogu z lokalnego snapshotu),
- waliduje pliki lokalne albo pojedynczy pakiet z sources.json (--package).

Kody wyjscia: 0 = brak bledow, 1 = znalezione bledy walidacji, 2 = blad uzycia/IO.

Uruchomienie z roota repozytorium:
    python3 scripts/validate_mpackage_local.py --file sciezka/do.paczki.mpackage
    python3 scripts/validate_mpackage_local.py --package arkadia_mudlet_arksylab --from-release
"""

import argparse
import difflib
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import make_variant, sync  # noqa: E402

USER_AGENT = "arkadia-mpackage-manual-validator"
CATALOG_RAW_BASE = ("https://raw.githubusercontent.com/"
                    "Mudlet/mudlet-package-repository/main/packages/")
CATALOG_INDEX_URL = CATALOG_RAW_BASE + "mpkg.packages.json"
GITHUB_API_BASE = "https://api.github.com"
DEFAULT_SNAPSHOT_PATH = REPO_ROOT / "data" / "catalog_index_snapshot.json"

STRICT_PATTERN = re.compile(rb"os\.exec|lfs\.rmdir")
CONTEXTUAL_TOKEN = b"sysDataSendRequest"
DEFAULT_SIZE_WARN_MB = 50.0
MAX_FINDINGS = 100

_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NUM_RE = re.compile(r"\d+(?:\.\d+)?")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")

_CONFIG_KEYS = ("mpackage", "title", "version", "created", "author", "description")

# Sterownik Lua o stalym kodzie: plik config.lua jest wykonywany w pcall(dofile),
# wynik zwracany w formacie dlugosciowym "<klucz>=<len>:<bajty>\n" (len=-1 brak).
_LUA_DRIVER = (
    "local path = arg[1]\n"
    "local ok, err = pcall(dofile, path)\n"
    "if not ok then io.stderr:write(tostring(err)); os.exit(1) end\n"
    "local keys = {'mpackage', 'title', 'version', 'created', 'author', 'description'}\n"
    "for _, k in ipairs(keys) do\n"
    "  local v = _G[k]\n"
    "  if type(v) == 'string' then\n"
    "    io.write(k, '=', tostring(#v), ':', v, '\\n')\n"
    "  else\n"
    "    io.write(k, '=-1:\\n')\n"
    "  end\n"
    "end\n"
)


class PackageFormatError(ValueError):
    """Blad struktury archiwum ZIP z kodem bledu."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class LuaUnavailableError(ValueError):
    """Zadany interpreter Lua nie jest dostepny."""


class UsageInputError(Exception):
    """Blad wejsciowy CLI (kod wyjscia 2)."""


# --------------------------------------------------------------- pobieranie HTTP


def _http_get_bytes(url, *, timeout=60):
    """Wylacznie publiczny GET z User-Agentem, bez zadnych kluczy/tokenow."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _http_get_json(url, *, timeout=30):
    raw = _http_get_bytes(url, timeout=timeout)
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UsageInputError(f"nieprawidlowy JSON z {url}: {exc}") from exc


def _cache_busted(url):
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}_validator_ts={os.getpid()}_{int(os.times().elapsed)}"


# --------------------------------------------------------------- bezpieczny ZIP


def read_zip_members_safe(pkg_bytes):
    """Zwraca {nazwa: bajty} plikow regularnych; katalogi pomija.

    Odrzuca: nie-ZIP, sciezki bezwzgledne i '..', dowiazania i pliki specjalne,
    duplikaty nazw, archiwa szyfrowane. Nie polega na bitach praw katalogow.
    """
    if not isinstance(pkg_bytes, (bytes, bytearray)):
        raise PackageFormatError("BAD_ZIP", "wejscie nie jest bajtami ZIP")
    try:
        zf = zipfile.ZipFile(io.BytesIO(bytes(pkg_bytes)))
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        raise PackageFormatError("BAD_ZIP", f"nieczytelne archiwum ZIP: {exc}") from exc

    members = {}
    seen_names = set()
    try:
        with zf:
            for info in zf.infolist():
                name = info.filename
                norm = name.replace("\\", "/")
                parts = norm.split("/")
                if (not name or name.startswith("/") or norm.startswith("/")
                        or _WINDOWS_DRIVE_RE.match(name) or ".." in parts
                        or "\x00" in name):
                    raise PackageFormatError(
                        "UNSAFE_PATH", f"niebezpieczna sciezka w ZIP: {name!r}")
                if name in seen_names:
                    raise PackageFormatError(
                        "DUPLICATE_ENTRY", f"zduplikowany wpis w ZIP: {name!r}")
                seen_names.add(name)

                mode = (info.external_attr >> 16) & 0xFFFF
                ftype = stat.S_IFMT(mode)
                is_dir = info.is_dir() or name.endswith("/")
                if is_dir:
                    if ftype not in (0, stat.S_IFDIR):
                        raise PackageFormatError(
                            "NON_REGULAR_ENTRY",
                            f"wpis katalogowy o nietypowym trybie: {name!r}")
                    continue
                if ftype not in (0, stat.S_IFREG):
                    raise PackageFormatError(
                        "NON_REGULAR_ENTRY",
                        f"wpis nie jest zwyklym plikiem (dowiazanie/specjalny): {name!r}")
                if name in members:
                    raise PackageFormatError(
                        "DUPLICATE_ENTRY", f"zduplikowany wpis w ZIP: {name!r}")
                try:
                    members[name] = zf.read(info)
                except RuntimeError as exc:
                    raise PackageFormatError(
                        "BAD_ZIP", f"nie mozna odczytac wpisu (szyfrowanie?): {name}: {exc}"
                    ) from exc
                except zipfile.BadZipFile as exc:
                    raise PackageFormatError(
                        "BAD_ZIP", f"blad CRC/struktury wpisu {name}: {exc}") from exc
    except PackageFormatError:
        raise
    except (OSError, ValueError, EOFError) as exc:
        raise PackageFormatError("BAD_ZIP", f"blad odczytu ZIP: {exc}") from exc
    return members


# --------------------------------------------------------------- parser config.lua


def _find_lua_binary(lua_binary=None):
    if lua_binary:
        p = Path(lua_binary)
        if p.is_file() and os.access(str(p), os.X_OK):
            return str(p)
        found = shutil.which(lua_binary)
        return found
    for cand in ("lua", "lua5.1", "lua5.4", "lua5.3", "luajit"):
        found = shutil.which(cand)
        if found:
            return found
    return None


def _decode_lua_quoted(s, pos):
    quote = s[pos]
    pos += 1
    out = []
    escapes = {"a": "\a", "b": "\b", "f": "\f", "n": "\n", "r": "\r",
               "t": "\t", "v": "\v", "\\": "\\", '"': '"', "'": "'"}
    n = len(s)
    while pos < n:
        ch = s[pos]
        if ch == quote:
            return "".join(out), pos + 1
        if ch in "\n\r":
            raise ValueError("nieescapowany nowy wiersz w literale lancucha")
        if ch != "\\":
            out.append(ch)
            pos += 1
            continue
        pos += 1
        if pos >= n:
            raise ValueError("koniec pliku po backslashu")
        esc = s[pos]
        if esc in escapes:
            out.append(escapes[esc])
            pos += 1
        elif esc in "\r\n":
            if esc == "\r" and pos + 1 < n and s[pos + 1] == "\n":
                pos += 1
            out.append("\n")
            pos += 1
        elif esc.isdigit():
            end = pos
            while end < min(pos + 3, n) and s[end].isdigit():
                end += 1
            code = int(s[pos:end], 10)
            if code > 255:
                raise ValueError(f"kod escape poza zakresem: {code}")
            out.append(chr(code))
            pos = end
        else:
            raise ValueError(f"nieobslugiwany escape \\{esc} (tryb fail-closed)")
    raise ValueError("niezamkniety lancuch w config.lua")


def _parse_config_python(config_bytes):
    try:
        s = config_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"config.lua nie jest UTF-8: {exc}") from exc

    n = len(s)
    pos = 0

    def skip_ws_comments(p):
        while p < n:
            if s[p] in " \t\r\n":
                p += 1
                continue
            if s.startswith("--", p):
                if s.startswith("--[[", p):
                    close = s.find("]]", p + 4)
                    if close == -1:
                        raise ValueError("niezamkniety komentarz blokowy")
                    p = close + 2
                else:
                    nl = s.find("\n", p)
                    p = n if nl == -1 else nl + 1
                continue
            break
        return p

    values = {}
    pos = skip_ws_comments(pos)
    while pos < n:
        m = _IDENT_RE.match(s, pos)
        if not m:
            raise ValueError(f"oczekiwano nazwy pola w pozycji {pos}: {s[pos:pos+30]!r}")
        key = m.group(0)
        pos = skip_ws_comments(m.end())
        if pos >= n or s[pos] != "=":
            raise ValueError(f"oczekiwano '=' po polu {key!r} (poz. {pos})")
        pos = skip_ws_comments(pos + 1)
        if pos >= n:
            raise ValueError(f"brak wartosci dla pola {key!r}")
        ch = s[pos]
        if ch in "\"'":
            val, pos = _decode_lua_quoted(s, pos)
        else:
            nm = _NUM_RE.match(s, pos)
            if not nm:
                raise ValueError(
                    f"wartosc pola {key!r} nie jest stalym lancuchem (poz. {pos})")
            val = nm.group(0)
            pos = nm.end()
        values[key] = val
        pos = skip_ws_comments(pos)
        if pos < n and s[pos] == ";":
            pos = skip_ws_comments(pos + 1)
    return values, "python"


def _parse_config_with_lua(config_bytes, lua_bin):
    with tempfile.TemporaryDirectory(prefix="mpkg-cfg-") as tmp:
        cfg_path = Path(tmp) / "config.lua"
        cfg_path.write_bytes(config_bytes)
        try:
            proc = subprocess.run(
                [lua_bin, "-", str(cfg_path)],
                input=_LUA_DRIVER.encode("utf-8"),
                capture_output=True, timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError(f"blad uruchomienia Lua: {exc}") from exc
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()[:300]
        raise ValueError(f"Lua dofile/config.lua nie powiodlo sie: {err}")

    raw = proc.stdout
    out = {}
    offset = 0
    for key in _CONFIG_KEYS:
        prefix = f"{key}=".encode("ascii")
        if not raw.startswith(prefix, offset):
            raise ValueError(f"nieoczekiwany format wyjscia Lua przy kluczu {key}")
        offset += len(prefix)
        colon = raw.find(b":", offset)
        if colon == -1:
            raise ValueError("uszkodzony format dlugosci wyjscia Lua")
        try:
            length = int(raw[offset:colon].decode("ascii"))
        except ValueError as exc:
            raise ValueError("niecalkowity rozmiar wartosci z Lua") from exc
        offset = colon + 1
        if length == -1:
            if not raw.startswith(b"\n", offset):
                raise ValueError("uszkodzony separator wyjscia Lua")
            offset += 1
            continue
        if length < 0 or offset + length >= len(raw) + 1:
            raise ValueError("wartosc dlugosci wyjscia Lua poza buforem")
        val_bytes = raw[offset:offset + length]
        offset += length
        if not raw.startswith(b"\n", offset):
            raise ValueError("brak konca wiersza po wartosci Lua")
        offset += 1
        try:
            out[key] = val_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"wartosc {key} nie jest UTF-8") from exc
    return out, "lua"


def parse_config_lua(config_bytes, *, lua_mode="auto", lua_binary=None):
    """Zwraca (slownik_pol, tryb_parsera). Blad skladni -> ValueError.

    Tryb 'python' nigdy nie wykonuje kodu (statyczna analiza przypisan pol).
    Tryb 'lua' odtwarza 1:1 zachowanie katalogu (dofile) w interpreterze Lua.
    Tryb 'auto' uzywa Lua jesli dostepne, inaczej bezpiecznego parsera Python.
    """
    if lua_mode not in ("auto", "lua", "python"):
        raise ValueError(f"nieznany lua_mode: {lua_mode!r}")
    if lua_mode == "python":
        return _parse_config_python(config_bytes)
    lua_bin = _find_lua_binary(lua_binary)
    if lua_bin is None:
        if lua_mode == "lua":
            raise LuaUnavailableError(
                "nie znaleziono interpretera Lua (podaj --lua-binary lub uzyj --lua-mode python)")
        return _parse_config_python(config_bytes)
    return _parse_config_with_lua(config_bytes, lua_bin)


# --------------------------------------------------------------- reguly katalogu


def _diff_unified_bytes(old_bytes, new_bytes, diff_mode="auto"):
    use_system = diff_mode == "system" or (
        diff_mode == "auto" and shutil.which("diff") is not None)
    if diff_mode not in ("auto", "system", "python"):
        raise ValueError(f"nieznany diff_mode: {diff_mode!r}")
    if use_system:
        if shutil.which("diff") is None:
            raise RuntimeError("polecenie 'diff' niedostepne (uzyj --diff-mode python)")
        with tempfile.TemporaryDirectory(prefix="mpkg-diff-") as tmp:
            old_p = Path(tmp) / "old"
            new_p = Path(tmp) / "new"
            old_p.write_bytes(old_bytes)
            new_p.write_bytes(new_bytes)
            try:
                proc = subprocess.run(
                    ["diff", "-a", "-U20", str(old_p), str(new_p)],
                    capture_output=True, timeout=60,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise RuntimeError(f"blad uruchomienia diff: {exc}") from exc
        if proc.returncode not in (0, 1):
            err = proc.stderr.decode("utf-8", "replace")[:200]
            raise RuntimeError(f"diff rc={proc.returncode}: {err}")
        return proc.stdout.split(b"\n")[2:]

    old_lines = old_bytes.decode("latin-1").splitlines(keepends=True)
    new_lines = new_bytes.decode("latin-1").splitlines(keepends=True)
    diff_lines = list(difflib.unified_diff(
        old_lines, new_lines, fromfile="base", tofile="new", n=20))[2:]
    return [l.encode("latin-1") for l in diff_lines]


def check_contextual_sysdata(new_members, base_members=None, *, diff_mode="auto"):
    """Zwraca liste trafien sysDataSendRequest wg regul katalogu.

    base_members=None oznacza nowy pakiet (sprawdzane cale pliki).
    Dla istniejacego pakietu: diff -a -U20, bez pierwszych 2 linii naglowka i bez
    linii zaczynajacych sie od '-' (zgodnie z tail/grep w CI katalogu).
    """
    findings = []
    names = sorted(new_members)
    if base_members is None:
        for name in names:
            lines = new_members[name].split(b"\n")
            for lineno, line in enumerate(lines, start=1):
                if CONTEXTUAL_TOKEN in line:
                    findings.append({
                        "path": name,
                        "line": lineno,
                        "text": f"{name}:{lineno}: {line.decode('utf-8', 'replace').strip()[:140]}",
                    })
                    if len(findings) >= MAX_FINDINGS:
                        return findings
        return findings

    for name in names:
        new_data = new_members[name]
        if name not in base_members:
            lines = new_data.split(b"\n")
            for lineno, line in enumerate(lines, start=1):
                if CONTEXTUAL_TOKEN in line:
                    findings.append({
                        "path": name,
                        "line": lineno,
                        "text": f"{name} (nowy plik) linia {lineno}: "
                                f"{line.decode('utf-8', 'replace').strip()[:120]}",
                    })
                    if len(findings) >= MAX_FINDINGS:
                        return findings
            continue
        diff_lines = _diff_unified_bytes(base_members[name], new_data, diff_mode)
        for line in diff_lines:
            if line.startswith(b"-"):
                continue
            if CONTEXTUAL_TOKEN in line:
                snippet = line.decode("utf-8", "replace").strip()[:140]
                findings.append({
                    "path": name,
                    "line": None,
                    "text": f"{name} (diff hunk): {snippet}",
                })
                if len(findings) >= MAX_FINDINGS:
                    return findings
    return findings


def _check_conflict(mpackage, author, current_filename, catalog_index):
    if catalog_index is None or not mpackage:
        return []
    if isinstance(catalog_index, dict):
        entries = catalog_index.get("packages") or []
    elif isinstance(catalog_index, list):
        entries = catalog_index
    else:
        return []
    errors = []
    mp_l = mpackage.lower()
    au_l = (author or "").lower()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if current_filename and entry.get("filename") == current_filename:
            continue
        if str(entry.get("mpackage", "")).lower() == mp_l and \
                str(entry.get("author", "")).lower() != au_l:
            errors.append({
                "code": "PACKAGE_NAME_CONFLICT",
                "text": (f"konflikt nazwy mpackage '{mpackage}': w katalogu autor "
                         f"'{entry.get('author')}' (plik {entry.get('filename')}), "
                         f"a ten pakiet ma autora '{author}'"),
            })
    return errors


def validate_package_bytes(pkg_bytes, *, require_created=True,
                           base_pkg_bytes=None, catalog_index=None,
                           current_filename=None, expect_version=None,
                           lua_mode="auto", lua_binary=None, diff_mode="auto",
                           scan_full=False, size_warn_mb=DEFAULT_SIZE_WARN_MB,
                           size_fail_mb=None):
    """Waliduje gotowy bajtowy .mpackage i zwraca slownik wyniku (bez I/O)."""
    errors = []
    warnings = []
    info = {}

    size_bytes = len(pkg_bytes) if isinstance(pkg_bytes, (bytes, bytearray)) else 0
    size_mib = size_bytes / (1024 * 1024)
    info["size_bytes"] = size_bytes
    info["size_mib"] = round(size_mib, 3)
    info["sha256"] = hashlib.sha256(bytes(pkg_bytes)).hexdigest()

    if size_warn_mb is not None and size_mib > size_warn_mb:
        warnings.append({
            "code": "SIZE_LARGE",
            "text": f"paczka ma {size_mib:.2f} MiB (prog ostrzezenia {size_warn_mb} MiB) — "
                    f"katalog nie ma limitu rozmiaru, ale paczka jest ciezka",
        })
    if size_fail_mb is not None and size_mib > size_fail_mb:
        errors.append({
            "code": "SIZE_TOO_LARGE",
            "text": f"paczka ma {size_mib:.2f} MiB, limit zadany przez uzytkownika {size_fail_mb} MiB",
        })

    try:
        members = read_zip_members_safe(pkg_bytes)
    except PackageFormatError as exc:
        errors.append({"code": exc.code, "text": str(exc)})
        return {"ok": False, "errors": errors, "warnings": warnings, "info": info}

    info["files"] = len(members)
    info["uncompressed_bytes"] = sum(len(v) for v in members.values())

    if "config.lua" not in members:
        errors.append({"code": "CONFIG_MISSING", "text": "brak pliku config.lua w paczce"})
        return {"ok": False, "errors": errors, "warnings": warnings, "info": info}

    config_bytes = members["config.lua"]
    config_text = config_bytes.decode("utf-8", "replace")
    missing_by_regex = make_variant.missing_fields(config_text)

    for field in make_variant.REQUIRED_CONFIG_FIELDS:
        if field == "created" and not require_created:
            continue
        regex_ok = field not in missing_by_regex
        grep_ok = (field.encode("ascii") + b" =") in config_bytes
        if not regex_ok and not grep_ok:
            errors.append({
                "code": "CONFIG_MISSING_FIELD",
                "text": f"brak wymaganego pola '{field}' w config.lua",
            })
        elif regex_ok and not grep_ok:
            errors.append({
                "code": "CATALOG_GREP_FORMAT",
                "text": (f"pole '{field}' ma '=' bez spacji przed nim — "
                         f"katalog wymaga literalnie '{field} =' (grep -q)"),
            })

    if not require_created and b"created =" not in config_bytes:
        warnings.append({
            "code": "SOURCE_ASSET_CREATED_DEFERRED",
            "text": "surowy asset bez pola 'created' (uzupelni je wariant przed publikacja)",
        })

    try:
        cfg, parser_mode = parse_config_lua(
            config_bytes, lua_mode=lua_mode, lua_binary=lua_binary)
        info["parser"] = parser_mode
    except LuaUnavailableError as exc:
        errors.append({"code": "LUA_UNAVAILABLE", "text": str(exc)})
        cfg = None
    except ValueError as exc:
        errors.append({"code": "CONFIG_SYNTAX", "text": f"config.lua skladnia/blad Lua: {exc}"})
        cfg = None

    mpackage_val = ""
    author_val = ""
    if cfg is not None:
        mpackage_val = cfg.get("mpackage") or ""
        author_val = cfg.get("author") or ""
        info["mpackage"] = mpackage_val or None
        info["version"] = cfg.get("version")
        info["author"] = author_val or None
        created_val = cfg.get("created")
        if require_created and created_val is not None and created_val != "":
            if not make_variant.CREATED_RE.match(created_val):
                errors.append({
                    "code": "CREATED_FORMAT",
                    "text": (f"nieprawidlowy format created {created_val!r}; oczekiwany "
                             f"YYYY-MM-DDTHH:MM:SS+HH:MM (bez Z)"),
                })
        if expect_version is not None and cfg.get("version") != expect_version:
            errors.append({
                "code": "VERSION_MISMATCH",
                "text": f"version w config.lua = {cfg.get('version')!r}, oczekiwano {expect_version!r}",
            })

    created_line = f'created = "{(cfg or {}).get("created", "")}"'
    sens_created = sync.scan_for_sensitive(created_line)
    if sens_created:
        errors.append({"code": "SENSITIVE_TOKEN",
                       "text": f"wykryto wrazliwy wzorzec w created: {sens_created}"})

    # Skan wzorcow zakazanych i tokenow kontekstowych po plikach (takze binarnych).
    strict_count = 0
    for name in sorted(members):
        for lineno, line in enumerate(members[name].split(b"\n"), start=1):
            if STRICT_PATTERN.search(line):
                strict_count += 1
                if strict_count <= MAX_FINDINGS:
                    errors.append({
                        "code": "STRICT_PATTERN",
                        "text": (f"{name}:{lineno}: dopasowanie os\\.exec|lfs\\.rmdir: "
                                 f"{line.decode('utf-8', 'replace').strip()[:140]}"),
                    })
    if strict_count > MAX_FINDINGS:
        errors.append({
            "code": "STRICT_PATTERN",
            "text": f"... oraz {strict_count - MAX_FINDINGS} kolejnych linii z os.exec/lfs.rmdir",
        })

    if scan_full:
        for name in sorted(members):
            text = members[name].decode("utf-8", "ignore")
            hits = sync.scan_for_sensitive(text)
            if hits:
                errors.append({"code": "SENSITIVE_TOKEN",
                               "text": f"{name}: wrazliwe wzorce {hits}"})

    try:
        if base_pkg_bytes is not None:
            base_members = read_zip_members_safe(base_pkg_bytes)
        else:
            base_members = None
        sysdata_findings = check_contextual_sysdata(
            members, base_members, diff_mode=diff_mode)
        for f in sysdata_findings:
            code = "SYSDATA_NEW" if base_members is None else "SYSDATA_DIFF"
            errors.append({"code": code, "text": f["text"]})
    except PackageFormatError as exc:
        errors.append({"code": "BASE_PACKAGE_INVALID",
                       "text": f"pakiet bazowy do diffa nieczytelny: {exc}"})
    except (RuntimeError, ValueError) as exc:
        errors.append({"code": "SYSDATA_DIFF_FAILED", "text": f"blad analizy diff: {exc}"})

    if not current_filename and mpackage_val:
        current_filename = make_variant.variant_asset_name(mpackage_val)
    errors.extend(_check_conflict(mpackage_val, author_val, current_filename,
                                  catalog_index))

    return {"ok": not errors, "errors": errors, "warnings": warnings, "info": info}


# --------------------------------------------------------------- budowa wariantu


def build_variant_checked(source_asset_bytes, created):
    """Buduje wariant make_variant dwa razy i sprawdza determinizm oraz payload."""
    v1 = make_variant.build_variant(source_asset_bytes, created)
    v2 = make_variant.build_variant(source_asset_bytes, created)
    if v1 != v2:
        raise ValueError("VARIANT_NONDETERMINISTIC: dwie budowy wariantu roznia sie bajtowo")
    try:
        sync._gate_payload_equal(source_asset_bytes, v1)
    except ValueError as exc:
        raise ValueError(f"VARIANT_PAYLOAD_DIFF: {exc}") from exc
    hits = sync.scan_for_sensitive(f'created = "{created}"')
    if hits:
        raise ValueError(f"wykryto wrazliwy wzorzec w linii created: {hits}")
    info = {
        "variant_sha256": hashlib.sha256(v1).hexdigest(),
        "variant_bytes": len(v1),
        "variant_mib": round(len(v1) / (1024 * 1024), 3),
    }
    return v1, info


def load_catalog_index(path=None):
    p = Path(path) if path is not None else DEFAULT_SNAPSHOT_PATH
    if not p.exists():
        if path is not None:
            raise UsageInputError(f"brak pliku indeksu katalogu: {p}")
        return {"packages": []}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise UsageInputError(f"nieczytelny indeks katalogu {p}: {exc}") from exc
    entries = data.get("packages") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        raise UsageInputError(f"indeks katalogu {p} nie zawiera listy packages")
    return data if isinstance(data, dict) else {"packages": data}


# --------------------------------------------------------------- CLI


def _peek_mpackage(pkg_bytes):
    try:
        members = read_zip_members_safe(pkg_bytes)
        cfg = members.get("config.lua", b"")
        m = re.search(rb'^\s*mpackage\s*=\s*["\']([^"\']+)["\']',
                      cfg, re.MULTILINE)
        if m:
            return m.group(1).decode("utf-8", "replace")
    except (PackageFormatError, ValueError):
        pass
    return None


def _fetch_catalog_package_base(filename):
    url = CATALOG_RAW_BASE + urllib.parse.quote(filename)
    try:
        return _http_get_bytes(url, timeout=60), url
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None, url
        raise


def _build_arg_parser():
    p = argparse.ArgumentParser(
        description="Reczny, offline-first walidator .mpackage przed katalogiem Mudlet "
                    "(tylko recznie, nigdy w CI ani jako blokada sync).")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--file", metavar="PATH", help="lokalny plik .mpackage do sprawdzenia")
    group.add_argument("--package", metavar="MPACKAGE",
                       help="dokladna nazwa mpackage z sources.json (jedna paczka naraz)")
    p.add_argument("--from-release", action="store_true",
                   help="pobierz najnowszy release zrodlowy pakietu z --package, zbuduj wariant i waliduj")
    p.add_argument("--source-asset", action="store_true",
                   help="plik z --file jest surowym assetem release bez pola created")
    p.add_argument("--wrap-variant", action="store_true",
                   help="dla --file: najpierw zbuduj wariant z created i waliduj wariant")
    p.add_argument("--created", metavar="ISO",
                   help="wartosc created do --wrap-variant (domyslnie z sources.json)")
    p.add_argument("--sources", default=str(REPO_ROOT / "sources.json"),
                   help="sciezka do sources.json (domyslnie z tego repo)")
    p.add_argument("--base-package", metavar="PATH",
                   help="lokalna paczka bazowa z katalogu do diffa sysDataSendRequest")
    p.add_argument("--catalog-index", metavar="PATH",
                   help="wlasny snapshot mpkg.packages.json (offline)")
    p.add_argument("--no-catalog-check", action="store_true",
                   help="pomin kontrole konfliktu nazwy z indeksem katalogu")
    p.add_argument("--online", action="store_true",
                   help="pobierz swiezy indeks katalogu i paczke bazowa z GitHub (publiczne GET)")
    p.add_argument("--offline", action="store_true",
                   help="wymus lokalny indeks i brak pobierania paczki bazowej z sieci")
    p.add_argument("--expect-version", metavar="VER",
                   help="oczekiwana wartosc pola version w config.lua")
    p.add_argument("--no-version-check", action="store_true",
                   help="przy --from-release nie wymagaj version == tag bez 'v'")
    p.add_argument("--filename", metavar="NAME",
                   help="nazwa pliku docelowego w katalogu (domyslnie <mpackage>.mpackage)")
    p.add_argument("--lua-mode", choices=("auto", "lua", "python"), default="auto",
                   help="parser config.lua: auto / lua (dofile jak w katalogu) / python (bez wykonywania)")
    p.add_argument("--lua-binary", metavar="PATH", help="sciezka do interpretera lua")
    p.add_argument("--diff-mode", choices=("auto", "system", "python"), default="auto",
                   help="silnik diff dla sysDataSendRequest")
    p.add_argument("--scan-full", action="store_true",
                   help="dodatkowo skanuj cala zawartosc pod katem wzorcow prywatnosci")
    p.add_argument("--size-warn-mb", type=float, default=DEFAULT_SIZE_WARN_MB,
                   help="prog ostrzezenia o rozmiarze w MiB (domyslnie 50; 0 wylacza)")
    p.add_argument("--size-fail-mb", type=float, default=None,
                   help="opcjonalny wlasny prog bledu rozmiaru w MiB (domyslnie brak)")
    p.add_argument("--json", action="store_true", help="wynik w formacie JSON na stdout")
    return p


def main(argv=None, *, sources_data=None):
    parser = _build_arg_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)

    try:
        if args.online and args.offline:
            raise UsageInputError("flagi --online i --offline wykluczaja sie")
        if args.from_release and args.file:
            raise UsageInputError("--from-release wymaga --package, nie laczy sie z --file")
        if args.source_asset and args.wrap_variant:
            raise UsageInputError("--source-asset i --wrap-variant sa sprzeczne")
        if args.from_release and (args.source_asset or args.wrap_variant):
            raise UsageInputError(
                "--from-release buduje wariant sam; nie lacz z --source-asset/--wrap-variant")

        entries = sources_data
        if entries is None:
            entries = sync.load_sources(args.sources)
        normalized_sources = []
        for e in entries:
            d = vars(e) if hasattr(e, "__dict__") else dict(e)
            normalized_sources.append(d)

        selected_src = None
        if args.package:
            if not args.from_release:
                raise UsageInputError(
                    "--package wymaga --from-release (dla lokalnego pliku uzyj --file)")
            matches = [e for e in normalized_sources if e["mpackage"] == args.package]
            if not matches:
                available = ", ".join(sorted(e["mpackage"] for e in normalized_sources))
                raise UsageInputError(
                    f"pakiet {args.package!r} nie istnieje w sources.json. Dostepne: {available}")
            selected_src = matches[0]

        if args.created and not args.wrap_variant:
            raise UsageInputError("--created ma sens tylko razem z --wrap-variant")

        variant_info = None
        base_pkg_bytes = None
        if args.base_package:
            bp = Path(args.base_package)
            if not bp.is_file():
                raise UsageInputError(f"brak pliku bazowego: {bp}")
            base_pkg_bytes = bp.read_bytes()

        expect_version = args.expect_version
        mpackage_hint = None
        pkg_bytes = None
        extra_notes = {}

        if args.file:
            fp = Path(args.file)
            if not fp.is_file():
                raise UsageInputError(f"plik nie istnieje: {fp}")
            input_bytes = fp.read_bytes()
            require_created = not args.source_asset
            pkg_to_check = input_bytes

            if args.wrap_variant:
                created_val = args.created
                if not created_val:
                    mp_guess = args.package or _peek_mpackage(input_bytes)
                    cand = [e for e in normalized_sources if e["mpackage"] == mp_guess]
                    if cand:
                        created_val = cand[0]["created"]
                if not created_val:
                    raise UsageInputError(
                        "brak wartosci --created dla --wrap-variant (ani w sources.json)")
                pkg_to_check, variant_info = build_variant_checked(input_bytes, created_val)
                require_created = True
                extra_notes["wrapped_from"] = fp.name
            elif args.source_asset:
                extra_notes["mode"] = "raw_source_asset"

            pkg_bytes = pkg_to_check
            mpackage_hint = _peek_mpackage(pkg_bytes)

            # Domyslnie 100% offline: bazowy diff tylko gdy --base-package lub --online.
            if args.online and base_pkg_bytes is None:
                filename_for_url = args.filename or (
                    make_variant.variant_asset_name(mpackage_hint) if mpackage_hint
                    else fp.name)
                try:
                    base_pkg_bytes, _ = _fetch_catalog_package_base(filename_for_url)
                except (urllib.error.URLError, OSError) as exc:
                    extra_notes["base_fetch_warning"] = f"nie udalo sie pobrac bazy: {exc}"

            catalog_index = None
            if not args.no_catalog_check:
                if args.online:
                    raw_idx = _http_get_bytes(_cache_busted(CATALOG_INDEX_URL), timeout=60)
                    catalog_index = json.loads(raw_idx.decode("utf-8"))
                else:
                    catalog_index = load_catalog_index(args.catalog_index)
            target_filename = args.filename or (
                make_variant.variant_asset_name(mpackage_hint) if mpackage_hint else fp.name)

        else:
            # --package --from-release (pojedynczy pakiet z sources.json)
            mpackage_hint = selected_src["mpackage"]
            target_filename = args.filename or make_variant.variant_asset_name(mpackage_hint)
            api_url = f"{GITHUB_API_BASE}/repos/{selected_src['source_repo']}/releases/latest"
            try:
                latest = _http_get_json(api_url, timeout=30)
            except urllib.error.HTTPError as exc:
                raise UsageInputError(f"API GitHub zwrocilo HTTP {exc.code} dla {api_url}") from exc
            asset_url = None
            for asset in latest.get("assets", []):
                if asset.get("name") == selected_src["asset"]:
                    asset_url = asset.get("browser_download_url")
                    break
            if not asset_url:
                raise UsageInputError(
                    f"brak asseta {selected_src['asset']} w release {latest.get('tag_name')}")
            try:
                source_bytes = _http_get_bytes(asset_url, timeout=120)
                pkg_bytes, variant_info = build_variant_checked(
                    source_bytes, selected_src["created"])
            except urllib.error.HTTPError as exc:
                raise UsageInputError(f"pobranie assetu zwrocilo HTTP {exc.code}") from exc
            except ValueError as exc:
                raise UsageInputError(f"blad budowy wariantu: {exc}") from exc

            require_created = True
            if not args.no_version_check and expect_version is None:
                expect_version = sync.version_from_tag(str(latest.get("tag_name", "")))
            extra_notes["source_repo"] = selected_src["source_repo"]
            extra_notes["tag"] = latest.get("tag_name")
            extra_notes["asset_url"] = asset_url

            if base_pkg_bytes is None and not args.offline:
                try:
                    base_pkg_bytes, _ = _fetch_catalog_package_base(target_filename)
                    extra_notes["base_lookup"] = (
                        "znaleziono paczke bazowa w katalogu" if base_pkg_bytes is not None
                        else "brak paczki bazowej w katalogu (nowy pakiet)")
                except (urllib.error.URLError, OSError) as exc:
                    extra_notes["base_fetch_warning"] = (
                        f"nie udalo sie pobrac bazy ({exc}); sprawdzono trybem nowego pakietu")

            catalog_index = None
            if not args.no_catalog_check:
                if args.offline:
                    catalog_index = load_catalog_index(args.catalog_index)
                else:
                    try:
                        raw_idx = _http_get_bytes(_cache_busted(CATALOG_INDEX_URL), timeout=60)
                        catalog_index = json.loads(raw_idx.decode("utf-8"))
                    except (urllib.error.URLError, OSError, ValueError) as exc:
                        catalog_index = load_catalog_index(args.catalog_index)
                        extra_notes["index_warning"] = (
                            f"nie udalo sie pobrac swiezego indeksu ({exc}); uzyto lokalnego snapshotu")

        size_warn = args.size_warn_mb if args.size_warn_mb and args.size_warn_mb > 0 else None
        result = validate_package_bytes(
            pkg_bytes,
            require_created=require_created,
            base_pkg_bytes=base_pkg_bytes,
            catalog_index=catalog_index,
            current_filename=target_filename,
            expect_version=expect_version,
            lua_mode=args.lua_mode,
            lua_binary=args.lua_binary,
            diff_mode=args.diff_mode,
            scan_full=args.scan_full,
            size_warn_mb=size_warn,
            size_fail_mb=args.size_fail_mb,
        )
        if variant_info is not None:
            result["info"]["variant"] = variant_info
        result["info"]["notes"] = extra_notes
        result["target_filename"] = target_filename

    except UsageInputError as exc:
        if args.json:
            sys.stdout.write(json.dumps({"ok": False, "usage_error": str(exc)},
                                        ensure_ascii=False) + "\n")
        else:
            sys.stderr.write(f"Blad wejscia/uzycia: {exc}\n")
        return 2
    except (OSError, urllib.error.URLError, json.JSONDecodeError, ValueError) as exc:
        if args.json:
            sys.stdout.write(json.dumps({"ok": False, "io_error": str(exc)},
                                        ensure_ascii=False) + "\n")
        else:
            sys.stderr.write(f"Blad IO/danych: {exc}\n")
        return 2

    if args.json:
        sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    else:
        status = "PASS (brak bledow katalogu)" if result["ok"] else "FAIL"
        sys.stdout.write(f"{status} — {result.get('target_filename', '')}\n")
        inf = result.get("info", {})
        sys.stdout.write(
            f"mpackage={inf.get('mpackage')} version={inf.get('version')} "
            f"author={inf.get('author')} parser={inf.get('parser')} "
            f"files={inf.get('files')} rozmiar={inf.get('size_mib')} MiB\n")
        var = inf.get("variant")
        if var:
            sys.stdout.write(
                f"wariant: sha256={var['variant_sha256']} rozmiar={var['variant_mib']} MiB\n")
        for w in result["warnings"]:
            sys.stdout.write(f"  [OSTRZEZENIE] {w['code']}: {w['text']}\n")
        for e in result["errors"]:
            sys.stdout.write(f"  [BLAD] {e['code']}: {e['text']}\n")

    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
