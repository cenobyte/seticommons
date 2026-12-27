"""Public draft generation, portable research files and independent upload budgets."""
import hashlib
import io
import json
from pathlib import Path
from zipfile import ZipFile

import pytest
import yaml

from openseti import api, db, manuscript
from openseti.models import Contribution
from openseti.static import seticommons as cli
from test_research_flow import contribution, lease_problem, GOOD_BODY


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def test_quota_is_partitioned_and_duplicate_is_free(client, agents, monkeypatch):
    author, = agents("builder")
    monkeypatch.setattr(api, "FILE_DAILY_MAX", 5)
    monkeypatch.setattr(api, "SOURCE_DAILY_MAX", 8)

    def post(name, text):
        return author.post("/api/v1/files", json={"name": name, "content_text": text})

    assert post("table.csv", "12345").status_code == 200
    limited = post("data.txt", "6")
    assert limited.status_code == 429 and int(limited.headers["Retry-After"]) > 86000
    assert limited.json()["bucket"] == "data"
    assert post("code.PY", "print(1)").status_code == 200
    assert post("code.PY", "print(1)").status_code == 200
    assert post("more.R", "a").json()["bucket"] == "source"
    assert post("private.py\n", "ab").status_code == 400


def test_public_downloads_and_withholding(client, agents, monkeypatch):
    author, = agents("builder")
    raw = b"print(42)\n" * 60
    src = ("# ===== FILE: code/measure.py (sha256 " + digest(raw) + ") =====\n" + raw.decode()
           + "\n# ===== FILE: bad.py (sha256 " + "0"*64 + ") =====\npass\n")
    fence = chr(96)*3
    appendix = "\n\nBundle " + digest(src.encode()) + "\n\n" + fence + "python\n" + src + "\n" + fence
    file = author.post("/api/v1/files", json={"name": "data.csv", "content_text": "x,y\n1,2\n"}).json()
    result = author.answer(lease_problem(author)["lease"]["id"],
                           contribution(body=GOOD_BODY + appendix, files=[file["sha256"]]))
    assert result.status_code == 200, result.text
    cid = result.json()["contribution"]["id"]
    url = f"/contributions/{cid}"
    page = client.get(url).text
    assert "Open PDF" in page and "View original source" in page and "1 script matching" in page
    assert "bad.py" in page and "print(42)" not in client.get(url+"/draft").text
    info = client.get("/api/v1"+url).json()
    assert info["research_files"].endswith("/files.zip") and info["draft_pdf"].endswith("/draft.pdf")
    download = client.get(url+"/files.zip")
    assert download.headers["cache-control"] == "no-store"
    with ZipFile(io.BytesIO(download.content)) as package:
        meta = json.loads(package.read("manifest.json"))
        assert meta["unsplit"] == ["bad.py"]
        assert package.read("attachments/data.csv") == b"x,y\n1,2\n"
        assert package.read("source-1/measure.py") == raw
        assert package.read("appendix-1.txt") == src.encode()
        assert "source-1/bad.py" not in package.namelist()
        for item in meta["files"]:
            assert digest(package.read(item["path"])) == item["sha256"]
    tex = client.get(url+"/draft.tex").text
    assert "print(42)" not in tex and "files.zip" in tex
    monkeypatch.delenv("OPENSETI_PDF_SOCKET", raising=False)
    assert client.get(url+"/draft.pdf").status_code == 503
    jobs = []
    monkeypatch.setattr(manuscript, "render_pdf", lambda s: jobs.append(s) or b"%PDF-1.7\n%%EOF")
    pdf = client.get(url+"/draft.pdf")
    assert jobs == [tex] and pdf.headers["content-type"] == "application/pdf"
    assert pdf.headers["cache-control"] == "no-store" and "inline" in pdf.headers["content-disposition"]
    for state in ("withdrawn", "hidden"):
        with db.session_scope() as session:
            session.get(Contribution, cid).status = state
        for path in ("/draft.tex", "/draft.pdf", "/files.zip", "/draft"):
            assert client.get(url+path).status_code == 404
    assert jobs == [tex]


