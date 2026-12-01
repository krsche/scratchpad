#!/usr/bin/env bash
#
# restore-secrets.sh - put the redacted values back into the generated config
#
#   ./restore-secrets.sh <file-with-the-real-secrets> [target] [output]
#
#   target  : config that contains the REDACTED markers   [opnsense1.import.xml]
#   output  : result file                                 [<target>.fixed.xml]
#
# For every line that holds the REDACTED marker the script searches the same
# surrounding lines (2 lines before + 3 lines after) in the secrets file and
# copies that line over.  Only those lines change, everything else is kept.
#
#   ./restore-secrets.sh secrets.xml opnsense1.import.xml final.xml
#   openssl enc -aes-256-cbc -a -salt -md sha512 -pbkdf2 -iter 100000 \
#           -in final.xml -out final.xml.enc
set -euo pipefail

secrets="${1:?usage: restore-secrets.sh <secrets-file> [target] [output]}"
target="${2:-opnsense1.import.xml}"
out="${3:-${target%.xml}.fixed.xml}"

for f in "$secrets" "$target"; do
    [ -f "$f" ] || { echo "no such file: $f" >&2; exit 1; }
done

tmp="$(mktemp)"
awk -v target="$target" -v secrets="$secrets" -v out="$tmp" '
BEGIN {
    tn = 0
    while ((getline line < target) > 0) { tn++; T[tn] = line }
    close(target)
    sn = 0
    while ((getline line < secrets) > 0) { sn++; S[sn] = line }
    close(secrets)

    B = 2; A = 3                       # context = 2 lines before, 3 lines after
    for (i = 1; i <= tn; i++) {
        if (T[i] !~ /REDACTED/) continue
        tag = ""
        if (match(T[i], /<[A-Za-z][^>]*>/)) tag = substr(T[i], RSTART, RLENGTH)
        found = 0
        for (j = 1; j <= sn; j++) {
            if (tag == "" || index(S[j], tag) == 0) continue
            ok = 1
            for (k = B; k >= 1; k--) if (j - k < 1 || S[j - k] != T[i - k]) { ok = 0; break }
            if (ok) for (k = 1; k <= A; k++) if (j + k > sn || S[j + k] != T[i + k]) { ok = 0; break }
            if (ok) { found = j; break }
        }
        if (!found) {
            printf "  ! line %d: context not found in %s - NOT restored\n", i, secrets
            miss++
            continue
        }
        T[i] = S[found]
        printf "  + line %d  %s   <-  line %d of %s\n", i, tag, found, secrets
        done++
    }
    if (done == 0) { print "no REDACTED marker found - nothing to do" > "/dev/stderr"; exit 1 }
    if (miss > 0)  printf "WARNING: %d value(s) could not be restored\n", miss > "/dev/stderr"
    for (i = 1; i <= tn; i++) print T[i] > out
    close(out)
}
'

mv "$tmp" "$out"
left=$(grep -c "REDACTED" "$out" || true)
echo "wrote $out ($(grep -c . "$out") lines, $left REDACTED marker(s) left)"
[ "$left" -eq 0 ] || { echo "still has REDACTED markers - check the context of those lines" >&2; exit 2; }
