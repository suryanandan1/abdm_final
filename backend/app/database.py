"""
Database setup for the whole backend.

Other files import these five things from here:
    engine       -> the connection to the database
    is_sqlite    -> True when we use SQLite (the default), False for PostgreSQL etc.
    SessionLocal -> creates a "session" (a conversation with the database)
    Base         -> parent class of every table in models.py
    get_db       -> gives each API request its own session and closes it afterwards
"""
from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import settings


# 1. Which database are we using?
#    The address comes from DATABASE_URL in .env.
#    Default: the SQLite file database/hospital.db
DATABASE_URL = settings.database_url
is_sqlite = DATABASE_URL.startswith("sqlite")


# 2. Create the engine (the connection to the database).
#    SQLite normally allows only the thread that opened it to use it.
#    FastAPI uses many threads, so for SQLite we switch that check off.
if is_sqlite:
    engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})
else:
    engine = create_engine(DATABASE_URL)


# 3. SQLite does not check foreign keys unless we ask it to.
#    This function runs every time a new connection is opened and turns the check on,
#    so e.g. a prescription can never point to a patient that does not exist.
def turn_on_foreign_keys(connection, connection_record):
    connection.execute("PRAGMA foreign_keys=ON")


if is_sqlite:
    event.listen(engine, "connect", turn_on_foreign_keys)


# 4. SessionLocal() gives us a new session.
#    autoflush=False        -> nothing is sent to the database until we say so
#    expire_on_commit=False -> objects can still be read after db.commit()
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


# 5. Every table class in models.py inherits from Base.
class Base(DeclarativeBase):
    pass


# 6. Used in API routes like:  def list_patients(db: Session = Depends(get_db))
#    FastAPI opens a session for the request, hands it to the route,
#    and the "finally" part closes it when the request is finished (even after an error).
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
