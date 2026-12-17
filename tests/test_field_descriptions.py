"""Every field of a spec model has a description: the seller-facing field tables are generated from them."""

from __future__ import annotations

import importlib
import inspect

import pytest
from pydantic import BaseModel

SPEC_MODULES = (
    "provider_v1",
    "offering_v1",
    "listing_v1",
    "offering_data",
    "listing_data",
    "provider_data",
    "channel",
    "pricing",
    "documents",
    "service_group_data",
)


def all_spec_models() -> list[type[BaseModel]]:
    """The models defined in the spec modules, without pydantic's parametrized generic bases."""
    models: list[type[BaseModel]] = []
    for name in SPEC_MODULES:
        module = importlib.import_module(f"unitysvc_core.models.{name}")
        for _, cls in inspect.getmembers(module, inspect.isclass):
            if (
                issubclass(cls, BaseModel)
                and cls.__module__ == module.__name__
                and cls.__pydantic_generic_metadata__["origin"] is None
            ):
                models.append(cls)
    return models


@pytest.mark.parametrize("model", all_spec_models(), ids=lambda model: f"{model.__module__}.{model.__name__}")
def test_fields_are_described(model: type[BaseModel]) -> None:
    assert [name for name, field in model.model_fields.items() if not field.description] == []
