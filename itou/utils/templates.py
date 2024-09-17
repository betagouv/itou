import inspect
from functools import reduce

import pytest
from django.conf import settings
from django.template.backends.django import DjangoTemplates
from django.template.engine import Engine


def get_origin() -> str | None:
    stack = inspect.stack()

    # Try to use topmost `self.origin` first (Django 1.9+, and with
    # TEMPLATE_DEBUG)..
    for f in stack[2:]:
        func = f[3]
        if func == "render":
            frame = f[0]
            origin: str | None
            try:
                origin = frame.f_locals["self"].origin
            except (AttributeError, KeyError):
                origin = None
            if origin is not None:
                return origin

    from django.template import Template

    # finding the ``render`` needle in the stack
    frameinfo = reduce(lambda x, y: y[3] == "render" and "base.py" in y[1] and y or x, stack)
    # assert 0, stack
    frame = frameinfo[0]
    # finding only the frame locals in all frame members
    f_locals = reduce(lambda x, y: y[0] == "f_locals" and y or x, inspect.getmembers(frame))[1]
    # ``django.template.base.Template``
    template = f_locals["self"]
    if isinstance(template, Template):
        name: str = template.name
        return name
    return None


class SensitiveEngine(Engine):
    def __getattribute__(self, name):
        if name != "string_if_invalid":
            return super().__getattribute__(name)
        origin = get_origin()
        if origin:
            msg = f"Undefined template variable in '{origin}'"
        else:
            msg = "Undefined template variable "
        pytest.fail(msg)


class SensitiveDjangoTemplates(DjangoTemplates):
    def __init__(self, params):
        original_params = params
        params = params.copy()
        options = params.pop("OPTIONS").copy()
        options.setdefault("autoescape", True)
        options.setdefault("debug", settings.DEBUG)
        options.setdefault("file_charset", "utf-8")
        libraries = options.get("libraries", {})
        options["libraries"] = self.get_templatetag_libraries(libraries)
        super().__init__(original_params)
        self.engine = SensitiveEngine(self.dirs, self.app_dirs, **options)
