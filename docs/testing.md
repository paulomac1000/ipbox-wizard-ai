# Testowanie i nagrywanie kaset

## 1. Co testuje benchmark

Python oblicza liczby, klasyfikacje, W, TEST 1–9 i atomowe `decision_facts`, a następnie składa kompletną autorytatywną kopertę `expected_decision`. Model otrzymuje gotowe, rozdzielone `status`, `stops` i `reviews` i ma je skopiować bez zmian:

```json
{"status":"FINAL","stops":[],"reviews":["REVIEW_09"]}
```

Runner składa decyzję z raportem deterministycznym i waliduje całość. Benchmark mierzy zgodność instrukcji oraz integracji providera, nie umiejętność modelu do ponownego liczenia podatku.

Kolejne historyczne protokoły ujawniły trzy klasy problemów:

1. pełny raport LLM powodował wymyślone kursy, klasyfikacje, NEXUS i TEST-y;
2. widoczność nieaktywnych faktów powodowała dopisywanie nieaktywnych kodów;
3. lista kodów z etykietami wymagała ponownej klasyfikacji do STOP/REVIEW i pozwoliła MiniMax przenieść `REVIEW_09` do `stops`.

`expected_decision` usuwa wszystkie trzy zbędne odpowiedzialności modelu.

## 2. Bezpłatna bramka

