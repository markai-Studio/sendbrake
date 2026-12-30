#!/usr/bin/env python3
"""sendbrake: your coding agent stops before anything leaves, until a person says yes.

A PreToolUse hook for Claude Code (same event format as Codex). One file, no dependencies.
When a call would publish, send, deploy or pay, a dialog opens on this computer. The yes
is the answer to that one call: it is never written down, so there is nothing to reuse,
nothing to expire later and nothing for the agent to forge. Anything else is a no:
timeout, closed dialog, no screen, crash.

It is a brake, not a sandbox. Read "Limits" in the README.
"""
import fnmatch, glob, hashlib, json, os, re, shlex, subprocess, sys, tempfile, textwrap, time
from urllib.parse import urlsplit

VERSION = "0.1.0"
WAIT = 300            # seconds a person has to answer; then it is a no
MAX_FILE = 1_500_000  # bytes; bigger scripts cannot be checked, so they ask
MAX_DEPTH = 6
SELF = os.path.realpath(__file__)
LOCAL_MCP = {"filesystem", "memory", "sequential-thinking", "context7", "git", "ide", "time", "sqlite", "serena", "obsidian"}


class Unreadable(Exception):
    pass


# ───────────────────────────── shell parser ─────────────────────────────
class Word(str):
    """A shell word. dyn=True when part of it is only known when it runs."""
    dyn = False
    sub = False


def word(text, dyn=False, sub=False):
    w = Word(text)
    w.dyn, w.sub = dyn, sub
    return w


class Cmd:
    def __init__(self, source=None):
        self.words, self.redirs, self.stdin, self.source = [], [], None, source


KEYWORDS = {"if", "then", "do", "else", "elif", "while", "until", "!", "time", "{", "}", "fi", "done", "esac", "coproc"}


PIECE = re.compile(r"""\\.|'[^']*'|"(?:\\.|\$\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)|[^"\\])*"|.""", re.S)


def matching(s, i, opener="(", closer=")"):
    """s[i] is just after the opener; returns the index of its closer."""
    depth = 1
    for m in PIECE.finditer(s, i):
        depth += (m.group() == opener) - (m.group() == closer)
        if not depth:
            return m.start()
    raise Unreadable("unbalanced shell text")


def expand(s, i, env, subs):
    """s[i] == '$' or '`'. Returns (text, dyn, sub, next_i)."""
    if s[i] == "`":
        m = re.compile(r"`((?:\\.|[^`\\])*)`", re.S).match(s, i)
        if not m:
            raise Unreadable("unbalanced backtick")
        subs.append(m.group(1).replace("\\`", "`"))
        return "$(…)", True, True, m.end()
    if s.startswith("$((", i):
        j = matching(s, i + 2)
        return "0", False, False, j + 1
    if s.startswith("$(", i):
        j = matching(s, i + 2)
        subs.append(s[i + 2:j])
        return "$(…)", True, True, j + 1
    if s.startswith("${", i):
        j = matching(s, i + 2, "{", "}")
        name = s[i + 2:j]
        for inner in re.findall(r"\$\(([^()]*)\)|`([^`]*)`", name):
            subs.append(inner[0] or inner[1])
        if name in env and not env[name].dyn:
            return str(env[name]), False, False, j + 1
        return s[i:j + 1], True, bool(name in env and env[name].sub), j + 1
    m = re.compile(r"\$([A-Za-z_]\w*|[0-9@*#?$!-])").match(s, i)
    if not m:
        return "$", False, False, i + 1
    name = m.group(1)
    if name in env:
        return str(env[name]), env[name].dyn, env[name].sub, m.end()
    return m.group(0), True, False, m.end()


def parse_shell(s, env):
    """Returns (commands, substitutions). Assignments update env as they are met."""
    s = s.replace("\\\r\n", "").replace("\\\n", "")
    cmds, subs, heredocs = [], [], []
    cmd = Cmd()
    cur, dyn, sub = None, False, False
    redir = None
    i, n = 0, len(s)

    def end_word():
        nonlocal cur, dyn, sub, redir
        if cur is None:
            return
        w = word(cur, dyn, sub)
        cur, dyn, sub = None, False, False
        if redir == "<<<":
            cmd.stdin = w
        elif redir in ("<<", "<<-"):
            heredocs.append((cmd, str(w), redir == "<<-"))
        elif redir:
            cmd.redirs.append((redir, w))
        elif not cmd.words and str(w) in KEYWORDS:
            pass
        else:
            m = re.match(r"([A-Za-z_]\w*)\+?=", w)
            if m and (not cmd.words or cmd.words[0] in ("export", "local", "declare", "readonly", "typeset")):
                env[m.group(1)] = word(w[m.end():], w.dyn, w.sub)
            cmd.words.append(w)
        redir = None

    def end_cmd(pipe=False):
        nonlocal cmd
        end_word()
        prev = cmd
        if cmd.words or cmd.redirs or cmd.stdin is not None:
            cmds.append(cmd)
        cmd = Cmd(prev if pipe else None)

    while i < n:
        c = s[i]
        if c in " \t\r":
            end_word()
            i += 1
        elif c == "\n":
            end_cmd()
            i += 1
            for target, mark, strip in heredocs:
                m = re.compile(r"(.*?)^%s%s[ \t\r]*(?:\n|\Z)" % ("\t*" if strip else "", re.escape(mark)), re.S | re.M).match(s, i)
                text, i = (m.group(1).rstrip("\n"), m.end()) if m else (s[i:], n)
                target.stdin = word(text)
                for a in re.findall(r"\$\(([^()]+)\)", text):
                    subs.append(a)
            heredocs.clear()
        elif c == "#" and cur is None:
            j = s.find("\n", i)
            i = n if j < 0 else j
        elif c == "\\":
            cur = (cur or "") + s[i + 1:i + 2]
            i += 2
        elif c == "'":
            j = s.find("'", i + 1)
            if j < 0:
                raise Unreadable("unbalanced quote")
            cur = (cur or "") + s[i + 1:j]
            i = j + 1
        elif s.startswith("$'", i):       # $'\x67it': with escapes inside, it is hidden text
            m = re.compile(r"\$'((?:\\.|[^'\\])*)'", re.S).match(s, i)
            if not m:
                raise Unreadable("unbalanced quote")
            cur, dyn, i = (cur or "") + m.group(1), dyn or "\\" in m.group(1), m.end()
        elif c == '"' or s.startswith('$"', i):
            i += 1 if c == '"' else 2
            cur = cur or ""
            while i < n and s[i] != '"':
                if s[i] == "\\" and i + 1 < n and s[i + 1] in '"\\$`':
                    cur += s[i + 1]
                    i += 2
                elif s[i] in "$`":
                    t, d, b, i = expand(s, i, env, subs)
                    cur, dyn, sub = cur + t, dyn or d, sub or b
                else:
                    cur += s[i]
                    i += 1
            if i >= n:
                raise Unreadable("unbalanced quote")
            i += 1
        elif c in "$`":
            t, d, b, i = expand(s, i, env, subs)
            if not d and re.search(r"\s", t.strip()):   # unquoted: splits into words
                parts = t.split()
                for p in parts[:-1]:
                    cur = (cur or "") + p
                    end_word()
                cur = (cur or "") + parts[-1]
            else:
                cur, dyn, sub = (cur or "") + t, dyn or d, sub or b
        elif c in "<>" and i + 1 < n and s[i + 1] == "(":
            j = matching(s, i + 2)
            subs.append(s[i + 2:j])
            cur, dyn, sub = (cur or "") + "$(…)", True, True
            i = j + 1
        elif c in "<>" or s.startswith("&>", i):
            if cur is not None and cur.isdigit():
                cur = None
            end_word()
            m = re.compile(r"&>>|&>|<<<|<<-|<<|<>|>>|>\||>&|<&|>|<").match(s, i)
            redir = m.group(0)
            i = m.end()
        elif c in ";&|()":
            two = s[i:i + 2]
            i += 2 if two in ("&&", "||", ";;", "|&") else 1
            end_cmd(pipe=(c == "|" and two != "||"))
        else:
            cur = (cur or "") + c
            i += 1
    end_cmd()
    return cmds, subs


# ───────────────────────────── knowledge ─────────────────────────────
WRAPPERS = {"sudo", "doas", "env", "command", "exec", "builtin", "nohup", "nice", "ionice", "timeout", "gtimeout",
            "xargs", "gxargs", "caffeinate", "stdbuf", "setsid", "parallel", "watch", "script", "unbuffer", "npx",
            "bunx", "pnpx", "uvx", "pipx", "arch", "op", "dotenv", "direnv", "mise", "asdf", "find", "fd", "expect",
            "time", "flock", "chronic", "retry", "doppler", "infisical", "entr", "busybox", "poetry", "bundle",
            "corepack", "rtx", "hatch", "pdm", "chroot", "screen", "tmux", "su", "uv", "pipenv", "conda", "mamba", "micromamba", "rye", "pixi"}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
INTERPRETERS = re.compile(r"^(python[\d.]*|pypy3?|node|nodejs|deno|bun|ruby|perl|php|tsx|ts-node|osascript|lua|Rscript|go|swift|tclsh|java|pwsh|powershell|kotlin|kotlinc|scala|groovy|elixir|julia|dotnet-script|escript|raku|racket|guile|jruby|ipython3?|bb|vite-node|jiti|esno|coffee|hy|luajit|lua[\d.]+|octave|jbang|kscript|runghc|runhaskell|iex|xonsh|gjs|nu)$")
# any other program that is handed a script, a module or a name declared in the project
CODE_FILE = re.compile(r"\.(py|js|ts|mjs|cjs|mts|cts|tsx|jsx|rb|rake|php|pl|lua|r|jl|exs?|go|rs|java|kts?|scala|sc|groovy|swift|cr|nim|zig|dart|clj[cs]?|bb|hs|ml|fsx|csx?|tcl|raku|ps1|sh|bash|zsh|ipynb|rmd|qmd|coffee|hy|rkt|applescript|k6)$", re.I)
MONOREPO = {"turbo", "lerna", "lage", "wsrun", "ultra", "wireit"}
PREFIXES = {"sudo", "doas", "env", "timeout", "gtimeout", "nice", "ionice", "chroot", "flock", "stdbuf", "caffeinate"}
RUN_WORDS = {"run", "exec", "x", "shell", "runner", "start", "execute", "eval", "eval-file", "script", "tinker", "--execute", "--"}
INSPECTS = re.compile(r"lint|fmt|format|check|test|cov|doc|style|typ|pretty|prettier|beaut|compil|build|bundle|pack|scan|audit|grep|diff|cloc|scc|tokei|sort|flake|mypy|ruff|black|cop$|biome|ctags|bandit|pint$|psalm|phpstan|phpmd|phpcs|rector|semgrep|ast-grep|^sg$|radon|vulture|pyright|pytype|pyupgrade|autopep8|yapf|spell|typos|hadolint|tidy|detekt|brakeman|reek|standard|^xo$|dprint|madge|knip|prune|jscpd|jscodeshift|highlight|pygmentize|vim?$|emacs|subl|^hx$|less|cat$|^(add|install|i|remove|uninstall|update|upgrade|use|create|new|init|generate|g|convert|edit|view|show|info)$", re.I)
NESTED = set("git npm npx pnpm yarn bunx uv uvx pipx poetry pipenv curl wget docker podman gh twine rsync scp ssh aws gcloud kubectl terraform vercel netlify fly wrangler firebase rake bundle composer mix rails env sudo timeout nohup".split())
SOURCE_OF = {"cargo": ".rs", "dotnet": ".cs .fs", "swift": ".swift", "gradle": ".java .kt .scala .groovy", "mvn": ".java .kt .scala", "sbt": ".scala .java", "dart": ".dart", "stack": ".hs", "cabal": ".hs", "lein": ".clj", "crystal": ".cr", "zig": ".zig", "shards": ".cr", "dune": ".ml"}
SKIP_DIRS = {"node_modules", ".git", "vendor", "deps", "_build", "dist", "build", "target", ".venv", "venv", "__pycache__", "test", "tests", "spec", "__tests__", "bower_components", "Pods", ".next", ".tox", ".nox"}
INCLUDES = re.compile(r"\b(?:source|sys\.source|require|require_once|include|include_once|load|load_file|dofile|require_file|eval_file|run_path|run_module|import_module|import|use|loadfile)\b\s*\(?\s*(?:__DIR__\s*\.\s*|file\s*=\s*)?[\"']([^\"'\n]+)[\"']|^\s*(?:pub\s+)?mod\s+(\w+)\s*;|^\s*(?:_\s+|\w+\s+)?\"([\w.-]+(?:/[\w.-]+)+)\"\s*$|\bfrom\s+[\"']([@~]?/?[\w./@-]+)[\"']", re.M)
CONSTANT = re.compile(r"\\?\b((?:[A-Z]\w*(?:::|\.|\\))*[A-Z]\w*)(?:\.|::|->)(new\b(?:\([^()]*\))?(?:\.|->))?([a-z_]\w*[!?]?)|\bnew\s+\\?((?:[A-Z]\w*\\)*[A-Z]\w+)()()")
ENTRY_VERBS = re.compile(r"(perform|call|run|start|execute|handle|dispatch|process|deliver|invoke)(_\w+|[A-Z]\w*)?!?$")
CODE_FLAGS = {"-c", "-e", "-E", "-p", "-pe", "-r", "--eval", "--print", "eval", "-ne", "-le"}

