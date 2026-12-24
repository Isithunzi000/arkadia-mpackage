# arkadia-mpackage

Publikacja pakietow Mudlet (kalendarze Arkadii, pasek kalendarza, Truwer) na
[packages.mudlet.org](https://packages.mudlet.org) metoda **trusted publishing**
(OIDC z GitHub Actions, bez zadnych tokenow w repo).

## Jak to dziala

1. Workflow `sync-publish.yml` (uruchamiany recznie: **Actions -> sync-publish
   -> Run workflow**) sprawdza najnowsze release'y repozytoriow zrodlowych
   z listy w `sources.json`.
2. Gdy pojawi sie nowa wersja, workflow pobiera pakiet `.mpackage`, doklada
   pole `created` do `config.lua` (wymog serwisu) i sklada deterministyczny
   wariant (kazda przebudowa daje identyczny SHA-256).
3. Wariant trafia do release'u tego repozytorium, a nastepnie workflow
   publikuje go w serwisie packages.mudlet.org (OIDC; serwis otwiera PR,
   ktory przechodzi ich walidacje, review i auto-merge).
4. Stan postepu zapisywany jest w `state.json` — ponowne uruchomienie bez
   nowych wersji nic nie zmienia (idempotentnosc), a przerwany run wznawia
   sie od ostatniego zakonczonego kroku.

Repozytoria zrodlowe **nie sa modyfikowane w zaden sposob** — sync czyta
wylacznie ich publiczne release'y.

## Pliki

- `sources.json` — lista skanowanych repozytoriow zrodlowych (mpackage,
  repo, nazwa asseta, stala data `created`).
- `state.json` — stan etapow per pakiet (aktualizowany przez workflow).
- `scripts/` — logika synca oraz reczny walidator (Python, wylacznie biblioteka standardowa).
- `data/catalog_index_snapshot.json` — lokalny snapshot indeksu katalogu do offline
  kontroli konfliktow nazw (tylko odczyt).
- `tests/` — zestaw testow (unittest, stdlib):

  ```sh
  python3 -m unittest discover -s tests -t . -v
  ```

## Reczne uruchomienie

Zakladka **Actions** -> workflow **sync-publish** -> **Run workflow**.
Opcjonalny input `package` ogranicza run do jednego pakietu (np. `ishtar_cal`)
— przydatne do ponowienia samej publikacji.

## Reczny walidator .mpackage przed katalogiem (tylko lokalnie)

Skrypt `scripts/validate_mpackage_local.py` sprawdza paczke pod katem regul
walidacji PR na `Mudlet/mudlet-package-repository` przed wyslaniem zgloszenia.

Zasady dzialania:
- Uruchamiany **wylacznie recznie**. Nie jest podpiety pod zaden workflow CI,
  nie jest czescia `sync.py` / `make_variant.py` i niczego nie blokuje.
- **Nie zapisuje** `state.json`, `sources.json` ani zadnych innych plikow repo
  (poza wypisaniem wyniku na ekran). Niczego nie publikuje i nie tworzy PR.
- Uzywa wylacznie biblioteki standardowej Pythona 3 i publicznych zapytan GET
  (bez tokenow i bez naglowkow uwierzytelniania).
- Dla `--file` bez `--online` dziala **w 100% offline**: indeks konfliktow bierze
  z `data/catalog_index_snapshot.json`, a paczke bazowa do diffa tylko z opcji
  `--base-package`. Bez paczki bazowej token `sysDataSendRequest` jest traktowany
  konserwatywnie jak w nowym pakiecie (blad).

Co sprawdza (odwzorowanie `validate-mpackage.yml` z katalogu):
- poprawnosc ZIP, brak dowiazan i plikow specjalnych, bezpieczne sciezki, brak
  duplikatow wpisow; skanowanie tresci nie zalezy od bitow praw katalogow;
- wymagane pola `config.lua` — zarowno regex jak i literalny `grep "pole ="`
  katalogu (wykrywa pulapke `mpackage="x"` bez spacji przed `=`);
- skladnia `config.lua` oraz wartosci `mpackage`/`author` i format `created`;
- wzorzec bezwzglednie zakazany `os\.exec|lfs\.rmdir` (takze w binariach i w
  komentarzach — tak samo robi `grep -a` w katalogu);
- `sysDataSendRequest`: w nowym pakiecie zakazany wszedzie, w aktualizacji
  sprawdzany w diffie `-U20` (bez linii usunietych `-`) albo w nowych plikach;
- konflikt nazwy `mpackage` z innym autorem w indeksie katalogu (pominiecie
  wpisu o docelowej nazwie pliku, jak w CI katalogu);
- przy `--from-release` dodatkowo determinizm wariantu, zgodnosc bajtowa plikow
  poza `config.lua` z assetem zrodlowym oraz `version` == tag release bez `v`.

Przyklady (z katalogu root repozytorium):

```sh
# 1. Sprawdzenie konkretnego lokalnego pliku .mpackage (offline):
python3 scripts/validate_mpackage_local.py --file /sciezka/do/pakiet.mpackage

# 2. Surowy asset z release (jeszcze bez created) — sprawdzenie zrodla lub wariantu:
python3 scripts/validate_mpackage_local.py --file pakiet.mpackage --source-asset
python3 scripts/validate_mpackage_local.py --file pakiet.mpackage --wrap-variant --created 2026-12-24T06:50:15+00:00

# 3. Jeden konkretny pakiet z sources.json: pobierz najnowszy release, zbuduj
#    wariant i sprawdz wraz z diffem do paczki bazowej z katalogu:
python3 scripts/validate_mpackage_local.py --package arkadia_mudlet_arksylab --from-release

# 4. Calkowicie offline (indeks lokalny, bez pobierania paczki bazowej), wynik JSON:
python3 scripts/validate_mpackage_local.py --package arkadia_mudlet_arksylab --from-release --offline --json
```

Kody wyjscia: `0` = brak bledow walidacji, `1` = znalezione bledy (lista z kodami
i numerami linii), `2` = blad uzycia, pliku lub pobierania danych.

Parser `config.lua`:
- domyslnie `--lua-mode auto` (uzywa `lua` jesli zainstalowany, inaczej wbudowany
  statyczny parser Pythona);
- `--lua-mode lua` odtwarza w katalogu dokladnie `dofile` przez interpreter Lua
  (np. `lua5.1` lub wlasna binarka `--lua-binary`), ale **wykonuje kod Lua z
  paczki** — uzywaj tylko dla zaufanych paczek;
- `--lua-mode python` nigdy nie wykonuje kodu Lua — parsuje wylacznie stale
  przypisania pol i przy nietypowym skrypcie odpowiada bledem (fail-closed).

Flaga `--online` pobiera swiezy indeks i paczke bazowa bezposrednio z katalogu.
Lokalny plik `data/catalog_index_snapshot.json` mozna odswiezyc recznie z publicznego
`packages/mpkg.packages.json` galezi `main` katalogu Mudlet.
