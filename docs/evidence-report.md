---
description: Kanoniczny kontrakt capability registry, dowodów wykonania i raportu evidence dla ipbox-wizard-ai.
doc_id: contract.capability-evidence
type: contract
status: active
rigor: strict
owners: [repository-maintainers]
verification: Uruchom make full na czystej rewizji, sprawdź reports/evidence-report.json (schema capability-evidence/1, evidence_status COMPLETE, release_admissible true), następnie potwierdź, że raport nie zawiera sekretów, a negatywne przypadki z tests/unit/test_capability_evidence.py przechodzą.
upstream: [AGENTS.md, Makefile, docs/testing.md, tests/llm/models.py]
downstream: [README.md, docs/testing.md, CHANGELOG.md]
review_triggers: [zmiana schematu raportu, zmiana capability registry, zmiana polityki aktywacji suite, zmiana bramki make full]
---

# Raport pokrycia możliwości i dowodów ewaluacji

## Co to jest

`scripts/evidence/` jest jednym kanonicznym mechanizmem, który odpowiada na cztery
niezależne pytania:

1. **jaka funkcjonalność** jest deklarowana jako pokryta (capability registry);
2. **czy producer dowodu rzeczywiście wykonał testy** (JUnit + exit code);
3. **czy dowód jest wiarygodny i związany z tą rewizją** (provenance, identity);
4. **czy dana suite jest aktywną bramką** i który milestone jest osiągnięty.

Mechanizm nie zastępuje bramek: rozszerza je o raport. `make full` pozostaje
kanonicznym właścicielem lokalnej walidacji.

## Uruchomienie

```bash
make full
```

`make full` wykonuje `test`, `verify` i `evidence`. W jednym wywołaniu `make`
powstaje jeden izolowany katalog `reports/evidence/<run-id>/`, do którego każdy
producer zapisuje artefakt i receipt. `make evidence` uruchamiane osobno nie ma
artefaktów z tej samej rewizji i kończy się błędem — to celowe zachowanie
fail-closed.

Wynik:

- `reports/evidence/<run-id>/evidence-report.json` — **autorytatywny** raport tego runu;
- `reports/evidence/<run-id>/evidence-report.md` — autorytatywne podsumowanie;
- `reports/evidence-report.json` i `.md` — kopie wygody, oznaczone
  `run.convenience_copy=true`, nigdy nie są dowodem, jeżeli nie wskazują
  bieżącego runu.

`make quality` zaczyna od `evidence-reset`, a `begin` ponownie usuwa kopie
wygody. Nieudany przebieg — także taki, który zatrzyma się na statycznych
bramkach przed `begin` — nie pozostawia starego raportu udającego bieżący wynik.

Samodzielne komendy diagnostyczne:

```bash
python -m scripts.evidence inventory
python -m scripts.evidence inventory --json
```

## Format raportu

`schema_version = "capability-evidence/1"`. Najważniejsze pola:

