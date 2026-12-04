from sqlalchemy import BigInteger, Boolean, Computed, ForeignKey, Text, func
from sqlalchemy.dialects.postgresql import TSVECTOR
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import TIMESTAMP


class Base(DeclarativeBase):
    pass


class TefNode(Base):
    __tablename__ = "tef_node"

    code: Mapped[str] = mapped_column(Text, primary_key=True)
    label: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)  # 'node' | 'satellite'

    services: Mapped[list["Service"]] = relationship(back_populates="node")


class Capability(Base):
    __tablename__ = "capability"

    code: Mapped[str] = mapped_column(Text, primary_key=True)
    label: Mapped[str] = mapped_column(Text, nullable=False)

    service_links: Mapped[list["ServiceCapability"]] = relationship(back_populates="capability")


class Service(Base):
    __tablename__ = "service"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    owner: Mapped[str | None] = mapped_column(Text)
    node_code: Mapped[str | None] = mapped_column(Text, ForeignKey("tef_node.code"), index=True)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    source_url: Mapped[str | None] = mapped_column(Text)
    is_published: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    ingested_at: Mapped[TIMESTAMP] = mapped_column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[TIMESTAMP] = mapped_column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    # GENERATED ALWAYS AS STORED — read-only from the ORM, populated by the DB
    search_tsv: Mapped[TSVECTOR] = mapped_column(
        TSVECTOR,
        Computed(
            "setweight(to_tsvector('english', coalesce(title,'')), 'A') || "
            "setweight(to_tsvector('english', coalesce(description,'')), 'B')",
            persisted=True,
        ),
        nullable=True,
    )

    node: Mapped[TefNode | None] = relationship(back_populates="services")
    capability_links: Mapped[list["ServiceCapability"]] = relationship(back_populates="service")


class ServiceCapability(Base):
    __tablename__ = "service_capability"

    service_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("service.id", ondelete="CASCADE"), primary_key=True)
    capability_code: Mapped[str] = mapped_column(Text, ForeignKey("capability.code"), primary_key=True)

    service: Mapped[Service] = relationship(back_populates="capability_links")
    capability: Mapped[Capability] = relationship(back_populates="service_links")
