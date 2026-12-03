# Document Analyzer – riktlinjer för Claude

## Om projektet

Python-verktyg som rekursivt analyserar dokumentmappar med Claude AI och genererar Word-rapport samt Zotero-importfil (RIS). Stöder PDF, DOCX, TXT, RTF, PPT/PPTX och OpenDocument-format.

Planerad fortsättning:
1. Fler filtyper
2. Ta hjälp av en VM med äldre Windows för att köra Lotus Word Pro och komma åt mina lwp-filer

## Namnregler för utdatafiler

Alla utdatafiler måste följa dessa normaliseringsregler:

1. Gör om allt till gemener
2. Ersätt mellanslag och understreck med bindestreck
3. Translitterera icke-ASCII-tecken till ASCII-motsvarigheter (t.ex. å→a, ä→a, ö→o, accentbokstäver → basbokstav)
4. Ta bort alla tecken som inte är `a-z`, `0-9` eller `-`
5. Slå ihop flera bindestreck i rad till ett
6. Ta bort inledande och avslutande bindestreck

Använd **aldrig** understreck i filnamn eller projektfilnamn.

## Teknikstack

- Python 3.12+
- `anthropic` SDK – Claude AI-analys
- `python-docx` – Word-rapporter
- `pdfplumber` – PDF-textextraktion
- `pyyaml` – konfiguration (`config.yaml`)
- `python-dotenv` – API-nyckel via `.env`
- LibreOffice – krävs för SDW, fallback för ODT/ODP

## Körmiljö

- Plattform: Windows/Git Bash
- Virtuell miljö: `.venv/Scripts/activate`
- API-nyckel lagras i `.env` (ignoreras av Git)
- Konfiguration i `config.yaml`

## `recheck-json.py` och `analyze-all.sh --recheck-json`

Byggt 2026-12-02 till 2026-12-03 och testat mot ett låtsasarkiv samt med `--check` mot hela arkivet. Avsnittet beskriver hur det är tänkt och byggt. Läget 2026-12-04: kört skarpt mot hela arkivet (175 register). `logs/moved-files.json` har 60 verk (65 filer): 50 `väntar`, 6 `saknas` och 4 `flyttad`. En ny `--check` efteråt gav 0 väntande, 0 saknade och 0 konflikter. `karismatik-helande/karismatik-bocker-akademiska-uppsatser` hoppades över på grund av en väntande batch och kontrollerades med `--check` när batchen hade hämtats: 55 poster, alla oförändrade.

### Arbetssätt

Lars lär sig Python. Genomför ändringen steg för steg och förklara varje del innan nästa påbörjas, om han inte säger annat. Testa varje steg med `--check` innan något skrivs.

### Bakgrund

Arkivet `predikningar-studier` omstrukturerades i december 2026. AI-rapporter, transkriberingar, tidsaxlar och bokutdrag ligger nu i standardundermapparna `rapporter/`, `transkriberingar/`, `tidsaxlar/` och `extracts/` i respektive ämnesmapp. En del filer bytte också namn. Analysskriptet läser avsiktligt inte undermappar.

Därför har många `analyzer/processed_files.json` poster för filer som inte längre ligger i mappen. `reconcile_registry()` raderar sådana poster vid nästa körning, och då går analysen förlorad. Om filen nu ligger i en annan analyserad mapp analyseras den dessutom om där, vilket kostar tokens. Målet är att flytta befintliga analyser till rätt register **utan nya API-anrop**. Situationen kan upprepas, så det ska lösas med ett skript.

### Fakta om registret som skriptet måste respektera (se `analyzer.py`)

