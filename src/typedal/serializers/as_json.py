"""
Replacement for pydal's json serializer.
"""

import json
import typing as t

from configurablejson import ConfigurableJsonEncoder, JSONRule

_DICT_METHODS = ("as_dict", "asdict", "_asdict", "_as_dict", "to_dict", "todict", "_todict", "_to_dict")


def _default_encode(obj: t.Any) -> t.Any:
    """Convert objects that json can't encode directly into values it can encode."""
    if type(obj) is set:
        return list(obj)
    for method_name in _DICT_METHODS:
        if hasattr(obj, method_name):
            return getattr(obj, method_name)()
    if hasattr(obj, "__json__"):
        return obj.__json__() if callable(obj.__json__) else obj.__json__
    if hasattr(obj, "__dict__"):
        return obj.__dict__
    return str(obj)


class SerializedJson(ConfigurableJsonEncoder):
    """
    Custom encoder class with slightly improved defaults.
    """

    def _default(self, o: t.Any) -> t.Any:
        return _default_encode(o)

    @t.overload
    def rules(self, o: t.Any, with_default: t.Literal[False]) -> JSONRule | None:
        """
        If you pass with_default=False, you could get a None result.
        """

    @t.overload
    def rules(self, o: t.Any, with_default: t.Literal[True] = True) -> JSONRule:
        """
        If you don't pass with_default=False, you will always get a JSONRule result.
        """

    def rules(self, o: t.Any, with_default: bool = True) -> JSONRule | None:
        """
        Custom rules, such as set to list and as_dict/__json__ etc. lookups.
        """
        _type = type(o)

        _rules: dict[type[t.Any], JSONRule] = {
            # convert set to list
            set: JSONRule(preprocess=lambda o: list(o)),
        }

        # other rules:
        return _rules.get(_type, JSONRule(transform=self._default) if with_default else None)


# save the original encoder methods at import time to detect application overrides
_STOCK_ENCODER = (SerializedJson._default, SerializedJson.rules)


def encode(something: t.Any, indent: t.Optional[int] = None, **kw: t.Any) -> str:
    """
    Encode anything to JSON with some improved defaults.
    """
    if "cls" not in kw and kw.get("default") is None:
        if (SerializedJson._default, SerializedJson.rules) == _STOCK_ENCODER:
            kw["default"] = _default_encode  # same encoding behaviour, with no `cls` so json can use its C encoder
        else:
            kw["cls"] = SerializedJson
    return json.dumps(something, indent=indent, **kw)