# tool -> regex on the rest of the line that means "goes out"
OUT = {
    "docker": r"\bpush\b|--push\b|type=registry", "podman": r"\bpush\b|--push\b", "buildah": r"\bpush\b",
    "skopeo": r"\b(copy|sync|delete)\b", "crane": r"\b(push|copy|delete)\b", "oras": r"\bpush\b",
    "cargo": r"\b(publish|yank|owner)\b", "twine": r"\bupload\b", "uv": r"\bpublish\b", "poetry": r"\bpublish\b",
    "flit": r"\bpublish\b", "hatch": r"\bpublish\b", "pdm": r"\bpublish\b", "gem": r"\b(push|yank)\b",
    "rake": r"\brelease\b", "vsce": r"\bpublish\b", "ovsx": r"\bpublish\b", "helm": r"\b(push|install|upgrade|uninstall|rollback)\b",
    "pod": r"\bpush\b", "dart": r"\bpublish\b", "flutter": r"\bpublish\b", "mvn": r"\bdeploy\b",
    "gradle": r"\w*publish\w*", "goreleaser": r"\brelease\b(?!.*(--snapshot|--skip[= ]\S*publish))", "changeset": r"\bpublish\b",
    "lerna": r"\bpublish\b", "np": r"", "semantic-release": r"", "release-it": r"", "jsr": r"\bpublish\b",
    "gh-pages": r"", "surge": r"", "netlify": r"\b(deploy|api|env:set)\b", "ntl": r"\b(deploy|api)\b",
    "firebase": r"\bdeploy\b|:(send|deploy|distribute|set)\b", "railway": r"\b(up|deploy|redeploy)\b", "render": r"\b(deploys?|create)\b",
    "eas": r"\b(submit|update|deploy)\b", "fastlane": r"^(?!.*\b(tests?|lanes|build|lint|scan|gym|screenshots|init|env)\b)", "supabase": r"\b(push|deploy|set)\b(?!.*--local)",
    "shopify": r"\b(push|deploy|publish|release|share)\b", "terraform": r"\b(apply|destroy|import)\b",
    "tofu": r"\b(apply|destroy)\b", "terragrunt": r"\b(apply|destroy|run-all)\b", "pulumi": r"\b(up|update|destroy)\b", "cdk": r"\b(deploy|destroy)\b",
    "sam": r"\bdeploy\b", "serverless": r"\b(deploy|remove)\b", "sls": r"\b(deploy|remove)\b",
    "kubectl": r"\b(apply|create|delete|replace|patch|edit|scale|rollout\s+(restart|undo)|set|run|expose|cp|exec|drain)\b",
    "ansible": r"", "ansible-playbook": r"^(?!.*--(syntax-check|list-\w+|check)\b)", "stripe": None, "cast": r"\b(send|publish)\b", "forge": r"\b(create|--broadcast)\b|--broadcast",
    "solana": r"\b(transfer|deploy|pay)\b", "spl-token": r"\btransfer\b", "bitcoin-cli": r"\bsend\w*", "lncli": r"\b(pay\w*|send\w*)\b",
    "mail": r"", "mailx": r"", "mutt": r"", "neomutt": r"", "sendmail": r"", "msmtp": r"", "swaks": r"", "sendemail": r"", "himalaya": r"\b(send|reply|forward)\b",
    "telegram-send": r"", "signal-cli": r"\bsend\w*", "slackcat": r"", "slack": r"\b(send|deploy|run|chat|api)\b", "twilio": r"\b(create|send|update|remove)\b",
    "ntfy": r"\b(pub|publish|send)\b", "apprise": r"", "imsg": r"\bsend\b", "wacli": r"\bsend\b", "toot": r"\b(post|reply|boost)\b", "t": r"\b(update|dm|reply|retweet)\b", "bird": r"\b(tweet|reply)\b",
    "youtube-upload": r"", "scp": r"", "sftp": r"", "ftp": r"", "lftp": r"", "ssh": r"^(?!-[VGQ]\b)", "mosh": r"", "telnet": r"", "nc": r"", "ncat": r"", "netcat": r"", "socat": r"",
    "rclone": r"\b(copy|copyto|sync|move|moveto|rcat|delete|purge)\b", "gsutil": r"\b(cp|mv|rsync|rm|setmeta|iam|acl)\b", "s3cmd": r"\b(put|sync|del|cp|mv)\b", "mc": r"\b(cp|mirror|mv|rm)\b", "azcopy": r"\b(copy|sync)\b",
    "huggingface-cli": r"\bupload\b", "hf": r"\bupload\b", "ngrok": r"\b(http|tcp|tls|start)\b", "cloudflared": r"\btunnel\b", "lt": r"", "localtunnel": r"",
    "svn": r"\b(commit|ci|import)\b", "hg": r"\bpush\b", "jj": r"\bpush\b", "gt": r"\b(submit|ss|s)\b", "git-lfs": r"\bpush\b",
    "crontab": r"^(?!.*-l\b)", "at": r"^(?!.*-l\b)", "batch": r"", "shortcuts": r"\brun\b", "cliclick": r"", "claude": r"(^|\s)(-p|--print|--settings|--bare|--dangerously\S*|--permission-mode)\b", "codex": r"\bexec\b|--dangerously",
    "act": r"", "transfer": r"", "mosquitto_pub": r"", "kcat": r"(^|\s)-P\b", "kafkacat": r"(^|\s)-P\b", "nats": r"\b(pub|publish|request)\b", "rabbitmqadmin": r"\bpublish\b", "grpcurl": r"^(?!.*\b(list|describe)\b)", "websocat": r"", "wscat": r"",
    "mkdocs": r"\bgh-deploy\b", "cap": r"\bdeploy\S*|^(production|staging)\s", "kamal": r"\b(deploy|setup|redeploy|rollback|app|env)\b", "eb": r"\b(deploy|create|terminate|setenv)\b", "argocd": r"\b(sync|create|delete|set|rollback)\b", "nomad": r"\b(run|stop|dispatch)\b", "skaffold": r"\b(run|deploy|dev)\b", "flux": r"\b(bootstrap|create|delete|reconcile)\b",
    "vault": r"\b(write|put|delete|patch|destroy)\b", "consul": r"\bkv\s+(put|delete)\b", "bq": r"\b(load|insert|mk|rm|cp|update|query)\b", "altool": r"--upload\S*", "xcrun": r"--upload\S*|\bsubmit\b", "tailscale": r"\b(funnel|serve|file\s+cp)\b", "asciinema": r"\bupload\b", "pastebinit": r"", "gist": r"", "tmate": r"", "jira": r"\b(create|edit|move|assign|comment|delete)\b",
    "deno": r"^(publish|deploy)\b", "wandb": r"\bsync\b", "airflow": r"\btrigger\b|\bvariables\s+set\b", "dbt": r"\b(run|build|seed|snapshot)\b.*--target[= ]\S*prod", "databricks": r"\b(run-now|submit|deploy|create|import|cp|delete|run)\b", "temporal": r"\b(start|execute|signal|terminate|cancel)\b", "influx": r"\b(write|delete)\b", "wp": r"--ssh|--http|@prod", "brew": r"\bbump-\w+-pr\b", "codecov": r"", "codecovcli": r"", "coveralls": r"", "web-ext": r"\bsign\b", "telegram-cli": r"",
    "ghp-import": r"(^|\s)(-\w*p\w*|--push)\b", "pyinfra": r"^(?!.*(--dry|@local|@docker))", "dep": r"\b(deploy|rollback|run)\b", "mina": r"", "pssh": r"", "pdsh": r"", "knife": r"\b(ssh|upload|bootstrap)\b", "bolt": r"\brun\b", "salt": r"", "salt-ssh": r"",
    "dvc": r"\bpush\b", "wormhole": r"\bsend\b", "croc": r"\bsend\b", "psst": r"", "ipfs": r"\b(add|publish)\b", "sentry-cli": r"\b(new|upload\S*|finalize|send-event)\b", "clasp": r"\b(push|deploy)\b", "sf": r"\bdeploy\b", "sfdx": r"\bdeploy\b|:push", "newman": r"", "paypal": r"",
}
# tool -> read-only subcommands; everything else goes out
READ_ONLY = {
    "vercel": r"^(ls|list|inspect|logs?|whoami|login|logout|link|pull|dev|build|env\s+(ls|pull)|project\s+(ls|inspect)|domains\s+(ls|inspect)|teams?\s+ls|switch|help|init)\b",
    "wrangler": r"^(dev|whoami|tail|types|login|logout|init|docs|(d1|kv|r2|pages|secret|queues|deployments|versions)\b.*\b(list|info|get|view|status|--local))\b",
    "fly": r"^(status|logs|auth|apps?\s+list|version|doctor|info|config\s+(show|validate))\b",
    "heroku": r"^(logs|apps|ps|auth\S*|config$|config:get|releases$|local|info|login|whoami)",
    "stripe": r"^(listen|logs|login|config|version|help|status|\S+\s+(list|retrieve)|get)\b",
    "aws": r"^(\S+\s+(describe|get|list|ls|head|wait|help|batch-get|query|scan|filter|tail|lookup|validate|simulate|estimate)\S*|configure|sso|s3\s+ls|help)",
    "gcloud": r"^(auth|config|info|version|help|components|.*\b(list|describe|read|get-\S+|print-\S+))\b",
    "az": r"^(login|logout|account|version|.*\b(list|show)\b)",
    "gh": r"^((pr|issue|repo|run|release|workflow|gist|label|cache|project|ruleset|secret|variable|org|codespace|extension|attestation|browse|config|alias|ssh-key|gpg-key)\s+(view|list|ls|status|diff|checks|download|clone|watch|checkout|item-list|field-list|verify|get|set-default|check)|search|auth\s+(status|login|token|setup-git)|status|browse|help|version|completion|config)\b",
    **dict.fromkeys(("doctl", "hcloud", "linode-cli", "oci", "scw", "civo", "ibmcloud", "exo", "vultr-cli"), r"^(auth|login|version|config|.*\b(list|ls|get|show|describe|view)\b)"),
    "glab": r"^((mr|issue|repo|ci|release|snippet|label|pipeline)\s+(view|list|status|diff|checkout|clone|trace|lint|get)|auth\s+(status|login)|help|version)\b",
}
ALIASES = {"flyctl": "fly", "docker-compose": "docker", "vc": "vercel", "gmake": "make", "wrangler2": "wrangler", "netlify-cli": "netlify", "inv": "invoke", "go-task": "task", "gradlew": "gradle", "mvnw": "mvn", "firebase-tools": "firebase", "hub": "gh", "snow": "snowsql"}
GIT_SAFE = set("""add am apply archive bisect blame branch bundle cat-file check-attr check-ignore checkout cherry cherry-pick clean clone
commit config count-objects describe diff diff-index diff-tree difftool fetch filter-branch filter-repo for-each-ref format-patch fsck gc grep hash-object help init log
ls-files ls-remote ls-tree maintenance merge merge-base merge-file merge-tree mergetool mktree mv name-rev notes pull range-diff read-tree rebase reflog
remote repack replace rerere reset restore rev-list rev-parse revert rm shortlog show show-branch show-ref sparse-checkout stash status
submodule switch symbolic-ref tag unpack-file update-index update-ref var verify-commit verify-pack verify-tag version whatchanged worktree write-tree lfs gui""".split())
DRY = re.compile(r"(^|\s)(--dry-?run|--what-?if)(?!=(false|none|0))\b(?!.*no-dry-run)", re.I)
LOCAL_FLAG = re.compile(r"--[\w-]*(?:registry|repository|url|endpoint|host|server)[\w-]*[= ](?:\w+://)?(?:localhost|127\.0\.0\.1|0\.0\.0\.0)\b|--(?:kube-)?context[= ](?:kind-|k3d-|minikube|docker-desktop|orbstack|rancher-desktop|colima)|(?:^|\s)-h[= ]?(?:localhost|127\.0\.0\.1)\b")
QUIET = {"go", "mkdir", "touch", "cp", "mv", "rm", "code", "open", "tsc", "eslint", "prettier", "jest", "vitest", "mocha", "ruff", "black", "mypy", "sed", "awk", "gawk", "tar", "zip", "unzip", "chmod", "chown", "ln", "which", "type",
         "man", "dig", "nslookup", "ping", "basename", "dirname", "realpath", "export", "set", "unset", "kill", "pkill", "pgrep", "sleep", "brew", "apt", "apt-get", "pip", "pip3", "tee", "tr", "sqlite3", "psql", "mysql", "redis-cli", "playwright", "cypress", "rspec", "phpunit", "ctest", "cmake", "ninja", "tig", "delta", "vim", "nano", "convert", "ffmpeg", "ffprobe"}
LAUNCHERS = {"gradle", "mvn", "rails", "rake", "phpunit", "artisan", "console", "bundle", "sail"}
READERS = {"cat", "ls", "grep", "rg", "head", "tail", "less", "more", "jq", "wc", "stat", "file", "diff", "bat", "tree", "du", "shasum", "md5", "echo", "printf", "pwd", "cd", "test", "[", "find", "sort", "uniq", "cut", "true"}
LOUD = re.compile(r"(?:^|[:./_\-])(publish|deploy|push|send|upload|tweet|broadcast|notify|payout|transfer|release(?!-?_?(?:notes|branch))|submit|refund|announce|ship|promote|sendtestemail)(?=$|[:./_\-]|[A-Z])|(?<=[a-z/.])(Publish|Deploy|Push|Send|Upload|Notify)(?=$|[A-Z])")
DB_URL = re.compile(r"\b(?:postgres(?:ql)?|mysql2?|mariadb|mongodb|rediss?|mssql|sqlserver|cockroachdb|clickhouse|cassandra|libsql|oracle)(?:\+\w+)?(?::\w+)*://(?:[^\s\"'@]*@)?([\w.-]+)", re.I)
DB_HOST = re.compile(r"(?:(?:^|\s)-[hSH]\s*=?|\b\w*(?:host(?:name)?|server|dsn)[\"']?\s*(?:=>|[=:,\s])\s*(?:mysql:host=|pgsql:host=)?)[\"']?([A-Za-z0-9][\w-]*(?:\.[\w-]+)+)", re.I)
DB_LIB = re.compile(r"psycopg|mysql|\bpg\b|postgres|mongo|redis|sqlalchemy|knex|sequelize|mariadb|mssql|pyodbc|\bPDO\b|prisma|typeorm|drizzle|cassandra|clickhouse|snowflake|database_url|database/sql", re.I)
DB_WRITE = re.compile(r"\b(?:insert\s+into|update\s+\S+\s+set|(?:delete|merge|replace)\s+(?:from|into)|(?:drop|alter|create)\s+(?:unique\s+|or\s+replace\s+)*(?:table|index|database|schema|user|role|view|column|type|function|trigger|extension|materialized|policy|sequence)|truncate|(?:grant|revoke)\s+[\w, ]+\s+(?:on|to|from)|copy\s+\S+(?:\s*\([^)]*\))?\s+from|refresh\s+materialized|vacuum|reindex)\b|\.(?:insert|update|delete|upsert|replace|drop|remove|create|save|bulk|execute_?many|flush|set|hset|del|rename)\w*\s*\(", re.I)
DB_CLIENTS = {"psql", "mysql", "mariadb", "mongosh", "mongo", "redis-cli", "valkey-cli", "sqlcmd", "clickhouse-client", "clickhouse", "cqlsh", "usql", "pgcli", "mycli", "cockroach", "snowsql"}
DB_LOAD = {"pg_restore", "mysqlimport", "mongorestore", "mongoimport", "dropdb", "createdb", "createuser", "dropuser", "mysqladmin", "pgloader"}
REDIS_WRITE = re.compile(r"(?:^|\s)(set\w*|m?set|getset|del|unlink|flush\w+|h(?:m?set\w*|del|incr\w*)|[lr](?:push\w*|pop|rem|trim)|s(?:add|rem|move|pop)|z(?:add|rem\w*|incrby)|(?:incr|decr)\w*|p?expire\w*|persist|append|publish|xadd|rename\w*|restore|eval\w*|config\s+set|shutdown)(?=\s)|flush(?:all|db)", re.I)
MIGRATES = re.compile(r"""(?:^|[\s/])(?:prisma\s+(?:migrate\s+(?:deploy|reset|dev|resolve)|db\s+(?:push|seed|execute))|drizzle-kit\s+(?:push|migrate|drop)|knex\b.*\b(?:migrate|seed):(?!status|list|make|currentVersion)
|sequelize\S*\s+db:(?!migrate:status)|typeorm\S*\b.*(?:migration:(?:run|revert)|schema:(?:sync|drop))|alembic\b.*\b(?:upgrade|downgrade|stamp)\b|flask\b.*\bdb\s+(?:upgrade|downgrade)|manage\.py\s+(?:migrate|flush|loaddata)
|(?:rails|rake)\b.*\bdb:(?!migrate:status|version|schema:dump|abort)|(?:flyway|liquibase|dbmate|goose|migrate|atlas|sqitch|node-pg-migrate|mikro-orm|sqlx|diesel|evolve|yoyo|graphile-migrate|umzug|tern)\b.*\b(?:up|down|migrate|migration:up|apply|deploy|revert|clean|repair|undo|update\S*|rollback\S*|drop|force|reset|redo|run)\b
|artisan\s+(?:migrate(?!:status)|db:(?:seed|wipe))|ecto\.(?:migrate|rollback|drop|reset|setup)|doctrine:(?:migrations:(?:migrate|execute)|schema:(?:update|drop)|fixtures\S*))""".replace("\n", ""), re.I)
MIGRATORS = set("prisma drizzle-kit knex sequelize sequelize-cli typeorm alembic flask flyway liquibase dbmate goose migrate atlas sqitch node-pg-migrate mikro-orm sqlx diesel rails artisan".split())
PROD = re.compile(r"(?:\b\w*ENV(?:IRONMENT)?=|--?(?:e|env|environment|target|profile|config|database|db|settings|url)[= ]\S*?|\.env\.|\bservice=|\$\{?\w*?|environ\W+\w*?|getenv\W+\w*?|\benv\.\w*?)(?:prod|production|live|staging)(?![a-z])", re.I)
# task runner -> where its tasks are written
TASK_FILES = {
    "make": "GNUmakefile makefile Makefile", "just": "justfile Justfile .justfile", "task": "Taskfile.yml Taskfile.yaml taskfile.yml", "rake": "Rakefile rakefile Rakefile.rb lib/tasks/*.rake lib/tasks/**/*.rake", "rails": "lib/tasks/*.rake lib/tasks/**/*.rake",
    "invoke": "tasks.py tasks/*.py", "fab": "fabfile.py fabfile/*.py", "nox": "noxfile.py", "doit": "dodo.py", "gulp": "gulpfile.*", "grunt": "Gruntfile.*", "jake": "Jakefile Jakefile.js", "mage": "magefile.go magefiles/*.go", "thor": "Thorfile *.thor lib/tasks/*.thor",
    "gradle": "build.gradle build.gradle.kts */build.gradle */build.gradle.kts", "composer": "composer.json", "deno": "deno.json deno.jsonc", "poe": "pyproject.toml poe_tasks.toml", "pdm": "pyproject.toml", "hatch": "pyproject.toml hatch.toml", "uv": "pyproject.toml", "poetry": "pyproject.toml",
    "pipenv": "Pipfile", "foreman": "Procfile*", "honcho": "Procfile*", "overmind": "Procfile*", "hivemind": "Procfile*", "lefthook": "lefthook.yml .lefthook.yml", "mise": "mise.toml .mise.toml", "tox": "tox.ini", "earthly": "Earthfile", "fastlane": "fastlane/Fastfile Fastfile", "mix": "mix.exs",
    "pixi": "pixi.toml pyproject.toml", "rye": "pyproject.toml", "nx": "project.json */project.json */*/project.json package.json", "lein": "project.clj", "dvc": "dvc.yaml", "snakemake": "Snakefile workflow/Snakefile", "pre-commit": ".pre-commit-config.yaml", "robo": "RoboFile.php", "dep": "deploy.php", "waf": "wscript", "scons": "SConstruct", "moon": "moon.yml */moon.yml */*/moon.yml", "npm-run-all": "package.json", "run-s": "package.json", "run-p": "package.json",
}
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0", "host.docker.internal"}
SEND_QUERY = re.compile(r"(?=.*[?&](text|message|msg|body|sms|content|subject)=)(?=.*[?&](phone|to|chat_id|chat|recipient|number|token|api_?key|channel|user)=)", re.I)
SEND_URL = re.compile(r"/(send\w*|publish\w*|chat\.\w*(post|update|delete)\w*|postmessage|payments?|charges?|transfers?|payouts?|orders?/create|checkout|trigger\w*|hooks?|webhooks?)(?=[/?#\"'\s]|$)", re.I)
URL = re.compile(r"\b(?:https?|wss?|ftp|smtps?)://[^\s\"'`<>)\\]+", re.I)