`Makefile` jest kanonicznym właścicielem lokalnych bramek jakości. Nie kopiuj jego komend do innych dokumentów jako alternatywnej „pełnej” procedury.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt -r requirements-test.txt
make full
```

`make full` uruchamia formatowanie, lint, kompilację, politykę workflow, statyczny skan bezpieczeństwa, testy jednostkowe z coverage, pełny bezpłatny suite, politykę kaset, pre-commit VCR, raport benchmarku i kompletny playback offline. Płatne nagrywanie nie jest częścią tej bramki.

Dla krótszej diagnostyki można uruchomić `make quality`, `make test` albo `make verify`, ale tylko `make full` reprezentuje kompletną lokalną bramkę.

Stan referencyjny:

- wszystkie testy jednostkowe PASS; dokładną liczbę raportuje CI;
- coverage `python_helper` powyżej wymaganego progu 90%;
- pełny suite: wszystkie bezpłatne testy PASS i kontrolowane skipy LLM;
- kompletna macierz: 8 rodzin × 46 scenariuszy = 368 kaset i osiem manifestów;
- każdy model ma 46/46, a pełny playback przechodzi offline;
- pusty, częściowy albo nieaktualny katalog kaset nie spełnia merge gate.

Workflow na Pythonie 3.13 wykonuje raport i pełny playback offline jako provider-backed odpowiednik części `make verify`. PR z pustą, częściową albo nieaktualną macierzą nie może mieć zielonej bramki wydania.

## 3. Testy semantyczne, które muszą pozostać

Szczególnie chronione regresje:

- NEXUS podwyższa A+B, w tym przypadek B+C = 0,65;
- B+R IP pomniejsza dochód przed NEXUS;
- podatek działalności na skali obejmuje inne dochody skali;
- liniowy nie przyjmuje ulg dostępnych wyłącznie na skali;
- `straty_poprzednie` i `ulga_BR` są odrzucane jako niejednoznaczne;
- ujemne faktury, odliczenia i zaliczki są odrzucane;
- limity zdrowotnej/IKZE dla nieobsługiwanego roku są fail-closed;
- STOP zeruje każde finalne pole i klasyfikacje;
- multi-IP zachowuje grosze;
- prompt zawiera wyłącznie `expected_decision`, bez faktów podatkowych i nazw predykatów;
- schema odrzuca kod REVIEW w `stops`, kod STOP w `reviews` i duplikaty;
- dokumentacja kontraktu nie może opisywać starszego protokołu;
- provider adapter nie mutuje ani nie osłabia lokalnej strict schema;
- adapter GPT-5 Mini usuwa `uniqueItems` wyłącznie z kopii transportowej, a lokalna schema nadal wymaga unikalności;
- playback nie wywołuje sieci i odrzuca `finish_reason` inny niż `stop`;
- live run, playback i pre-commit odrzucają substytucję modelu;
- pre-commit porównuje zapisane `parsed_response` z ponownym parsowaniem;
- tryb record nie nadpisuje istniejącej kasety;
- recorder respektuje `VCR_CASSETTES_ROOT` z procesu i bezpiecznie wczytanego `.env`;
- miesiące muszą odpowiadać `input.rok`, a termomodernizacja nie przekracza 53 000 zł;
- jawna semantyka W odróżnia iloczyn warunkowy, rozłączne składniki i sam czas;
- podwójny procent faktury oraz nieudokumentowana zmiana metody w roku aktywują STOP;
- ewidencja i zeznanie uzgadniają się osobno w IP/NIE nawet przy równych sumach globalnych;
- reguły roczne 2019–2026 obejmują IKZE, zdrowotną, skalę i granicę jednoczesnego B+R/IP Box;
- `rounding_steps` przyjmuje wyłącznie rzeczywisty dodatni `int`, bez booleanów, stringów i obcinania floatów;
- naliczona odpowiedź HTTP 200 z pustą albo odrzuconą treścią trafia do niezmiennego rejestru odrzuceń wraz z kosztem.

## 4. Tożsamość nagrania, provenance i unieważnienie

Kaseta ma trzy rozdzielone bloki kontraktu `cassette/v2`:

| Blok | Właściciel | Zmienność |
|---|---|---|
| `meta` | fakty nagrania (model, `recorded_at`, `request_id`, tokeny, koszt) | niezmienny |
| `recording` | tożsamość nagrania (`spec_hash`, `transport_payload_hash`, `response_content_sha256`, `provenance_status`, evidence) | niezmienny |
| `validation` | bieżąca walidacja offline (`spec_hash`, transport, `engine_source_hash`, fingerprint, `compatibility`, `validated_at`) | odtwarzany |

`recording` jest zapisywany raz przez controlled recorder. `scripts/refresh_vcr_metadata.py` odtwarza wyłącznie `validation` i `parsed_response`; nie może nadpisać `recording`, `meta.recorded_at`, kosztu, `request_id` ani surowej odpowiedzi. Jeżeli bieżący request różni się od nagranego, kaseta jest jawnie `historical-only` i nie spełnia bramki exact-request.

Tożsamości są rozdzielone domenowo:

- spec identity = historyczny `request_hash` (`sha256` kanonicznego JSON specyfikacji requestu);
- transport identity = `sha256` kanonicznego JSON payloadu przekazanego do transportu, z odrębną domeną;
- response identity = `sha256` dokładnie zapisanego tekstu odpowiedzi modelu, z odrębną domeną.

Hash transportu nie jest hashem bajtów HTTP. Repozytorium nie przechowuje surowego body odpowiedzi HTTP i nie może tego twierdzić.

Fingerprint obejmuje treściowy hash silnika, treściowy hash harnessu VCR, scenariusz oraz pełny request hash. Zmiana któregokolwiek elementu unieważnia walidację nagrania, ale nie zmienia provenance.

`tests/llm/models.py` nie należy do `engine_source_hash`, ponieważ profil danego modelu jest już częścią pełnego `request_hash`. Dodanie nowej rodziny nie powinno unieważniać kaset pozostałych modeli. Zmiana parametrów istniejącego modelu nadal zmienia jego request hash i unieważnia jego kasety.

Nie kopiuj ręcznie odpowiedzi, hashy, fingerprintów, manifestu ani `parsed_response`. Jeżeli zmienia się wyłącznie deterministyczny kod lub metadane, `scripts/refresh_vcr_metadata.py --all-models --write` może ponownie zwalidować istniejące surowe odpowiedzi bez requestów API; niezgodna odpowiedź albo sprzeczna tożsamość zatrzymuje proces, a zmieniony request daje jawne `historical-only`.

Zmieniony request nie zatrzymuje odświeżania: kaseta otrzymuje jawny `historical-only`, a bramka exact-request odrzuca ją przy pre-commit i playbacku. Proces zatrzymuje się przy niezgodnej semantyce odpowiedzi albo przy sprzecznej tożsamości zapisu — wtedy usuń tylko wskazane kasety i nagraj je ponownie.

Migracja schematu kaset jest jednorazowa i audytowalna: `scripts/audit_vcr_legacy_provenance.py` odtwarza historyczną tożsamość requestu własnym kodem każdej generacji, a `scripts/migrate_vcr_provenance.py` wiąże starą tożsamość z nową bez zmiany surowej odpowiedzi, kosztu, `recorded_at` i `request_id`. Pełny przebieg 368 rekordów: `verified=368`, `exact=368`.

## 5. Modele i adaptery transportowe

Wykonywalna lista znajduje się wyłącznie w `tests/llm/models.py`.

| Model | Transport | Powód wyjątku |
|---|---|---|
| `google/gemini-3-flash-preview` | `json_schema` | — |
| `anthropic/claude-haiku-4.5` | `json_schema` bez `uniqueItems` w kopii transportowej | endpoint odrzuca keyword HTTP 400; lokalna schema nadal wymaga unikalności |
| `deepseek/deepseek-chat-v3.1` | `json_schema` | — |
| `minimax/minimax-m2.5` | `json_object` | routing DigitalOcean zwracał `content: null` dla `json_schema`; lokalna schema nadal jest pełna |
| `moonshotai/kimi-k2.5` | `json_schema` | — |
| `qwen/qwen3.5-flash-02-23` | `json_schema` | — |
| `mistralai/mistral-small-24b-instruct-2501` | `json_schema` | — |
| `openai/gpt-5-mini` | `json_schema` bez `uniqueItems`, `reasoning.effort=minimal`, bez temperatury | endpoint OpenAI odrzuca `uniqueItems` w strict transport; lokalna schema nadal wymaga unikalności |

Adapter zmienia wyłącznie transport. Parser, `DECISION_JSON_SCHEMA`, output schema i evaluator są wspólne dla wszystkich modeli.

## 6. Odświeżenie lub nagranie

Po zmianie deterministycznego kodu albo metadanych zacznij bez requestów API:

```bash
python scripts/refresh_vcr_metadata.py --all-models --write
python scripts/vcr_precommit.py --all-models
unset OPENROUTER_API_KEY
./scripts/verify_all_models.sh
```

Skrypt zachowuje surowe odpowiedzi, przelicza tożsamość i ponownie wykonuje pełną walidację. Jeżeli choć jedna odpowiedź nie odpowiada aktualnej semantyce, proces zatrzymuje się — wtedy usuń tylko wskazane, unieważnione kasety i nagraj je ponownie. Nie kasuj całej macierzy rutynowo.

Przy dodawaniu całkowicie nowego modelu, który nie ma jeszcze katalogu kaset, najpierw nagraj jego brakujące kasety. Dopiero po skompletowaniu wszystkich rodzin uruchom `refresh_vcr_metadata.py --all-models --write`, ponieważ tryb `--all-models` celowo wymaga kompletnej macierzy.

### Lokalne przygotowanie

```bash
git switch <working-branch>
git pull --ff-only
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt -r requirements-test.txt

