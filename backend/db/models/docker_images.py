"""
Постоянное состояние наблюдения использования Docker-образов.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from db.base import Base
from db.models.mixins import JsonValue


class DockerImageState(Base):
    __tablename__ = "docker_image_states"

    engine_id: Mapped[str] = mapped_column(sa.String, primary_key=True)
    payload: Mapped[JsonValue] = mapped_column(JSONB)