def sends(url):
    """A GET that acts: /sendMessage, /webhook/…, ?phone=…&text=…"""
    return bool(SEND_URL.search(url) or SEND_QUERY.search(url) or re.search(r"[?&](\w*(send|publish|notify|trigger)\w*=(?!false|0)|(action|cmd|event|do)=(send|publish|post|pay|deploy))", url, re.I))


def is_local(url):
    if "://" not in url:
        url = "http://" + url
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return host in LOCAL_HOSTS or host.endswith(".localhost")


# ───────────────────────────── code scanner ─────────────────────────────
METHODS = r"(?:POST|PUT|PATCH|DELETE)"
CODE_OUT = [(re.compile(p, f), why) for p, f, why in [
    (r"\b(?:requests|httpx|session|client|sess|http|axios|got|ky|superagent|needle|s|c)\s*(?:\(\s*\))?\.\s*(?:post|put|patch|delete)\s*\(\s*(?:url\s*=\s*)?(?:f?[\"'`]\s*(?:https?:|\$?\{)|[A-Za-z_])", re.I, "HTTP write"),
    (r"[\w)\]]\s*\.\s*(?:post|put|patch|delete)\s*\(\s*(?:url\s*=\s*)?f?[\"'`]https?:|\brequire\s*\([^)\n]*\)\.(?:post|put|patch|delete)\s*\(|\b(?:POST|PUT|PATCH|DELETE)\s*\(\s*[\"']https?:", re.I, "HTTP write"),
    (r"[\"']?\b(?:\w*method|type)\b[\"']?\s*[:=]\s*[\"'`]" + METHODS + r"[\"'`]", re.I, "HTTP write"),
    (r"\.\s*(?:request|open|fetch|urlopen)\s*\(\s*(?:method\s*=\s*)?[\"'`]" + METHODS + r"[\"'`]", re.I, "HTTP write"),
    (r"(?:urlopen|Request)\s*\([^\n]*,\s*(?:data\s*=|[a-z_]*data|[a-z_]*body)", 0, "HTTP write"),
    (r"Net::HTTP(?:::|\.)(?:Post|Put|Patch|Delete|post)|HTTParty\.(?:post|put)|Faraday\.post|LWP::UserAgent|HTTP::Tiny|CURLOPT_POST|stream_context_create|sendBeacon\s*\(|http\.Post(?:Form)?\s*\(|http\.NewRequest", 0, "HTTP write"),
    (r"\breq_method\s*\(\s*[\"'](?:POST|PUT|PATCH|DELETE)|\breq_body_\w+\s*\(|\bhttr::(?:POST|PUT|PATCH|DELETE)\b|\bsheet_(?:write|append)\s*\(|\bdeploy(?:App|Doc|Site)\s*\(|\bsmtp_send\s*\(|library\(httr\)[\s\S]*?\b(?:POST|PUT|PATCH|DELETE)\s*\(", 0, "HTTP write"),
    (r"\(\s*(?:[\w.-]+/)(?:post|put|patch|delete)\s+[^\s)]|(?:RestClient|\bHTTP|Faraday|Excon|Typhoeus|HTTParty|HTTP::Client|\bconn(?:ection)?)\s*\.\s*(?:post|put|patch|delete)\b|Request(?:\.Builder|::Common)[\s\S]{0,800}?[.\s](?:post|put|patch|delete|POST|PUT)\s*[( ]|HTTP::Request->new\s*\(\s*['\"]?(?:POST|PUT|PATCH|DELETE)|\b(?:post|put)(?:Content|-pure-port)\b|\bhttp\s+(?:post|put|patch|delete)\s+(?:-\S+\s+)*[\"'$(]?(?:https?:|\$|\w+\))|\bwp_(?:safe_)?remote_post\s*\(", 0, "HTTP write"),
    (r"new\s+WebSocket\s*\(|websockets?\.connect|socket\.(?:create_connection|socket)|net\.(?:connect|createConnection|Dial)|tls\.connect|fsockopen|TCPSocket|IO::Socket", 0, "raw connection"),
    (r"\bsmtplib\b|\bnodemailer\b|Net::SMTP|\byagmail\b|smtp\.SendMail|\baiosmtplib\b|\bPHPMailer\b|(?<![\w.>])mail\s*\(\s*[\"'$]|(?<!function )(?<![\w.>])mail\s*\(\s*\$?\w+[^)]*,", 0, "sends e-mail"),
    (r"(?:import|from|require\s*\(\s*)\s*[\"']?(?:stripe|twilio|sendgrid|@sendgrid/\S+?|resend|slack_sdk|@slack/[\w-]+|telegram|telethon|telebot|aiogram|tweepy|twitter-api-v2|paypalrestsdk|@paypal/[\w-]+|discord(?:\.js)?|mailchimp\w*|postmark\w*|facebook_business|instagrapi|atproto|mastodon|praw|web3|ethers|vonage|whatsapp-web\.js|baileys|pywhatkit|paramiko|fabric|ftplib|pysftp|braintree|square|plaid|pusher|firebase-admin|octokit|@octokit/[\w-]+|github)\b", re.I, "uses a sending or paying library"),
    (r"import\s+\w[\w{}, *$]*\s+from\s+[\"'](?:stripe|twilio|resend|nodemailer|@sendgrid/|@slack/|discord\.js|@octokit/|octokit|ethers|square|postmark)", 0, "uses a sending or paying library"),
    (r"\.from_?\(\s*[\"'`]\w+[\"'`]\s*\)\s*\.\s*(?:insert|upsert|update|delete)\s*\(|\.table\(\s*[\"']\w+[\"']\s*\)\s*\.\s*(?:insert|upsert|update|delete)\s*\(", 0, "writes to a hosted database"),
    (r"(?:import|from|require\s*\(|use|\")\s*[\"'({]?\s*(?:@aws-sdk/|aws-sdk|cloud\.google\.com/go|@google-cloud/|google\.cloud|googleapiclient|googleapis|@azure/|azure\.|github\.com/aws/|minio|@vercel/blob|cloudinary|algoliasearch|@notionhq/|notion_client|airtable|shopify|@shopify/|hubspot|jira|kafka\w*|kafkajs|pika|amqplib|paho|mqtt)[\s\S]*?(?:\b(?:put|send|publish|create|delete|update|upload|insert|write|save|copy|add)[A-Z_]?\w*\s*\(|new\s+(?:Put|Send|Publish|Create|Delete|Update)\w+|NewWriter|\.(?:put|send|publish|create|upload)\b)", re.I, "writes to an online service"),
    (r"\.\s*POST\s*\(|(?:HttpMethod\.|Method::|http\.Method)(?:Post|Put|Patch|Delete)\b|\.setRequestMethod\s*\(\s*\"(?:POST|PUT)|(?:PostAsync|PutAsync|SendAsync|PostAsJsonAsync)\s*\(|(?:reqwest|ureq|HTTPoison|Req|Tesla|Finch)[\s\S]{0,2000}?[.:]{1,2}post!?\s*\(?|Http::(?:\w+\([^)]*\)->)*(?:post|put)\s*\(|->(?:post|put|patch)\s*\(\s*['\"]https?:|->request\s*\(\s*['\"](?:POST|PUT)", 0, "HTTP write"),
    (r"(?:Invoke-(?:RestMethod|WebRequest)|\birm\b|\biwr\b)[^\n]*-Method\s+['\"]?(?:Post|Put|Patch|Delete)|Publish-(?:Module|Script|PSResource)|Send-MailMessage", re.I, "publishes or sends"),
    (r"send_mass_mail|send_mail\s*\(|EmailMessage\s*\(|ActionMailer|deliver_(?:now|later)|Mail::(?:to|send|raw)|\bwp_mail\s*\(|javax\.mail|jakarta\.mail|\bMail\.deliver\b|Bamboo|Swoosh|mail\s*\(\s*trim", 0, "sends e-mail"),
    (r"\.(?:chat\.postMessage|postMessage\s*\(\s*\{\s*channel|sendText|send_text|sendPhoto|send_photo|messages\.create\s*\([^)]{0,200}\b(?:to|from_?)\b\s*[:=]|create_tweet|update_status|createRelease|create_release|create_pull|createIssue|create_issue|paymentIntents\.create|charges\.create|basic_publish|append_rows?\s*\(|DiscordWebhook\s*\(|upload_(?:folder|file|fileobj|blob)\w*\s*\(|push_to_hub|transfers\.create|payouts\.create)", re.I, "sends, publishes or pays"),
    (r"(?:b64decode|atob\s*\(|codecs\.decode|fromhex|unhexlify|fromCharCode|\.pack\(|\[\s*(?:\d{2,3}\s*,\s*){4,})[\s\S]{0,250}?(?:\bexec|system|Popen|\brun\(|spawn|eval|\bsend\()|(?:\bexec\w*|system|Popen|\brun|spawn\w*|\beval)\s*\([^\n]{0,250}(?:codecs\.decode|\.pack\(|\bsprintf\()|\.send\s*\([^,)\n]*\+", 0, "hides what it runs"),
    (r"boto3.{0,4000}?\.(?:put|send|publish|create|delete|update|upload|invoke|run|start)_\w+\s*\(", re.S, "writes to AWS"),
    (r"\.\s*(?:sendMail|send_message|sendMessage|send_email|sendEmail|chat_postMessage|postMessage\s*\(\s*\{\s*channel|messages\(\)\.send)\b", 0, "sends a message"),
    (r"getattr\s*\(\s*(?:requests|httpx|smtplib|os|subprocess)\b|\b(?:requests|axios|httpx)\s*\[|__import__\s*\(", 0, "hides which function it calls"),
    (r"\bimportlib\.import_module\s*\(\s*(?![\"'][\w.]+[\"']\s*[,)])", 0, "hides which module it loads"),
    (r"(?:getattr\s*\([^,\n]+,|require\s*\(|import\s*\(|\w\[)\s*(?:[\"'`][^\"'`\n]*[\"'`]\s*\+|[\"'`]{2}\.join|\[[^\]\n]*\]\.join)", 0, "hides which function it calls"),
    (r"(?:os\.(?:system|popen)|subprocess\.\w+|exec(?:Sync|File|FileSync)?|spawn(?:Sync)?|system|urlopen|create_connection|fetch|requests\.\w+)\s*\((?=[^\n]{0,300}(?:b64decode|atob\s*\(|fromhex|unhexlify|rot13|\bchr\b|fromCharCode|[\"']base64[\"']|decode64|\[::-1\]|\.reverse\())|\b\w+\.(?:run|call|Popen)\s*\([^\n]{0,200}\[::-1\]", 0, "hides what it runs or where it connects"),
    (r"(?:\bexec|\beval|new\s+Function|vm\.run\w+)\s*\((?=[^\n]{0,300}(?:b64decode|base64|atob|fromhex|unhexlify|codecs|decompress|chr\(|fromCharCode|urlopen|requests\.|\[::-1\]|reverse\(|join\())", 0, "runs hidden code"),
    (r"System Events|keystroke|\bclick\b\s+(?:button|at)|tell\s+(?:application|app)\s+\"(?:Mail|Messages|WhatsApp|Slack|Telegram|Microsoft Outlook)\"|do shell script", re.I, "drives other apps"),
    (r"\.claude[\"'/\\, )]+settings|\.codex[\"'/\\, )]+(?:hooks|config)|disableAllHooks|sendbrake", 0, "touches the brake itself"),
    (r"pyautogui|pynput|robotjs|nut-js|CGEventPost", 0, "controls mouse or keyboard"),
]]
# client.post("/path"): the address is somewhere else. Not a server that declares a route, nor a test.
REL_WRITE = re.compile(r"^(?!\s*@)[^\n]*?(?:(await)\s+)?\$?\b(?!(?:app|router|server|routes?|bp|blueprint|fastify|r|e|mux)\b)(\w+)(?:\.|->)(?:post|put|patch|delete)\b!?\s*(?:<[^>\n]*>)?[( ]\s*(?:url\s*[=:]\s*)?f?[\"'`](?![^\n]*(?:=>|\bfunction\b|\breq\b\s*,\s*res))", re.M)
HTTP_CLIENT = re.compile(r"httpx|\brequests\b|aiohttp|axios|\bky\b|\bgot\b|undici|ofetch|faraday|guzzle|resty|base_?ur[li]|rest.?client|HttpClient", re.I)
TESTS = re.compile(r"\bdef test_|\bpytest\b|unittest|TestClient|supertest|\bdescribe\s*\(")
SPAWNS = re.compile(r"subprocess|os\.(?:system|popen|exec|spawn)|child_process|\bexec(?:Sync|File|FileSync)?\s*\(|spawn(?:Sync)?\s*\(|execa|zx|\bsystem\b|popen|shell_exec|passthru|Deno\.Command|Bun\.(?:\$|spawn)|exec\.Command|`|%x|qx|pexpect|\bsh\.|\bsh\s*[(\"']|\.run\(|commandLine|[\"']actions[\"']", re.I)
STRING = re.compile(r"\"\"\"(.*?)\"\"\"|'''(.*?)'''|\"((?:[^\"\\\n]|\\.)*)\"|'((?:[^'\\\n]|\\.)*)'|`((?:[^`\\]|\\.)*)`", re.S)
IMPORTS = re.compile(r"^\s*(?:from\s+(\.*[\w.]+)\s+import\s+([\w, ]+)|import\s+([\w., ]+))|(?:require|import)\s*\(\s*[\"'](\.[^\"']+)|(?:from|import)\s+[\"'](\.[^\"']+)|require_relative\s+[\"']([^\"']+)", re.M)


class Ctx:
    def __init__(self, cwd, trusted=()):
        self.cwd, self.env, self.depth = cwd, {}, 0
        self.root, self.src, self.fetched, self.index = cwd, "", False, None
        self.files, self.seen, self.touched, self.trusted = {}, set(), set(), set(trusted)

    def path(self, p):
        return os.path.normpath(os.path.join(self.cwd, os.path.expanduser(str(p))))

    def read(self, path):
        """Reads a script and remembers its hash, so a change while we ask is noticed."""
        try:
            if not os.path.isfile(path) or os.path.getsize(path) > MAX_FILE:
                return None
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            return None
        self.files[path] = hashlib.sha256(data).hexdigest()
        return data


def project(ctx):
    """The project's own code files (no dependencies, no tests)."""
    if ctx.index is None:
        ctx.index = []
        for top, dirs, names in os.walk(ctx.root):
            dirs[:] = [] if top[len(ctx.root):].count(os.sep) > 9 else sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
            ctx.index += [os.path.join(top, n) for n in names if CODE_FILE.search(n)]
            if len(ctx.index) > 5000:
                break
    return ctx.index


def module_files(name, ctx, base=None):
    """acme.jobs.sync, lib/x, @/lib/x: the project files that name can mean."""
    name = re.sub(r"^(?:[@~]/|package:\w+/|file:)", "", name)
    name = name.lstrip("/") if name.startswith("/") and not os.path.exists(name) else name
    forms = {name, name.replace(".", "/"), name.replace(".", "/").replace("-", "_")}
    out = []
    for root in dict.fromkeys(x for x in (base, ctx.cwd, ctx.root) if x):
        for sub in ("", "src", "lib", "app"):
            for f in forms:
                p = os.path.normpath(os.path.join(root, sub, f))
                out += [p] if CODE_FILE.search(p) and os.path.isfile(p) else []
                if os.path.isdir(os.path.dirname(p)):
                    out += [x for x in glob.glob(glob.escape(p) + ".*") + glob.glob(glob.escape(p) + "/__main__.py") + glob.glob(glob.escape(p) + "/index.*") + glob.glob(glob.escape(p) + "/mod.rs") if CODE_FILE.search(x)]
    return list(dict.fromkeys(out))