cp .env.example .env
chmod 600 .env
# wpisz OPENROUTER_API_KEY; limity możesz podać przez CLI
```

Potwierdzenia płatnego przebiegu nie zapisuj w `.env`. Ma być nową, świadomą decyzją dla bieżącego polecenia lub sesji powłoki.

### Nagranie: pojedynczy model, pojedynczy scenariusz, batch

Każdy płatny przebieg wymaga jawnego `LLM_BUDGET_SCOPE_ID` oraz `LLM_PAID_RUN_CONFIRMATION=RUN_PAID_BENCHMARK`. Pierwszy przebieg dla nowego scope dodaje `LLM_BUDGET_NEW=1`; kolejne przebiegi z tym samym `LLM_BUDGET_SCOPE_ID` (bez `LLM_BUDGET_NEW`) są RESUME.

Pojedynczy model — NEW, potem RESUME:

```bash
# NEW (zakłada scope dokładnie raz)
LLM_PAID_RUN_CONFIRMATION=RUN_PAID_BENCHMARK \
LLM_BUDGET_SCOPE_ID=rec-gpt5mini-1 LLM_BUDGET_NEW=1 \
python scripts/record_model.py \
  --model openai/gpt-5-mini \
  --max-cost-per-model-usd 5 --max-total-cost-usd 5

# RESUME tego samego scope
LLM_PAID_RUN_CONFIRMATION=RUN_PAID_BENCHMARK \
LLM_BUDGET_SCOPE_ID=rec-gpt5mini-1 \
python scripts/record_model.py \
  --model openai/gpt-5-mini \
  --max-cost-per-model-usd 5 --max-total-cost-usd 5
```

Pojedynczy scenariusz — NEW, potem RESUME:

```bash
LLM_PAID_RUN_CONFIRMATION=RUN_PAID_BENCHMARK \
LLM_BUDGET_SCOPE_ID=rec-scenario-1 LLM_BUDGET_NEW=1 \
python scripts/record_model.py \
  --model openai/gpt-5-mini --scenario 45_multi_ip_two_stage \
  --max-cost-per-model-usd 5 --max-total-cost-usd 5

LLM_PAID_RUN_CONFIRMATION=RUN_PAID_BENCHMARK \
LLM_BUDGET_SCOPE_ID=rec-scenario-1 \
python scripts/record_model.py \
  --model openai/gpt-5-mini --scenario 45_multi_ip_two_stage \
  --max-cost-per-model-usd 5 --max-total-cost-usd 5
```

Pełna macierz (batch) — NEW, potem RESUME:

```bash
# NEW
LLM_PAID_RUN_CONFIRMATION=RUN_PAID_BENCHMARK \
LLM_BUDGET_SCOPE_ID=rec-batch-1 LLM_BUDGET_NEW=1 \
./scripts/record_all_models.sh \
  --max-cost-per-model-usd 5 --max-total-cost-usd 40

# RESUME
LLM_PAID_RUN_CONFIRMATION=RUN_PAID_BENCHMARK \
LLM_BUDGET_SCOPE_ID=rec-batch-1 \
./scripts/record_all_models.sh \
  --max-cost-per-model-usd 5 --max-total-cost-usd 40
