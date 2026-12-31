"""help() explains every public name, and only names parameters their signatures have."""

import dataclasses
import inspect
import re

import palier as p
import pytest


def target(name):
    """The object whose docstring help(p.<name>) renders."""
    obj = getattr(p, name)
    return obj if inspect.isclass(obj) or inspect.isfunction(obj) or inspect.ismodule(obj) else type(obj)


def docstring(name):
    obj = target(name)
    text = inspect.cleandoc(obj.__doc__ or "")
    # A dataclass without a docstring gets its signature, which explains nothing.
    return "" if text.startswith(f"{obj.__name__}(") else text


@pytest.mark.parametrize("name", p.__all__)
def test_public_name_has_a_docstring(name):
    assert docstring(name), name


def parameters(obj):
    """What the signature, the same source as `palier docs`, lets a docstring name."""
    if inspect.ismodule(obj):
        return set()
    names = set(inspect.signature(obj).parameters)
    if inspect.isclass(obj):
        names |= set(dir(obj))
    if dataclasses.is_dataclass(obj):
        names |= {field.name for field in dataclasses.fields(obj)}
    return names


@pytest.mark.parametrize("name", p.__all__)
def test_docstring_names_only_real_parameters(name):
    prose = docstring(name).split("\nExample:")[0]
    # d.where(...) and d.aggregate(...) accept any column or result name.
    prose = re.sub(r"\bd\.(?:where|aggregate)\((?:[^()]|\([^()]*\))*\)", "", prose)
    known = parameters(target(name))
    for other in re.findall(r"\bp\.(\w+)", prose):
        if other in p.__all__:
            known |= parameters(target(other))
    # Dotted references such as @chat.on_message or p.chat_store are not parameters.
    prose = re.sub(r"\b\w+(?:\.\w+)+", "", prose)
    mentioned = set(re.findall(r"\b(\w+)=", prose)) | set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", prose))
    assert mentioned <= known | set(p.__all__), sorted(mentioned - known - set(p.__all__))