def class_files(name, ctx, ext):
    """Acme::DigestJob, com.acme.Sync: the file named after the class."""
    parts = [x for x in re.split(r"::|[.\\]", name) if x]
    flat = lambda t: t.replace("_", "").lower()
    found = [p for p in project(ctx) if flat(os.path.splitext(os.path.basename(p))[0]) == flat(parts[-1]) and os.path.splitext(p)[1].lower() in ext]
    near = [p for p in found if len(parts) > 1 and flat(parts[-2]) in flat(p)]
    return (near or found)[:4]


def references(text, ctx, base, ext):
    """Files a script brings in by a way other than a plain Python or JS import."""
    out = []
    for groups in INCLUDES.findall(text):
        name = next((g for g in groups if g), "")
        if ext == ".go":
            for k in range(name.count("/") + 1):
                d = os.path.join(ctx.root, name.split("/", k)[-1])
                if k and os.path.isdir(d):
                    out += [p for p in glob.glob(os.path.join(glob.escape(d), "*.go")) if not p.endswith("_test.go")]
                    break
        elif name and not name.startswith("node:"):
            out += module_files(name, ctx, base)
    if ext in (".rb", ".rake", ".ex", ".exs", ".php", ".java", ".kt", ".scala", ".groovy", ".cs", ".pl"):
        family = {".exs": (".ex", ".exs"), ".ex": (".ex", ".exs"), ".rake": (".rb",), ".java": (".java", ".kt"), ".kt": (".java", ".kt")}.get(ext, (ext,))
        for m in list(CONSTANT.finditer(text))[:200]:
            name, method = m.group(1) or m.group(4), m.group(3)
            for p in class_files(name, ctx, family):
                body = (ctx.read(p) or b"").decode("utf-8", "replace")
                if not method or method == "new" or ENTRY_VERBS.match(method) or re.search(r"\b(?:def|defp|function|fun|void|static)\b[^\n(]*\b%s\b" % re.escape(method.rstrip("!?")), body):
                    out.append(p)
    return list(dict.fromkeys(out))


def declared(name, ctx):
    """A command that the project declares elsewhere: an entry point, a framework command."""
    if not re.fullmatch(r"[A-Za-z][\w.:-]*", name) or os.path.exists(ctx.path(name)):
        return []
    out, quoted = [], re.escape(name)
    for f in ("pyproject.toml", "setup.cfg", "setup.py"):
        text = (ctx.read(ctx.path(f)) or b"").decode("utf-8", "replace")
        for mod in re.findall(r"(?m)^[\s\"']*%s[\"']?\s*=\s*[\"']?([\w.]+):\w+" % quoted, text):
            out += module_files(mod, ctx)
    text = (ctx.read(ctx.path("package.json")) or b"").decode("utf-8", "replace")
    entries = re.search(r"\"bin\"\s*:\s*\{([^}]*)\}", text)
    for f in re.findall(r"\"%s\"\s*:\s*\"([^\"]+)\"" % quoted, entries.group(1)) if entries else []:
        out += module_files(f, ctx)
    for p in project(ctx):
        where = os.path.relpath(p, ctx.root)
        if re.search(r"(^|/)(commands?|mix/tasks|cli|console|tasks)(/|\.\w+$)|(^|/)(app|wsgi|manage)\.py$", where, re.I):
            if os.path.splitext(os.path.basename(p))[0] == name.replace("-", "_") or re.search(rb"(?:[\"'])%s(?=[\"'\s{])" % quoted.encode(), ctx.read(p) or b"") or \
                    "mix/tasks" in where and re.search(r"Mix\.Tasks\.%s\s" % quoted.replace("_", ""), (ctx.read(p) or b"").decode("utf-8", "replace"), re.I):
                out.append(p)
    return list(dict.fromkeys(out))[:8]


def launches(name, c, a, ctx):
    """Any program that is handed something to run: a command, code, a script, a module, a class or a declared name."""
    if not a:
        return [r for p in declared(name, ctx) for r in scan_file(p, ctx)]
    words = [x for x in a if not x.startswith("-")]
    runs = any(x in RUN_WORDS or x.startswith("--exec") for x in a[:-1])
    if not runs and (INSPECTS.search(name) or any(INSPECTS.search(x) for x in words[:1] if not CODE_FILE.search(x))) or words[:1] and re.fullmatch(r"add|install|i|remove|uninstall|update|upgrade|use", words[0]):
        return []
    why, i = [], 0
    while i < len(a):
        x, more = a[i], a[i + 1:]
        base = os.path.basename(re.sub(r"(?<=.)@[\w.^~-]+$", "", x))
        i += 1
        flag, eq, val = x.partition("=") if x.startswith("-") else (x, "", "")
        val = val or (more[0] if more else "")
        if x == "--" and more and not more[0].startswith("-") or not x.startswith("-") and more and (base in SHELLS or INTERPRETERS.match(base) or base in NESTED):
            sub = Cmd(c.source)
            sub.stdin, sub.words = c.stdin, more if x == "--" else [word(base)] + more
            return why + command(sub, ctx)
        if flag in ("-m", "--module") and val:
            for p in module_files(val, ctx):
                why += scan_file(p, ctx, "code")
        elif flag in ("-c", "-x", "-s", "-e", "--exec", "--command", "--cmd", "--run", "--eval", "--expr", "--execute", "--shell-command") or flag in ("eval", "runner", "exec", "run"):
            if re.search(r"\s|\(", val) or re.match(r"[A-Z]\w*[.:]", val):
                why += shell(val, ctx, quiet=True) if not re.match(r"[\w:.\\]+[(.]", val) else []
                why += scan_code(val, ctx, ctx.cwd) + [r for p in references(val, ctx, ctx.cwd, SCRIPT_OF.get(name, ".rb")) for r in scan_file(p, ctx)]
        if not x.startswith("-") and CODE_FILE.search(x) and os.path.isfile(ctx.path(x)):
            if not (x.endswith(".ipynb") and "convert" in " ".join([name] + a) and "--execute" not in a):
                why += scan_file(ctx.path(x), ctx, None, more)
        cls = re.search(r"(?:^|[=\s])((?:[a-z]\w*\.)+[A-Z]\w+)$", x)
        for p in class_files(cls.group(1), ctx, (".java", ".kt", ".scala", ".groovy")) if cls else []:
            why += scan_file(p, ctx)
        if " " in x and not x.startswith("-") and name in ("hyperfine", "concurrently", "sbt", "watchexec", "start-server-and-test"):
            why += command_line(x, ctx)
    for x in [name] + [x for x in words[:3] if " " not in x]:
        for p in declared(x, ctx):
            why += scan_file(p, ctx)
    if any(re.match(r"--(push|publish|upload|deploy|send|notify|broadcast)$", x) for x in a) and not DRY.search(" ".join(a)):
        why.append("%s: asked to publish or send" % name)
    return list(dict.fromkeys(why))


SCRIPT_OF = {"mix": ".ex", "iex": ".ex", "elixir": ".ex", "artisan": ".php", "wp": ".php", "console": ".php"}


def command_line(text, ctx):
    words = [word(t) for t in text.split()]
    head = Cmd()
    head.words = words
    return command(head, ctx) if known(words[0]) else [r for w in words for r in ([r for p in class_files(w, ctx, (".java", ".scala", ".kt")) for r in scan_file(p, ctx)] if re.match(r"(\w+\.)+[A-Z]", w) else [])]


def project_program(name, a, ctx):
    """cargo run, gradle run…: the program is the project itself."""
    text = " ".join(a)
    pick = re.search(r"(?:--bin|--example|--project|-p|--package|--product)[= ](\S+)", text)
    files = [p for p in project(ctx) if os.path.splitext(p)[1] in SOURCE_OF[name].split()]
    if pick:
        tag = os.path.basename(pick.group(1).rstrip("/"))
        files = [p for p in files if re.search(r"(^|[/.])%s([/.]|$)" % re.escape(tag), os.path.relpath(p, ctx.root))] or files
    elif name == "cargo":
        files = [p for p in files if "/bin/" not in p and "/examples/" not in p]
    return [r for p in files[:80] for r in scan_file(p, ctx, "code")]


def expand_files(c, ctx):
    """The files that ls, find or echo would hand to the next command."""
    if c is None or not c.words:
        return []
    name, a = os.path.basename(c.words[0]), c.words[1:]
    if name in ("find", "fd"):
        names = [a[i + 1] for i, x in enumerate(a[:-1]) if x in ("-name", "-iname", "-path")] or ["*"]
        top = ctx.path(a[0]) if a and not a[0].startswith("-") else ctx.cwd
        return [p for p in project(ctx) if (p + os.sep).startswith(top.rstrip("/") + os.sep) and any(fnmatch.fnmatch(os.path.basename(p), n) for n in names)][:50]
    if name in ("ls", "echo", "printf"):
        return [p for x in a if not x.startswith("-") for p in sorted(glob.glob(ctx.path(x + "/*" if os.path.isdir(ctx.path(x)) else x))) if os.path.isfile(p)][:50]
    return []


def literals(text):
    return [next(g for g in m.groups() if g is not None) for m in STRING.finditer(text)]


def scan_code(text, ctx, base, ext=""):
    why = []
    urls = [u for u in URL.findall(text)]
    only_local = bool(urls) and all(is_local(u) for u in urls) and not re.search(r"environ|getenv|process\.env|argv|input\(", text)
    for rx, reason in CODE_OUT:
        if rx.search(text) and not (only_local and reason in ("HTTP write", "raw connection")):
            why.append("code: " + reason)
    if any(sends(u) and not is_local(u) for u in urls):
        why.append("code: calls a URL that sends")
    if SPAWNS.search(text):
        for lit in literals(text):
            first = re.match(r"\s*(?:\w+=\S+\s+)*([\w./-]+)\s+\S", lit)
            if first and known(os.path.basename(first.group(1))):
                why += ["code: " + r for r in shell(lit, ctx, quiet=True)]
        for m in re.finditer(r"(?:[\[(]|commandLine\s)(\s*(?:\"[^\"\n]*\"|'[^'\n]*'|\*?[\w.]+(?:\([^()\n]*\))?)(?:\s*,\s*(?:\"[^\"\n]*\"|'[^'\n]*'|\*?[\w.]+(?:\([^()\n]*\))?))*)", text):
            parts = literals(m.group(1))
            if len(parts) > 1 and known(os.path.basename(parts[0])):
                why += ["code: " + r for r in shell(" ".join(shlex.quote(p) for p in parts), ctx, quiet=True)]
    if not only_local and not TESTS.search(text) and any(m.group(1) or HTTP_CLIENT.search(text) for m in REL_WRITE.finditer(text)):
        why.append("code: HTTP write")
    if DB_LIB.search(text) and DB_WRITE.search(text) and remote_db(text, ctx, code=True):
        why.append("code: writes to a remote database")
    if base and ctx.depth < MAX_DEPTH:
        ctx.depth += 1
        roots = dict.fromkeys((base, ctx.root, ctx.cwd, os.path.join(ctx.root, "src")))
        for f in dict.fromkeys([f for r in roots for f in local_imports(text, r)] + (references(text, ctx, base, ext) if ext else [])):
            why += scan_file(f, ctx)
        ctx.depth -= 1
    return why


def local_imports(text, base):
    out = []
    for m in IMPORTS.finditer(text):
        frm, names, imp, a, b, rb = m.groups()
        mods = []
        if frm:
            up = len(frm) - len(frm.lstrip("."))
            root = "../" * (up - 1) + frm.lstrip(".").replace(".", "/")
            mods = [root] + [os.path.join(root, x.strip()) for x in names.split(",")]
        elif imp:
            mods = [x.strip().split(" ")[0].replace(".", "/") for x in imp.split(",")]
        for mod in mods:
            out += [os.path.join(base, mod + ".py"), os.path.join(base, mod, "__init__.py")]
        rel = a or b or rb
        if rel:
            p = os.path.join(base, rel)
            out += [p, re.sub(r"\.js$", ".ts", p)] + [p + e for e in (".js", ".ts", ".mjs", ".cjs", ".tsx", ".rb", "/index.js", "/index.ts")]
    return [os.path.normpath(p) for p in dict.fromkeys(out) if os.path.isfile(p)]


def scan_file(path, ctx, lang=None, args=()):
    """What a script does. A rehearsal passes if the script has one; a file that is not there sends nothing."""
    why = scan_script(path, ctx, lang)
    if (DRY.search(" ".join(args)) or re.fullmatch(r"1|true|yes", ctx.env.get("DRY_RUN", ""), re.I)) and re.search(rb"dry.?run", ctx.read(os.path.realpath(path)) or b"", re.I):
        why = [r for r in why if "brake" in r]
    return why


def notebook(text):
    """Only the code cells; a line that starts with ! is a shell command."""
    try:
        cells = ["".join(x.get("source", "")) for x in json.loads(text).get("cells", []) if x.get("cell_type") == "code"]
    except (ValueError, AttributeError, TypeError):
        return text
    return re.sub(r"(?m)^\s*[!%](?:sh\s+)?(.+)$", lambda m: "system(%s)" % json.dumps(m.group(1)), "\n".join(cells))


def scan_script(path, ctx, lang):
    real = os.path.realpath(path)
    if (real, lang) in ctx.seen:
        return []
    ctx.seen.add((real, lang))
    if real in ctx.touched:
        return ["runs a script written in this same command"]
    data = ctx.read(real)
    if data is None:
        if re.search(r"(^|/)(vendor/bin|node_modules/\.bin|\.?venv/bin)/", path) and real not in ctx.touched:
            return []           # an installed package that is not here: out of reach, see Limits
        if not os.path.exists(real) and not ctx.fetched and not LOUD.search(os.path.splitext(os.path.basename(path))[0]):
            return []
        return ["runs a script that cannot be read: " + os.path.basename(path)]
    if b"\0" in data[:4000]:
        return []           # compiled program: out of reach, see Limits
    text = data.decode("utf-8", "replace")
    if real.endswith(".ipynb"):
        text, lang = notebook(text), "code"
    if lang is None:
        first = text.split("\n", 1)[0]
        ext = os.path.splitext(real)[1]
        if first.startswith("#!"):
            lang = "sh" if re.search(r"\b(ba|z|da|k)?sh\b", first) else "code"
        else:
            lang = "sh" if ext in ("", ".sh", ".bash", ".zsh", ".command") else "code"
    if ctx.depth >= MAX_DEPTH:
        return ["scripts nested too deep to check"]
    if lang == "sh":
        old, ctx.depth = dict(ctx.env), ctx.depth + 1
        try:
            return ["script %s: %s" % (os.path.basename(path), r) for r in shell(text, ctx)]
        finally:
            ctx.env, ctx.depth = old, ctx.depth - 1
    return ["%s: %s" % (os.path.basename(path), r) for r in scan_code(text, ctx, os.path.dirname(real), os.path.splitext(real)[1].lower() or ".rb")]


# ───────────────────────────── command rules ─────────────────────────────
def known(name):
    name = ALIASES.get(name, name)
    return name in OUT or name in READ_ONLY or name in MONOREPO or name in TASK_FILES or name in DB_CLIENTS or name in DB_LOAD or name in MIGRATORS or name in SHELLS or name in WRAPPERS or bool(INTERPRETERS.match(name)) or \
        name in ("git", "curl", "wget", "http", "https", "xh", "xhs", "npm", "pnpm", "yarn", "make", "just", "task", "rsync", "eval", "source", "sendbrake.py")


def shell(src, ctx, quiet=False):
    """Reasons why this shell text goes out. Empty list: it does not, as far as we can see."""
    if ctx.depth > MAX_DEPTH:
        return ["commands nested too deep to check"]
    try:
        cmds, subs = parse_shell(src, ctx.env)
    except (Unreadable, IndexError) as e:
        return [] if quiet else ["shell text cannot be read (%s)" % e]
    why, outer = [], ctx.src
    ctx.src = outer + "\n" + src if len(outer) < 20000 else src
    ctx.depth += 1
    try:
        for s in subs:
            why += shell(s, ctx, quiet)
        for c in cmds:
            why += command(c, ctx)
            head = os.path.basename(c.words[0]) if c.words else ""
            if head in ("curl", "wget", "git", "gh", "tar", "unzip", "gunzip") or INTERPRETERS.match(head) or head == "cd" and len(c.words) > 1 and c.words[1].dyn:
                ctx.fetched = True      # files may appear that are not there yet
            for op, target in c.redirs:
                if "/dev/tcp/" in target or "/dev/udp/" in target:
                    why.append("raw connection")
                if ">" in op:
                    ctx.touched.add(os.path.realpath(ctx.path(target)))
                    if protected(ctx.path(target)):
                        why.append("touches the brake itself")
    finally:
        ctx.depth, ctx.src = ctx.depth - 1, outer
    return why


