"""Fixes that existing code can notice; the docs mark each of them as BREAKING."""

import typing as t
from collections.abc import Iterator

import pytest

from src.typedal import TypeDAL, TypedTable, relationship


@pytest.fixture
def docs(dal_sql: TypeDAL) -> Iterator[t.Any]:
    @dal_sql.define()
    class BreakDoc(TypedTable):
        owner: int
        status: str
        notes = relationship(list["BreakNote"], lambda doc, note: note.doc == doc.id, join="left")

    @dal_sql.define()
    class BreakNote(TypedTable):
        doc: BreakDoc
        text: str

    for owner, status in ((1, "draft"), (2, "public"), (2, "draft"), (1, "final")):
        BreakDoc.insert(owner=owner, status=status)
        BreakNote.insert(doc=1, text=status)
    dal_sql.commit()
    yield BreakDoc
    dal_sql.rollback()
    BreakNote.drop()
    BreakDoc.drop()
    dal_sql.commit()


def ids(rows: t.Any) -> list[int]:
    return sorted(row.id for row in rows)


# --- where() ---


def test_where_lambda_results(docs: t.Any) -> None:
    everything = [1, 2, 3, 4]
    assert ids(docs.where(lambda doc: None).collect()) == everything
    assert ids(docs.where(lambda doc: True).collect()) == everything
    assert ids(docs.where(lambda doc: False).collect()) == []
    assert docs.where(owner=1).where(lambda doc: False and doc.owner == 1).count() == 0
    # the arguments of one where() are alternatives
    assert ids(docs.where(lambda doc: False, lambda doc: doc.owner == 1).collect()) == [1, 4]
    assert ids(docs.where(lambda doc: None, lambda doc: doc.owner == 1).collect()) == [1, 4]
    # also with an argument for a joined table, which is called later
    joined = docs.join("notes")
    assert joined.where(lambda doc, notes: False).count() == 0
    assert ids(joined.where(lambda doc, notes: notes.text == "draft").collect()) == [1]

    # nothing is written for False either
    assert docs.where(lambda doc: False).delete() == docs.where(lambda doc: False).update(owner=3) == []
    assert docs.count() == 4


@pytest.mark.parametrize("value", ["", 0, [], {}, "id > 1", 1], ids=repr)
def test_where_lambda_refuses_other_results(docs: t.Any, value: t.Any) -> None:
    with pytest.raises(ValueError, match="Return None for no condition"):
        docs.where(lambda doc: value and value)
    with pytest.raises(ValueError, match="Return None for no condition"):
        docs.join("notes").where(lambda doc, notes: value).collect()


def test_raw_conditions_are_kept_together(docs: t.Any) -> None:
    db = docs._db
    raw = db.sql_expression("status = %s OR status = %s", "draft", "public", output_type="boolean")
    for builder in (
        docs.where(owner=1).where(raw),
        docs.where(raw).where(owner=1),
        docs.where(owner=1).where(lambda doc: raw),
        docs.where((docs.owner == 1) & raw),
        docs.where(raw & (docs.owner == 1)),
    ):
        assert ids(builder.collect()) == [1]
        assert builder.count() == 1
    assert ids(db((docs.owner == 1) & raw).select(docs.ALL)) == [1]
    assert ids(docs.where(raw).collect()) == [1, 2, 3]
    # | on an expression is the comma of an ORDER BY
    assert ids(docs.where(raw, docs.owner == 1).collect()) == [1, 2, 3, 4]
    assert ids(docs.where(lambda doc: raw, {"owner": 1}).collect()) == [1, 2, 3, 4]

    assert docs.where(owner=1).where(raw).update(status="draft") == [1]
    assert docs.where(owner=1).where(raw).delete() == [1]
    assert ids(docs.collect()) == [2, 3, 4]


@pytest.mark.parametrize("method", ["left", "inner"])
def test_raw_join_conditions_are_kept_together(docs: t.Any, method: t.Any) -> None:
    raw = docs._db.sql_expression("1 = 0 OR 1 = 1", output_type="boolean")
    builder = docs.join("notes", method=method, condition_and=lambda doc, note: raw)
    notes = {row.id: len(row.notes) for row in builder.collect()}
    assert notes == ({1: 4, 2: 0, 3: 0, 4: 0} if method == "left" else {1: 4})


# --- limited writes ---


def test_writes_respect_the_limit(docs: t.Any) -> None:
    newest = docs.where(docs.id > 0).select(limitby=(0, 2), orderby=~docs.id)
    assert ids(newest.collect()) == [3, 4]
    assert sorted(newest.update(owner=9)) == [3, 4]
    assert ids(docs.where(owner=9).collect()) == [3, 4]
    assert "3" in newest._delete() and "3" in newest._update(owner=8)

    assert docs.where(owner=9).select(limitby=(1, 5)).delete() == [4]
    assert docs.where(owner=9).select(limitby=(5, 9)).delete() == []
    batches = []
    while deleted := docs.where(docs.id > 0).select(limitby=(0, 2)).delete():
        batches.append(sorted(deleted))
    assert batches == [[1, 2], [3]]


def test_limited_writes_follow_the_joins(docs: t.Any) -> None:
    note = docs._db.break_note
    note.insert(doc=3, text="z")
    docs._db.commit()
    # only 1 and 3 have notes, and 3 has the last one
    for builder, expected in (
        (docs.join("notes", method="inner").select(limitby=(0, 1), orderby=~docs.id), [3]),
        (docs.join("notes").select(limitby=(0, 2), orderby=~docs.id), [3, 4]),
        (docs.join("notes", method="inner").select(limitby=(0, 1), orderby=~note.text), [3]),
        (docs.select(limitby=(0, 1), join=note.on(note.doc == docs.id), orderby=~docs.id), [3]),
    ):
        assert ids(builder.collect()) == expected
        assert sorted(builder.update(owner=5)) == expected
        assert ids(docs.where(owner=5).collect()) == expected
        docs._db.rollback()


def test_writes_refuse_grouped_builders(docs: t.Any) -> None:
    grouped = docs.select(groupby=docs.owner, having=docs.id.count() > 1)
    for write in (grouped.delete, grouped._delete, lambda: grouped.update(owner=1)):
        with pytest.raises(ValueError, match="can't be combined with groupby and having"):
            write()
    assert docs.count() == 4
