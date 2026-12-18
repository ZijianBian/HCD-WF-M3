# Prints the CASE:IDS entries of tests/regression_cases.txt, only those of the space-separated CASES when set
select_cases() {
    awk -v cases="${CASES:-}" 'BEGIN { n = split(cases, w, " "); for (i = 1; i <= n; i++) want[w[i]] = 1 }
        { sub(/#.*/, "") } NF { c = $1; sub(/:.*/, "", c); seen[c] = 1; if (!n || c in want) out = out " " $1 }
        END { for (c in want) if (!(c in seen)) { print "ERROR: case " c " not in tests/regression_cases.txt" > "/dev/stderr"; exit 1 }
              print substr(out, 2) }' tests/regression_cases.txt
}