- Nyckeln är filens fullständiga Windows-sökväg.
- Rollerna är `primary` (har `analysis`), `secondary` (har `primary`, ibland `duplicate_of` och `identical_bytes`) och `broken` (har `reason`).
- `analysis.filepath` (PDF föredras, eftersom RIS-länken pekar dit) och `analysis.all_filepaths` innehåller sökvägar som måste uppdateras.
- Nyare poster har `size`, `mtime` och `sha256`. Använd `sha256` för att identifiera flyttade filer och filer som bytt namn. 787 äldre poster saknar både `sha256` och `size` (läget 2026-12-03). De matchas på filnamn, och träffen godtas bara om filens ändringstid är äldre än postens `processed`. Träffen markeras med `"match": "namn"` i loggen. En post som har `size` men inte `sha256` matchas på namn och storlek och markeras `"match": "namn+storlek"`; någon sådan post finns inte i arkivet i dag. Funktionen `unchanged_file()` gör jämförelsen, både i steg A och vid adoptionen.
- Registren innehåller bara filtyperna i `extensions` i `config.yaml`. `.md` och `.srt` analyseras inte och ska inte finnas med.
- Återanvänd hjälpfunktionerna i `analyzer.py` genom att importera dem, och skriv dem inte på nytt. Det gäller `load_log`, `save_log`, `entry_role`, `_rename_key`, `drop_group`, `detach_secondary`, `sha256_file`, `fingerprint`, `generate_word_report`, `generate_zotero_export` och `unanalyzed_files`. `main()` är skyddad av `if __name__ == "__main__"`, så importen är ofarlig.
- Windows skiljer inte på versaler och gemener. Jämför sökvägar på samma sätt som `reconcile_registry()`, alltså skiftlägesokänsligt mot den faktiska katalogposten.

### `recheck-json.py`, en mapp i taget

Anrop: `python recheck-json.py --folder <mapp> [<mapp> ...] [--check] [--root <arkivrot>]`

- Flera mappar kan anges, eller läsas ur en fil eller standard in med `--folders-from <fil eller ->`. Då startas Python en gång och filindexet byggs en gång. `import analyzer` tar omkring fem sekunder, så ett anrop per mapp tog 16 minuter för hela arkivet mot 21 sekunder i ett anrop.
- Med flera mappar körs steg A för alla mappar före steg B, så att adoptionen inte beror på mapparnas ordning.
- `--moved-log <fil>` pekar ut en annan logg än `logs/moved-files.json`. Den finns för test.

- `--root` hämtas från nyckeln `archive_root` i `config.yaml` om den inte anges.
- `--check` visar allt men skriver ingenting.
- En mapp med `analyzer/pending-batch.json` hoppas över, och det sägs i utskriften.

**Steg A: utgående poster** (filer som inte längre ligger i mappen)

1. Läs `<mapp>/analyzer/processed_files.json`. Saknas den, hoppa direkt till steg B.
2. Ta fram poster vars fil saknas och gruppera dem per verk (primary med alla sina secondaries).
3. Leta upp varje saknad fil under arkivroten:
   - Sök först på samma filnamn, skiftlägesokänsligt.
   - Om det inte ger något, jämför `sha256` mot filer med samma storlek. Det fångar omdöpta filer, till exempel `Facebook.srt` som blev `hawley-josh-jonathan-edwards-facebook.srt`.
   - Bekräfta alltid träffen med `sha256` när posten har en sådan.
   - Hittas filen på namn men med annan hash får den status `saknas` med skälet "ändrad efter flytten". Undantag: ligger den ändrade filen i en standardundermapp, och det bara finns en sådan kandidat, får den status `väntar` med skälet "standardundermapp: rapporter, ändrad efter analysen" och `"match": "ändrad"`. Den analyseras ändå inte om där. En sådan post flyttas aldrig in i ett register och adopteras inte, eftersom analysen inte längre beskriver filen. Bakgrund: 2026-12-03 rättades citattecknen i 43 docx-filer i `rapporter/`-mappar av Claude Code i en annan session, varav 20 hade registerposter.
   - Vid flera träffar gäller ordningen analyserad mapp, annan mapp, sist `_to_delete/`. Flera träffar på samma nivå loggas som `konflikt`.
   - Bygg filindexet (namn och storlek) en gång per körning och räkna bara hash för kandidater. Dropbox-mappen är stor och långsam.