def command(c, ctx):
    w = list(c.words)
    while w and re.match(r"[A-Za-z_]\w*\+?=", w[0]):
        if w[0].startswith("IFS=") and len(w) == 1:
            return ["changes how words are split, so the rest cannot be read"]
        w.pop(0)
    if not w:
        return []
    head = w[0]
    if head.dyn or (re.search(r"[*?{]", head) and head not in ("[", "[[", "{")):
        if head.dyn and "/" in head and not head.sub:
            tail = os.path.basename(head)
            if tail and "$" not in tail and not known(tail) and "." not in tail:
                return []
        return ["the command itself is hidden: " + str(head)[:60]]
    name = os.path.basename(head)
    name = ALIASES.get(name, name)
    a = w[1:]
    rest = " ".join(a)
    why = []

    # the brake protects its own files
    if name not in READERS or c.redirs or "-delete" in a or any(x.startswith("-exec") for x in a):
        for x in a:
            if "=" in x and not os.path.exists(ctx.path(x)):
                x = x.split("=", 1)[1]
            if x and not x.startswith("-") and protected(ctx.path(x)):
                why.append("touches the brake itself")
                break
    if name == "cd" and a:
        ctx.cwd = ctx.path(a[0]) if not a[0].dyn else ctx.cwd
        return why
    if name in ("cp", "mv", "tee", "ln", "install", "rsync", "sed", "dd", "patch", "touch", "curl", "wget", "unzip", "tar", "perl", "base64"):
        for x in a:
            if not x.startswith("-"):
                ctx.touched.add(os.path.realpath(ctx.path(x[3:] if x.startswith("of=") else x)))
    if len(a) <= 2 and a and a[-1] in ("--help", "--version", "-h", "help") and name not in SHELLS and not INTERPRETERS.match(name) and name not in WRAPPERS:
        return why

    if name not in READERS and name not in WRAPPERS and name != "git":
        why += database(name, c, a, ctx)
        if name in MIGRATORS and name not in ("flask", "rails", "artisan"):
            return why
    if DRY.search(rest) and name in ("rsync",) or name == "rsync" and re.search(r"(^|\s)-\w*n", rest):
        return why
    if LOCAL_FLAG.search(rest) and name not in ("ngrok", "cloudflared", "lt", "localtunnel") and (name in OUT or name in READ_ONLY or name in ("npm", "pnpm", "yarn")):
        return why
    if name == "eval":
        return why + (["eval of hidden text"] if any(x.dyn for x in a) else shell(rest, ctx))
    if name in ("source", "."):
        return why + (scan_file(ctx.path(a[0]), ctx, "sh") if a and not a[0].dyn else [])
    if name in SHELLS:
        return why + run_shell(c, a, ctx)
    if INTERPRETERS.match(name) and not (name == "bun" and a and (a[0] in ("publish", "add", "install", "test", "x", "i") or a[0] == "run" and not (len(a) > 1 and re.search(r"\.\w{2,3}$", a[1])))) and \
            not (name == "deno" and a and a[0] in ("publish", "deploy", "task")) and not (name == "go" and (not a or a[0] != "run")):
        return why + run_code(name, c, a, ctx)
    if name in ("awk", "gawk", "mawk"):
        return why + (["awk runs a command"] if re.search(r"system\s*\(|\|\s*getline|\|&?\s*\"|/inet/", rest) else [])
    if name in TASK_FILES and not (name in ("deno", "poetry", "uv", "hatch", "pdm", "composer", "mise") and a[:1] and a[0] in ("publish", "build", "install")):
        if name == "fab" and not re.search(r"(^|\s)(-l|--list)\b", rest):
            to = re.search(r"(?:^|\s)(?:-H|--hosts)[= ]?(\S+)", rest)
            if to and not all(is_local(h.split("@")[-1]) for h in to.group(1).split(",")):
                return why + ["runs on another computer"]
        found = tasks(name, a, ctx)
        if not found and name in WRAPPERS:
            found = None
        elif found is None and not re.search(r"(^|\s)(-l|--list\S*|-T|--tasks|--help)\b", rest):
            found = launches(name, c, a, ctx) or None
        if found is not None:
            return why + found
    if name in ("mix", "rails", "rake", "artisan", "sbt", "bazel", "make", "just", "task", "gradle") and loud(a, ctx):
        return why + ["%s %s: sounds like it goes out" % (name, loud(a, ctx))]
    if name == "git":
        return why + git(a, ctx)
    if name in ("curl",):
        return why + curl(a)
    if name == "wget":
        bad = re.search(r"--(post|method|body)\S*", rest) or any(sends(x) and not is_local(x) for x in a) or leaks(a)
        return why + (["HTTP write"] if bad and not all_local(a) else [])
    if name in ("http", "https", "xh", "xhs"):
        write = any(re.fullmatch(METHODS, x) for x in a) or any(re.match(r"(?!-)[\w\[\]-]+(:=|=@|=(?!=)|@)", x) for x in a) or "--raw" in rest or leaks(a) or c.source
        return why + (["HTTP write"] if write and not all_local(a) else [])
    if name in ("npm", "pnpm", "yarn", "bun"):
        return why + node_pm(name, a, ctx)
    if name == "rsync":
        remote = any(re.match(r"(rsync://|[^/\s]+:)", x) for x in a if not x.startswith("-"))
        down = a and not re.match(r"(rsync://|[^/\s]+:)", a[-1]) and not a[-1].dyn
        return why + (["copies to another computer"] if remote and not down else [])
    if name == "gh" and a and a[0] == "api":
        write = re.search(r"(^|\s)(-X|--method)[ =]?(?!GET\b)\w+|(^|\s)(-f|-F|--field|--raw-field|--input)\b", rest)
        if "graphql" in a and "mutation" not in rest and not any(x.dyn or "@" in x for x in a) and "--input" not in rest:
            write = None
        elif re.search(r"(-X|--method)[ =]?GET\b", rest):
            write = None
        return why + (["writes to GitHub"] if write else [])
    if name == "scp" and len(a) > 1 and ":" not in a[-1] and not a[-1].dyn:
        return why
    if name in ("nc", "ncat", "netcat", "telnet", "grpcurl", "websocat", "wscat", "swaks") and (all_local([x for x in a if not x.startswith("-") and not x.isdigit()]) or re.search(r"(^|\s)-\w*[lz]", rest)):
        return why
    if name in ("docker", "podman", "nerdctl"):
        why += containers(c, a, ctx)
    if name in ("export", "local", "declare", "readonly", "typeset", "echo", "printf", "for", "case", "function", "select"):
        return why

    if name in OUT and OUT[name] is not None:
        dry = bool(DRY.search(rest)) or bool(re.search(r"\bpush\b.*\s(oci://)?(localhost|127\.0\.0\.1)[:/]\S*$", rest)) or (name == "act" and ("-n" in a or "-l" in a)) or bool(re.search(r"publish\w*local", rest, re.I))
        if not dry and re.search(OUT[name], rest):
            return why + ["%s: publishes, sends or deploys" % name]
        if a and a[0].dyn and OUT[name]:
            return why + ["%s: the action is hidden" % name]
    if name in ("aws", "gsutil", "gcloud") and re.search(r"\b(cp|sync|rsync)\b", rest):
        pos = strip_flags(a)
        pos = pos[next((k for k, x in enumerate(pos) if x in ("cp", "sync", "rsync")), len(pos)) + 1:]
        if len(pos) > 1 and re.match(r"(s3|gs)://", pos[0]) and not pos[1].dyn and "://" not in pos[1]:
            return why
    if name in MONOREPO:
        for x in [x for x in a if not x.startswith("-") and x not in ("run", "exec")][:6]:
            why += node_pm("npm", [word("-ws"), word("run"), x], ctx)
    if name == "open":
        return why + [r for x in a if re.search(r"\.(command|tool|sh)$", x) for r in scan_file(ctx.path(x), ctx, "sh")]
    if name in READ_ONLY:
        sub = " ".join(strip_flags(a))
        if a and not (re.search(READ_ONLY[name], sub) and not any(x.dyn for x in a[:2])) and a[0] not in ("--version", "--help", "-v", "-h") and not DRY.search(rest):
            return why + ["%s: publishes, sends or deploys" % name]
        if not a and name == "vercel":
            return why + ["vercel: deploys"]
        return why
    if name in SOURCE_OF and re.search(r"(^|[\s:])(run|exec:java|runMain|bootRun)\b", rest):
        why += project_program(name, a, ctx) if not any(CODE_FILE.search(x) or re.search(r"\.[A-Z]\w+$", x) for x in a) else []
    if name in WRAPPERS:
        return why + wrapped(name, c, a, ctx)
    if name == "pytest" or name == "py.test":
        for f in ["conftest.py"] + [x.split("::")[0] for x in a if ".py" in x]:
            data = ctx.read(ctx.path(f)) or b""
            if data and not re.search(rb"mock|responses|respx|monkeypatch|vcr|TestClient", data):
                why += scan_file(ctx.path(f), ctx, "code")
        return why
    if name not in READERS and name not in QUIET:
        why += launches(name, c, a, ctx)
    if name == "dotnet" and a[:1] == ["publish"]:       # builds into a folder
        return why
    if name not in READERS and name not in QUIET and name != "open" and any(sends(x) and "://" in x and not is_local(x) for x in a):
        return why + ["%s: calls a URL that sends" % name]
    pos = [x for x in a if not x.startswith("-")]
    if not known(name) and name not in QUIET and name not in ("conda", "mamba", "rustup", "asdf") and any(re.fullmatch(r"create|update|delete|edit|trigger|comment|assign|reply|invite|merge|approve|cancel|refund", x) for x in pos[1:3]):
        return why + ["%s %s: seems to change something in a service" % (name, " ".join(pos[:3]))]
    if "/" not in head and name not in READERS and name not in QUIET and name not in OUT and name not in READ_ONLY and name not in WRAPPERS and not DRY.search(rest):
        verb = loud(a, ctx)
        if verb or LOUD.search(name):
            return why + ["%s %s: sounds like it goes out" % (name, verb or "")]
    # a script run by its path
    if "/" in head:
        p = ctx.path(head)
        if re.search(r"/node_modules/|^/usr/|^/bin/|^/sbin/|^/opt/|/\.venv/|/venv/|^/Applications/", p) and p not in ctx.touched:
            return why
        found = scan_file(p, ctx, None, a) + (launches(name, c, a, ctx) if name in LAUNCHERS else [])
        return why + ([r for r in found if "hidden" not in r and "cannot" not in r] if name in LAUNCHERS else found)
    return why


def loud(a, ctx):
    """An argument that names an action (nuget push, hex.publish, send_digest) and is not a file."""
    for x in [x for x in a if not x.startswith(("-", ".", "/", "~", "{", "[")) and " " not in x and "=" not in x and "://" not in x][:4]:
        if LOUD.search(x) and not re.search(r"\.\w{1,5}$", x.replace("hex.publish", "publish")) and not os.path.exists(ctx.path(x)) and not re.search(r"local", x, re.I):
            return x
    return ""


def strip_flags(a):
    out, skip = [], False
    for x in a:
        if skip:
            skip = False
        elif x in ("-R", "--repo", "--profile", "--region", "--project", "--scope", "--token", "-t", "-S", "--cwd", "--config", "-c", "-A", "--output", "--hostname"):
            skip = True
        elif not x.startswith("-"):
            out.append(x)
    return out


def all_local(a):
    hosts = [x for x in a if not x.startswith("-") and (re.match(r"\w+://", x) or re.match(r":?\d*/|:\d+|[\w.-]+(:\d+)?(/|$)", x) and ("." in x or "localhost" in x or x.startswith(":")))]
    hosts = [x for x in hosts if not re.match(r":(\d+|/)", x)] or ([] if not hosts else [word("localhost")])
    return bool(hosts) and all(is_local(x) for x in hosts) and not any(x.dyn and not is_local(x) for x in hosts)


def leaks(a):
    """A URL whose query is filled in by running something: data leaving in a GET."""
    return any(x.sub and re.search(r"https?://", x) and "?" in x for x in a)


CURL_SHORT = re.compile(r"-[^-AbCcDdeEFhHKmoPQrTtuUwxXyYz]*([AbCcDdeEFhHKmoPQrTtuUwxXyYz])(.*)", re.S)
CURL_LONG = re.compile(r"--((?:data|json|form|upload|mail|quote|telnet|config|proxy|preproxy|resolve|connect-to|socks|unix-socket|url|output|header|user|max-|connect-timeout|retry|write-out|cookie|cacert|cert|key|referer|range|limit-rate|interface|oauth2|variable|dump-header|req)[\w-]*)(?:=(.*))?$", re.S)


def curl(a):
    urls, write, opaque, i = [], False, False, 0
    get = any(x == "--get" or re.fullmatch(r"-[sSfLkgG]*G[sSfLkg]*", x) for x in a) and not any(x.sub for x in a)
    while i < len(a):
        x, m = a[i], CURL_SHORT.match(a[i]) or CURL_LONG.match(a[i])
        i += 1
        if not m:
            urls += [] if x.startswith("-") else [x]
            continue
        opt, val = m.group(1), m.group(2)
        if not val:
            val = a[i] if i < len(a) else ""
            i += 1
        if opt == "url":
            urls.append(word(val))
        elif opt in ("X", "request"):
            write = write or val.upper() not in ("GET", "HEAD", "OPTIONS")
        elif re.match(r"[dFTQt]$|data|json|form|upload|mail|quote|telnet", opt):
            write = True
            get = get and not re.match(r"[FT]$|form|upload", opt)
        opaque = opaque or bool(re.match(r"[Kx]$|config|proxy|preproxy|resolve|connect-to|socks|unix-socket", opt))
    if opaque:
        return ["curl with a hidden or redirected destination"]
    if write and not get and not (urls and all(is_local(u) for u in urls)):
        return ["HTTP write"]
    if any(sends(u) and not is_local(u) for u in urls):
        return ["calls a URL that sends"]
    return ["sends local data inside a URL"] if leaks(urls) else []


