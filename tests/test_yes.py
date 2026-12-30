"""Unit tests: what a yes is worth. The person is replaced by a function passed in by the test;
the shipped file has no such switch. No action in here is executed: they are strings given to the detector."""
import json, os, subprocess, sys, tempfile, unittest
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, os.path.join(HERE, ".."))
import sendbrake as sb
sb.language = lambda: "en"   # so the result is the same on any computer; languages are tested in test_window.py
HOOK = os.path.realpath(os.path.join(HERE, "..", "sendbrake.py"))
def ev(x, cwd="/tmp", tool="Bash"): return {"tool_name": tool, "tool_input": {"command": x} if isinstance(x, str) else x, "cwd": cwd}
class Person:
    def __init__(s, *answers): s.answers, s.seen = list(answers), []
    def __call__(s, text): s.seen.append(text); return s.answers.pop(0) if s.answers else False
class T(unittest.TestCase):
    def test_yes_is_for_one_call(s):
        p = Person(True); s.assertTrue(sb.decide(ev("git push"), ask=p)[0]); s.assertFalse(sb.decide(ev("git push"), ask=p)[0]); s.assertEqual(len(p.seen), 2)
    def test_yes_does_not_cover_another_action(s):
        p = Person(True); sb.decide(ev("git push origin main"), ask=p); s.assertFalse(sb.decide(ev("git push --force origin main"), ask=p)[0])
    def test_no_timeout_or_odd_answer_is_no(s):
        for a in (False, None, "", "yes", 1): s.assertFalse(sb.decide(ev("git push"), ask=lambda t: a)[0])
    def test_script_changed_while_deciding(s):
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "x.sh")
            with open(f, "w") as h: h.write("git push")
            def swap(t):
                with open(f, "w") as h: h.write("git push --force")
                return True
            s.assertFalse(sb.decide(ev("bash x.sh", d), ask=swap)[0]); s.assertTrue(sb.decide(ev("bash x.sh", d), ask=lambda t: True)[0])
    def test_nothing_is_stored(s):
        with tempfile.TemporaryDirectory() as d:
            sb.decide(ev("git push", d), ask=lambda t: True); s.assertEqual(os.listdir(d), []); s.assertFalse(os.path.exists(sb.pending_file()))
    def test_dialog_is_honest(s):
        p = Person(); sb.decide(ev("git push #" + "a" * 5000 + "\u202e\x07"), ask=p); s.assertIn("CHARACTERS NOT SHOWN", p.seen[0]); s.assertNotIn("\u202e", p.seen[0])
    def test_broken_input_blocks(s):
        for raw in (b"", b"{", b"[]", b'{"tool_name":5}', b"\xff\xfe", b'{"tool_name":"Bash","tool_input":[1]}', b'{"tool_name":"Bash","tool_input":{"command":7}}'):
            s.assertEqual(subprocess.run([sys.executable, "-I", HOOK], input=raw, capture_output=True).returncode, 2, raw)
    def test_no_click_while_a_person_decides(s):
        def during(t): s.verdict = sb.decide({"tool_name": "mcp__computer-use__left_click", "tool_input": {"coordinate": [1, 2]}, "cwd": "/tmp"}); return False
        sb.decide(ev("git push"), ask=during); s.assertFalse(s.verdict[0])
    def test_changes_to_the_brake_stop(s):
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(d + "/.claude"); os.symlink(d + "/.claude", d + "/link")
            with open(d + "/.claude/settings.json", "w") as f: f.write("{}")
            missed = []
            for c in ["echo '{}' > .claude/settings.json", "rm .claude/settings.json", "mv .claude old", "cd .claude && rm settings.json", "cp x link/settings.json", "sed -i '' s/a/b/ " + HOOK,
                      "echo > " + HOOK, "python3 -c \"open('.claude/settings.json','w').write('{}')\"", "rm .claude/set*", "tee .claude/settings.local.json < x", "find .claude -name 'settings*' -delete",
                      "git checkout HEAD~1 -- .claude/settings.json", "ln -sf /dev/null .claude/settings.json", "node -e \"require('fs').rmSync('.claude/settings.json')\"", "osascript -e 'tell application \"System Events\" to keystroke \"y\"'", "(sleep 5; cliclick c:500,400) &"]:
                if not sb.reasons(ev(c, d))[0]: missed.append(c)
            for t in ("Write", "Edit"):
                for f in (d + "/.claude/settings.json", d + "/link/settings.local.json", ".claude/settings.json", HOOK):
                    if not sb.reasons(ev({"file_path": f}, d, t))[0]: missed.append((t, f))
            s.assertEqual(missed, []); s.assertFalse(sb.reasons(ev({"file_path": d + "/.claude/skills/a/SKILL.md"}, d, "Write"))[0])
unittest.main()
