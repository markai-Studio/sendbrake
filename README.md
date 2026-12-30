# sendbrake

**Your coding agent stops before anything leaves your computer, until a person says yes to that exact action.**

**It is for coding agents, specifically Claude Code. It is not for just any assistant:** it does nothing in chat apps such as ChatGPT or the Claude app.

`git push`, `npm publish`, an e-mail, a Slack message, a deploy, a payment: a window opens and says, in plain words, what your assistant wants to do and where it goes, with the exact command below. *Yes, this once* lets that one call through. Anything else is a no: closing it, not answering, no screen, a crash.

![The window, here in Spanish: “Your assistant wants to send this out of your computer”, with the destination, the exact command and the buttons “No” and “Yes, this once”](capturas/ventana-es.png)

The window speaks English, Spanish or Italian, following your system (English for any other language).

One Python file. No dependencies, no account, no server. macOS, and Linux with `zenity` (Linux not tested yet).

> Status: early version. It still misses some clear cases, and only one person has tried it inside Claude Code, with an earlier version of the window. See [Limits](#limits).

## Install

From your project folder:

```bash
curl -fsSL https://raw.githubusercontent.com/markai-studio/sendbrake/main/sendbrake.py -o ~/.sendbrake.py && python3 ~/.sendbrake.py install
```

It adds one hook to `.claude/settings.json`. `install --global` covers all your projects. To remove it, delete that entry.

## See it work

`check` tells you what would happen. It runs nothing and asks nothing.

```console
$ python3 sendbrake.py check "git commit -m 'ready to push'"
passes
$ python3 sendbrake.py check "G=git; \$G push"
STOPS: git push
$ python3 sendbrake.py check "curl -X POST http://localhost:3000/send -d hi"
passes
$ python3 sendbrake.py check "curl -d hi http://localhost.example.com"
STOPS: HTTP write
```

It also opens what the command runs: shell, Python, Node and other scripts, notebooks, `package.json`, Makefiles and other task files, and framework commands.

## What a yes is worth

- **One call.** The yes is the answer to the dialog. It is never saved, so it cannot be reused, go stale or be forged in a file.
- **That exact call.** Change a flag and it asks again. If a script it read changes while you decide, the yes is void.

## Limits

This is a brake, not a sandbox or a guarantee. It reads the call before it runs; it does not watch the network.

- In a blind set of 175 cases, written by another agent and run once, it stopped 79 of 85 clear outbound actions (93%) and 7 of 10 disguised ones, with 4 false alarms in 80 normal calls. The six it missed were scripts, project tasks and a container (Fastlane, Snakemake, Deno, gulp over FTP, a Playwright script, Docker Compose).
- **Where it goes is shown when it is certain:** the real address of the remote in a plain `git push`. If the command could change it on the way, the window says it does not know.
- **A long command is cut in the window,** and it says how many characters are missing. User names and passwords inside an address show as `•••`; other secrets written in the command are shown.
- **`--dry-run` is trusted** when the script mentions it. It does not check that the script obeys.
- **It cannot see:** compiled programs, installed packages, git hooks, most code run by tests or dev servers, data hidden in a plain GET or DNS lookup.
- **Browser agents:** a click by coordinates or an Enter key does not say what it presses, so it passes.
- **An agent set on getting around it can.** It runs as your user, so it could switch the hook off with disguised code, or have a program click the dialog if your terminal may control the screen. Obvious attempts stop. For more, use managed settings, a separate user or a sandbox.
- Claude Code's own `ask` rules are simpler if you only need to cover a few known commands. Use both.
- Codex uses a similar hook format. Not tested.

## Who made it

It was written by AI agents, directed and tested by Juan Carlos Ortega.

MIT © Markai Studio
