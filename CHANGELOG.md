# Changelog

## 0.8.0 — 20 grudnia 2026

### Transakcyjna publikacja generacji kaset VCR (#14)

- Kolekcja pod `VCR_CASSETTES_ROOT` jest publikowana jako jedna zidentyfikowana generacja: nowy plik `_generation.yaml` wiąże stabilny `generation_id` (SHA-256 nad digestem zawartości, generacją bazową, flagą kompletności i rodzajem publikacji), digest wszystkich materiałów (łącznie z orphanami) oraz dowód publikacji. Publikacja `FIRST`/`SINGLE_MODEL`/`WHOLE_MATRIX`/`ADOPT` ma jeden punkt commit: atomowy replace markera.
- Kandydaci są stage'owane poza accepted root (`tests/llm/vcr/.vcr-publication/staging/...`, gitignorowane; nadpisywalne przez `VCR_STAGING_ROOT`). Nagranie pojedynczej odpowiedzi, refresh metadata i pełny refresh macierzy nigdy nie piszą bezpośrednio do accepted root; przerwany refresh zostawia accepted collection nietkniętą, a staging jest odtwarzalny (resume).
- Promocja wymaga: potwierdzonego writer locka (`flock` na nigdy niepodmienianym pliku z kontrolą inode), braku nierozwiązanych przerwanych promocji dla tego roota, zgodności `base_generation_id` z identyfikatorem bazowym zapisanym przez staged work (staged snapshot nigdy nie jest publikowany na nowszej generacji — stale-base jest odrzucana typed błędem), ponownego wyliczenia digestu kandydata po walidacji (wykrycie podmiany TOCTOU), ponownej weryfikacji zainstalowanego drzewa przed flipem markera i kanonicznej walidacji widoku kandydata. No-op refreshu (kandydat identyczny bajtowo z przyjętą generacją, której marker nadal odpowiada drzewu) nie tworzy nowej generacji ani nie przepisuje plików; sama zmiana `validated_at` nie jest zmianą materiałową. Przerwana rewalidacja w fazie promocji może pozostawić accepted tree w stanie wymagającym recovery — stan jest zawsze jawny (`scripts/vcr_publication.py status`).
- Protokół promocji jest odzyskiwalny: pełny plan undo (replace/add/remove z kopiami rollback tworzonymi w fazie planowania) jest trwały przed pierwszą mutacją accepted roota; journal JSONL w katalogu `journals/` rejestruje stan STAGED → PROMOTING → COMMITTED, każdy zastosowany move, zdarzenie `plan_complete` (także dla planów zerowych) oraz digest generacji bazowej; przerwanie przed commit wycofuje zaplanowane kroki i weryfikuje odtworzenie przeciwko digestowi bazowemu (`scripts/vcr_publication.py recover`), a przerwanie po commicie — po pozytywnej weryfikacji drzewa — rekonstruuje pełny receipt dla generacji aktualnej, starsze generacje raportując jako historię. Recovery działa pod tym samym writer lockiem, nigdy nie zgaduje wyniku commitu i nigdy nie usuwa evidence odtwarzalności; negatywna weryfikacja rollbacku to jawne `recovery_required`.
- Czytelnicy (policy, `verify_all_models.sh`, evidence) trzymają wspólny reader lock (flock w trybie współdzielonym) i weryfikują marker przeciwko rzeczywistemu digestowi: zmieszane drzewo, treść bez markera, marker bez treści i niekompletna generacja są jawnym typed non-acceptance, nigdy „accepted”. Playback w `verify_all_models.sh` wiąże dowód z generacją (marker przed i po odczycie + `accepted_generation_id` w playback-manifest, egzekwowane przez agregator evidence), więc części z różnych generacji nie są raportowane jako jeden wynik.
- `Cassette.save` i `CassetteManifest.save` używają unikalnych plików tymczasowych (PID + UUID) — współbieżni writerzy nie mogą wzajemnie obciąć pliku `.tmp`; staged manifest jest aktualizowany pod per-model lockiem z ponownym wczytaniem, więc admitted writes nie giną.
- Integracja entrypointów: `record_model.py` nagrywa do stagingu (seed z accepted z odrzuceniem wpisów bez kasety), publikuje kompletny kandydat po kanonicznej walidacji i raportuje `staged_candidate_cost` oraz `disposition=published|staged_not_published` osobno od accepted; nowe flagi offline maintenance `--discard-staged-scenario` i `--restart-staging` nie wymagają klucza API. `refresh_vcr_metadata.py` stage'uje per operację, waliduje kandydata i promuje; `--model` to jedno-modelowa, `--all-models` to jedna whole-matrix publikacja. `migrate_vcr_provenance.py` publikuje przez ten sam mechanizm.
- Rozliczenia (#13 bez zmian architektury): rollback kolekcji nigdy nie dotyka attempt ledger; koszt staged kaset jest liczony w `paid_cost_since`; resume staged nagrania nie wykonuje nowego transportu. Publikacja workflow pozostaje public-safe allowlistą — staging, journal i rejected diagnostics nie są artefaktami.
- Kapability `llm.recording.publication` jest dostarczona wewnątrz `deterministic.unit` (regresje V1–V8: pozytywne kontrolki, staging failures, odrzucenia kandydatów, współbieżność procesowa, przerwania subprocess na granicach commit, rozliczenia, tożsamość czytelników, kompatybilność git-free i `VCR_CASSETTES_ROOT`); osobna suite pozostaje NOT_ACTIVE jak w precedensie #15.
- Ograniczenia (jawne): protokół single-writer na jednym lokalnym filesystem dla współpracujących entrypointów; bez gwarancji power-loss durability, distributed filesystem i ochrony przed dowolną manipulacją zaufanego operatora; staged candidate nigdy nie jest accepted, a częściowa macierz nigdy nie jest release-admissible.
- Zakres: bez płatnych wywołań, bez zmiany silnika podatkowego, bez redesignu provenance (#12), ledgera (#13) ani raportu dowodów (#19); macierz 368 kaset zwalidowana offline i opublikowana jako nowa generacja przez nowy mechanizm.

## 0.7.0 — 16 grudnia 2026

### Provider response admission i trwały attempt ledger (#13)

#### Korekcyjny cykl review (F01–F08, R5-F01–F03)

- Authority locka: `lockId` wymagany dla każdego istniejącego scope (marker + treść `ledger.lock`), weryfikowany po `flock`, także przez `summary` i discovery; podmieniony lock dzieli wartości z markerem; historyczne scope bez `lockId` są nieobsługiwanym formatem legacy (fail-closed, bez niejawnej migracji). Stwierdzone ograniczenie: brak ochrony przed celowym przepisaniem całej historii przez zaufanego operatora.
- R7 (niezależne review): koszt klasyfikowany przez ledger jako UNKNOWN nigdy nie wraca jako dopuszczalna odpowiedź — odpowiedź jest odrzucana przed publikacją kasety (z zachowaniem unresolved i zsanityzowanego rejected evidence); `summary` raportuje `incomplete_outcomes` (znany koszt bez terminal outcome); atrybucja scenariusza jest propagowana przez rzeczywisty runner (`scenario_id` per-call, nie tylko mutowalny stan klienta).
- Wspólny kontrakt `reason_kind` unresolved (generic / unknown_cost / ambiguous_transport / cost_conflict / outcome_conflict) współdzielony przez wszystkie ścieżki zapisu i replay; replay nie nadaje już siły konfliktu zwykłemu unknown cost ani nie odrzuca ambiguous_transport.
- Każda mutująca reconciliacja wymaga kwalifikowanego DEAD ownera w porównywalnym process view: rekord ownera zawiera PID namespace (`/proc/self/ns/pid`); obcy namespace, host i legacy rekordy bez `ns` są zawsze UNKNOWN/FOREIGN — brak PID nigdy nie dowodzi śmierci.
- `resume` waliduje marker/header/limits/sequence/digest i wszystkie transitions pod lockiem przed zwróceniem handle; `summary`/`unresolved_scopes` czytają pod tym samym lockiem z shape-check head; tożsamość locka i journalu potwierdzana po inode także po uzyskaniu flock.
- Orkiestracja: jawna autoryzacja NEW (`LLM_BUDGET_SCOPE_ID` + `LLM_BUDGET_NEW=1`) lub RESUME; timestamp nigdy nie jest autoryzacją budżetu; inwentarz scenariuszy zamiast liczenia plików; konfigurowany `VCR_CASSETTES_ROOT`; truthful reporting rozróżniający known spend / not-inspected / unavailable / unresolved.
- Fakturowana odmowa (refusal) zachowuje znany koszt w ledgerze i zostawia zsanityzowany rejected-attempt record (redakcja body, powód tylko jako digest) bez akceptowanej kasety.
- Workflow uploaduje wyłącznie public-safe allowlistę (sanitized accounting summary + evidence run); operacyjne journal i rejected diagnostics nie są publikowane.
- Kanoniczna offline revalidation odświeżyła 368 bloków validation bez zmian surowej odpowiedzi, `recorded_at`, kosztu ani request identity.


- Zamknięto obejście odmowy: odpowiedź HTTP 200 z poprawnym JSON w `message.content` i niepustym `message.refusal` była wcześniej akceptowana. Teraz jawna odmowa blokuje akceptację, a tekst odmowy nie jest utrwalany (diagnostyka przez skrócony digest).
- Malformed payloady (brak/pusty/zły `choices`, nie-obiektowy `choice`/`message`) dają kontrolowany `ProviderResponseError` zamiast przypadkowego `AttributeError`/`KeyError`/`TypeError`. Null/pusty `refusal` pozostaje brakiem odmowy.
- Dodano trwały ledger fizycznych prób (`tests/llm/attempt_ledger.py`): każda próba transportowa otrzymuje trwały `attempt_id` przed wysłaniem, a znany koszt jest rozliczany przed parserem, błędem HTTP i odrzuceniem.
- Koszt ZERO / KNOWN_NONZERO / UNKNOWN jest niezależny od wyniku wykonania; UNKNOWN blokuje kolejne płatne wywołania w scope do jawnego reconciliation. Sprzeczne rozliczenie tego samego `attempt_id` staje się `unresolved`, zamiast podwójnie liczyć.
- Budget scope jest jawny (`LLM_BUDGET_SCOPE_ID` / `LLM_RECORDING_STARTED_AT`) i współdzielony przez `record_all_models.sh`, `record_model.py` i procesy potomne; admission i zapis odbywają się pod blokadą POSIX, a nie na podstawie mtime.
- Regresja cross-process: płatny błąd HTTP przed utworzeniem `LLMResponse` pozostaje rozliczony w kolejnym procesie i blokuje dalsze requesty; UNKNOWN również blokuje; pozostały budżet nadal dopuszcza request.
- Retry są rozliczane osobno, bez podwójnego liczenia reprezentacji accepted/rejected; awaria zapisu ledgera fail-closed, corrupt state odrzucany.
- Zachowano pełną macierz VCR 8 × 46 = 368 kaset bez zmian surowej odpowiedzi, kosztu, `recorded_at` ani provenance; `llm.recording.attempt_accounting.durable` jest teraz `DIRECT` w raporcie dowodów.
- Utwardzono zakres budżetu: jawny `LLM_BUDGET_SCOPE_ID`; nowy scope wymaga `LLM_BUDGET_NEW=1`, a sam identyfikator oznacza RESUME i brak historii jest twardym błędem — retry/resume nie resetuje budżetu.
- Reconciliation wymaga referencji `operator:<token>`, nie obniża znanego kosztu i nie dotyczy prób in-flight; ledger waliduje schema, przejścia i kwoty jako `Decimal`, a brak kosztu nie jest zerem.
- Retry ograniczono do 429/503/ConnectTimeout z ograniczonym `Retry-After`; read timeout i zerwane połączenie pozostają `UNKNOWN`. Diagnostyka odmowy to wyłącznie digest.
- Utwardzono scope: `NEW` wiąże marker z nagłówkiem `ledgerId`; `RESUME` wymaga zgodnej historii i nie traktuje jej braku jako zerowego spendu. Storage jest walidowany (właściciel, uprawnienia, brak symlinków).
- Reconciliation wymaga `LLM_RECONCILE_AUTHORITY` zgodnego z `operator:<token>`, nie obniża znanego kosztu i nie dotyczy aktywnej próby; znany koszt pozostaje widoczny także przy konflikcie outcome.
- Transport: redirecty 3xx są odrzucane bez follow-up POST; klient z kluczem API bez ledgera jest odrzucany; `Retry-After` ograniczony.
- Orkiestracja: scope tworzony dokładnie raz (`--init-scope-only`), dzieci wznawiają; workflow nie resetuje budżetu przy rerunie i nie publikuje operacyjnego ledgera.
- Domknięto kontrakt: historia ledgera jest weryfikowana przy każdym dostępie (otwarty handle po utracie dziennika fail-closed), właściciel próby ma jawną klasyfikację ACTIVE/DEAD/UNKNOWN/FOREIGN, a syntetyczny transport wymaga wstrzykniętego fake'a. Ledger używa kanonicznego `transport_identity` #12.
- Zakres: bez płatnych wywołań, bez zmiany silnika podatkowego, bez implementacji #14/#18.

## 0.6.0 — 16 grudnia 2026

### Niezmienne provenance nagrań VCR i rozdzielona rewalidacja offline (#12)

- Ujawniono i odtworzono lukę: `scripts/refresh_vcr_metadata.py` przepisywał `request_hash` istniejącej odpowiedzi. Zmiana promptu, schematu, profilu albo transportu mogła oznaczyć starą odpowiedź jako nagranie requestu, którego model nigdy nie otrzymał, a pre-commit przechodził. Reprodukcja na izolowanej kopii 46 kaset: po zmianie systemowego promptu 46/46 otrzymało nowy `request_hash` przy niezmienionej odpowiedzi, koszcie i `recorded_at`.
- Wprowadzono kontrakt kasety `cassette/v2` z trzema rozdzielonymi blokami: niezmienny `meta` (fakty nagrania), niezmienny `recording` (provenance) i odtwarzany `validation` (walidacja offline).
- Dodano kanoniczny właściciel tożsamości (`tests/llm/vcr/provenance.py`) z rozdzielonymi domenowo tożsamościami: specyfikacja requestu (`spec_hash`, historyczny `request_hash` bez zmian bajtowych), kanoniczny payload transportowy (`transport_payload_hash`) i dokładnie zapisana odpowiedź (`response_content_sha256`). Hash transportu nie jest hashem bajtów HTTP; surowe body HTTP nie jest przechowywane.
- Recorder wiąże tożsamość z payloadem faktycznie przekazanym do transportu (`TransportAttempt`) i odrzuca nagranie, gdy materialny payload zmienił się w drodze do klienta.
- `scripts/refresh_vcr_metadata.py` odtwarza wyłącznie `validation` i `parsed_response`; nie może zmienić `recording`, `recorded_at`, kosztu, `request_id`, modeli ani surowej odpowiedzi. Zmieniony request daje jawny `historical-only`, a niespójny zapis jest odrzucany.
- Bramka exact-request wymaga `provenance_status=VERIFIED`, zgodnego zapisanego hasha odpowiedzi i `compatibility=exact-request`; `historical-only` i `UNKNOWN` nigdy nie są liczone jako bieżące nagranie.
- Migracja 368 historycznych kaset: `scripts/audit_vcr_legacy_provenance.py` odtwarza tożsamość requestu własnym kodem każdej generacji (PR #2: 322/322, PR #4: 368/368, PR #8: 368/368), a `scripts/migrate_vcr_provenance.py` wiąże starą tożsamość z nową w trybie dry-run/staging, z inwentarzem maszynowym, bez częściowych zapisów i idempotentnie. Wynik: 368/368 `VERIFIED`, 368/368 exact-request, 0 zmian surowej odpowiedzi, kosztu, `recorded_at` i `request_id`.
- `scripts/benchmark_report.py` raportuje rzeczywiste provenance (`verified`, `unknown`, `invalid`, `exact-request`, `historical-only`, `blocking`) i blokuje kompletność przy jakimkolwiek nagraniu niekwalifikowanym.
- Capability `llm.recording.provenance.durable` jest zaimplementowane wewnątrz `deterministic.unit` z konkretnymi testami; `llm.recording.attempt_accounting.durable` pozostaje własnością #13.
- Granica zaufania: `VERIFIED` oznacza, że zapisana tożsamość requestu jest odtwarzalna z własnej rewizji generacji nagrania. To nie jest atestacja providera ani dowód bieżącego zachowania modelu; historyczne nagrania pozostają dowodem protokołu offline, nie świeżej oceny live.
- Zakres: bez wywołań płatnych, bez zmiany silnika podatkowego, bez zmiany macierzy 8 × 46 i bez implementacji #13/#14.

Najważniejsze zmiany w kolejnych wydaniach projektu. Changelog opisuje możliwości produktu i istotne zmiany kontraktu, a nie historię wszystkich commitów.

## 0.5.2 — 15 grudnia 2026

### Korekta źródła MF_LINEAR_CURRENT

- Poprzedni adres `https://www.gov.pl/web/finanse/podatek-liniowy` przekierowuje na stronę główną Gov.pl i nie zawiera treści o opodatkowaniu liniowym. Wpis `MF_LINEAR_CURRENT` wskazuje teraz zweryfikowany artykuł MF: `https://podatki.gov.pl/podatki-firmowe/pit/informacje-podstawowe/co-jest-opodatkowane/opodatkowanie-podatkiem-liniowym` (HTTP 200 bez przekierowań; tytuł „Opodatkowanie podatkiem liniowym”; treść potwierdza stawkę 19% oraz preferencję IP Box 5%).
- Zakres twierdzeń bez zmian: stawka liniowa 19% (art. 30c ustawy o PIT) dla lat 2019–2026 objętych silnikiem; źródło informacyjne MF nie zastępuje podstawy prawnej.
- Zmiana wyłącznie dokumentacyjna: bez zmian silnika, wartości oczekiwanych, katalogu mutacji i kaset.

## 0.5.1 — 15 grudnia 2026

### Poprawka kontraktu dowodów po przeglądzie wydania (#15)

- Corpus: wejście REF08 wyrównane z własnym wyprowadzeniem (`ikze=15611.41`, nadwyżka 0,01 zł); REF04/REF07 deklarują jawną niezależność od roku; rejestr źródeł jest zamrożony i dokładnie zsynchronizowany z listą źródeł w `docs/historical-tax-rules.md`.
- Walidator: tylko SURVIVED obowiązkowego mutanta blokuje akceptację; `NOT_RUN`, brak wyniku, `INVALID` i `INFRASTRUCTURE_ERROR` nigdy nie dają `COMPLETE`; SURVIVED opcjonalnego (M13) wymaga spójnego, zaliczonego przebiegu testu wykrywającego w zmutowanym workspace i nie może zawierać raportów obcych węzłów.
- Runner: manifest workspace jest wyprowadzany z inwentarza tożsamości (jedno odczytanie bajtów: digest, hashe plików, OID blobów Git), zbiór plików jest porównywany w obie strony, dowiązania symboliczne są odrzucane przed kopiowaniem, a kopia powstaje dokładnie z manifestu; `PYTEST_*` jest usuwane z podprocesu wykrywającego.
- Dokumentacja: działający link do opodatkowania liniowego (`https://www.gov.pl/web/finanse/podatek-liniowy`, HTTP 200).
- Bramki: `make full` → `COMPLETE`, `release_admissible=true`, 368/368 playback, 12/12 obowiązkowych mutantów, pokrycie 91,21%, 796 testów; hosted CI zielone; niezależny review PR zatwierdził zmiany.

## 0.5.0 — 15 grudnia 2026

### Niezależny corpus referencyjny i kampania mutacji (#15)

- Dodano zamrożony, niezależny corpus referencyjny (`tests/fixtures/reference_corpus.py`): czysty moduł danych bez importu silnika, z case ID, rokiem i formą opodatkowania, syntetycznymi danymi, założeniami, krokami wyprowadzenia, polityką zaokrąglania, oczekiwanymi kwotami i STOP/REVIEW oraz źródłami oznaczonymi jako `YEAR_SPECIFIC_LAW`, `SYNTHETIC_POLICY` albo `INTERNAL_SPECIFICATION`.
- Dodano testy wykonawcze corpusu (`tests/unit/test_independent_reference_corpus.py`) z kontrolami negatywnymi niezależności: oczekiwania nigdy nie pochodzą z `compute_reference()`, produkcyjnych helperów ani snapshotów; celowo zafałszowana wartość finansowa, klasyfikacja albo STOP jest wykrywana.
- Dodano testy niezmienników i granic (`tests/unit/test_tax_reference_invariants.py`): zachowanie groszy, rozłączna alokacja, granice NEXUS 0–1, podwójne odliczenia ZUS/zdrowotnej, UNKNOWN-vs-zero, limity IKZE/zdrowotnej per rok 2019–2026 z dokładnością do grosza, granice progu skali, zaokrąglenia half-up i fail-closed walidację.
- Dodano kanoniczną, offline'ową kampanię mutacji (`scripts/mutation/`): zamrożony katalog 12 domenowych mutantów (M01–M12), izolowane jednorazowe kopie drzewa, proof-of-exercise zmienionego źródła, klasyfikację `KILLED`/`SURVIVED`/`INVALID`/`INFRASTRUCTURE_ERROR` (błędy składni, importu i infrastruktury nigdy nie są killem), bajtową weryfikację nietknięcia drzewa współdzielonego i rozliczenie workspace.
- Kampania jest wykonywana realnie w bramce `deterministic.unit` (`tests/unit/test_mutation_campaign.py::test_mandatory_mutation_catalog_is_substantively_killed`); artefakt `reports/mutation/mutation-campaign.json` (`mutation-campaign/1`) wiąże baseline (commit/tree SHA, SHA-256 plików), digest katalogu, komendy, wynik baseline, zastosowanie mutacji, wykrytą asercję i rozliczenie workspace.
- Dodano fail-closed walidator artefaktu (`scripts/mutation/validate.py`): przelicza digesty rekordów i werdykt, odrzuca wyniki z innej rewizji, zmienione rekordy, duplikaty mutantów, niekompletny katalog oraz wyniki zwykłych testów jednostkowych udające kampanię.
- Capability `tax.reference.independent_oracle` i `tax.reference.mutation_testing` są zaimplementowane wewnątrz `deterministic.unit` (konkretny dowód: powiązane testy w JUnit producenta); suite `tax.mutation` pozostaje `PENDING_APPROVAL` dla szerszej, osobnej kampanii.
- Dokumentacja: `docs/testing.md` (odtwarzanie corpusu i kampanii, znaczenie substancyjnego killa, model zaufania, granice), `docs/evidence-report.md` (właściciele dowodów), README (status integracji #15).

## 0.4.1 — 13 grudnia 2026

### Poprawka walidacji paczki bez Git

- Tożsamość źródła w trybie filesystem ignoruje lokalne artefakty coverage (`.coverage`, `.coverage.*`, `coverage.xml`), więc rozpakowana paczka wydania przechodzi `make full` do statusu `COMPLETE` (nadal nie jest release-admissible bez Git, zgodnie z kontraktem).
- Dodano regresję potwierdzającą, że pliki coverage nie zmieniają digestu ani liczby plików źródłowych.

## 0.4 — 12 grudnia 2026

### Raport pokrycia możliwości i dowodów ewaluacji

- Dodano kanoniczny capability registry (`scripts/evidence/registry.py`) wiążący identyfikatory funkcjonalności z konkretnymi testami, scenariuszami, typem dowodu, ograniczeniami i właścicielem przyszłej integracji.
- Dodano raport `reports/evidence-report.json` (`capability-evidence/1`) oraz podsumowanie `reports/evidence-report.md`, generowane przez `make full`.
- Rozdzielono wymiary: applicability, coverage, execution, evidence kind, provenance, activation i compatibility. Stany niepotwierdzone wymagają jawnego uzasadnienia.
- Raport wiąże dowody z run id, commit SHA, tree SHA, stanem dirty i digestem źródeł obejmującym także istotne pliki nieśledzone; zmiana źródeł w trakcie unieważnia dowód.
- Kompletność jest wyliczana z kanonicznych oczekiwań (`BENCHMARK_MODELS` × scenariusze), a nie z obecnych plików. Duplikaty, skipy, błędy kolekcji, puste raporty i niezerowe exit code są odrzucane.
- `verify_all_models.sh` zapisuje osobny JUnit per model oraz manifest playbacku; Deterministic CI publikuje te artefakty bez nowych uprawnień i bez sekretów.
- Dodano politykę aktywacji suite z osobnymi milestone'ami `INFRASTRUCTURE_READY`, `CAPABILITY_EVALUATED`, `REGRESSION_BASELINE_ACCEPTED` i `RELIABILITY_EVALUATED`.
- Przyszłe integracje (#11–#18) są jawnie oznaczone jako niewdrożone z właścicielem; raport nie tworzy pozornych producentów.
- Historyczny replay pozostaje odróżniony od live evaluation, mock od wywołania modelu, a test jednostkowy od agentowego E2E.
- Każdy JUnit playbacku jest związany z manifestem przez SHA-256 i rozmiar; drzewo kaset ma własny `cassette_set_digest`, więc podmiana kasety, JUnit albo ponowne użycie jednego wyniku dla dwóch modeli unieważnia dowód.
- Zadeklarowane wyjścia producenta są usuwane przed uruchomieniem, więc exit code 0 bez zapisania świeżego artefaktu nie może zaliczyć starego pliku.
- Wydanie wymaga pozytywnie potwierdzonego czystego drzewa Git (`dirty=false`) i domyślnego drzewa kaset w checkoutcie; uruchomienie bez Git nigdy nie jest dopuszczone do wydania.
- Agregacja jest uporządkowana po obu producentach (`evidence: test verify`), więc `make -j full` nie może uruchomić raportu przed ich zakończeniem.
- Wprowadzono kanoniczne kontrakty producentów: receipt wymaganej bramki musi pochodzić z właściwej komendy, z właściwym zakresem i wymaganymi artefaktami; `true`, zły zakres lub flaga selekcji pytest są odrzucane.
- Tożsamość źródła porównuje bajty worktree z drzewem `HEAD`, więc `assume-unchanged`, `skip-worktree` i brak tracked pliku nie ukrywają zmiany; wydanie wymaga dodatniego potwierdzenia zgodności.
- Oczekiwana liczba wykonanych testów pochodzi z niezależnej kolekcji pytest, a nie z dostarczonego raportu; brak pojedynczego wariantu parametryzacji lub niedozwolony skip blokuje kompletność.
- Wszystkie odczyty artefaktów przechodzą przez jedną kontrolę ścieżek; symlinki i twarde aliasy są odrzucane, a manifest playbacku musi być zadeklarowany przez receipt.
- Rozdzielono dowody deklarowane od zaobserwowanych oraz lokalną integralność kaset od trwałego provenance/attempt ledger; te ostatnie pozostają jawnie niewdrożone (#12/#13).
- Milestone'y uczestniczą w decyzji o wydaniu, a aktywna suite bez adaptera ewaluacji jest niekompletna.
- Raport autorytatywny jest zapisywany w katalogu runu; kopia wygody jest kasowana na starcie i nigdy nie jest dowodem nieudanego przebiegu.
- Walidacja podsumowania benchmarku wykrywa duplikaty modeli, błędne liczniki, osierocone wpisy, niepoprawny koszt i duplikaty kluczy JSON.
- `make quality` zaczyna od `evidence-reset`, więc awaria statycznych bramek nie pozostawia starej kopii raportu.
- Tożsamość źródła porównuje surowe bajty worktree z blobami `HEAD`, bez filtrów Git i z obsługą nazw plików zawierających newline.
- Niezależna kolekcja testów nie dziedziczy `PYTEST_ADDOPTS`; baseline unit wymaga także kompletnego free-suite.
- Kontrakty producentów wymagają `--output` dla raportu benchmarku, zakazują `--cassette-root` i dołączonych flag selekcji pytest oraz wymagają tego samego interpretera Pythona.
- Walidacja JUnit wykrywa niezgodne liczniki zagnieżdżonych suite i nie-ASCII liczby; brak wymaganego artefaktu producenta kończy się kodem błędu.
- Raport autorytatywny ma `convenience_copy=false`, a kopia wygody `true`; ścieżki są liczone względem wybranego rootu.
- Kontrakt unit wymaga progu coverage, a producenci odrzucają `--no-cov`, `--run-llm`, `--vcr-mode` i nieznane opcje; `--junitxml`/`--output` muszą wskazywać zadeklarowany artefakt.
- Producent Python działa wyłącznie pod interpreterem wrappera; `PATH` jest przygotowany tak, by `python` w skryptach wskazywał ten sam interpreter.
- Metadane runu, receipts i artefakty są odczytywane przez jedną kontrolę ścieżek; symlinki, twarde linki i aliasy między producentami są odrzucane.
- Tożsamość źródła porównuje także typ obiektu Git i bit wykonywalny, więc zmiana trybu pliku nie jest „czysta”.
- Wydanie wymaga milestone'ów zadeklarowanych przez politykę suite, a nie listy zaszytej w agregatorze.
- Zakończony run jest terminalny: nie można go ponownie otworzyć, dopisać receiptu ani wydłużyć okna.
- Niepoprawne wiersze benchmarku nie są sumowane do kosztu; raport oznacza koszt jako niedostępny.
- Deterministic CI na Pythonie 3.13 uruchamia pełny cykl evidence i wymaga `release_admissible=true` dla dokładnego HEAD.
- Kontrakt unit wymaga dokładnie jednego efektywnego progu `--cov-fail-under=90`; duplikaty i alternatywne progi są odrzucane.
- Absolutna ścieżka interpretera (`…/python3.x`) jest normalizowana spójnie z `python`, a realpath nadal musi wskazywać interpreter wrappera.
- Ścieżki wyjściowe producenta są liczone od wybranego rootu, a `EVIDENCE_RUN_DIR`/`EVIDENCE_RUN_ID` są przekazywane do skryptów playbacku.
- Run ma leasing aktywnych producentów; `finish` czeka na ich brak i odmawia finalizacji z otwartym lease.
- `reset --root` działa na wybranym checkoutcie, a `--output` nie może nadpisać raportu autorytatywnego.
- Kolekcja testów ignoruje ostrzeżenia pytest i wymaga istniejącego pliku modułu; przepełnienie kosztu oznacza koszt niedostępny i blokuje wydanie.
- Kontrakt unit wymaga dokładnie jednego celu coverage (`--cov=python_helper`); dodatkowe cele coverage są odrzucane.
- Nakładki `bash`/`sh` nie mogą udawać producenta Python; skrypt playbacku jest wykonywany bezpośrednio, a walidacja i wykonanie używają tej samej reprezentacji komendy.
- Wydanie wymaga potwierdzenia zgodności worktree z commitem na granicy każdego producenta.
- Cykl życia runu jest serializowany blokadą POSIX, lease jest tworzony atomowo, a duplikat producenta jest odrzucany.
- Ten sam artefakt nie może należeć do dwóch producentów; metadane runu muszą mieć jeden link.
- Checker wydania ponownie agreguje wskazany run i weryfikuje artefakty, czystość drzewa oraz HEAD zamiast ufać samym polom JSON.
- Opcja `--cov` bez wartości, pusta albo dodatkowy cel coverage jest odrzucana; wymagany jest dokładnie jeden `--cov=python_helper`.
- Skrypt playbacku musi być dokładnie kanonicznym plikiem w wybranym rootcie; ścieżka spoza rootu jest odrzucana także przy walidacji receiptu.
- Receipt jest odczytywany przez tę samą kontrolę metadanych co run (symlink i twardy link odrzucone), a ponowne użycie istniejącego receiptu jest zabronione.
- Finalizacja publikuje marker wewnątrz blokady cyklu życia; kolizja ścieżek między receipts a manifestem playbacku jest odrzucana.
- Koszt przekraczający zakres `float` jest oznaczany jako niedostępny zamiast powodować wyjątek; checker odrzuca niepoprawne kształty JSON.
- Skrypt playbacku musi być dokładnie kanonicznym `scripts/verify_all_models.sh`; zagnieżdżone katalogi i symlinki są odrzucane.
- Wszystkie wejścia dowodowe korzystają z jednej rejestracji ścieżek i inodów, co wykrywa aliasy leksykalne i kolizje z metadanymi runu.
- Porzucony lease producenta blokuje finalizację (fail-closed) zamiast być automatycznie zwalniany po martwym PID.
- Inventory modeli jest ładowany z wybranego rootu, więc `--root` wskazujący inny checkout nie jest oceniany względem modeli bieżącego checkoutu.
- Skrypt playbacku odrzuca także symlink katalogu nadrzędnego, a producent nie może zadeklarować jako artefaktu stanu runu (`run.json`, receipts, leases, lock).
- Środowisko producenta usuwa `BASH_ENV`, `PYTHONPATH`, `LD_PRELOAD` i pokrewne zmienne; dowód z innego checkoutu nie jest dopuszczany do wydania.
- Opcja `--output` musi wystąpić dokładnie raz z dołączoną, niepustą wartością; zduplikowane lub puste wystąpienia są odrzucane.
- Ochrona stanu runu działa na znormalizowanej ścieżce, więc `./run.json` również jest odrzucany przed usunięciem.
- Środowisko usuwa eksportowane funkcje `BASH_FUNC_*` i `GIT_*`; playback używa jawnego `$PYTHON` wskazującego interpreter wrappera.
- Kolekcja testów i tożsamość Git korzystają z tej samej polityki oczyszczonego środowiska co producenci.
- Cross-checkout authority jest bezwarunkowe poza testami: dowód z innego checkoutu nigdy nie jest release-admissible.
- Playback używa zaufanego absolutnego bash, a tożsamość Git zaufanego absolutnego git; raport zapisuje `executed_argv` i weryfikuje je.
- PATH producenta ogranicza się do katalogu interpretera i `/usr/bin:/bin`; `PYTHONNOUSERSITE=1` blokuje user-site.
- Run zapisuje `run.root`, a produkcja, finalizacja i agregacja wymagają tego samego rozwiązanego rootu; dowód z innego checkoutu tego samego commita jest odrzucany.
- `executed_argv` musi dokładnie odpowiadać rekonstruowalnemu kanonicznemu poleceniu (interpreter, moduł, argumenty, zaufany bash).
- Kanoniczny CLI evidence i checker startują zewnętrznym `env -i` z minimalnym PATH/HOME/LANG i `PYTHONNOUSERSITE=1`; interpreter wybiera jawny `EVIDENCE_PYTHON` lub runner CI.
- Usunięto możliwy do podrobienia znacznik `EVIDENCE_SANITIZED`; sanityzacja jest egzekwowana przez zewnętrzny launcher, a test behawioralny potwierdza blokadę `sitecustomize` z wrogiego `PYTHONPATH`.
- Zaufany OS, interpreter i zależności pozostają jawnym warunkiem wdrożeniowym, nie dowodem w repozytorium.
- Wszystkie autorytatywne operacje Git używają `--no-replace-objects`; `git replace` nie może podstawić innego drzewa pod recenzowany SHA.
- Zachowano obowiązującą macierz 8 × 46, bramkę offline i dotychczasowe statusy `COVERED_DIRECTLY`/`COVERED_PARTIALLY`/`NOT_COVERED`.

## 0.3 — 4 sierpnia 2026

### Instrukcje agentów, dokumentacja i bezpieczeństwo CI

- Przebudowano `AGENTS.md` w kompaktowy router dla profilu safety-critical, rozdzielający analizę rozliczenia, rozwój repozytorium i audyt read-only oraz kierujący do kanonicznych właścicieli kontraktów.
- Dodano osobne, zarządzane zgodnie z AFDS procedury analizy dokumentów podatnika i rozwoju repozytorium, z jawnym ownership, weryfikacją, bezpiecznym zatrzymaniem i wpływem zmian.
- Integrację `ci-cd-architect`, `afds-doc-writer` i `agents-md-architect` przypięto do niezmiennej rewizji upstream; Deterministic CI potwierdza jej SHA i uruchamia oryginalne upstreamowe validatory AGENTS.md oraz AFDS na ocenianym drzewie.
- Polityka GitHub Actions jest wykonywana z zewnętrznej, przypiętej rewizji `ai-skills`; lokalna kopia służy wyłącznie jako mirror diagnostyczny i musi być identyczna bajtowo z zaufanym źródłem.
- GitHub Actions korzystają z pełnych SHA akcji, konkretnych obrazów runnerów, minimalnych uprawnień i checkoutu bez utrwalania poświadczeń; workflow pull requestu nie może odczytywać sekretów.
- Dodano wykonywalną politykę workflow, statyczny skan bezpieczeństwa, audyt podatności zależności runtime oraz regresje chroniące pin upstream, izolację validatorów i wymagany kontrakt zależności.
- Uporządkowano lokalne bramki `make quality`, `make test`, `make verify` i `make full`; płatny benchmark pozostaje oddzielony od bezpłatnej walidacji i wymaga jawnego potwierdzenia oraz limitów kosztu.
- Dokumentację benchmarku utrzymano neutralnie względem providerów: szczegóły modeli pozostają we wspólnej macierzy i kanonicznym rejestrze, bez osobnego przewodnika dla jednej rodziny.

### Poprawność podatkowa

- Bieżąca strata z działalności kompensuje dochód IP opodatkowany zwykłą stawką (poza preferencją 5%); niewykorzystana część straty nie pomniejsza niezależnych dochodów ze skali (`extra_income_scale`).
- Wszystkie odliczenia (ZUS, IKZE, darowizny, ulgi, termomodernizacja) działają wyłącznie na nieujemnej podstawie — wprowadzono `max(0, ...)` przed każdym odliczeniem i na końcowej podstawie zwykłej.
- Każde dodatnie odliczenie wymaga pełnego rekordu weryfikacyjnego (`zweryfikowana: true`, niepusta `kategoria`, niepusty `dowod`). Brak dowodu odrzuca scenariusz fail-closed zamiast cichego obniżenia podatku.
- Flaga `source_ledger_included` oraz polskie aliasy (`ujęty_w_kpir`, `ujety_w_kpir`) mają jeden ścisły kontrakt boolean — jawne `null`, `0`, `"false"` i `"nie"` są odrzucane. Koszt oznaczony `false` nie jest doliczany do odtworzonego salda KPiR.

### Bezpieczeństwo płatnych testów LLM

- Bezpośrednie uruchomienie pytest w trybach `record` i `none` wymaga jawnej flagi potwierdzenia (`LLM_PAID_RUN_CONFIRMATION`) oraz dwóch skończonych, dodatnich limitów budżetowych.
- Dodano `PaidCostGuard` — strażnika kosztów śledzącego limity per-model i całkowity, księgującego koszt każdej odpowiedzi i blokującego kolejne żądania przed warstwą transportu po przekroczeniu.
- Koszt odpowiedzi z błędem HTTP (np. 500, 503) jest księgowany przed ponownym rzuceniem oryginalnego `HTTPError`. Nieparsowalne odpowiedzi (np. HTML przy 502) aktywują tryb fail-closed i blokują dalsze żądania.
- Limity budżetowe są propagowane z `record_model.py` do podprocesu pytest, tworząc dwie niezależne warstwy ochrony. Playback pozostaje bezpłatny.
- Sekret płatnego benchmarku `OPENROUTER_API_KEY` jest przekazywany wyłącznie do kroku walidacji klucza oraz nagrywania kaset; checkout, instalacja, audyty i bezpłatne testy nie dziedziczą go na poziomie joba.

### Kontrakt workflow i jakość

- Utwardzono testy workflow benchmarku: wymuszono hermetyczność środowiska testowego, ścisłą kolejność kroków (record → offline verification → upload → polityka kompletności), propagację kodów wyjścia oraz zakaz maskowania błędów przez `|| true`.
- Scentralizowano rozwiązywanie ścieżek VCR (`VCR_CASSETTES_ROOT`, `VCR_REJECTED_ROOT`) w `scripts/vcr_paths.py` z obsługą `.env` i scopes per użytkownik.
- Odświeżono metadane (fingerprinty, `engine_source_hash`, `code_revision`) kompletnej macierzy 368 kaset bez wykonywania nowych, płatnych zapytań do API.
- Usunięto nieużywany duplikat klienta (`tests/llm/client.py.orig`).

### Macierz benchmarkowa

- Rozszerzono kanoniczną macierz benchmarkową o rodzinę OpenAI przez `openai/gpt-5-mini`.
- Nagrano i zweryfikowano 46/46 kaset GPT-5 Mini; pełna macierz obejmuje obecnie 8 rodzin × 46 scenariuszy, czyli 368 kaset i osiem manifestów z playbackiem offline.
- GPT-5 Mini używa tego samego recordera, manifestu, pre-commit, raportu i playbacku co pozostałe modele — bez osobnego rejestru kandydatów ani alternatywnej bramki.
- Profil OpenAI używa strict `json_schema`, `reasoning.effort=minimal` i nie wysyła temperatury. Nieobsługiwane przez endpoint `uniqueItems` jest usuwane wyłącznie z kopii transportowej; lokalna schema nadal wymaga unikalnych kodów.
- Profile modeli oddzielono od `engine_source_hash` silnika podatkowego. Parametry każdego modelu pozostają chronione przez pełny `request_hash` jego kaset.
- Recorder respektuje `VCR_CASSETTES_ROOT` zarówno z procesu, jak i z bezpiecznie wczytanego lokalnego `.env`.
- Dodano instrukcję lokalnego nagrywania i code review przed dopuszczeniem nowej rodziny do wydania.

## 0.2 — 27 lipca 2026

Wydanie 0.2 przebudowuje projekt z instrukcji wspomaganej kodem w deterministyczny, testowalny silnik przygotowania danych do IP Box.

### Najważniejsze zmiany

- Python stał się źródłem prawdy dla arytmetyki, klasyfikacji, reguł rocznych oraz TEST 1–9. Model językowy obsługuje wyłącznie ograniczony kontrakt `status/stops/reviews`.
- Rozdzielono cztery niezależne decyzje: kwalifikację przychodu, współczynnik czasu `W`, alokację kosztów pośrednich `MIX` oraz NEXUS.
- Poprawiono wzór NEXUS do `min(1, ((A+B)×1,3)/(A+B+C+D))` i zachowano zwykłe opodatkowanie części dochodu IP nieobjętej preferencją.
- Dodano ścisłą walidację typów, kompletności danych i dowodów. Braki nie są zamieniane na korzystne wartości domyślne; wynik zatrzymuje się lub wymaga review.
- Zakodowano reguły podatkowe dla lat 2019–2026, w tym historyczne skale, IKZE, składkę zdrowotną, B+R oraz termomodernizację.
- Dodano audyt źródłowej KPiR, uzgodnienie ewidencji i zeznania oraz `correction_preview` pokazujący skutki korekty bez odblokowania niepewnego wyniku.
- Uporządkowano obsługę walut, kursów NBP, zaokrągleń do grosza, wieloprojektowości i wielu kwalifikowanych praw IP.
- Wprowadzono reprodukowalne `calculation_meta`, `engine_source_hash`, fingerprinty requestów i ściśle walidowane manifesty VCR.
- Rozszerzono benchmark do 46 syntetycznych scenariuszy uruchamianych na siedmiu rodzinach modeli — łącznie 322 kasety — z pełnym playbackiem offline.
- Zabezpieczono płatne nagrywanie przez jawne potwierdzenie, obowiązkowe limity kosztów i niezmienny rejestr każdej naliczonej, odrzuconej próby.
- Standardowy CI waliduje formatowanie, lint, kompilację, testy, coverage, politykę kaset i playback na Pythonie 3.11–3.13 bez wykonywania płatnych requestów.
- Dane regresyjne i przykłady zostały zastąpione danymi syntetycznymi.

### Zmiany kontraktu

- Pełny przebieg przyjmuje znormalizowany YAML/dict. Import surowych PDF, XLSX, KPiR i formularzy PIT pozostaje osobną warstwą poza zakresem wersji 0.2.
- Koszt bez jawnej klasyfikacji i dowodu nie staje się automatycznie kosztem IP.
- `STOP` zeruje finalne liczby i klasyfikacje; `REVIEW` sygnalizuje niepewność bez udawania wyniku finalnego.
- Zmiana kodu, scenariusza, schemy lub requestu może unieważnić kasety. Najpierw należy wykonać bezpłatne odświeżenie metadanych i playback; płatnie nagrywa się wyłącznie faktycznie nieaktualne kasety.

## 0.1 — 19 kwietnia 2026

Pierwsze wydanie było operacyjnym wizardem Markdown przeznaczonym do pracy z agentem AI podczas przygotowania rozliczenia IP Box programisty B2B.

### Zakres wydania

- Wielofazowa instrukcja `ipbox_algorytm.md` prowadząca od kwalifikacji prawa i zebrania danych do obliczeń, kontroli i przygotowania danych do formularza.
- Pomocniczy kalkulator Python dla współczynnika `W`, NEXUS, podstaw podatku, ulg i kontroli matematycznych.
- Obsługa podstawowych przypadków JDG na podatku liniowym i skali, kosztów IP/MIX/NIE, składek ZUS, ulg, faktur walutowych i różnic kursowych.
- Przykładowe prompty, struktura danych wejściowych oraz instrukcja użycia projektu z modelami językowymi.
- Początkowy zestaw testów jednostkowych i scenariuszy LLM/VCR chroniących najważniejsze obliczenia.

### Ograniczenia wydania

- Agent mógł uczestniczyć w interpretacji i arytmetyce, dlatego poprawność zależała w większym stopniu od modelu i ręcznej kontroli.
- Warstwy przychodu, `W`, `MIX` i NEXUS nie były jeszcze wystarczająco rozdzielone.
- Walidacja danych, odtwarzalność i procedura wydania były znacznie słabsze niż w wersji 0.2.
