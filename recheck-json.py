"""Kontrollerar ett analysregister mot filerna på disk.

Hittar poster i <mapp>/analyzer/processed_files.json vars fil inte längre
ligger i mappen, och grupperar dem per verk. Gör inga API-anrop.

Anrop: python recheck-json.py --folder <mapp> [<mapp> ...] [--check] [--root <arkivrot>]
       python recheck-json.py --folders-from <fil eller -> [--check]

Med flera mappar byggs filindexet en gång för hela körningen, och en
sammanställning skrivs på slutet.

Steg A, utgående poster: filer som har flyttats till en analyserad mapp får
sina poster inlagda i målmappens register. Övriga utfall (väntar, raderad,
saknas och konflikt) sparas i logs/moved-files.json. I båda fallen tas
posterna sedan bort ur källregistret.

Steg B, inkommande poster: väntande poster i moved-files.json vars fil nu
ligger direkt i mappen adopteras in i mappens register. Poster som tidigare
inte hittades söks på nytt.

Steg C, rapport och RIS: för varje register som har ändrats byggs
analys-<mapp>.docx och zotero-import-<mapp>.ris om ur registret.
"""
import argparse
import contextlib
import copy
import io
import os
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

# Hjälpfunktionerna återanvänds ur analyzer.py i stället för att skrivas om.
# Importen ställer också om utskriften till UTF-8, så att å, ä och ö fungerar.
from analyzer import (_ANALYSIS_PRIORITY, _rename_key, check_file_locked, detach_secondary,
                      entry_role, load_config, load_log, registry_index, save_log,
                      sha256_file, write_reports)

# Loggen över flyttade filer ligger i projektets logs-mapp
MOVED_LOG = Path(__file__).parent / "logs" / "moved-files.json"

# Undermappar som avsiktligt ligger utanför analysen
STANDARD_SUBFOLDERS = {"rapporter", "transkriberingar", "tidsaxlar", "extracts"}

# Mapp för filer som Lars ska radera. Ingen sökväg får peka hit.
TO_DELETE = "_to_delete"

# Mappar som inte innehåller dokument och inte tas med i filindexet
SKIP_DIRS = {"analyzer"}

# Utfallen i den ordning de skrivs ut
OUTCOMES = [
    ("flyttad", "Flyttade till analyserad mapp"),
    ("väntar", "Väntar på beslut – mappen saknar analyzer"),
    ("raderad", "Raderade (_to_delete)"),
    ("saknas", "Hittades inte"),
    ("konflikt", "Konflikter"),
]


def parse_args():
    parser = argparse.ArgumentParser(description="Kontrollera ett analysregister mot filerna på disk")
    parser.add_argument("--folder", nargs="+", default=[], metavar="MAPP",
                        help="En eller flera mappar vars register ska kontrolleras")
    parser.add_argument("--folders-from", metavar="FIL",
                        help="Läs mappar ur en fil, en per rad. Ett bindestreck (-) läser från standard in.")
    parser.add_argument("--check", action="store_true", help="Visa allt men skriv ingenting")
    parser.add_argument("--root", help="Arkivets rot (annars archive_root i config.yaml)")
    parser.add_argument("--moved-log", default=str(MOVED_LOG),
                        help="Loggen över flyttade filer (annars logs/moved-files.json); mest för test")
    return parser.parse_args()


# Sökväg relativt arkivroten, med snedstreck, för läsbar utskrift
def relative(path, root):
    try:
        return Path(path).relative_to(root).as_posix()
    except ValueError:
        # Sökvägen ligger utanför arkivroten – visa den som den är
        return str(path)


# Finns filen på disk? Windows skiljer inte på versaler och gemener, så
# namnet jämförs mot den faktiska katalogposten, på samma sätt som
# reconcile_registry() i analyzer.py. dir_cache gör att varje mapp bara
# läses en gång.
def exists_on_disk(key, dir_cache):
    p = Path(key)
    d = p.parent
    if d not in dir_cache:
        dir_cache[d] = {e.name.lower() for e in d.iterdir()} if d.is_dir() else set()
    return p.name.lower() in dir_cache[d]


# Nycklarna till de poster vars fil saknas
def find_missing(log):
    dir_cache = {}
    return [key for key in log if not exists_on_disk(key, dir_cache)]


# Vilket verk hör posten till? Verket identifieras av primärpostens nyckel.
def work_key(log, key):
    entry = log[key]
    if entry_role(entry) == "secondary" and entry.get("primary") in log:
        return entry["primary"]
    # Primärposter, trasiga poster och sekundära poster utan primärpost
    # bildar ett eget verk
    return key


