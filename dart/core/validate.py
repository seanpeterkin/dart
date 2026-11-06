"""--validate: check every translated query against Dash0 and test-run every synthetic check."""
import re

from .dash0 import Dash0
from .logs import LOGTABLE_QUERY


_VARIABLE = re.compile(r"\$(?!__)(\w+)")


def unfiltered(expr, variables=None):
    """Dashboard variables in `expr` that validation drops, because they have no default value."""
    return sorted({f"${n}" for n in _VARIABLE.findall(expr) if not (variables or {}).get(n)})


def _for_validation(expr, variables=None):
    """`expr` as Dash0 can run it: no threshold, fixed ranges, and each `$var` replaced by its default
    (`variables`: {name: matcher}, from the dashboard) or dropped when it has none."""
    e = re.sub(r"\s*(>=|<=|>|<|==|!=)\s*\$__threshold\s*$", "", expr)
    e = e.replace("$__interval", "5m").replace("$__rate_interval", "5m").replace("$__range", "1h")
    e = _VARIABLE.sub(lambda m: (variables or {}).get(m.group(1)) or m.group(0), e)
    e = re.sub(r",\s*\$\w+", "", e)
    e = re.sub(r"\{\s*\$\w+\s*,?\s*", "{", e)
    # A fill (`or vector(0)`) would make a metric that never reached Dash0 look like a healthy 0
    return re.sub(r"\s+or\s+vector\(0\)", "", e)


def queries(dash_reports, rule_reports):
    """Run each distinct PromQL expression once; returns {expression: result}."""
    d0 = Dash0()
    results = {}

    def check(expr, variables=None):
        v = _for_validation(expr, variables)
        if v not in results:
            try:
                ok, n, err = d0.query(v)
            except Exception as e:  # noqa: BLE001  (one failed query must not end the validation run)
                ok, n, err = False, 0, f"{type(e).__name__}: {e}"
            if err and "Delta" in err and "monotonicity" in err:
                err += (" (an up-down counter sent with delta temporality: Dash0 cannot query it; convert it "
                        "to cumulative with the Collector's deltatocumulative processor)")
            results[v] = {"result": "error" if not ok else ("data" if n else "empty"), "series": n, "error": err}
            without = unfiltered(expr, variables)
            if without:
                results[v]["without"] = without
        return v

    print("\nValidating translated PromQL against Dash0 ...")
    for d in dash_reports:
        for w in d["widgets"]:
            for q in w["queries"]:
                if not q["promql"].startswith(LOGTABLE_QUERY):
                    q["validate"] = check(q["promql"], d.get("variables"))
    for m in rule_reports:
        if m.get("promql"):
            m["promql_validate"] = check(m["promql"])
    for k, v in results.items():
        if v["result"] == "error":
            print(f"  ✖ {v['error']}\n    {k}")
    return results


def needs_credentials(entry):
    """Why a converted check cannot be test-run as written (blank credentials, private target), or None."""
    if entry.get("private_only"):
        return "it runs only from private locations"
    if entry.get("needs_password"):
        return "the basic-auth password is not in the YAML"
    if entry.get("secret_headers"):
        return "credential headers are not in the YAML"
    return None


def synthetic_checks(syn_reports, docs):
    """Run each converted check once through Dash0's test endpoint, without creating it."""
    if not docs:
        return
    d0 = Dash0()
    print("Test-running converted synthetic checks in Dash0 ...")
    for e in syn_reports:
        doc = docs.get(e.get("file"))
        if not doc:
            continue
        if needs_credentials(e):
            e["validation"] = {"result": "skipped", "reason": needs_credentials(e)}
            print(f"  - {e['name']}: not run ({e['validation']['reason']})")
            continue
        att, err = d0.test_synthetic_check(doc)
        if err:
            e["validation"] = {"result": "error", "error": err}
        else:
            failed = [f.get("explanation", "") for f in att.get("failedCriticalAssertions") or []]
            e["validation"] = {
                "result": "passed" if not failed and not att.get("errorType") else "failed",
                "location": att.get("location"), "status_code": att.get("statusCode"),
                "duration_ms": round((att.get("duration") or 0) / 1e6),
                "passed": len(att.get("passedCriticalAssertions") or []), "failed": failed,
                "error": att.get("errorMessage") or att.get("errorType")}
        v = e["validation"]
        print(f"  {'✔' if v['result'] == 'passed' else '✖'} {e['name']}: {v['result']}"
              + (f" ({v['location']}, HTTP {v['status_code']}, {v['duration_ms']} ms)" if v.get("location") else "")
              + ("".join(f"\n      {x}" for x in v.get("failed") or []) if v["result"] != "passed" else ""))
