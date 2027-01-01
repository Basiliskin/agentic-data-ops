import importlib.util
import posixpath
import re
import shlex
import sys
from functools import cache
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest
import typer

from adops.interface import cli

REPO_ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "build_site", REPO_ROOT / "scripts" / "build_site.py"
)
assert _spec is not None and _spec.loader is not None
site = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = site
_spec.loader.exec_module(site)

PLAYBOOKS = sorted(f"docs/playbooks/{p.name}" for p in REPO_ROOT.glob("docs/playbooks/*.md"))
MARKDOWN = ["README.md", *PLAYBOOKS, "site/llms-summary.md"]
HTML = ["site/index.html", "site/templates/doc.html"]
TEMPLATES = REPO_ROOT / "src" / "adops" / "templates" / "github" / "workflows"
WORKFLOW_NAMES = {
    re.search(r"^name: (.+)$", p.read_text(), re.M).group(1) for p in TEMPLATES.glob("*.yml")
}

REPO_URL = site.GITHUB_BLOB.removesuffix("/blob/main/")
OUR_URL = re.compile(
    r"(https?:)?//(www\.)?(github|raw\.githubusercontent)\.com/Basiliskin/agentic-data-ops(?![\w-])",
    re.I,
)
CI_URL = re.compile(re.escape(REPO_URL) + r"/actions/workflows/([\w.-]+?)(/badge\.svg)?")
PLACEHOLDER = re.compile(r"<\w[^<>]*>")
SEPARATORS = set(";|&>()")
ADOPS_WORD = re.compile(r"(?<![\w./-])adops(?![\w./=-])")


def read(name):
    return (REPO_ROOT / name).read_text(encoding="utf-8")


def anchors(markdown):
    collector = site.LinkCollector()
    collector.feed(site.Renderer({}).render("page.md", "page.html", markdown)[1])
    return collector.ids


@cache
def anchors_in(name):
    return anchors(read(name)) if name.endswith(".md") else set()


def markdown_links(text):
    for block in site.Renderer({}).md.parse(text):
        for token in block.children or []:
            target = token.attrGet("href") or token.attrGet("src")
            if target:
                yield block.map[0] + 1, unquote(target)


def html_links(text):
    collector = site.LinkCollector()
    collector.feed(text)
    for link in collector.links:
        if OUR_URL.match(link):
            yield text[: text.find(link)].count("\n") + 1, link


def links(name, text):
    return list(html_links(text) if name.endswith(".html") else markdown_links(text))


def link_fault(name, text, link):
    path, _, anchor = link.partition("#")
    if path in {REPO_URL, REPO_URL + "/"}:
        target = "README.md"
    elif path.startswith((site.GITHUB_BLOB, site.GITHUB_RAW)):
        target = path.removeprefix(site.GITHUB_BLOB).removeprefix(site.GITHUB_RAW)
    elif workflow := CI_URL.fullmatch(path):
        target = f".github/workflows/{workflow.group(1)}"
    elif OUR_URL.match(path):
        return "unknown form of a link to this repo"
    elif urlsplit(path).scheme or path.startswith("//"):
        return None
    else:
        target = posixpath.normpath(posixpath.join(posixpath.dirname(name), path)) if path else name
    if target.startswith(("../", "/")):
        return "leaves the repo"
    if not (REPO_ROOT / target).exists():
        return f"no file {target}"
    if anchor and anchor not in (anchors(text) if target == name else anchors_in(target)):
        return f"no heading #{anchor} in {target}"
    return None


def link_problems(name, text):
    found = ((line, link, link_fault(name, text, link)) for line, link in links(name, text))
    return [f"{name}:{line}: {link}: {fault}" for line, link, fault in found if fault]


def code(text):
    """Yield (line number, kind, code) for inline code and for each line of a shell block."""
    for block in site.Renderer({}).md.parse(text):
        if block.type == "fence" and block.info.split()[:1] in (["sh"], ["bash"]):
            for line in re.sub(r"\\\n", " ", block.content).splitlines():
                yield block.map[0] + 1, "block", line
        for token in block.children or []:
            content = " ".join(token.content.split())
            if token.type == "code_inline" and content not in WORKFLOW_NAMES:
                yield block.map[0] + 1, "inline", content


def adops_calls(line):
    """Return the words after each `adops` that is run; raise ValueError if it cannot be split."""
    lexer = shlex.shlex(
        PLACEHOLDER.sub("PLACEHOLDER", line), posix=True, punctuation_chars="".join(SEPARATORS)
    )
    lexer.whitespace_split = True
    commands = [[]]
    for word in lexer:
        if word and set(word) <= SEPARATORS:
            commands.append([])
        else:
            commands[-1].append(word)
    calls = []
    for words in commands:
        if "adops" in words and "install" not in words[: words.index("adops")]:
            calls.append(words[words.index("adops") + 1 :])
    return [call for call in calls if call]


def call_fault(words):
    command = root = typer.main.get_command(cli.app)
    for word in words:
        if word.startswith("-"):
            known = {o for p in command.params for o in [*p.opts, *p.secondary_opts]} | {"--help"}
            if word.partition("=")[0] not in known:
                return f"unknown option {word}"
        elif command is root:
            if word not in root.commands:
                return f"unknown command {word}"
            command = root.commands[word]
    return None


