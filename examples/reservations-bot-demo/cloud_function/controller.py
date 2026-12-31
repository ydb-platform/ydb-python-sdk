import logging

from models import (
    ReservationCancelRequest,
    ReservationCancelResponse,
    ReservationCreateRequest,
    ReservationCreateResponse,
)
from storage import Storage


class Controller:
    __slots__ = ("_storage",)

    def __init__(self, storage: Storage):
        self._storage = storage

    def _find_available_table_id(self, request: ReservationCreateRequest) -> int | None:
        table_ids = set(self._storage.list_table_ids(cnt=request.cnt))
        reserved_table_ids = set(self._storage.find_reserved_table_ids(cnt=request.cnt, dt=request.dt))
        for table_id in table_ids.difference(reserved_table_ids):
            return table_id
        return None

    def maybe_create_reservation(self, request: ReservationCreateRequest) -> ReservationCreateResponse:
        table_id = self._find_available_table_id(request)
        if table_id is None:
            logging.warning("reservation failed")
            return ReservationCreateResponse(success=False)
        try:
            self._storage.save_reservation(
                dt=request.dt,
                table_id=table_id,
                cnt=request.cnt,
                description=request.description,
                phone=request.phone,
            )
            logging.warning("reservation %s %s succeeded", request.phone, request.dt)
            return ReservationCreateResponse(success=True, table_id=table_id)
        except Exception as e:
            logging.warning("failed to reserve a table due to %r", e)
            return ReservationCreateResponse(success=False)

    def maybe_cancel_reservation(self, request: ReservationCancelRequest) -> ReservationCancelResponse:
        try:
            self._storage.delete_reservation(phone=request.phone, dt=request.dt)
            logging.warning("reservation %s %s cancelled", request.phone, request.dt)
            return ReservationCancelResponse(success=True)
        except Exception as e:
            logging.warning("failed to cancel reservation for %s %s due to %r", request.phone, request.dt, e)
            return ReservationCancelResponse(success=False)