| Pole | Znaczenie |
|---|---|
| `evidence_status` | `COMPLETE`, `INCOMPLETE`, `INVALID`, `BLOCKED`, `FAIL` |
| `release_admissible` | czy raport może wejść do wydania |
| `run.run_id` | identyfikator jednego wykonania |
| `run.started_at`, `run.finished_at` | rzeczywisty zakres wykonania |
| `run.identity` | commit SHA, tree SHA, dirty, digest źródeł, liczba plików |
| `run.identity_after` | tożsamość po zakończeniu producentów |
| `run.source_stable_during_run` | czy źródła nie zmieniły się w trakcie |
| `run.identity.worktree_matches_commit` | czy bajty worktree równają się drzewu HEAD |
| `run.authoritative_report_path` | ścieżka autorytatywnego raportu w katalogu runu |
| `run.convenience_copy` | kopia wygody, nieautorytatywna |
| `run.clean_tree_proven` | czy czystość drzewa jest pozytywnie potwierdzona (Git `dirty=false`) |
| `run.external_cassette_tree` | czy playback użył drzewa kaset poza checkoutem |
| `run.execution_mode` | `local_unit`, `offline_replay`, `mixed_offline`, `UNKNOWN` |
| `matrix` | oczekiwane i zaobserwowane wykonania playbacku |
| `matrix.cassette_root`, `matrix.cassette_set_digest` | drzewo kaset i digest jego bajtów; digest jest weryfikowany przeciwko markerowi `_generation.yaml` (jedna zidentyfikowana generacja, #14) |
| `execution_inventory` | oczekiwane i zaobserwowane ID unit/free oraz dozwolone skipy LLM |
| `capabilities[]` | wymiary per capability, deklarowane i zaobserwowane rodzaje dowodu |
| `suites[]` | aktywacja, kompletność i milestone'y |
| `cost` | koszt zaakceptowanych kaset i jawne wyłączenia |
| `claim_boundaries` | czego raport nie twierdzi |
| `unresolved_gates` | bramki i integracje niewdrożone |
| `blocking_problems` | konkretne problemy blokujące |
| `artifacts[]` | ścieżka, producer, SHA-256 i rozmiar |

## Wymiary

Wymiary są rozdzielone, ponieważ jeden status nie może jednocześnie opisywać
zastosowania, pokrycia, wykonania, wiarygodności, aktywacji i zgodności.

| Wymiar | Wartości |
|---|---|
| applicability | `APPLICABLE`, `NOT_APPLICABLE`, `UNKNOWN` |
| coverage | `DIRECT`, `PARTIAL`, `NONE`, `UNKNOWN` |
| execution | `PASS`, `FAIL`, `SKIPPED`, `NOT_RUN`, `BLOCKED`, `UNKNOWN` |
| evidence kind | `UNIT`, `CONTRACT`, `MOCK`, `REPLAY`, `LIVE` |
| provenance | `VERIFIED`, `UNKNOWN`, `INVALID` |
| activation | `ACTIVE`, `NOT_ACTIVE`, `PENDING_APPROVAL` |
| compatibility | `CURRENT`, `STALE`, `UNKNOWN`, `INCOMPATIBLE` |

Stan niepotwierdzony (`SKIPPED`, `NOT_RUN`, `BLOCKED`, `UNKNOWN`, `NONE`) oraz
capability nieaktywne wymagają jawnego `reason`. `NOT_APPLICABLE` wymaga
`applicability_reason`. Walidator raportu odrzuca raport bez uzasadnienia.

## Znaczenie statusów raportu

- `COMPLETE` — wszystkie aktywne, wymagane suite są kompletne i przeszły, źródła
  były stabilne, brak problemów blokujących, a drzewo kaset jest związane
  digestem.
- `INCOMPLETE` — brakuje wymaganego dowodu, testu, modelu lub rewizja jest
  `STALE`/`INCOMPATIBLE`.
- `INVALID` — artefakt został zmieniony, receipt należy do innego runu, źródła
  zmieniły się w trakcie albo producer nie dostarczył dowodu.
- `BLOCKED` — wymagana macierz jest niekompletna lub wystąpił błąd kolekcji.
- `FAIL` — wymagany test lub producer zakończył się błędem.

`COMPLETE` nie jest globalnym „PASS” ukrywającym problemy: raport zawsze wymienia
`blocking_problems` i `unresolved_gates`. `release_admissible` dodatkowo wymaga
`compatibility = CURRENT`, pozytywnie potwierdzonego czystego drzewa Git
(`dirty=false`) i domyślnego drzewa kaset w checkoutcie. Uruchomienie na systemie
plików bez Git ma `dirty=null` i dlatego nigdy nie jest dopuszczone do wydania.

## Kontrakt producenta

Każda wymagana bramka ma jeden kanoniczny kontrakt w
`scripts/evidence/contracts.py`: nazwę, wymagany początek argv, wymagane
argumenty i wymagane artefakty.

- `unit-tests` — `python -m pytest tests/unit`, `--junitxml`,
  **dokładnie jeden** `--cov=python_helper` i **dokładnie jeden**
  `--cov-fail-under=90`; opcja `--cov` bez wartości, pusta albo dodatkowy cel
  coverage jest odrzucana; `unit.junit.xml`;
- `free-suite` — `python -m pytest tests`, `--junitxml`, `free-suite.junit.xml`;
- `cassette-policy` — `python scripts/check_cassette_policy.py`;
- `vcr-precommit` — `python scripts/vcr_precommit.py --all-models`;
- `benchmark-report` — `python scripts/benchmark_report.py`, `benchmark-summary.json`;
- `playback-all` — `scripts/verify_all_models.sh`, `playback-manifest.json`.

Receipt o nazwie wymaganej bramki, ale z komendą `true`, innym zakresem, flagą
selekcji pytest (`-k`, `-x`, `--deselect=…`), nieznaną opcją, `--no-cov`,
`--run-llm` albo `--vcr-mode` jest odrzucany. Opcje `--junitxml` i `--output`
muszą wskazywać dokładnie zadeklarowany artefakt w katalogu runu (ścieżki
względne są liczone od wybranego rootu). Producent Python działa wyłącznie pod
interpreterem wrappera, a ścieżka absolutna `…/python3.x` jest normalizowana
spójnie z nazwą `python`. Nakładki `bash`/`sh` są odrzucane; skrypt playbacku
jest wykonywany bezpośrednio jako plik wykonywalny i musi być **dokładnie**
kanonicznym plikiem `scripts/verify_all_models.sh` w wybranym rootcie; ścieżka
spoza rootu, zagnieżdżony katalog (np. `reports/…`), symlink pliku i symlink
katalogu nadrzędnego są odrzucane,
a walidowana i wykonywana reprezentacja komendy są takie same. Manifest playbacku
jest czytany wyłącznie wtedy, gdy receipt `playback-all` go deklaruje.

## Kompletność

Kompletność wynika z kanonicznych oczekiwań, nie z plików obecnych w katalogu:

- modele: `BENCHMARK_MODELS` z `tests/llm/models.py` **wybranego rootu**;
- scenariusze: `meta.id` z `tests/llm/scenarios/*.yaml` wybranego rootu;
- testy unit i free: niezależna kolekcja `pytest --collect-only` (wszystkie
  warianty parametryzacji), uruchamiana bez dziedziczenia `PYTEST_ADDOPTS` i bez
  flag selekcji; nie liczniki z dostarczonego artefaktu;
- baseline `deterministic.unit` wymaga również kompletnego i przechodzącego
  free-suite, nie tylko unit;
- oczekiwana macierz: `modele × scenariusze`;
- pojedynczy brakujący wariant parametryzacji oznacza niekompletność;
- w free-suite dozwolone są wyłącznie 46 skipów testów LLM; każdy inny skip
  oznacza niekompletność;
- każdy wymagany test musi być obecny, wykonany i zaliczony;
- artefakty nie mogą być symlinkami ani twardymi linkami; alias między
  producentami jest odrzucany;
- `skipped` nie jest `passed`;
- duplikat testu, błąd kolekcji, pusty raport i zerowa liczba testów są
  odrzucane;
- exit code producenta jest nadrzędny wobec pozornie zielonego XML.

368 plików kaset nie oznacza 368 wykonanych testów. Raport liczy wykonania
playbacku, nie pliki.

Każdy wpis manifestu playbacku zawiera SHA-256 i rozmiar swojego JUnit, a manifest
zawiera `cassette_root` i `cassette_set_digest`. Agregator ponownie liczy digest
drzewa kaset i odrzuca podmienioną kasetę, podmieniony JUnit, ponownie użyty plik
wyniku oraz brakującą macierz.

## Tożsamość źródła

`run.identity.worktree_matches_commit` jest liczone przez ponowne wyliczenie
identyfikatorów blobów z **surowych bajtów** worktree i porównanie z drzewem
`HEAD`, a nie przez `git status`. Dzięki temu `assume-unchanged`,
`skip-worktree`, filtry clean/smudge, nazwy plików z newline i brak tracked pliku
nie mogą ukryć zmiany źródła. Wydanie wymaga `worktree_matches_commit=true`
zarówno dla runu, jak i dla bieżącego checkoutu oraz dla **każdego** producenta
(`run.producer_tree_proven`).

## Suite activation policy

- `deterministic.unit` — `ACTIVE`, wymagana;
- `llm.replay.decision_protocol` — `ACTIVE`, wymagana, macierz 8 × 46;
- `security.adversarial` (#11), `document.extraction` (#16), `agent.workflow` (#17) — `NOT_ACTIVE`;
  publikacja generacji kaset (#14) jest dostarczona jako capability
  `llm.recording.publication` wewnątrz `deterministic.unit`, a szersza, osobna
  suite publikacji pozostaje `NOT_ACTIVE` (precedens jak dla #15);
- `tax.mutation` (#15), `llm.reliability` (#18) — `PENDING_APPROVAL`.
  Ograniczona kampania mutacji z #15 jest zaimplementowana wewnątrz
  `deterministic.unit` jako capability `tax.reference.mutation_testing`;
  osobna, szersza suite mutacyjna pozostaje niezaakceptowana.

Suite nieaktywna nie jest zaliczona: raport pokazuje `complete=false` i zerowe
wykonania. Suite aktywna bez zaimplementowanego adaptera ewaluacji jest
niekompletna i blokuje wydanie. Aktywacja nowej suite wymagającej realnych
nagrań wymaga osobnej zgody kosztowej i kompletnego, kwalifikowanego baseline.

Wydanie (`release_admissible=true`) wymaga dodatkowo, aby wszystkie wymagane
milestone'y suite aktywnych były `ACHIEVED`; samo zadeklarowanie milestone'u nie
wystarcza.

## Milestone'y

Milestone'y są raportowane osobno, każdy z własnym dowodem:

- `INFRASTRUCTURE_READY` — producenci dostarczyli poprawne artefakty;
- `CAPABILITY_EVALUATED` — wszystkie **zaimplementowane** capability suite wykonane
  bezpośrednio, a zbiór nie jest pusty; capability oznaczone `not_implemented`
  są wyłączone i mają właściciela;
- `REGRESSION_BASELINE_ACCEPTED` — kompletna macierz z zweryfikowanym provenance;
- `RELIABILITY_EVALUATED` — właściciel #18; w tym raporcie `PENDING_APPROVAL`.

Wydanie wymaga **wszystkich** milestone'ów zadeklarowanych jako wymagane przez
politykę danej suite, nie listy zaszytej w agregatorze. Zmiana polityki zmienia
bramkę wydania.

## Granice zaufania

Hash dowodzi, że artefakt jest tym, który wskazano, oraz że wiąże się z tym samym
run id, commitem, drzewem i digestem źródeł. **Nie** jest podpisem zaufanego
buildera ani kryptograficzną atestacją. Lokalnie wygenerowany raport nie jest
niezależną atestacją CI.

Raport nigdy nie twierdzi, że:

- replay historyczny jest aktualną jakością modelu na żywo;
- test jednostkowy jest agentowym E2E;
- mock jest wywołaniem modelu;
- wewnętrzny oracle Pythona jest niezależnym oraklem podatkowym;
- suma kosztów zaakceptowanych kaset jest pełnym kosztem wszystkich prób;
- replay przez API certyfikuje zewnętrzne platformy agentowe.

## Właściciele przyszłych dowodów

| Issue | Producer |
|---|---|
| #11 | Security boundary i adversarial intake |
| #12 | **Dostarczone**: niezmienne provenance nagrania (`llm.recording.provenance.durable`) z rozdzieloną rewalidacją offline wewnątrz `deterministic.unit` |
| #13 | **Dostarczone**: HTTP admission i trwały attempt ledger (`llm.recording.attempt_accounting.durable`) wewnątrz `deterministic.unit` |
| #14 | **Dostarczone**: transakcyjna publikacja generacji i promotion receipts (`llm.recording.publication`) wewnątrz `deterministic.unit`; osobna suite pozostaje NOT_ACTIVE |
| #15 | **Dostarczone**: niezależny corpus referencyjny (`tax.reference.independent_oracle`) i bounded kampania mutacji (`tax.reference.mutation_testing`) wewnątrz `deterministic.unit` |
| #16 | Document extraction corpus i grader |
| #17 | Agent traces i workflow grader |
| #18 | Live trials, statystyka i drift |

Pozostałe capability są oznaczone `not_implemented=true`, `coverage=NONE`,
`execution=NOT_RUN` i mają `future_owner_issue`. Nie są zastępowane pozornymi
producentami.

## Obsługa błędów

- Brak lub pusty artefakt → błąd agregacji, brak raportu.
- Run jest jednorazowy: po `finish` nie można ponownie otworzyć, dopisać
  receiptu ani wydłużyć okna wykonania. `finish` odmawia, dopóki istnieje
  aktywa producenta (lease), a producent odmawia zapisu po finalizacji.
- `reset --root` czyści kopie wygody wybranego checkoutu; `--output` nie może
  nadpisać raportu autorytatywnego w katalogu runu.
- Cykl życia runu jest serializowany blokadą POSIX; lease producenta jest
  tworzony atomowo, duplikat nazwy producenta i ponowne użycie istniejącego
  receiptu są odrzucane, a finalizacja jest publikowana wewnątrz blokady.
- Wszystkie wejścia dowodowe (metadane runu, receipts, artefakty, manifest i
  JUnit playbacku) przechodzą przez **jedną** rejestrację rozwiązanych ścieżek
  i inodów; kolizja właścicieli jest odrzucana, także dla aliasów leksykalnych
  typu `./x` vs `x`.
- Porzucony lease producenta nie jest automatycznie zwalniany: finalizacja
  pozostaje zablokowana, dopóki nie zostanie użyty nowy run.
- Producent nie może zadeklarować jako artefaktu stanu runu (`run.json`,
  `identity-after.json`, `receipts/`, `producer-leases/`, `.lifecycle.lock`);
  ochrona działa na znormalizowanej ścieżce, więc `./run.json` też jest
  odrzucany przed jakimkolwiek usunięciem.
- Środowisko producenta jest czyszczone z `BASH_ENV`, `ENV`, `PYTHONPATH`,
  `PYTHONHOME`, `PYTHONSTARTUP`, `LD_PRELOAD`, `LD_LIBRARY_PATH`, `SHELLOPTS`,
  `BASHOPTS`, `CDPATH`, eksportowanych funkcji `BASH_FUNC_*` i `GIT_*`.
  Playback używa jawnego `$PYTHON` ustawionego na interpreter wrappera.
- Kolekcja testów, tożsamość Git i producenci używają jednej polityki
  oczyszczonego środowiska.
- Ewaluacja innego checkoutu (`--root` różny od checkoutu verifyera) nie jest
  dopuszczona do wydania: `is_cross_checkout` porównuje rozwiązane rooty
  bezwarunkowo, `build_report` go używa, a raport ma
  `run.cross_checkout=true` i `release_admissible=false`. Wyjątek dla
  fixture'ów syntetycznych istnieje wyłącznie w testach.
- Run zapisuje `run.root`; `run_producer`, `finish_run` i `build_report`
  wymagają dokładnie tego samego, rozwiązanego rootu, więc producenci i
  agregacja nie mogą działać na różnych checkoutach tego samego commita.
- `executed_argv` każdego producenta musi być dokładnie rekonstruowalnym,
  kanonicznym poleceniem (interpreter, moduł, argumenty, zaufany bash), a nie
  tylko zgodnym `argv`.
- Kanoniczne wejścia evidence uruchamiają się **zewnętrznym** launchererem
  `env -i` z minimalnym `PATH`, `HOME`, `LANG` i `PYTHONNOUSERSITE=1`;
  interpreter ustawia jawnie `EVIDENCE_PYTHON` (Make) lub runner CI.
  Checker jest wywoływany tym samym launchererem w CI; nie ma znacznika
  środowiskowego, który mógłby wyłączyć sanityzację.
- Granica zaufania zaczyna się od OS, zainstalowanego interpretera i
  zależności — to warunek wdrożeniowy, nie dowód w repozytorium. Repozytorium
  nie implementuje podpisanej atestacji interpretera.
- Playback jest wykonywany przez zaufany, absolutny `/bin/bash` (lub
  `/usr/bin/bash`) i zapisuje `executed_argv`; walidacja wymaga dokładnie tego
  polecenia. Tożsamość Git używa zaufanego, absolutnego `/usr/bin/git`
  (lub `/bin/git`).
- `PATH` producenta to wyłącznie katalog interpretera oraz `/usr/bin:/bin`;
  `PYTHONNOUSERSITE=1` blokuje user-site, a katalog bieżący pozostaje
  importowalny dla `-m`.
- Metadane runu muszą mieć dokładnie jeden link; ten sam artefakt nie może być
  przypisany do dwóch producentów.
- `scripts/check_evidence_release.py` nie ufa samym trzem polom JSON: ponownie
  agreguje wskazany run, weryfikuje artefakty, czystość drzewa i zgodność z HEAD.
- Kolekcja testów ignoruje tekst ostrzeżeń pytest (wymaga istniejącego pliku
  modułu) i nie dziedziczy wtyczki ostrzeżeń.
- Zadeklarowane wyjścia producenta są usuwane przed uruchomieniem, więc stary
  plik nie może zostać zaliczony jako świeży wynik.
- Producent działa w środowisku bez instrumentacji coverage harnessu testowego.
- Zmieniony artefakt, obcy run id, zmiana źródeł → `INVALID` i blokada wydania.
- Niezerowy exit code → `FAIL`, niezależnie od XML.
- Kompletność poniżej oczekiwań → `INCOMPLETE` albo `BLOCKED`.
- Raport nie zawiera sekretów; walidator odrzuca raport, w którym pojawi się
  wartość `OPENROUTER_API_KEY`.
- Ścieżki artefaktów nie mogą wyjść poza katalog runu.

## Przykład

Poniższy fragment jest **przykładowy** i nie pochodzi z rzeczywistego przebiegu:

```json
{
  "schema_version": "capability-evidence/1",
  "evidence_status": "COMPLETE",
  "release_admissible": true,
  "matrix": {"expected_executions": 368, "observed_executions": 368, "complete": true}
}
```

Rzeczywisty raport znajduje się w `reports/evidence-report.json` po `make full`.