def commands(text):
    for number, kind, line in code(text):
        if ADOPS_WORD.search(line):
            try:
                for words in adops_calls(line):
                    yield number, kind, line, call_fault(words)
            except ValueError as error:
                yield number, kind, line, f"cannot be read: {error}"


def command_problems(name, text):
    return [f"{name}:{n}: {line.strip()}: {fault}" for n, _, line, fault in commands(text) if fault]


@pytest.mark.parametrize("name", MARKDOWN + HTML)
def test_links_to_this_repo_work(name):
    assert link_problems(name, read(name)) == []


@pytest.mark.parametrize("name", ["README.md", *PLAYBOOKS])
def test_documented_adops_commands_exist(name):
    assert command_problems(name, read(name)) == []


@pytest.mark.parametrize("names", [["README.md"], PLAYBOOKS], ids=["README", "playbooks"])
def test_links_and_commands_are_found_in_markdown(names):
    assert any(links(name, read(name)) for name in names)
    assert {kind for name in names for _, kind, _, _ in commands(read(name))} == {"inline", "block"}


@pytest.mark.parametrize("name", HTML)
def test_links_are_found_in_html(name):
    assert links(name, read(name))


PLAYBOOK = "docs/playbooks/upgrade-a-server.md"
BLOB = site.GITHUB_BLOB


@pytest.mark.parametrize(
    ("name", "link", "fault"),
    [
        ("README.md", "#no-such", "no heading #no-such in README.md"),
        (PLAYBOOK, f"{REPO_URL}#no-such", "no heading #no-such in README.md"),
        ("site/index.html", f"{REPO_URL}#no-such", "no heading #no-such in README.md"),
        ("README.md", f"{PLAYBOOK}#no-such", f"no heading #no-such in {PLAYBOOK}"),
        ("README.md", f"{BLOB}{PLAYBOOK}#no-such", f"no heading #no-such in {PLAYBOOK}"),
        (PLAYBOOK, "no-such.md", "no file docs/playbooks/no-such.md"),
        ("README.md", f"{BLOB}no-such.md", "no file no-such.md"),
        ("README.md", f"{site.GITHUB_RAW}no-such.png", "no file no-such.png"),
        ("README.md", f"{REPO_URL}/actions/workflows/no-such.yml", "no file .github/workflows/no"),
        ("README.md", f"{REPO_URL}/tree/main/docs", "unknown form"),
        ("README.md", f"{REPO_URL}.git", "unknown form"),
        ("README.md", "../other/file.md", "leaves the repo"),
    ],
)
def test_reports_a_broken_link(name, link, fault):
    text = f'<a href="{link}">x</a>' if name.endswith(".html") else f"# Title\n\n[x]({link})\n"
    [problem] = link_problems(name, text)
    assert problem.startswith(f"{name}:") and f"{link}: {fault}" in problem


def test_accepts_repeated_headings_and_other_sites():
    text = "# A\n\n## Same\n\n## Same\n\n[x](#same-1) [y](docs/adr/) [z](https://example.com/#no)\n"
    assert link_problems("README.md", text) == []


INLINE, BLOCK = "Use `{}` now.\n", "```sh\n{}\n```\n"


@pytest.mark.parametrize("layout", [INLINE, BLOCK], ids=["inline", "block"])
@pytest.mark.parametrize(
    ("command", "fault"),
    [
        ("adops no-such", "unknown command no-such"),
        ("adops run --no-such", "unknown option --no-such"),
        ("adops validate --delete", "unknown option --delete"),
        ("adops run shop --no-such=1", "unknown option --no-such"),
        ("adops prod --x", "unknown command prod"),
        ("adops drop-branch <branch> --no-such", "unknown option --no-such"),
        ("docker compose run --rm adops run --no-such", "unknown option --no-such"),
        ("uv run adops run --no-such", "unknown option --no-such"),
        ("cd x && adops run --no-such", "unknown option --no-such"),
        ("cd x;adops no-such", "unknown command no-such"),
        ("adops run 'shop", "cannot be read"),
    ],
)
def test_reports_a_wrong_command(layout, command, fault):
    [problem] = command_problems("README.md", layout.format(command))
    assert problem.startswith("README.md:") and f"{command}: {fault}" in problem


@pytest.mark.parametrize("command", ["adops run \\\n  --no-such", "adops run --no-such # note"])
def test_reports_a_wrong_command_in_a_longer_block(command):
    [problem] = command_problems("README.md", BLOCK.format(command))
    assert "adops run" in problem and "unknown option --no-such" in problem


@pytest.mark.parametrize(
    "command",
    [
        "adops", "adops --version", "adops run --help", "adops drop-branch <branch>",
        "adops validate  # --no-such", "uv tool install adops", "pip install --upgrade adops",
    ],
)  # fmt: skip
def test_accepts_valid_forms(command):
    assert command_problems("README.md", BLOCK.format(command)) == []


def test_accepts_a_workflow_name_only_as_inline_code():
    assert {"adops stage", "adops prod", "adops pull request"} <= WORKFLOW_NAMES
    for name in WORKFLOW_NAMES:
        assert command_problems("README.md", INLINE.format(name)) == []
    assert command_problems("README.md", BLOCK.format("adops stage"))
