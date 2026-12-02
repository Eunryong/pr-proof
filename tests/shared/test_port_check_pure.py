"""웹훅을 넘겨받는 주소에 답한 것이 이 서버인지 가르기 (pr-proof#137)."""

import json

from app.shared import port_check_pure as port_check


def _body(**data: object) -> bytes:
    return json.dumps(data).encode()


def test_own_answer_is_self() -> None:
    assert port_check.judge(_body(**port_check.health_body("abcd1234")), "abcd1234") == "self"


def test_no_answer_is_none() -> None:
    assert port_check.judge(None, "abcd1234") == "none"


def test_other_program_or_other_server_is_other() -> None:
    """`python -m http.server`의 404 쪽글, 빈 답, JSON이 아닌 것, 다른 서버의 pr-proof, 옛 판의
    pr-proof(id 없음)는 모두 이 서버가 아니다."""
    for body in (b"<html>Error response 404</html>", b"", b"[1]", b"not json",
                 _body(status="ok", server="ffff0000"), _body(status="ok"),
                 _body(status="down", server="abcd1234")):  # fmt: skip
        assert port_check.judge(body, "abcd1234") == "other", body


def test_without_own_id_any_pr_proof_answer_is_self() -> None:
    assert port_check.judge(_body(status="ok", server="ffff0000"), None) == "self"
    assert port_check.judge(b"<html></html>", None) == "other"


def test_is_pr_proof_ignores_which_server() -> None:
    assert port_check.is_pr_proof(_body(status="ok"))
    assert port_check.is_pr_proof(_body(status="ok", server="ffff0000"))
    assert not port_check.is_pr_proof(None)
    assert not port_check.is_pr_proof(b"")
    assert not port_check.is_pr_proof(b'"ok"')


def test_texts_name_the_address_and_what_to_do() -> None:
    text = port_check.taken_text(8765)
    assert "localhost:8765" in text and "lsof -nP -iTCP:8765 -sTCP:LISTEN" in text
    assert port_check.check_line("self", 8765) == "웹훅 받는 주소 localhost:8765: 이 서버가 받음"
    assert "답이 없음" in port_check.check_line("none", 8765)
    assert port_check.check_line("other", 8765) == text.removeprefix("pr-proof: ")
