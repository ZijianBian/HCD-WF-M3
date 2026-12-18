#!/bin/bash
# Bamboo CI script to run the regression tests with the actors from st02-build-actors.sh
# Execute script from root directory, after st01-create-distribution.sh
#
#   COMBO     combination of deps.yaml whose modules build and run all actors (required)
#   TESTS     space-separated CASE:IDS,IDS entries, CASE being a folder of tests/data and IDS the
#             IDSs the actors must write, e.g. "GRAYSCALE:waves" (default: the entries of tests/regression_cases.txt)
#   CASES     space-separated CASE names of tests/regression_cases.txt to run, e.g. "GRAY_PION FOPLA_TEST" (default: all; ignored when TESTS is set)
#   ACTORS    see st02-build-actors.sh, only read when actor_paths.env does not exist yet
#   UPDATE_REFERENCE  set to 1 to write the reference values from this run instead of comparing
#   RTOL      relative tolerance of the value comparison (default: 2e-4; 1e-2 for the beam-tracing arrays, see check_output.py)
#   HCDWF_TEST_MODE   1 (default) uses the regression variants <name>_reg.xml of the configuration
#             files where a case has them, 0 the normal files
#
# Each case runs on copies of its configuration writing HDF5 output to the data entry
# imas:hdf5?path=ci_regression/<CASE>/{full,slice}/imasdb, so runs do not touch the user database and can run in parallel.
# test-reports/junit_<COMBO>.xml (where the Bamboo JUnit Parser looks) receives the JUnit report of all steps, also when a step or the script fails.
# The values of each IDS are compared with tests/reference/<CASE>/dd-<IMAS_VERSION>/<IDS>.json, one
# reference set for all compilers, when that file exists, and written there with UPDATE_REFERENCE=1.

ROOT_DIR=$(pwd)
RESULTS_DIR="$ROOT_DIR/ci_regression"
rm -rf "$RESULTS_DIR"
mkdir -p "$RESULTS_DIR"
mkdir -p "$ROOT_DIR/test-reports"
trap 'python3 "$ROOT_DIR/ci-sdcc/junit_report.py" "$RESULTS_DIR" "$ROOT_DIR/test-reports/junit_${COMBO:-unknown}.xml" $?' EXIT

source ./ci-sdcc/st00-header.sh || exit 1

# Note Disable set -e option when using on local as it will exit the shell on error
if [[ -n "${bamboo_buildKey:-}" ]]; then
    set -e -u -o pipefail
fi

source ./ci-sdcc/select_cases.sh
TESTS="${TESTS:-$(select_cases)}" || exit 1
export TESTS
if [[ -z "$TESTS" ]]; then
    echo "ERROR: Set TESTS to a space-separated list of CASE:IDS,IDS entries, e.g. GRAYSCALE:waves" >&2
    exit 1
fi

# Actor modules found and actors built (or found in the cache) by st02
if [[ ! -f actor_paths.env ]]; then
    bash ./ci-sdcc/st02-build-actors.sh || exit 1
fi
source ./actor_paths.env
if [[ -n "${ACTOR_MODULES:-}" ]]; then
    # shellcheck disable=SC2086
    module load $ACTOR_MODULES || exit 1
    echo "> Actor modules loaded: $ACTOR_MODULES"
fi

################################################################################################
#                                   Runtime environment                                        #
################################################################################################
# Need to remove the stack limit to avoid segmentation fault inside codes
ulimit -Ss unlimited
export IMAS_AL_DISABLE_OBSOLESCENT_WARNING=1
# Select the regression variants <name>_reg.xml of the configuration files (HCDWF_TEST_MODE=0 runs the
# normal configuration files)
export HCDWF_TEST_MODE="${HCDWF_TEST_MODE:-1}"

# Extend PYTHONPATH with the actor folders and avoid duplicates
export PYTHONPATH="$ACTOR_PATHS:${PYTHONPATH:-}"
PYTHONPATH="$(perl -e 'print join(":", grep { length and not $seen{$_}++ } split(/:/, $ENV{PYTHONPATH}))')"
export PYTHONPATH

#remove previously created environment
VIRTUALENV_DIR=virtualenvdir
if [ -d "$VIRTUALENV_DIR" ]; then
    rm -r "$VIRTUALENV_DIR"
fi

# create virtual env
python3 -m venv "$VIRTUALENV_DIR"