# Gruppera de saknade posterna per verk. Returnerar en lista av uppslagsverk:
#   primary – primärpostens nyckel
#   members – alla poster i verket (primärposten och dess sekundära)
#   missing – de av dem vars fil saknas
#   remaining – de av dem vars fil ligger kvar
def group_by_work(log, missing):
    missing_set = set(missing)
    works = {}
    for key in missing:
        primary = work_key(log, key)
        if primary in works:
            continue
        members = [primary] + [k for k, v in log.items() if v.get("primary") == primary and k != primary]
        works[primary] = {
            "primary": primary,
            "members": members,
            "missing": [k for k in members if k in missing_set],
            "remaining": [k for k in members if k not in missing_set],
        }
    return list(works.values())


# Gå igenom hela arkivet en gång och bygg två uppslagsverk:
#   by_name – filnamn i gemener → sökvägar
#   by_size – storlek i byte → sökvägar
# Inga filer öppnas här; namn och storlek kommer ur kataloglistningen.
def build_index(root):
    by_name = defaultdict(list)
    by_size = defaultdict(list)
    stack = [str(root)]
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue  # mappen går inte att läsa – hoppa över den
        for e in entries:
            if e.is_dir(follow_symlinks=False):
                if e.name.lower() not in SKIP_DIRS and not e.name.startswith("."):
                    stack.append(e.path)
            elif e.is_file(follow_symlinks=False):
                by_name[e.name.lower()].append(e.path)
                by_size[e.stat().st_size].append(e.path)
    return by_name, by_size


# En fils hash. Varje fil hashas högst en gång per körning.
def file_hash(path, hash_cache):
    if path not in hash_cache:
        try:
            hash_cache[path] = sha256_file(path)
        except OSError:
            hash_cache[path] = None  # låst eller oläsbar fil räknas som ingen träff
    return hash_cache[path]