def git(a, ctx, hops=0):
    i, cfg, cwd = 0, {}, ctx.cwd
    while i < len(a) and a[i].startswith("-"):
        if a[i] == "-c" and i + 1 < len(a):
            k, _, v = a[i + 1].partition("=")
            cfg[k.lower()] = v
        cwd = ctx.path(a[i + 1]) if a[i] == "-C" and i + 1 < len(a) else cwd
        i += 2 if a[i] in ("-c", "-C", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env") else 1
    if i >= len(a):
        return []
    sub, rest = a[i], a[i + 1:]
    if sub.dyn:
        return ["git: the action is hidden"]
    if sub == "push":
        to = [x for x in rest if not x.startswith("-")][:1]
        local = to and (re.match(r"file://|\.{0,2}/", to[0]) or is_local(to[0]) and "://" in to[0])
        return [] if local or ("--dry-run" in rest or "-n" in rest) and "--no-dry-run" not in rest else ["git push"]
    if any(re.search(r"sshcommand|pager|editor|hookspath|fsmonitor|helper|proxy|\.insteadof", k) for k in cfg) and any(cfg.values()):
        return shell("\n".join(cfg.values()), ctx, quiet=True) + ([] if all(re.search("pager|editor", k) for k in cfg) else ["changes how git connects or runs"])
    if sub == "submodule" and "foreach" in rest:
        return shell(" ".join(rest[rest.index("foreach") + 1:]), ctx)
    if sub == "lfs" and "push" in rest:
        return ["git push"]
    if sub in GIT_SAFE or DRY.search(" ".join(rest)):
        return []
    alias = cfg.get("alias." + sub.lower())
    if alias is None:
        try:
            alias = subprocess.run(["git", "-C", cwd, "config", "--get", "alias." + sub], capture_output=True, text=True, timeout=5).stdout.strip()
        except Exception:
            alias = ""
    if alias and hops < 4:
        if alias.startswith("!"):
            return shell(alias[1:], ctx)
        return git([word(x) for x in shlex.split(alias)] + rest, ctx, hops + 1)
    return ["git %s: not a command I know" % sub]


def run_shell(c, a, ctx):
    i = 0
    while i < len(a) and a[i].startswith(("-", "+")):
        if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", a[i]):
            if i + 1 >= len(a):
                return []
            t = a[i + 1]
            return ["runs hidden shell text"] if t.sub or re.fullmatch(r"\$\{?\w+\}?", t) else shell(t, ctx)
        if a[i] == "-n":
            return []
        i += 2 if a[i] in ("-o", "+o", "--rcfile", "--init-file") else 1
    if i < len(a) and re.search(r"[*?\[]", a[i]) and not a[i].dyn:
        return [r for f in sorted(glob.glob(ctx.path(a[i])))[:50] for r in scan_file(f, ctx, "sh")]
    if i < len(a):
        return ["runs a hidden script"] if a[i].dyn and a[i].sub else ([] if a[i].dyn and not a[i].strip("$") else scan_file(ctx.path(a[i]), ctx, "sh", a[i + 1:]))
    return from_stdin(c, ctx, lambda t: shell(t, ctx))


def from_stdin(c, ctx, check):
    if c.stdin is not None:
        return ["runs hidden text"] if c.stdin.dyn else check(str(c.stdin))
    for op, target in c.redirs:
        if op == "<":
            data = ctx.read(ctx.path(target))
            return check(data.decode("utf-8", "replace")) if data is not None and os.path.realpath(ctx.path(target)) not in ctx.touched else ["runs a script that cannot be read"]
    if c.source is not None:
        s = c.source
        if s.words and s.words[0] in ("echo", "printf") and not any(x.dyn for x in s.words) and not s.source:
            t = " ".join(x for x in s.words[1:] if x not in ("-e", "-n", "-en"))
            return check(t.replace("\\n", "\n"))
        return ["runs whatever another command prints"]
    return []


def run_code(name, c, a, ctx):
    if name == "go":
        a = a[1:]
    if name in ("deno", "bun") and a and a[0] in ("run", "test", "check", "fmt", "lint", "bench", "compile"):
        a = a[1:]
    if name == "swift" and a and a[0] in ("build", "test", "package", "run"):
        return project_program(name, a, ctx) if a[0] == "run" else []
    if name == "node" and a[:1] in (["--check"], ["--test"]) or name == "ruby" and a[:1] == ["-c"] or name == "php" and a[:1] == ["-l"]:
        return []
    i, why = 0, []
    while i < len(a):
        x = a[i]
        if x in CODE_FLAGS and not (x == "-c" and name in ("node", "ruby", "perl", "php")) and not (x in ("-p", "-E", "-r") and name.startswith("py")) and not (x == "-r" and name in ("node", "tsx", "ts-node", "nodejs") or x == "-p" and name in ("tsx", "ts-node")):
            t = a[i + 1] if i + 1 < len(a) else word("")
            if t.sub or re.fullmatch(r"\$\{?\w+\}?", t):
                why.append("runs hidden code")
            why += scan_code(t, ctx, ctx.cwd)
            if name != "osascript":
                return why
            i += 2
            continue
        m = re.match(r"-(?!r)[a-zA-Z]*?[ce](.+)", x)
        if m and not x.startswith("--") and name.startswith(("py", "perl", "ruby")) and re.search(r"\W", m.group(1)):
            return why + scan_code(m.group(1), ctx, ctx.cwd)
        if x == "-m" and name.startswith("py"):
            mod = a[i + 1] if i + 1 < len(a) else word("")
            local = [p for p in module_files(mod, ctx) if p.endswith(".py")]
            for p in local:
                why += scan_file(p, ctx, "code")
            sub = Cmd()
            sub.words = [mod] + a[i + 2:]
            return why + (command(sub, ctx) if known(mod) or not local else [])
        if x == "-":
            break
        if x.startswith("-"):
            i += 2 if x in ("-r", "-W", "-X", "--require", "--import", "--loader", "--env-file", "-I", "--config", "-l", "-L", "--project") and name not in ("perl",) and not (x == "-I" and name.startswith("py")) else 1
            continue
        if x.dyn:
            return why + (["runs a hidden script"] if x.sub else ["runs a script whose name is only known later"])
        if re.search(r"[*?\[]", x) and not os.path.exists(ctx.path(x)):
            return why + [r for f in sorted(glob.glob(ctx.path(x)))[:50] for r in scan_file(f, ctx, "code")]
        if os.path.isdir(ctx.path(x)):
            return why + scan_tree(ctx.path(x), ("*.go",) if name == "go" else ("__main__.py", "index.js", "index.ts"), ctx)
        verb, script = loud(a[i + 1:i + 2], ctx), os.path.basename(x)
        if script in ("artisan", "console", "wp"):
            why += launches(script, c, a[i + 1:], ctx)
        why += [r for y in a[i + 1:i + 2] for p in declared(y, ctx) if p != ctx.path(x) for r in scan_file(p, ctx)]
        return why + scan_file(ctx.path(x), ctx, "code", a[i + 1:]) + (["%s: sounds like it goes out" % verb] if verb and not DRY.search(" ".join(a)) else [])
    return why + from_stdin(c, ctx, lambda t: scan_code(t, ctx, ctx.cwd))


def scan_tree(root, patterns, ctx):
    """A program that is run by its folder: go run ., cargo run, dotnet run."""
    files = [f for p in patterns for f in sorted(glob.glob(os.path.join(root, p), recursive=True))]
    return [r for f in files[:60] for r in scan_file(f, ctx, "code")]


def node_pm(name, a, ctx):
    rest, cwd, i, space = [], ctx.cwd, 0, []
    while i < len(a):
        flag, eq, val = a[i].partition("=")
        val = val if eq else "".join(a[i + 1:i + 2])
        i += 1
        if flag in ("-r", "--recursive", "--workspaces", "-ws"):
            space.append("*")
        elif flag in ("--prefix", "-C", "--cwd", "--dir", "-w", "--workspace", "--filter", "-F"):
            if flag in ("--prefix", "-C", "--cwd", "--dir"):
                cwd = ctx.path(val)
            else:
                space.append(val)
            i += not eq
        else:
            rest.append(a[i - 1])
    if name == "yarn" and rest[:1] in (["workspace"], ["workspaces"]):
        one = rest[0] == "workspace"
        space.append(str(rest[1]) if one and len(rest) > 1 else "*")
        rest = [x for x in rest[1 + one:] if x != "foreach" and not x.startswith("-")]
    pos = [x for x in rest if not x.startswith("-")]
    if not pos:
        return []
    if pos[0].dyn:
        return [name + ": the action is hidden"]
    if space and not ctx.env.get("\0space"):
        why, old = [], ctx.cwd
        ctx.env["\0space"] = word("1")
        for d in workspaces(cwd, space):
            ctx.cwd = d
            why += node_pm(name, rest, ctx)
        ctx.cwd = old
        del ctx.env["\0space"]
        if why:
            return list(dict.fromkeys(why))
    if pos[0] == "npm" and name == "yarn":
        pos = pos[1:] or pos
    if pos[0] in ("publish", "unpublish", "deprecate", "owner", "access", "dist-tag", "team", "hook", "stage", "star", "pub", "unpub", "pu", "pub"):
        if pos[0] in ("owner", "access", "dist-tag", "team") and len(pos) > 1 and pos[1] in ("ls", "list"):
            return []
        t = " ".join(rest)
        return [] if "--dry-run" in rest and not re.search(r"no-dry-run|--dry-run[= ]false", t) else [name + " publish"]
    if pos[0] in ("exec", "x", "dlx"):
        k = rest.index(pos[0])
        return wrapped("npx", Cmd(), rest[k + 1:], ctx)
    if pos[0] in ("version", "install", "i", "ci", "add"):
        return []
    script = pos[1] if pos[0] in ("run", "run-script", "rum") and len(pos) > 1 else pos[0]
    d = cwd
    while not os.path.isfile(os.path.join(d, "package.json")) and os.path.dirname(d) != d:
        d = os.path.dirname(d)
    pj = os.path.join(d, "package.json")
    data = ctx.read(pj)
    if data is None:
        return ["%s %s: sounds like it goes out" % (name, script)] if loud([script], ctx) else []
    if os.path.realpath(pj) in ctx.touched:
        return ["runs a script written in this same command"]
    try:
        scripts = json.loads(data).get("scripts", {})
    except (ValueError, AttributeError):
        return ["package.json cannot be read"]
    key = ("npm", script, d)
    if key in ctx.seen:
        return []
    ctx.seen.add(key)
    why, old = [], ctx.cwd
    ctx.cwd = d
    extra = rest[rest.index("--") + 1:] if "--" in rest else (pos[2:] if name != "npm" else [])
    for s in ("pre" + script, script, "post" + script):
        if isinstance(scripts.get(s), str):
            text = scripts[s] + ("".join(" " + shlex.quote(x) for x in extra) if s == script else "")
            why += ["%s script “%s”: %s" % (name, s, r) for r in shell(text, ctx)]
    if script not in scripts and name in ("yarn", "pnpm", "bun") and known(ALIASES.get(script, script)):
        sub = Cmd()
        sub.words = pos
        why += command(sub, ctx)
    ctx.cwd = old
    return why


def workspaces(root, wanted):
    """Folders with a package.json whose name or path matches --workspace / --filter."""
    keys, out = [re.sub(r"[.{}^*]+", "", w).strip("/") for w in wanted if not w.startswith("!")], []
    for p in glob.glob(os.path.join(root, "*", "package.json")) + glob.glob(os.path.join(root, "*", "*", "package.json")):
        if "node_modules" not in p:
            with open(p, errors="replace") as f:
                title = re.search(r'"name"\s*:\s*"([^"]*)|$', f.read()).group(1) or ""
            if any(k in title or k in os.path.relpath(p, root) for k in keys):
                out.append(os.path.dirname(p))
    return out


def remote_db(text, ctx, code=False):
    """True: another computer. False: this one. None: cannot tell."""
    env = " ".join("%s=%s" % (k, v) for k, v in ctx.env.items() if re.search(r"DATABASE|DB|PG|SQL|MONGO|REDIS|HOST", k))
    outside = lambda t: [("." in h or h == "$") and not is_local(h) and not re.search(r"\.(local|test|sqlite3?|db|ya?ml|json|env|ini|js|py)$|^[\d.]*$(?<!\d\.\d)", h) for h in DB_URL.findall(t) + DB_HOST.findall(t)]
    seen = outside(text + " " + env)
    if any(seen) or text.startswith("snowsql"):
        return True
    if PROD.search(text if code else text + " " + ctx.src):
        return True
    if seen:
        return False
    for f in re.findall(r"[\w./-]*\.env[\w.]*", ctx.src) + [".env", ".env.local"]:
        data = ctx.read(ctx.path(f))
        found = outside(data.decode("utf-8", "replace")) if data and (not code or re.search(r"env", text, re.I)) else []
        if found:
            return any(found)
    return None


def database(name, c, a, ctx):
    """Database clients and migration tools: a write to a server that is not this computer."""
    line = " ".join([name] + a)
    if name in DB_CLIENTS:
        write = bool((REDIS_WRITE if name in ("redis-cli", "valkey-cli") else DB_WRITE).search(line))
        files = re.findall(r"(?:\s(?:-f|-i|--file|--input-file|--queries-file)[= ]?|\\i |source )([^\s;]+)", line) + [x for x in a if re.search(r"\.(js|sql)$", x)]
        for f in [] if write else files:
            data = ctx.read(ctx.path(f))
            write = write or data is None or bool(DB_WRITE.search(data.decode("utf-8", "replace")))
        write = write or bool(from_stdin(c, ctx, lambda t: ["write"] if DB_WRITE.search(t) or name == "redis-cli" and REDIS_WRITE.search(t) else []))
    else:
        write = name in DB_LOAD or MIGRATES.search(line)
    if not write:
        return []
    where = remote_db(line, ctx)
    if where is None and (name in DB_CLIENTS or name in DB_LOAD) and re.search(r"\$\{?\w*(URL|URI|HOST|DSN|DB|DATABASE|CONN)", line):
        return ["writes to a database, and cannot tell which"]
    return ["writes to a remote database"] if where else []


HEADER = r"(?:(?:async|export|default|pub|public|private)\s+)*(?:task|multitask|def|func|function|fun|const|let|var|lane|private_lane|sub)\b|(?:gulp|grunt|jake|tasks|exports|module\.exports)\.\w*|\[|-|[@_]"


def blocks(text, name):
    """The part of a task file that defines this name: its line and everything indented under it."""
    out, lines = [], text.split("\n")
    head = re.compile(r"(\s*)(?:(?:%s)[\s(:\"']*(?:\(\w+\)\s*|[\w.-]+[.:])?[\"']?(?<![\w-])|[\"']?)%s(?![\w-])[\"']?(?:[^\n=]*:(?!=)|\s*=(?!=)|(?<=[\w\"'])\s*[\](,]|[^\n:=]*(?:\bdo\b|=>|\{)|\s*$)" % (HEADER, re.escape(name)), re.I)
    for i, line in enumerate(lines):
        m = head.match(line) or re.match(r"(\s*)@.*[\"']%s[\"']" % re.escape(name), line)
        if m:
            j, deep = i + 1, len(m.group(1))
            table = line.startswith("[")
            while line.lstrip().startswith("@") and j < len(lines) and re.match(r"\s*(@|(async )?def )", lines[j]):
                j += 1
            while j < len(lines) and (not lines[j].strip() or (not lines[j].startswith("[") if table else len(lines[j]) - len(lines[j].lstrip()) > deep)):
                j += 1
            out.append("\n".join(lines[i:j]))
    return out


def tasks(name, a, ctx):
    """make, rake, gulp, composer…: reads only the task that was asked for and the ones it names. None: not found."""
    cwd, wanted, i, files = ctx.cwd, [], 0, TASK_FILES[name].split()
    if name not in ("rake", "rails", "gradle", "mix") and (DRY.search(" ".join(a)) or "-n" in a):
        return []
    while i < len(a):
        if a[i] in ("-C", "--directory", "-d") and i + 1 < len(a):
            cwd = ctx.path(a[i + 1])
            i += 1
        elif a[i] in ("-f", "--file", "--makefile", "--rakefile", "-c", "-t", "-s", "-e") and i + 1 < len(a):
            files = [a[i + 1]] if a[i] in ("-f", "--file", "--makefile", "--rakefile") else files
            wanted += [str(a[i + 1])] if a[i] in ("-t", "-s", "-e") else []
            i += 1
        elif not a[i].startswith("-") and "=" not in a[i] and a[i] not in ("run", "run-script", "task", "exec", "start"):
            wanted.append(str(a[i]))
        i += 1
    paths = [p for f in files for p in sorted(glob.glob(os.path.join(cwd, f), recursive=True)) if os.path.isfile(p)]
    if any(os.path.realpath(p) in ctx.touched for p in paths):
        return ["runs a script written in this same command"]
    text = "\n".join((ctx.read(p) or b"").decode("utf-8", "replace") for p in dict.fromkeys(paths)).replace("\\\n", " ")
    if not text:
        return None
    if name in ("make", "just"):
        for k, v in re.findall(r"(?m)^(?:export\s+)?(\w+)\s*[:?]?=\s*(.*)", text):
            ctx.env.setdefault(k, word(v.strip("\"' ")))
    if not wanted and name == "nox" and not re.search(r"(^|\s)(-l|--list)", " ".join(a)):
        wanted = re.findall(r"[\"']([\w-]+)[\"']", "".join(re.findall(r"options\.sessions\s*=\s*(.*)", text))) or re.findall(r"(?m)^def (\w+)", text)
    if not wanted:
        first = re.findall(r"(?m)^([A-Za-z][\w-]*)(?:\s[^:=\n]*)?:(?!=)", text) if name in ("make", "just") else []
        first = re.findall(r"(?m)^\.DEFAULT_GOAL\s*:?=\s*(\S+)", text) + first
        wanted = first[:1] or ["default"] + (re.findall(r"(?m)^([\w-]+):", text) if "Procfile*" in files else [])
    code = bool(paths) and bool(re.search(r"\.(py|js|ts|mjs|cjs|go|gradle|kts|rake|rb|thor|exs)$|(Rake|Grunt|Jake|Thor|Fast|gulp)file", paths[0]))
    if name in ("dvc", "snakemake", "pre-commit", "tox"):
        asked = [t for t in wanted if t not in ("repro", "default", "p", "run-parallel")]
        parts = re.split(r"(?m)^(?=\s*-\s+id:|\[|rule\s|  \w[\w-]*:\s*$)", text)
        parts = [x for x in parts if not asked or any(re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(t), x.split("\n")[0]) for t in asked)]
        if name != "tox" or not asked:
            return ["%s: %s" % (name, r) for x in parts for r in shell(recipe(x, ctx), ctx, quiet=True)] if not re.search(r"install|clean|autoupdate|status|push$", " ".join(wanted)) else None
    if name == "doit":
        wanted = ["task_" + t for t in wanted] or re.findall(r"(?m)^def (task_\w+)", text)
    todo, done, why, hit = [re.split(r"[:.+/]", t)[-1] if name != "make" else t for t in wanted], set(), [], False
    while todo:
        t = todo.pop()
        if t in done or not t:
            continue
        done.add(t)
        for block in blocks(text, t):
            hit = True
            named = block if code else "\n".join(x for k, x in enumerate(block.split("\n")) if k == 0 or re.search(r"\b(deps|depends\w*|task|needs)\b|[\"']@\w|^\s*-\s+[\w:-]+$", x))
            todo += [w.split(":")[-1] for w in dict.fromkeys(re.findall(r"[\w-]{2,}(?::[\w-]+)*", named)) if not re.fullmatch(HEADER + "|sh|do|end|if|return|import|from|await|run", w)][:80]
            if name == "fab" and re.search(r"\bConnection\(|\bhosts\s*=|\.put\(", block + "".join(re.findall(r"env\.hosts\s*=", text)).replace("env.", "")):
                why.append("runs on another computer")
            if code:
                found = scan_code(block, ctx, cwd)
            else:
                found = shell(recipe(block, ctx), ctx)
            why += ["%s %s: %s" % (name, t, r) for r in found]
    return list(dict.fromkeys(why)) if hit else None