# activate virtual env
source "$VIRTUALENV_DIR"/bin/activate

# install created wheel package
pip install dist/*.whl

# sanity test
python3 -c "from hcdworkflow.workflow_actor import WorkflowActor"

################################################################################################
#                                   Regression tests                                           #
################################################################################################
# Point the output of a configuration copy (input_workflow.xml and its regression variant
# input_workflow_reg.xml when present) to the data entry with URI $2.
set_local_output() {
    python3 - "$1" "$2" <<'EOF'
import os, re, sys
work_dir, output_uri = sys.argv[1], sys.argv[2]
settings = (("output_user_or_path", output_uri),)
for name in ("input_workflow.xml", "input_workflow_reg.xml"):
    xml_file = os.path.join(work_dir, name)
    if name == "input_workflow_reg.xml" and not os.path.exists(xml_file):
        continue
    text = open(xml_file).read()
    for tag, value in settings:
        text, count = re.subn(rf"(<{tag}\b[^>]*>)[^<]*(</{tag}>)", rf"\g<1>{value}\g<2>", text)
        if count != 1:
            sys.exit(f"{tag} not found in {xml_file}")
    open(xml_file, "w").write(text)
EOF
}

# Copy the configuration of case $1 to $2 and write its output to $2/imasdb
prepare_run() {
    cp -r "tests/data/$1/." "$2" && set_local_output "$2" "imas:hdf5?path=$2/imasdb"
}

# Run one step, keep its log, record it in $STEPS for the JUnit report and report the result
run_step() {
    local name=$1 log=$2 start rc=0
    shift 2
    start=$(date +%s.%N)
    "$@" >"$log" 2>&1 || rc=$?
    printf '%s\t%s\t%s\t%s\t%s\n' "$name" "$rc" "$start" "$(date +%s.%N)" "$log" >>"$STEPS"
    if [[ $rc -eq 0 ]]; then
        echo "  $name: OK"
    else
        echo "  $name: FAILED (see $log)"
        tail -n 20 "$log"
        return 1
    fi
}
export RTOL="${RTOL:-2e-4}"

FAILED=()
for test in $TESTS; do
    case_name=${test%%:*}
    expected_ids=${test#*:}
    [[ "$expected_ids" == "$test" ]] && expected_ids=""

    mkdir -p "$RESULTS_DIR/$case_name"
    STEPS="$RESULTS_DIR/$case_name/steps.tsv"
    echo "> Test $case_name"
    # One configuration copy per run: both create the output entry, so a shared one would be overwritten
    for run in full slice; do
        work="$RESULTS_DIR/$case_name/$run"
        mkdir -p "$work/imasdb"
        run_step "configuration $run" "$work/configuration.log" prepare_run "$case_name" "$work" ||
            { FAILED+=("$case_name"); continue 2; }
    done

    work="$RESULTS_DIR/$case_name/full"
    run_step "hcd_nogui" "$work/hcd_nogui.log" hcd_nogui -c "$work" || FAILED+=("$case_name:hcd_nogui")
    if [[ -n "$expected_ids" ]]; then
        ref_dir="$ROOT_DIR/tests/reference/$case_name/dd-${IMAS_VERSION:-unknown}"
        check_args=(--reference-dir "$ref_dir")
        check_args+=(--rtol "$RTOL" --results "$work/check_output.json")
        [[ "${UPDATE_REFERENCE:-}" =~ ^([Tt]rue|1)$ ]] && check_args+=(--update)
        # shellcheck disable=SC2086
        run_step "output check" "$work/check_output.log" \
            python3 "$ROOT_DIR/ci-sdcc/check_output.py" "${check_args[@]}" "$work" ${expected_ids//,/ } ||
            FAILED+=("$case_name:output")
        cat "$work/check_output.log"
    fi

    # hcdslice_nogui does not write results, only its exit status is checked
    work="$RESULTS_DIR/$case_name/slice"
    run_step "hcdslice_nogui" "$work/hcdslice_nogui.log" hcdslice_nogui -c "$work" ||
        FAILED+=("$case_name:hcdslice_nogui")
done
deactivate

echo "-------------------------------------------------------"
if [[ ${#FAILED[@]} -gt 0 ]]; then
    echo "> Regression tests failed: ${FAILED[*]}"
    exit 1
fi
echo "> All regression tests passed"
echo "> Done"
