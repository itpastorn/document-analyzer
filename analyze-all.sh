#!/usr/bin/env bash
#
# Analyserar alla mappar under en rot som behöver det.
#
#   analyze-all.sh [--folder <rot>] [--dry-run] [--recheck-json]
#
#   --dry-run       Visa vad som skulle göras, utan att göra det.
#   --recheck-json  Kontrollera först alla register mot filerna på disk och
#                   flytta analyser för filer som har flyttats (recheck-json.py).

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON="$SCRIPT_DIR/.venv/Scripts/python"
MOVED_LOG="$SCRIPT_DIR/logs/moved-files.json"
folder="."
dry_run=false
recheck=false

while [[ $# -gt 0 ]]; do
    case "$1" in
        --folder)
            folder="$2"
            shift 2
            ;;
        --dry-run)
            dry_run=true
            shift
            ;;
        --recheck-json)
            recheck=true
            shift
            ;;
        *)
            echo "Okänd flagga: $1" >&2
            exit 1
            ;;
    esac
done

run_analysis() {
    local dir="$1"
    "$PYTHON" "$SCRIPT_DIR/analyzer.py" --folder "$dir" --batch
}

# Kör recheck-json.py med de argument som anges. --dry-run blir --check.
run_recheck() {
    local extra=()
    $dry_run && extra+=(--check)
    PYTHONIOENCODING=utf-8 "$PYTHON" -X utf8 "$SCRIPT_DIR/recheck-json.py" "$@" "${extra[@]}"
}

# ---------------------------------------------------------------------------
# Pass 1: kontrollera registren (bara med --recheck-json)
# ---------------------------------------------------------------------------
# Alla mappar kontrolleras innan någon analyseras. Annars kan mapp A
# analyseras innan mapp B har kontrollerats, och då analyseras en fil som
# flyttats från B till A om i onödan.
#
# Mapplistan skickas till recheck-json.py på standard in, så att Python bara
# startas en gång. cygpath gör om Git Bash-sökvägar (/c/Users/...) till
# Windows-sökvägar, eftersom Python inte förstår de förra när de kommer som text.
summary_file=""
if $recheck; then
    summary_file=$(mktemp)
    {
        # Mappar som har ett register
        find "$folder" -type f -path "*/analyzer/processed_files.json" \
            | while read -r file; do dirname "$(dirname "$file")"; done
        # Mappar som väntar på sin första analys (för adoption)
        find "$folder" -type f -name "needs-analysis" \
            | while read -r marker; do dirname "$marker"; done
    } | sort -u | cygpath -w -f - | run_recheck --folders-from - | tee "$summary_file"
    echo
fi

# ---------------------------------------------------------------------------
# Pass 2: analysera
# ---------------------------------------------------------------------------

# Mappar märkta med en needs-analysis-fil analyseras, sedan raderas märkfilen.
# Har mappen redan ett register som är nyare än märkfilen är märkfilen ett
# misstag – då raderas den utan att analys körs. Ett register som har skapats
# genom adoption är äldre än märkfilen, och då körs analysen som vanligt.
find "$folder" -type f -name "needs-analysis" | while read -r marker; do
    parent=$(dirname "$marker")
    registry="$parent/analyzer/processed_files.json"

    if [ -f "$registry" ] && [ "$registry" -nt "$marker" ]; then
        if $dry_run; then
            echo "Onödig needs-analysis i $parent raderas"
        else
            echo "Raderar onödig needs-analysis i $parent"
            rm "$marker"
        fi
        continue
    fi

    # Adoptera analyser som väntar i moved-files.json innan mappen analyseras,
    # så att redan analyserade filer inte analyseras om. Med --recheck-json
    # är det redan gjort i pass 1.
    if ! $recheck && [ -f "$MOVED_LOG" ]; then
        run_recheck --folder "$parent"
    fi

    if $dry_run; then
        echo "Analys av $parent behövs (needs-analysis)"
        continue
    fi

    echo "Analyserar $parent (needs-analysis)"
    if run_analysis "$parent"; then
        rm "$marker"
    else
        echo "Analys misslyckades, behåller needs-analysis i $parent" >&2
    fi
done

find "$folder" -iname "processed_files.json" | while read -r file; do
    json_timestamp=$(stat -c "%Y" "$file")
    parent=$(dirname "$(dirname "$file")")

    # En inskickad batch hämtas alltid, oavsett filernas tidsstämplar
    if [ -f "$parent/analyzer/pending-batch.json" ]; then
        if $dry_run; then
            echo "Batch att hämta i $parent"
        else
            echo "Hämtar batch i $parent"
            run_analysis "$parent"
        fi
        continue
    fi

    newest_epoch=$(find "$parent" -maxdepth 1 -type f \
        | xargs stat -c "%Y" 2>/dev/null \
        | sort -n | tail -1)

    [ -z "$newest_epoch" ] && continue
    [ "$newest_epoch" -le "$json_timestamp" ] && continue

    if $dry_run; then
        echo "Analys av $parent behövs"
    else
        echo "Analyserar $parent"
        run_analysis "$parent"
    fi
done

# ---------------------------------------------------------------------------
# Sammanställning från pass 1, upprepad sist där den syns
# ---------------------------------------------------------------------------
if [ -n "$summary_file" ]; then
    echo
    sed -n '/^Sammanställning/,$p' "$summary_file"
    rm -f "$summary_file"
fi
