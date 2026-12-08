import datetime

from alembic import command
from sqlalchemy import Engine, select, text

from depot_trips_gtfs.database import FoiRequest, ReceivedMail, alembic_config, session_factory, upgrade

SENT = datetime.datetime(2026, 12, 2, 22, 57, tzinfo=datetime.UTC)


def migrate_to(engine: Engine, revision: str) -> None:
    with engine.begin() as connection:
        config = alembic_config()
        config.attributes["connection"] = connection
        command.upgrade(config, revision)


def test_the_mail_tables_move_into_their_schema_with_their_rows(postgres_engine: Engine) -> None:
    migrate_to(postgres_engine, "0003")
    with postgres_engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO foi_requests (token, first_day, last_day, created_at, sent_at) "
                "VALUES ('fxardt', '2026-12-03', '2027-01-01', :sent, :sent)"
            ),
            {"sent": SENT},
        )
        connection.execute(
            text(
                "INSERT INTO received_mail (s3_uri, received_at, request_id, attachment_names, verdict) "
                "VALUES ('s3://mail/inbox/1', :sent, 1, '{}', 'no_attachment')"
            ),
            {"sent": SENT},
        )

    upgrade(postgres_engine)

    with session_factory(postgres_engine)() as session:
        [request] = session.scalars(select(FoiRequest))
        [received] = session.scalars(select(ReceivedMail))
        assert (request.token, received.request_id) == ("fxardt", request.id)

        session.add(FoiRequest(token="next01", first_day=SENT.date(), last_day=SENT.date(), created_at=SENT))
        session.commit()
        assert [request.id for request in session.scalars(select(FoiRequest).order_by(FoiRequest.id))] == [1, 2]

    with postgres_engine.connect() as connection:
        public_tables = connection.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename")
        ).scalars()
        assert list(public_tables) == ["alembic_version", "error_episodes"]
