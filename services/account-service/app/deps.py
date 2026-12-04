"""FastAPI dependencies resolved from app.state (lets tests inject an engine and fake clients)."""
from typing import Iterator

from fastapi import Request
from sqlalchemy.orm import Session, sessionmaker

from app.clients import CustomerClient


def get_session_factory(request: Request) -> sessionmaker:
    return request.app.state.session_factory


def get_db(request: Request) -> Iterator[Session]:
    session = request.app.state.session_factory()
    try:
        yield session
    finally:
        session.close()


def get_customer_client(request: Request) -> CustomerClient:
    return request.app.state.customer_client
