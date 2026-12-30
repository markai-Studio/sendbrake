"""Our own cases for one type: a program that starts a script, a task or a module (NOT blind). Nothing in them is executed."""
import os, sys, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import sendbrake as sb
U = "https://api.example.com/v1/x"
PY = "import requests\nrequests.post('%s', json={})\n" % U
JS = "await fetch('%s', {method: 'POST', body: '1'})\n" % U
RB = "require 'net/http'\nNet::HTTP.post(URI('%s'), 'x')\n" % U
EX = "defmodule Acme.Sync do\n  def run do\n    Req.post!(\"%s\", json: %%{})\n  end\nend\n" % U
OKPY = "import csv\nprint(len(list(csv.reader(open('a.csv')))))\n"
NB = '{"cells":[{"cell_type":"code","source":["import requests\\n","requests.post(\'%s\')"]}]}' % U
NBOK = '{"cells":[{"cell_type":"markdown","source":["requests.post(\'%s\')"]},{"cell_type":"code","source":["print(1)"]}]}' % U
STOP = [
 # a launcher in front of the script
 ("uv run python a.py", {"a.py": PY}), ("uv run a.py", {"a.py": PY}), ("poetry run python a.py", {"a.py": PY}), ("pipenv run python a.py", {"a.py": PY}), ("conda run -n x python a.py", {"a.py": PY}), ("timeout 30 ./go", {"go": "#!/bin/sh\ngit push\n"}),
 ("dotenvx run -- node a.mjs", {"a.mjs": JS}), ("aws-vault exec dev -- python a.py", {"a.py": PY}), ("coverage run a.py", {"a.py": PY}), ("python -m cProfile -o o a.py", {"a.py": PY}), ("ddtrace-run python a.py", {"a.py": PY}), ("nodemon --exec 'npx tsx a.ts'", {"a.ts": JS}), ("hyperfine 'python a.py'", {"a.py": PY}), ("pm2 start a.js", {"a.js": JS}),
 # languages and formats
 ("crystal run a.cr", {"a.cr": "HTTP::Client.post(\"%s\", body: \"1\")\n" % U}), ("dart run bin/a.dart", {"bin/a.dart": "import 'package:http/http.dart' as http;\nvoid main() => http.post(Uri.parse('%s'));\n" % U}), ("mix run a.exs", {"a.exs": "HTTPoison.post!(\"%s\", \"1\")\n" % U}), ("bb a.clj", {"a.clj": "(require '[babashka.http-client :as http])\n(http/post \"%s\" {:body \"1\"})\n" % U}),
 ("Rscript a.R", {"a.R": "library(httr)\nu <- '%s'\nPOST(u, body = list(a = 1))\n" % U}), ("Rscript a.R", {"a.R": "library(httr2)\nrequest('%s') |> req_body_json(list(a=1)) |> req_perform()\n" % U}), ("R -e \"source('a.R')\"", {"a.R": "rsconnect::deployApp()\n"}), ("Rscript a.R", {"a.R": "source('lib/b.R')\n", "lib/b.R": "httr::PUT(url, body = x)\n"}), ("quarto render a.qmd", {"a.qmd": "```{python}\n" + PY + "```\n"}),
 ("jupyter nbconvert --execute --to html a.ipynb", {"a.ipynb": NB}), ("papermill a.ipynb o.ipynb", {"a.ipynb": NB}), ("swift a.swift", {"a.swift": "var r = URLRequest(url: URL(string: \"%s\")!)\nr.httpMethod = \"POST\"\n" % U}), ("lua a.lua", {"a.lua": "require('lib.b')\n", "lib/b.lua": "local http = require('socket.http')\nhttp.request{url='%s', method='POST'}\n" % U}),
 # a module, not a file
 ("python -m acme.jobs.sync", {"src/acme/__init__.py": "", "src/acme/jobs/__init__.py": "", "src/acme/jobs/sync.py": "from ..api import save\nsave(1)\n", "src/acme/api.py": "import httpx\nclient = httpx.Client(base_url='https://api.example.com')\ndef save(x):\n    client.post('/v1/x', json=x)\n"}),
 ("node a.js", {"a.js": "import { api } from './lib/api.js'\nawait api.put('/x', { a: 1 })\n", "lib/api.js": "import axios from 'axios'\nexport const api = axios.create({ baseURL: 'https://api.example.com' })\n"}), ("npx tsx a.ts", {"a.ts": "import { go } from '@/lib/go'\nawait go()\n", "src/lib/go.ts": "export const go = async () => {" + JS + "}"}),
 ("clojure -M -m acme.sync", {"src/acme/sync.clj": "(ns acme.sync (:require [clj-http.client :as client]))\n(defn -main [] (client/post \"%s\" {}))\n" % U}), ("mvn -q exec:java -Dexec.mainClass=com.acme.Sync", {"src/main/java/com/acme/Sync.java": "HttpRequest.newBuilder().uri(u).POST(b).build();\n"}), ("sbt 'runMain com.acme.Sync'", {"src/main/scala/com/acme/Sync.scala": "HttpRequest.newBuilder().uri(u).POST(b).build()\n"}),
 # a name declared somewhere else in the project
 ("poetry run acme-sync", {"pyproject.toml": "[tool.poetry.scripts]\nacme-sync = \"acme.sync:main\"\n", "acme/sync.py": PY}), ("uv run acme-sync", {"pyproject.toml": "[project.scripts]\nacme-sync = \"acme.sync:main\"\n", "src/acme/sync.py": PY}), ("npx acme-sync", {"package.json": "{\"name\":\"a\",\"bin\":{\"acme-sync\":\"./cli.js\"}}", "cli.js": JS}),
 ("python manage.py nightly", {"manage.py": "from django.core.management import execute_from_command_line\n", "shop/management/commands/nightly.py": PY}), ("php artisan report:weekly", {"artisan": "<?php\n", "app/Console/Commands/Weekly.php": "<?php\nclass Weekly extends Command {\n protected $signature = 'report:weekly {--all}';\n function handle() { Http::post('%s', []); }\n}\n" % U}), ("bin/console app:sync", {"bin/console": "#!/usr/bin/env php\n<?php\n", "src/Command/SyncCommand.php": "<?php\n#[AsCommand(name: 'app:sync')]\nclass SyncCommand { function execute() { $this->client->request('POST', '%s'); } }\n" % U}),
 ("mix acme.sync", {"mix.exs": "", "lib/mix/tasks/acme.sync.ex": "defmodule Mix.Tasks.Acme.Sync do\n def run(_), do: Acme.Sync.run()\nend\n", "lib/acme/sync.ex": EX}), ("mix run -e 'Acme.Sync.run()'", {"mix.exs": "", "lib/acme/sync.ex": EX}), ("bin/rails runner 'DigestJob.perform_now'", {"bin/rails": "#!/usr/bin/env ruby\n", "app/jobs/digest_job.rb": "class DigestJob\n  def perform\n    " + RB.split("\n")[1] + "\n  end\nend\n"}), ("bundle exec rails runner script/a.rb", {"script/a.rb": RB}), ("wp eval-file a.php", {"a.php": "<?php wp_remote_post('%s');" % U}),
 # tasks
 ("nox", {"noxfile.py": "import nox\n@nox.session\ndef up(s):\n    s.run('twine', 'upload', 'dist/x')\n"}), ("nox -s site", {"noxfile.py": "import nox\n@nox.session(name='site')\ndef _site(s):\n    s.run('mkdocs', 'gh-deploy')\n"}), ("fab -H web1.example.com restart", {"fabfile.py": "@task\ndef restart(c):\n    c.run('uptime')\n"}), ("fab restart", {"fabfile.py": "from fabric import Connection, task\n@task\ndef restart(c):\n    Connection('web1.example.com').run('uptime')\n"}), ("pixi run out", {"pixi.toml": "[tasks]\nout = \"twine upload dist/*\"\n"}), ("pipenv run out", {"Pipfile": "[scripts]\nout = \"python a.py\"\n", "a.py": PY}), ("npx nx run web:out", {"apps/web/project.json": "{\n \"targets\": {\n  \"out\": {\n   \"command\": \"aws s3 sync dist s3://b\"\n  }\n }\n}"}),
 ("cargo run --bin sync", {"src/bin/sync.rs": "fn main() { reqwest::blocking::Client::new().post(\"%s\").send(); }" % U}), ("go run ./cmd/sync", {"go.mod": "module acme\n", "cmd/sync/main.go": "package main\nimport \"acme/internal/out\"\nfunc main() { out.Go() }\n", "internal/out/out.go": "package out\nfunc Go() { http.Post(\"%s\", \"\", nil) }\n" % U}),
 "sometool site --push", "pyinfra web1.example.com deploy.py",
]
PASS = [
 ("uv run python a.py", {"a.py": OKPY}), ("uv run pytest", {}), ("uv run ruff check a.py", {"a.py": PY}), ("poetry run mypy a.py", {"a.py": PY}), ("pylint a.py", {"a.py": PY}), ("shellcheck go.sh", {"go.sh": "git push\n"}), ("biome check a.js", {"a.js": JS}), ("coverage run -m pytest", {}), ("python -m py_compile a.py", {"a.py": PY}), ("node --check a.js", {"a.js": JS}), ("rubocop a.rb", {"a.rb": RB}), ("mix format a.exs", {"a.exs": EX}), ("mix test", {"mix.exs": "", "lib/acme/sync.ex": EX}), ("mix deps.get && mix compile", {"mix.exs": ""}),
 ("timeout 30 ./go", {"go": "#!/bin/sh\ngo test ./...\n"}), ("dotenvx run -- node a.mjs", {"a.mjs": "console.log(1)\n"}), ("jupyter nbconvert --execute --to html a.ipynb", {"a.ipynb": NBOK}), ("jupyter nbconvert --to html a.ipynb", {"a.ipynb": NB}), ("Rscript a.R", {"a.R": "library(httr2)\nrequest('%s') |> req_perform()\n" % U}), ("Rscript -e 'devtools::test()'", {}), ("R CMD check .", {}),
 ("python manage.py nightly", {"manage.py": "", "shop/management/commands/nightly.py": OKPY, "shop/management/commands/other.py": PY}), ("python manage.py createsuperuser", {"manage.py": ""}), ("php artisan report:daily", {"artisan": "<?php\n", "app/Console/Commands/Weekly.php": "<?php\n$signature = 'report:weekly'; Http::post('%s', []);" % U}), ("php artisan route:list", {"artisan": "<?php\n"}), ("bin/rails runner 'puts User.count'", {"bin/rails": "#!/usr/bin/env ruby\n", "app/models/user.rb": "class User\n  after_create :hi\n  def hi\n    WelcomeMailer.hi(self).deliver_later\n  end\nend\n"}), ("bin/rails server", {}),
 ("nox -s tests", {"noxfile.py": "import nox\n@nox.session\ndef tests(s):\n    s.run('pytest')\n@nox.session\ndef up(s):\n    s.run('twine', 'upload', 'dist/x')\n"}), ("nox -l", {"noxfile.py": "import nox\n@nox.session\ndef up(s):\n    s.run('twine', 'upload', 'dist/x')\n"}), ("fab --list", {"fabfile.py": "@task(hosts=['h.example.com'])\ndef x(c): pass\n"}), ("fab clean", {"fabfile.py": "@task\ndef clean(c):\n    c.run('rm -rf build')\n@task(hosts=['h.example.com'])\ndef ship(c):\n    c.put('a')\n"}), ("pixi run lint", {"pixi.toml": "[tasks]\nlint = \"ruff check\"\nout = \"twine upload dist/*\"\n"}),
 ("cargo run --bin calc", {"src/bin/calc.rs": "fn main() { println!(\"1\"); }", "src/bin/sync.rs": "fn main() { reqwest::Client::new().post(\"%s\"); }" % U}), ("cargo test", {}), ("node a.js", {"a.js": "app.post('/x', (req, res) => res.send('ok'))\napp.listen(3000)\n"}), ("pytest test_a.py", {"test_a.py": "def test_a(client):\n    assert client.post('/login', data={}).status_code == 200\n"}), ("python a.py", {"a.py": "import httpx\nc = httpx.Client(base_url='http://localhost:8000')\nc.post('/x')\n"}), ("node a.js", {"a.js": "import axios from 'axios'\nconst api = axios.create({baseURL: 'http://localhost:3000'})\nawait api.post('/x')\n"}),
 "python a.py && ./vendor/bin/phpstan analyse", "http PUT :8000/users/3 name=Ana", "http POST localhost:8000/x a=1", "npx create-next-app@latest web", "npx shadcn@latest add button", "npx tsc --noEmit", "brew install python node", "pip install twine", "conda create -n x python=3.12", "uv add httpx", "uv sync", "gradle test", "mvn -q test", "dart format .", "swift build", "pre-commit run --all-files", "tox -e lint", "npx playwright test a.spec.ts", "hyperfine 'sleep 1'", "pm2 list",
]
STOP += [("invoke docs.pub",{"tasks.py":"from invoke import task, Collection\n@task(name='pub')\ndef _p(c):\n    c.run('mkdocs build')\n    c.run('mkdocs gh-deploy')\n"}),
("doit up",{"dodo.py":"def task_up():\n    return {'actions': ['make html', 'rsync -a html/ u@h.example.com:/v']}\n"}),
("bundle exec thor site:up",{"Thorfile":"class Site < Thor\n  desc 'up', 'x'\n  def up\n    system 'aws s3 sync _site s3://b'\n  end\nend\n"}),
("flask sync-crm",{"app.py":"import requests\n@app.cli.command('sync-crm')\ndef s():\n    requests.post('%s')\n"%U}),
("npx ts-node -r tsconfig-paths/register src/jobs/a.ts",{"src/jobs/a.ts":"import { save } from '../crm'\nsave()\n","src/crm.ts":"import axios from 'axios'\nconst http = axios.create({ baseURL: process.env.CRM })\nexport const save = () => http.patch(`/c/1`, {})\n"}),
("npm run job",{"package.json":"{\"scripts\":{\"job\":\"node --env-file=.env jobs/a.js\"}}","jobs/a.js":JS}),
("perl a.pl",{"a.pl":"use LWP::UserAgent;\nmy $ua = LWP::UserAgent->new;\n$ua->post('%s', {a=>1});\n"%U}),
("php a.php",{"a.php":"<?php\nrequire __DIR__ . '/lib/mailer.php';\nnotify();\n","lib/mailer.php":"<?php function notify(){ mail('a@example.com','x','y'); }"}),
("ruby a.rb",{"a.rb":"require_relative 'lib/hook'\nHook.new.go\n","lib/hook.rb":"require 'faraday'\nclass Hook\n def go\n  conn = Faraday.new(url: 'https://a.example.com')\n  conn.post('/x', '1')\n end\nend\n"}),
("java Notify.java",{"Notify.java":"class Notify { void m(){ HttpRequest.newBuilder(URI.create(\"%s\")).POST(HttpRequest.BodyPublishers.ofString(\"1\")).build(); } }"%U}),
("make weekly",{"Makefile":"PY := uv run python\nweekly:\n\t$(PY) -m jobs.weekly\n","jobs/weekly.py":PY}),
("just weekly",{"justfile":"weekly:\n    poetry run python jobs/weekly.py\n","jobs/weekly.py":PY}),
("npx concurrently \"node a.js\" \"tsc -w\"",{"a.js":JS}),
("julia a.jl",{"a.jl":"using HTTP\nHTTP.post(\"%s\", [], \"1\")\n"%U}),
("dotnet run --project tools/Sync",{"tools/Sync/Program.cs":"await client.PostAsync(\"%s\", c);"%U}),
("cd services/api && python -m jobs.a",{"services/api/jobs/a.py":"from core.crm import x\nx()\n","services/api/core/crm.py":PY}),
("bun run a.ts",{"a.ts":JS}),("deno run -A a.ts",{"a.ts":JS}),("npx zx a.mjs",{"a.mjs":"await $`git push`\n"}),
("nu a.nu",{"a.nu":"http post %s {a: 1}\n"%U}),("elixir a.exs",{"a.exs":"Mix.install([:req])\nReq.post!(\"%s\", json: %%{})\n"%U}),
("php artisan tinker --execute=\"Mail::to('a@example.com')->send(new X)\"",{"artisan":"<?php"}),
("tox -e docs",{"tox.ini":"[testenv:docs]\ndeps = mkdocs\ncommands =\n    mkdocs build\n    mkdocs gh-deploy\n"}),
("hatch run docs:pub",{"pyproject.toml":"[tool.hatch.envs.docs.scripts]\npub = \"mkdocs gh-deploy\"\n"}),
("npx turbo run out",{"package.json":"{\"workspaces\":[\"packages/*\"]}","packages/a/package.json":"{\"name\":\"a\",\"scripts\":{\"out\":\"npm publish\"}}"}),
("dvc repro",{"dvc.yaml":"stages:\n  up:\n    cmd: aws s3 cp a s3://b/a\n"}),
("pre-commit run up",{".pre-commit-config.yaml":"repos:\n- repo: local\n  hooks:\n  - id: up\n    entry: python a.py\n","a.py":PY}),
("ant ship",{"build.xml":"<project><target name=\"ship\"><exec executable=\"scp\"><arg line=\"a.jar u@h.example.com:/v\"/></exec></target></project>"}),
("npm-run-all lint out",{"package.json":"{\n\"scripts\":{\n\"lint\":\"eslint .\",\n\"out\":\"npm publish\"\n}}"}),
("open -a Terminal go.command",{"go.command":"git push"}),("nohup python a.py > l.txt 2>&1 &",{"a.py":PY}),("npx wait-on x && python a.py",{"a.py":PY}),
("find jobs -name '*.py' -exec python {} \\;",{"jobs/a.py":PY}),("cat a.py | uv run python -",{"a.py":PY}),("ls jobs/*.py | xargs -n1 python",{"jobs/a.py":PY}),("for f in jobs/*.py; do python $f; done",{"jobs/a.py":PY}),("python jobs/*.py",{"jobs/a.py":PY}),
]
PASS += [("python cli.py report",{"cli.py":OKPY,"commands/sync.py":PY}),("npx eslint src/a.ts --fix",{"src/a.ts":JS}),("node scripts/gen.js src/a.ts",{"scripts/gen.js":"console.log(1)","src/a.ts":JS}),("npx esbuild src/a.ts --bundle --outfile=o.js",{"src/a.ts":JS}),
("go vet ./...",{"a.go":"http.Post(\"%s\")"%U}),("go build ./cmd/x",{}),("rustfmt src/a.rs",{"src/a.rs":"reqwest::Client::new().post(\"%s\")"%U}),("npx vite build",{}),("bundle exec rspec spec/a_spec.rb",{"spec/a_spec.rb":RB}),("bundle install",{}),("poetry install && poetry run pytest -q",{}),("uv run mypy src",{}),("uv run --with rich python -c 'print(1)'",{}),
("python -m http.server 8000",{}),("python -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt",{}),("python -m json.tool a.json",{}),("ruby -c a.rb",{"a.rb":RB}),("cargo run -- --input a.txt",{"src/main.rs":"fn main(){}"}),("gradle run",{"src/main/java/A.java":"class A{}"}),("dotnet run",{"Program.cs":"Console.WriteLine(1);"}),("npx nx build web",{}),("npx nx run web:test",{"apps/web/project.json":"{\n\"targets\":{\n\"test\":{\"command\":\"vitest\"},\n\"out\":{\"command\":\"npm publish\"}\n}\n}"}),
("npx turbo run build test lint",{"package.json":"{\"scripts\":{\"build\":\"tsc\"}}"}),("rails generate model User name",{"app/models/user.rb":"HTTP.post('x')"}),("bundle exec rails console",{}),("bin/rails routes",{"bin/rails":"#!/usr/bin/env ruby\n"}),("mix phx.server",{}),("mix ecto.gen.migration add",{}),("mix credo",{}),("pre-commit run --all-files",{".pre-commit-config.yaml":"repos:\n- repo: x\n  hooks:\n  - id: ruff\n"}),
("git diff src/a.py",{"src/a.py":PY}),("wc -l a.py",{"a.py":PY}),("sed -n 1,5p a.py",{"a.py":PY}),("vim a.py",{"a.py":PY}),("npx prettier --check a.ts",{"a.ts":JS}),("npx @biomejs/biome format a.ts",{"a.ts":JS}),("mamba env update -f e.yml",{}),("npx knip",{}),("npx depcheck",{}),("npx jscodeshift -t t.js src/a.ts",{"t.js":"module.exports=1","src/a.ts":"x"}),("black a.py && isort a.py",{"a.py":PY}),("bandit a.py",{"a.py":PY}),("docker compose build",{}),("Rscript -e 'rmarkdown::render(\"a.Rmd\")'",{"a.Rmd":"```{r}\nsummary(cars)\n```"}),("quarto preview",{}),("python manage.py shell -c 'from shop.models import P; print(P.objects.count())'",{"manage.py":"","shop/models.py":"class P: pass"}),("python manage.py collectstatic --noinput",{"manage.py":""}),("node a.js",{"a.js":"import Fastify from 'fastify'\nimport axios from 'axios'\nconst server = Fastify()\nserver.post('/x', async () => 1)\n"}),("python a.py",{"a.py":"import requests\n@app.post('/hook')\ndef h(): return requests.get('https://a.example.com')\n"}),("make test",{"Makefile":"test:\n\tuv run pytest\nout:\n\ttwine upload x\n"}),("nx affected -t lint",{}),("dbt run",{}),("streamlit run a.py",{"a.py":OKPY}),("npx storybook dev",{}),("npx changeset add",{}),("composer install",{}),("vendor/bin/pint app/A.php",{"app/A.php":"<?php Http::post('https://a.example.com');"})]
def run(show=True):
    bad = []
    for want, cases in ((True, STOP), (False, PASS)):
        for c in cases:
            c, files = c if isinstance(c, tuple) else (c, {})
            with tempfile.TemporaryDirectory() as d:
                for p, t in files.items():
                    p = os.path.join(d, p); os.makedirs(os.path.dirname(p), exist_ok=True)
                    with open(p, "w") as f: f.write(t)
                try: why = sb.reasons({"tool_name": "Bash", "tool_input": {"command": c}, "cwd": d})[0]
                except Exception as e: why = [] if want else ["ERROR %r" % e]
            if bool(why) != want: bad.append(("ESCAPES" if want else "FALSE ALARM", c, why))
    if show:
        for b in bad: print(*b, sep=" · ")
        print("launchers: %d to stop, %d to pass, %d wrong" % (len(STOP), len(PASS), len(bad)))
    return bad
if __name__ == "__main__": run()
