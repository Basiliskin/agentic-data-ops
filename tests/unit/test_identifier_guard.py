import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "identifier_guard.py"
HOOK = REPO_ROOT / ".githooks" / "pre-commit"

_spec = importlib.util.spec_from_file_location("identifier_guard", SCRIPT)
assert _spec is not None and _spec.loader is not None
guard = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = guard
_spec.loader.exec_module(guard)

PUBLIC_IP = ".".join(["8"] * 4)
EC2_NAME = "ec2-" + "-".join(["3", "91", "20", "7"])
PRIVATE_DNS = "ip-" + "-".join(["172", "31", "5", "9"])
ACCOUNT_ID = "1234567890" + "12"
ENV_URL = "https://hc.example/" + "abcd1234" + "efgh"


def kinds(line: str) -> list[str]:
    return [kind for kind, _ in guard.scan_line(line)]


@pytest.mark.parametrize(
    ("line", "kind"),
    [
        (f"host {PUBLIC_IP}", "public-ipv4"),
        (f"(`{PUBLIC_IP}`)", "public-ipv4"),
        (f"[link](http://{PUBLIC_IP}:3000/)", "public-ipv4"),
        (f"ended at {PUBLIC_IP}.", "public-ipv4"),
        (f"bare {EC2_NAME} in prose", "ec2-hostname"),
        (f"{PRIVATE_DNS}.ec2.internal", "aws-private-dns"),
        (f"{EC2_NAME}.compute-1.amazonaws" + ".com", "aws-compute-hostname"),
        ("foo.compute" + ".internal", "aws-compute-hostname"),
        ("node.us-west-2.compute.amazonaws" + ".com", "aws-compute-hostname"),
        (f"account {ACCOUNT_ID}", "aws-account-id"),
        (f"arn:aws:iam::{ACCOUNT_ID}:role/x", "aws-account-id"),
        ("172.32.0." + "1", "public-ipv4"),
        ("172.15.0." + "1", "public-ipv4"),
    ],
)
def test_each_identifier_kind_is_caught(line: str, kind: str) -> None:
    assert kind in kinds(line)


@pytest.mark.parametrize(
    "line",
    [
        "127.0.0.1",
        "0.0.0.0",
        "10.1.2.3",
        "172.16.0.1",
        "172.20.0.5",
        "172.31.255.255",
        "192.168.1.1",
        "192.0.2.10",
        "198.51.100.7",
        "203.0.113.9",
        "v1.2.3.4",
        "version 2.10.0.1",
        "Version 2.10.0.1",
        "pkg==1.2.3.4",
        "pkg>=1.2.3.4",
        "1.2.300.4",
        "1.2.3.4.5",
        "release 0.7.0 on 3.12.1",
        "owner 099720109477",
        "owner 099720685477",
        "T" + "202612031200" + "Z",
        "build " + "1" * 14,
        "pi 3." + "1" * 12,
        r"\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}",
        r"\b[0-9]{12}\b",
        "ec2-N-N-N-N and ip-<d>-<d>-<d>-<d>",
        "*.compute.amazonaws.com and *.compute.internal",
        r"compute\.amazonaws\.com",
        "plain prose with no identifiers",
    ],
)
def test_allowlisted_and_descriptive_text_passes(line: str) -> None:
    assert kinds(line) == []


def test_scan_text_reports_path_line_and_masked_value() -> None:
    hits = guard.scan_text("docs/x.md", f"first\nsecond {PUBLIC_IP}\n")
    assert [(h.path, h.line, h.kind) for h in hits] == [("docs/x.md", 2, "public-ipv4")]
    assert PUBLIC_IP not in hits[0].report()
    assert hits[0].report().startswith("docs/x.md:2: public-ipv4")


def test_mask_never_shows_the_value() -> None:
    assert guard.mask(ENV_URL) == "ht…"
    assert guard.mask("ab") == "…"


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("docs/a.md", True),
        ("docs/roadmaps/x.json", True),
        ("NOTES.md", True),
        ("src/adops/templates/skill/SKILL.md", True),
        ("src/adops/x.json", False),
        ("docs/x.yml", False),
        ("scripts/x.py", False),
        ("site/index.html", True),
        ("site/replay/x.json", True),
        ("site/styles/base.css", True),
        ("site/replay/player.js", True),
        ("site/llms.txt", True),
        ("site/sitemap.xml", True),
        ("site/favicon.svg", True),
        ("site/assets/x.png", False),
        ("site/favicon.ico", False),
        ("_site/index.html", False),
        ("sites/index.html", False),
        ("docs/site/x.html", False),
    ],
)
def test_scan_scope(path: str, expected: bool) -> None:
    assert guard.in_scope(path) is expected


def test_parse_env_skips_trivial_values_and_unquotes() -> None:
    text = "\n".join(
        [
            "# comment",
            "DEBUG=true",
            "FLAG=False",
            "PORT=5432",
            "RATIO=0.75",
            "NAME=short",
            f"ADOPS_HEARTBEAT_URL={ENV_URL}",
            'export QUOTED="secretvalue123"',
            "SINGLE='anothersecret'",
            "no equals sign",
            "",
        ]
    )
    assert guard.parse_env(text) == {
        "ADOPS_HEARTBEAT_URL": ENV_URL,
        "QUOTED": "secretvalue123",
        "SINGLE": "anothersecret",
    }


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    git("init", "-q")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (tmp_path / ".gitignore").write_text(".env\n.venv/\n")
    (tmp_path / "docs").mkdir()
    return tmp_path


