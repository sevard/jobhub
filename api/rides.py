from datetime import datetime
from typing import Literal

from psycopg import Connection
from pydantic import BaseModel

RideStatus = Literal["open", "taken", "cancelled"]


class Ride(BaseModel):
    # The field order is the column order of the query in list_rides
    id: int
    pickup_location: str
    dropoff_location: str
    pickup_time: datetime
    notes: str
    created_by: int
    status: RideStatus
    taken_by: int | None
    taken_by_username: str | None
    taken_at: datetime | None


def create_ride(
    connection: Connection,
    pickup_location: str,
    dropoff_location: str,
    pickup_time: datetime,
    notes: str,
    created_by: int,
) -> int:
    """Store a ride request, open for drivers to take, and return its id."""
    row = connection.execute(
        "INSERT INTO rides (pickup_location, dropoff_location, pickup_time, notes, created_by)"
        " VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (pickup_location, dropoff_location, pickup_time, notes, created_by),
    ).fetchone()
    connection.commit()
    if row is None:
        raise RuntimeError("The ride request was not stored.")
    return row[0]


def list_rides(connection: Connection) -> list[Ride]:
    """All ride requests, earliest pickup first."""
    rows = connection.execute(
        "SELECT r.id, r.pickup_location, r.dropoff_location, r.pickup_time, r.notes,"
        " r.created_by, r.status, r.taken_by, u.username, r.taken_at"
        " FROM rides r LEFT JOIN users u ON u.id = r.taken_by"
        " ORDER BY r.pickup_time, r.id"
    ).fetchall()
    return [Ride(**dict(zip(Ride.model_fields, row, strict=True))) for row in rows]