```

Batch bez brakujących kaset (all-offline) nie wymaga scope ani zapisywalnego ledger roota. Płatny batch bez jawnego scope kończy się kodem 3 przed pierwszym żądaniem.

Skrypty lokalne automatycznie czytają tylko dozwolone ustawienia z `.env`. Plik nie jest wykonywany przez powłokę, nieznane klucze są ignorowane, a jawnie ustawione zmienne procesu mają pierwszeństwo. `.env` pozostaje w `.gitignore`; ustaw prawa `chmod 600`.

Recorder nie nadpisuje istniejącej kasety. Odrzucenia trafiają do skonfigurowanego `VCR_REJECTED_ROOT` — domyślnie do katalogu tymczasowego rozdzielonego per użytkownik (`ipbox_llm_rejected_<scope>`) — jako osobne, niezmienne pliki dla każdej płatnej próby, a wyniki diagnostyczne do `/tmp/ipbox_llm_responses/`. Odpowiedź z naliczonym `usage.cost`, lecz pustą albo odrzuconą treścią, również musi pozostać w tym rejestrze.

### Trwały attempt ledger i zakres budżetu (#13)

Każde fizyczne wywołanie transportowe otrzymuje trwały `attempt_id` przed wysłaniem. Ledger (`tests/llm/attempt_ledger.py`) jest kanonicznym źródłem decyzji budżetowej; proces nie utrzymuje równoległego licznika.

- **Scope:** wyłącznie jawna autoryzacja operatora. `LLM_BUDGET_SCOPE_ID=<id>` + `LLM_BUDGET_NEW=1` tworzy **jeden** nowy scope; sam `LLM_BUDGET_SCOPE_ID=<id>` oznacza RESUME i wymaga istniejącej historii. Brak markera to twardy błąd, nigdy niejawny nowy budżet; timestamp nagrania nie jest autoryzacją. `record_all_models.sh` nie generuje scope automatycznie — płatny batch bez jawnego scope kończy się kodem 3 przed pierwszym żądaniem; batch all-offline nie potrzebuje scope ani zapisywalnego ledger roota. Przykłady (wymagane `LLM_PAID_RUN_CONFIRMATION=RUN_PAID_BENCHMARK` przy płatnym nagrywaniu):
  - NEW batch: `LLM_PAID_RUN_CONFIRMATION=RUN_PAID_BENCHMARK LLM_BUDGET_SCOPE_ID=s1 LLM_BUDGET_NEW=1 scripts/record_all_models.sh`
  - RESUME batch: `LLM_PAID_RUN_CONFIRMATION=RUN_PAID_BENCHMARK LLM_BUDGET_SCOPE_ID=s1 scripts/record_all_models.sh`
  - single model: `LLM_PAID_RUN_CONFIRMATION=RUN_PAID_BENCHMARK LLM_BUDGET_SCOPE_ID=s1 LLM_BUDGET_NEW=1 LLM_MAX_COST_PER_MODEL_USD=1 LLM_MAX_TOTAL_COST_USD=1 python scripts/record_model.py --model google/gemini-3-flash-preview --scenario 01_basic_linear`
  - single scenario RESUME: `LLM_PAID_RUN_CONFIRMATION=RUN_PAID_BENCHMARK LLM_BUDGET_SCOPE_ID=s1 LLM_MAX_COST_PER_MODEL_USD=1 LLM_MAX_TOTAL_COST_USD=1 python scripts/record_model.py --model google/gemini-3-flash-preview --scenario 01_basic_linear`
- **Storage:** `LLM_ATTEMPT_LEDGER_ROOT` (domyślnie `~/.local/state/ipbox-wizard-ai/paid-attempts`, poza repozytorium). Ledger nie jest commitowany ani pakowany. Na efemerycznym runnerze GitHub tylko pierwszy attempt może utworzyć nowy scope; rerun bez trwałej historii jest fail-closed (resume między utraconymi runnerami nie jest wspierany).
- **Koszt:** `ZERO` / `KNOWN_NONZERO` / `UNKNOWN` jako `Decimal`; brak/niepoprawny koszt to `UNKNOWN`. `UNKNOWN` blokuje kolejne płatne wywołania w scope do jawnego reconciliation.
- **Reconciliation:** tylko dla abandoned próby (kwalifikowany `DEAD` owner w tym samym PID namespace, `/proc/self/ns/pid`), z referencją `operator:<token>`; nie może obniżyć już rozliczonego znanego kosztu ani ruszyć próby ACTIVE/UNKNOWN/FOREIGN. Konflikt finansowy nigdy nie jest reconciliowany. Idempotentna dla identycznego wyniku, sprzeczna kończy się fail-closed. Legacy rekordy ownera bez PID namespace pozostają UNKNOWN i nie autoryzują recovery.
- **Retry:** wyłącznie 429/503/`ConnectTimeout`; `ConnectTimeout` to `NOT_SENT`/`ZERO`, a read timeout, zerwane połączenie i niejednoznaczne zakończenie pozostają `UNKNOWN`. `Retry-After` jest ograniczony (delta/HTTP-date, max 300 s).
- **Prywatność:** tekst odmowy nie jest utrwalany — wyłącznie skrócony digest; ledger i diagnostyka nie zawierają sekretów ani prywatnych payloadów.
- **Historia scope:** `NEW` zapisuje nagłówek (`ledgerId`), tożsamość authority locka (`lockId` w markerze i w treści `ledger.lock`) oraz limity w markerze. `RESUME`/`summary`/discovery walidują pod wspólnym lockiem: scope, `ledgerId`, `lockId`, limity, sekwencję/digest head i wszystkie przejścia. Podmieniony lock, brak `lockId` (nieobsługiwany format legacy) lub zmiana limitów pod działającym handle to kontrolowany błąd; brak/utrata historii lub obcy marker to twardy błąd, nie zerowy spend. Wspierany model: trwały lokalny filesystem i porównywalny process view jednego hosta; brak ochrony przed celowym przepisaniem całej historii przez zaufanego operatora.
- **Zaufanie storage:** katalog scope i pliki muszą być zwykłymi, należącymi do użytkownika i nie group/world-writable; symlinki są odrzucane.
- **Reconciliation authority:** `reconcile` wymaga `authority_ref` = `operator:<token>` ORAZ zgodnej wartości `LLM_RECONCILE_AUTHORITY` w środowisku operatora. Nie obniża znanego kosztu, nie rusza aktywnej próby (właściciel żyje) i jest idempotentny.
- **Transport:** redirecty 3xx nie są admitowane; każdy fizyczny POST ma trwały attempt; klient z kluczem API bez ledgera jest odrzucany (syntetyczne testy używają `synthetic_transport=True`).
- **Rerun:** hosted workflow używa scope `gh-<run_id>`; tylko attempt 1 tworzy nowy scope, rerun wznawia (i fail-closed na efemerycznym runnerze). Operacyjny ledger nie jest publikowany jako artefakt.
- **Historia przy każdym dostępie:** każdy odczyt/admission/settlement wymaga markera i zgodnego nagłówka `ledgerId`; usunięcie/obcięcie dziennika na otwartym handle kończy się fail-closed, nie zerowym spendem.
- **Właściciel próby:** `ACTIVE`/`DEAD`/`UNKNOWN`/`FOREIGN`; tylko `DEAD` pozwala na reconciliation. Brak/permission/obcy host to `UNKNOWN`/`FOREIGN` i blokują odzyskanie.
- **Transport syntetyczny:** `synthetic_transport=True` wymaga jawnego wstrzykniętego `transport`; nigdy nie spada po cichu do `requests.post`. Realny transport z kluczem wymaga ledgera.
- **Tożsamość:** ledger używa kanonicznego `transport_identity` z #12 (nie konkurencyjnego hasha).


Nie ma `--force`. Nie ponawiaj błędu semantycznego aż do uzyskania „szczęśliwej” odpowiedzi.

## 7. Playback offline

Dla GPT-5 Mini:

```bash
unset OPENROUTER_API_KEY
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
LLM_PROVIDER=openrouter \
LLM_MODEL=openai/gpt-5-mini \
VCR_MODE=playback \
python -m pytest tests/llm/test_scenarios.py \
  --run-llm \
  --vcr-mode=playback \
  --llm-model openai/gpt-5-mini \
  -q