def git(*args: str) -> None:
    subprocess.run(["git", *args], check=True, capture_output=True)


def write(path: str, text: str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text)


def test_default_mode_scans_tracked_md_and_docs_json(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write("docs/x.json", f'{{"host": "{PUBLIC_IP}"}}\n')
    write("NOTES.md", f"host {PUBLIC_IP}\n")
    write("docs/untracked.md", f"host {PUBLIC_IP}\n")
    write("config.yml", f"host: {PUBLIC_IP}\n")
    git("add", "docs/x.json", "NOTES.md", "config.yml")

    assert guard.main([]) == 1
    out = capsys.readouterr().out
    assert "docs/x.json:1: public-ipv4" in out
    assert "NOTES.md:1: public-ipv4" in out
    assert "untracked" not in out
    assert "config.yml" not in out
    assert PUBLIC_IP not in out


def test_staged_site_file_with_a_public_ip_is_reported(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write("site/index.html", f"<p>host {PUBLIC_IP}</p>\n")
    write("_site/index.html", f"<p>host {PUBLIC_IP}</p>\n")
    git("add", "-f", "site/index.html", "_site/index.html")

    assert guard.main(["--staged"]) == 1
    out = capsys.readouterr().out
    assert "site/index.html:1: public-ipv4" in out
    assert "_site/" not in out
    assert PUBLIC_IP not in out


def test_default_mode_passes_clean_tree_and_skips_deleted_files(repo: Path) -> None:
    write("docs/a.md", "127.0.0.1\n")
    write("docs/gone.md", "text\n")
    git("add", "docs")
    Path("docs/gone.md").unlink()
    assert guard.main([]) == 0


def test_staged_mode_reads_the_index_not_the_working_tree(repo: Path) -> None:
    write("docs/x.md", f"host {PUBLIC_IP}\n")
    git("add", "docs/x.md")
    write("docs/x.md", "fixed only in the working tree\n")
    assert guard.main(["--staged"]) == 1

    write("docs/y.md", "clean\n")
    git("add", "docs/y.md")
    git("rm", "-q", "-f", "--cached", "docs/x.md")
    write("docs/y.md", f"host {PUBLIC_IP}\n")
    assert guard.main(["--staged"]) == 0


def test_staged_deletion_does_not_crash(repo: Path) -> None:
    write("docs/some.md", "clean\n")
    git("add", "docs/some.md")
    git("commit", "-q", "-m", "init")
    git("rm", "-q", "docs/some.md")
    assert guard.main(["--staged"]) == 0


def test_staged_mode_blocks_env_values_without_echoing_them(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write(".env", f"ADOPS_HEARTBEAT_URL={ENV_URL}\nDEBUG=true\nPORT=5432\nNAME=short\n")
    write("examples/demo/.env", 'NESTED="nestedsecret99"\n')
    write(".venv/lib/pkg/.env", "IGNORED=fromvirtualenv\n")
    write("docs/a.md", f"ping {ENV_URL}\n")
    write("docs/b.md", "nestedsecret99\n")
    write("docs/c.md", "true 5432 short fromvirtualenv\n")
    git("add", "docs")

    assert guard.main(["--staged"]) == 1
    captured = capsys.readouterr()
    assert "docs/a.md:1: env-value ADOPS_HEARTBEAT_URL" in captured.out
    assert "docs/b.md:1: env-value NESTED" in captured.out
    assert "docs/c.md" not in captured.out
    assert "abcd1234efgh" not in captured.out + captured.err
    assert "nestedsecret99" not in captured.out + captured.err


def test_default_mode_ignores_env_values(repo: Path) -> None:
    write(".env", f"ADOPS_HEARTBEAT_URL={ENV_URL}\n")
    write("docs/a.md", f"ping {ENV_URL}\n")
    git("add", "docs")
    assert guard.main([]) == 0


@pytest.mark.skipif(shutil.which("uv") is None, reason="the hook runs the guard through uv")
def test_pre_commit_hook_refuses_a_leaking_commit(repo: Path) -> None:
    (repo / "scripts").mkdir()
    shutil.copy(SCRIPT, repo / "scripts" / "identifier_guard.py")
    git("config", "core.hooksPath", str(HOOK.parent))
    write("docs/x.md", f"host {PUBLIC_IP}\n")
    git("add", "docs/x.md")

    refused = subprocess.run(["git", "commit", "-q", "-m", "leak"], capture_output=True, text=True)
    assert refused.returncode != 0
    assert PUBLIC_IP not in refused.stdout + refused.stderr

    write("docs/x.md", "clean\n")
    git("add", "docs/x.md")
    git("commit", "-q", "-m", "clean")


def test_current_tracked_tree_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(REPO_ROOT)
    assert guard.main([]) == 0