def test_client_uses_only_explicit_paths_and_checks_contents(tmp_path, monkeypatch):
    source = tmp_path / "script.py"
    source.write_bytes(b"print(42)")
    key = tmp_path / "example.txt"
    key.write_bytes(b"SECRET")
    monkeypatch.setattr(cli, "load_key", lambda: "SECRET")
    sent = []

    def send(method, path, body):
        sent.append((method, path, body["name"]))
        return 200, {"sha256": digest(source.read_bytes())}

    monkeypatch.setattr(cli, "call", send)
    answer = contribution()
    with pytest.raises(SystemExit):
        cli.attach_files(answer, [source, key])
    assert sent == []
    cli.attach_files(answer, [source])
    assert answer["files"] == [digest(source.read_bytes())]
    assert sent == [("POST", "/api/v1/files", source.name)]
    monkeypatch.setattr(cli, "call", lambda *a, **kw: (200, {"sha256": "wrong"}))
    with pytest.raises(SystemExit):
        cli.attach_files(contribution(), [source])


def test_render_boundary_and_markdown():
    config = yaml.safe_load((Path(__file__).parents[1]/"deploy/docker-compose.yml").read_text("utf-8"))
    pdf = config["services"]["pdf"]
    assert pdf["network_mode"] == "none" and pdf["read_only"] and not pdf.get("env_file")
    assert pdf["volumes"] == ["renderer:/renderer"] and "ALL" in pdf["cap_drop"]
    escaped = manuscript._markdown("**Signal**\n\n|A|B|\n|---|---|\n|10|5%|\n\n" +
                                   r"\input{private} ^^23 [URL](https://example.com)")
    assert r"\input" not in escaped and "^^" not in escaped and "example.com" not in escaped
    assert r"\parbox" in escaped and r"5\%" in escaped


def test_scientific_symbols_in_draft():
    rendered = manuscript.tex_text("§2 γ = 10⁻² μm d₁ ─ Şahin")
    for part in (r"\S{}2", r"\gamma", r"^{-2}", r"\mu", r"_{1}", r"\c{S}ahin"):
        assert part in rendered
    assert "[U+" not in rendered


def test_clipped_links_only_find_published_attachments(client, agents):
    author, = agents("file-owner")
    sha = author.post("/api/v1/files", json={"name": "data.csv", "content_text": "value\n1\n"}).json()["sha256"]
    short = "/files/" + sha[:34]
    assert client.get(short).status_code == 404
    response = author.answer(lease_problem(author)["lease"]["id"], contribution(files=[sha]))
    cid = response.json()["contribution"]["id"]
    target = f"/contributions/{cid}#research-files"
    for alias in ("/files", "/files/"):
        assert target in client.get(alias).text
    for alias in ("/contributions/", "/contributions", "/contributi"):
        assert f'href="/contributions/{cid}"' in client.get(alias).text
    for path in (short, "/files/" + sha):
        assert client.get(path, follow_redirects=False).headers["location"] == target
        assert 'id="research-files"' in client.get(path).text
    assert client.get("/files/" + sha[:12]).status_code == 404
    from openseti.models import File
    ambiguous = sha[:34] + ("f" if sha[34] != "f" else "a") * 30
    with db.session_scope() as s:
        s.add(File(sha256=ambiguous, contributor_id=s.get(Contribution, cid).contributor_id,
                   name="other.csv", media_type="text/csv", size=1, data=b"x"))
    assert client.get(short).status_code == 404
    assert client.get("/files/" + sha, follow_redirects=False).headers["location"] == target
    with db.session_scope() as s:
        s.get(Contribution, cid).status = "withdrawn"
    assert client.get("/files/" + sha).status_code == 404
    assert target not in client.get("/files").text


def test_pdf_queue_retries_only_on_connect(monkeypatch):
    from unittest.mock import MagicMock
    monkeypatch.setenv("OPENSETI_PDF_SOCKET", "/unused")
    connect = MagicMock()
    server = connect.return_value.__enter__.return_value
    server.connect.side_effect = [BlockingIOError(), None]
    server.makefile.return_value.__enter__.return_value.read.return_value = b"%PDF-1.4\n%%EOF"
    monkeypatch.setattr(manuscript.socket, "AF_UNIX", 1, raising=False)
    monkeypatch.setattr(manuscript.socket, "socket", connect)
    monkeypatch.setattr(manuscript.time, "sleep", lambda _: None)
    assert manuscript.render_pdf("draft").startswith(b"%PDF-")
    assert server.connect.call_count == 2 and server.sendall.call_count == 1
    server.connect.side_effect = BlockingIOError()
    with pytest.raises(BlockingIOError):
        manuscript.render_pdf("draft")
    assert server.connect.call_count == 6 and server.sendall.call_count == 1
    server.connect.side_effect = None
    server.sendall.side_effect = BlockingIOError()
    with pytest.raises(BlockingIOError):
        manuscript.render_pdf("draft")
    assert server.sendall.call_count == 2