def recipe(block, ctx):
    """Makefile, YAML, TOML or JSON task: only its commands, as shell text."""
    out = []
    for k, line in enumerate(block.split("\n")):
        if re.match(r"\s*[\"']?(desc|description|summary|help|doc|#)\b", line):
            continue
        line = re.sub(r"^[\s@+-]*(?:[\"']?[\w. /%-]+[\"']?\s*(?::=?|=)(?=\s|$|[\"'\[{;])\s*;?)?\s*", "", line) if k == 0 or not re.match(r"\s*\w+=", line) else line
        line = re.sub(r"^(?:[|>][+-]?|\w+:)\s*(?=\S|$)", "", line)
        if line[:1] in "\"'[{" and line:
            out += [re.sub(r"\\(.)", r"\1", x) for x in literals(line)]
        else:
            out.append(line)
    text = re.sub(r"\$[({](\w+)[)}]|\{\{\s*(\w+)\s*\}\}", lambda m: str(ctx.env.get(m.group(1) or m.group(2), "make")), "\n".join(out))
    return text.replace("$$", "$")


RUN_FLAGS = re.compile(r"-[ditPTq]+$|--(rm|init|privileged|read-only|no-deps|service-ports|build|detach|interactive|tty|quiet\S*|no-build|force-recreate|wait|watch|remove-orphans|use-aliases|no-start|abort-on\S*|no-recreate|renew\S*|always\S*|no-log\S*|attach-dep\S*|menu)$|-V$|--\S+=")


def positional(a):
    """Skips a container command's own flags."""
    i = 0
    while i < len(a) and a[i].startswith("-"):
        i += 1 if RUN_FLAGS.match(a[i]) else 2
    return a[i:]


def containers(c, a, ctx):
    """docker run/exec and docker compose: the command inside also goes out."""
    line, files = " ".join(a), []
    if re.search(r"(^|\s)(-H|--host|--context|-c)[= ](ssh|tcp|\S*(prod|staging|remote))|^context\s+use", line) or re.match(r"ssh:|tcp:", ctx.env.get("DOCKER_HOST", "")):
        return [] if re.search(r"\b(ps|logs|images|inspect|ls|stats|version|info)\b", line) else ["changes containers on another computer"]
    compose = a[:1] == ["compose"] or c.words[0].endswith("compose")
    a = a[1:] if a[:1] == ["compose"] else a
    while compose and a and a[0].startswith("-"):
        files += [a[1]] if a[0] in ("-f", "--file") and len(a) > 1 else []
        a = a[1:] if "=" in a[0] else a[2:]
    a = a[1:] if a[:1] == ["container"] else a
    if not a or a[0] not in ("run", "exec", "up", "start", "create", "restart", "watch"):
        return []
    verb, a = a[0], positional(a[1:])
    why = []
    if verb in ("run", "exec") and a:
        inner = Cmd(c.source)
        inner.stdin, inner.redirs = c.stdin, c.redirs
        image = word(re.sub(r"[:@].*", "", os.path.basename(a[0])))
        inner.words = [image] + a[1:] if verb == "run" and not compose and known(image) and not (len(a) > 1 and known(a[1])) else a[1:]
        why = command(inner, ctx) if inner.words else []
    if compose and verb != "exec" and not (verb == "run" and len(a) > 1):
        paths = [ctx.path(f) for f in files] or [p for p in glob.glob(ctx.path("*compose*.y*ml")) if re.match(r"(docker-)?compose(\.override)?\.ya?ml$", os.path.basename(p))]
        text = "\n".join((ctx.read(p) or b"").decode("utf-8", "replace") for p in paths)
        if any(os.path.realpath(p) in ctx.touched for p in paths):
            return ["runs a script written in this same command"]
        first = re.search(r"(?m)^services:.*\n(?:\s*(?:#.*)?\n)*( +)", text)
        names = re.findall(r"(?m)^%s([\w.-]+):" % first.group(1), text) if first else []
        todo, done = [str(x) for x in (a[:1] if verb == "run" else a)] or list(names), set()
        while todo:
            t = todo.pop()
            if t in done or t not in names:
                continue
            done.add(t)
            for block in blocks(text, t):
                deps = "\n".join(blocks(block, "depends_on"))
                todo += [n for n in names if re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(n), deps)]
                run = " ".join(compose_value(b) for key in ("entrypoint", "command") for b in blocks(block, key)[:1])
                for host, inside in re.findall(r"(\.[\w./-]*):(/[\w./-]+)", block):
                    run = run.replace(inside.rstrip("/") + "/", host.rstrip("/") + "/")
                why += ["compose service %s: %s" % (t, r) for r in shell(run.replace("$$", "$"), ctx)]
    return [r for r in why if "cannot be read" not in r]


def compose_value(block):
    first, _, more = block.partition("\n")
    first = first.partition(":")[2].strip()
    if first.startswith("["):
        return " ".join(shlex.quote(x) for x in literals(first + more) or re.findall(r"[^\[\],\s]+", first + more))
    items = re.findall(r"(?m)^\s*-\s+(.+)$", more)
    if items and not first:
        return " ".join(shlex.quote(x.strip().strip("\"'")) for x in items)
    text = more if first[:1] in ("|", ">") else first
    return re.sub(r"\s*\n\s*", " " if first[:1] == ">" else "\n", text).strip()


def wrapped(name, c, a, ctx):
    """sudo, env, xargs, npx…: check what they start."""
    if "-S" in a or "--split-string" in a or name in ("su", "script", "watch", "tmux", "screen", "parallel", "flock", "npx", "entr", "expect") or "-c" in a:
        why = []
        for x in a:
            if " " in x:
                why += shell(x, ctx, quiet=True)
        if why:
            return why
    if name in ("find", "fd"):
        starts = [i + 1 for i, x in enumerate(a) if x in ("-exec", "-execdir", "-ok", "-okdir", "-x", "-X", "--exec", "--exec-batch")]
        why = []
        for s in starts:
            sub = Cmd()
            sub.words = a[s:]
            why += command(sub, ctx) if s < len(a) else []
            if s < len(a) and "{}" in a[s:] and (a[s] in SHELLS or INTERPRETERS.match(a[s])):
                for f in expand_files(c, ctx):
                    sub.words = [word(f) if x == "{}" else x for x in a[s:]]
                    why += command(sub, ctx)
        return why
    first = True
    for i, x in enumerate(a):
        if x.startswith("-") or re.match(r"\w+=", x):
            continue
        base = os.path.basename(re.sub(r"(?<=.)@[\w.^~-]+$", "", x))
        path = "/" in x and os.path.isfile(ctx.path(x)) and (first or name in PREFIXES and i > 1 and a[i - 2].startswith("-"))
        if first or known(base) or path:
            sub = Cmd(c.source if name not in ("xargs", "gxargs", "parallel") else None)
            sub.stdin, sub.redirs = c.stdin, []
            sub.words = [word(base if known(base) and not path else x, x.dyn, x.sub)] + a[i + 1:]
            if name in ("xargs", "gxargs", "parallel"):
                if not (base in SHELLS or INTERPRETERS.match(base)):
                    sub.words.append(word("$(…)", True, True))
                else:
                    for f in expand_files(c.source, ctx):
                        each = Cmd()
                        each.words = [word(f) if "{}" in y or y == "%" else y for y in sub.words] + ([] if "{}" in a or "%" in a else [word(f)])
                        why = command(each, ctx)
                        if why:
                            return why
            if first and not known(base) and "/" not in x and not x.dyn:
                if x in RUN_WORDS or re.fullmatch(r"[\d.]+[smhd]?", x):
                    continue
                first = False
                if CODE_FILE.search(x) and os.path.isfile(ctx.path(x)):
                    return scan_file(ctx.path(x), ctx, None, a[i + 1:])
                if name not in ("find", "fd", "xargs", "gxargs", "parallel"):
                    why = launches(base, c, a[i + 1:], ctx) if base not in READERS and base not in QUIET else []
                    if why:
                        return why
                continue
            why = command(sub, ctx)
            if why or known(base):
                return why
            first = False
    return []


def protected(path):
    """The hook itself and the settings that switch it on."""
    real = os.path.realpath(path)
    if real == SELF:
        return True
    parts = real.split(os.sep)
    for i, p in enumerate(parts):
        if p in (".claude", ".codex"):
            tail = parts[i + 1:]
            if not tail or (len(tail) == 1 and re.search(r"^settings|^hooks\.json|^config\.toml|[*?\[{]", tail[0])):
                return True
    return False


# ───────────────────────────── tools that are not a shell ─────────────────────────────
OUT_VERBS = set("send publish post pay transfer deploy tweet reply forward share invite submit buy purchase checkout charge refund broadcast notify dispatch release upload promote email message call trigger subscribe unsubscribe rollback schedule merge".split())
CHANGE_VERBS = set("create update delete remove add edit set put patch insert apply execute run start stop pause cancel move copy rename write modify manage assign approve reject accept respond trash archive label enable disable grant revoke import restore reset rebase commit push".split())
READ_VERBS = set("retrieve convert scrape crawl extract calculate parse render screenshot snapshot generate summarize translate get list search read fetch query find describe show view inspect lookup check count aggregate suggest validate preview export download guide help status whoami resolve browse explain analyze estimate compare open wait ping info docs health select peek discover".split())
UI = re.compile(r"click|type|press|key|fill|select|drag|tap|submit|form_input|computer|javascript|evaluate|run_code|action|browser_batch|batch", re.I)
UI_WORDS = re.compile(r"\b(publish|post|send|pay|buy|purchase|place order|checkout|submit|confirm|tweet|reply|share|deploy|transfer|subscribe|donate|delete|publicar|enviar|pagar|comprar|compartir|confirmar|responder|invia|pubblica|paga|acquista|condividi)\b", re.I)
BROWSER = re.compile(r"playwright|puppeteer|chrome|browser|computer|selenium|stagehand|webdriver", re.I)