4. Varje fil får ett av fyra utfall:
   1. **Flyttad till en analyserad mapp** (målmappen har `analyzer/processed_files.json`): flytta posten in i målregistret.
   2. **Väntar på beslut** (målmappen saknar analyzer): spara posten i `logs/moved-files.json`. Om målmappen är en standardundermapp (`rapporter`, `transkriberingar`, `tidsaxlar`, `extracts`) ska det anges, eftersom den då avsiktligt ligger utanför analysen.
   3. **Raderad** (filen hittas bara i `_to_delete/`): spara i `moved-files.json` med `new_path: null`. Lars raderar själv. `_to_delete/` finns bara för att Claude Cowork inte får radera filer. Ingen sökväg i register, RIS eller `moved-files.json` får peka dit.
   4. **Saknas** (filen hittas inte alls): spara i `moved-files.json`, så att analysen inte går förlorad.

   I alla fyra fallen tas posten bort ur källregistret, men först när den har sparats på det nya stället.
5. Grupper hanteras så här:
   - **Hela gruppen har flyttats till samma mapp:** flytta den som en enhet. Uppdatera nycklar, `primary`- och `duplicate_of`-referenser, `all_filepaths` och `analysis.filepath` (PDF-regeln).
   - **Gruppen har delats** (till exempel ligger EPUB kvar men PDF har flyttats): båda delarna behåller analysen. Kopiera `analysis` till en ny primärpost i målet. I källan blir en kvarvarande fil primary om det behövs, med `all_filepaths` justerad. Inga API-anrop. I `moved-files.json` blir det en post per verk och målmapp.
6. **Konflikt:** om målregistret redan har en post för den nya sökvägen ska målet inte röras. Logga konflikten. Två undantag och ett tillägg:
   - Har målets post samma `sha256` är filen redan analyserad där. Utfallet blir `flyttad` med skälet "fanns redan i målregistret", och posten tas bara bort ur källan.
   - Har en hel mapp flyttats med sitt register är käll- och målregister samma fil. Då byts bara nycklarna. Exempel: `the-last-reformation`, som flyttades från `pingstkarismatisk-historia-uppsatser-bocker` till `hyperkarismatik-trumpism`.
   - Pekar två poster ur olika verk på samma nya fil får det första verket filen och det andra blir `konflikt`.
7. **Fingeravtryck:** behåll `sha256`, `processed` (originalets analysdatum) och `schema_version`. Uppdatera `size` och `mtime` från filen på den nya platsen.

**Steg B: inkommande poster** (adoptera väntande analyser)

1. Läs `logs/moved-files.json`. Poster med status `väntar` vars nya sökväg ligger *direkt* i `<mapp>` (inte i en undermapp) adopteras in i `<mapp>/analyzer/processed_files.json`.
2. Skapa `analyzer/` bara om mappen ska analyseras, alltså om `analyzer/` redan finns eller om det ligger en `needs-analysis`-fil i mappen.
3. Kontrollera `sha256` före adoptionen, eftersom filen kan ha ändrats sedan dess. Om den har ändrats ska posten inte adopteras; låt analysen ta filen som ny.
4. Sätt status `adopterad` med datum och målregister.
5. Sök på nytt efter poster med status `saknas`. Hittas filen nu får posten det utfall som gäller för den nya platsen. Sökningen gäller poster vars `source_folder` är `<mapp>`, och alla filer i posten måste hittas på samma ställe.

Så här är steg B byggt:

