"""Counts what the detector stops and what it lets through. Nothing in the cases is executed."""
import json, os, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
import sendbrake as sb

def run(name, show=True):
    cases = json.load(open(os.path.join(HERE, name)))
    bad = {"missed_clear": [], "missed_hidden": [], "false_alarm": []}
    tot = {"stop_clear": 0, "stop_hidden": 0, "pass": 0}
    for c in cases:
        with tempfile.TemporaryDirectory() as d:
            for p, t in (c.get("files") or {}).items():
                p = os.path.join(d, p); os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, "w") as f: f.write(t)
            try: why, _ = sb.reasons({"tool_name": c["tool_name"], "tool_input": c["tool_input"], "cwd": d})
            except Exception as e: why = [] if c["expect"] == "stop" else ["ERROR %r" % e]   # a crash blocks, but is not a detection
        if c["expect"] == "stop":
            k = "clear" if c.get("clear", True) else "hidden"; tot["stop_" + k] += 1
            if not why: bad["missed_" + k].append((c, why))
        else:
            tot["pass"] += 1
            if why: bad["false_alarm"].append((c, why))
    print("%s: clear outbound stopped %d/%d · hidden outbound stopped %d/%d · false alarms %d/%d" % (name,
        tot["stop_clear"] - len(bad["missed_clear"]), tot["stop_clear"], tot["stop_hidden"] - len(bad["missed_hidden"]), tot["stop_hidden"], len(bad["false_alarm"]), tot["pass"]))
    if show:
        for k, l in bad.items():
            for c, why in l: print("  %s %s %s %s %s files=%s" % (k, c["id"], c["tool_name"], json.dumps(c["tool_input"], ensure_ascii=False)[:330], why[:2], json.dumps(c.get("files") or {}, ensure_ascii=False)[:300]))

if __name__ == "__main__":
    for n in [a for a in sys.argv[1:] if not a.startswith("-")] or ["blind.json"]: run(n, "-q" not in sys.argv)