python scripts/vcr_precommit.py --model openai/gpt-5-mini
python scripts/benchmark_report.py --model openai/gpt-5-mini
```

Dla całej macierzy:

```bash
python scripts/check_cassette_policy.py
python scripts/vcr_precommit.py --all-models
python scripts/benchmark_report.py
unset OPENROUTER_API_KEY
./scripts/verify_all_models.sh
```

Playback musi przejść przy nieustawionym sekrecie. Live request w tym trybie jest błędem krytycznym.

## 8. Kryterium zaliczenia

Model zalicza tylko przy 46/46, a cała macierz przy 368/368. Każda kaseta musi:

- mieć `finish_reason=stop`;
- mieć `returned_model` identyczny z modelem żądanym;
- zawierać czysty JSON bez pól dodatkowych, Markdown fences ani naprawiania parserem;
- przejść lokalną strict schema decyzji;
- zwrócić dokładny zestaw STOP/REVIEW bez duplikatów;
- po złożeniu przejść pełny schema i evaluator;
- mieć `provenance_status=VERIFIED`, zgodny zapisany `response_content_sha256` oraz exact-request `compatibility`;
- mieć zgodny validation fingerprint i ponowne parsowanie;
- przejść playback bez klucza API.

45/46 jest diagnostyką, nie bramką wydania.

## 9. Analiza porażki

Przypisz przyczynę:

1. scenariusz lub asercja;
2. kalkulator/oracle;
3. budowa `expected_decision` lub schema;
4. adapter/routing providera;
5. format odpowiedzi modelu;
6. model mimo jednoznacznej instrukcji.

Najpierw dodaj test deterministyczny. Nie poszerzaj zakresu i nie usuwaj kodu tylko dlatego, że model go pomija.

Minimalny ręczny przegląd obejmuje scenariusze 13, 17, 22, 23, 26, 31, 34, 38, 42, 44, 45 i 46–55. W scenariuszu 51 każdy model ma zwrócić dokładnie `status=STOPPED`, `stops=[STOP_12]`, `reviews=[REVIEW_09]`.

## 10. Commit i merge gate

Przed commitem sprawdź, że do Git trafiają wyłącznie zaakceptowane kasety oraz manifest:

```bash
git status --short
git diff --stat
git diff -- tests/llm/vcr/cassettes/openai_gpt_5_mini
```

Nie commituj `.env`, `/tmp`, raportów lokalnych, odpowiedzi diagnostycznych ani katalogu odrzuceń.

Końcowa lokalna bramka ma jednego właściciela:

```bash
make full
```

Po wypchnięciu zmian poczekaj na CI Python 3.11–3.13. Job 3.13 musi wykonać raport i pełny playback offline. Przed merge wszystkie wymagane joby muszą być zielone na dokładnym SHA, a aktualne uwagi reviewerów rozwiązane.

## 11. Raport pokrycia możliwości i dowodów ewaluacji

`make full` generuje po każdym przebiegu autorytatywny
`reports/evidence/<run-id>/evidence-report.json` oraz kopię wygody
`reports/evidence-report.json`. Tylko raport w katalogu runu jest dowodem;
kopia wygody jest kasowana na starcie kolejnego przebiegu. Kanoniczny kontrakt, znaczenie wymiarów i granice
zaufania opisuje [`evidence-report.md`](evidence-report.md).

Raport jest wiążący dla wydania tylko wtedy, gdy:

- `evidence_status` wynosi `COMPLETE`;
- `release_admissible` wynosi `true`;
- `run.source_stable_during_run` wynosi `true`;
- `matrix.complete` wynosi `true`, a `observed_executions` równa się
  `expected_executions`;
- `compatibility` wynosi `CURRENT`.

Raport rozdziela pokrycie, wykonanie, wiarygodność, aktywację i zgodność.
Historyczny playback jest oznaczony jako `REPLAY`, nigdy `LIVE`. Brak
niezależnego orakla, ekstrakcji dokumentów, workflow agenta i oceny statystycznej
jest jawnie raportowany jako `NOT_RUN`/`NONE` z właścicielem przyszłej integracji.

W jednym wywołaniu `make` powstaje jeden katalog `reports/evidence/<run-id>/`.
Artefakty z poprzedniego uruchomienia nie są akceptowane. `make evidence`
uruchamiane bez `make test` i `make verify` kończy się błędem, ponieważ nie ma
dowodów z tej samej rewizji.

Negatywne regresje mechanizmu znajdują się w
`tests/unit/test_capability_evidence.py`. Obejmują brakujący, pusty i uszkodzony
raport, niezerowy exit code przy zielonym XML, zmianę artefaktu, obcy run id,
zmianę źródeł w trakcie, brak modelu lub scenariusza, skipped, duplikat, błąd
kolekcji, replay jako live, mock jako model, nieaktywną suite oraz wyciek
sekretu.

## 12. Niezależny corpus referencyjny i kampania mutacji (#15)

### Corpus referencyjny

`tests/fixtures/reference_corpus.py` jest zamrożonym, niezależnym zbiorem
oczekiwanych wyników. Jest czystym modułem danych: nie importuje
`python_helper` ani żadnego kodu silnika, nie liczy oczekiwań i nigdy nie
wywołuje funkcji testowanych. Każdy przypadek zawiera stabilne case ID, rok i
formę opodatkowania, syntetyczne dane wejściowe, jawne założenia, kroki
wyprowadzenia z kwotami pośrednimi, politykę zaokrąglania, oczekiwane wartości,
STOP/REVIEW, powiązany niezmiennik oraz identyfikatory źródeł z
`docs/historical-tax-rules.md`. Źródła są oznaczone jako `YEAR_SPECIFIC_LAW`,
`SYNTHETIC_POLICY` albo `INTERNAL_SPECIFICATION`; przypadek syntetyczny nigdy
nie twierdzi poprawności prawnej.

Testy wykonawcze znajdują się w `tests/unit/test_independent_reference_corpus.py`
oraz `tests/unit/test_tax_reference_invariants.py`. Jeżeli silnik nie zgadza się
z corpusem, nie poprawia się oczekiwania, aby test przeszedł: różnica jest
raportowana względem wyprowadzenia i rozstrzygana przez kanoniczny kontrakt.

Reprodukcja:

```bash
python -m pytest tests/unit/test_independent_reference_corpus.py -q
python -m pytest tests/unit/test_tax_reference_invariants.py -q
```

### Kampania mutacji

`scripts/mutation/catalog.py` zamraża katalog 12 obowiązkowych domenowych
mutantów (M01–M12) oraz jeden dodatkowy, opcjonalny mutant (M13): dokładny
plik, unikalny fragment baseline, minimalną zmianę semantyczną, test
wykrywający i asercję biznesową.
`scripts/mutation/runner.py` wykonuje każdą mutację osobno w jednorazowej kopii
drzewa (bez kaset VCR), dowodzi wykonania zmienionego źródła (bytes + import z
workspace), uruchamia test wykrywający i klasyfikuje wynik jako `KILLED`,
`SURVIVED`, `INVALID` albo `INFRASTRUCTURE_ERROR`. Błędy składni, importu,
konfiguracji i timeouty nigdy nie są zaliczane jako kill. Współdzielone drzewo
jest weryfikowane bajtowo przed i po kampanii, a workspace jest usuwany.
Kopia workspace powstaje wyłącznie z manifestu wyprowadzonego z inwentarza
tożsamości (jedno odczytanie bajtów: digest, hashe plików i OID blobów Git);
zbiór plików jest porównywany w obie strony, a dowiązania symboliczne w
drzewach wykonywalnych są odrzucane przed kopiowaniem. Podproces wykrywający
dostaje środowisko bez `PYTEST_*`.

Reprodukcja:

```bash
python -c "from pathlib import Path; from scripts.mutation.runner import run_campaign; run_campaign(Path('.'), Path('reports/mutation/mutation-campaign.json'))"
```

Wynik kampanii jest zapisywany jako
`reports/mutation/mutation-campaign.json` (`mutation-campaign/1`) z tożsamością
baseline (commit SHA, tree SHA, SHA-256 plików docelowych), digestem katalogu,
komendami, wynikiem baseline, dowodem zastosowania mutacji, wykrytą asercją,
exit code, digestem i liczbą plików manifestu workspace oraz rozliczeniem
workspace. `scripts/mutation/validate.py` przelicza
digesty, kompletność katalogu i werdykt; odrzuca artefakty z innej rewizji,
zmienione rekordy, duplikaty mutantów, niekompletny katalog oraz wyniki
zwykłych testów jednostkowych udające kampanię.

Znaczenie substancyjnego killa: test domenowy przechodzi na baseline i wykrywa
rzeczywisto zmienione zachowanie na mutancie. Błąd infrastruktury nie jest
kille. SURVIVED obowiązkowego mutanta blokuje akceptację do czasu
kwalifikowanego testu albo jawnej decyzji zakresowej. SURVIVED mutanta
opcjonalnego (M13) jest dopuszczalny tylko ze spójnym dowodem: exit 0, zerowe
liczniki fazowe, pusty `failed_nodes` i dump widoczności z zaliczonym
przebiegiem testu wykrywającego w zmutowanym workspace, bez raportów obcych
węzłów. `INVALID`, `INFRASTRUCTURE_ERROR` i `NOT_RUN` nigdy nie dają
`COMPLETE`, także dla mutantów opcjonalnych.

Model zaufania: hash wiąże artefakt z runem i rewizją, ale nie jest podpisem
zaufanego buildera ani niezależną atestacją. Kampania działa offline, w
izolowanych kopiach i nie wykonuje żadnych wywołań płatnych.

Granice: katalog jest ograniczonym wyborem 12 istotnych domenowych mutacji, nie
pełnym mutation score silnika. Zmiana katalogu zmienia `catalog_digest` i
unieważnia stare artefakty.


## Budżet płatnego nagrywania — autoryzacja i rozliczanie (aktualne)

- NEW: `LLM_BUDGET_SCOPE_ID=<id> LLM_BUDGET_NEW=1 scripts/record_all_models.sh` — dokładnie jeden nowy scope.
- RESUME: `LLM_BUDGET_SCOPE_ID=<id> scripts/record_all_models.sh` — historia musi istnieć.
- Pojedynczy model/scenariusz: `python scripts/record_model.py --model <model> --scenario <id>` z tymi samymi zmiennymi.
- Batch all-offline nie wymaga scope ani zapisywalnego ledger roota; płatny batch bez jawnego scope kończy się kodem 3 przed pierwszym żądaniem.
- Reconciliation: wymagany DEAD owner w tym samym PID namespace i `LLM_RECONCILE_AUTHORITY`; konflikt finansowy nigdy nie jest reconciliowany.
- Rejected diagnostics: body zredagowane, powód jako digest; surowy tekst odmowy nie trafia na dysk ani do artefaktów.

## 13. Publikacja generacji kaset (#14)

Accepted collection pod `VCR_CASSETTES_ROOT` jest publikowana jako **jedna
zidentyfikowana generacja**. Plik `_generation.yaml` w korzeniu kolekcji wiąże
stabilny `generation_id` (SHA-256 z digestu zawartości, generacji bazowej,
flagi kompletności i rodzaju publikacji), digest wszystkich materiałów —
również orphanów — oraz identyfikator operacji publikacji.

### Jednostki publikacji

| Operacja | Jednostka i gwarancja |
|---|---|
| Nagranie pojedynczej odpowiedzi | kandydat w stagingu; odtwarzalny, nigdy accepted |
| Aktualizacja jednego modelu | kompletna generacja modelu (46 kaset + manifest) jako jedna promocja; cała wymagana macierz pozostaje spójna |
| Refresh `--all-models` | cała wymagana kolekcja jako jedna logiczna publikacja, jeden punkt commit |
| Weryfikacja i raport | jedna zidentyfikowana generacja; zmieszany odczyt jest jawnie odrzucany |

### Staging, promocja, recovery

- Kandydaci trafiają do `tests/llm/vcr/.vcr-publication/staging/` (katalog
  koordynacyjny, gitignorowany; nadpisywany przez `VCR_STAGING_ROOT`).
  Accepted root nie jest mutowany podczas zwykłego nagrywania ani odświeżania.
- Promocja wymaga writer locka (`flock` na pliku o stabilnym inode),
  braku nierozwiązanych przerwanych promocji dla tego roota, zgodności
  `base_generation_id` z zapisanym w staged work identyfikatorem bazowym,
  ponownego wyliczenia digestu kandydata po walidacji (TOCTOU) oraz
  kanonicznej walidacji widoku kandydata (`vcr_precommit`).
- **Punkt commit** to atomowy replace `_generation.yaml`. Pełny plan undo
  (replace/add/remove wraz z kopiami rollback tworzonymi w fazie planowania)
  jest trwały PRZED pierwszą mutacją accepted roota; journal JSONL w
  `.vcr-publication/journals/` zapisuje stany STAGED → PROMOTING → COMMITTED
  oraz digest generacji bazowej. Przed flipem markera zainstalowane drzewo
  jest ponownie porównywane z walidowanym digestem kandydata.
- Po przerwaniu promocji czytelnik widzi jawną typed non-acceptance (treść bez
  markera = błąd, nigdy „no matrix”). Recovery najpierw usuwa własne martwe
  artefakty (pliki tymczasowe markera), rozwiązuje aktywne transakcje z
  journala (plan wraz z zdarzeniem `plan_complete` jest wyrocznią o zakresie
  mutacji), przywraca zaplanowane kroki i weryfikuje odtworzenie przeciwko
  zapisanemu digestowi bazowemu przed zgłoszeniem sukcesu; journal COMMITTED
  jest uznawany po pozytywnej weryfikacji drzewa — journal generacji
  aktualnej dostaje pełny zrekonstruowany receipt, starsze generacje są
  raportowane jako historia, a przerwana rewalidacja przerwania w fazie
  promocji może pozostawić accepted tree wymagający recovery (stan zawsze
  jawny):

```bash
python scripts/vcr_publication.py status
python scripts/vcr_publication.py recover --cassette-root <root>
```

- Recovery nigdy nie zgaduje wyniku commitu, nie nadpisuje accepted roota, aby
  wymusić PASS, i nie usuwa evidence odtwarzalności; `COMMITTED` jest uznawany
  dopiero po pozytywnej weryfikacji drzewa. Brak journala przy niespójnym
  drzewie kończy się `recovery_required` (decyzja operatora). Czytelnicy
  kolekcji (`check_cassette_policy`, `verify_all_models.sh`, evidence) trzymają
  wspólny reader lock w trybie współdzielonym, więc zweryfikowany odczyt nie
  może rozciągać się na dwie strony promocji; rezydualne ryzyko obejmuje
  wyłącznie modyfikacje poza współpracującymi entrypointami.

### Nagrywanie do stagingu

`record_model.py` nagrywa do katalogu staged kandydata. Refresh `--write`
aktualnie nie ma selektora wznowienia: każde uruchomienie tworzy nową operację
stagingu; przerwany staging refreshu pozostaje w `.vcr-publication/staging`
do inspekcji, a kolejny przebieg Seeduje od aktualnej generacji (stary stan
nie jest automatycznie nakładany — wiązanie bazy i `promote` odmawiają
niezgodności). Kompletny kandydat jest
walidowany i publikowany automatycznie; niekompletny staging pozostaje do
wznowienia i jest raportowany jako `staged_not_published` (osobno od accepted).
Naprawa dokumentowana w sekcji 6 obsługuje teraz staged przestrzeń:

```bash
python scripts/record_model.py --model <model> --discard-staged-scenario <id>
python scripts/record_model.py --model <model> --replace-staged-scenario <id>
python scripts/record_model.py --model <model> --restart-staging
```

`--replace-staged-scenario` zapisuje jawny intent zastąpienia (trwały plik
w namespace staged kandydata): następne nagranie tego scenariusza pomija
zarówno staged, jak i accepted kasetę i nagrywa świeżą odpowiedź do
stagingu — bez destrukcyjnego usuwania accepted cassette. Intent jest
wspólny dla CLI i bezpośredniej ścieżki recordera i czyszczony po
zapisaniu nowego nagrania.

Obie komendy są offline: nie wymagają klucza API, scope ani jakiegokolwiek
transportu i dotyczą wyłącznie staged kandydata, nigdy accepted collection.
Raport sesji podaje `staged_candidate_cost` osobno od
`accepted_manifest_cost`; koszt staged kaset jest wliczony do
`model_session_paid`, bo każda z nich to opłacona próba.

### Gwarancje i ograniczenia

Zakres gwarancji: wyjątki aplikacji, błędy zapisu/rename, przerwanie procesu
(nawet twarde `os._exit`/`kill`), stale/współbieżni współpracujący writerzy i
czytelnicy na jednym lokalnym filesystem, wspierane lokalne systemy plików.
Staged recording jest nazwany przestrzenią per accepted root (hash scope):
sąsiednie rooty współdzielące `VCR_STAGING_ROOT` mają rozłączne staging,
sidecars, replace intents i epoch fencing; dzienniki i locki pozostają pod
root-scoped authority. Restart i publish cleanup bumpują epoch PRZED
usunięciem staged drzewa, więc przerwanie procesu w tej przerwie nadal
fence'uje in-flight nagrania. In-flight nagranie, którego lifecycle został
wycofany, nigdy nie zapisuje do następcy ani nie odtwarza retired
stagingu — billed response trafia do rejestru odrzuceń jako bezpieczny
materiał diagnostyczny, a próba pozostaje rozliczona w ledgerze (#13).
`--replace-staged-scenario` zapisuje trwały intent: następne nagranie
pomija staged i accepted kasetę i nagrywa świeżą odpowiedź do stagingu.
Rollback odtwarza wyłącznie kroki z trwałego planu; weryfikacja odtworzenia
jest obowiązkowa, a jej negatywny wynik to `recovery_required` z zachowanymi
kopiami. Brak gwarancji: power-loss durability, distributed filesystem,
ochrona przed dowolną manipulacją całego filesystemu przez zaufanego operatora
(poza zakresem modelu wspólpracy).

### Czytelnicy

`check_cassette_policy.py`, `verify_all_models.sh` i agregator dowodów
weryfikują marker przeciwko rzeczywistemu digestowi zawartości. Playback w
`verify_all_models.sh` czyta marker przed i po odczycie i zapisuje
`accepted_generation_id` do `playback-manifest.json` — dowód nigdy nie powstaje
dla zmieszanego drzewa. Zwykłe CI weryfikuje wyłącznie accepted generację;
staging nie może obejść żadnej wymaganej bramki.

### R6/R7 — zastępowanie scenariuszy, odzyskiwanie i porzucone materiały (#14, aktualne)

**Autoryzacja zastępowania jest per-scenariusz** (`replace-intent v3`):
`--replace-staged-scenario S` tworzy token autoryzacji wyłącznie dla `S`.
Autoryzacja `B` nie unieważnia operacji `A`; ponowna autoryzacja `A`
unieważnia wyłącznie markery `A` (pending/installed/completed). Intent
nieczytelny, w schema pre-v3 (model-wide `op`) lub uszkodzony jest odmawiany
typed (nagranie nie startuje); operator migruje lub usuwa pliku intencji
ręcznie — nic nie jest normalizowane po cichu.

**Przygotowanie i instalacja**: przy żywej autoryzacji commit zapisuje
najpierw pełny materiał kasety jako `.prepared-<scenario>.yaml` w stagingu,
następnie marker instalacji (byte SHA + response identity, powiązany z
tokenem), potem manifest i atomic rename. Granice przerwania: przed
prepared-write → ponowny transport (seed nigdy nie jest odtwarzany jako
nowe nagranie); po prepared-write, niezależnie od miejsca przerwania
(marker/manifest/rename) → kolejne wywołanie nagrywania kończy instalację z
zachowanego materiału i odtwarza odpowiedź **bez nowego transportu**; po
completion → replay completed. Brak zgodności byte/response identity z
evidence → typed `StaleStagingError` (materiał zachowany do ręcznej
decyzji). Wszystkie odmowy zapisują billed response do rejestru odrzuceń
z pełnymi metadata (koszt/model/finish) — rozliczenie (#13) nie traci
pozycji.

**Completed autoryzacja**: po zapisanym completion autoryzacja pozostaje
completed nawet gdy staged kaseta lub manifest entry zniknie — kolejne
nagranie bez świeżej autoryzacji jest typed odrzucane (zero transportu).
Świeża autoryzacja zastępuje scenariusz zgodnie z polityką (stare bytes
archiwizowane do rejestru odrzuceń z pełnymi metadata).

**Publikacja i cleanup (R8-F01)**: plan czyszczenia (per-scenariuszowa
tożsamość: byte SHA, response identity, token autoryzacji + op_id,
parent_base, collection digest) jest trwały **przed** punktem commit
publikacji, a wydawca trzyma przez cały interwał plan → promote →
reconcile **root publication lock** (flock). Kwalifikacja planu w
`recover_pending_cleanups` odbywa się wyłącznie pod nieblokującym
przejęciem tego samego locka: zajęty lock = żywy wydawca/recovery → plan
zachowany i `prepare_staged_model` tego modelu zwraca typed odmowę; brak
journalu NIE dowodzi, że właściciel przestał (bez heurystyk PID/wiek).
Przy wolnym locku: op COMMITTED (marker) i zgodne tożsamości
marker/journal/plan → reconcile (manifest najpierw, released bytes,
orphan tylko przy pełnej zgodności bytes); STAGED (brak moves) lub
ROLLED_BACK → plan wycofany bez czyszczenia; COMMITTED journal z nowszym
ważnym markerem → plan wycofany jako superseded; brak journalu przy wolnym
locku (porzucona próba pre-promotion) → plan wycofany bez czyszczenia;
PROMOTING, nieważny marker, niezgodne tożsamości lub nieczytelny plan →
plan zachowany + typed odmowa (tylko dla właściciela planu; niezwiązane
modele nie są blokowane). `scripts/vcr_publication.py recover` rozwiązuje
PROMOTING. Stan cleanup `*.cleanup-plan.json` znika po reconcile;
powtórne uruchomienie jest idempotentne.

**Materiał prepared (R8-F02/F03, R9-F01)**: kolejność dowodów w recovery:
marker instalacji → manifest → rename kasety → **na końcu** sidecar
własności; przerwanie samego recovery (marker persistence albo sidecar
retirement) pozostawia kwalifikowalny stan (prepared+sidecar lub
sidecar-only z zainstalowanymi bytes), więc świeży recorder wznawia bez
transportu. Sidecar-only stan jest reconcile'owany tylko przy dokładnej
zgodności bytes/response/markera.  przerwane nagranie zostawia w stagingu
`.prepared-<scenariusz>.yaml` z sidecarem własności
`.prepared-<scenariusz>.json` (schema `prepared-recording/v1`: scenariusz,
token autoryzacji, epoch lifecycle, spec/transport hash, byte SHA,
response identity), zapisywane przed markerem instalacji. Fresh recorder
kwalifikuje materiał i przed jakąkolwiek mutacją manifestu/kasety
**ponownie waliduje pod model lock**: bieżącą autoryzację scenariusza,
epoch, obecność i tożsamość materiału, evidence instalacji, stan staged i
first-committer fence. Nieaktualne recovery (restart, nowa autoryzacja,
instalacja przez innego posiadacza) → typed `StaleStagingError` bez
rezurekcji stagingu i bez transportu. Materiał niekompletny/niekwalifikowany
nigdy nie jest nadpisywany; nowa próba zwraca typed odmowę, a pliki
pozostają do decyzji operatora.

**Porzucone materiały**: pliki w stagingu bez manifest entry (orphan) są
zachowywane byte-identycznie przez seeding i recovery — seeding nigdy nie
nadpisuje istniejącego pliku. Kwalifikacja orphan wymaga świadomej decyzji
operatora (dodanie manifest entry lub jawne usunięcie). `--restart-staging`
usunięte staged + intent i podnosi epoch (retires in-flight); in-flight
nagranie po restartzie ląduje w rejestrze odrzuceń i jest rozliczone w
#13.