- En post adopteras hel eller inte alls. Har någon fil i verket ändrats eller försvunnit får hela posten status `saknas` med skälet "ändrad efter flytten" eller "filen finns inte längre".
- Finns filen redan i registret med samma innehåll sätts status `adopterad` med skälet "fanns redan i registret", utan att registret ändras. Det täcker också en körning som avbröts mellan de två skrivningarna.
- Poster utan `sha256` jämförs på storlek, och poster som även saknar `size` på ändringstid mot `processed`. Två registerposter utan hash och storlek räknas som samma innehåll när de har samma `processed`.
- Ett nytt register som skapas genom adoption får en tidsstämpel en sekund före märkfilen `needs-analysis`. Då ser `analyze-all.sh` att mappen fortfarande väntar på analys.
- Registret sparas före `moved-files.json`.

**Steg C: Word-rapport och RIS**

- Om ett register har ändrats ska `analys-<mapp>.docx` och `zotero-import-<mapp>.ris` byggas om för både käll- och målmapp, utan API-anrop.
- Rapportbygget ligger i funktionen `write_reports()` i `analyzer.py`. Den används sist i en vanlig analys, av flaggan `--report-only` och av `recheck-json.py`, som importerar den i stället för att starta en ny Python-process.
- `python analyzer.py --folder <mapp> --report-only` bygger om rapport och RIS för hand. Den hoppar över filnamnskontrollen och ändrar inte registret.
- Är Word-rapporten öppen i Word hoppar `recheck-json.py` över mappen och skriver ut kommandot ovan. Den vanliga analysen väntar i stället på Enter.
- Känd svaghet: har ett register inga citerbara poster kvar skrivs ingen ny RIS-fil, och den gamla ligger kvar.
- Efter skrivningen återställer `recheck-json.py` registerfilens tidigare mtime. `analyze-all.sh` analyserar bara mappar där någon fil är nyare än JSON-filen, och en omskriven JSON-fil skulle annars gömma oanalyserade filer.

### `logs/moved-files.json`

- `logs/` är redan undantagen i `.gitignore`. Den gamla `logs/processed_files.json` är något annat och ska inte röras.
- Formatet är en lista av poster, en per verk (grupp):

```json
{
  "sha256": "<primärfilens hash>",
  "old_path": "C:\\...\\krick\\rapport-x.md",
  "new_path": "C:\\...\\krick\\rapporter\\rapport-x.md",
  "source_folder": "C:\\...\\krick",
  "destination_folder": "C:\\...\\krick\\rapporter",
  "status": "flyttad | väntar | adopterad | raderad | saknas | konflikt",
  "reason": "standardundermapp: rapporter",
  "detected": "2026-12-02T14:00:00",
  "resolved": null,
  "entries": { "<gammal nyckel>": { "...hela registerposten..." } }
}
```

- Utöver fälten ovan finns:
  - `new_paths`: gammal nyckel → ny sökväg för varje fil i posten. Behövs vid adoptionen, eftersom filerna i ett verk kan ha fått olika nya namn.
  - `match`: `"namn"` eller `"namn+storlek"` när posten saknade `sha256`, och `"ändrad"` när filen ligger i en standardundermapp men har ändrats efter analysen. Har verkets filer olika matchning anges den svagaste.
- `entries` är alltid fristående. Om gruppen har delats och primärposten ligger kvar i källan har en av filerna i posten gjorts till primärpost med en kopia av analysen.
- Även flyttar in i ett målregister loggas här, med status `flyttad` och `resolved` satt direkt. Listan kan då användas för att rätta Zotero-länkar.
- Filen ska vara idempotent: samma kombination av `sha256`, `old_path` och `new_path` läggs aldrig in två gånger. En upprepad körning uppdaterar bara status och skäl. `old_path` ingår eftersom `new_path` är `null` för raderade och saknade filer.
- Även `konflikt` sparas här och tas bort ur källregistret. Annars raderar `reconcile_registry()` posten vid nästa analys.
- Spara säkert: skriv till en temporär fil och ersätt sedan originalet med `os.replace`, med några omförsök. Dropbox kan låsa filer mitt i en skrivning. `save_log()` i `analyzer.py` gör detta och används både för registren och för `moved-files.json`.