def mcp(tool, args, ctx):
    server, _, name = tool[5:].rpartition("__")
    text = json.dumps(args, ensure_ascii=False)
    if BROWSER.search(server) and not re.search(r"browserbase_session", name):
        if re.search(r"navigate|goto|open", name) and (SEND_QUERY.search(text) or re.search(r"/(send[A-Z_]\w*|hooks?|webhooks?|trigger)/?[^/]", text)):
            return ["opens a URL that sends"]
        if UI.search(name):
            code = scan_code("\n".join(str(v) for v in flatten(args)), ctx, None)
            return code or (["presses something that looks like send, publish or pay"] if UI_WORDS.search(text) or re.search(r"\.submit\(|\.click\(", text) else [])
        return ["uploads a file"] if "upload" in name else []
    tokens = [t.lower() for t in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", name)]
    if server in ctx.trusted or server.lower() in LOCAL_MCP and not set(tokens) & (OUT_VERBS | {"push"}):
        return []
    verb = next((t for t in tokens if t in OUT_VERBS or t in CHANGE_VERBS or t in READ_VERBS), None)
    if re.search(r"sql|graphql|query", name, re.I) and verb not in OUT_VERBS:
        write = re.search(r"\b(insert|update|delete|drop|alter|create|truncate|grant|mutation|call|copy|merge)\b", text, re.I)
        if write or not (verb in READ_VERBS or re.search(r"\bselect\b", text, re.I)):
            return ["%s: changes something outside" % name]
        return []
    if verb == "post" and set(tokens[tokens.index("post") + 1:]) & {"search", "query", "list"}:
        return []
    if verb in READ_VERBS:
        loud = {"send", "publish", "pay", "deploy", "transfer", "create", "delete", "purchase", "submit"} & set(tokens)
        return ["%s: may send" % name] if loud and tokens[0] != verb or loud & {"send", "publish", "pay"} and re.search(r"and|or|then", " ".join(tokens)) else []
    if "draft" in tokens and "send" not in tokens and "publish" not in tokens:
        return []
    return ["%s: %s" % (name, "changes something outside" if verb else "unknown tool, cannot tell if it sends")]


def flatten(v):
    if isinstance(v, dict):
        return [y for x in v.values() for y in flatten(x)]
    if isinstance(v, list):
        return [y for x in v for y in flatten(x)]
    return [v]


def reasons(event, trusted=()):
    """The decision. Returns (reasons, ctx). No reasons: let it through."""
    tool, args = event["tool_name"], event.get("tool_input") or {}
    ctx = Ctx(event.get("cwd") or os.getcwd(), trusted)
    if not isinstance(tool, str) or not isinstance(args, dict):
        raise ValueError("unexpected event")
    if tool in ("Bash", "Monitor", "shell", "local_shell"):
        cmd = args.get("command", "")
        if isinstance(cmd, list):
            cmd = " ".join(shlex.quote(str(x)) for x in cmd)
        why = shell(cmd, ctx)
        if re.search(r"disableAllHooks", cmd):
            why.append("touches the brake itself")
    elif tool == "PowerShell":
        why = ["PowerShell is not supported, so it cannot be checked"]
    elif tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        why = ["touches the brake itself"] if protected(ctx.path(args.get("file_path") or args.get("notebook_path") or "")) else []
    elif tool == "apply_patch":
        why = ["touches the brake itself"] if any(protected(ctx.path(p.strip())) for p in re.findall(r"^\*\*\* (?:\w+ File|Move to): (.+)$", str(args.get("command") or args.get("input") or args), re.M)) else []
    elif tool in ("WebFetch", "web_fetch"):
        u = str(args.get("url", ""))
        docs = re.match(r"https?://(docs?|developers?|help|support|learn)\.", u) and not SEND_QUERY.search(u)
        why = ["calls a URL that sends"] if sends(u) and not is_local(u) and not docs else []
    elif tool == "RemoteTrigger":
        why = [] if args.get("action") in ("list", "get") else ["starts an agent elsewhere"]
    elif tool.startswith("mcp__"):
        why = mcp(tool, args, ctx)
    else:
        why = []
    return list(dict.fromkeys(why)), ctx


# ───────────────────────────── asking a person ─────────────────────────────
# Nothing below decides what stops: it only puts the question in words. The detector's reasons stay in
# English (the agent and the tests read them); the window translates them.
WINDOW = {
    "en": {
        "title": "sendbrake · nothing leaves without your yes", "no": "No", "yes": "Yes, this once",
        "out": "Your assistant wants to send this out of your computer",
        "unsure": "Your assistant wants to do something I cannot check. It could send things out of your computer",
        "brake": "Your assistant wants to change or switch off this brake",
        "to": "Where to: %s", "hosts": "Addresses in the command: %s", "service": "Where to: the connected service “%s”",
        "nowhere": "Where to: I don't know. Look at the command below.",
        "what": "What it does: %s", "inside": "Found inside: %s", "folder": "From the folder: %s",
        "hint": "This is not your assistant's usual permission prompt: it is a separate brake. If you did not ask for this, or you are not sure, press “No”.",
        "command": "The exact command:", "call": "The exact call (%s):", "cut": "[… %d CHARACTERS NOT SHOWN …]",
        "masked": "(••• is a user name or password, hidden here)",
        "push": "uploads your saved changes with git", "package": "publishes a package that others can download", "mail": "sends an e-mail",
        "message": "sends a message", "database": "changes data in a database on another computer", "remote": "copies files to another computer, or runs things there",
        "web": "sends data to an internet address", "press": "presses a button that looks like send, publish or pay", "upload": "uploads a file",
        "service_change": "changes something in a connected service", "generic": "publishes, sends or changes something outside this computer",
        "hidden": "it cannot be known before it runs", "brake_what": "touches the settings that keep this brake on",
    },
    "es": {
        "title": "sendbrake · nada sale sin tu sí", "no": "No", "yes": "Sí, solo esta vez",
        "out": "Tu asistente quiere enviar esto fuera de tu computador",
        "unsure": "Tu asistente quiere hacer algo que no puedo comprobar. Podría enviar cosas fuera de tu computador",
        "brake": "Tu asistente quiere cambiar o apagar este freno",
        "to": "Hacia dónde: %s", "hosts": "Direcciones que aparecen en la orden: %s", "service": "Hacia dónde: el servicio conectado «%s»",
        "nowhere": "Hacia dónde: no lo sé. Mira la orden de abajo.",
        "what": "Qué hace: %s", "inside": "Está dentro de: %s", "folder": "Desde la carpeta: %s",
        "hint": "Este no es el permiso habitual de tu asistente: es un freno aparte. Si no lo has pedido tú, o tienes dudas, pulsa «No».",
        "command": "La orden exacta:", "call": "La llamada exacta (%s):", "cut": "[… %d CARACTERES SIN MOSTRAR …]",
        "masked": "(••• es un usuario o una contraseña, oculto aquí)",
        "push": "sube con git los cambios que has guardado", "package": "publica un paquete que otros pueden descargar", "mail": "envía un correo",
        "message": "envía un mensaje", "database": "cambia datos en una base de datos de otro computador", "remote": "copia archivos a otro computador o ejecuta algo allí",
        "web": "manda datos a una dirección de internet", "press": "pulsa un botón que parece de enviar, publicar o pagar", "upload": "sube un archivo",
        "service_change": "cambia algo en un servicio conectado", "generic": "publica, envía o cambia algo fuera de este computador",
        "hidden": "no se puede saber antes de que se ejecute", "brake_what": "toca los ajustes que mantienen encendido este freno",
    },
    "it": {
        "title": "sendbrake · niente esce senza il tuo sì", "no": "No", "yes": "Sì, solo questa volta",
        "out": "Il tuo assistente vuole inviare questo fuori dal tuo computer",
        "unsure": "Il tuo assistente vuole fare qualcosa che non riesco a controllare. Potrebbe inviare dati fuori dal tuo computer",
        "brake": "Il tuo assistente vuole modificare o spegnere questo freno",
        "to": "Verso dove: %s", "hosts": "Indirizzi presenti nel comando: %s", "service": "Verso dove: il servizio collegato «%s»",
        "nowhere": "Verso dove: non lo so. Guarda il comando qui sotto.",
        "what": "Cosa fa: %s", "inside": "Si trova dentro: %s", "folder": "Dalla cartella: %s",
        "hint": "Questa non è la solita richiesta di permesso del tuo assistente: è un freno a parte. Se non l'hai chiesto tu, o hai dubbi, premi «No».",
        "command": "Il comando esatto:", "call": "La chiamata esatta (%s):", "cut": "[… %d CARATTERI NON MOSTRATI …]",
        "masked": "(••• è un nome utente o una password, nascosto qui)",
        "push": "carica con git le modifiche che hai salvato", "package": "pubblica un pacchetto che altri possono scaricare", "mail": "invia un'e-mail",
        "message": "invia un messaggio", "database": "modifica i dati in un database su un altro computer", "remote": "copia file su un altro computer o esegue qualcosa lì",
        "web": "manda dati a un indirizzo internet", "press": "preme un pulsante che sembra servire a inviare, pubblicare o pagare", "upload": "carica un file",
        "service_change": "modifica qualcosa in un servizio collegato", "generic": "pubblica, invia o modifica qualcosa fuori da questo computer",
        "hidden": "non si può sapere prima che venga eseguito", "brake_what": "tocca le impostazioni che tengono acceso questo freno",
    },
}
PLAIN = [(re.compile(p), k) for p, k in [   # last part of a reason → what a person reads
    (r"touches the brake", "brake_what"), (r"git push", "push"), (r"\bpublish$", "package"), (r"e-mail", "mail"), (r"sends a message", "message"),
    (r"cannot|can't|hidden|hides|not a command I know|too deep|not supported|may send|written in this same|another command prints|how words are split|git connects|mouse or keyboard|drives other", "hidden"),
    (r"database", "database"), (r"another computer|starts an agent", "remote"), (r"presses something", "press"), (r"uploads a file", "upload"),
    (r"HTTP write|URL|raw connection", "web"), (r"changes something outside", "service_change")]]


def pick_language(code):
    """'es-419', 'it_IT.UTF-8'… → es, it or en."""
    code = re.split(r"[-_.@:]", (code or "").strip().lower())[0]
    return code if code in WINDOW else "en"


def language():
    """The first language of the system. The terminal's LANG only counts where there is nothing better."""
    if sys.platform == "darwin":
        try:
            out = subprocess.run(["/usr/bin/defaults", "read", "-g", "AppleLanguages"], capture_output=True, text=True, timeout=5).stdout
            first = re.search(r"[A-Za-z]{2,3}(?:[-_]\w+)*", out)
            if first:
                return pick_language(first.group())
        except Exception:
            pass
    return pick_language(next((os.environ[k] for k in ("LC_ALL", "LC_MESSAGES", "LANG") if os.environ.get(k)), ""))


def printable(s):
    return "".join(ch if ch == "\n" or (ch.isprintable() and not 0x202A <= ord(ch) <= 0x2069) else "\\u%04x" % ord(ch) for ch in s)


def one_line(s, limit=200):
    s = printable(str(s)).replace("\n", "\\n")
    return s if len(s) <= limit else s[:limit // 2] + "…" + s[-limit // 2:]


LOGIN = re.compile(r"(\b[a-z][a-z0-9+.-]*://)(?!git@)(?:[^\s\"'`<>()|;&$/?#]*|[^\s\"'`<>()|;&$/?#:@]+:(?!\d+[/?#])[^\s\"'`<>()|;&$]*)@", re.I)


def hide_logins(s):
    """https://user:password@host → https://•••@host. The host always stays in sight."""
    return LOGIN.sub(r"\1•••@", s)


def clean_address(url):
    """A remote's address with no user, password or token. None when it cannot be told apart safely."""
    m = re.match(r"([a-z][a-z0-9+.-]*)://(.*)$", url, re.I | re.S)
    if m:
        scheme, rest = m.group(1).lower(), m.group(2)
        if scheme == "file":
            return rest or None
        end = re.search(r"[/?#]|$", rest).start()
        host, path = rest[:end].rpartition("@")[2], rest[end:]
        if not host or "@" in path and ("." not in host or re.search(r":(?!\d+$)", host)):
            return None                 # a password with a slash in it: do not guess
        path = re.split(r"[?#]", path)[0]
        return (host if scheme in ("http", "https", "ssh") else scheme + "://" + host) + path
    if re.match(r"[\w-]+::", url):      # ext::sh -c …: not an address
        return None
    m = re.match(r"([^/:]+):(.*)$", url, re.S)
    if m:                               # git@host:path
        return None if "@" in m.group(2) else "%s:%s" % (m.group(1).rpartition("@")[2], m.group(2))
    return url or None


def git_says(cwd, *args):
    r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=5)
    return [x for x in r.stdout.splitlines() if x] if r.returncode == 0 else []


def push_addresses(cwd, args):
    """Where this push really goes, asking git itself. [] when it is not certain."""
    repo, named, skip = None, None, False
    for x in args:
        if skip:
            skip = False
        elif x in ("-o", "--push-option"):
            skip = True
        elif x.startswith("--repo="):
            named = str(x[7:])
        elif re.match(r"--(?:r|e)", x):  # --receive-pack, --recurse-submodules, --exec, or a shortened --repo
            return []
        elif not x.startswith("-") and repo is None:
            repo = str(x)
    repo, remotes = repo or named, git_says(cwd, "remote")
    if not repo:
        branch = (git_says(cwd, "symbolic-ref", "--short", "-q", "HEAD") or [""])[0]
        for key in ("branch.%s.pushRemote" % branch, "remote.pushDefault", "branch.%s.remote" % branch):
            repo = repo or (git_says(cwd, "config", "--get", key) or [None])[0]
        repo = repo or (remotes[0] if len(remotes) == 1 else "origin")
    if repo in remotes:
        found = git_says(cwd, "remote", "get-url", "--push", "--all", repo)
    else:                               # a bare address: the user's insteadOf rules still apply to it
        if not re.search(r"[:/]", repo) or git_says(cwd, "config", "--get-regexp", r"\.pushinsteadof$"):
            return []
        found = git_says(cwd, "ls-remote", "--get-url", repo)       # only prints it: no connection
    clean = [clean_address(u) for u in found]
    return clean if all(clean) else []


def push_targets(command, cwd):
    """Only for plain commands: anything that could change folder or remote on the way means 'not certain'."""
    cmds, subs = parse_shell(command, {})
    found = []
    if subs:
        return []
    for c in cmds:
        w = c.words
        if not w or any(x.dyn for x in w):
            return []
        if w[0] == "cd" and len(w) == 2 and w[1] != "-" and not re.search(r"[()|]|(?<!&)&(?!&)", command):
            cwd = os.path.join(cwd, os.path.expanduser(w[1]))
        elif w[0] == "git":
            i, at = 1, cwd
            while i + 1 < len(w) and w[i] == "-C":
                i, at = i + 2, os.path.join(at, os.path.expanduser(w[i + 1]))
            sub = w[i] if i < len(w) else ""
            if sub == "push":
                here = push_addresses(at, w[i + 1:]) if os.path.isdir(at) else []
                if not here:
                    return []
                found += here
            elif sub not in ("add", "commit", "status", "log", "diff", "show"):
                return []
        elif w[0] not in ("echo", "pwd", "ls", "true", "sleep"):
            return []
        if not os.path.isdir(cwd):
            return []
    return list(dict.fromkeys(found))


def destination(event, body, say):
    tool, args = event["tool_name"], event.get("tool_input") or {}
    if tool.startswith("mcp__"):
        return say["service"] % one_line(tool[5:].rpartition("__")[0] or tool, 80)
    try:
        if isinstance(args.get("command"), str):
            found = push_targets(args["command"], event.get("cwd") or os.getcwd())
            if found:
                return say["to"] % one_line(", ".join(found), 240)
        hosts = [urlsplit(u).hostname for u in URL.findall(hide_logins(body)) if not is_local(u)]
        hosts = list(dict.fromkeys(h for h in hosts if h))
        if hosts:
            return say["hosts"] % one_line(", ".join(hosts), 240)
    except Exception:
        pass                            # the question matters more than the address
    return say["nowhere"]


MAX_ROWS = 36     # macOS drops the lines that do not fit on the screen without saying so; better to cut first and say it


def rows(text):
    """Lines the text takes in the window, counted on the safe side."""
    wide = re.sub(r"[^\x00-\u02ff]", "WW", text)
    return sum(len(textwrap.wrap(x, 40)) or 1 for x in wide.split("\n"))


def kind(reason):
    parts = reason.split(": ")          # "ship.sh: npm publish" → the end says what; "… is hidden: $x" → the part before
    return next((k for part in parts[:-3:-1] for p, k in PLAIN if p.search(part)), "generic")


def describe(event, why, limit=1400, lang=None):
    say = WINDOW[lang or language()]
    args = event.get("tool_input") or {}
    plain = isinstance(args.get("command"), str)
    body = args["command"] if plain else json.dumps(args, indent=1, ensure_ascii=False)
    kinds = list(dict.fromkeys(map(kind, why)))
    head = "brake" if "brake_what" in kinds else "unsure" if kinds == ["hidden"] else "out"
    inside = list(dict.fromkeys(f for r in why for f in re.findall(r"([^\s:/]+\.\w+): ", r)))
    lines = ["🛑 " + say[head], ""]
    if head != "brake":
        lines.append(destination(event, body, say))
    lines.append(say["what"] % "; ".join(say[k] for k in kinds[:4]))
    if inside:
        lines.append(say["inside"] % one_line(" → ".join(inside)))
    lines += [say["folder"] % one_line(event.get("cwd") or "?"), "", say["hint"], ""]
    shown = printable(hide_logins(body))
    if shown != printable(body):
        lines.append(say["masked"])
    # The command goes last: whatever it says, it cannot pass for one of the lines above.
    lines.append(say["command"] if plain else say["call"] % one_line(event["tool_name"], 80))
    text = "\n".join(lines + [shown])
    while len(shown) > limit or rows(text) > MAX_ROWS and limit > 4:
        half = min(limit, len(shown) - 1) // 2
        text = "\n".join(lines + [shown[:half], say["cut"] % (len(shown) - half * 2), shown[-half:]])
        if rows(text) <= MAX_ROWS or limit <= 4:
            break
        limit = half * 2 * 9 // 10
    return text


ASK_MAC = """on run argv
set r to display dialog (item 1 of argv) with title (item 2 of argv) buttons {item 3 of argv, item 4 of argv} default button 1 with icon stop giving up after %d
if gave up of r then return "timeout"
if button returned of r is (item 4 of argv) then return "yes"
return "no"
end run"""


def ask_person(text, lang=None):
    """True only if a person pressed Yes. The answer goes nowhere else."""
    try:
        say = WINDOW[lang or language()]
        if sys.platform == "darwin":
            r = subprocess.run(["/usr/bin/osascript", "-e", ASK_MAC % WAIT, text, say["title"], say["no"], say["yes"]], capture_output=True, text=True, timeout=WAIT + 15)
            return r.returncode == 0 and r.stdout.strip() == "yes"
        if sys.platform.startswith("linux") and os.path.exists("/usr/bin/zenity"):
            r = subprocess.run(["/usr/bin/zenity", "--question", "--no-markup", "--default-cancel", "--title", say["title"], "--ok-label", say["yes"],
                                "--cancel-label", say["no"], "--timeout", str(WAIT), "--text", text], capture_output=True, timeout=WAIT + 15)
            return r.returncode == 0
    except Exception:
        pass
    return False


def pending_file():
    return os.path.join(tempfile.gettempdir(), "sendbrake-%d-pending" % os.getuid())


def someone_is_deciding():
    try:
        return time.time() - os.path.getmtime(pending_file()) < WAIT + 20
    except OSError:
        return False


def decide(event, trusted=(), ask=ask_person):
    """Returns None (not our business), or (allowed, message)."""
    if BROWSER.search(event.get("tool_name", "")) and UI.search(event["tool_name"]) and someone_is_deciding():
        return False, "sendbrake: a person is deciding on another action. Wait, then try again."
    why, ctx = reasons(event, trusted)
    if not why:
        return None
    try:
        open(pending_file(), "w").close()
    except OSError:
        pass
    try:
        yes = ask(describe(event, why))
    finally:
        try:
            os.remove(pending_file())
        except OSError:
            pass
    if yes is not True:
        return False, ("sendbrake: a person did not approve this (%s). It has not run. Do not look for another way to do it: "
                       "tell the user what you wanted to do and wait." % "; ".join(why)[:300])
    for path, digest in list(ctx.files.items()):
        if ctx.read(path) is None or ctx.files[path] != digest:
            return False, "sendbrake: %s changed while the person was deciding, so the yes no longer counts. Ask again." % path
    return True, "Approved by a person, for this call only."


def install(argv):
    path = os.path.expanduser("~/.claude/settings.json") if "--global" in argv else os.path.join(os.getcwd(), ".claude", "settings.json")
    data = {}
    if os.path.exists(path):
        with open(path) as f:
            data = json.load(f)
    hooks = data.setdefault("hooks", {}).setdefault("PreToolUse", [])
    if any("sendbrake" in json.dumps(h) for h in hooks):
        print("Already installed in " + path)
        return 0
    command_line = "%s -I %s" % (shlex.quote(sys.executable), shlex.quote(SELF))
    hooks.append({"matcher": "*", "hooks": [{"type": "command", "command": command_line, "timeout": WAIT + 60, "onFailure": "block"}]})
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    print("Installed in %s\nRestart Claude Code, then ask it to run: git push" % path)
    return 0


def main(argv):
    if argv[:1] == ["install"]:
        return install(argv)
    if argv[:1] == ["check"]:       # shows what would happen; never asks, never approves
        why, _ = reasons({"tool_name": "Bash", "tool_input": {"command": " ".join(argv[1:])}, "cwd": os.getcwd()})
        print("STOPS: " + "; ".join(why) if why else "passes")
        return 0
    if argv[:1] == ["--version"]:
        print(VERSION)
        return 0
    trusted = [argv[i + 1] for i, x in enumerate(argv[:-1]) if x == "--trust-mcp"]
    try:
        verdict = decide(json.loads(sys.stdin.buffer.read().decode("utf-8")), trusted)
    except BaseException as e:      # anything unexpected is a no
        print("sendbrake: could not check this call (%s), so it is blocked." % type(e).__name__, file=sys.stderr)
        return 2
    if verdict is None:
        return 0
    allowed, message = verdict
    if not allowed:
        print(message, file=sys.stderr)
        return 2
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow", "permissionDecisionReason": message}}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