# Leta upp en saknad fil i indexet. Returnerar (träffar, matchningssätt, skäl).
# Först prövas filer med samma namn, sedan filer med samma storlek. Hashen
# räknas bara för dessa kandidater och sparas i hash_cache.
# Är filen oförändrad sedan posten skrevs? Det starkaste belägg som posten
# har används. Returnerar hur jämförelsen gjordes, eller None om filen
# inte stämmer med posten:
#   "sha256"        – posten har en hash, och filen har samma
#   "namn+storlek"  – ingen hash, men storleken stämmer
#   "namn"          – varken hash eller storlek (de äldsta posterna). Då
#                     godtas filen om den senast ändrades före analysen.
def unchanged_file(path, entry, hash_cache):
    if entry.get("sha256"):
        return "sha256" if file_hash(path, hash_cache) == entry["sha256"] else None
    if entry.get("size") is not None:
        return "namn+storlek" if os.path.getsize(path) == entry["size"] else None
    try:
        analysed = datetime.fromisoformat(entry["processed"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return None  # utan analysdatum finns inget att jämföra med
    return "namn" if os.path.getmtime(path) < analysed else None


# En fil som har ändrats efter analysen räknas normalt som saknad. Undantaget
# är när den ligger i en standardundermapp: där analyseras den ändå inte om,
# så det räcker att veta var den finns. Returnerar samma tre värden som
# find_hits. Träffen godtas bara när den är entydig.
def changed_hits(same_name):
    if not same_name:
        return [], None, None
    standard = [p for p in same_name
                if Path(p).parent.name.lower() in STANDARD_SUBFOLDERS
                and TO_DELETE not in [part.lower() for part in Path(p).parts]]
    if len(standard) == 1:
        return standard, "ändrad", None
    return [], None, "ändrad efter flytten"


def find_hits(key, entry, index, hash_cache):
    by_name, by_size = index
    sha = entry.get("sha256")
    size = entry.get("size")
    same_name = by_name.get(Path(key).name.lower(), [])

    def digest(path):
        return file_hash(path, hash_cache)

    if sha:
        hits = [p for p in same_name if digest(p) == sha]
        if not hits:
            # Filen kan ha bytt namn: jämför hash mot filer med samma storlek
            hits = [p for p in by_size.get(size, []) if p not in same_name and digest(p) == sha]
        if hits:
            return hits, "sha256", None
        return changed_hits(same_name)

    # Äldre post utan sha256: filen måste ha samma namn. Storleken avgör om
    # posten har en, annars filens ändringstid (se unchanged_file).
    matches = {p: unchanged_file(p, entry, hash_cache) for p in same_name}
    hits = [p for p in same_name if matches[p]]
    if hits:
        return hits, matches[hits[0]], None
    return changed_hits(same_name)


def in_to_delete(path, root):
    return TO_DELETE in [part.lower() for part in Path(path).relative_to(root).parts]


def registry_path(folder):
    return Path(folder) / "analyzer" / "processed_files.json"


# Hämta en mapps register. Varje register läses bara en gång och delas sedan
# av alla som frågar, så att ändringar hamnar i ett och samma objekt – även
# när käll- och målmapp är samma mapp. Nyckeln är mappens sökväg i gemener.
def get_registry(registries, folder):
    cache_key = os.path.normcase(str(folder))
    if cache_key not in registries:
        registries[cache_key] = {"folder": Path(folder), "log": load_log(registry_path(folder)),
                                 "changed": False}
    return registries[cache_key]


# Spara ett register och återställ filens tidsstämpel. analyze-all.sh
# analyserar bara mappar där någon fil är nyare än registret, och en
# nyskriven registerfil skulle annars gömma oanalyserade filer.
def save_registry(registry):
    folder = registry["folder"]
    path = registry_path(folder)
    if path.exists():
        before = path.stat()
        save_log(path, registry["log"])
        os.utime(path, (before.st_atime, before.st_mtime))
        return
    # Nytt register, skapat genom adoption. Det får en tidsstämpel strax före
    # märkfilen needs-analysis, så att analyze-all.sh ser att mappen
    # fortfarande väntar på analys.
    save_log(path, registry["log"])
    marker = folder / "needs-analysis"
    if marker.exists():
        earlier = marker.stat().st_mtime - 1
        os.utime(path, (earlier, earlier))


# Beskriver två registerposter samma innehåll? Hashen avgör när båda har en.
# Äldre poster utan sha256 jämförs på storlek. De äldsta har inte heller
# storlek; då jämförs analysdatumet, som följer med posten när den flyttas
# och är angivet på mikrosekunden.
def same_content(a, b):
    if a.get("sha256") and b.get("sha256"):
        return a["sha256"] == b["sha256"]
    if a.get("size") is not None and b.get("size") is not None:
        return a["size"] == b["size"]
    return a.get("processed") is not None and a.get("processed") == b.get("processed")


# Avgör utfallet för en saknad fil utifrån träffarna. Returnerar ett
# uppslagsverk med status, new_path, reason, match och already.
def classify(entry, hits, match, reason, root, registries):
    outcome = {"status": "saknas", "new_path": None, "reason": reason, "match": match,
               "already": False}
    if not hits:
        return outcome

    # Nivå 0: analyserad mapp, nivå 1: annan mapp, nivå 2: _to_delete
    def level(path):
        if in_to_delete(path, root):
            return 2
        return 0 if registry_path(Path(path).parent).exists() else 1

    best = min(level(p) for p in hits)
    chosen = [p for p in hits if level(p) == best]

    if match == "ändrad":
        # Filen ligger i en standardundermapp men har ändrats efter analysen.
        # Den får vänta, men aldrig flyttas in i ett register: analysen
        # beskriver inte längre filens innehåll.
        if best != 1:
            outcome["reason"] = "ändrad efter flytten"
            return outcome
        dest = Path(chosen[0]).parent
        outcome.update(status="väntar", new_path=chosen[0],
                       reason=f"standardundermapp: {dest.name.lower()}, ändrad efter analysen")
        return outcome

    if best == 2:
        outcome["status"] = "raderad"
        return outcome
    if len(chosen) > 1:
        outcome["status"] = "konflikt"
        outcome["reason"] = "flera träffar: " + ", ".join(relative(p, root) for p in chosen)
        return outcome

    new_path = chosen[0]
    dest = Path(new_path).parent
    outcome["new_path"] = new_path
    if best == 0:
        target = get_registry(registries, dest)["log"]
        existing = registry_index(target).get(os.path.normcase(new_path))
        if existing is None:
            outcome["status"] = "flyttad"
        elif same_content(entry, target[existing]):
            # Samma fil är redan registrerad i målet. Då finns analysen där,
            # och posten behöver bara tas bort ur källregistret.
            outcome["status"] = "flyttad"
            outcome["already"] = True
            outcome["reason"] = "fanns redan i målregistret"
        else:
            outcome["status"] = "konflikt"
            outcome["reason"] = "målregistret har en annan post för sökvägen"
    else:
        outcome["status"] = "väntar"
        if dest.name.lower() in STANDARD_SUBFOLDERS:
            outcome["reason"] = f"standardundermapp: {dest.name.lower()}"
    return outcome


# Två poster ur olika verk kan peka ut samma fil som sin nya plats, till
# exempel två gamla kopior med samma innehåll. Det första verket får filen;
# de övriga blir konflikter.
def mark_double_claims(works, outcomes):
    claimed = {}
    for work in works:
        for key in work["missing"]:
            outcome = outcomes[key]
            if outcome["status"] not in ("flyttad", "väntar"):
                continue
            owner = claimed.setdefault(os.path.normcase(outcome["new_path"]), work["primary"])
            if owner != work["primary"]:
                outcome["status"] = "konflikt"
                outcome["reason"] = f"samma fil som {Path(owner).name} pekar på"
                outcome["already"] = False


# En utskriftsrad för en saknad fil
def describe(key, outcome, folder, root):
    line = Path(key).name
    new_path = outcome["new_path"]
    if new_path:
        dest = Path(new_path).parent
        # Mål inuti källmappen visas kort, som "krick/rapporter/"
        base = folder.parent if dest.is_relative_to(folder) else root
        line += f"  →  {relative(dest, base)}/"
        if Path(new_path).name != Path(key).name:
            line += Path(new_path).name
    notes = []
    if (outcome["reason"] or "").startswith("standardundermapp"):
        notes.append("standardundermapp")
    elif outcome["reason"]:
        notes.append(outcome["reason"])
    if outcome["match"] == "ändrad":
        notes.append("ändrad efter analysen")
    elif outcome["match"] == "namn+storlek":
        notes.append("matchad på namn och storlek")
    elif outcome["match"] == "namn":
        notes.append("matchad på namn")
    return line + "".join(f"   [{n}]" for n in notes)


# Filformatens prioritet vid val av primärpost: epub före pdf före övriga
def by_priority(keys):
    return sorted(keys, key=lambda k: (_ANALYSIS_PRIORITY.get(Path(k).suffix.lower(), 99), k))


# Plocka ut en del av ett verk som fristående kopior, fortfarande med de
# gamla nycklarna. Följer primärposten inte med blir en av filerna ny
# primärpost med en kopia av analysen, så att delen klarar sig själv.
def extract_portion(log, work, keys):
    # deepcopy ger kopior som inte påverkas när källregistret ändras senare
    entries = {k: copy.deepcopy(log[k]) for k in keys}
    primary = work["primary"]
    source = log[primary]
    if "analysis" not in source:
        return entries  # trasig post eller sekundär post utan primärpost

    if primary in keys:
        lead = primary
    else:
        lead = by_priority(keys)[0]
        own = entries[lead]
        entries[lead] = {
            **{f: source[f] for f in ("role", "schema_version", "title", "author", "processed") if f in source},
            "analysis": copy.deepcopy(source["analysis"]),
            **{f: own[f] for f in ("size", "mtime", "sha256") if f in own},
        }

    others = [k for k in keys if k != lead]
    analysis = entries[lead]["analysis"]
    analysis["all_filepaths"] = [lead] + others
    # RIS-länken ska peka på en fil i delen, helst en PDF
    if analysis.get("filepath") not in keys:
        pdf_paths = [k for k in [lead] + others if Path(k).suffix.lower() == ".pdf"]
        analysis["filepath"] = pdf_paths[0] if pdf_paths else lead
    for k in others:
        entries[k]["primary"] = lead
        if "duplicate_of" in entries[k]:
            entries[k]["duplicate_of"] = lead
    # Primärposten först, så att den vinner om två poster pekar på samma fil
    return {k: entries[k] for k in [lead] + others}


# Byt de gamla nycklarna mot de nya sökvägarna. sha256, processed och
# schema_version behålls; size och mtime hämtas från filen på den nya platsen.
def rekey(entries, new_paths):
    result = {}
    for old, entry in entries.items():
        new = new_paths[old]
        if new in result:
            continue  # två gamla poster pekar på samma fil – den första gäller
        entry = copy.deepcopy(entry)
        st = Path(new).stat()
        entry["size"] = st.st_size
        entry["mtime"] = st.st_mtime
        result[new] = entry
    for old, new in new_paths.items():
        _rename_key(result, old, new)
    for entry in result.values():
        analysis = entry.get("analysis")
        if analysis and analysis.get("all_filepaths"):
            # dict.fromkeys tar bort dubbletter men behåller ordningen
            analysis["all_filepaths"] = list(dict.fromkeys(analysis["all_filepaths"]))
    return result


# Går delen att lägga in i ett register? En sekundär post utan analys kan
# inte stå för sig själv; den filen får analyseras som ny i stället.
def can_stand_alone(entries):
    return all(entry_role(e) != "secondary" for e in entries.values()) or \
        any("analysis" in e for e in entries.values())


# Planera vad som ska göras med varje verk. Verkets saknade filer delas upp
# efter utfall och målmapp; oftast blir det en enda del. Varje del får en
# post till moved-files.json. Returnerar en lista med ett uppslagsverk per verk:
#   work – verket, keys – alla nycklar som ska bort ur källregistret,
#   portions – delarna, var och en med status, dest, already, entries,
#              new_paths och record
def build_plan(log, works, outcomes, folder):
    now = datetime.now().isoformat(timespec="seconds")
    plan = []
    for work in works:
        groups = defaultdict(list)
        for key in work["missing"]:
            o = outcomes[key]
            dest = str(Path(o["new_path"]).parent) if o["new_path"] else None
            groups[(o["status"], dest, o["already"])].append(key)

        portions = []
        for (status, dest, already), keys in groups.items():
            entries = extract_portion(log, work, keys)
            lead = next(iter(entries))
            new_paths = {k: outcomes[k]["new_path"] for k in keys}
            record = {
                "sha256": entries[lead].get("sha256"),
                "old_path": lead,
                "new_path": new_paths[lead],
                "source_folder": str(folder),
                "destination_folder": dest,
                "status": status,
                "reason": outcomes[lead]["reason"],
                "detected": now,
                # En flytt in i ett register är avklarad direkt
                "resolved": now if status == "flyttad" else None,
                "entries": entries,
                "new_paths": new_paths,
            }
            # Anteckna den svagaste matchningen bland verkets filer
            kinds = {outcomes[k]["match"] for k in keys}
            for kind in ("ändrad", "namn", "namn+storlek"):
                if kind in kinds:
                    record["match"] = kind
                    break
            portions.append({"status": status, "dest": dest, "already": already,
                             "entries": entries, "new_paths": new_paths, "record": record})
        plan.append({"work": work, "keys": list(work["missing"]), "portions": portions})
    return plan


# Lägg in nya poster i den befintliga listan. Samma fil (hash, gammal och ny
# sökväg) läggs aldrig in två gånger; en upprepad körning uppdaterar bara
# status och skäl. Returnerar antalet nya poster.
def merge_records(moved, records):
    def identity(r):
        return (r.get("sha256"), r.get("old_path"), r.get("new_path"))

    existing = {identity(r): r for r in moved}
    added = 0
    for record in records:
        old = existing.get(identity(record))
        if old is None:
            moved.append(record)
            existing[identity(record)] = record
            added += 1
        elif old.get("status") != "adopterad":
            old["status"] = record["status"]
            old["reason"] = record["reason"]
    return added


# Gör en kvarvarande fil till primärpost när den gamla primärposten tas bort.
# Analysen följer med oförändrad, utom sökvägarna.
def promote(log, old, remaining):
    new = by_priority(remaining)[0]
    old_entry = log.pop(old)
    new_entry = log[new]
    analysis = old_entry["analysis"]

    files = [p for p in (analysis.get("all_filepaths") or []) if p != old]
    if new not in files:
        files.insert(0, new)
    analysis["all_filepaths"] = files
    # RIS-länken ska peka på en fil som finns kvar, helst en PDF
    if analysis.get("filepath") not in files:
        pdf_paths = [p for p in files if Path(p).suffix.lower() == ".pdf"]
        analysis["filepath"] = pdf_paths[0] if pdf_paths else new

    log[new] = {
        **{f: old_entry[f] for f in ("role", "schema_version", "title", "author", "processed") if f in old_entry},
        "analysis": analysis,
        **{f: new_entry[f] for f in ("size", "mtime", "sha256") if f in new_entry},
    }
    # Övriga filer i verket ska peka på den nya primärposten
    _rename_key(log, old, new)
    return new


# Ta bort ett verks sparade poster ur källregistret
def remove_from_registry(log, work, keys):
    removed = set(keys)
    primary = work["primary"]
    remaining = [k for k in work["members"] if k not in removed and k in log]
    if primary in removed and remaining and entry_role(log[primary]) == "primary":
        promote(log, primary, remaining)
        removed.discard(primary)
    for key in removed:
        if key not in log:
            continue
        if entry_role(log[key]) == "secondary":
            detach_secondary(log, key)  # rättar även primärpostens all_filepaths
        else:
            del log[key]


# Filindexet byggs första gången det behövs och återanvänds sedan
def get_index(ctx):
    if ctx["index"] is None:
        started = time.perf_counter()
        ctx["index"] = build_index(ctx["root"])
        files = sum(len(paths) for paths in ctx["index"][0].values())
        # Skrivs till den riktiga utskriften även när steg B:s utskrift fångas upp
        print(f"  Filindex: {files} filer på {time.perf_counter() - started:.1f} s", file=ctx["stdout"])
    return ctx["index"]


# Leta upp en fil och avgör utfallet
def locate(ctx, key, entry):
    hits, match, reason = find_hits(key, entry, get_index(ctx), ctx["hash_cache"])
    return classify(entry, hits, match, reason, ctx["root"], ctx["registries"])


def same_folder(a, b):
    return a is not None and os.path.normcase(str(a)) == os.path.normcase(str(b))


# Steg A: utgående poster – filer som inte längre ligger i mappen
def step_a(ctx, folder):
    root = ctx["root"]
    source = get_registry(ctx["registries"], folder)
    log = source["log"]
    missing = find_missing(log)
    works = group_by_work(log, missing)

    outcomes = {key: locate(ctx, key, log[key]) for key in missing}
    mark_double_claims(works, outcomes)

    # Till sammanställningen
    for outcome in outcomes.values():
        ctx["totals"][outcome["status"]] += 1
        if outcome["status"] == "väntar":
            ctx["waiting_now"][str(Path(outcome["new_path"]).parent)] += 1

    for status, heading in OUTCOMES:
        keys = [k for k in missing if outcomes[k]["status"] == status]
        print(f"  {heading} ({len(keys)})")
        for key in keys:
            print(f"    {describe(key, outcomes[key], folder, root)}")
    print(f"  Oförändrade: {len(log) - len(missing)}")

    split = [w for w in works if w["remaining"]]
    if split:
        print(f"  Delade grupper ({len(split)})")
        for work in split:
            kept = ", ".join(Path(k).name for k in work["remaining"])
            print(f"    {Path(work['primary']).name} – kvar i mappen: {kept}")

    plan = build_plan(log, works, outcomes, folder)
    if not plan:
        return
    portions = [p for item in plan for p in item["portions"]]
    records = [p["record"] for p in portions]
    # Delar som ska in i ett målregister
    to_insert = [p for p in portions if p["status"] == "flyttad" and not p["already"]]
    removed_count = sum(len(item["keys"]) for item in plan)
    moved_path = ctx["moved_path"]

    if ctx["check"]:
        print(f"  --check: {len(records)} poster skulle sparas i {moved_path.name}, "
              f"{removed_count} poster tas bort ur registret och "
              f"{sum(len(p['entries']) for p in to_insert)} läggas in i målregister. Inget har skrivits.")
        return

    # Ordningen är viktig: först sparas analyserna i moved-files.json, sedan
    # målregistren och sist källregistret. Avbryts körningen på vägen finns
    # analyserna på minst ett ställe, och nästa körning rättar till resten.
    moved = load_log(moved_path) or []
    added = merge_records(moved, records)
    save_log(moved_path, moved)

    # Delarna är redan uttagna som kopior, så källregistret kan rensas först.
    # Det måste ske före inläggningen när käll- och målregister är samma.
    for item in plan:
        remove_from_registry(log, item["work"], item["keys"])
    source["changed"] = True

    inserted = 0
    for portion in to_insert:
        if not can_stand_alone(portion["entries"]):
            names = ", ".join(Path(k).name for k in portion["entries"])
            print(f"  Saknar analys, analyseras som ny i målmappen: {names}")
            continue
        target = get_registry(ctx["registries"], portion["dest"])
        new_entries = rekey(portion["entries"], portion["new_paths"])
        target["log"].update(new_entries)
        target["changed"] = True
        inserted += len(new_entries)

    save_changed(ctx, last=source)
    print(f"  Sparat: {added} nya poster i {moved_path.name}, {removed_count} poster borttagna "
          f"ur registret, {inserted} inlagda i målregister ({len(log)} kvar här).")


# Spara alla ändrade register. Registret i last sparas sist.
def save_changed(ctx, last=None):
    changed = [r for r in ctx["registries"].values() if r["changed"]]
    for registry in sorted(changed, key=lambda r: r is last):
        save_registry(registry)
        registry["changed"] = False
        # Mappens rapport och RIS stämmer inte längre med registret
        ctx["rebuild"][os.path.normcase(str(registry["folder"]))] = registry


# Sök på nytt efter poster som tidigare inte hittades. Hittas alla filer i
# posten nu, på samma ställe, får posten det utfall som gäller där.
# Returnerar utskriftsrader för de återfunna.
def retry_missing(ctx, folder, moved, now):
    lines = []
    for record in moved:
        if record["status"] != "saknas" or not same_folder(record["source_folder"], folder):
            continue
        outcomes = {key: locate(ctx, key, entry) for key, entry in record["entries"].items()}
        # En mängd tar bort dubbletter: har alla filer samma utfall och
        # målmapp innehåller den ett enda element
        results = {(o["status"], str(Path(o["new_path"]).parent) if o["new_path"] else None, o["already"])
                   for o in outcomes.values()}
        if len(results) != 1:
            continue
        status, dest, already = next(iter(results))
        if status == "saknas":
            continue
        lead = record["old_path"]
        new_paths = {key: o["new_path"] for key, o in outcomes.items()}
        lines.append(f"{describe(lead, outcomes[lead], folder, ctx['root'])}   [{status}]")
        if ctx["check"]:
            continue
        if status == "flyttad" and not already and can_stand_alone(record["entries"]):
            target = get_registry(ctx["registries"], dest)
            target["log"].update(rekey(record["entries"], new_paths))
            target["changed"] = True
        record.update(status=status, reason=outcomes[lead]["reason"], new_path=new_paths[lead],
                      new_paths=new_paths, destination_folder=dest,
                      resolved=now if status == "flyttad" else None)
    return lines


# Får en väntande post adopteras in i registret? Returnerar (status, skäl).
# Filerna ska finnas kvar och vara oförändrade sedan flytten upptäcktes.
def adoption_verdict(record, target_log, hash_cache):
    index = registry_index(target_log)
    already = 0
    for old, entry in record["entries"].items():
        new = record["new_paths"][old]
        if not Path(new).is_file():
            return "saknas", "filen finns inte längre"
        if not unchanged_file(new, entry, hash_cache):
            return "saknas", "ändrad efter flytten"
        existing = index.get(os.path.normcase(new))
        if existing is not None:
            if same_content(entry, target_log[existing]):
                already += 1
            else:
                return "konflikt", "registret har en annan post för sökvägen"
    if already == len(record["entries"]):
        return "adopterad", "fanns redan i registret"
    if already:
        return "konflikt", "delar av verket finns redan i registret"
    if not can_stand_alone(record["entries"]):
        return "saknas", "saknar analys"
    return "adopterad", None


# Steg B: inkommande poster – adoptera väntande analyser ur moved-files.json
def step_b(ctx, folder):
    moved_path = ctx["moved_path"]
    moved = load_log(moved_path) or []
    if not moved:
        return
    root = ctx["root"]
    now = datetime.now().isoformat(timespec="seconds")

    found = retry_missing(ctx, folder, moved, now)
    if found:
        print(f"  Återfunna, tidigare saknade ({len(found)})")
        for line in found:
            print(f"    {line}")

    # Poster vars nya plats är direkt i den här mappen
    waiting = [r for r in moved if r["status"] == "väntar" and same_folder(r["destination_folder"], folder)]
    adopted, rejected = [], []
    if waiting:
        # analyzer/ skapas bara i mappar som ska analyseras
        marker = folder / "needs-analysis"
        if not ((folder / "analyzer").is_dir() or marker.exists()):
            print(f"  Väntande poster i {moved_path.name}: {len(waiting)} (mappen analyseras inte)")
            waiting = []
        target = get_registry(ctx["registries"], folder)
        for record in waiting:
            status, reason = adoption_verdict(record, target["log"], ctx["hash_cache"])
            origin = relative(record["source_folder"], root)
            name = Path(record["new_path"]).name
            if status == "adopterad":
                adopted.append(f"{name}  ←  {origin}/" + (f"   [{reason}]" if reason else ""))
            else:
                rejected.append(f"{name}   [{reason}]")
            if ctx["check"]:
                continue
            if status == "adopterad":
                if reason is None:
                    target["log"].update(rekey(record["entries"], record["new_paths"]))
                    target["changed"] = True
                record.update(status=status, reason=reason, resolved=now,
                              registry=str(registry_path(folder)))
            else:
                record.update(status=status, reason=reason)

    ctx["totals"]["återfunna"] += len(found)
    ctx["totals"]["adopterad"] += len(adopted)
    ctx["totals"]["inte adopterad"] += len(rejected)

    if adopted:
        print(f"  Adopterade ur {moved_path.name} ({len(adopted)})")
        for line in adopted:
            print(f"    {line}")
    if rejected:
        print(f"  Inte adopterade ({len(rejected)})")
        for line in rejected:
            print(f"    {line}")

    if not (found or adopted or rejected):
        return
    if ctx["check"]:
        print("  --check: inget har skrivits.")
        return
    # Registren sparas före loggen. Avbryts körningen däremellan står posten
    # kvar som väntande, och nästa körning ser att filen redan finns i registret.
    save_changed(ctx)
    save_log(moved_path, moved)


# Steg C: bygg om Word-rapport och RIS för de mappar vars register har ändrats
def step_c(ctx):
    for registry in ctx["rebuild"].values():
        folder = registry["folder"]
        print(f"Bygger om rapport och RIS för {relative(folder, ctx['root'])}")
        report = folder / "analyzer" / f"analys-{folder.name}.docx"
        # generate_word_report väntar på Enter om filen är öppen i Word.
        # Här ska inget stanna och vänta, så den mappen hoppas över.
        if report.exists() and check_file_locked(report):
            print(f"  Rapporten är öppen i Word och byggs inte om: {report.name}")
            print(f"  Stäng filen och kör: python analyzer.py --folder \"{folder}\" --report-only")
            continue
        try:
            write_reports(registry["log"], str(folder), ctx["extensions"])
        except Exception as e:
            # Ett fel här får inte stoppa övriga mappar; registren är redan sparade
            print(f"  Rapporten kunde inte byggas: {e}")


# Ska mappen kontrolleras? Skriver ut skälet om den hoppas över.
def is_ready(ctx, folder):
    label = relative(folder, ctx["root"])
    if not folder.is_dir():
        print(f"Kontrollerar {label}: mappen finns inte, hoppas över")
        return False
    # En inskickad batch har filer som ännu inte står i registret. Mappen
    # lämnas orörd tills batchen har hämtats.
    if (folder / "analyzer" / "pending-batch.json").exists():
        print(f"Kontrollerar {label}: väntande batch, mappen hoppas över")
        ctx["totals"]["hoppade över (väntande batch)"] += 1
        return False
    return True


# Steg A för en mapp, med rubrik
def run_step_a(ctx, folder):
    label = relative(folder, ctx["root"])
    if registry_path(folder).exists():
        print(f"Kontrollerar {label} ({len(get_registry(ctx['registries'], folder)['log'])} poster)")
        step_a(ctx, folder)
    else:
        print(f"Kontrollerar {label}: inget register, steg A hoppas över")


# Steg B för en mapp. Utskriften fångas upp först, så att rubriken bara
# skrivs för mappar där steg B har något att säga.
def run_step_b(ctx, folder):
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        step_b(ctx, folder)
    if buffer.getvalue():
        print(f"Inkommande till {relative(folder, ctx['root'])}")
        print(buffer.getvalue(), end="")


# Sammanställning efter en körning med flera mappar: antal per utfall och
# vilka mappar som har väntande poster
def print_summary(ctx, folder_count):
    totals = ctx["totals"]
    root = ctx["root"]
    print("Sammanställning")
    print(f"  Kontrollerade mappar: {folder_count}")
    for status, heading in OUTCOMES:
        print(f"  {heading}: {totals[status]}")
    extra = [("återfunna", "Återfunna, tidigare saknade"), ("adopterad", "Adopterade"),
             ("inte adopterad", "Inte adopterade"),
             ("hoppade över (väntande batch)", "Mappar med väntande batch, hoppade över")]
    for name, heading in extra:
        if totals[name]:
            print(f"  {heading}: {totals[name]}")

    # Väntande poster: det som står i loggen, plus det som den här körningen
    # skulle ha lagt dit om den inte hade körts med --check
    waiting = Counter()
    for record in load_log(ctx["moved_path"]) or []:
        if record["status"] == "väntar":
            waiting[record["destination_folder"]] += len(record["entries"])
    if ctx["check"]:
        waiting.update(ctx["waiting_now"])

    standard = {d: n for d, n in waiting.items() if Path(d).name.lower() in STANDARD_SUBFOLDERS}
    decide = {d: n for d, n in waiting.items() if d not in standard}
    if standard:
        print(f"  Väntande i standardundermappar: {sum(standard.values())} filer i {len(standard)} mappar "
              f"(ligger avsiktligt utanför analysen)")
    if decide:
        print(f"  Mappar med väntande poster som behöver beslut ({len(decide)})")
        for dest, count in sorted(decide.items()):
            print(f"    {relative(dest, root)}  ({count} filer)")
        print("    Lägg en fil med namnet needs-analysis i mappen om den ska analyseras.")
    if ctx["check"]:
        print("  Körd med --check: inget har skrivits.")


def main():
    args = parse_args()
    config = load_config()

    root = args.root or config.get("archive_root")
    if not root:
        sys.exit("Ingen arkivrot: ange --root eller archive_root i config.yaml.")
    root = Path(root).resolve()

    names = list(args.folder)
    if args.folders_from == "-":
        sys.stdin.reconfigure(encoding="utf-8")
        names += [line.strip() for line in sys.stdin if line.strip()]
    elif args.folders_from:
        with open(args.folders_from, encoding="utf-8") as f:
            names += [line.strip() for line in f if line.strip()]
    if not names:
        sys.exit("Ingen mapp angiven: använd --folder eller --folders-from.")
    # dict.fromkeys tar bort dubbletter men behåller ordningen
    folders = list(dict.fromkeys(Path(name).resolve() for name in names))

    # Det som delas mellan mappar och steg: arkivrot, flaggor, och sådant som
    # bara ska läsas eller räknas ut en gång per körning
    ctx = {
        "root": root,
        "check": args.check,
        "moved_path": Path(args.moved_log),
        "registries": {},
        "hash_cache": {},
        "index": None,
        "stdout": sys.stdout,
        "extensions": [e.lower() for e in config["extensions"]],
        # Register som har sparats under körningen: mappnyckel → register
        "rebuild": {},
        # Till sammanställningen: antal per utfall, och väntande filer per målmapp
        "totals": Counter(),
        "waiting_now": Counter(),
    }

    # Alla mappars steg A körs före steg B. Annars missas en adoption när
    # källmappen kommer efter målmappen i listan.
    ready = [folder for folder in folders if is_ready(ctx, folder)]
    for folder in ready:
        run_step_a(ctx, folder)
    for folder in ready:
        run_step_b(ctx, folder)
    step_c(ctx)

    if len(folders) > 1 or args.folders_from:
        print()
        print_summary(ctx, len(folders))


if __name__ == "__main__":
    main()