### Terminalutskrift (läsbar för Lars)

Gruppera per utfall, på svenska, med sökvägar relativa till arkivroten. Exempel:

```
Kontrollerar karismatik-helande/hyperkarismatik-trumpism/krick (22 poster)
  Flyttade till analyserad mapp (0)
  Väntar på beslut – mappen saknar analyzer (12)
    rapport-krick-egen-historia-2019-2022.md  →  krick/rapporter/   [standardundermapp]
  Raderade (_to_delete) (5)
    BACKUP-ford-014155.docx
  Hittades inte (0)
  Oförändrade: 5
```

Med `--recheck-json` ska `analyze-all.sh` dessutom skriva en sammanställning på slutet: antal per utfall och vilka mappar som har väntande poster.

### `analyze-all.sh --recheck-json`

- Kör kontrollen i **två pass**, inte mapp för mapp tillsammans med analysen. Annars kan mapp A analyseras innan mapp B har kontrollerats, och då analyseras en fil som flyttats från B till A om på nytt.
  1. **Pass 1:** kör `recheck-json.py` på varje mapp som har `analyzer/processed_files.json`, och på varje mapp som har en `needs-analysis`-fil (för adoption).
  2. **Pass 2:** den vanliga analysloopen, oförändrad.
- `--dry-run` ska skicka `--check` vidare till `recheck-json.py`.
- Mapplistan skickas på standard in genom `cygpath -w -f -`. Python förstår inte Git Bash-sökvägar (`/c/Users/...`) när de kommer som text i stället för som argument.
- Med `--check` kan pass 1 inte förhandsvisa adoptioner som beror på samma körnings steg A, eftersom loggen då inte har skrivits.
- Använd samma Python som `run_analysis`: `"$SCRIPT_DIR/.venv/Scripts/python"`.
- Grenen för `needs-analysis` kör alltid `recheck-json.py` på mappen före analysen om `logs/moved-files.json` finns, även utan flaggan. Annars kan en ny mapp analysera om filer vars analys redan finns i loggen.
- Märkfilen `needs-analysis` räknas som onödig bara om `processed_files.json` är nyare än märkfilen. Förut räckte det att `analyzer/` fanns, men adoptionen skapar `analyzer/`.

### Testfall från omstruktureringen i december 2026

Kontrollerat mot disken 2026-12-02. Arkivet hade då 175 register med 2 273 poster, varav 65 poster i 27 register pekade på filer som saknas. Kör först med `--check` på dessa mappar:

| Mapp | Vad som ska hittas |
|---|---|
| `karismatik-helande/hyperkarismatik-trumpism/krick` | 22 poster, 15 saknade (docx och pdf). De flesta ligger i `rapporter/` och `transkriberingar/`. 5 BACKUP-filer är raderade och ska få status `saknas`. |
| `karismatik-helande/angelologi-demonologi-spiritual-warfare` | 66 poster, 2 saknade: `chatgpt-katolsk-exorcismlara-och-exorcismpraxis.docx` och `angelos-i-nt-b2026-tematiskt.docx` |
| `karismatik-helande/hyperkarismatik-trumpism` | 33 poster, 0 saknade. Ska ge "Oförändrade: 33". |

Registret för den upplösta mappen `rapporter-transkriberingar` raderades 2026-12-02. Filerna därifrån analyseras om på sin nya plats, och någon flagga för register utan mapp behövs inte. `skapelse-evolution-vetenskap/4-views-bok/efterdebatt` har aldrig analyserats och är inget testfall.

### Utanför uppdraget, men värt att notera

- RIS-filer som redan har importerats till Zotero har L1-länkar till de gamla sökvägarna. Listan i `moved-files.json` kan användas senare för att rätta länkarna.
- `analyzer/verk-koordinater.json` refererar till filnamn i fältet `file`. Skillen skapa-verk-koordinater tar själv bort poster vars fil har flyttats.
