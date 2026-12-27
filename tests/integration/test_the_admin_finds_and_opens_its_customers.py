"""Finding a customer in the admin panel, and opening the one a row is about.

Two things an operator does a hundred times a day, and both were broken:

- The tickets list, the orders list and an order's page linked the customer as
  `/users/<telegram id>`, while the user page asks the API for a customer by
  their UUID. Every one of those links answered 422 and the page did not open.
- The user search missed `@username`, a full name, and - for most Persian
  names - the name itself: Telegram often stores ي and ك (Arabic) where an
  operator types ی and ک (Persian), and the two never matched.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from geekvpn.infrastructure.config.settings import get_settings
from geekvpn.infrastructure.persistence.base import Base
from geekvpn.infrastructure.persistence.models.identity import AdminModel, UserModel
from geekvpn.infrastructure.persistence.models.resellers import ResellerModel
from geekvpn.infrastructure.persistence.repositories.sync_directory import SyncUserDirectory
from geekvpn.infrastructure.persistence.repositories.user import SqlAlchemyUserRepository
from geekvpn.presentation.api.routers.admin_customers import customer_by_ref

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
SHOP = uuid.uuid4()
ALI = uuid.uuid4()
ALI_AT_SHOP = uuid.uuid4()
MARYAM = uuid.uuid4()


@pytest.fixture
def schema() -> Iterator[None]:
    engine = create_engine(
        get_settings().postgres.dsn(driver="postgresql+psycopg"), pool_pre_ping=True
    )
    try:
        with engine.connect() as probe:
            probe.execute(text("SELECT 1"))
    except OperationalError as exc:
        pytest.skip(f"no Postgres available: {exc.__class__.__name__}")
    with engine.begin() as connection:
        connection.execute(text("DROP SCHEMA public CASCADE"))
        connection.execute(text("CREATE SCHEMA public"))
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        admin = AdminModel(
            id=uuid.uuid4(), username="shop", password_hash="x", role="reseller", status="active"
        )
        db.add(admin)
        db.flush()
        db.add(ResellerModel(id=SHOP, admin_id=admin.id, name_fa="فروشگاه"))
        db.flush()
        # The reseller's row first, so a lookup that picks whatever comes
        # back last or first cannot pass by luck.
        db.add(_user(ALI_AT_SHOP, 7001, "ali_r", "علی", "رضایی", reseller=SHOP, days=1))
        db.add(_user(ALI, 7001, "ali_r", "علی", "رضایی", days=2))
        # Arabic yeh and kaf, as Telegram hands them over.
        db.add(_user(MARYAM, 7003, None, "مريم", "كريمي", preferred="مامان مريم", days=3))
        db.commit()
    yield
    engine.dispose()


def _user(
    user_id: uuid.UUID,
    telegram_id: int,
    username: str | None,
    first: str,
    last: str,
    *,
    reseller: uuid.UUID | None = None,
    preferred: str | None = None,
    days: int,
) -> UserModel:
    return UserModel(
        id=user_id,
        telegram_id=telegram_id,
        username=username,
        first_name=first,
        last_name=last,
        preferred_name=preferred,
        reseller_id=reseller,
        status="active",
        referral_code=f"R{user_id.hex[:8]}",
        language="fa",
        created_at=NOW - timedelta(days=days),
    )


@pytest.fixture
async def users(schema: None) -> AsyncIterator[SqlAlchemyUserRepository]:
    engine = create_async_engine(get_settings().postgres.dsn())
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        yield SqlAlchemyUserRepository(session)
    await engine.dispose()


async def _found(users: SqlAlchemyUserRepository, query: str) -> set[uuid.UUID]:
    found, total = await users.search(query=query)
    assert total == len(found)
    return {user.id for user in found}


# -- search ----------------------------------------------------------------------


@pytest.mark.parametrize("query", ["ali_r", "@ali_r", "ALI_R", " @ali_r "])
async def test_a_username_is_found_with_or_without_the_at(
    users: SqlAlchemyUserRepository, query: str
) -> None:
    assert await _found(users, query) == {ALI, ALI_AT_SHOP}


@pytest.mark.parametrize("query", ["7001", " 7001 ", "۷۰۰۱"])
async def test_a_telegram_id_is_found_however_it_is_typed(
    users: SqlAlchemyUserRepository, query: str
) -> None:
    assert await _found(users, query) == {ALI, ALI_AT_SHOP}


@pytest.mark.parametrize("query", ["علی رضایی", "رضایی علی", "علی  رضایی"])
async def test_a_full_name_is_found_in_either_order(
    users: SqlAlchemyUserRepository, query: str
) -> None:
    assert await _found(users, query) == {ALI, ALI_AT_SHOP}


@pytest.mark.parametrize("query", ["مریم", "کریمی", "مریم کریمی", "مريم"])
async def test_persian_and_arabic_yeh_and_kaf_find_each_other(
    users: SqlAlchemyUserRepository, query: str
) -> None:
    assert await _found(users, query) == {MARYAM}


async def test_the_name_a_customer_chose_for_themselves_is_searched_too(
    users: SqlAlchemyUserRepository,
) -> None:
    """The list shows it, so an operator searches for what they read there."""
    assert await _found(users, "مامان") == {MARYAM}


async def test_nothing_matches_nothing(users: SqlAlchemyUserRepository) -> None:
    assert await _found(users, "zzz-nobody") == set()


async def test_a_percent_sign_is_a_letter_not_a_wildcard(
    users: SqlAlchemyUserRepository,
) -> None:
    assert await _found(users, "%") == set()


# -- opening the customer a row is about ------------------------------------------


async def test_a_page_of_names_carries_each_customers_id(schema: None) -> None:
    """What the tickets and orders lists link with, instead of a Telegram id."""
    engine = create_engine(get_settings().postgres.dsn(driver="postgresql+psycopg"))
    with Session(engine) as db:
        people = SyncUserDirectory(db).by_telegram_ids([7001, 7003])
    engine.dispose()

    # The platform's own customer, not the reseller's, for a shared id.
    assert people[7001].customer_id == ALI
    assert people[7003].customer_id == MARYAM


async def test_the_async_lookup_agrees(users: SqlAlchemyUserRepository) -> None:
    people = await users.people_by_telegram_ids([7001])

    assert people[7001].customer_id == ALI


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        (str(ALI), ALI),
        (str(ALI_AT_SHOP), ALI_AT_SHOP),
        (ALI.hex, ALI),
        # An old link, or an id pasted from the bot: the platform's customer.
        ("7001", ALI),
        ("۷۰۰۳", MARYAM),
    ],
)
async def test_the_user_page_opens_from_a_uuid_or_a_telegram_id(
    users: SqlAlchemyUserRepository, ref: str, expected: uuid.UUID
) -> None:
    found = await customer_by_ref(users, ref)

    assert found is not None and found.id == expected


@pytest.mark.parametrize("ref", ["not-an-id", str(uuid.uuid4()), "999999"])
async def test_an_unknown_reference_finds_nobody(users: SqlAlchemyUserRepository, ref: str) -> None:
    assert await customer_by_ref(users, ref) is None
