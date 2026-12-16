"""Writing skills, the built-in knowledge and failure notes, and the knowledge
review queue is the principal's alone: a skill's text is a trusted instruction
in the principal's own turns, and the built-in knowledge and what the review
queue approves are what every turn retrieves (api.routes.skills,
api.routes.knowledge, api.routes.review, api.principal_gate). Reads stay
open."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from openexecutive.api.routes import knowledge as knowledge_route
from openexecutive.api.routes import review as review_route
from openexecutive.api.routes import skills as skills_route

from .principal_gate_support import CASES, app_client, call, make_roster

# Each write with input the route itself refuses once past the gate (a body
# that isn't an object, an unknown domain, a stubbed store), so the
# principal's calls below reach the route and still write nothing.
NOT_AN_OBJECT = "x"
ROUTES: list[tuple[str, str, Any, int]] = [
    ("POST", "/skills", NOT_AN_OBJECT, 422),
    ("PUT", "/skills/ask-first", NOT_AN_OBJECT, 422),
    ("DELETE", "/skills/ask-first", None, 200),
    ("POST", "/skills/ask-first/restore", None, 404),
    ("POST", "/knowledge/builtin", NOT_AN_OBJECT, 422),
    ("PUT", "/knowledge/builtin/sales/a.md", NOT_AN_OBJECT, 422),
    ("DELETE", "/knowledge/builtin/no-such-domain/a.md", None, 400),
    ("POST", "/knowledge/failures", NOT_AN_OBJECT, 422),
    ("PUT", "/knowledge/failures/sales/a.md", NOT_AN_OBJECT, 422),
    ("DELETE", "/knowledge/failures/no-such-domain/a.md", None, 400),
    ("PATCH", "/review/items/i1", NOT_AN_OBJECT, 422),
    ("POST", "/review/bulk-approve", NOT_AN_OBJECT, 422),
    ("POST", "/review/curate", NOT_AN_OBJECT, 422),
    ("POST", "/review/items/i1/annotations", NOT_AN_OBJECT, 422),
    ("PATCH", "/review/annotations/a1", NOT_AN_OBJECT, 422),
    ("DELETE", "/review/annotations/a1", None, 200),
]
# The real review store (make_roster points its DB at the test's own).
REAL_REVIEW_STORE = review_route._store
DETAILS = {
    "/skills": skills_route.PRINCIPAL_ONLY_DETAIL,
    "/knowledge": knowledge_route.PRINCIPAL_ONLY_DETAIL,
    "/review": review_route.PRINCIPAL_ONLY_DETAIL,
}


class _Store:
    """The review store, recording what reaches it."""

    def __init__(self, seen: list[str]) -> None:
        self.seen = seen

    def delete_annotation(self, annotation_id: str) -> None:
        self.seen.append(f"delete_annotation:{annotation_id}")


@pytest.fixture
def writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    make_roster(tmp_path, monkeypatch)
    seen: list[str] = []

    def _delete(name: str, **_kw: Any) -> str:
        seen.append(f"delete_skill:{name}")
        return "deleted"

    def _restore(name: str, **_kw: Any) -> Any:
        seen.append(f"restore_skill:{name}")
        raise skills_route.SkillNotFoundError(name)

    monkeypatch.setattr(skills_route, "delete_skill", _delete)
    monkeypatch.setattr(skills_route, "restore_skill", _restore)
    monkeypatch.setattr(skills_route, "_get_store", lambda _request: None)
    monkeypatch.setattr(review_route, "_store", lambda: _Store(seen))
    return seen


def _gated(router: Any) -> set[tuple[str, str]]:
    return {
        (m, r.path)
        for r in router.routes
        for m in getattr(r, "methods", set())
        if any(getattr(d.call, "__qualname__", "").startswith("principal_only")
               for d in r.dependant.dependencies)
    }


def test_every_write_route_is_gated_and_no_read_is() -> None:
    assert _gated(skills_route.router) == {
        ("POST", "/skills"), ("PUT", "/skills/{name}"), ("DELETE", "/skills/{name}"),
        ("POST", "/skills/{name}/restore"),
    }
    assert _gated(knowledge_route.router) == {
        ("POST", "/knowledge/builtin"), ("PUT", "/knowledge/builtin/{domain}/{filename}"),
        ("DELETE", "/knowledge/builtin/{domain}/{filename}"),
        ("POST", "/knowledge/failures"), ("PUT", "/knowledge/failures/{domain}/{filename}"),
        ("DELETE", "/knowledge/failures/{domain}/{filename}"),
    }
    assert _gated(review_route.router) == {
        ("PATCH", "/review/items/{item_id}"), ("POST", "/review/bulk-approve"),
        ("POST", "/review/curate"), ("POST", "/review/items/{item_id}/annotations"),
        ("PATCH", "/review/annotations/{annotation_id}"),
        ("DELETE", "/review/annotations/{annotation_id}"),
    }


@pytest.mark.parametrize(("signed", "who"), CASES)
def test_anyone_but_the_principal_is_refused(
    writes: list[str], monkeypatch: pytest.MonkeyPatch, signed: bool, who: str
) -> None:
    from openexecutive.api.demo_gate import DEMO_REFUSED

    client = app_client(monkeypatch, signed=signed)
    for method, path, body, _ in ROUTES:
        r = call(client, signed, who, method, path, body)
        assert r.status_code == 403, (method, path, r.text)
        prefix = "/" + path.split("/")[1]
        assert r.json()["detail"] in (DETAILS[prefix], DEMO_REFUSED), (method, path)
    assert writes == []


@pytest.mark.parametrize("signed", [False, True])
@pytest.mark.parametrize("who", ["principal", "operator"])
def test_the_principal_gets_past_the_gate(
    writes: list[str], monkeypatch: pytest.MonkeyPatch, signed: bool, who: str
) -> None:
    client = app_client(monkeypatch, signed=signed)
    for method, path, body, want in ROUTES:
        r = call(client, signed, who, method, path, body)
        assert r.status_code == want, (method, path, r.text)
    assert writes == [
        "delete_skill:ask-first", "restore_skill:ask-first", "delete_annotation:a1",
    ]


def test_reads_stay_open_to_a_teammate(
    writes: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from openexecutive.knowledge.review_store import ReviewStore
    from openexecutive.memory import episodic

    ReviewStore.initialize_db(episodic.DB_PATH)
    monkeypatch.setattr(review_route, "_store", REAL_REVIEW_STORE)
    client = app_client(monkeypatch, signed=True)
    for path in ("/review/stats", "/review/annotations"):
        r = call(client, True, "teammate", "GET", path)
        assert r.status_code == 200, (path, r.text)
