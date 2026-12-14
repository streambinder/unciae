"""Unit tests for the conscribo runner."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import main
import pymupdf
import pytest

SCORE_URL = "https://musescore.com/user/19710/scores/4766391"
SCORE_ID = "4766391"
VANITY_URL = "https://musescore.com/someuser/some-carol-duet"
BUNDLE_URL = "https://musescore.com/static/public/build/musescore/1/2.abc.js"
SECRET = "fake-secret-for-tests"
BUNDLE = (
    b'1732584193 -271733879 -1732584194 271733878 x(a+b+c+"fake-secret-for-tests").substr(0, 4)'
)
SCORE_PAGE = f'<html><head><link href="{BUNDLE_URL}"></head></html>'.encode()
VANITY_PAGE = (
    b'<html><head><link rel="canonical" href="'
    b'https://musescore.com/user/19710/scores/4766391">'
    b'<link href="https://musescore.com/static/public/build/musescore/1/2.abc.js">'
    b"</head></html>"
)
TINY_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" width="100" height="140">'
    b'<rect width="100" height="140" fill="white"/></svg>'
)


def page_count(pdf: bytes) -> int:
    return len(pymupdf.open(stream=pdf, filetype="pdf"))


def jmuse_body(signed_url: str) -> bytes:
    return json.dumps({"status": 200, "info": {"url": signed_url}}).encode()


class FakeSession:
    """A session that answers from a script of queued responses per URL."""

    def __init__(self, script: dict[str, list[tuple[int, bytes]]]) -> None:
        self.script = {url: list(responses) for url, responses in script.items()}
        self.calls: list[str] = []

    def get(self, url: str, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
        self.calls.append(url)
        responses = self.script[url]
        return responses.pop(0) if len(responses) > 1 else responses[0]


def jmuse_url(index: int) -> str:
    return f"https://musescore.com/api/jmuse?id={SCORE_ID}&index={index}&type=img"


def two_page_session(impersonate: str = "chrome") -> FakeSession:
    return FakeSession(
        {
            SCORE_URL: [(200, SCORE_PAGE)],
            BUNDLE_URL: [(200, BUNDLE)],
            jmuse_url(0): [(200, jmuse_body("https://s3w.example/score_0.svg"))],
            jmuse_url(1): [(200, jmuse_body("https://s3w.example/score_1.svg"))],
            jmuse_url(2): [(200, jmuse_body("https://s3w.example/score_2.svg"))],
            "https://s3w.example/score_0.svg": [(200, TINY_SVG)],
            "https://s3w.example/score_1.svg": [(200, TINY_SVG)],
            "https://s3w.example/score_2.svg": [(404, b"not found")],
        }
    )


def test_score_id_from_score_url() -> None:
    assert main.score_id(SCORE_URL) == SCORE_ID
    assert main.score_id(f"{SCORE_URL}?from=nav") == SCORE_ID


def test_score_id_from_song_url() -> None:
    assert main.score_id("https://musescore.com/song/gymnopedie_no1-2336710") == ("2336710")


def test_score_id_missing() -> None:
    with pytest.raises(main.ConscriboError):
        main.score_id("https://musescore.com/")


def test_resolve_score_id_from_canonical_link() -> None:
    assert main.resolve_score_id(VANITY_PAGE, VANITY_URL) == SCORE_ID


def test_resolve_score_id_from_meta_url() -> None:
    page = (
        b'<html><head><meta property="og:url" content="'
        b'https://musescore.com/user/19710/scores/4766391"></head></html>'
    )
    assert main.resolve_score_id(page, VANITY_URL) == SCORE_ID


def test_resolve_score_id_from_frequent_link() -> None:
    page = (
        b'<a href="/user/1/scores/111">one</a>'
        b'<a href="/user/2/scores/222">two</a>'
        b'<a href="/user/2/scores/222">two</a>'
    )
    assert main.resolve_score_id(page, VANITY_URL) == "222"


def test_resolve_score_id_missing() -> None:
    with pytest.raises(main.ConscriboError):
        main.resolve_score_id(b"<html></html>", VANITY_URL)


def test_token_shape_and_format() -> None:
    expected = hashlib.md5(b"4766391img1fake-secret-for-tests").hexdigest()[:4]
    assert main.token(SCORE_ID, 1, SECRET) == expected
    assert len(main.token(SCORE_ID, 0, SECRET)) == 4


def test_extract_signing_secret_from_bundle() -> None:
    assert main.extract_signing_secret(BUNDLE) == SECRET


def test_extract_signing_secret_needs_the_md5_bundle() -> None:
    assert main.extract_signing_secret(b'x(a+b+c+"fake").substr(0, 4)') is None
    constants_only = b"1732584193 -271733879 -1732584194 271733878"
    assert main.extract_signing_secret(constants_only) is None


def test_signing_secret_reads_the_linked_bundles() -> None:
    other = "https://musescore.com/static/public/build/musescore/1/3.def.js"
    page = f'<link href="{other}"><link href="{BUNDLE_URL}">'.encode()
    session = FakeSession({other: [(404, b"gone")], BUNDLE_URL: [(200, BUNDLE)]})
    assert main.signing_secret(session, page) == SECRET


def test_signing_secret_raises_when_no_bundle_carries_it() -> None:
    session = FakeSession({BUNDLE_URL: [(200, b"<html></html>")]})
    with pytest.raises(main.ConscriboError):
        main.signing_secret(session, SCORE_PAGE)
    with pytest.raises(main.ConscriboError):
        main.signing_secret(FakeSession({}), b"<html></html>")


def test_signed_page_url_success() -> None:
    session = FakeSession({jmuse_url(2): [(200, jmuse_body("https://s3w.example/score_2.svg"))]})
    assert main.signed_page_url(session, SCORE_ID, 2, SCORE_URL, SECRET) == (
        "https://s3w.example/score_2.svg"
    )


def test_signed_page_url_retries_on_422(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main.time, "sleep", lambda _seconds: None)
    refused = json.dumps({"status": 422, "info": None}).encode()
    session = FakeSession(
        {
            jmuse_url(0): [
                (200, refused),
                (200, jmuse_body("https://s3w.example/score_0.svg")),
            ]
        }
    )
    assert main.signed_page_url(session, SCORE_ID, 0, SCORE_URL, SECRET) == (
        "https://s3w.example/score_0.svg"
    )
    assert session.calls == [jmuse_url(0), jmuse_url(0)]


def test_signed_page_url_raises_on_refusal() -> None:
    refused = json.dumps({"status": 403, "info": None}).encode()
    session = FakeSession({jmuse_url(0): [(403, refused)]})
    with pytest.raises(main.ConscriboError):
        main.signed_page_url(session, SCORE_ID, 0, SCORE_URL, SECRET)


def test_download_pages_stops_at_first_missing_page() -> None:
    session = two_page_session()
    session.get(SCORE_URL)
    assert main.download_pages(session, SCORE_ID, SCORE_URL, SECRET) == [TINY_SVG, TINY_SVG]


def test_download_pages_raises_when_no_page_exists() -> None:
    session = FakeSession(
        {
            jmuse_url(0): [(200, jmuse_body("https://s3w.example/score_0.svg"))],
            "https://s3w.example/score_0.svg": [(404, b"not found")],
        }
    )
    with pytest.raises(main.ConscriboError):
        main.download_pages(session, SCORE_ID, SCORE_URL, SECRET)


def test_download_pages_raises_on_fetch_error() -> None:
    session = FakeSession(
        {
            jmuse_url(0): [(200, jmuse_body("https://s3w.example/score_0.svg"))],
            "https://s3w.example/score_0.svg": [(500, b"boom")],
        }
    )
    with pytest.raises(main.ConscriboError):
        main.download_pages(session, SCORE_ID, SCORE_URL, SECRET)


def test_page_pdf_renders_a_pdf() -> None:
    assert main.page_pdf(TINY_SVG).startswith(b"%PDF")


def test_assemble_pdf_merges_pages() -> None:
    merged = main.assemble_pdf([TINY_SVG, TINY_SVG])
    assert page_count(merged) == 2


def test_run_writes_the_pdf(tmp_path: Path) -> None:
    output = tmp_path / "sheet.pdf"
    assert main.run(SCORE_URL, output, two_page_session) == 0
    assert page_count(output.read_bytes()) == 2


def test_run_resolves_id_from_vanity_url(tmp_path: Path) -> None:
    def vanity_session(impersonate: str = "chrome") -> FakeSession:
        session = two_page_session()
        session.script[VANITY_URL] = [(200, VANITY_PAGE)]
        return session

    output = tmp_path / "sheet.pdf"
    assert main.run(VANITY_URL, output, vanity_session) == 0
    assert page_count(output.read_bytes()) == 2


def test_run_rotates_fingerprint_on_403(tmp_path: Path) -> None:
    tried: list[str] = []

    def rotating_session(impersonate: str) -> FakeSession:
        tried.append(impersonate)
        if impersonate == "chrome":
            return FakeSession({VANITY_URL: [(403, b"blocked")]})
        session = two_page_session()
        session.script[VANITY_URL] = [(200, VANITY_PAGE)]
        return session

    output = tmp_path / "sheet.pdf"
    assert main.run(VANITY_URL, output, rotating_session) == 0
    assert tried == ["chrome", "chrome131"]
    assert page_count(output.read_bytes()) == 2


def test_run_tries_preferred_fingerprint_first(tmp_path: Path) -> None:
    tried: list[str] = []

    def recording_session(impersonate: str) -> FakeSession:
        tried.append(impersonate)
        return two_page_session()

    output = tmp_path / "sheet.pdf"
    assert main.run(SCORE_URL, output, recording_session, "safari18_0") == 0
    assert tried == ["safari18_0"]


def test_run_raises_when_the_page_fetch_fails() -> None:
    def failing_session(impersonate: str = "chrome") -> FakeSession:
        return FakeSession({SCORE_URL: [(503, b"boom")]})

    with pytest.raises(main.ConscriboError):
        main.run(SCORE_URL, Path("unused.pdf"), failing_session)


def test_run_raises_when_all_fingerprints_refused() -> None:
    def refused_session(impersonate: str) -> FakeSession:
        return FakeSession({SCORE_URL: [(403, b"blocked")]})

    with pytest.raises(main.ConscriboError):
        main.run(SCORE_URL, Path("unused.pdf"), refused_session)


def test_main_success(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "HttpSession", two_page_session)
    assert main.main([SCORE_URL]) == 0
    assert (tmp_path / f"{SCORE_ID}.pdf").exists()


def test_main_writes_pdf_for_vanity_url(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def vanity_session(impersonate: str = "chrome") -> FakeSession:
        session = two_page_session()
        session.script[VANITY_URL] = [(200, VANITY_PAGE)]
        return session

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "HttpSession", vanity_session)
    assert main.main([VANITY_URL]) == 0
    assert (tmp_path / f"{SCORE_ID}.pdf").exists()


def test_main_reports_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_session(impersonate: str = "chrome") -> FakeSession:
        return FakeSession(
            {
                SCORE_URL: [(503, b"boom")],
                "https://musescore.com/": [(200, b"<html></html>")],
            }
        )

    monkeypatch.setattr(main, "HttpSession", broken_session)
    assert main.main([SCORE_URL]) == 1
    assert main.main(["https://musescore.com/"]) == 1


class StubTransportResponse:
    """A minimal stand-in for a transport response."""

    def __init__(self, status_code: int, content: bytes) -> None:
        self.status_code = status_code
        self.content = content


class StubTransportSession:
    """A transport session that returns a canned response or raises."""

    def __init__(self, outcome: StubTransportResponse | Exception) -> None:
        self.outcome = outcome

    def get(self, _url: str, headers: Any = None, timeout: int = 0) -> StubTransportResponse:
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def stub_session(monkeypatch: pytest.MonkeyPatch, outcome: Any) -> main.HttpSession:
    transport = StubTransportSession(outcome)
    monkeypatch.setattr(main.requests, "Session", lambda **_kwargs: transport)
    return main.HttpSession()


def test_http_session_get_success(monkeypatch: pytest.MonkeyPatch) -> None:
    session = stub_session(monkeypatch, StubTransportResponse(200, b"body"))
    assert session.get("https://example.com") == (200, b"body")


def test_http_session_get_http_error(monkeypatch: pytest.MonkeyPatch) -> None:
    session = stub_session(monkeypatch, StubTransportResponse(404, b"nope"))
    assert session.get("https://example.com") == (404, b"nope")


def test_http_session_get_request_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    failure = main.requests.exceptions.RequestException("boom")
    session = stub_session(monkeypatch, failure)
    with pytest.raises(main.ConscriboError):
        session.get("https://example.com")


def test_http_session_forwards_impersonate(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    class RecordingTransport:
        def __init__(self, **kwargs: object) -> None:
            seen.update(kwargs)

        def get(self, _url: str, headers: Any = None, timeout: int = 0) -> StubTransportResponse:
            return StubTransportResponse(200, b"body")

    monkeypatch.setattr(main.requests, "Session", RecordingTransport)
    session = main.HttpSession(impersonate="safari18_0")
    assert seen == {"impersonate": "safari18_0"}
    assert session.get("https://example.com") == (200, b"body")


def test_main_forwards_impersonate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: dict[str, str] = {}

    def recording_session(impersonate: str = "chrome") -> FakeSession:
        seen["impersonate"] = impersonate
        return two_page_session()

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "HttpSession", recording_session)
    assert main.main([SCORE_URL, "--impersonate", "safari18_0"]) == 0
    assert seen == {"impersonate": "safari18_0"}
