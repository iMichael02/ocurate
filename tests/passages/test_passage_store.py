import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import StaticPool

from app.passages.passage import UnknownPassageError, build_default_passage, build_short_passage
from app.passages.passage_store import (
    CREATE_PASSAGES_TABLE,
    SEED_PASSAGES,
    StoredPassageError,
    get_passage,
    init_db,
    list_passages,
    wait_and_init_db,
)

# The store uses plain SQL that SQLite and MySQL share, so a real in-memory
# database exercises the statements instead of a mock that only records them.


@pytest.fixture
def engine():

    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    with engine.begin() as connection:
        connection.execute(text(CREATE_PASSAGES_TABLE))

    yield engine

    engine.dispose()


def store_row(engine, passage_id, text_lines):

    with engine.begin() as connection:
        connection.execute(
            text("INSERT INTO passages (id, text_lines) VALUES (:id, :text_lines)"),
            {"id": passage_id, "text_lines": text_lines},
        )


def stored(engine):

    with engine.connect() as connection:
        return {row.id: row.text_lines for row in connection.execute(text("SELECT id, text_lines FROM passages"))}


SEEDED = {
    "default": "\n".join(build_default_passage().lines),
    "short": "i can read this",
}


class FlakyEngine:
    """An engine whose `begin()` first fails like a database that is not up yet,
    or sneaks a row in just before a chosen call, like a second process."""

    def __init__(self, real, fail_times=0, before_call=None, insert=None):

        self.real = real
        self.fail_times = fail_times
        self.before_call = before_call
        self.insert = insert
        self.calls = 0

    def begin(self):

        self.calls += 1
        if self.calls <= self.fail_times:
            raise OperationalError("CREATE", {}, Exception("connection refused"))
        if self.calls == self.before_call:
            store_row(self.real, *self.insert)

        return self.real.begin()


def test_get_passage_builds_the_passage_from_the_stored_lines(engine):

    store_row(engine, "default", "ab\ncd")

    assert get_passage(engine, "default").lines == ["ab", "cd"]


def test_get_passage_returns_the_row_with_the_requested_id(engine):

    store_row(engine, "a", "ab")
    store_row(engine, "b", "cd")

    assert get_passage(engine, "b").lines == ["cd"]


def test_get_passage_rejects_an_unknown_id(engine):

    with pytest.raises(UnknownPassageError):
        get_passage(engine, "no-such-passage")


@pytest.mark.parametrize("text_lines", ["short\na longer line", "", "ab\n", "AB\ncd", "a-\ncd"])
def test_get_passage_reports_an_invalid_row(engine, text_lines):

    store_row(engine, "bad", text_lines)

    with pytest.raises(StoredPassageError) as raised:
        get_passage(engine, "bad")

    assert raised.value.passage_id == "bad"


def test_list_passages_summarises_every_row_by_id(engine):

    store_row(engine, "b", "xy")
    store_row(engine, "a", "ab\ncd")

    assert [item.id for item in list_passages(engine)] == ["a", "b"]


def test_list_passages_skips_an_invalid_row_instead_of_failing(engine):

    store_row(engine, "good", "ab")
    store_row(engine, "bad", "ab\nc")

    assert [item.id for item in list_passages(engine)] == ["good"]


def test_init_db_creates_the_table_and_seeds_every_passage():

    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})

    init_db(engine)

    assert stored(engine) == SEEDED


def test_init_db_brings_a_stale_seed_up_to_date_and_leaves_other_passages_alone(engine):

    store_row(engine, "default", "old\ntxt")
    store_row(engine, "mine", "ab")

    init_db(engine)

    assert stored(engine) == {**SEEDED, "mine": "ab"}


def test_init_db_can_run_twice(engine):

    init_db(engine)
    init_db(engine)

    assert stored(engine) == SEEDED


def test_init_db_tolerates_a_concurrent_insert(engine):

    # Another process inserts the first seed after our UPDATE found nothing and before our INSERT.
    racing = FlakyEngine(engine, before_call=3, insert=("default", SEEDED["default"]))

    init_db(racing)

    assert stored(engine) == SEEDED


def test_every_seed_is_a_valid_passage():

    for passage_id, build in SEED_PASSAGES.items():
        assert build().num_rows >= 1, passage_id

    assert build_short_passage().lines == ["i can read this"]


def test_wait_and_init_db_retries_until_the_database_answers(engine):

    sleeps = []

    wait_and_init_db(FlakyEngine(engine, fail_times=2), attempts=5, delay_seconds=2, sleep=sleeps.append)

    assert sleeps == [2, 2]
    assert stored(engine) == SEEDED


def test_wait_and_init_db_gives_up_after_the_last_attempt(engine):

    with pytest.raises(OperationalError):
        wait_and_init_db(FlakyEngine(engine, fail_times=99), attempts=3, delay_seconds=0, sleep=lambda _: None)
